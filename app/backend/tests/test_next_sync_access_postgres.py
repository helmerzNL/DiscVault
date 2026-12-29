"""The native sync routes follow the web routes' rights, per mutation and record.

Real roles from the migrations, real rows. Point `DATABASE_URL` at a database
with every migration applied; without it these skip.
"""

import contextlib
import os
import sys
import uuid
from unittest.mock import patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from .sync_wizard_support import WizardCase, na, needs_database

NATIVE = {"clientKind": "ios"}


@needs_database
class SyncAccessCase(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.mine = self.movie("mine", owner=self.member_id)
        self.theirs = self.movie("theirs", owner=self.other_id)
        self.shared = self.movie("shared", owner=self.other_id)
        self.group_id = self.make_group(self.member_id)
        self.share(self.group_id, self.shared)
        self.hidden_box = self.box("hidden", self.other_id, self.theirs)
        self.mixed_box = self.box("mixed", self.other_id, self.theirs, self.shared)

    def _cleanup_groups(self):
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM media_groups WHERE name LIKE 'wizard-test-%'")

    # -- fixtures ---------------------------------------------------------

    def movie(self, label, *, owner):
        movie_id = self.make_movie(label, token=f"{self.prefix}-{label}")
        with self.db.cursor() as cur:
            cur.execute("UPDATE movies SET owner_id=%s WHERE id=%s", (owner, movie_id))
        return movie_id

    def box(self, label, owner, *movie_ids):
        box_id = self.make_container(label, token=f"{self.prefix}-{label}-box")
        with self.db.cursor() as cur:
            cur.execute("UPDATE containers SET owner_id=%s WHERE id=%s", (owner, box_id))
            for order, movie_id in enumerate(movie_ids):
                cur.execute(
                    "INSERT INTO container_movies (container_id, movie_id, sort_order) VALUES (%s, %s, %s)",
                    (box_id, movie_id, order),
                )
        return box_id

    def make_group(self, *members):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO media_groups (public_id, name) VALUES (%s, %s) RETURNING id",
                (f"{self.prefix}-g-{uuid.uuid4().hex[:6]}", f"{self.prefix} group"),
            )
            group_id = str(cur.fetchone()["id"])
            for member in members:
                cur.execute(
                    "INSERT INTO media_group_members (group_id, user_id) VALUES (%s, %s)", (group_id, member)
                )
        return group_id

    def share(self, group_id, movie_id):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO media_group_movies (group_id, movie_id) VALUES (%s, %s)", (group_id, movie_id)
            )

    def permissions_of(self, role):
        with self.db.cursor() as cur:
            cur.execute(
                "SELECT p.permission_key FROM roles r JOIN role_permissions p ON p.role_id=r.id WHERE r.key=%s",
                (role,),
            )
            return {row["permission_key"] for row in cur.fetchall()}

    def as_role(self, role, *, token=None, user_id=None):
        """Requests inside the block come from the member (or `user_id`) in `role`."""
        who = {"id": user_id or self.member_id, "username": f"{self.prefix}-{role}"}
        if token is not None:
            who["apiToken"] = {"id": "t", "name": "t", "scopes": [], "permissionKeys": [], **token}
        permissions = {"*"} if role == "owner" else self.permissions_of(role)

        @contextlib.contextmanager
        def block():
            with patch.object(na, "next_auth_effective_enabled", return_value=True), patch.object(
                na, "next_auth_current_user", side_effect=lambda conn: dict(who)
            ), patch.object(na, "next_user_primary_role", return_value=role), patch.object(
                na, "next_user_permission_keys", return_value=permissions
            ):
                yield

        return block()

    def push(self, role, *mutations, **kwargs):
        stamped = []
        for mutation in mutations:
            self._mutation_counter += 1
            stamped.append({"clientMutationId": f"{self.prefix}-m{self._mutation_counter}", **mutation})
        with self.as_role(role, **kwargs):
            resp = self.client.post(
                "/api/next/sync/mutations", json={"clientId": self.device, "mutations": stamped}
            )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["results"]

    def get(self, role, path, **kwargs):
        with self.as_role(role, **kwargs):
            resp = self.client.get(path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def title_of(self, table, row_id):
        with self.db.cursor() as cur:
            cur.execute(f"SELECT title FROM {table} WHERE id=%s", (row_id,))
            return cur.fetchone()["title"]

    def assertRefused(self, result):
        self.assertEqual((result["status"], result.get("errorCode")), ("rejected", "permission_denied"), result)

    def assertApplied(self, result):
        self.assertEqual(result["status"], "applied", result)


def upsert(entity_type, entity_id=None, **payload):
    mutation = {"entityType": entity_type, "operation": "upsert", "payload": payload}
    if entity_id:
        mutation["entityId"] = entity_id
    return mutation


def delete(entity_type, entity_id, **payload):
    return {"entityType": entity_type, "operation": "delete", "entityId": entity_id, "payload": payload}


class MutationRightsTests(SyncAccessCase):
    def test_view_only_role_cannot_write_the_library(self):
        for kwargs in ({}, {"token": NATIVE}):
            results = self.push(
                "media_viewer",
                upsert("movie", self.mine, title=f"{self.prefix} renamed"),
                upsert("movie", title=f"{self.prefix} new", client_id=f"{self.prefix}-new"),
                delete("movie", self.mine),
                upsert("container", self.mixed_box, title=f"{self.prefix} renamed"),
                upsert("container", title=f"{self.prefix} new box", client_id=f"{self.prefix}-nb"),
                delete("container", self.mixed_box),
                upsert("containerMovie", containerId=self.mixed_box, movieId=self.mine),
                delete("containerMovie", None, containerId=self.mixed_box, movieId=self.shared),
                upsert("collectionItem", collectionId=self.mixed_box, itemType="movie", itemId=self.mine),
                **kwargs,
            )
            for result in results:
                self.assertRefused(result)
        self.assertTrue(self.is_live("movies", self.mine))
        self.assertTrue(self.is_live("containers", self.mixed_box))
        self.assertEqual(self.title_of("movies", self.mine), f"{self.prefix} mine")

    def test_read_only_token_cannot_write_whatever_the_role(self):
        token = {"permissionKeys": ["api.read", "collection.view"]}
        results = self.push(
            "owner",
            upsert("movie", self.mine, title=f"{self.prefix} renamed"),
            delete("movie", self.mine),
            delete("container", self.mixed_box),
            token=token,
        )
        for result in results:
            self.assertRefused(result)

    def test_owner_keeps_every_write(self):
        for result in self.push(
            "owner",
            upsert("movie", self.theirs, title=f"{self.prefix} renamed"),
            delete("movie", self.theirs),
            delete("container", self.hidden_box),
            user_id=self.owner_id,
            token=NATIVE,
        ):
            self.assertApplied(result)

    def test_member_writes_own_films_only_and_the_batch_goes_on(self):
        refused_edit, refused_delete, own = self.push(
            "media_fan",
            upsert("movie", self.shared, title=f"{self.prefix} renamed"),
            delete("movie", self.shared),
            upsert("movie", self.mine, title=f"{self.prefix} mine edited"),
            token=NATIVE,
        )
        self.assertRefused(refused_edit)
        self.assertRefused(refused_delete)
        self.assertApplied(own)
        self.assertEqual(self.title_of("movies", self.shared), f"{self.prefix} shared")

    def test_member_may_add_a_film_and_a_box_set_of_their_own(self):
        movie, box = self.push(
            "media_fan",
            upsert("movie", title=f"{self.prefix} added", client_id=f"{self.prefix}-add") | {"clientEntityId": "m1"},
            upsert(
                "container", title=f"{self.prefix} added box", containerType="box_set",
                client_id=f"{self.prefix}-addbox",
            )
            | {"clientEntityId": "c1"},
            token=NATIVE,
        )
        self.assertApplied(movie)
        self.assertApplied(box)
        (member,) = self.push(
            "media_fan",
            upsert("containerMovie", containerId=box["entityId"], movieId=movie["entityId"]),
            token=NATIVE,
        )
        self.assertApplied(member)

    def test_a_first_push_matching_a_shared_film_adopts_it_unchanged(self):
        (result,) = self.push(
            "media_fan",
            upsert("movie", title=f"{self.prefix} other name", client_id=f"{self.prefix}-shared")
            | {"clientEntityId": "m2"},
            token=NATIVE,
        )
        self.assertApplied(result)
        self.assertFalse(result["created"])
        self.assertEqual(result["entityId"], self.shared)
        self.assertEqual(self.title_of("movies", self.shared), f"{self.prefix} shared")

    def test_a_first_push_matching_a_hidden_film_is_refused(self):
        (result,) = self.push(
            "media_fan",
            upsert("movie", title=f"{self.prefix} other name", client_id=f"{self.prefix}-theirs")
            | {"clientEntityId": "m3"},
        )
        self.assertRefused(result)
        self.assertEqual(self.title_of("movies", self.theirs), f"{self.prefix} theirs")

    def test_a_refused_delete_is_followed_by_the_record_again(self):
        since = self.current_revision()
        self.push("media_viewer", delete("movie", self.mine), delete("container", self.mixed_box))
        changes = self.get("media_viewer", f"/api/next/sync/delta?since={since}&limit=1000")["changes"]
        sent = {(c["entity_type"], str(c["entity_id"]), c["operation"]) for c in changes}
        self.assertIn(("movie", self.mine, "upsert"), sent)
        self.assertIn(("container", self.mixed_box, "upsert"), sent)


class ReplayTests(SyncAccessCase):
    """A repeated mutation is judged on who asks now, not on the stored answer."""

    def adopt_shared(self):
        mutation = {
            "clientMutationId": f"{self.prefix}-replay",
            "clientEntityId": "m2",
            **upsert("movie", title=f"{self.prefix} other name", client_id=f"{self.prefix}-shared"),
        }
        first = self.send(mutation)
        self.assertApplied(first)
        self.assertIn("entity", first)
        return mutation, first

    def send(self, mutation, **kwargs):
        (result,) = self.push("media_fan", mutation, token=NATIVE, **kwargs)
        return result

    def test_replay_keeps_the_answer_while_access_lasts(self):
        mutation, first = self.adopt_shared()
        again = self.send(mutation)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["entity"], first["entity"])
        self.assertNotIn("_userId", again)

    def test_replay_after_access_is_gone_only_names_the_record(self):
        mutation, first = self.adopt_shared()
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM media_group_movies WHERE group_id=%s", (self.group_id,))
        again = self.send(mutation)
        self.assertApplied(again)
        self.assertEqual(again["entityId"], first["entityId"])
        for key in ("entity", "recordClientId", "matchedBy"):
            self.assertNotIn(key, again)

    def test_replay_by_another_account_only_names_the_record(self):
        mutation, _ = self.adopt_shared()
        again = self.send(mutation, user_id=self.other_id)
        self.assertTrue(again["replayed"])
        self.assertNotIn("entity", again)


class ReadScopeTests(SyncAccessCase):
    def bootstrap(self, role, **kwargs):
        return self.get(role, "/api/next/sync/bootstrap?limit=5000", **kwargs)["payload"]

    def ids(self, payload, key):
        return {str(row["id"]) for row in payload[key]}

    def test_restricted_bootstrap_holds_only_what_the_website_shows(self):
        payload = self.bootstrap("media_viewer")
        movies = self.ids(payload, "movies")
        self.assertIn(self.mine, movies)
        self.assertIn(self.shared, movies)
        self.assertNotIn(self.theirs, movies)
        containers = self.ids(payload, "containers")
        self.assertIn(self.mixed_box, containers)
        self.assertNotIn(self.hidden_box, containers)
        text = str(payload)
        self.assertNotIn(self.theirs, text)
        self.assertNotIn(self.hidden_box, text)
        counts = self.get("media_viewer", "/api/next/sync/state?counts=1")["counts"]
        self.assertEqual(counts["movies"], len(payload["movies"]))
        self.assertEqual(counts["containers"], len(payload["containers"]))

    def test_owner_bootstrap_still_holds_everything(self):
        payload = self.bootstrap("owner", user_id=self.owner_id)
        self.assertTrue({self.mine, self.theirs, self.shared} <= self.ids(payload, "movies"))
        self.assertTrue({self.hidden_box, self.mixed_box} <= self.ids(payload, "containers"))

    def test_delta_and_reconcile_are_scoped(self):
        since = self.current_revision()
        for result in self.push(
            "owner",
            upsert("movie", self.theirs, title=f"{self.prefix} theirs v2"),
            upsert("movie", self.shared, title=f"{self.prefix} shared v2"),
            upsert("containerMovie", containerId=self.mixed_box, movieId=self.mine),
            user_id=self.owner_id,
        ):
            self.assertApplied(result)
        changes = self.get("media_viewer", f"/api/next/sync/delta?since={since}&limit=1000")["changes"]
        self.assertNotIn(self.theirs, str(changes))
        self.assertIn(self.shared, {str(c["entity_id"]) for c in changes})
        kinds = [c["entity_type"] for c in changes if str(c["entity_id"]) == self.mixed_box]
        self.assertLess(kinds.index("container"), kinds.index("container_membership"))

        with self.as_role("media_viewer"):
            resp = self.client.post(
                "/api/next/sync/reconcile",
                json={"clientId": self.device, "items": [
                    {"client_id": f"{self.prefix}-theirs", "title": "x"},
                    {"client_id": f"{self.prefix}-shared", "title": "x"},
                ]},
            )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        results = {r["client_id"]: r["status"] for r in resp.get_json()["results"]}
        self.assertEqual(results[f"{self.prefix}-theirs"], "unknown")
        self.assertEqual(results[f"{self.prefix}-shared"], "matched")

    def test_sharing_and_unsharing_reach_the_delta(self):
        since = self.current_revision()
        for operation, expected in (("add", "upsert"), ("remove", "delete")):
            with self.as_role("owner", user_id=self.owner_id):
                resp = self.client.post(
                    f"/api/next/bulk/media-groups/{self.group_id}/movies",
                    json={"movieIds": [self.theirs], "operation": operation},
                )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            payload = self.get("media_viewer", f"/api/next/sync/delta?since={since}&limit=1000")
            ops = [c["operation"] for c in payload["changes"]
                   if c["entity_type"] == "movie" and str(c["entity_id"]) == self.theirs]
            self.assertEqual(ops[-1], expected, payload["changes"])
            since = payload["nextSince"]


if __name__ == "__main__":
    import unittest

    unittest.main()


class VisibilityRepublishTests(SyncAccessCase):
    def test_a_restricted_device_is_told_to_drop_what_it_may_not_see(self):
        from app.backend import next_sync_access

        with na.connect() as conn:
            since = na.current_revision(conn)
        with na.connect() as conn:
            counts = next_sync_access.republish_visibility(na, conn)
        self.assertGreaterEqual(counts["movies"], 3)

        delta = self.get("media_fan", f"/api/next/sync/delta?since={since}&limit=1000")
        seen = {(c["entity_type"], c["entity_id"]): c["operation"] for c in delta["changes"]}
        self.assertEqual(seen.get(("movie", str(self.theirs))), "delete")
        self.assertEqual(seen.get(("movie", str(self.mine))), "upsert")
        self.assertEqual(seen.get(("container", str(self.hidden_box))), "delete")
        self.assertEqual(seen.get(("container", str(self.mixed_box))), "upsert")


class ScopedDeleteAndVisibilityTests(SyncAccessCase):
    def test_a_token_with_a_delete_key_reaches_as_far_as_that_key(self):
        own_only = {"permissionKeys": ["collection.delete_own"]}
        theirs = {"entityType": "movie", "operation": "delete", "entityId": str(self.shared), "payload": {}}
        mine = {"entityType": "movie", "operation": "delete", "entityId": str(self.mine), "payload": {}}
        refused, = self.push("owner", theirs, token=own_only)
        self.assertRefused(refused)
        applied, = self.push("owner", mine, token={"permissionKeys": ["collection.delete_all"]})
        self.assertApplied(applied)

    def test_a_token_with_an_edit_key_reaches_as_far_as_that_key(self):
        def rename(movie_id):
            return upsert("movie", movie_id, title=f"{self.prefix} renamed")

        for key, allowed, refused in (
            ("collection.edit_own", self.mine, self.shared),
            ("collection.edit_group", self.shared, self.theirs),
        ):
            token = {"permissionKeys": [key]}
            yes, no = self.push("owner", rename(allowed), rename(refused), token=token)
            self.assertApplied(yes)
            self.assertRefused(no)
        applied, = self.push("owner", rename(self.theirs), token={"permissionKeys": ["collection.edit_all"]})
        self.assertApplied(applied)

    def test_the_web_checks_limit_own_and_group_keys_the_same_way(self):
        actor = {"id": self.member_id, "role": "owner", "permissions": ["*"]}

        def reach(check, keys, movie_id):
            with na.connect() as conn:
                token = {"permissionKeys": keys}
                return check(conn, {**actor, "apiToken": token}, na.movie_entity(conn, movie_id))

        for check, verb in ((na.actor_can_edit_visible_movie, "edit"), (na.actor_can_delete_visible_movie, "delete")):
            self.assertTrue(reach(check, [f"collection.{verb}_own"], self.mine))
            self.assertFalse(reach(check, [f"collection.{verb}_own"], self.theirs))
            self.assertTrue(reach(check, [f"collection.{verb}_group"], self.shared))
            self.assertFalse(reach(check, [f"collection.{verb}_group"], self.theirs))
            self.assertTrue(reach(check, [f"collection.{verb}_all"], self.theirs))
        # A key for something else is the route's business, not this check's.
        self.assertTrue(reach(na.actor_can_edit_visible_movie, ["metadata.refresh_one"], self.theirs))

    def test_a_box_set_that_loses_its_last_visible_film_is_removed(self):
        with na.connect() as conn:
            since = na.current_revision(conn)
        with self.db.cursor() as cur:
            cur.execute(
                "DELETE FROM container_movies WHERE container_id=%s AND movie_id=%s",
                (self.mixed_box, self.shared),
            )
        with na.connect() as conn:
            na.emit_container_membership_change(conn, self.mixed_box)
        delta = self.get("media_fan", f"/api/next/sync/delta?since={since}&limit=1000")
        seen = {(c["entity_type"], c["entity_id"]): c["operation"] for c in delta["changes"]}
        self.assertEqual(seen.get(("container", str(self.mixed_box))), "delete")

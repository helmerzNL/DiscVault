"""The custom-field and rating endpoints, called as HTTP routes.

Everything else written for this feature tests a helper directly or reads the
emitted source as text. Nothing called the routes, and the route is where the
permission check, the argument types and the body parsing live. Two
user-facing bugs came out of that one gap: a JSON body sent without a content
type, so the server parsed an empty dict and complained about a field the user
had filled in; and a movie id passed where a movie entity was expected, which
crashed every save with `'UUID' object is not subscriptable`.

Neither is subtle. Both were invisible to a suite of 3400 tests, because no
test ever issued the request.

**The permission helpers are deliberately not patched.** Supplying an actor by
patching `require_next_permission` is the house pattern and is fine -- it
stands in for the auth layer. Patching `actor_can_edit_visible_movie` is not:
some existing tests do, and a test written that way would have sailed past the
crash, because the broken call is the one that gets mocked away. The actor here
holds every permission so the real helper runs and is exercised against a real
row.

The pairing that caused it is worth naming, since the two functions sit next to
each other and read alike: `actor_can_view_movie` takes a movie **id**, while
`actor_can_edit_visible_movie` takes a movie **entity** and immediately does
`movie["id"]`.
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

from app.backend import next_app
from app.backend.next_backup import (
    TABLE_SPEC_BY_NAME,
    export_functional_backup,
    fetch_table_rows,
    restore_functional_backup,
)
from app.backend.tests.test_next_backup import empty_tables, write_backup


DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "custom-field-route-test"


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class CustomFieldRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = next_app.app.test_client()
        self.actor = {
            "id": "00000000-0000-0000-0000-0000000000c5",
            "role": "owner",
            "permissions": ["*"],
        }
        self.permission = patch(
            "app.backend.next_app.require_next_permission", return_value=self.actor
        )
        self.permission.start()
        self.addCleanup(self.permission.stop)
        # The audit trail carries a real foreign key to `users`, so the actor
        # standing in for the auth layer has to exist as a row.
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, username) VALUES (%s,%s) ON CONFLICT (id) DO NOTHING",
                    (self.actor["id"], f"{PREFIX}-actor"),
                )
            conn.commit()

    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def tearDown(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM containers WHERE title LIKE %s", (f"{PREFIX}%",))
                cur.execute(
                    "DELETE FROM movie_custom_field_values WHERE field_id IN "
                    "(SELECT id FROM custom_field_definitions WHERE key LIKE %s)",
                    (PREFIX.replace("-", "_") + "%",),
                )
                # The key is a slug, so the hyphens in PREFIX are underscores here.
                cur.execute(
                    "DELETE FROM custom_field_definitions WHERE key LIKE %s",
                    (PREFIX.replace("-", "_") + "%",),
                )
                cur.execute(
                    "DELETE FROM movie_user_ratings WHERE movie_id IN "
                    "(SELECT id FROM movies WHERE title LIKE %s)",
                    (f"{PREFIX}%",),
                )
                cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{PREFIX}%",))
                cur.execute("DELETE FROM idempotency_records WHERE key LIKE %s", (f"sync:{PREFIX}:%",))
                cur.execute("DELETE FROM audit_events WHERE actor_user_id=%s", (self.actor["id"],))
                cur.execute("DELETE FROM users WHERE username LIKE %s", (f"{PREFIX}%",))
            conn.commit()

    def _movie(self):
        movie_id = uuid.uuid4()
        title = f"{PREFIX}-{movie_id}"
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO movies (id, public_id, title, sort_title) VALUES (%s,%s,%s,%s)",
                    (movie_id, f"{PREFIX}-{movie_id}", title, title),
                )
            conn.commit()
        return movie_id

    def _field(self, field_type="text", name=None, **definition):
        """A field whose name is unique to the calling test.

        The key is a slug of the name, and one test here archives its field.
        Sharing a name across tests would let that archive leak into whichever
        test ran next, which is a failure about ordering rather than about the
        route.
        """
        response = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": name or f"{PREFIX} {uuid.uuid4().hex[:8]}", "fieldType": field_type, **definition},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["field"]

    def _container(self, container_type="vault"):
        container_id = uuid.uuid4()
        name = f"{PREFIX}-{container_id}"
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO containers (id, public_id, container_type, title) VALUES (%s,%s,%s,%s)",
                (container_id, name, container_type, name),
            )
        return container_id

    def _container_field(self, field_type="text", **kwargs):
        response = self.client.post("/api/next/admin/custom-fields", json={
            "name": f"{PREFIX} {uuid.uuid4().hex[:8]}",
            "fieldType": field_type,
            "appliesTo": ["container"],
            **kwargs,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["field"]

    def _set_container_values(self, container_id, values):
        return self.client.put(f"/api/next/containers/{container_id}/custom-values", json={"values": values})

    def test_definition_targets_are_add_only_and_limit_writes(self):
        old = self._field()
        self.assertEqual(old["appliesTo"], ["movie"])
        container_id = self._container()
        original = self._set_container_values(container_id, {old["key"]: "wrong target"})
        self.assertEqual(original.status_code, 400)
        self.assertIn("does not apply to container", original.get_json()["error"])
        route = f"/api/next/admin/custom-fields/{old['id']}"
        for invalid in ([], ["series"], ["container"]):
            self.assertEqual(self.client.patch(route, json={"appliesTo": invalid}).status_code, 400)
        added = self.client.patch(route, json={"appliesTo": ["movie", "container"]})
        self.assertEqual(added.get_json()["field"]["appliesTo"], ["movie", "container"])
        self.assertEqual(self._set_container_values(container_id, {old["key"]: "now allowed"}).status_code, 200)
        self.assertEqual(self.client.patch(route, json={"appliesTo": ["movie"]}).status_code, 400)
        container_field = self._container_field()
        result = self.client.put(
            f"/api/next/movies/{self._movie()}/custom-values", json={"values": {container_field["key"]: "wrong target"}},
        )
        self.assertEqual(result.status_code, 400)
        columns = self.client.get("/api/next/collection/export/columns").get_json()["columns"]
        self.assertIn(f"custom:{old['key']}", {column["key"] for column in columns})
        self.assertNotIn(f"custom:{container_field['key']}", {column["key"] for column in columns})

    def test_sparse_container_values_are_readable_on_all_types_and_survive_conversion(self):
        note, boolean = self._container_field(), self._container_field("boolean")
        ids = {kind: self._container(kind) for kind in ("vault", "box_set", "collection")}
        for container_type, container_id in ids.items():
            with self.subTest(container_type=container_type):
                result = self._set_container_values(container_id, {note["id"]: "Shelf A", boolean["key"]: False})
                self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
                values = self._set_container_values(container_id, {note["key"]: None}).get_json()["customValues"]
                self.assertEqual({row["key"]: row["value"] for row in values}, {boolean["key"]: False})
                detail = self.client.get(f"/api/next/containers/{container_id}").get_json()["detail"]
                self.assertEqual(detail["container"]["custom_values"], values)
        summary = {row["id"]: row for row in self.client.get("/api/next/containers").get_json()["items"]}
        self.assertTrue(all(summary[str(container_id)]["custom_values"] for container_id in ids.values()))
        with patch.object(next_app, "require_next_authenticated_user", return_value=self.actor):
            for target in ("box_set", "vault"):
                converted = self.client.patch(
                    f"/api/next/containers/{ids['vault']}", json={"containerType": target},
                )
                self.assertEqual(converted.status_code, 200, converted.get_data(as_text=True))
                self.assertIs(converted.get_json()["detail"]["container"]["custom_values"][0]["value"], False)
        with self.connect() as conn:
            # Barcode imports use the unscoped detail builder; it must not read values.
            self.assertNotIn("custom_values", next_app.container_detail_entity(conn, ids["box_set"])["container"])

    def test_an_archived_choice_stays_on_its_container_but_cannot_be_newly_assigned(self):
        field = self._container_field("select", options=[{"key": "a", "label": "A"}, {"key": "b", "label": "B"}])
        first, second = self._container(), self._container()
        self.assertEqual(self._set_container_values(first, {field["key"]: "a"}).status_code, 200)
        field_route = f"/api/next/admin/custom-fields/{field['id']}"
        options = [{**option, "archived": option["key"] == "a"} for option in field["options"]]
        self.assertEqual(self.client.patch(field_route, json={"options": options}).status_code, 200)
        unchanged = self._set_container_values(first, {field["key"]: "a"})
        self.assertEqual(unchanged.get_json()["customValues"][0]["value"], "a")
        rejected = self._set_container_values(second, {field["key"]: "a"})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("archived", rejected.get_json()["error"])
        usage = self.client.get(f"{field_route}/usage").get_json()
        self.assertEqual(usage["containerOptions"], {"a": 1, "b": 0})
        self.assertEqual(usage["options"], {"a": 0, "b": 0})

    def test_sync_uses_whole_sets_and_hides_unseen_container_values(self):
        first, second = sorted([self._container(), self._container()])
        note, boolean = self._container_field(), self._container_field("boolean")
        with self.connect() as conn:
            baseline = next_app.current_revision(conn)
        self._set_container_values(first, {note["key"]: "Private", boolean["key"]: True})
        self._set_container_values(second, {note["key"]: "Second"})
        self.client.patch(f"/api/next/admin/custom-fields/{boolean['id']}", json={"archived": True})
        paging_path = "/api/next/sync/bootstrap/container-custom-values"
        after = uuid.UUID(int=first.int - 1)
        first_page = self.client.get(f"{paging_path}?limit=1&after={after}").get_json()
        self.assertEqual(first_page["nextAfter"], str(first))
        self.assertFalse(first_page["done"])
        self.assertEqual(first_page["containerCustomValues"][0]["containerId"], str(first))
        self.assertEqual(len(first_page["containerCustomValues"][0]["values"]), 2)
        later = self.client.get(f"{paging_path}?after={first}").get_json()
        self.assertIn(str(second), [entry["containerId"] for entry in later["containerCustomValues"]])
        self.assertTrue(later["done"])
        self.assertIsNone(later["nextAfter"])
        boot = self.client.get("/api/next/sync/bootstrap?limit=1").get_json()
        self.assertFalse(boot["complete"])
        self.assertTrue(boot["collections"]["containerCustomValues"]["truncated"])
        self.assertEqual(boot["streamId"], first_page["streamId"])
        self.assertGreaterEqual(self.client.get("/api/next/sync/state?counts=1").get_json()["counts"]["containerCustomValues"], 2)
        private_actor = {**self.actor, "role": "member", "permissions": ["collection.view_own", "containers.edit"]}
        with patch.object(next_app, "require_any_next_permission", return_value=private_actor), \
             patch.object(next_app, "require_next_authenticated_user", return_value=private_actor):
            self.assertEqual(self._set_container_values(first, {note["key"]: "hidden"}).status_code, 404)
            self.assertEqual(self.client.get(f"/api/next/containers/{first}").status_code, 404)
            visible_ids = [row["id"] for row in self.client.get("/api/next/containers").get_json()["items"]]
            self.assertNotIn(str(first), visible_ids)
            hidden_page = self.client.get(paging_path).get_json()
            self.assertEqual(hidden_page["containerCustomValues"], [])
            hidden_delta = self.client.get(f"/api/next/sync/delta?since={baseline}&limit=1").get_json()
            self.assertEqual(hidden_delta["changes"], [])
            self.assertTrue(hidden_delta["hasMore"])
        manager_delta = self.client.get(f"/api/next/sync/delta?since={baseline}&limit=1").get_json()
        self.assertEqual(hidden_delta["nextSince"], manager_delta["nextSince"])
        self.assertTrue(any(change["entity_type"] == "container_custom_values" for change in manager_delta["changes"]))

    def test_native_mutations_reject_archived_fields_and_publish_last_clear(self):
        field, container_id = self._container_field(), self._container()
        client_id = f"{PREFIX}-{uuid.uuid4()}"

        def mutate(operation, **payload):
            result = self.client.post("/api/next/sync/mutations", json={
                "clientId": client_id, "mutations": [{
                    "clientMutationId": str(uuid.uuid4()), "entityType": "containerCustomValue",
                    "operation": operation, "payload": {"containerId": str(container_id), **payload},
                }],
            })
            self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
            return result.get_json()["results"][0]

        created = mutate(" upsert ", fieldId=field["id"], value="Mine")
        self.assertEqual(created["status"], "applied")
        self.assertEqual(created["customValues"][0]["value"], "Mine")
        field_route = f"/api/next/admin/custom-fields/{field['id']}"
        self.client.patch(field_route, json={"archived": True})
        self.assertIn("archived", mutate("delete", key=field["key"])["error"])
        self.client.patch(field_route, json={"archived": False})
        cleared = mutate("delete", key=field["key"])
        self.assertEqual(cleared["customValues"], [])
        delta = self.client.get(f"/api/next/sync/delta?since={cleared['revision'] - 1}").get_json()
        self.assertEqual(delta["changes"][0]["payload"]["entity"], {"containerId": str(container_id), "values": []})

    def test_functional_backup_merges_container_values_and_preserves_added_targets_for_old_v2(self):
        field, container_id = self._container_field("boolean"), self._container("box_set")
        self.client.patch(f"/api/next/admin/custom-fields/{field['id']}", json={"appliesTo": ["movie", "container"]})
        self._set_container_values(container_id, {field["key"]: False})
        with tempfile.TemporaryDirectory() as tmp, self.connect() as conn:
            data_dir = Path(tmp)
            archive = data_dir / "current.zip"
            export_functional_backup(conn, archive, data_dir=data_dir, scopes=["collection"])
            with conn.cursor() as cur:
                cur.execute("DELETE FROM container_custom_field_values WHERE container_id=%s", (container_id,))
            restore_functional_backup(conn, archive, data_dir=data_dir, mode="merge")
            values = next_app.custom_values_by_entity(conn, [container_id], target="container", actor=self.actor)
            self.assertIs(values[str(container_id)][0]["value"], False)

            old_archive = data_dir / "old.zip"
            tables = empty_tables()
            definitions = fetch_table_rows(conn, TABLE_SPEC_BY_NAME["custom_field_definitions"])
            old_definition = next(row for row in definitions if str(row["id"]) == field["id"])
            tables["custom_field_definitions"] = [next_app.json_ready({
                key: value for key, value in old_definition.items() if key != "applies_to"
            })]
            write_backup(old_archive, tables, omit_tables=["container_custom_field_values"])
            restore_functional_backup(conn, old_archive, data_dir=data_dir, mode="merge", scopes=["collection"])
            restored = next_app.custom_field_sync_entity(conn, uuid.UUID(field["id"]))
            self.assertEqual(restored["appliesTo"], ["movie", "container"])

    def test_creating_a_field_returns_it(self):
        field = self._field()
        self.assertTrue(field["id"])
        self.assertEqual(field["fieldType"], "text")

    def test_creating_the_same_field_twice_returns_the_existing_one(self):
        """Re-creating is not a conflict: the key is a natural key on the name.

        That is what makes a create safe to retry from a phone that lost its
        connection mid-request, so the same name has to be sent twice here on
        purpose rather than through the randomising helper.
        """
        name = f"{PREFIX} {uuid.uuid4().hex[:8]}"
        first = self._field(name=name)
        response = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": name, "fieldType": "text"},
        )
        payload = response.get_json()
        self.assertFalse(payload["created"])
        self.assertEqual(payload["field"]["id"], first["id"])

    def test_renaming_a_field_does_not_need_a_name_on_every_patch(self):
        field = self._field()
        rename = self.client.patch(
            f"/api/next/admin/custom-fields/{field['id']}", json={"name": f"{PREFIX} rack"}
        )
        self.assertEqual(rename.status_code, 200, rename.get_data(as_text=True))
        archive = self.client.patch(
            f"/api/next/admin/custom-fields/{field['id']}", json={"archived": True}
        )
        self.assertEqual(archive.status_code, 200, archive.get_data(as_text=True))

    def test_setting_a_value_stores_it(self):
        """The regression: this route passed a movie id where an entity was due.

        `actor_can_edit_visible_movie` dereferences `movie["id"]` on its way in,
        so the request died with a TypeError before reaching any of the value
        handling -- for every user, whatever their permissions.
        """
        field = self._field()
        movie_id = self._movie()
        response = self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        values = {row["key"]: row["value"] for row in response.get_json()["customValues"]}
        self.assertEqual(values.get(field["key"]), "Shelf B")

    def test_clearing_a_value_removes_the_row(self):
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: ""}},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["customValues"], [])

    def test_sync_delete_retains_an_archived_value_until_the_field_is_restored(self):
        field = self._field()
        movie_id = self._movie()
        values_url = f"/api/next/movies/{movie_id}/custom-values"
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        self.assertEqual(self.client.put(values_url, json={"values": {field["key"]: "Shelf B"}}).status_code, 200)

        def delete_via_sync():
            with patch("app.backend.next_app.require_next_authenticated_user", return_value=self.actor):
                response = self.client.post(
                    "/api/next/sync/mutations",
                    json={
                        "clientId": PREFIX,
                        "mutations": [{
                            "clientMutationId": str(uuid.uuid4()),
                            "entityType": "movieCustomValue",
                            "operation": "delete",
                            "payload": {"movieId": str(movie_id), "fieldId": field["id"]},
                        }],
                    },
                )
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["results"][0]

        self.assertEqual(self.client.patch(field_url, json={"archived": True}).status_code, 200)
        rejected = delete_via_sync()
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["error"], f"Custom field is archived: {field['key']}")
        self.assertEqual(self.client.get(f"{field_url}/usage").get_json()["movies"], 1)

        self.assertEqual(self.client.patch(field_url, json={"archived": False}).status_code, 200)
        applied = delete_via_sync()
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["changed"], 1)
        self.assertEqual(applied["customValues"], [])

    def test_a_stored_value_comes_back_on_the_detail_payload_the_edit_form_reads(self):
        """The round trip, not just the write.

        The write always worked. What did not was reading it back: the edit form
        looked for `detail.customValues`, and the detail payload attaches
        `detail.movie.custom_values`. Every input rendered empty, an empty input
        is sent as a null, and a null deletes the row -- so saving a film for
        any unrelated reason erased its custom values.

        Asserting the payload key here and the accessor in
        `test_next_custom_fields_ui.py` is deliberate: a rename on either side
        alone would restore exactly the same silence.
        """
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.get(f"/api/next/movies/{movie_id}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        detail = response.get_json()["detail"]
        self.assertNotIn("customValues", detail)
        values = {row["key"]: row["value"] for row in detail["movie"]["custom_values"]}
        self.assertEqual(values.get(field["key"]), "Shelf B")

    def test_a_value_on_a_missing_movie_is_a_404(self):
        field = self._field()
        response = self.client.put(
            f"/api/next/movies/{uuid.uuid4()}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        self.assertEqual(response.status_code, 404, response.get_data(as_text=True))

    def test_usage_counts_the_films_holding_a_value(self):
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.get(f"/api/next/admin/custom-fields/{field['id']}/usage")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["movies"], 1)

    def test_option_keys_are_permanent_and_usage_counts_include_archived_choices(self):
        field = self._field("select", options=["pending", "done"])
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        movie_url = f"/api/next/movies/{self._movie()}/custom-values"
        self.assertEqual(self.client.put(movie_url, json={"values": {field["key"]: "done"}}).status_code, 200)

        for options, missing in ((["pending"], "done"), (["done"], "pending")):
            with self.subTest(missing=missing):
                rejected = self.client.patch(field_url, json={"options": options})
                self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))
                self.assertIn(f"option removed: {missing}; archive it instead", rejected.get_data(as_text=True))

        options = [
            {"key": "pending", "label": "Pending"},
            {"key": "done", "label": "Completed", "archived": True},
            {"key": "review", "label": "In review"},
        ]
        archive = self.client.patch(field_url, json={"options": options})
        self.assertEqual(archive.status_code, 200, archive.get_data(as_text=True))
        self.assertEqual(archive.get_json()["field"]["options"][1], options[1])
        usage = self.client.get(f"{field_url}/usage").get_json()
        self.assertEqual(usage["movies"], 1)
        self.assertEqual(usage["options"], {"pending": 0, "done": 1, "review": 0})

        retained = self.client.put(movie_url, json={"values": {field["key"]: "done"}})
        self.assertEqual(retained.status_code, 200, retained.get_data(as_text=True))
        self.assertEqual(retained.get_json()["customValues"][0]["value"], "done")
        new_movie_url = f"/api/next/movies/{self._movie()}/custom-values"
        rejected = self.client.put(new_movie_url, json={"values": {field["key"]: "done"}})
        self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))
        self.assertIn("option is archived: done", rejected.get_data(as_text=True))
        options[1]["archived"] = False
        self.assertEqual(self.client.patch(field_url, json={"options": options}).status_code, 200)
        self.assertEqual(self.client.put(new_movie_url, json={"values": {field["key"]: "done"}}).status_code, 200)

    def test_a_select_field_needs_a_live_option_when_created_or_restored(self):
        options = [{"key": "done", "archived": True}]
        rejected_create = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": f"{PREFIX} all archived", "fieldType": "select", "options": options},
        )
        self.assertEqual(rejected_create.status_code, 400, rejected_create.get_data(as_text=True))
        field = self._field("select", options=["done"])
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        self.assertEqual(self.client.patch(field_url, json={"options": options}).status_code, 400)
        self.assertEqual(
            self.client.patch(field_url, json={"options": options, "archived": True}).status_code, 200
        )
        self.assertEqual(self.client.patch(field_url, json={"archived": False}).status_code, 400)
        options[0]["archived"] = False
        self.assertEqual(
            self.client.patch(field_url, json={"options": options, "archived": False}).status_code, 200
        )

    def test_a_legacy_unknown_value_can_be_kept_but_not_assigned_to_another_film(self):
        field = self._field("select", options=["pending"])
        movie_id = self._movie()
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movie_custom_field_values (movie_id, field_id, value_text) VALUES (%s, %s, %s)",
                (movie_id, field["id"], "removed"),
            )
        body = {"values": {field["key"]: "removed"}}
        retained = self.client.put(f"/api/next/movies/{movie_id}/custom-values", json=body)
        self.assertEqual(retained.status_code, 200, retained.get_data(as_text=True))
        self.assertEqual(retained.get_json()["customValues"][0]["value"], "removed")
        rejected = self.client.put(f"/api/next/movies/{self._movie()}/custom-values", json=body)
        self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))

    def test_rating_a_film_stores_the_score(self):
        movie_id = self._movie()
        response = self.client.put(f"/api/next/movies/{movie_id}/rating", json={"score": 8.5})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()

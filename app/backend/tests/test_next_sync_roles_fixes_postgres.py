"""Changes made outside the apps still reach them, deleted records stay gone, and
"edit own/group films" works on the web routes. Real roles and rows; without
`DATABASE_URL` these skip.
"""

from pathlib import Path
from unittest.mock import patch

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import na, needs_database

NATIVE = access.NATIVE


@needs_database
class Case(access.SyncAccessCase):
    def call(self, method, path, body=None, *, role="owner", user_id=None, **kwargs):
        with self.as_role(role, user_id=user_id or (self.owner_id if role == "owner" else None), **kwargs):
            resp = getattr(self.client, method)(path, json=body)
        return resp

    def ok(self, method, path, body=None, **kwargs):
        resp = self.call(method, path, body, **kwargs)
        self.assertLess(resp.status_code, 300, resp.get_data(as_text=True))
        return resp.get_json()

    def changes_since(self, since):
        with self.as_role("owner", user_id=self.owner_id):
            changes = self.delta(since)
        return {(c["entity_type"], str(c["entity_id"]), c["operation"]) for c in changes}

    def add_container(self, label, kind, *items):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO containers (public_id, title, container_type, owner_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (f"{self.prefix}-{label}", f"{self.prefix} {label}", kind, self.owner_id),
            )
            container_id = str(cur.fetchone()["id"])
            for item in items:
                cur.execute(
                    "INSERT INTO collection_items (collection_id, item_type, item_id, sort_order) VALUES (%s, 'movie', %s, 1)",
                    (container_id, item),
                )
        return container_id


class PublicApiAndWebsiteReachTheAppsTests(Case):
    def test_public_api_add_change_delete(self):
        since = self.current_revision()
        created = self.ok("post", "/api/next/api/v1/movies", {"title": f"{self.prefix} api"})
        movie_id = str(created["detail"]["movie"]["id"])
        self.assertIn(("movie", movie_id, "upsert"), self.changes_since(since))
        since = self.current_revision()
        self.ok("patch", f"/api/next/api/v1/movies/{movie_id}", {"title": f"{self.prefix} api 2"})
        self.assertIn(("movie", movie_id, "upsert"), self.changes_since(since))
        since = self.current_revision()
        self.ok("delete", f"/api/next/api/v1/movies/{movie_id}")
        self.assertIn(("movie", movie_id, "delete"), self.changes_since(since))

    def test_website_collection_changes(self):
        collection = self.add_container("coll", "collection")
        since = self.current_revision()
        self.ok("post", f"/api/next/bulk/collections/{collection}/items", {"movieIds": [self.mine]})
        self.assertIn(("container_membership", collection, "upsert"), self.changes_since(since))
        since = self.current_revision()
        self.ok("delete", f"/api/next/collections/{collection}/items/movie/{self.mine}")
        self.assertIn(("container_membership", collection, "upsert"), self.changes_since(since))
        since = self.current_revision()
        self.ok("post", "/api/next/bulk/delete", {"containerIds": [collection], "confirm": "delete-selected"})
        self.assertIn(("container", collection, "delete"), self.changes_since(since))


class PagedBootstrapTests(Case):
    def walk(self, path, key):
        seen, after = [], None
        while True:
            page = self.ok("get", f"{path}?limit=2" + (f"&after={after}" if after else ""))
            self.assertLessEqual(len(page[key]), 2)
            seen += [str(row["id"]) for row in page[key]]
            after = page["nextAfter"]
            if page["done"]:
                return seen, page

    def test_pages_hand_out_every_record_once(self):
        movies, _ = self.walk("/api/next/sync/bootstrap/movies", "movies")
        self.assertEqual(sorted(movies), sorted(self.live_ids("movies")))
        containers, _ = self.walk("/api/next/sync/bootstrap/containers", "containers")
        self.assertEqual(sorted(containers), sorted(self.live_ids("containers")))

    def test_pages_are_scoped_and_carry_members(self):
        page = self.get("media_viewer", "/api/next/sync/bootstrap/movies?limit=5000")
        ids = {str(row["id"]) for row in page["movies"]}
        self.assertIn(self.mine, ids)
        self.assertNotIn(self.theirs, ids)
        page = self.get("media_viewer", "/api/next/sync/bootstrap/containers?limit=1000")
        self.assertIn(self.mixed_box, {str(row["id"]) for row in page["containers"]})
        members = {str(row["movie_id"]) for row in page["containerMembership"]
                   if str(row["container_id"]) == self.mixed_box}
        self.assertEqual(members, {self.shared})


class MembershipCapTests(Case):
    def test_members_past_the_cap_arrive_on_a_later_page(self):
        whole = self.ok("get", "/api/next/sync/bootstrap/containers?limit=1000")
        seen, members, after = [], [], None
        with patch.object(na, "BOOTSTRAP_MEMBERSHIP_PAGE_CAP", 1):
            while True:
                page = self.ok(
                    "get", "/api/next/sync/bootstrap/containers?limit=1000" + (f"&after={after}" if after else "")
                )
                seen += [row["id"] for row in page["containers"]]
                members += page["containerMembership"]
                after = page["nextAfter"]
                if page["done"]:
                    break
        self.assertEqual(seen, [row["id"] for row in whole["containers"]])
        self.assertCountEqual(members, whole["containerMembership"])


class VisibilityMigrationTests(Case):
    def test_containers_alone_queue_the_republish(self):
        migration = Path(na.__file__).with_name("migrations_next") / "117_sync_visibility_republish.sql"
        self.add_container("empty", "collection")
        jobs = "SELECT count(*) AS n FROM background_jobs WHERE payload->>'migration' = '117'"
        # Rolled back: the database is shared with every later module.
        with self.db.transaction(force_rollback=True):
            self.db.execute("DELETE FROM background_jobs WHERE payload->>'migration' = '117'")
            self.db.execute("UPDATE movies SET deleted_at = now() WHERE deleted_at IS NULL")
            self.db.execute(migration.read_text(encoding="utf-8"))
            self.assertEqual(self.db.execute(jobs).fetchone()["n"], 1)


class DeletedContainerTests(Case):
    def test_website_does_not_show_a_box_set_deleted_in_an_app(self):
        self.tombstone("containers", self.mixed_box)
        listed = {str(row["id"]) for row in na.collection_container_preview_entities(self.db, limit=100000)}
        self.assertNotIn(self.mixed_box, listed)
        self.assertEqual(self.call("get", f"/api/next/containers/{self.mixed_box}").status_code, 404)
        detail = na.movie_container_entities(self.db, self.theirs)
        self.assertNotIn(self.mixed_box, {str(row["id"]) for row in detail})
        self.assertEqual(na.count_live(self.db, "containers"), len(self.live_ids("containers")))


class EditOwnAndGroupTests(Case):
    def patch_title(self, movie_id, permissions):
        with patch.object(self, "permissions_of", return_value=set(permissions)):
            return self.call("patch", f"/api/next/movies/{movie_id}", {"title": f"{self.prefix} web"}, role="media_fan")

    def test_edit_own_reaches_own_films_only(self):
        rights = ("collection.view", "collection.view_all", "collection.edit_own")
        self.assertEqual(self.patch_title(self.mine, rights).status_code, 200)
        self.assertEqual(self.patch_title(self.shared, rights).status_code, 403)

    def test_edit_group_reaches_shared_films_only(self):
        rights = ("collection.view", "collection.view_all", "collection.edit_group")
        self.assertEqual(self.patch_title(self.shared, rights).status_code, 200)
        self.assertEqual(self.patch_title(self.theirs, rights).status_code, 403)

    def test_the_page_is_told_whether_this_film_may_be_edited(self):
        rights = {"collection.view", "collection.view_all", "collection.edit_own"}
        for movie_id, expected in ((self.mine, True), (self.theirs, False)):
            with patch.object(self, "permissions_of", return_value=rights):
                detail = self.ok("get", f"/api/next/movies/{movie_id}", role="media_fan")["detail"]
            self.assertIs(detail["actions"]["canEdit"], expected)


class SeasonAndRefreshTests(Case):
    def test_a_deleted_season_reaches_the_discs_that_named_it(self):
        series = self.ok("post", "/api/next/series", {"title": f"{self.prefix} series"})
        series_id = series["series"]["id"]
        self.addCleanup(lambda: self.db.execute("DELETE FROM series WHERE id=%s", (series_id,)))
        season_id = str(self.db.execute(
            "INSERT INTO series_seasons (public_id, series_id, season_number) VALUES (%s, %s, 1) RETURNING id",
            (f"{self.prefix}-s1", series_id),
        ).fetchone()["id"])
        self.db.execute("UPDATE movies SET series_id=%s, media_type='SHOW' WHERE id=%s", (series_id, self.mine))
        self.db.execute(
            "INSERT INTO movie_seasons (movie_id, season_id, series_id, sort_order) VALUES (%s, %s, %s, 0)",
            (self.mine, season_id, series_id),
        )
        since = self.current_revision()
        self.ok("delete", f"/api/next/series/{series_id}/seasons/{season_id}")
        self.assertIn(("movie", self.mine, "upsert"), self.changes_since(since))

    def test_an_edit_made_during_a_box_set_refresh_stays(self):
        def lookup(conn, *args, **kwargs):
            self.db.execute(
                """UPDATE containers SET metadata = metadata || '{"mine": "kept", "poster_locked": true}'::jsonb
                   WHERE id=%s""",
                (self.mixed_box,),
            )
            return {"poster_url": "https://example.invalid/p.jpg"}

        with patch.object(na, "fetch_box_set_artwork_from_sources", side_effect=lookup):
            na.refresh_container_metadata(self.db, na.UUID(self.mixed_box), dry_run=False)
        metadata = self.db.execute("SELECT metadata FROM containers WHERE id=%s", (self.mixed_box,)).fetchone()["metadata"]
        self.assertEqual(metadata["mine"], "kept")
        self.assertNotIn("poster_url", metadata)

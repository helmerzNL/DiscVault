"""The web routes stay within the caller's part of the library.

Real roles from the migrations, real rows. Point `DATABASE_URL` at a database
with every migration applied; without it these skip.
"""

import io
import uuid
from unittest.mock import patch

from psycopg.types.json import Jsonb

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, na, needs_database


@needs_database
class LibraryAccessCase(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.addCleanup(self._cleanup_queued_jobs)
        self.mine = self.movie("mine", owner=self.member_id)
        self.theirs = self.movie("theirs", owner=self.other_id)
        self.shared = self.movie("shared", owner=self.other_id)
        self.group_id = self.make_group(self.member_id)
        self.share(self.group_id, self.shared)
        self.hidden_box = self.box("hidden", self.other_id, self.theirs)
        self.mixed_box = self.box("mixed", self.other_id, self.theirs, self.shared)

    _cleanup_groups = access.SyncAccessCase._cleanup_groups
    movie = access.SyncAccessCase.movie
    box = access.SyncAccessCase.box
    make_group = access.SyncAccessCase.make_group
    share = access.SyncAccessCase.share
    permissions_of = access.SyncAccessCase.permissions_of
    as_role = access.SyncAccessCase.as_role

    def call(self, role, method, path, **kwargs):
        with self.as_role(role):
            return self.client.open(path, method=method, **kwargs)

    def rows(self, sql, *params):
        with self.db.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def _cleanup_queued_jobs(self):
        """Refreshes and imports queue work; none of it may outlive its film."""
        self.rows(
            """DELETE FROM background_jobs
               WHERE payload->'requestedBy'->>'id' = ANY(%s) RETURNING id""",
            [self.member_id, self.other_id, self.owner_id],
        )

    def set_barcode(self, table, row_id):
        code = str(uuid.uuid4().int)[:13]
        self.rows(f"UPDATE {table} SET barcode=%s WHERE id=%s RETURNING id", code, row_id)
        return code

    def group_role(self, user_id, role):
        self.rows(
            """INSERT INTO media_group_members (group_id, user_id, role) VALUES (%s, %s, %s)
               ON CONFLICT (group_id, user_id) DO UPDATE SET role=EXCLUDED.role RETURNING role""",
            self.group_id, user_id, role,
        )

    def test_a_group_takes_only_films_its_manager_sees(self):
        self.group_role(self.member_id, "manager")
        path = f"/api/next/movies/{self.theirs}/media-groups/{self.group_id}"
        self.assertEqual(self.call("member_groups", "POST", path).status_code, 404)
        bulk = f"/api/next/bulk/media-groups/{self.group_id}/movies"
        refused = self.call("member_groups", "POST", bulk, json={"movieIds": [self.theirs]})
        self.assertEqual(refused.status_code, 404)
        allowed = self.call("member_groups", "POST", bulk, json={"movieIds": [self.mine]})
        self.assertEqual(allowed.status_code, 200, allowed.get_data(as_text=True))

    def test_a_manager_does_not_lower_a_group_owner(self):
        self.group_role(self.member_id, "manager")
        self.group_role(self.other_id, "owner")
        self.group_role(self.owner_id, "owner")
        path = f"/api/next/media-groups/{self.group_id}/members/{self.other_id}"
        self.assertEqual(self.call("member_groups", "PUT", path, json={"role": "member"}).status_code, 403)
        self.assertEqual(self.call("admin", "PUT", path, json={"role": "member"}).status_code, 200)

    def test_borrower_search_stays_within_shared_groups(self):
        def found(role):
            reply = self.call(role, "GET", f"/api/next/loans/borrowers/search?q={self.prefix}")
            return {item["id"] for item in reply.get_json()["borrowers"]}

        self.assertEqual(found("media_fan"), set())
        self.group_role(self.other_id, "member")
        self.assertEqual(found("media_fan"), {self.other_id})
        self.assertLessEqual({self.owner_id, self.other_id}, found("admin"))

    def test_a_barcode_outside_the_library_is_not_described(self):
        code = self.set_barcode("movies", self.theirs)
        reply = self.call("media_fan", "POST", "/api/next/import/movie", json={"barcode": code})
        self.assertEqual(reply.status_code, 409, reply.get_data(as_text=True))
        self.assertNotIn("theirs", reply.get_data(as_text=True))
        self.share(self.group_id, self.theirs)
        reply = self.call("media_fan", "POST", "/api/next/import/movie", json={"barcode": code})
        self.assertEqual(reply.get_json()["state"], "already_exists")

    def test_a_box_set_lookup_by_barcode_is_scoped(self):
        code = self.set_barcode("containers", self.hidden_box)
        reply = self.call("media_fan", "GET", f"/api/next/containers/lookup?barcode={code}")
        self.assertFalse(reply.get_json()["found"])
        reply = self.call("admin", "GET", f"/api/next/containers/lookup?barcode={code}")
        self.assertTrue(reply.get_json()["found"])

    def test_importing_a_set_leaves_someone_elses_set_alone(self):
        for box_id, expected_new in ((self.mixed_box, False), (self.hidden_box, True)):
            code = self.set_barcode("containers", box_id)
            members = "SELECT movie_id::text AS id FROM container_movies WHERE container_id=%s ORDER BY 1"
            before = self.rows(members, box_id)
            body = {
                "importMode": "box-set",
                "barcode": code,
                "boxSetProposal": {"title": f"{self.prefix} set", "barcode": code},
                "boxSetMembers": [{"title": f"{self.prefix} one"}, {"title": f"{self.prefix} two"}],
            }
            reply = self.call("media_fan", "POST", "/api/next/import/movie", json=body)
            self.assertLess(reply.status_code, 300, reply.get_data(as_text=True))
            self.assertEqual(reply.get_json()["state"] == "box_set_created", expected_new)
            self.assertEqual(self.rows(members, box_id), before)
            self.assertNotIn(self.theirs, reply.get_data(as_text=True))

    def test_a_filmography_marks_only_visible_films(self):
        tmdb = {name: str(uuid.uuid4().int)[:9] for name in ("mine", "theirs")}
        for name, identifier in tmdb.items():
            self.rows(
                """INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)
                   VALUES (%s, 'tmdb', 'movie_id', %s) RETURNING movie_id""",
                getattr(self, name), identifier,
            )
        metadata = {"filmography": [{"tmdbId": value, "title": key} for key, value in tmdb.items()]}
        actor = {"id": self.member_id, "role": "media_fan", "permissions": sorted(self.permissions_of("media_fan"))}
        with na.connect() as conn:
            entries = na.person_filmography_entities(conn, metadata, actor=actor)
        marked = {entry["title"]: bool(entry.get("in_collection")) for entry in entries}
        self.assertEqual(marked, {"mine": True, "theirs": False})

    def test_film_details_name_only_the_callers_groups(self):
        other_group = self.make_group(self.other_id)
        self.share(other_group, self.shared)
        reply = self.call("media_fan", "GET", f"/api/next/movies/{self.shared}")
        names = [group["id"] for group in reply.get_json()["detail"]["mediaGroups"]]
        self.assertEqual(names, [self.group_id])

    def test_settings_need_the_admin_right(self):
        self.assertEqual(self.call("media_viewer", "GET", "/api/next/settings").status_code, 403)
        self.assertEqual(self.call("admin", "GET", "/api/next/settings").status_code, 200)
        self.assertEqual(self.call("media_viewer", "GET", "/api/next/digital-items").status_code, 200)

    def test_refreshing_needs_the_right_to_edit(self):
        path = f"/api/next/movies/{self.shared}/metadata/jobs"
        self.assertEqual(self.call("media_editor", "POST", path, json={}).status_code, 201)
        with patch.object(na, "actor_can_edit_visible_movie", return_value=False):
            self.assertEqual(self.call("media_editor", "POST", path, json={}).status_code, 403)

    def job(self, requester, *, job_type, **payload):
        row = self.rows(
            "INSERT INTO background_jobs (job_type, status, payload, result) VALUES (%s, 'completed', %s, %s) RETURNING id",
            job_type,
            Jsonb({"requestedBy": {"id": requester}, **payload}),
            Jsonb({"persistence": {"movies": []}}),
        )[0]
        job_id = str(row["id"])
        self.addCleanup(self.rows, "DELETE FROM background_jobs WHERE id=%s RETURNING id", job_id)
        return job_id

    def test_jobs_and_import_results_are_the_requesters(self):
        kind = na.PLUGIN_EXECUTION_JOB_TYPE
        theirs = self.job(self.other_id, job_type=kind, entrypoint="import_source", pluginId="x")
        mine = self.job(self.member_id, job_type=kind, entrypoint="import_source", pluginId="x")
        # No seeded role below admin imports; a custom role may.
        importer = self.permissions_of("media_editor") | {"collection.import"}
        with patch.object(self, "permissions_of", return_value=importer):
            reply = self.call("media_editor", "GET", "/api/next/jobs")
            listed = {job["id"] for job in reply.get_json()["jobs"]}
            self.assertIn(mine, listed)
            self.assertNotIn(theirs, listed)
            self.assertEqual(self.call("media_editor", "GET", f"/api/next/jobs/{theirs}").status_code, 404)
            self.assertEqual(self.call("media_editor", "GET", f"/api/next/jobs/{mine}").status_code, 200)
            undo = {"confirm": "rollback-import"}
            path = "/api/next/import/jobs/{}/rollback"
            refused = self.call("media_editor", "POST", path.format(theirs), json=undo)
            self.assertEqual(refused.status_code, 403)
            allowed = self.call("media_editor", "POST", path.format(mine), json=undo)
            self.assertEqual(allowed.status_code, 200, allowed.get_data(as_text=True))
        self.assertEqual(self.call("admin", "GET", f"/api/next/jobs/{theirs}").status_code, 200)

    def test_a_narrow_token_of_an_admin_sees_only_its_own_jobs(self):
        theirs = self.job(self.other_id, job_type=na.METADATA_REFRESH_JOB_TYPE)
        token = {"permissionKeys": ["metadata.refresh_one"]}
        with self.as_role("admin", token=token):
            listed = {job["id"] for job in self.client.get("/api/next/jobs").get_json()["jobs"]}
            self.assertNotIn(theirs, listed)
            self.assertEqual(self.client.get(f"/api/next/jobs/{theirs}").status_code, 404)
        wide = {"permissionKeys": ["admin.view_jobs"]}
        with self.as_role("admin", token=wide):
            self.assertEqual(self.client.get(f"/api/next/jobs/{theirs}").status_code, 200)

    def test_a_bulk_refresh_token_reads_its_own_backfill_jobs(self):
        token = {"permissionKeys": ["metadata.refresh_bulk"]}
        for kind in (na.MOVIE_ORIGIN_BACKFILL_JOB_TYPE, na.MOVIE_RATING_VOTES_BACKFILL_JOB_TYPE):
            mine = self.job(self.owner_id, job_type=kind)
            with self.as_role("admin", token=token):
                with patch.object(na, "job_requester_scope", return_value=self.owner_id):
                    reply = self.client.get(f"/api/next/jobs/{mine}")
            self.assertEqual(reply.status_code, 200, reply.get_data(as_text=True))

    def test_hidden_films_stay_hidden_from_a_token_without_the_source_right(self):
        granted = self.permissions_of("media_viewer") | {"digital_sources.view"}
        for token, filtered in (
            ({"permissionKeys": ["collection.view"]}, True),
            ({"permissionKeys": ["digital_sources.view"]}, False),
        ):
            with patch.object(self, "permissions_of", return_value=granted):
                with self.as_role("media_viewer", token=token):
                    with patch.object(na, "digital_item_entities", return_value=[]) as listed:
                        reply = self.client.get("/api/next/digital-items")
            self.assertEqual(reply.status_code, 200, reply.get_data(as_text=True))
            self.assertEqual(listed.call_args.kwargs["actor"] is not None, filtered)

    def test_an_upload_is_checked_before_it_is_stored(self):
        with patch.object(na, "store_import_upload") as store:
            reply = self.call(
                "media_viewer", "POST", "/api/next/import/source/upload",
                data={"file": (io.BytesIO(b"title\nx\n"), "films.csv")}, content_type="multipart/form-data",
            )
        self.assertEqual(reply.status_code, 403)
        store.assert_not_called()

    def test_the_ai_log_shows_ones_own_entries(self):
        for user_id in (self.member_id, self.other_id):
            self.rows(
                """INSERT INTO audit_events (event_type, category, actor_user_id, summary)
                   VALUES ('mcp.test', 'mcp', %s, %s) RETURNING id""",
                user_id, f"{self.prefix} {user_id}",
            )
        self.addCleanup(self.rows, "DELETE FROM audit_events WHERE summary LIKE %s RETURNING id", f"{self.prefix}%")

        def seen(role):
            with patch.object(na, "require_any_next_permission", return_value={"id": self.member_id, "role": role}):
                logs = self.client.get("/api/next/mcp/logs?limit=100").get_json()["logs"]
            return {entry["message"].split()[-1] for entry in logs if entry["message"].startswith(self.prefix)}

        self.assertEqual(seen("media_fan"), {self.member_id})
        self.assertEqual(seen("admin"), {self.member_id, self.other_id})

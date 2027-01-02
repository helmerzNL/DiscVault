"""Access to the operations overview.

Real roles from the migrations, real rows. Point `DATABASE_URL` at a database
with every migration applied; without it these skip.
"""

import json

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, na, needs_database

PATH = "/api/next/admin/operations"


@needs_database
class OperationsOverviewAccessTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.member_id = self._make_user("member")
        # Without artwork or barcode, so the collection health lists include it.
        self.film = self.movie("another members film", owner=self.other_id)
        self.title = self.value("SELECT title FROM movies WHERE id=%s", self.film)
        self.addCleanup(self._cleanup_activity)
        self.other_job = self.job(self.other_id)
        self.own_job = self.job(self.member_id)
        self.value(
            """INSERT INTO audit_events (event_type, category, actor_username, target_type, target_id, summary)
               VALUES ('metadata.refreshed', 'metadata', %s, 'movie', %s, %s) RETURNING id""",
            f"{self.prefix}-other", self.film, f"{self.prefix} refreshed",
        )

    movie = access.SyncAccessCase.movie
    permissions_of = access.SyncAccessCase.permissions_of
    as_role = access.SyncAccessCase.as_role

    def _cleanup_activity(self):
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM background_jobs WHERE payload->>'marker'=%s", (self.prefix,))
            cur.execute("DELETE FROM audit_events WHERE summary LIKE %s", (f"{self.prefix}%",))

    def value(self, statement, *params):
        with self.db.cursor() as cur:
            cur.execute(statement, params)
            return str(next(iter(cur.fetchone().values())))

    def job(self, requested_by):
        return self.value(
            """INSERT INTO background_jobs (job_type, status, requested_by, payload)
               VALUES ('metadata.refresh', 'completed', %s, %s) RETURNING id""",
            requested_by, json.dumps({"marker": self.prefix}),
        )

    def refused(self, block):
        with block:
            resp = self.client.get(PATH)
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        body = resp.get_data(as_text=True)
        for private in (self.film, self.title, self.other_job):
            self.assertNotIn(private, body)

    def overview(self, block):
        with block:
            resp = self.client.get(PATH)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:500])
        return resp.get_json()["operations"]

    def job_ids(self, overview):
        return {str(job["id"]) for jobs in overview["jobs"].values() for job in jobs}

    def audit_summaries(self, overview):
        return {event["summary"] for events in overview["audit"].values() for event in events}

    def listed_films(self, overview):
        return {str(row["id"]) for row in overview["collectionHealth"]["issues"]["missingMoviePosters"]}

    def test_member_roles(self):
        for role in ("media_viewer", "media_fan", "media_editor"):
            with self.subTest(role=role):
                self.refused(self.as_role(role))

    def test_personal_list_token(self):
        for role in ("media_viewer", "admin"):
            with self.subTest(role=role):
                self.refused(self.as_role(role, token={"permissionKeys": ["watchlist.manage"]}))

    def test_custom_role(self):
        self.refused(
            self.actor(
                user_id=self.member_id,
                role="custom",
                permissions=("admin.view_settings", "collection.view"),
            )
        )

    def test_settings_token(self):
        self.refused(self.as_role("admin", token={"permissionKeys": ["admin.view_settings"]}))

    def test_administrators(self):
        for role in ("owner", "admin"):
            with self.subTest(role=role):
                overview = self.overview(self.as_role(role))
                self.assertIn(self.film, self.listed_films(overview))
                self.assertLessEqual({self.own_job, self.other_job}, self.job_ids(overview))
                self.assertIn(f"{self.prefix} refreshed", self.audit_summaries(overview))

    def test_narrowed_administrator_token(self):
        overview = self.overview(
            self.as_role("admin", token={"permissionKeys": ["admin.view_settings", "collection.view"]})
        )
        self.assertIn(self.film, self.listed_films(overview))
        self.assertEqual(self.audit_summaries(overview), set())
        self.assertIn(self.own_job, self.job_ids(overview))
        self.assertNotIn(self.other_job, self.job_ids(overview))
        self.assertEqual(overview["health"]["jobCounts"], {"completed": 1})

    def test_sign_in_off(self):
        overview = self.overview(self.actor(auth_enabled=False))
        self.assertIn(self.film, self.listed_films(overview))
        self.assertIn(self.other_job, self.job_ids(overview))

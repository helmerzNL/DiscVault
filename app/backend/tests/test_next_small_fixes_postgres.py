"""Small fixes that only a real database can show.

Point `DATABASE_URL` at a database with every migration applied; without it these
skip.
"""

import os
import sys
import uuid
from datetime import date, timedelta

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_metadata

from .sync_wizard_support import WizardCase, na, needs_database


@needs_database
class SmallFixesTestCase(WizardCase):
    def run_sql(self, sql, *params):
        with self.db.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def call(self, method, url, permissions, **kwargs):
        with self.actor(permissions=permissions):
            return getattr(self.client, method)(url, **kwargs)

    def assert_status(self, response, status):
        self.assertEqual(response.status_code, status, response.get_data().decode("utf-8", "replace"))

    def enable_loans(self):
        na.set_app_setting_value(self.db, "loans_system_enabled", True)
        self.addCleanup(na.set_app_setting_value, self.db, "loans_system_enabled", False)

    def test_invalid_dates_are_refused(self):
        self.enable_loans()
        movie = self.make_movie()
        perms = ("watchlist.manage", "collection.view", "collection.view_all")
        for url, body in (
            (f"/api/next/movies/{movie}/watched", {"watchedAt": "yesterday"}),
            (f"/api/next/movies/{movie}/loans", {"borrowerName": "A", "dueAt": "2026-13-40"}),
        ):
            self.assert_status(self.call("post", url, perms, json=body), 400)

    def test_a_disc_is_lent_once_at_a_time(self):
        movie = self.make_movie()
        perms = ("watchlist.manage", "collection.view", "collection.view_all")
        url = f"/api/next/movies/{movie}/loans"
        self.enable_loans()
        first = self.call("post", url, perms, json={"borrowerName": "A", "dueAt": "2026-12-31"})
        self.assert_status(first, 201)
        self.assert_status(self.call("post", url, perms, json={"borrowerName": "B"}), 409)
        loan_id = first.get_json()["loan"]["id"]
        self.assert_status(self.call("post", f"/api/next/loans/{loan_id}/return", perms), 200)
        self.assert_status(self.call("post", url, perms, json={"borrowerName": "B"}), 201)

    def test_watch_count_passes_fifty(self):
        movie = self.make_movie()
        self.run_sql(
            "INSERT INTO watch_history (user_id, movie_id, watched_at, snapshot) "
            "SELECT %s, %s, now() - g * interval '1 day', '{}'::jsonb FROM generate_series(1, 53) g",
            self.owner_id,
            movie,
        )
        state = na.personal_movie_state(self.db, uuid.UUID(movie), self.owner_id)
        self.assertEqual(state["watchCount"], 53)
        self.assertEqual(len(state["history"]), 50)

    def test_a_title_without_a_year_relinks_only_when_it_is_unambiguous(self):
        first = self.make_movie("twin")
        snapshot = {"title": f"{self.prefix} twin"}
        self.assertEqual(str(na.personal_list_snapshot_match_movie(self.db, snapshot)), first)
        self.make_movie("twin")
        self.assertIsNone(na.personal_list_snapshot_match_movie(self.db, snapshot))

    def test_empty_box_sets_are_counted_over_all_of_them(self):
        before = na.admin_operations_container_summary(self.db)["counts"]
        for index in range(20):
            self.make_container(f"empty-{index}")
        after = na.admin_operations_container_summary(self.db)["counts"]
        self.assertEqual(after["emptyBoxSets"] - before["emptyBoxSets"], 20)
        self.assertEqual(after["missingBoxSetBarcodes"] - before["missingBoxSetBarcodes"], 20)

    def test_a_film_in_a_collection_and_its_vault_counts_once(self):
        movie = self.make_movie()
        self.run_sql("UPDATE movies SET estimated_value=10, estimated_value_currency='EUR' WHERE id=%s", movie)
        ids = {}
        for kind in ("collection", "vault"):
            ids[kind] = self.run_sql(
                "INSERT INTO containers (public_id, title, container_type) VALUES (%s, %s, %s) RETURNING id",
                f"{self.prefix}-{kind}",
                f"{self.prefix} {kind}",
                kind,
            )[0]["id"]
        self.run_sql("INSERT INTO container_movies (container_id, movie_id) VALUES (%s, %s)", ids["vault"], movie)
        for item_type, item_id in (("movie", movie), ("vault", ids["vault"])):
            self.run_sql(
                "INSERT INTO collection_items (collection_id, item_type, item_id) VALUES (%s, %s, %s)",
                ids["collection"],
                item_type,
                item_id,
            )
        value = na.compute_collection_value(
            self.db,
            movie_where="m.id=%s",
            movie_params=[movie],
            container_where="c.id = ANY(%s)",
            container_params=[list(ids.values())],
            exchange_rates={"EUR": 1.0},
        )
        self.assertEqual(value["scopes"]["collections"][0]["total"], "10.00")

    def test_value_history_keeps_the_newest_days(self):
        self.run_sql(
            "INSERT INTO collection_value_snapshots (user_id, scope_type, captured_on, base_currency, total_value,"
            " by_currency, priced_count, unpriced_count) "
            "SELECT %s, 'total', current_date - g, 'EUR', g, '{}'::jsonb, 0, 0 FROM generate_series(0, 4) g",
            self.owner_id,
        )
        series = na.collection_value_history(self.db, user_id=self.owner_id, limit=2)
        today = date.today()
        self.assertEqual(
            [point["capturedOn"] for point in series],
            [(today - timedelta(days=1)).isoformat(), today.isoformat()],
        )

    def test_an_empty_string_clears_a_series_field_and_absence_keeps_it(self):
        series_id = self.run_sql(
            "INSERT INTO series (public_id, title, sort_title, overview, start_year) "
            "VALUES (%s, %s, %s, 'text', '1999') RETURNING id",
            f"{self.prefix}-series",
            f"{self.prefix} series",
            f"{self.prefix} series",
        )[0]["id"]
        response = self.call("patch", f"/api/next/series/{series_id}", ("containers.edit",), json={"overview": ""})
        self.assert_status(response, 200)
        row = self.run_sql("SELECT overview, start_year FROM series WHERE id=%s", series_id)[0]
        self.assertEqual((row["overview"], row["start_year"]), (None, "1999"))

    def test_a_pin_belongs_to_the_film_that_set_it(self):
        first, second = self.make_movie("a"), self.make_movie("b")
        asset = self.run_sql(
            "INSERT INTO media_assets (id, kind, variant, storage_backend, storage_key, sha256, metadata)"
            " VALUES (%s, 'poster', 'original', 'local', %s, %s, '{}') RETURNING id",
            str(uuid.uuid4()),
            f"{self.prefix}/poster.jpg",
            uuid.uuid4().hex * 2,
        )[0]["id"]
        self.addCleanup(self.run_sql, "DELETE FROM media_assets WHERE id=%s", asset)
        for movie in (first, second):
            self.run_sql(
                "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary) "
                "VALUES ('movie', %s, %s, 'poster', true)",
                movie,
                asset,
            )

        def locked(movie):
            return next_metadata.has_locked_primary_media(self.db, movie_id=uuid.UUID(movie), kind="poster")

        with self.db.cursor() as cur:
            na.apply_movie_pin_marker_stores(cur, uuid.UUID(first), {"poster": True})
        self.assertTrue(locked(first))
        self.assertFalse(locked(second))
        with self.db.cursor() as cur:
            na.apply_movie_pin_marker_stores(cur, uuid.UUID(second), {"poster": True})
            na.apply_movie_pin_marker_stores(cur, uuid.UUID(first), {"poster": False})
        self.assertFalse(locked(first))
        self.assertTrue(locked(second))

    def test_the_download_copy_of_an_export_is_removed(self):
        response = self.call("get", "/api/next/backup/export", ("admin.backup", "collection.export_functional"))
        self.assert_status(response, 200)
        self.assertTrue(response.data.startswith(b"PK"))
        response.close()
        self.assertEqual([p.name for p in self.backup_dir.rglob("*") if p.is_file()], [])

    def test_public_api_update_refuses_a_taken_box_set_barcode(self):
        barcode = str(uuid.uuid4().int)[:13]
        taken, other = self.make_container("taken"), self.make_container("other")
        self.run_sql("UPDATE containers SET barcode=%s WHERE id=%s", barcode, taken)
        response = self.call(
            "patch", f"/api/next/api/v1/containers/{other}", ("api.write",), json={"barcode": barcode}
        )
        self.assert_status(response, 409)

    def test_the_text_false_is_false(self):
        box = self.make_container()
        response = self.call(
            "put", f"/api/next/containers/{box}/artwork-locks", ("containers.edit",), json={"poster": "false"}
        )
        self.assert_status(response, 200)
        self.assertEqual(response.get_json()["artworkLocks"], {"poster_locked": False})

    def test_a_second_invitation_carries_its_role_and_accepting_keeps_membership(self):
        group = self.run_sql(
            "INSERT INTO media_groups (id, public_id, name, created_by) VALUES (%s, %s, %s, %s) RETURNING id",
            str(uuid.uuid4()),
            f"{self.prefix}-group",
            f"{self.prefix} group",
            self.owner_id,
        )[0]["id"]
        self.addCleanup(self.run_sql, "DELETE FROM media_groups WHERE id=%s", group)
        url = f"/api/next/media-groups/{group}/invites"
        body = {"username": f"{self.prefix}-other"}
        for role in ("member", "manager"):
            self.assert_status(self.call("post", url, ("groups.invite",), json={**body, "role": role}), 201)
        invites = self.run_sql("SELECT id, metadata FROM media_group_invites WHERE group_id=%s", group)
        self.assertEqual([row["metadata"]["role"] for row in invites], ["manager"])
        self.run_sql(
            "INSERT INTO media_group_members (group_id, user_id, role) VALUES (%s, %s, 'member')",
            group,
            self.other_id,
        )
        with self.actor(user_id=self.other_id, permissions=()):
            self.assert_status(self.client.post(f"/api/next/media-groups/invites/{invites[0]['id']}/accept"), 200)
        role = self.run_sql(
            "SELECT role FROM media_group_members WHERE group_id=%s AND user_id=%s", group, self.other_id
        )[0]["role"]
        self.assertEqual(role, "member")

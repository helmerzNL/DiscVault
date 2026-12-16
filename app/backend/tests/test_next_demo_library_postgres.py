"""The demo library against PostgreSQL: load, reload, removal and the two gates.

The CI database is shared with every other module, so it is not empty. The tests
of what a load does therefore patch the emptiness check away, and the test of the
check itself puts its own film in and runs it for real.
"""

import contextlib
import os
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None
    dict_row = None

try:
    from app.backend import next_app as na
    from app.backend import next_demo_library as demo
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"app", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        import next_app as na
        import next_demo_library as demo
    except ModuleNotFoundError as inner:
        if inner.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
            raise
        na = None
        demo = None

DATABASE_URL = os.environ.get("DATABASE_URL")
HAVE_DATABASE = bool(DATABASE_URL and psycopg is not None and na is not None)
ROUTE = "/api/next/admin/demo-library"


@unittest.skipUnless(HAVE_DATABASE, "PostgreSQL test database is not configured")
class DemoLibraryPostgresTests(unittest.TestCase):
    def setUp(self):
        self.client = na.app.test_client()
        env = patch.dict(os.environ, {"MobileAppReview": "True"})
        env.start()
        self.addCleanup(env.stop)
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.prefix = f"demo-test-{uuid.uuid4().hex[:8]}"
        self.owner_id = self._make_user("owner")
        self.reviewer_id = self._make_user("reviewer")
        self.data = demo.load_data()
        self.assertEqual(self._count("app_settings", "key=%s", demo.SETTING_KEY), 0)
        self.addCleanup(self._cleanup)

    # -- helpers -------------------------------------------------------------

    def _make_user(self, label):
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO users (username) VALUES (%s) RETURNING id", (f"{self.prefix}-{label}",))
            return str(cur.fetchone()["id"])

    def _cleanup(self):
        with self.actor(), patch.dict(os.environ, {"MobileAppReview": "True"}):
            self.client.put(ROUTE, json={"enabled": False})
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{self.prefix}%",))
            cur.execute("DELETE FROM users WHERE username LIKE %s", (f"{self.prefix}%",))

    @contextlib.contextmanager
    def actor(self, user_id=None, role="owner", permissions=("*",)):
        who = {"id": user_id or self.owner_id, "username": f"{self.prefix}-{role}"}
        with patch.object(na, "next_auth_effective_enabled", return_value=True), patch.object(
            na, "next_auth_current_user", side_effect=lambda *_a, **_k: dict(who)
        ), patch.object(na, "next_user_primary_role", return_value=role), patch.object(
            na, "next_user_permission_keys", return_value=set(permissions)
        ):
            yield

    def switch(self, enabled, *, empty=True):
        with self.actor():
            if not empty:
                return self.client.put(ROUTE, json={"enabled": enabled})
            with patch.object(demo, "blockers", return_value={}):
                return self.client.put(ROUTE, json={"enabled": enabled})

    def _count(self, table, where="TRUE", *params):
        with self.db.cursor() as cur:
            cur.execute(f"SELECT COUNT(*)::int AS n FROM {table} WHERE {where}", params)  # table: caller literal
            return cur.fetchone()["n"]

    def _demo_counts(self):
        marked = "metadata->>'demo_library'='true'"
        return {
            "movies": self._count("movies", marked),
            "containers": self._count("containers", marked),
            "people": self._count("people", marked),
            "locations": self._count("locations", marked),
            "groups": self._count("media_groups", marked),
            "tags": self._count("tags", "user_id=%s", self.reviewer_id),
            "history": self._count("watch_history", "user_id=%s", self.reviewer_id),
            "watchlist": self._count("watchlist_items", "user_id=%s", self.reviewer_id),
            "wishlist": self._count("wishlist_items", "user_id=%s", self.reviewer_id),
            "loans": self._count("loans", "user_id=%s", self.reviewer_id),
        }

    def _a_demo_movie(self):
        with self.db.cursor() as cur:
            cur.execute("SELECT id FROM movies WHERE metadata->>'demo_library'='true' ORDER BY title LIMIT 1")
            return str(cur.fetchone()["id"])

    # -- the gates -------------------------------------------------------------

    def test_without_the_variable_the_routes_do_not_exist(self):
        with patch.dict(os.environ, {"MobileAppReview": ""}), self.actor():
            self.assertEqual(self.client.get(ROUTE).status_code, 404)
            self.assertEqual(self.client.put(ROUTE, json={"enabled": True}).status_code, 404)
        self.assertEqual(self._demo_counts()["movies"], 0)

    def test_a_regular_account_cannot_use_the_switch(self):
        with self.actor(self.reviewer_id, role="media_viewer", permissions=("collection.view",)):
            self.assertEqual(self.client.put(ROUTE, json={"enabled": True}).status_code, 403)
        self.assertEqual(self._demo_counts()["movies"], 0)

    def test_a_server_with_a_film_is_refused(self):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (public_id, title, deleted_at) VALUES (%s, %s, now())",
                (f"{self.prefix}-own", f"{self.prefix} own film"),
            )
        response = self.switch(True, empty=False)
        self.assertEqual(response.status_code, 409, response.get_json())
        self.assertEqual(self._demo_counts()["movies"], 0)
        self.assertEqual(self._count("app_settings", "key=%s", demo.SETTING_KEY), 0)

    # -- load, reload, remove --------------------------------------------------

    def test_loading_twice_adds_nothing_the_second_time(self):
        first = self.switch(True)
        self.assertEqual(first.status_code, 200, first.get_json())
        counts = self._demo_counts()
        self.assertEqual(counts["movies"], len(self.data["films"]))
        self.assertEqual(counts["containers"], len(self.data["boxSets"]))
        self.assertEqual(counts["wishlist"], len(self.data["wishlist"]))
        self.assertEqual(counts["loans"], len(self.data["loans"]))
        self.assertGreater(counts["history"], 0)
        self.assertGreater(counts["tags"], 0)

        second = self.switch(True)
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(second.get_json()["newAccounts"], 0)
        self.assertEqual(self._demo_counts(), counts)

    def test_switching_on_again_gives_a_later_account_its_lists(self):
        self.switch(True)
        late = self._make_user("late")
        self.assertEqual(self._count("wishlist_items", "user_id=%s", late), 0)
        self.assertEqual(self.switch(True).get_json()["newAccounts"], 1)
        self.assertEqual(self._count("wishlist_items", "user_id=%s", late), len(self.data["wishlist"]))

    def test_removal_takes_what_was_added_and_nothing_else(self):
        before = self._demo_counts()
        self.switch(True)
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (public_id, title) VALUES (%s, %s) RETURNING id",
                (f"{self.prefix}-added", f"{self.prefix} added later"),
            )
            added = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO wishlist_items (user_id, title) VALUES (%s, %s)",
                (self.reviewer_id, f"{self.prefix} own wish"),
            )
        response = self.switch(False)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self._demo_counts(), {**before, "wishlist": 1})
        self.assertEqual(self._count("movies", "id=%s", added), 1)

    def test_it_can_be_loaded_again_after_removal(self):
        self.switch(True)
        self.switch(False)
        response = self.switch(True)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self._demo_counts()["movies"], len(self.data["films"]))

    # -- what the loaded library may and may not do ----------------------------

    def test_a_regular_account_sees_the_demo_films(self):
        self.switch(True)
        movie_id = self._a_demo_movie()
        with self.actor(self.reviewer_id, role="media_viewer", permissions=("collection.view",)):
            listed = self.client.get("/api/next/movies?limit=1000")
            detail = self.client.get(f"/api/next/movies/{movie_id}")
        self.assertEqual(listed.status_code, 200, listed.get_json())
        self.assertGreaterEqual(len(listed.get_json()["items"]), len(self.data["films"]))
        self.assertEqual(detail.status_code, 200, detail.get_json())

    def test_a_demo_film_is_never_looked_up(self):
        self.switch(True)
        movie_id = self._a_demo_movie()
        with na.connect() as conn:
            result = na.refresh_movie_metadata(conn, movie_id, dry_run=False)
        self.assertEqual(result["skipped"], "demo_library")

    def test_a_demo_cover_is_served(self):
        self.switch(True)
        name = self.data["films"][0]["poster"]
        with self.actor(self.reviewer_id, role="media_viewer", permissions=("collection.view",)):
            response = self.client.get(f"{demo.COVER_PATH}{name}.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        response.close()


if __name__ == "__main__":
    unittest.main()

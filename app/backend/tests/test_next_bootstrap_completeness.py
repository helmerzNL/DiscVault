"""A bootstrap that is not complete has to say so.

The sync contract calls `GET /api/next/sync/bootstrap` a *complete snapshot*
(`docs/discvault-sync-server-opdracht.md`: "volledige snapshot"). It was not
necessarily one. `limit` defaults to 1000 and caps the movies, containers,
membership, identifiers and credits, and the response carried nothing about it
-- so a collection above a thousand films returned a well-formed, short list,
and a client had no way to tell that apart from having everything.

That is the inversion worth holding on to. PERF-04 filed this under *unbounded*
responses being too large. The caps were already there; the danger was the
opposite one, and quieter: the answer was too **small** and looked complete. A
client syncing at the stated ~10,000-title target would have been missing most
of the library with nothing to indicate it.

The fix is not a smaller answer or a larger one. It is an honest one:
`complete` says whether anything was cut, and `collections` says which list and
at what cap, so a client that cannot trust the snapshot knows exactly which part
to distrust.

**Nothing about the payload changed.** Both fields are additive, the caps are
untouched, and a client that reads neither receives exactly what it received
before.
"""

import os
import sys
import unittest
import uuid
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None
    dict_row = None

DATABASE_URL = os.environ.get("DATABASE_URL")

try:
    from app.backend import next_app
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    next_app = None


@unittest.skipUnless(
    DATABASE_URL and psycopg is not None and next_app is not None,
    "PostgreSQL test database is not configured",
)
class BootstrapCompletenessTests(unittest.TestCase):
    PREFIX = "bootstrap-probe-"
    COUNT = 4

    @classmethod
    def setUpClass(cls):
        cls.app = next_app.create_app()

    def setUp(self):
        self.tag = f"{self.PREFIX}{uuid.uuid4().hex[:8]}-"
        self.client = self.app.test_client()
        self.addCleanup(self._cleanup)
        with self._connect() as conn:
            with conn.cursor() as cur:
                for index in range(self.COUNT):
                    cur.execute(
                        "INSERT INTO movies (public_id, title, sort_title, year) "
                        "VALUES (gen_random_uuid()::text, %s, %s, 2001)",
                        (f"{self.tag}{index:02d}", f"{self.tag}{index:02d}"),
                    )
            conn.commit()

    def _connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row)

    def _cleanup(self):
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{self.PREFIX}%",))
            conn.commit()

    def _bootstrap(self, **params):
        query = "&".join(f"{key}={value}" for key, value in params.items())
        response = self.client.get(f"/api/next/sync/bootstrap?{query}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def test_a_cut_snapshot_reports_itself_incomplete(self):
        # The defect, stated directly: this response used to be indistinguishable
        # from a complete one.
        payload = self._bootstrap(limit=1)
        self.assertFalse(payload["complete"])
        self.assertTrue(payload["collections"]["movies"]["truncated"])
        self.assertEqual(len(payload["payload"]["movies"]), 1)

    def test_a_whole_snapshot_reports_itself_complete(self):
        payload = self._bootstrap(limit=5000)
        self.assertTrue(payload["complete"])
        self.assertFalse(payload["collections"]["movies"]["truncated"])

    def test_the_cap_that_bit_is_named_with_its_value(self):
        # "Something was cut" is not actionable; which list, and at what cap, is.
        payload = self._bootstrap(limit=2)
        movies = payload["collections"]["movies"]
        self.assertEqual(movies["limit"], 2)
        self.assertTrue(movies["truncated"])

    def test_every_capped_collection_is_accounted_for(self):
        # A collection that is capped but missing from this block is exactly the
        # silent truncation this change removes, one level down.
        collections = self._bootstrap()["collections"]
        self.assertEqual(
            set(collections),
            {
                "movies",
                "containers",
                "containerMembership",
                "movieIdentifiers",
                "moviePeople",
                # The user's own images. Capped by *owning entity* rather than
                # by picture -- the list is short per entity and the cap counts
                # entities -- but capped all the same, so it is named here.
                "ownImages",
                "movieCustomValues",
            },
        )
        for name, entry in collections.items():
            self.assertIsInstance(entry["limit"], int, name)
            self.assertIsInstance(entry["truncated"], bool, name)

    def test_the_deliberately_unbounded_collections_are_not_claimed_as_capped(self):
        # `locations` is unbounded on purpose -- sync-contract §4c, since a
        # movie's location_id is meaningless without the row it points at.
        # Listing it as capped would invite a client to page something that has
        # no pages, and truncating it would reintroduce the unresolvable ids
        # that rule exists to remove.
        collections = self._bootstrap()["collections"]
        for name in ("locations", "series", "seriesSeasons", "settings"):
            self.assertNotIn(name, collections)

    def test_the_payload_shape_is_unchanged(self):
        # Both new fields sit beside the payload rather than inside it, so a
        # client that reads neither is exactly where it was.
        payload = self._bootstrap()
        self.assertIn("payload", payload)
        self.assertIn("movies", payload["payload"])
        self.assertNotIn("complete", payload["payload"])
        self.assertNotIn("collections", payload["payload"])

    def test_the_returned_rows_never_include_the_probe_row(self):
        # `truncated` is answered by fetching one row past the cap. That row is
        # a signal, not data, and handing it to the client would make every
        # capped list one longer than it asked for.
        payload = self._bootstrap(limit=2)
        self.assertEqual(len(payload["payload"]["movies"]), 2)

    def test_movie_custom_value_pages_continue_by_uuid_without_splitting_sets(self):
        before = self.client.get("/api/next/sync/state?counts=1").get_json()["counts"]
        field_ids = [uuid.uuid4(), uuid.uuid4()]
        self.addCleanup(self._cleanup_fields, field_ids)
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM movies WHERE title LIKE %s ORDER BY id",
                (f"{self.tag}%",),
            )
            first, tombstone, second, _ = [row["id"] for row in cur.fetchall()]
            cur.execute("UPDATE movies SET deleted_at = now() WHERE id = %s", (tombstone,))
            cur.execute("UPDATE movies SET sort_title = 'zzz bootstrap probe' WHERE id = %s", (first,))
            for index, field_id in enumerate(field_ids):
                cur.execute(
                    """
                    INSERT INTO custom_field_definitions (id, key, name, field_type, sort_order, archived_at)
                    VALUES (%s, %s, %s, 'text', %s, CASE WHEN %s THEN now() END)
                    """,
                    (field_id, f"bootstrap_{field_id.hex}", self.tag, index, index == 1),
                )
                cur.executemany(
                    "INSERT INTO movie_custom_field_values (movie_id, field_id, value_text) VALUES (%s, %s, %s)",
                    [(movie_id, field_id, f"value-{index}") for movie_id in (first, tombstone, second)],
                )

        bootstrap = self._bootstrap(limit=1)
        self.assertFalse(bootstrap["complete"])
        self.assertEqual(
            bootstrap["collections"]["movieCustomValues"],
            {"limit": 1, "truncated": True, "nextAfter": str(first)},
        )
        initial = bootstrap["payload"]["movieCustomValues"]
        self.assertNotEqual(bootstrap["payload"]["movies"][0]["id"], str(first))

        def assert_set(page, movie_id):
            self.assertEqual(len(page), 1)
            self.assertEqual(page[0]["movieId"], str(movie_id))
            self.assertEqual(
                [(value["fieldId"], value["value"]) for value in page[0]["values"]],
                [(str(field_id), f"value-{index}") for index, field_id in enumerate(field_ids)],
            )

        assert_set(initial, first)
        restarted = self._movie_custom_values_page(limit=1)
        self.assertEqual(restarted["movieCustomValues"], initial)
        self.assertFalse(restarted["done"])
        self.assertEqual(restarted["nextAfter"], str(first))
        last = self._movie_custom_values_page(after=restarted["nextAfter"], limit=1)
        self.assertEqual(last["streamId"], bootstrap["streamId"])
        self.assertTrue(last["done"])
        self.assertIsNone(last["nextAfter"])
        assert_set(last["movieCustomValues"], second)

        empty = self._movie_custom_values_page(after=second, limit=5001)
        self.assertEqual(empty["limit"], 5000)
        self.assertEqual(empty["movieCustomValues"], [])
        self.assertTrue(empty["done"])
        self.assertIsNone(empty["nextAfter"])

        complete = self._bootstrap(limit=5000)
        self.assertTrue(complete["complete"])
        self.assertEqual(
            complete["collections"]["movieCustomValues"],
            {"limit": 5000, "truncated": False, "nextAfter": None},
        )
        all_sets = initial + last["movieCustomValues"]
        self.assertEqual(complete["payload"]["movieCustomValues"], all_sets)
        counts = self.client.get("/api/next/sync/state?counts=1").get_json()["counts"]
        self.assertEqual(counts["movieCustomValues"], before["movieCustomValues"] + len(all_sets))

    def _cleanup_fields(self, field_ids):
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM movie_custom_field_values WHERE field_id = ANY(%s)", (field_ids,))
            cur.execute("DELETE FROM custom_field_definitions WHERE id = ANY(%s)", (field_ids,))

    def _movie_custom_values_page(self, **params):
        response = self.client.get("/api/next/sync/bootstrap/movie-custom-values", query_string=params)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()


@unittest.skipIf(next_app is None, "Flask/psycopg dependencies are not installed")
class MovieCustomValuesPageRouteTests(unittest.TestCase):
    PATH = "/api/next/sync/bootstrap/movie-custom-values"

    def test_anonymous_caller_is_refused_when_auth_is_enabled(self):
        with (
            patch.object(next_app, "connect"),
            patch.object(next_app, "next_auth_effective_enabled", return_value=True),
            patch.object(next_app, "next_auth_current_user", return_value=None),
        ):
            response = next_app.app.test_client().get(self.PATH)
        self.assertEqual(response.status_code, 401)

    def test_malformed_cursor_is_rejected(self):
        with patch.object(next_app, "table_exists", return_value=False):
            response = next_app.app.test_client().get(self.PATH, query_string={"after": "not-a-uuid"})
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

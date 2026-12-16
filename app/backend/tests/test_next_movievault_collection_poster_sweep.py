from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_metadata, next_movievault_v2 as mv

POSTER = {
    "assetId": "a1",
    "thumbnail": {"checksum": "t" * 64, "path": "/v2/assets/a1/thumbnail"},
    "display": {"checksum": "d" * 64, "path": "/v2/assets/a1/display"},
}


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _conn(cursor):
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn


class CollectionPosterSweepTests(unittest.TestCase):
    def test_sync_no_longer_enqueues_the_whole_catalogue(self):
        source = open(mv.__file__).read()
        upsert_release = source[source.index("def _upsert_release"):source.index("def _upsert_box_set")]
        self.assertNotIn("_enqueue_poster_cache(", upsert_release)

    def test_sweep_enqueues_only_what_the_collection_query_returns(self):
        cursor = _Cursor([{"poster": POSTER}])
        with patch.object(mv, "_enqueue_poster_cache") as enqueue:
            summary = mv.enqueue_collection_poster_cache(_conn(cursor), "https://mv.example")
        # one call per kind (releases, box sets), each fed by its own query
        self.assertEqual(enqueue.call_count, 2)
        self.assertEqual(summary, {"releases": 1, "boxSets": 1})
        self.assertTrue(all("movie_identifiers" in q or "containers" in q for q in cursor.sql))

    def test_sweep_skips_a_descriptor_it_cannot_read(self):
        cursor = _Cursor([{"poster": POSTER}])
        with patch.object(mv, "_enqueue_poster_cache", side_effect=KeyError("thumbnail")):
            summary = mv.enqueue_collection_poster_cache(_conn(cursor), "https://mv.example")
        self.assertEqual(summary, {"releases": 0, "boxSets": 0})

    def test_sweep_queries_leave_settled_cache_rows_alone(self):
        for sql in (mv._COLLECTION_RELEASE_POSTERS_SQL, mv._COLLECTION_BOX_SET_POSTERS_SQL):
            self.assertIn("NOT EXISTS", sql)
            self.assertIn("pc.status = ANY", sql)
        self.assertNotIn("error", mv._POSTER_SWEEP_SETTLED)


class RemotePosterRepairTests(unittest.TestCase):
    def _run(self, rows, limit=50):
        cursor = _Cursor(rows)
        created = []
        fake_app = MagicMock()
        fake_app.create_background_job = lambda conn, **kw: created.append(kw)
        with patch.object(next_metadata, "table_exists", return_value=True), patch.dict(
            sys.modules, {"app.backend.next_app": fake_app, "next_app": fake_app}
        ):
            summary = next_metadata.queue_movievault_remote_poster_refreshes(_conn(cursor), limit=limit)
        return summary, created, cursor

    def test_queues_a_refresh_per_disc_and_skips_ones_already_pending(self):
        summary, created, cursor = self._run(
            [{"movie_id": "m1", "pending": False}, {"movie_id": "m2", "pending": True}]
        )
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["alreadyQueued"], 1)
        self.assertEqual(created[0]["payload"]["movieId"], "m1")
        self.assertEqual(created[0]["payload"]["reason"], "movievault_remote_poster_to_local")

    def test_only_discs_whose_poster_is_already_cached_are_selected(self):
        _, _, cursor = self._run([])
        self.assertIn("pc.status = 'ready'", cursor.sql[0])
        self.assertIn("/v2/assets/", cursor.sql[0])

    def test_is_paced_by_the_limit(self):
        rows = [{"movie_id": f"m{i}", "pending": False} for i in range(10)]
        summary, created, _ = self._run(rows, limit=3)
        self.assertEqual(summary["queued"], 3)
        self.assertEqual(len(created), 3)


if __name__ == "__main__":
    unittest.main()

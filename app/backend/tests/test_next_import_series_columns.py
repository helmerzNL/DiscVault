"""A series column is not a box, and the sets an import made can be taken away again.

App-Guidance `projects/discvault/specs/collection-import-normalization.md` section 13
(helmerzNL/DiscVault#919): iCollect's series column held the owner's own shelf labels
("4K UHD", "Animation"), and every value became a box set.

The removal half runs against a real database, inside a transaction that is rolled
back. It is skipped without ``DATABASE_URL``, like the other ``*_postgres`` suites.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins._collection_import_base import CollectionImportPlugin
from app.backend.next_plugins.import_bluray_com.plugin import SOURCE as BLURAY
from app.backend.next_plugins.import_clz_movies.plugin import SOURCE as CLZ
from app.backend.next_plugins.import_icollect.plugin import SOURCE as ICOLLECT
from app.backend.next_plugins.import_letterboxd.plugin import SOURCE as LETTERBOXD
from app.backend.next_plugins.import_mymovies_dk.plugin import SOURCE as MYMOVIES

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    from app.backend import next_app
except Exception:  # pragma: no cover - exercised by the skip below
    psycopg = None
    next_app = None


class SeriesColumnTests(unittest.TestCase):
    def load(self, source, header, row):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            path.write_text(f"{header}\n{row}\n", encoding="utf-8")
            return CollectionImportPlugin(source).load_items(path)[0][0]

    def test_no_source_reads_a_series_column_as_a_box_set(self):
        for source in (BLURAY, CLZ, ICOLLECT, LETTERBOXD, MYMOVIES):
            for header in ("Series", "Serie", "Franchise"):
                with self.subTest(source=source["id"], header=header):
                    item = self.load(source, f"Title,{header}", "Jason Bourne,Bourne")
                    self.assertFalse(item.get("boxSetTitle"))

    def test_a_box_set_column_still_names_the_set(self):
        item = self.load(ICOLLECT, "Title,Series,Box Set", "Jason Bourne,Animation,Bourne Collection")
        self.assertEqual(item["boxSetTitle"], "Bourne Collection")

    def test_a_detected_box_set_keeps_its_own_title(self):
        item = self.load(ICOLLECT, "Title,Series", "The Lord of the Rings Trilogy,4K UHD")
        self.assertEqual(item["boxSetTitle"], "The Lord of the Rings Trilogy")


@unittest.skipUnless(
    os.environ.get("DATABASE_URL") and psycopg is not None and next_app is not None,
    "PostgreSQL test database is not configured",
)
class RemoveImportBoxSetsPostgresTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
        self.addCleanup(self.conn.close)
        # Never committed: the rollback is the whole cleanup.
        self.addCleanup(self.conn.rollback)
        self.queued = datetime.now(timezone.utc) - timedelta(hours=2)
        # What a real run records: `finished_at` is stamped before the rows it wrote.
        self.finished = self.queued + timedelta(seconds=1)
        self.during = self.queued + timedelta(minutes=1)
        self.source = f"import_test_{uuid.uuid4().hex[:8]}"
        self.job = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO background_jobs (id, job_type, status, payload, result, created_at, finished_at)
                VALUES (%s, 'plugin.execute', 'completed', %s, %s, %s, %s)
                """,
                (
                    self.job,
                    Jsonb({"pluginId": self.source, "entrypoint": "import_source"}),
                    Jsonb({"entrypoint": "import_source"}),
                    self.queued,
                    self.finished,
                ),
            )

    def movie(self):
        movie_id = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (id, public_id, title) VALUES (%s, %s, 'Jason Bourne')",
                (movie_id, f"test-{movie_id}"),
            )
        return movie_id

    def box_set(self, *, source=None, created=None, linked=None):
        container_id = uuid.uuid4()
        movie_id = self.movie()
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO containers (id, public_id, container_type, title, metadata, created_at)
                VALUES (%s, %s, 'box_set', 'Bourne', %s, %s)
                """,
                (container_id, f"test-{container_id}", Jsonb({"import_source": source or self.source}),
                 created or self.during),
            )
            cur.execute(
                "INSERT INTO container_movies (container_id, movie_id, created_at) VALUES (%s, %s, %s)",
                (container_id, movie_id, linked or self.during),
            )
        return container_id, movie_id

    def exists(self, table, row_id):
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT 1 FROM {table} WHERE id=%s", (row_id,))
            return bool(cur.fetchone())

    def test_only_this_imports_untouched_box_sets_go_and_every_film_stays(self):
        made, film = self.box_set()
        filled_later, _ = self.box_set(linked=self.during + timedelta(minutes=1))
        older, _ = self.box_set(created=self.queued - timedelta(days=1))
        other, _ = self.box_set(source="import_other")
        next_run = self.queued + timedelta(hours=1)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO background_jobs (id, job_type, status, payload, created_at)
                VALUES (%s, 'plugin.execute', 'completed', %s, %s)
                """,
                (uuid.uuid4(), Jsonb({"pluginId": self.source, "entrypoint": "import_source"}), next_run),
            )
        later_run, _ = self.box_set(created=next_run + timedelta(minutes=1), linked=next_run + timedelta(minutes=1))

        outcome = next_app.remove_import_box_sets(self.conn, job_id=self.job, actor={"role": "owner"})

        self.assertEqual((outcome["removed"], outcome["kept"]), (1, 1))
        self.assertFalse(self.exists("containers", made))
        self.assertTrue(self.exists("movies", film))
        for kept in (filled_later, older, other, later_run):
            self.assertTrue(self.exists("containers", kept))

    def test_two_imports_queued_together_keep_their_own_box_sets(self):
        first_started = self.queued + timedelta(seconds=5)
        second_started = self.queued + timedelta(minutes=10)
        second = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute("UPDATE background_jobs SET started_at=%s WHERE id=%s", (first_started, self.job))
            cur.execute(
                """
                INSERT INTO background_jobs (id, job_type, status, payload, result, created_at, started_at)
                VALUES (%s, 'plugin.execute', 'completed', %s, %s, %s, %s)
                """,
                (
                    second,
                    Jsonb({"pluginId": self.source, "entrypoint": "import_source"}),
                    Jsonb({"entrypoint": "import_source"}),
                    self.queued + timedelta(seconds=2),
                    second_started,
                ),
            )
        firsts, _ = self.box_set()
        later = second_started + timedelta(minutes=1)
        seconds, _ = self.box_set(created=later, linked=later)

        outcome = next_app.remove_import_box_sets(self.conn, job_id=self.job, actor={"role": "owner"})

        self.assertEqual(outcome["removed"], 1)
        self.assertFalse(self.exists("containers", firsts))
        self.assertTrue(self.exists("containers", seconds))

    def test_an_import_stays_in_the_history_behind_newer_plugin_jobs(self):
        with self.conn.cursor() as cur:
            for _ in range(25):
                cur.execute(
                    "INSERT INTO background_jobs (id, job_type, payload) VALUES (%s, 'plugin.execute', %s)",
                    (uuid.uuid4(), Jsonb({"pluginId": self.source, "entrypoint": "sync_index"})),
                )

        with patch.object(next_app, "connect", return_value=nullcontext(self.conn)), patch.object(
            next_app, "require_any_next_permission", return_value={"role": "owner", "permissions": ["*"]}
        ):
            jobs = next_app.app.test_client().get(
                f"/api/next/jobs?jobType=plugin.execute&entrypoint=import_source&pluginId={self.source}&limit=20"
            ).get_json()["jobs"]

        self.assertEqual([job["id"] for job in jobs], [str(self.job)])


if __name__ == "__main__":
    unittest.main()

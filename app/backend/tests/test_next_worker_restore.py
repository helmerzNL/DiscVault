"""Exercise the actual worker on a new database, never on DATABASE_URL itself."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.backend import next_backup, next_database, next_worker


@contextmanager
def disposable_database():
    source = os.environ["DATABASE_URL"]
    name = f"dv_rehearsal_{uuid4().hex}"
    with psycopg.connect(source, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(source, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@unittest.skipUnless(os.environ.get("DISCVAULT_TEST_CREATE_DATABASES") == "1", "requires disposable database creation")
class WorkerRestoreTests(unittest.TestCase):
    def setUp(self):
        dsn = self.enterContext(disposable_database())
        self.enterContext(patch.dict(os.environ, DATABASE_URL=dsn))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "collection.zip"
        self.poster = self.root / "posters" / "example.png"
        self.poster.parent.mkdir()
        self.poster.write_bytes(b"fixture poster")
        migrations = next_database.discover_migrations()
        with psycopg.connect(dsn) as conn:
            # 27.0.3 shipped through migration 101. Upgrade a populated predecessor.
            next_database.apply_migrations(conn, [m for m in migrations if int(m.version) <= 101])
            self.movie = conn.execute("INSERT INTO movies (public_id, title) VALUES ('one', 'Original') RETURNING id").fetchone()[0]
            conn.commit()
            applied = next_database.apply_migrations(conn, migrations)
            self.assertTrue(any(row["state"] == "applied" for row in applied))
            self.assertTrue(all(row["state"] == "already_applied" for row in next_database.apply_migrations(conn, migrations)))
        with next_worker.connect() as conn:
            conn.execute("DELETE FROM background_jobs")
            self.user = conn.execute("INSERT INTO users (username) VALUES ('collector') RETURNING id").fetchone()["id"]
            conn.execute("INSERT INTO watchlist_items (user_id, movie_id) VALUES (%s, %s)", (self.user, self.movie))
            conn.execute("INSERT INTO containers (public_id, container_type, title) VALUES ('set', 'box_set', 'Box')")
            conn.execute("INSERT INTO container_movies (container_id, movie_id) SELECT id, %s FROM containers", (self.movie,))
            conn.execute("INSERT INTO custom_field_definitions (key, name, field_type) VALUES ('shelf', 'Shelf', 'text')")
            conn.execute("INSERT INTO movie_custom_field_values (movie_id, field_id, value_text) SELECT %s, id, 'A1' FROM custom_field_definitions", (self.movie,))
            conn.execute(
                "INSERT INTO media_assets (kind, variant, storage_key, sha256) VALUES ('poster','original','posters/example.png',%s)",
                (hashlib.sha256(self.poster.read_bytes()).hexdigest(),),
            )
            conn.execute("INSERT INTO entity_media (entity_type, entity_id, media_id) SELECT 'movie', %s, id FROM media_assets", (self.movie,))
            next_backup.export_functional_backup(
                conn, self.archive, data_dir=self.root, scopes=["collection", "film_artwork", "personal_lists"]
            )
            conn.execute("UPDATE movies SET title='Modified'")
            conn.execute("INSERT INTO movies (public_id, title) VALUES ('two', 'Later')")
            conn.execute("DELETE FROM container_movies")
            conn.execute("DELETE FROM movie_custom_field_values")
            conn.execute("DELETE FROM watchlist_items")
            conn.execute("DELETE FROM entity_media")
            self.poster.unlink()

    def run_restore(self, mode):
        payload = {"mode": mode, "backupZip": str(self.archive), "dataDir": str(self.root), "personalListUserId": str(self.user)}
        with next_worker.connect() as conn:
            job = conn.execute(
                "INSERT INTO background_jobs (job_type, payload) VALUES (%s,%s) RETURNING id",
                (next_backup.BACKUP_RESTORE_JOB_TYPE, Jsonb(payload)),
            ).fetchone()["id"]
        status = next_worker.run_once("restore-test")
        # A new connection observes the same persisted outcome after a reload.
        with next_worker.connect() as conn:
            row = conn.execute("SELECT status, result, error FROM background_jobs WHERE id=%s", (job,)).fetchone()
        self.assertEqual(status, 0 if row["status"] == "completed" else 1)
        return row

    def test_restore_modes_and_interrupted_apply(self):
        with patch.object(next_backup, "bump_restore_revision", side_effect=RuntimeError("interrupted apply")):
            failed = self.run_restore("full")
        self.assertEqual(failed["status"], "failed")
        self.assertIn("interrupted apply", failed["error"])
        with next_worker.connect() as conn:
            self.assertEqual(conn.execute("SELECT title FROM movies WHERE id=%s", (self.movie,)).fetchone()["title"], "Modified")
            revision = conn.execute("SELECT revision FROM sync_state WHERE id='global'").fetchone()["revision"]

        for mode, expected in (("merge", 2), ("full", 1)):
            with self.subTest(mode=mode):
                self.poster.unlink(missing_ok=True)
                row = self.run_restore(mode)
                self.assertEqual(row["status"], "completed", row["error"])
                summary = row["result"]["summary"]
                self.assertEqual(summary["mode"], mode)
                self.assertEqual(set(summary["scopes"]), {"collection", "film_artwork", "personal_lists"})
                self.assertGreater(summary["revision"], revision)
                revision = summary["revision"]
                self.assertEqual(self.poster.read_bytes(), b"fixture poster")
                with next_worker.connect() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM movies").fetchone()["count"], expected)
                    restored = conn.execute(
                        """SELECT m.title, f.value_text FROM movies m
                           JOIN container_movies c ON c.movie_id=m.id
                           JOIN movie_custom_field_values f ON f.movie_id=m.id
                           JOIN watchlist_items w ON w.movie_id=m.id
                           JOIN entity_media e ON e.entity_id=m.id
                           WHERE m.id=%s AND w.user_id=%s""", (self.movie, self.user)
                    ).fetchall()
                    self.assertEqual(restored, [{"title": "Original", "value_text": "A1"}])

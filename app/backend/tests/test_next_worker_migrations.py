"""The worker claims nothing until every shipped migration is applied.

Runs against its own throwaway databases, never against DATABASE_URL itself.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.backend import next_database, next_worker


@contextmanager
def empty_database():
    source = os.environ["DATABASE_URL"]
    name = f"dv_worker_{uuid4().hex}"
    with psycopg.connect(source, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(source, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def migrate(up_to: int | None = None) -> None:
    migrations = [
        migration
        for migration in next_database.discover_migrations()
        if up_to is None or int(migration.version) <= up_to
    ]
    with next_database.connect() as conn:
        next_database.apply_migrations(conn, migrations)


class WorkerMigrationGateTests(unittest.TestCase):
    def setUp(self):
        dsn = self.enterContext(empty_database())
        self.enterContext(patch.dict(os.environ, DATABASE_URL=dsn, JWT_SECRET="worker-migration-test-secret"))
        self.enterContext(patch.object(next_worker, "STOP", False))
        self.now = 0.0
        self.logged = []

    def wait(self, on_sleep=lambda: None, **kwargs):
        def sleep(seconds):
            self.now += seconds
            on_sleep()

        return next_worker.wait_for_migrations(
            next_worker.connect,
            sleep=sleep,
            monotonic=lambda: self.now,
            log=self.logged.append,
            **kwargs,
        )

    def job(self):
        with next_worker.connect() as conn:
            return conn.execute(
                "SELECT status, attempts, started_at, error FROM background_jobs"
                " WHERE job_type='sync.catalog_republish' AND payload->>'migration'='117'"
            ).fetchone()

    def test_job_of_migration_117_is_left_alone_until_the_later_ones_are_applied(self):
        migrate(up_to=116)
        with next_worker.connect() as conn:
            conn.execute("INSERT INTO movies (public_id, title) VALUES ('one', 'Synthetic')")
            # Somebody whose role sees less than everything; without one the job
            # has nothing to send and never reads the newer columns.
            conn.execute("INSERT INTO users (username) VALUES ('restricted')")
            conn.execute("DELETE FROM background_jobs")
        migrate(up_to=117)

        self.assertEqual(next_worker.run_once("upgrade-test"), 2)
        self.assertEqual(
            self.job(), {"status": "pending", "attempts": 0, "started_at": None, "error": None}
        )

        self.assertTrue(self.wait(on_sleep=migrate))
        for _ in range(20):
            self.assertEqual(next_worker.run_once("upgrade-test", quiet_idle=True), 0)
            if self.job()["status"] != "pending":
                break
        self.assertEqual(self.job()["status"], "completed", self.job()["error"])
        with next_worker.connect() as conn:
            sent = conn.execute("SELECT count(*) AS n FROM sync_changes WHERE payload ? 'visibility'").fetchone()
        self.assertEqual(sent["n"], 1)

    def test_fresh_install_waits_for_the_schema_and_then_starts(self):
        self.assertTrue(self.wait(on_sleep=migrate))

        self.assertIn("Waiting for", self.logged[0])
        self.assertIn("complete", self.logged[-1])
        self.assertEqual(next_worker.run_once("fresh-test", quiet_idle=True), 0)

    def test_migrated_database_starts_at_once_also_with_newer_migrations(self):
        migrate()
        with next_worker.connect() as conn:
            conn.execute("INSERT INTO schema_migrations (version, name, checksum) VALUES ('999', 'newer', 'x')")

        with (
            patch.object(next_worker.signal, "signal"),
            patch.object(next_worker, "work_loop", return_value=0) as work_loop,
        ):
            self.assertEqual(next_worker.main(["work"]), 0)
        work_loop.assert_called_once()

        self.assertTrue(self.wait())
        self.assertEqual((self.now, self.logged), (0.0, []))

    def test_keeps_waiting_and_reporting_until_it_is_asked_to_stop(self):
        # A migration that failed never gets recorded, however long it takes.
        migrate(up_to=117)

        def stop_after_a_while():
            if self.now >= 35:
                next_worker.STOP = True

        self.assertFalse(self.wait(on_sleep=stop_after_a_while, timeout=10))

        self.assertGreaterEqual(len(self.logged), 3)
        self.assertTrue(all("no jobs are claimed" in line for line in self.logged))
        self.assertIn("(118 to ", self.logged[0])


if __name__ == "__main__":
    unittest.main()

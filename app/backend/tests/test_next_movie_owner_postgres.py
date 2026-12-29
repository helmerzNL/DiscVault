"""Who owns a film that was just added (#1002), against a real database."""

import os
import unittest
import uuid
from pathlib import Path

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

# CI runs these from app/backend, a local run from the repository root.
try:
    import next_app as na
    from next_worker import upsert_import_movie
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name not in {"next_app", "next_worker", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        from app.backend import next_app as na
        from app.backend.next_worker import upsert_import_movie
    except ModuleNotFoundError:  # minimal environments
        na = None
        upsert_import_movie = None

DATABASE_URL = os.environ.get("DATABASE_URL")
BACKFILL = Path(__file__).resolve().parents[1] / "migrations_next" / "112_movie_owner_backfill.sql"


@unittest.skipUnless(DATABASE_URL and psycopg is not None and na is not None, "PostgreSQL test database is not configured")
class MovieOwnerTests(unittest.TestCase):
    def setUp(self):
        # Everything is rolled back, so the backfill can run over the whole table.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.adder = self._user("adder")
        self.editor = self._user("editor")

    def _user(self, label):
        row = self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id",
            (f"owner-test-{label}-{uuid.uuid4().hex[:8]}",),
        ).fetchone()
        return row["id"]

    def _push(self, actor_id, entity_id=None, **payload):
        batch = na.SyncBatchContext()
        batch.actor = {"id": actor_id, "role": "owner"} if actor_id else None
        mutation = {
            "clientMutationId": str(uuid.uuid4()),
            "entityType": "movie",
            "operation": "upsert",
            "payload": {"title": f"Owner test {uuid.uuid4()}", **payload},
        }
        if entity_id:
            mutation["entityId"] = str(entity_id)
        return na.apply_sync_mutation(
            self.db, client_id="owner-test", mutation=mutation, batch_ctx=batch, actor=batch.actor
        )["entityId"]

    def _owner(self, movie_id):
        return self.db.execute("SELECT owner_id FROM movies WHERE id=%s", (movie_id,)).fetchone()["owner_id"]

    def test_a_pushed_film_belongs_to_the_person_who_pushed_it(self):
        self.assertEqual(self._owner(self._push(self.adder)), self.adder)

    def test_an_edit_by_somebody_else_keeps_the_owner(self):
        movie_id = self._push(self.adder)
        self._push(self.editor, entity_id=movie_id)
        self.assertEqual(self._owner(movie_id), self.adder)

    def test_an_imported_film_belongs_to_the_person_who_imported_it(self):
        movie_id, _ = upsert_import_movie(
            self.db,
            "import_owner_test",
            {"externalId": str(uuid.uuid4()), "title": "Imported owner test"},
            actor={"id": str(self.adder)},
        )
        self.assertEqual(self._owner(movie_id), self.adder)

    def test_the_backfill_prefers_the_person_the_audit_log_names(self):
        movie_id = self._push(self.adder)
        self._push(self.editor, entity_id=movie_id)
        self.db.execute("UPDATE movies SET owner_id=NULL WHERE id=%s", (movie_id,))
        self.db.execute(BACKFILL.read_text())
        self.assertEqual(self._owner(movie_id), self.adder)


if __name__ == "__main__":
    unittest.main()

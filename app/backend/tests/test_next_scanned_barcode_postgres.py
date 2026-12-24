"""Is a scanned disc already in the library, in either UPC or EAN notation?"""

import os
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

# CI runs these from app/backend, a local run from the repository root.
try:
    import next_app as na
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name not in {"next_app", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        from app.backend import next_app as na
    except ModuleNotFoundError:  # minimal environments
        na = None

DATABASE_URL = os.environ.get("DATABASE_URL")


@unittest.skipUnless(DATABASE_URL and psycopg is not None and na is not None, "PostgreSQL test database is not configured")
class ScannedBarcodeTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.user = self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id", (f"barcode-test-{uuid.uuid4().hex[:8]}",)
        ).fetchone()["id"]
        # A UPC of our own for this run: twelve digits, so never a real row.
        self.upc = "9" + str(uuid.uuid4().int)[:11]
        self.ean = "0" + self.upc
        self.addCleanup(self.db.execute, "DELETE FROM movies WHERE barcode IN (%s, %s)", (self.upc, self.ean))
        who = {"id": str(self.user), "username": "barcode-test"}
        for name, value in (
            ("next_auth_effective_enabled", True),
            ("next_auth_current_user", who),
            ("next_user_primary_role", "owner"),
            ("next_user_permission_keys", {"collection.add", "collection.view_all"}),
        ):
            patcher = patch.object(na, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = na.app.test_client()

    def _store(self, barcode):
        return str(
            self.db.execute(
                "INSERT INTO movies (public_id, title, barcode) VALUES (%s, %s, %s) RETURNING id",
                (f"barcode-test-{uuid.uuid4()}", "Barcode test", barcode),
            ).fetchone()["id"]
        )

    def _preview(self, barcode):
        return self.client.get(f"/api/next/import/movie/resolve?barcode={barcode}").get_json()

    def _save(self, barcode):
        return self.client.post(
            "/api/next/import/movie", json={"barcode": barcode, "importMode": "movie", "detectBoxSets": False}
        ).get_json()

    def test_either_notation_finds_the_stored_film(self):
        for stored, scanned in ((self.upc, self.ean), (self.ean, self.upc), (self.upc, self.upc)):
            with self.subTest(stored=len(stored), scanned=len(scanned)):
                self.db.execute("DELETE FROM movies WHERE barcode IN (%s, %s)", (self.upc, self.ean))
                movie_id = self._store(stored)
                self.assertEqual(self._preview(scanned)["movie"]["id"], movie_id)
                self.assertEqual(self._save(scanned)["state"], "already_exists")

    def test_a_deleted_film_is_not_announced(self):
        movie_id = self._store(self.upc)
        self.db.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (movie_id,))
        self.assertNotEqual(self._preview(self.ean).get("state"), "existingMovie")

    def test_a_deleted_film_can_be_added_again(self):
        movie_id = self._store(self.upc)
        self.db.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (movie_id,))
        saved = self.client.post(
            "/api/next/import/movie",
            json={"barcode": self.upc, "title": "Barcode test", "importMode": "movie", "detectBoxSets": False},
        ).get_json()
        self.addCleanup(
            self.db.execute, "DELETE FROM background_jobs WHERE payload->>'movieId' IN (SELECT id::text FROM movies WHERE barcode=%s)", (self.upc,)
        )
        self.assertNotEqual(saved.get("state"), "already_exists", saved)
        live = self.db.execute(
            "SELECT count(*) AS n FROM movies WHERE barcode=%s AND deleted_at IS NULL", (self.upc,)
        ).fetchone()["n"]
        self.assertEqual(live, 1, saved)

    def test_only_a_leading_zero_is_optional(self):
        self.assertEqual(na.scanned_barcode_forms("5051892000000"), ["5051892000000"])
        self.assertEqual(na.scanned_barcode_forms("0-97361-19894-1"), ["097361198941", "0097361198941"])


if __name__ == "__main__":
    unittest.main()

"""Choose another edition on a film page (next_change_edition.py)."""

import json
import os
import shutil
import subprocess
import unittest
import uuid

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover
    psycopg = None

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "movie-edition.js")
DATABASE_URL = os.environ.get("DATABASE_URL")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PreviewHelperTests(unittest.TestCase):
    def test_locked_fields_start_unticked(self):
        script = (
            f"const m = require({json.dumps(MODULE_PATH)});"
            "console.log(JSON.stringify(m.ticked([{key:'format'},{key:'edition', locked:true}])));"
        )
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), ["format"])


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class ChangeEditionTests(unittest.TestCase):
    def setUp(self):
        import next_app
        import next_change_edition

        self.api = next_app
        self.module = next_change_edition
        # Everything is rolled back, the sync state included.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.movie_id = uuid.uuid4()
        self.db.execute(
            "INSERT INTO movies (id, public_id, title, year, format, edition, notes, barcode, metadata)"
            " VALUES (%s, %s, 'Change edition test', '1995', 'DVD', 'My own words', 'keep me', '0000000000000', %s)",
            (self.movie_id, self.movie_id.hex[:12], Jsonb({"fieldLocks": ["edition"]})),
        )
        self.release_id = str(uuid.uuid4())
        self.edition = {
            "releaseId": self.release_id,
            "candidate": {
                "title": "Limited Steelbook", "format": "4K UHD", "edition": "Steelbook",
                "countryCode": "NL", "packaging": ["steelbook"],
            },
        }

    def movie(self):
        return self.api.movie_entity(self.db, self.movie_id)

    def preview(self):
        return self.module.preview(
            self.db, self.api, movie=self.movie(), movie_id=self.movie_id, edition=self.edition
        )

    def apply(self, keys):
        return self.module.apply_edition(
            self.db, self.api, actor={"id": None, "username": "test", "role": "owner"},
            movie=self.movie(), movie_id=self.movie_id, edition=self.edition, keys=keys,
        )

    def linked(self):
        return self.module._linked_release(self.db, self.movie_id)

    def test_the_preview_lists_what_differs_and_marks_what_is_locked(self):
        changes = {change["key"]: change for change in self.preview()["changes"]}
        self.assertEqual((changes["format"]["current"], changes["format"]["new"]), ("DVD", "4K UHD"))
        self.assertTrue(changes["edition"]["locked"])
        self.assertFalse(changes["format"]["locked"])
        self.assertIn("packaging", changes)
        # Not stated by the release, so nothing is cleared.
        for absent in ("audioTracks", "subtitles", "runtimeMinutes", "title", "barcode"):
            self.assertNotIn(absent, changes)

    def test_only_the_ticked_fields_are_written_and_the_release_is_linked(self):
        self.assertEqual(self.apply(["format", "title", "notes"]), ["format"])
        movie = self.movie()
        self.assertEqual(movie["format"], "4K UHD")
        self.assertEqual(movie["edition"], "My own words")
        self.assertEqual((movie["notes"], movie["barcode"]), ("keep me", "0000000000000"))
        self.assertEqual(self.linked(), self.release_id)

    def test_nothing_ticked_still_remembers_the_release(self):
        self.assertEqual(self.apply([]), [])
        self.assertEqual(self.movie()["format"], "DVD")
        self.assertEqual(self.linked(), self.release_id)

    def test_another_edition_keeps_the_film_and_leaves_the_copy_behind(self):
        self.db.execute(
            "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier) VALUES"
            " (%s, 'tmdb', 'movie_id', '949000002'), (%s, 'movievault_v2', 'movie_id', 'old-release')",
            (self.movie_id, self.movie_id),
        )
        new_id = self.module.copy_movie(
            self.db, self.api, actor={"id": None, "username": "test", "role": "owner"},
            movie=self.movie(), movie_id=self.movie_id,
        )
        copy = self.api.movie_entity(self.db, new_id)
        self.assertEqual((copy["title"], copy["year"]), ("Change edition test", "1995"))
        for empty in ("barcode", "format", "edition", "notes"):
            self.assertIsNone(copy[empty])
        rows = self.db.execute(
            "SELECT provider_id FROM movie_identifiers WHERE movie_id = %s", (new_id,)
        ).fetchall()
        self.assertEqual([row["provider_id"] for row in rows], ["tmdb"])
        # The first record is untouched.
        self.assertEqual(self.movie()["notes"], "keep me")

    def test_another_edition_of_a_picked_release_gets_its_fields(self):
        new_id = self.module.copy_movie(
            self.db, self.api, actor={"id": None, "username": "test", "role": "owner"},
            movie=self.movie(), movie_id=self.movie_id, edition=self.edition,
        )
        copy = self.api.movie_entity(self.db, new_id)
        self.assertEqual((copy["format"], copy["edition"]), ("4K UHD", "Steelbook"))
        self.assertEqual(self.module._linked_release(self.db, new_id), self.release_id)
        self.assertEqual(self.movie()["format"], "DVD")


if __name__ == "__main__":
    unittest.main()

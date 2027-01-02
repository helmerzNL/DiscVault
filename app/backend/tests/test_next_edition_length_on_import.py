"""An import must not store an edition the movie editor refuses to save.

The editor caps the edition at 160 characters, the column does not, and a file
or a metadata source may name a longer one. Every import writer cuts it and says
so; a value that is already too long is refused on save with the field and limit.
"""

import os
import sqlite3
import unittest
import uuid
from unittest import mock

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None
    dict_row = Jsonb = None

# CI runs these from app/backend, a local run from the repository root.
try:
    import next_app as na
    import next_common as common
    import next_import as legacy_import
    import next_metadata as metadata
    import next_worker as worker
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name not in {
        "next_app", "next_common", "next_import", "next_metadata", "next_worker",
        "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL",
    }:
        raise
    try:
        from app.backend import next_app as na
        from app.backend import next_common as common
        from app.backend import next_import as legacy_import
        from app.backend import next_metadata as metadata
        from app.backend import next_worker as worker
    except ModuleNotFoundError:  # minimal environments
        na = common = metadata = worker = legacy_import = None

DATABASE_URL = os.environ.get("DATABASE_URL")
READY = bool(DATABASE_URL and psycopg is not None and na is not None)

WORDS = "Collectors Anniversary Steelbook " * 8  # 264 characters
CUT = ("Collectors Anniversary Steelbook " * 5)[:-len(" Steelbook ")]


@unittest.skipUnless(common is not None, "backend dependencies are not installed")
class ShortenTextTests(unittest.TestCase):
    def test_a_value_within_the_limit_is_untouched(self):
        for value in (None, "", "x" * 160, "é" * 160):
            self.assertEqual(common.shorten_edition(value), (value, False))

    def test_the_cut_falls_on_a_word_boundary(self):
        self.assertEqual(common.shorten_edition(WORDS), (CUT, True))
        self.assertEqual(common.shorten_edition("a" * 160 + " tail"), ("a" * 160, True))

    def test_text_without_a_usable_space_is_cut_at_the_limit(self):
        self.assertEqual(common.shorten_edition("x" * 200), ("x" * 160, True))
        self.assertEqual(common.shorten_edition("ab " + "x" * 200)[0], ("ab " + "x" * 200)[:160])

    def test_characters_are_counted_and_an_accent_stays_with_its_letter(self):
        self.assertEqual(common.shorten_edition("\N{OPTICAL DISC}" * 161)[0], "\N{OPTICAL DISC}" * 160)
        self.assertEqual(common.shorten_edition("x" * 159 + "e\N{COMBINING ACUTE ACCENT}")[0], "x" * 159)


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class EditionImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = na.create_app()

    def setUp(self):
        self.tag = uuid.uuid4().hex[:8]
        self.client = self.app.test_client()
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.db.execute(
            "DELETE FROM background_jobs WHERE payload->>'movieId' IN "
            "(SELECT id::text FROM movies WHERE title LIKE %s)",
            (f"%{self.tag}%",),
        )
        self.db.execute("DELETE FROM movies WHERE title LIKE %s", (f"%{self.tag}%",))

    def _edition(self, movie_id):
        return self.db.execute("SELECT edition FROM movies WHERE id=%s", (movie_id,)).fetchone()["edition"]

    def _movie(self, edition):
        return self.db.execute(
            "INSERT INTO movies (public_id, title, edition) VALUES (%s, %s, %s) RETURNING id",
            (f"edition-{uuid.uuid4().hex}", f"Stored {self.tag}", edition),
        ).fetchone()["id"]

    def _file_import(self, edition):
        return worker.persist_collection_import(
            "import_edition_test",
            {
                "status": "ok",
                "sourcePath": self.tag,
                "items": [{"title": f"File {self.tag}", "externalId": self.tag, "edition": edition}],
            },
            None,
        )

    def test_a_file_import_cuts_the_edition_and_lists_the_row(self):
        summary = self._file_import(WORDS)
        movie_id = summary["movies"][0]["id"]
        self.assertEqual(self._edition(movie_id), CUT)
        self.assertEqual(summary["rowReportCounts"], {"edition_shortened": 1})
        self.assertEqual(summary["rowReport"][0]["title"], f"File {self.tag}")
        self.assertIn("import_edition_shortened", [item["code"] for item in summary["warnings"]])
        # The title can be saved again, which is what the report was about.
        saved = self.client.patch(f"/api/next/movies/{movie_id}", json={"edition": CUT, "year": "2001"})
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))

    def test_a_file_import_that_changes_no_edition_reports_nothing(self):
        movie_id = self._file_import("Steelbook")["movies"][0]["id"]
        summary = self._file_import(WORDS)
        self.assertEqual(self._edition(movie_id), "Steelbook")
        self.assertNotIn("edition_shortened", summary["rowReportCounts"])

    def _add(self, body, movie_updates):
        def lookup(_conn, _payload, _actor, *args, **kwargs):
            return {"proposal": {"movieUpdates": movie_updates}, "sources": []}

        with mock.patch.object(na, "lookup_metadata_sources", lookup):
            response = self.client.post(
                "/api/next/import/movie",
                json={"title": f"Added {self.tag}", "importMode": "movie", **body},
            )
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        return response.get_json()

    def _assert_added_shortened(self, payload):
        self.assertEqual(self._edition(payload["movie"]["id"]), CUT)
        self.assertEqual(
            [(item["code"], item["field"], item["limit"]) for item in payload["warnings"]],
            [("import_edition_shortened", "edition", 160)],
        )

    def test_adding_a_title_cuts_a_long_hand_typed_edition_sent_by_a_client(self):
        # The web field stops at 160; another client of the route may not.
        self._assert_added_shortened(self._add({"releaseFallbackManual": True, "edition": WORDS}, {}))

    def test_adding_a_title_cuts_a_long_edition_from_a_source(self):
        self._assert_added_shortened(self._add({}, {"edition": WORDS}))

    def test_adding_a_title_cuts_a_long_edition_from_a_picked_release(self):
        self._assert_added_shortened(
            self._add({"releaseCandidate": {"title": f"Added {self.tag}", "edition": WORDS}}, {})
        )

    def test_adding_a_title_with_a_short_edition_warns_about_nothing(self):
        self.assertNotIn("warnings", self._add({"edition": "Steelbook"}, {"edition": "Steelbook"}))

    def test_the_photo_review_proposes_an_edition_that_can_be_confirmed(self):
        preview = self._post_photo_review({"photoReviewMode": "preview"})
        self.assertEqual(preview["draft"]["edition"], CUT)
        self.assertEqual([item["code"] for item in preview["warnings"]], ["import_edition_shortened"])

    def _post_photo_review(self, body):
        with mock.patch.object(na, "lookup_metadata_sources", lambda *args, **kwargs: {"proposal": {}, "sources": []}):
            response = self.client.post(
                "/api/next/import/movie",
                json={
                    "title": f"Photo {self.tag}",
                    "importMode": "movie",
                    "releaseCandidate": {"title": f"Photo {self.tag}", "edition": WORDS},
                    **body,
                },
            )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def test_a_metadata_refresh_cuts_a_long_edition(self):
        movie_id = self._movie(None)
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            metadata.apply_metadata_proposal(conn, movie_id, {"movieUpdates": {"edition": WORDS}})
        self.assertEqual(self._edition(movie_id), CUT)

    def test_the_v25_migration_cuts_a_long_edition_and_warns(self):
        legacy = sqlite3.connect(":memory:")
        self.addCleanup(legacy.close)
        legacy.row_factory = sqlite3.Row
        columns = (
            "added_at audio_tracks barcode content_ratings country edition edition_type format hdr id "
            "language location notes original_title owner_id packaging plot purchase_date "
            "purchase_price rating regions release_date runtime screen_ratios sort_title subtitles "
            "title updated_at year"
        ).split()
        legacy.execute(f"CREATE TABLE movies ({', '.join(columns)})")
        legacy.execute(
            "INSERT INTO movies (id, title, edition) VALUES (?, ?, ?)", (self.tag, f"Legacy {self.tag}", WORDS)
        )
        importer = legacy_import.NextImporter.__new__(legacy_import.NextImporter)
        importer.sqlite, importer.Jsonb, importer.user_ids, importer.movie_ids = legacy, Jsonb, {}, {}
        importer.summary = legacy_import.ImportSummary()
        # Only the film row is under test; the side tables have their own.
        for name in ("insert_movie_identifiers", "insert_movie_localizations", "import_legacy_genres",
                     "record_mapping", "link_movie_media"):
            setattr(importer, name, mock.MagicMock())
        importer.import_media = False
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            importer.import_movies(conn, uuid.uuid4())
            movie_id = importer.movie_ids.get(self.tag) or legacy_import.stable_uuid("movies", self.tag)
        self.assertEqual(self._edition(movie_id), CUT)
        self.assertEqual(len(importer.summary.warnings), 1)
        self.assertIn(f"Legacy {self.tag}", importer.summary.warnings[0])

    def test_saving_a_stored_long_edition_names_the_field_and_limit(self):
        movie_id = self._movie(WORDS)
        response = self.client.patch(f"/api/next/movies/{movie_id}", json={"year": "2001"})
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        body = response.get_json()
        self.assertEqual(
            (body["errorCode"], body["field"], body["limit"], body["error"]),
            ("field_too_long", "edition", 160, "edition must be 160 characters or fewer"),
        )
        # Refused, not silently cut.
        self.assertEqual(self._edition(movie_id), WORDS)


if __name__ == "__main__":
    unittest.main()

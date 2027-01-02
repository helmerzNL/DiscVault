"""Editions under the search on the add screen (next_import_editions.py)."""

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

import next_import_editions as editions

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "import-editions.js")
DATABASE_URL = os.environ.get("DATABASE_URL")


class ImportBodyTests(unittest.TestCase):
    def test_the_picked_edition_says_which_film_it_is(self):
        edition = {"title": "Heat", "year": "1995", "tmdbId": "949", "candidate": {"format": "4K UHD"}, "film": {}}
        body = editions.body_for_edition(
            {"title": "heat", "tmdbId": "1", "imdbId": "tt1", "selectedMovieCandidate": {"title": "Heat 1986"},
             "metadataPreview": {}, "format": "DVD", "importMode": "movie"},
            edition,
        )
        self.assertEqual((body["title"], body["year"], body["tmdbId"]), ("Heat", "1995", "949"))
        self.assertEqual(body["releaseCandidate"], {"format": "4K UHD"})
        for stale in ("imdbId", "selectedMovieCandidate", "metadataPreview"):
            self.assertNotIn(stale, body)
        self.assertEqual(body["importMode"], "movie")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class EditionHelperTests(unittest.TestCase):
    def run_js(self, expression):
        script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_a_barcode_asks_for_no_list(self):
        self.assertEqual(self.run_js("m.query({barcode: '8712626064312', title: 'Heat'})"), "")
        self.assertEqual(self.run_js("m.query({})"), "")
        self.assertEqual(self.run_js("m.query({title: 'Heat', year: '1995'})"), "title=Heat&year=1995")
        self.assertEqual(self.run_js("m.query({title: 'x', tmdbId: '949'})"), "tmdbId=949")


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class CatalogueEditionTests(unittest.TestCase):
    def setUp(self):
        # Everything is rolled back, the sync state included.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.generation = uuid.uuid4()
        self.title = f"Edition test {uuid.uuid4().hex[:8]}"
        self.db.execute(
            "INSERT INTO movievault_v2_sync_state (plugin_id, origin, active_generation) VALUES (%s, 'https://example.invalid', %s) "
            "ON CONFLICT (plugin_id) DO UPDATE SET active_generation = EXCLUDED.active_generation",
            (editions.MOVIEVAULT_V2_PLUGIN_ID, self.generation),
        )

    def _release(self, release_title, fmt, **values):
        release_id = uuid.uuid4()
        self.db.execute(
            "INSERT INTO movievault_v2_releases (generation, release_id, film_id, canonical_title, release_year,"
            " provider_ids, release_title, format, country_code, revision)"
            " VALUES (%s, %s, %s, %s, 1995, %s, %s, %s, %s, 1)",
            (self.generation, release_id, uuid.uuid4(), values.get("title", self.title),
             Jsonb({"tmdb": "949000001"}), release_title, fmt, values.get("country", "NL")),
        )
        return str(release_id)

    def test_releases_that_look_alike_are_one_choice(self):
        self._release("Disc", "Blu-ray")
        self._release("Disc", "Blu-ray")
        self._release("Disc", "4K UHD")
        self._release("Disc", "Blu-ray", country="DE")
        found = editions.catalogue_editions(self.db, title=self.title.upper())
        self.assertEqual(sorted((row["format"], row["countryCode"]) for row in found),
                         [("4K UHD", "NL"), ("Blu-ray", "DE"), ("Blu-ray", "NL")])
        self.assertEqual(found[0]["posterStatus"], "unavailable")

    def test_year_tmdb_and_the_like_pattern(self):
        self._release("Disc", "DVD")
        self.assertEqual(editions.catalogue_editions(self.db, title=self.title, year="1986"), [])
        self.assertEqual(len(editions.catalogue_editions(self.db, title="", tmdb_id="949000001")), 1)
        # A wildcard in a title is a character, not a wildcard.
        self.assertEqual(editions.catalogue_editions(self.db, title="%"), [])

    def test_a_picked_release_and_its_link(self):
        release_id = self._release("Collector", "4K UHD")
        picked = editions.picked_edition(self.db, release_id)
        self.assertEqual((picked["title"], picked["year"], picked["tmdbId"]), (self.title, "1995", "949000001"))
        self.assertEqual(picked["candidate"]["format"], "4K UHD")
        self.assertNotIn("audioTracks", picked["candidate"])
        self.assertIsNone(editions.picked_edition(self.db, str(uuid.uuid4())))
        self.assertIsNone(editions.picked_edition(self.db, "nonsense"))

        movie_id = self.db.execute(
            "INSERT INTO movies (public_id, title) VALUES (%s, %s) RETURNING id",
            (f"edition-{uuid.uuid4().hex}", self.title),
        ).fetchone()["id"]
        editions.link_movie_to_release(self.db, movie_id, str(uuid.uuid4()))
        editions.link_movie_to_release(self.db, movie_id, release_id)
        linked = self.db.execute(
            "SELECT identifier FROM movie_identifiers WHERE movie_id = %s AND provider_id = %s",
            (movie_id, editions.MOVIEVAULT_V2_PLUGIN_ID),
        ).fetchall()
        self.assertEqual([row["identifier"] for row in linked], [release_id])


class EditionWiringTests(unittest.TestCase):
    def test_the_script_is_served_cached_and_loaded(self):
        url = "/api/next/app/js/import-editions.js"
        for parts in (("frontend", "service-worker.js"), ("backend", "next_views_ui.py")):
            with open(os.path.join(APP_DIR, *parts), encoding="utf-8") as handle:
                self.assertIn(url, handle.read())


if __name__ == "__main__":
    unittest.main()

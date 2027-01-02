"""The one search field on the add screen (import-search.js).

A title, a barcode or an IMDb/TMDB link is put in the fields the search already
reads. The parser runs under node.
"""

import json
import os
import shutil
import subprocess
import unittest

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "import-search.js")


def _read(*parts):
    with open(os.path.join(APP_DIR, *parts), encoding="utf-8") as handle:
        return handle.read()


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SearchParserTests(unittest.TestCase):
    def run_js(self, expression):
        script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def found(self, text):
        return {key: value for key, value in self.run_js(f"m.parse({json.dumps(text)})").items() if value}

    def test_a_title_and_a_year_in_brackets(self):
        self.assertEqual(self.found("  Heat  (1995) "), {"title": "Heat", "year": "1995"})
        self.assertEqual(self.found("Blade Runner 2049"), {"title": "Blade Runner 2049"})

    def test_a_short_number_is_a_title(self):
        for title in ("1917", "300", "2012"):
            self.assertEqual(self.found(title), {"title": title})

    def test_a_barcode_may_be_spaced(self):
        self.assertEqual(self.found("8 712626 064312"), {"barcode": "8712626064312"})
        self.assertEqual(self.found("50518903-15526"), {"barcode": "5051890315526"})

    def test_imdb_and_tmdb(self):
        self.assertEqual(self.found("tt0113277"), {"imdbId": "tt0113277"})
        self.assertEqual(self.found("https://www.imdb.com/title/tt0113277/?ref_=x"), {"imdbId": "tt0113277"})
        self.assertEqual(self.found("https://www.themoviedb.org/movie/949-heat"), {"tmdbId": "949"})

    def test_a_series_link_is_not_read_as_a_film(self):
        self.assertEqual(self.found("https://www.themoviedb.org/tv/1396"), {"unsupported": "tmdbSeries"})

    def test_fields_filled_by_a_scan_are_shown(self):
        self.assertEqual(self.run_js("m.describe({barcode: '8712626064312', title: 'x'})"), "8712626064312")
        self.assertFalse(self.run_js("m.matches('Heat', {barcode: '8712626064312'})"))
        self.assertTrue(self.run_js("m.matches('Heat (1995)', {title: 'Heat', year: '1995'})"))


class SearchWiringTests(unittest.TestCase):
    def test_the_script_is_served_cached_and_loaded(self):
        url = "/api/next/app/js/import-search.js"
        self.assertIn('"import-search.js"', _read("backend", "next_static.py"))
        self.assertIn(url, _read("frontend", "service-worker.js"))
        self.assertIn(url, _read("backend", "next_views_ui.py"))


if __name__ == "__main__":
    unittest.main()

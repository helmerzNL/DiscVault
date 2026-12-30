"""The specifications view of the film page (frontend/js/movie-spec-view.js).

What fails quietly here is pinned:

* a value is escaped, also inside a chip;
* a field without a value leaves no row, a section without rows no heading;
* a missing layout script falls back to the tabs instead of to an empty page;
* the view is a preference of its own, not a third interface style.
"""

import json
import os
import subprocess
import sys
import unittest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "movie-spec-view.js")

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import next_preferences  # noqa: E402
from next_static import NEXT_SCRIPT_ASSETS  # noqa: E402


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


UI = _read(os.path.join(BACKEND_DIR, "next_views_ui.py"))


def _node(expression: str):
    script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


class SpecViewLayoutTests(unittest.TestCase):
    def test_a_list_is_one_chip_per_value_without_repeats(self):
        html = _node("m.valueHtml(['Dutch', '', 'English', 'Dutch', null])")
        self.assertEqual(html, '<ul class="spec-chips"><li>Dutch</li><li>English</li></ul>')

    def test_text_from_the_user_is_escaped_everywhere(self):
        html = _node("m.html({main: [{title: '<t>', fields: [['<l>', '<v>'], ['x', ['<c>']], ['y', {text: '<o>'}]]}]})")
        for raw in ("<t>", "<l>", "<v>", "<c>", "<o>"):
            self.assertNotIn(raw, html)

    def test_empty_fields_and_sections_leave_nothing(self):
        html = _node(
            "m.html({main: [{title: 'Gone', fields: [['a', ''], ['b', []], ['c', null], ['d', {text: '', html: '<i></i>'}]]},"
            "{title: 'Kept', fields: [['e', 0]]}], side: [{title: 'Side', fields: [['f', undefined]]}]})"
        )
        self.assertNotIn("Gone", html)
        self.assertNotIn("spec-side", html)
        self.assertEqual(html.count("spec-row"), 1)

    def test_every_disc_is_a_part_of_its_own(self):
        html = _node(
            "m.sectionHtml({title: 'S', fields: [], parts: ["
            "{title: 'Disc 1', fields: [['r', ['2160p']]]}, {title: 'Disc 2', fields: [['r', ['1080p']]]}, {title: 'Disc 3', fields: []}]})"
        )
        self.assertEqual(html.count("spec-part"), 2)

    def test_nothing_at_all_says_so(self):
        self.assertIn("No data", _node("m.html({main: [], side: []}, 'No data')"))


class SpecViewWiringTests(unittest.TestCase):
    def test_the_module_is_served_and_precached(self):
        self.assertIn("movie-spec-view.js", NEXT_SCRIPT_ASSETS)
        self.assertIn('<script src="/api/next/app/js/movie-spec-view.js" defer></script>', UI)
        self.assertIn('"/api/next/app/js/movie-spec-view.js"', _read(os.path.join(APP_DIR, "frontend", "service-worker.js")))

    def test_the_preference_is_validated_and_defaults_to_tabs(self):
        self.assertEqual(next_preferences.APP_PREFERENCE_DEFAULTS["movie_detail_view"], "tabs")
        self.assertIn("movie_detail_view", next_preferences.APP_PREFERENCE_SECTIONS["appearance"])
        self.assertEqual(next_preferences.validate_app_preference("movie_detail_view", "specs"), "specs")
        with self.assertRaises(next_preferences.NextApiError):
            next_preferences.validate_app_preference("movie_detail_view", "clz")

    def test_the_backdrop_is_a_choice_and_off_by_default(self):
        self.assertIs(next_preferences.APP_PREFERENCE_DEFAULTS["show_movie_backdrop"], False)
        self.assertIn("show_movie_backdrop", next_preferences.APP_BOOLEAN_PREFERENCES)
        self.assertIn("show_movie_backdrop", next_preferences.APP_PREFERENCE_SECTIONS["library"])
        # A snapshot from an older server says nothing, and nothing means off.
        self.assertIn('preferences.show_movie_backdrop !== true ? ""', UI)
        self.assertIn('["show_movie_backdrop", "preferences.showMovieBackdrop", "preferences.showMovieBackdropHelp"]', UI)

    def test_without_the_script_the_tabs_stay(self):
        self.assertIn('preferences.movie_detail_view === "specs" && !!window.DiscVaultSpecView', UI)

    def test_the_choice_is_on_the_film_page_and_in_the_preferences(self):
        self.assertEqual(UI.count('data-movie-detail-view-choice="specs"'), 2)


if __name__ == "__main__":
    unittest.main()

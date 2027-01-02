"""How the page reads a film's external score (TMDB's vote average).

Filtering on it is done by the filter builder (test_next_library_rules.py); the
library still sorts on it and shows it, with the code under test here. The claim
that earns this the most is the one about a stored **zero**: TMDB writes
``vote_average = 0.0`` for a film nobody has voted on, and DiscVault stores that
string like any other. Read as a number it is a perfectly good score below all
others, so every unscored film would sort as the worst of the library.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
NEXT_VIEWS_UI_PATH = os.path.join(BACKEND_DIR, "next_views_ui.py")
I18N_DIR = os.path.abspath(os.path.join(BACKEND_DIR, "..", "frontend", "i18n", "next"))

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

NODE = shutil.which("node")

def _source() -> str:
    with open(NEXT_VIEWS_UI_PATH, "r", encoding="utf-8") as handle:
        return handle.read()


def _function_source(source: str, name: str) -> str:
    """The whole of ``function name(...) { ... }``, by brace matching."""
    start = source.index("function %s(" % name)
    depth = 0
    index = source.index("{", start)
    for position in range(index, len(source)):
        char = source[position]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
    raise AssertionError("unbalanced braces reading %s" % name)


HARNESS_DRIVER = """
const cases = JSON.parse(process.argv[2]);
const out = cases.map((item) => {
  if (item.fn === "movieScoreNumber") return movieScoreNumber(item.movie);
  throw new Error("unknown case: " + item.fn);
});
process.stdout.write(JSON.stringify(out));
"""


def _harness_source() -> str:
    source = _source()
    return "\n".join(
        [
            _function_source(source, "movieScoreNumber"),
            HARNESS_DRIVER,
        ]
    )


@unittest.skipUnless(NODE, "node is not available")
class ScoreFilterBehaviourTests(unittest.TestCase):
    """The shipped helper, executed."""

    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.mkdtemp(prefix="dv-score-filter-")
        cls.harness = os.path.join(cls.tempdir, "score-filter-harness.mjs")
        with open(cls.harness, "w", encoding="utf-8") as handle:
            handle.write(_harness_source())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tempdir, ignore_errors=True)

    def run_cases(self, cases):
        result = subprocess.run(
            [NODE, self.harness, json.dumps(cases)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def score_of(self, *movies):
        return self.run_cases([{"fn": "movieScoreNumber", "movie": m} for m in movies])

    def test_a_stored_zero_is_no_score_rather_than_a_score_of_zero(self):
        # The same 0 an absent score reads as, so neither is ranked as a score.
        self.assertEqual(self.score_of({"rating": "0"}, {"rating": "0.0"}), [0, 0])

    def test_an_absent_score_reads_as_zero_in_every_shape(self):
        self.assertEqual(
            self.score_of({}, {"rating": ""}, {"rating": None}, {"rating": "  "}),
            [0, 0, 0, 0],
        )

    def test_a_score_is_read_from_the_column_and_from_older_metadata(self):
        # The library page carries `rating` as a column; a payload built before
        # that carries it inside `metadata`, which is the chain movieScoreLabel
        # already follows on the detail page.
        self.assertEqual(
            self.score_of({"rating": "7.4"}, {"metadata": {"rating": "6.1"}}),
            [7.4, 6.1],
        )

    def test_a_non_numeric_score_is_not_a_score(self):
        self.assertEqual(self.score_of({"rating": "n/a"}), [0])

class ScoreFilterCopyTests(unittest.TestCase):
    """The word used for it."""

    @classmethod
    def setUpClass(cls):
        cls.source = _source()
        with open(os.path.join(I18N_DIR, "en-US.json"), encoding="utf-8") as handle:
            cls.en = json.load(handle)

    def test_the_label_matches_the_word_the_detail_page_uses(self):
        # "Score" on the detail page and "Rating" in the filter would read as two
        # different numbers. There are three on a film -- the external score, the
        # personal one, and the age rating -- so the wording is what separates them.
        self.assertEqual(self.en["collection.scoreFilter"], self.en["movieDetail.externalScore"])


if __name__ == "__main__":
    unittest.main()

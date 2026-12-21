"""changelog.py: validator, collect, release notes and the pull request check."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import changelog as cl  # noqa: E402

GOOD = {"type": "new", "en": "Something new.", "nl": "Iets nieuws."}


def write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class ValidatorTests(unittest.TestCase):
    def errors(self, **over):
        return cl.validate_entry({**GOOD, **over}, "x")

    def test_good_entry(self):
        self.assertEqual(self.errors(), [])

    def test_missing_language_is_an_error(self):
        entry = dict(GOOD)
        del entry["nl"]
        self.assertTrue(any("'nl'" in e for e in cl.validate_entry(entry, "x")))

    def test_unknown_type_and_key(self):
        self.assertTrue(self.errors(type="feature"))
        self.assertTrue(self.errors(de="Neu"))

    def test_one_plain_line(self):
        self.assertTrue(self.errors(en="a\nb"))
        self.assertTrue(self.errors(en="<b>bold</b>"))
        self.assertTrue(self.errors(en="**bold**"))
        self.assertTrue(self.errors(en="x" * 301))
        self.assertEqual(self.errors(en="x" * 300), [])

    def test_empty_entries_refused(self):
        self.assertTrue(cl.validate_entries([], "f"))


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_collects_and_removes_valid_fragments_and_keeps_bad_ones(self):
        write(self.app / "changelog.d" / "a.json", {"entries": [{**GOOD, "type": "fix"}, GOOD]})
        write(self.app / "changelog.d" / "bad.json", {"entries": [{"type": "new", "en": "only english"}]})
        target = cl.collect("27.0.46", "2026-12-21", self.app)
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "27.0.46")
        self.assertEqual([e["type"] for e in data["entries"]], ["new", "fix"])  # new before fix
        self.assertFalse((self.app / "changelog.d" / "a.json").exists())
        self.assertTrue((self.app / "changelog.d" / "bad.json").exists())
        self.assertTrue(any(e.startswith("bad.json") for e in cl.validate_tree(self.app)[1]))

    def test_no_fragments_writes_nothing_and_second_run_counts_nothing_twice(self):
        self.assertIsNone(cl.collect("27.0.46", "2026-12-21", self.app))
        write(self.app / "changelog.d" / "a.json", {"entries": [GOOD]})
        self.assertIsNotNone(cl.collect("27.0.46", "2026-12-21", self.app))
        self.assertIsNone(cl.collect("27.0.47", "2026-12-21", self.app))
        self.assertFalse((self.app / "changelog" / "27.0.47.json").exists())

    def test_versioned_file_must_name_its_own_version(self):
        write(self.app / "changelog" / "27.0.1.json", {"version": "27.0.2", "date": "2026-12-21", "entries": [GOOD]})
        self.assertTrue(cl.validate_tree(self.app)[1])


class NotesTests(unittest.TestCase):
    def test_english_then_dutch_newest_first_numeric_order_and_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            for version in ("27.0.9", "27.0.10"):
                write(app / "changelog" / f"{version}.json", {"version": version, "date": "2026-12-21", "entries": [{**GOOD, "en": f"E{version}", "nl": f"N{version}"}]})
            notes = cl.render_notes(cl.notes_for("27.0.10", None, app), compare_url="https://x/compare")
            self.assertLess(notes.index("E27.0.10"), notes.index("E27.0.9"))
            self.assertLess(notes.index("E27.0.9"), notes.index("N27.0.10"))
            self.assertIn("### New", notes)
            self.assertIn("### Nieuw", notes)
            self.assertIn("https://x/compare", notes)
            only_new = cl.notes_for("27.0.10", "27.0.9", app)
            self.assertEqual([v["version"] for v in only_new], ["27.0.10"])
            self.assertEqual(cl.notes_for("27.0.10", "27.0.10", app), [])


class PullRequestCheckTests(unittest.TestCase):
    def test_code_without_fragment_fails_with_a_fix_hint(self):
        errors = cl.check_pr(["app/backend/next_app.py"], [], set())
        self.assertIn("changelog.d", errors[0])

    def test_label_documentation_and_tests_need_nothing(self):
        self.assertEqual(cl.check_pr(["app/backend/next_app.py"], [], {"no-changelog"}), [])
        self.assertEqual(cl.check_pr(["AGENTS.md", "docs/x.md"], [], set()), [])
        self.assertEqual(cl.check_pr(["app/backend/tests/test_x.py"], [], set()), [])

    def test_a_wrong_fragment_fails_even_with_the_label(self):
        bad = cl.ROOT / "app" / "changelog.d" / "zz-test-bad.json"
        write(bad, {"entries": [{"type": "new", "en": "only english"}]})
        try:
            errors = cl.check_pr(["app/backend/next_app.py"], ["app/changelog.d/zz-test-bad.json"], {"no-changelog"})
        finally:
            bad.unlink()
        self.assertTrue(errors)


class RepositoryTests(unittest.TestCase):
    def test_the_repository_changelog_is_valid(self):
        self.assertEqual(cl.validate_tree()[1], [])

    def test_dockerfile_copies_the_changelog(self):
        self.assertIn("COPY changelog ", (cl.APP_DIR / "Dockerfile.v26").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

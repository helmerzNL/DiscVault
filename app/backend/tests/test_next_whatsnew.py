"""What's new: the route's payload, and the pop-up module's rules."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_whatsnew as wn  # noqa: E402

JS = (Path(repo_root) / "app" / "frontend" / "js" / "whatsnew.js").read_text(encoding="utf-8")
I18N = Path(repo_root) / "app" / "frontend" / "i18n" / "next"
KEYS = [
    "whatsNew.title", "whatsNew.button", "whatsNew.done", "whatsNew.empty", "whatsNew.unavailable",
    "whatsNew.sectionNew", "whatsNew.sectionImproved", "whatsNew.sectionFixed",
]


def entry(n):
    return {"type": "new", "en": f"English {n}", "nl": f"Nederlands {n}"}


class PayloadTests(unittest.TestCase):
    def setUp(self):
        wn.clear_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        for version in ("27.0.9", "27.0.10", "27.0.11"):
            (self.dir / f"{version}.json").write_text(
                json.dumps({"version": version, "date": "2026-12-21", "entries": [entry(version)]}), encoding="utf-8")

    def payload(self, **kw):
        wn.clear_cache()
        return wn.whats_new_payload(changelog_dir=self.dir, build_version=kw.pop("build", "27.0.11"), **kw)

    def test_newest_first_in_the_asked_language_with_numeric_order(self):
        out = self.payload(lang="nl-NL")
        self.assertEqual([v["version"] for v in out["versions"]], ["27.0.11", "27.0.10", "27.0.9"])
        self.assertEqual(out["versions"][0]["entries"][0]["text"], "Nederlands 27.0.11")
        self.assertEqual(self.payload(lang="de-DE")["versions"][0]["entries"][0]["text"], "English 27.0.11")

    def test_versions_newer_than_running_are_left_out(self):
        self.assertEqual(self.payload(build="27.0.10")["versions"][0]["version"], "27.0.10")

    def test_since_limit_and_garbage(self):
        self.assertEqual([v["version"] for v in self.payload(since="27.0.10")["versions"]], ["27.0.11"])
        self.assertEqual(len(self.payload(since="not-a-version")["versions"]), 3)
        self.assertEqual(len(self.payload(limit="1")["versions"]), 1)
        self.assertEqual(len(self.payload(limit="abc")["versions"]), 3)

    def test_development_build_announces_nothing(self):
        out = self.payload(build="dev")
        self.assertEqual((out["current"], out["versions"]), ("", []))

    def test_unreadable_file_and_missing_folder(self):
        (self.dir / "27.0.12.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(len(self.payload(build="27.0.12")["versions"]), 3)
        wn.clear_cache()
        self.assertEqual(wn.whats_new_payload(changelog_dir=self.dir / "nope", build_version="27.0.1")["versions"], [])


class FrontendTests(unittest.TestCase):
    def test_text_is_never_markup(self):
        self.assertNotIn("innerHTML", JS)
        self.assertNotIn("insertAdjacentHTML", JS)

    def test_remembered_when_shown_and_guarded_storage(self):
        self.assertLess(JS.index("remember(result.current); // when shown"), JS.index("openDialog(render(result.versions))"))
        self.assertIn("try {\n      var value = root.localStorage", JS)

    def test_script_is_whitelisted_wired_cached_and_copied(self):
        from app.backend.next_static import NEXT_SCRIPT_ASSETS
        self.assertIn("whatsnew.js", NEXT_SCRIPT_ASSETS)
        ui = (Path(repo_root) / "app" / "backend" / "next_views_ui.py").read_text(encoding="utf-8")
        self.assertIn("/api/next/app/js/whatsnew.js", ui)
        self.assertIn("DiscVaultWhatsNew.maybeShow()", ui)
        self.assertIn('id="profileWhatsNewButton"', ui)
        sw = (Path(repo_root) / "app" / "frontend" / "service-worker.js").read_text(encoding="utf-8")
        self.assertIn("/api/next/app/js/whatsnew.js", sw)
        self.assertIn('"/api/next/whats-new"', sw)

    def test_every_locale_has_the_texts(self):
        for path in I18N.glob("*.json"):
            catalog = json.loads(path.read_text(encoding="utf-8"))
            for key in KEYS:
                self.assertTrue(catalog.get(key), f"{path.name} lacks {key}")
        nl = json.loads((I18N / "nl-NL.json").read_text(encoding="utf-8"))
        en = json.loads((I18N / "en-US.json").read_text(encoding="utf-8"))
        for key in KEYS:
            if key != "whatsNew.sectionNew":  # "Nieuw" vs "New" differ anyway; guard the rest
                self.assertNotEqual(nl[key], en[key], key)


if __name__ == "__main__":
    unittest.main()

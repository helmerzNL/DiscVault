"""The add screen: the film by default, a box set by choice, and by hand."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    from app.backend.next_app import hand_typed_release
except ImportError:  # pragma: no cover - the backend runs from its own folder too
    from next_app import hand_typed_release

SCRIPT = Path(__file__).resolve().parents[2] / "frontend" / "js" / "import-choice.js"


@unittest.skipUnless(shutil.which("node"), "node is needed to run the page helpers")
class ImportChoiceScriptTests(unittest.TestCase):
    def run_js(self, expression: str):
        code = f"const api = require({json.dumps(str(SCRIPT))}); console.log(JSON.stringify({expression}));"
        done = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def preselects(self, proposal, barcode="", has_film=True):
        search = {"barcode": barcode, "hasFilm": has_film}
        return self.run_js(f"api.preselects({json.dumps(proposal)}, {json.dumps(search)})")

    def test_a_title_search_never_picks_the_box_set(self):
        self.assertFalse(self.preselects({"title": "Trilogy", "boxSetEvidence": {"barcodeMatch": True}}))
        self.assertFalse(self.preselects({"title": "Trilogy"}, has_film=False))

    def test_the_sets_own_barcode_picks_it(self):
        self.assertTrue(self.preselects({"boxSetEvidence": {"barcodeMatch": True}}, "8712609000001"))
        self.assertTrue(self.preselects({"barcode": "8712609000001"}, "8712609000001"))
        self.assertTrue(self.preselects({}, "8712609000001", has_film=False))
        self.assertFalse(self.preselects({"barcode": "8712609000002"}, "8712609000001"))

    def test_a_photographed_box_set_stays_picked(self):
        self.assertTrue(self.preselects({"memberSource": "photo_recognition"}))

    def test_by_hand_is_a_film_and_keeps_what_was_found_only_for_the_same_title(self):
        entry = {"title": "Testfilm", "year": "1999", "format": "DVD", "edition": " Steelbook ", "barcode": ""}
        found = {"title": "testfilm", "year": "1999", "tmdbId": "42", "imdbId": "tt1"}
        request = self.run_js(f"api.manualRequest({json.dumps(entry)}, {json.dumps(found)})")
        self.assertEqual(request["importMode"], "movie")
        self.assertTrue(request["boxSetDeclined"])
        self.assertTrue(request["releaseFallbackManual"])
        self.assertEqual(request["releaseCandidate"], {"format": "DVD", "edition": "Steelbook"})
        self.assertEqual((request["tmdbId"], request["imdbId"]), ("42", "tt1"))
        other = self.run_js(
            f"api.manualRequest({json.dumps({**entry, 'title': 'Iets anders'})}, {json.dumps(found)})"
        )
        self.assertEqual((other["tmdbId"], other["imdbId"]), ("", ""))


class HandTypedReleaseTests(unittest.TestCase):
    def test_the_film_stays_and_another_pressings_release_goes(self):
        payload = {"title": "Testfilm", "year": "1999", "format": "4K UHD", "edition": "Steelbook",
                   "barcode": "111", "releaseTitle": "Testfilm SE", "audioTracks": ["x"]}
        proposal = {"movieUpdates": {"title": "Testfilm", "barcode": "111", "edition": "Steelbook"},
                    "technicalUpdates": {"hdr": "HDR10"}, "discs": [{}], "metadataUpdates": {"director": "A"}}
        kept, cleaned = hand_typed_release(payload, proposal, {"format": "DVD"}, {"format": "DVD"})
        self.assertEqual(kept, {"title": "Testfilm", "year": "1999", "format": "DVD"})
        self.assertEqual(cleaned["movieUpdates"], {"title": "Testfilm"})
        self.assertEqual(cleaned["technicalUpdates"], {})
        self.assertIsNone(cleaned["discs"])
        self.assertEqual(cleaned["metadataUpdates"], {"director": "A"})


if __name__ == "__main__":
    unittest.main()

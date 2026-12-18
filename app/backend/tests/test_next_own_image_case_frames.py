"""The case around an own image is drawn at display time and never stored.

Rules from App-Guidance `own-image-crop-and-case-frames.md`, section 3. The
decision function is run in Node rather than read as text, because a rule that
only exists in a source assertion is a rule nobody has checked.
"""

import json
import os
import shutil
import subprocess
import unittest


APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FRAMES_JS = os.path.join(APP_DIR, "frontend", "js", "own-image-case-frames.js")
VIEWS = os.path.join(APP_DIR, "backend", "next_views_ui.py")
STATIC = os.path.join(APP_DIR, "backend", "next_static.py")

NODE = shutil.which("node")

HARNESS = """
const frames = require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
const out = cases.map((c) => frames.DiscVaultCaseFrames.decide(c));
process.stdout.write(JSON.stringify(out));
"""

# 1000:1225 is the Blu-ray / 4K window; 130:184 the DVD one; 12:148 the spine.
BLURAY = {"width": 1000, "height": 1225}
DVD = {"width": 130, "height": 184}
SPINE = {"width": 12, "height": 148}


def decide(cases):
    wrapper = "const g = globalThis; module.exports = {};\n"
    code = wrapper + open(FRAMES_JS, encoding="utf-8").read() + "\nmodule.exports.DiscVaultCaseFrames = globalThis.DiscVaultCaseFrames;"
    result = subprocess.run(
        [NODE, "-e", HARNESS.replace("require(process.argv[1])", "(() => { const m = {exports: {}}; new Function('module', 'exports', process.argv[1])(m, m.exports); return m.exports; })()"),
         code, json.dumps(cases)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class CaseFrameDecisionTests(unittest.TestCase):
    def test_a_4k_uhd_scan_gets_the_4k_case(self):
        out = decide([{"label": "front", "format": "4K_UHD", "carrier": "keep_case", **BLURAY}])
        self.assertEqual(out, [{"family": "uhd", "side": "front"}])

    def test_4k_uhd_plus_blu_ray_is_one_package_in_a_4k_case(self):
        out = decide([{"label": "back", "format": "4K_UHD_BLURAY", "carrier": None, **BLURAY}])
        self.assertEqual(out, [{"family": "uhd", "side": "back"}])

    def test_blu_ray_and_dvd_get_their_own_case(self):
        out = decide([
            {"label": "front", "format": "BLURAY", "carrier": "eco_case", **BLURAY},
            {"label": "front", "format": "DVD", "carrier": "multi_disc_case", **DVD},
        ])
        self.assertEqual(out, [{"family": "bluray", "side": "front"}, {"family": "dvd", "side": "front"}])

    def test_the_spine_gets_a_spine_case(self):
        out = decide([{"label": "spine", "format": "BLURAY", "carrier": "", **SPINE}])
        self.assertEqual(out, [{"family": "bluray", "side": "spine"}])

    def test_only_front_back_and_spine_are_framed(self):
        for label in ("insert", "disc", "other", ""):
            with self.subTest(label=label):
                self.assertEqual(decide([{"label": label, "format": "BLURAY", **BLURAY}]), [None])

    def test_formats_without_a_family_are_not_framed(self):
        for fmt in ("HD_DVD", "LASERDISC", "VCD_SVCD", "", None):
            with self.subTest(fmt=fmt):
                self.assertEqual(decide([{"label": "front", "format": fmt, **BLURAY}]), [None])

    def test_a_steelbook_is_not_a_plastic_case(self):
        for carrier in ("steelbook", "digipak", "mediabook", "digibook"):
            with self.subTest(carrier=carrier):
                self.assertEqual(
                    decide([{"label": "front", "format": "4K_UHD", "carrier": carrier, **BLURAY}]), [None]
                )

    def test_the_carrier_is_compared_case_insensitively(self):
        out = decide([{"label": "front", "format": "bluray", "carrier": "Keep_Case", **BLURAY}])
        self.assertEqual(out, [{"family": "bluray", "side": "front"}])

    def test_a_scan_more_than_8_percent_off_the_window_is_not_framed(self):
        near = {"width": 1000, "height": 1225 * 1.07}   # just inside
        far = {"width": 1000, "height": 1225 * 1.10}    # just outside
        out = decide([
            {"label": "front", "format": "BLURAY", **near},
            {"label": "front", "format": "BLURAY", **far},
        ])
        self.assertEqual(out[0], {"family": "bluray", "side": "front"})
        self.assertIsNone(out[1])

    def test_a_scan_without_known_dimensions_is_not_framed(self):
        self.assertEqual(
            decide([{"label": "front", "format": "BLURAY", "width": 0, "height": 0}]), [None]
        )


class CaseFrameWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(VIEWS, encoding="utf-8") as handle:
            cls.views = handle.read()
        with open(FRAMES_JS, encoding="utf-8") as handle:
            cls.frames = handle.read()

    def test_the_script_is_whitelisted_and_loaded(self):
        with open(STATIC, encoding="utf-8") as handle:
            self.assertIn('"own-image-case-frames.js"', handle.read())
        self.assertIn('/api/next/app/js/own-image-case-frames.js', self.views)

    def test_all_nine_cases_are_present_with_the_official_logos(self):
        for family in ("dvd", "bluray", "uhd"):
            for side in ("front", "back", "spine"):
                with self.subTest(case=f"{family}-{side}"):
                    self.assertIn(f'"{family}-{side}"', self.frames)
        # Only the Blu-ray and 4K UHD fronts carry a logo: the back has no band,
        # the spine's band is too narrow to read one, and the DVD case has none.
        self.assertEqual(self.frames.count('id=\\"logo\\"'), 2)

    def test_the_card_draws_the_case_but_keeps_the_clean_url(self):
        start = self.views.index("function ownImageCardHtml(")
        card = self.views[start : self.views.index("function ownImagePendingCardHtml(", start)]
        self.assertIn("framer.decide(", card)
        self.assertIn("framer.svg(frame, image.url, label)", card)
        # Share and the other actions read the tile, so it must carry the scan,
        # never a rendered case.
        self.assertIn('data-own-image-url="${escapeHtml(image.url || "")}"', card)

    def test_only_a_film_is_given_a_case_context(self):
        self.assertIn('renderOwnImages("movie", detail, {', self.views)
        self.assertIn('renderOwnImages("container", detail);', self.views)
        self.assertIn('renderOwnImages("series", detail);', self.views)

    def test_nothing_in_the_upload_path_draws_a_case(self):
        start = self.views.index("async function saveOwnImageWizard(")
        save = self.views[start : self.views.index("function onOwnImageWizardClick(", start)]
        self.assertNotIn("DiscVaultCaseFrames", save)


if __name__ == "__main__":
    unittest.main()

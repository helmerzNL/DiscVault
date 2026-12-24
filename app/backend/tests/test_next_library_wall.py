"""The poster wall must size itself as the shared spec says.

The rule is App-Guidance ``projects/discvault/specs/library-poster-wall.md`` section 3, with
the PWA's own target widths from section 6:
``columns = clamp(floor(width / target), min, max)``. ``library-wall.js`` is run for real
(node) so these check what it computes, not what it says.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_APP_DIR = os.path.abspath(os.path.join(BACKEND_DIR, ".."))

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import next_static  # noqa: E402

WALL_JS = os.path.join(REPO_APP_DIR, "frontend", "js", "library-wall.js")
VIEWS_UI = os.path.join(REPO_APP_DIR, "backend", "next_views_ui.py")
SERVICE_WORKER = os.path.join(REPO_APP_DIR, "frontend", "service-worker.js")
I18N_DIR = os.path.join(REPO_APP_DIR, "frontend", "i18n", "next")
WALL_KEYS = (
    "collection.viewWall",
    "collection.wallSize",
    "collection.wallSizeSmall",
    "collection.wallSizeMedium",
    "collection.wallSizeLarge",
)

NODE_SCRIPT = r"""
const wall = require(process.argv[1]);
const out = {};
const widths = [358, 430, 844, 1024, 1900];
for (const size of ["small", "medium", "large"]) {
  out[size] = widths.map((w) => wall.wallColumnCount(w, size));
}
out.degenerate = [0, -5, NaN, Infinity, undefined, "x"].map((w) => wall.wallColumnCount(w, "medium"));
out.clamped = [wall.wallColumnCount(100000, "small"), wall.wallColumnCount(100000, "medium"), wall.wallColumnCount(100000, "large")];
out.normalize = ["small", "medium", "large", "huge", null, undefined, ""].map(wall.normalizeWallSize);
out.pinch = [
  wall.sizeAfterPinch("medium", 1.2), wall.sizeAfterPinch("medium", 0.8),
  wall.sizeAfterPinch("large", 2), wall.sizeAfterPinch("small", 0.1),
  wall.sizeAfterPinch("medium", 1.14), wall.sizeAfterPinch("medium", 0.86), wall.sizeAfterPinch("medium", NaN)
];
let monotonic = true;
for (let w = 1; w <= 3000; w += 1) {
  const s = wall.wallColumnCount(w, "small"), m = wall.wallColumnCount(w, "medium"), l = wall.wallColumnCount(w, "large");
  if (!(s >= m && m >= l)) monotonic = false;
}
out.monotonic = monotonic;
console.log(JSON.stringify(out));
"""


class NextLibraryWallTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_column_rule_matches_the_spec_table(self):
        result = subprocess.run(["node", "-e", NODE_SCRIPT, WALL_JS], capture_output=True, text=True, check=True)
        out = json.loads(result.stdout)
        # Spec section 6: phone portrait (358-430), landscape (844), tablet (1024), desktop (1900).
        self.assertEqual(out["small"], [4, 4, 9, 11, 14])
        self.assertEqual(out["medium"], [3, 3, 6, 8, 10])
        self.assertEqual(out["large"], [2, 2, 4, 5, 7])
        # A width of 0, negative or infinite gives the lower bound; huge widths hit the upper.
        self.assertEqual(out["degenerate"], [3] * 6)
        self.assertEqual(out["clamped"], [14, 10, 7])
        # Unknown stored values are medium.
        self.assertEqual(out["normalize"], ["small", "medium", "large", "medium", "medium", "medium", "medium"])
        # Spread = one size larger, pinch = one smaller, ends stay, under 15 % nothing.
        self.assertEqual(out["pinch"], ["large", "small", "large", "small", "medium", "medium", "medium"])
        # At every width a smaller size shows at least as many posters as a larger one.
        self.assertTrue(out["monotonic"])

    def test_script_is_served_precached_and_loaded_before_the_spa(self):
        self.assertIn("library-wall.js", next_static.NEXT_SCRIPT_ASSETS)
        with open(SERVICE_WORKER, encoding="utf-8") as handle:
            self.assertIn("/api/next/app/js/library-wall.js", handle.read())
        with open(VIEWS_UI, encoding="utf-8") as handle:
            source = handle.read()
        tag = '<script src="/api/next/app/js/library-wall.js"></script>'
        self.assertEqual(source.count(tag), 1)
        # Synchronous, and ahead of the inline SPA that reads window.DiscVaultLibraryWall.
        self.assertLess(source.index(tag), source.index("const libraryWall = window.DiscVaultLibraryWall"))

    def test_views_are_posters_wall_list_in_both_toolbars(self):
        with open(VIEWS_UI, encoding="utf-8") as handle:
            source = handle.read()
        for control in ("libraryViewModeControl", "locationDetailViewModeControl"):
            start = source.index(f'id="{control}"')
            block = source[start:source.index("</div>", start)]
            order = [block.index(f'data-library-view-mode="{mode}"') for mode in ("poster", "wall", "list")]
            self.assertEqual(order, sorted(order), control)
        for prefix in ("collection", "locationDetail"):
            self.assertIn(f'id="{prefix}WallSizeTrigger"', source)
            self.assertIn(f'"{prefix}WallSizeMenu"', source)
        for size in ("small", "medium", "large"):
            self.assertEqual(source.count(f'data-wall-size-option="{size}"'), 2)

    def test_wall_tile_is_only_the_poster(self):
        with open(VIEWS_UI, encoding="utf-8") as handle:
            source = handle.read()
        start = source.index("function libraryWallTileHtml(item)")
        body = source[start:source.index("function libraryPosterCardHtml", start)]
        for forbidden in ("year", "Badge", "preview-poster-title", "preview-poster-meta"):
            self.assertNotIn(forbidden, body)
        self.assertIn("itemPosterUrl(item)", body)  # the grid's own poster source
        self.assertIn("itemPreviewAttr(item)", body)  # the grid's own open / select handlers
        self.assertIn("aria-label", body)

    def test_every_locale_carries_the_wall_strings(self):
        for name in sorted(os.listdir(I18N_DIR)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(I18N_DIR, name), encoding="utf-8") as handle:
                catalog = json.load(handle)
            for key in WALL_KEYS:
                self.assertTrue(str(catalog.get(key, "")).strip(), f"{name}: {key}")


if __name__ == "__main__":
    unittest.main()

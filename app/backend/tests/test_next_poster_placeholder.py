"""A cover that is missing, or that fails to load, shows a placeholder.

A tile whose image request failed (a 404, MovieVault's rate limit, a file that is
gone) used to show the browser's broken-image icon, because the tile only decided
between "has a URL" and "has none" and a URL says nothing about whether the load
worked. One capture-phase `error` listener now swaps any failed tile image for the
placeholder, and the tiles that have no URL use the same placeholder."""

import re
import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "next_views_ui.py").read_text(encoding="utf-8")


class PosterPlaceholderTests(unittest.TestCase):
    def test_a_failed_image_is_swapped_for_the_placeholder(self):
        listener = re.search(r'document\.addEventListener\("error".*?\}, true\);', SOURCE, re.S)
        self.assertIsNotNone(listener, "error does not bubble: the listener must use the capture phase")
        self.assertIn("preview-poster-art", listener.group(0))
        self.assertIn("posterPlaceholderHtml", listener.group(0))
        self.assertIn("replaceWith", listener.group(0))

    def test_tiles_without_a_url_use_the_same_placeholder(self):
        for name in ("posterCardHtml", "containerPosterCardHtml", "seriesPosterCardHtml"):
            body = SOURCE[SOURCE.index(f"function {name}("):]
            body = body[: body.index("\n    }\n")]
            self.assertIn("posterPlaceholderHtml(", body, name)

    def test_the_placeholder_is_styled_and_labelled(self):
        self.assertIn(".poster-placeholder {", SOURCE)
        self.assertIn('role="img"', SOURCE[SOURCE.index("function posterPlaceholderHtml"):][:400])
        self.assertIn('tNext("collection.noPoster"', SOURCE[SOURCE.index("function posterPlaceholderHtml"):][:400])

    def test_the_helper_is_declared_once(self):
        self.assertEqual(len(re.findall(r"function posterPlaceholderHtml\(", SOURCE)), 1)


if __name__ == "__main__":
    unittest.main()

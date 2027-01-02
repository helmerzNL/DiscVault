"""Small fixes that need no database."""

import io
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

try:
    from app.backend import next_export, next_export_columns, next_mcp_activity
    from app.backend.next_common import script_json
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL", "requests"}:
        raise
    next_export = None

BACKEND = Path(__file__).resolve().parents[1]


@unittest.skipIf(next_export is None, "backend dependencies are not installed")
class SmallFixesTestCase(unittest.TestCase):
    def test_script_json_keeps_ampersands_and_cannot_close_the_tag(self):
        value = {"title": "Me & you </script> &amp;"}
        text = script_json(value)
        self.assertNotIn("<", text)
        self.assertNotIn("&", text)
        self.assertEqual(json.loads(text), value)

    def test_a_pdf_export_with_a_custom_column(self):
        fields = [{"key": "shelf", "name": "Shelf"}]
        body, _name, mimetype = next_export.build_export(
            {"format": "pdf", "columns": ["title", "custom:shelf"], "rows": [["Ran", "A1"]]}, fields
        )
        self.assertEqual(mimetype, "application/pdf")
        self.assertTrue(body.startswith(b"%PDF"))
        self.assertEqual(
            next_export_columns.column_headers(["custom:shelf"], None, fields), ["Shelf"]
        )

    def test_non_latin_pdf_text_gets_a_font_that_has_it(self):
        self.assertEqual(next_export._pdf_text("Amélie & co"), "Amélie &amp; co")
        self.assertIn('<font name="HeiseiMin-W3">七人の侍</font>', next_export._pdf_text("七人の侍"))
        self.assertIn('<font name="STSong-Light">', next_export._pdf_text("英雄"))
        self.assertIn('<font name="HYSMyeongJo-Medium">', next_export._pdf_text("괴물"))
        if os.path.exists(os.path.join(next_export.PDF_UNICODE_FONT_DIR, "DejaVuSans.ttf")):
            self.assertIn('<font name="DejaVuSans">Сталкер</font>', next_export._pdf_text("Сталкер"))
        body, _name, _mime = next_export.build_export(
            {"format": "pdf", "columns": ["title"], "rows": [["Сталкер 七人の侍 괴물"]]}
        )
        self.assertTrue(body.startswith(b"%PDF"))

    def test_the_image_installs_the_pdf_fonts(self):
        self.assertIn("fonts-dejavu-core", (BACKEND.parent / "Dockerfile.v26").read_text(encoding="utf-8"))

    def test_ios_is_a_word_not_a_substring(self):
        is_ios = next_mcp_activity.mcp_activity_log_is_ios
        self.assertFalse(is_ios({"client": "Helios token"}))
        for agent in ("DiscVault-iOS/1.0", "DiscVaultiOS", "something (iOS 19)"):
            self.assertTrue(is_ios({"user_agent": agent}), agent)

    def test_import_center_and_restore_call_functions_that_exist(self):
        source = (BACKEND / "next_views_ui.py").read_text(encoding="utf-8")
        self.assertNotIn("openMovieDetail(", source)
        self.assertNotIn("refreshCurrentDetail", source)
        self.assertNotIn("dv_next_offline_queue", source)

    def test_library_loading_resumes_after_back_navigation(self):
        script = (BACKEND.parent / "frontend" / "js" / "library-paging.js").read_text(encoding="utf-8")
        self.assertIn('addEventListener("pageshow"', script)

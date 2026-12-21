"""Report a problem: what the diagnostics may hold, and who may read it.

App-Guidance projects/discvault/specs/problem-report.md. The rules these tests
pin are the ones that cannot be repaired afterwards -- a report that carried a
title or a barcode has already been e-mailed by the time anyone notices.
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from flask import Flask

from app.backend import next_diagnostics as diag
from app.backend.next_common import NextApiError

JS_PATH = Path(repo_root) / "app" / "frontend" / "js" / "problem-report.js"
UI_PATH = Path(repo_root) / "app" / "backend" / "next_views_ui.py"


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, *_):
        return None


def _deny(conn):
    raise NextApiError("Owner access required", 403)


class RedactionTests(unittest.TestCase):
    def test_barcodes_emails_tokens_and_query_strings_never_survive(self):
        text = diag.redact_text(
            "refresh failed for 5051889004237 user a.b@example.com "
            "token=abcdef123456 Bearer abcdefghijklmnop https://x.test/api?key=1&t=2"
        )
        for leaked in ("5051889004237", "a.b@example.com", "abcdef123456", "abcdefghijklmnop", "key=1"):
            self.assertNotIn(leaked, text)

    def test_quoted_titles_are_dropped_but_the_sentence_reads(self):
        text = diag.redact_text("could not refresh 'Blade Runner 2049' in \"My Vault\"")
        self.assertNotIn("Blade", text)
        self.assertNotIn("Vault", text)
        self.assertIn("could not refresh", text)

    def test_paths_become_templates(self):
        self.assertEqual(
            diag.normalise_path("/api/next/movies/42/edit?x=1"), "/api/next/movies/:id/edit"
        )
        self.assertEqual(
            diag.normalise_path("/api/next/c/3f2b8a52-1111-4222-8333-444455556666"), "/api/next/c/:id"
        )

    def test_messages_are_bounded(self):
        self.assertLessEqual(len(diag.redact_text("x " * 5000)), diag.MAX_MESSAGE_CHARS)

    def test_request_ids_are_validated(self):
        ids = diag.clean_request_ids(["abc12345", "bad id!", 5, "abc12345", "x" * 200])
        self.assertEqual(ids, ["abc12345"])


class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dv-diag-")
        self._old = os.environ.get(diag.DIAGNOSTICS_DIR_ENV)
        os.environ[diag.DIAGNOSTICS_DIR_ENV] = self.dir

    def tearDown(self):
        if self._old is None:
            os.environ.pop(diag.DIAGNOSTICS_DIR_ENV, None)
        else:
            os.environ[diag.DIAGNOSTICS_DIR_ENV] = self._old
        shutil.rmtree(self.dir, ignore_errors=True)


class StorageTests(_TempDirCase):
    def test_the_ring_is_bounded(self):
        for index in range(diag.MAX_RECORDS + 80):
            diag.append_record({"ts": index, "level": "ERROR", "message": "m", "requestId": "r%07d" % index})
        # Trimming happens on size; force it the way a long run would.
        diag._trim(diag.log_path())
        self.assertEqual(len(diag.read_records()), diag.MAX_RECORDS)
        self.assertEqual(diag.read_records()[-1]["ts"], diag.MAX_RECORDS + 79)

    def test_a_normal_user_only_gets_their_own_request_ids(self):
        diag.append_record({"ts": 1, "requestId": "mine0001", "message": "a"})
        diag.append_record({"ts": 2, "requestId": "other001", "message": "b"})
        mine = diag.select_records(["mine0001"], everything=False)
        self.assertEqual([r["message"] for r in mine], ["a"])
        self.assertEqual(len(diag.select_records([], everything=True)), 2)
        self.assertEqual(diag.select_records([], everything=False), [])

    def test_verbose_window_opens_expires_and_is_capped(self):
        self.assertEqual(diag.verbose_until(), 0.0)
        until = diag.set_verbose(500)
        self.assertGreater(until, 0)
        self.assertLessEqual(until - __import__("time").time(), diag.VERBOSE_MAX_MINUTES * 60 + 1)
        diag.set_verbose(None)
        self.assertEqual(diag.verbose_until(), 0.0)

    def test_handler_records_warnings_redacted_and_ignores_info_unless_verbose(self):
        handler = diag.DiagnosticsHandler()
        logger = logging.getLogger("dv.test.problem_report")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            logger.info("quiet barcode 5051889004237")
            logger.warning("loud barcode 5051889004237")
            records = diag.read_records()
            self.assertEqual(len(records), 1)
            self.assertNotIn("5051889004237", records[0]["message"])
            diag.set_verbose(5)
            logger.info("now recorded")
            self.assertEqual(len(diag.read_records()), 2)
        finally:
            logger.removeHandler(handler)


class RouteTests(_TempDirCase):
    def _client(self, *, owner):
        app = Flask(__name__)

        @app.errorhandler(NextApiError)
        def _api_error(error):  # the real app registers the same mapping
            return {"status": "error", "error": str(error)}, error.status_code

        diag.register_next_diagnostics_routes(
            app,
            connect=lambda: _Conn(),
            require_user=lambda conn: {"id": "u"},
            require_owner=(lambda conn: {"id": "o"}) if owner else _deny,
            build_version=lambda: "9.9.9",
            build_sha=lambda: "abcdef0123456789",
            update_channel=lambda conn: "beta",
        )
        return app.test_client()

    def test_every_response_carries_a_request_id_the_browser_may_read(self):
        res = self._client(owner=False).post("/api/next/diagnostics/report", json={})
        self.assertTrue(res.headers.get("X-Request-Id"))
        self.assertIn("X-Request-Id", res.headers.get("Access-Control-Expose-Headers", ""))

    def test_a_supplied_valid_request_id_is_echoed_an_invalid_one_replaced(self):
        client = self._client(owner=False)
        ok = client.post("/api/next/diagnostics/report", json={}, headers={"X-Request-Id": "abc12345"})
        self.assertEqual(ok.headers["X-Request-Id"], "abc12345")
        bad = client.post("/api/next/diagnostics/report", json={}, headers={"X-Request-Id": "no spaces!"})
        self.assertNotEqual(bad.headers["X-Request-Id"], "no spaces!")

    def test_non_owner_cannot_read_everything_or_touch_verbose(self):
        diag.append_record({"ts": 1, "requestId": "other001", "message": "secret-ish"})
        client = self._client(owner=False)
        body = client.post("/api/next/diagnostics/report", json={"includeAll": True}).get_json()
        self.assertEqual(body["scope"], "requests")
        self.assertFalse(body["canIncludeAll"])
        self.assertEqual(body["records"], [])
        self.assertEqual(body["header"]["serverVersion"], "9.9.9")
        self.assertEqual(client.get("/api/next/diagnostics/verbose").status_code, 403)
        self.assertEqual(client.post("/api/next/diagnostics/verbose", json={"minutes": 5}).status_code, 403)
        self.assertEqual(diag.verbose_until(), 0.0)

    def test_owner_can_read_everything_and_switch_verbose_on_and_off(self):
        diag.append_record({"ts": 1, "requestId": "other001", "message": "m"})
        client = self._client(owner=True)
        body = client.post("/api/next/diagnostics/report", json={"includeAll": True}).get_json()
        self.assertEqual(body["scope"], "all")
        self.assertEqual(len(body["records"]), 1)
        on = client.post("/api/next/diagnostics/verbose", json={"minutes": 5}).get_json()
        self.assertTrue(on["active"])
        off = client.post("/api/next/diagnostics/verbose", json={"enabled": False}).get_json()
        self.assertFalse(off["active"])


class ClientWiringTests(unittest.TestCase):
    def test_the_script_is_whitelisted_and_loaded_by_the_shell(self):
        from app.backend import next_static

        self.assertIn("problem-report.js", next_static.NEXT_SCRIPT_ASSETS)
        ui = UI_PATH.read_text(encoding="utf-8")
        self.assertIn('/api/next/app/js/problem-report.js', ui)
        self.assertIn('id="problemReportDialog"', ui)
        self.assertIn("window.DiscVaultApp", ui)
        self.assertIn("window.__dvEarly", ui)

    def test_a_running_recording_is_always_visible_and_a_stopped_one_is_not_forgotten(self):
        ui = UI_PATH.read_text(encoding="utf-8")
        js = JS_PATH.read_text(encoding="utf-8")
        # The bar lives in the main column, ahead of every view, so it shows on all of them.
        self.assertLess(ui.index('id="problemReportBanner"'), ui.index('<section class="library-view"'))
        self.assertIn('id="problemReportBannerOpen"', ui)
        # The dialog must not sit inside a view: a closed view hides it, and the
        # banner has to open it from every page.
        self.assertLess(ui.index('id="problemReportDialog"'), ui.index('<section class="library-view"'))
        # It survives a reload: the pending review is persisted with the buffer.
        self.assertIn("review: reviewPending", js)
        self.assertIn("saved.review", js)
        # Stopping, by hand or by the 30-minute timer, leaves a reminder that
        # only a looked-at report or an explicit dismissal clears.
        self.assertIn("reviewPending = true;", js)
        # start, review shown, dismissed (plus the initial declaration).
        self.assertGreaterEqual(js.count("reviewPending = false;"), 4)

    def test_the_client_never_records_bodies_headers_or_query_strings(self):
        js = JS_PATH.read_text(encoding="utf-8")
        self.assertNotIn("init.body", js)
        self.assertNotIn("location.search", js)
        # The report build is the only place that talks to the server, and only
        # on the user's request: nothing may POST at load time.
        self.assertEqual(js.count("/api/next/diagnostics/report"), 1)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_js_redaction_matches_the_python_redaction(self):
        samples = [
            "refresh failed for 5051889004237 user a.b@example.com",
            "token=abcdef123456 Bearer abcdefghijklmnop https://x.test/api?key=1",
            "could not refresh 'Blade Runner 2049'",
            "/api/next/movies/42/edit and 3f2b8a52-1111-4222-8333-444455556666",
        ]
        script = (
            "global.window=global;window.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
            "window.location={href:'http://x.test/',origin:'http://x.test',pathname:'/'};"
            "window.navigator={};window.screen={};window.addEventListener=()=>{};"
            "window.document={readyState:'complete',getElementById:()=>null,querySelectorAll:()=>[]};global.document=window.document;"
            "require(process.argv[1]);"
            "const r=window.DiscVaultProblemReport.redact;"
            "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(r)));process.exit(0);"
        )
        out = subprocess.run(
            ["node", "-e", script, str(JS_PATH), json.dumps(samples)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        js_result = json.loads(out.stdout)
        self.assertEqual(js_result, [diag.redact_text(s) for s in samples])


if __name__ == "__main__":
    unittest.main()

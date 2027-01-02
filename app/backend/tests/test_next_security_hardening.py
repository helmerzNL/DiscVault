"""Sessions, outbound addresses, exports, redaction and the anonymous surface."""

import hashlib
import io
import os
import struct
import sys
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.abspath(os.path.join(BACKEND, "..", ".."))
for path in (REPO_ROOT, BACKEND):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("JWT_SECRET", "unit-test-secret-not-for-production")

try:
    import psycopg
    from psycopg.rows import dict_row

    import next_app
    import next_auth
    import next_backup
    import next_diagnostics
    import next_export
    import next_plugin_runtime
    import next_push
except ModuleNotFoundError:  # pragma: no cover
    psycopg = None

DATABASE_URL = os.environ.get("DATABASE_URL")
ORIGIN = "https://discvault.test"
PREFIX = "hardening-"


@unittest.skipIf(psycopg is None, "backend dependencies are not installed")
class PureRules(unittest.TestCase):
    def test_push_endpoints_must_be_public_https(self):
        for endpoint in ("https://[", "http://8.8.8.8/x", "https://127.0.0.1/x", "https://10.0.0.5/x", "https://[::1]/x"):
            with self.assertRaises(next_push.NextApiError, msg=endpoint):
                next_push.require_public_push_endpoint(endpoint)
        next_push.require_public_push_endpoint("https://8.8.8.8/push/abc")

    def test_delivery_does_not_reach_an_internal_address(self):
        with self.assertRaises(next_push.PublicHttpError):
            next_push._PublicPushSession().post("https://127.0.0.1/x", data=b"")

    def test_import_paths_stay_in_the_data_folder(self):
        with patch.dict(os.environ, {"DISCVAULT_LEGACY_DATA_DIR": "/srv/dv", "DISCVAULT_LEGACY_SQLITE_DB": ""}):
            self.assertEqual(next_app.confined_import_source_path("/srv/dv/import/a.csv"), "/srv/dv/import/a.csv")
            self.assertEqual(next_app.confined_import_source_path("import/a.csv"), "/srv/dv/import/a.csv")
            self.assertEqual(next_app.confined_import_source_path(""), "")
            for outside in ("/etc/passwd", "/srv/dv/../../etc", "../x", "/srv/dv-other/a", "~/a"):
                with self.assertRaises(next_app.NextApiError, msg=outside):
                    next_app.confined_import_source_path(outside)
            with self.assertRaises(next_app.NextApiError):
                next_app.confine_plugin_payload_paths({"options": {"dataDir": "/etc"}})

    def test_every_source_path_name_of_an_import_plugin_is_confined(self):
        importer = {"categories": ["import_source"]}
        with patch.dict(os.environ, {"DISCVAULT_LEGACY_DATA_DIR": "/srv/dv", "DISCVAULT_LEGACY_SQLITE_DB": ""}):
            for key in ("file", "path"):
                with self.assertRaises(next_app.NextApiError, msg=key):
                    next_app.confine_plugin_payload_paths({key: "/etc/passwd"}, importer)
                payload = {key: "import/a.csv"}
                next_app.confine_plugin_payload_paths(payload, importer)
                self.assertEqual(payload[key], "/srv/dv/import/a.csv")
                other = {key: "/library/sections"}
                next_app.confine_plugin_payload_paths(other, {"categories": ["media_server"]})
                self.assertEqual(other[key], "/library/sections")

    def test_a_configured_database_outside_the_data_folder_still_imports(self):
        env = {"DISCVAULT_LEGACY_DATA_DIR": "/srv/dv", "DISCVAULT_LEGACY_SQLITE_DB": "/srv/old/discvault.db"}
        with patch.dict(os.environ, env):
            legacy = next_app.LEGACY_IMPORT_PLUGIN_ID
            for allowed in ("/srv/old/discvault.db", "/srv/old"):
                self.assertEqual(next_app.confined_import_source_path(allowed, legacy), allowed)
                with self.assertRaises(next_app.NextApiError):
                    next_app.confined_import_source_path(allowed, "import_clz_movies")
                with self.assertRaises(next_app.NextApiError):
                    next_app.confine_plugin_payload_paths(
                        {"options": {"path": "", "sourcePath": allowed}},
                        {"id": "import_clz_movies", "categories": ["import_source"]},
                    )
            with self.assertRaises(next_app.NextApiError):
                next_app.confined_import_source_path("/srv/old/other.db", legacy)

    def test_exported_text_is_never_a_formula(self):
        rows = [["=1+1", "@x", "-12", "Alien"]]
        text = next_export.render_csv(["=h", "b", "c", "d"], rows).decode("utf-8-sig")
        self.assertIn("'=1+1;'@x;-12;Alien", text)
        self.assertTrue(text.startswith("'=h;"))
        from openpyxl import load_workbook

        sheet = load_workbook(io.BytesIO(next_export.render_xlsx(["=h", "b", "c", "d"], rows))).active
        for cell in (sheet["A1"], sheet["A2"]):
            self.assertEqual(cell.data_type, "s")
        self.assertEqual(sheet["A2"].value, "=1+1")

    def test_reports_and_errors_name_no_server_or_key(self):
        text = next_diagnostics.redact_text("GET https://nas.example.org:8443/api failed at 192.168.1.20:80")
        self.assertNotIn("nas.example.org", text)
        self.assertNotIn("192.168.1.20", text)
        for raw in (
            "403 Client Error for url: https://api.example/3/movie?api_key=SECRETKEY1",
            "Max retries exceeded with url: /3/movie?api_key=SECRETKEY1 (timeout)",
        ):
            self.assertNotIn("SECRETKEY1", next_plugin_runtime.redact_error_text(raw))

    def test_source_request_errors_do_not_quote_the_key(self):
        import requests

        from next_plugins.omdb import plugin as omdb

        failure = requests.ConnectionError("url: /?apikey=SECRETKEY1")
        context = {"secrets": {"apiKey": "SECRETKEY1"}}
        with patch.object(omdb.requests, "get", side_effect=failure):
            with self.assertRaises(requests.ConnectionError) as raised:
                omdb._request(context, t="x")
        self.assertNotIn("SECRETKEY1", str(raised.exception))

    def test_authenticator_flags_and_counter(self):
        def data(flags, count=0):
            return b"\x00" * 32 + bytes([flags]) + struct.pack(">I", count)

        check = next_auth._check_authenticator_data
        self.assertEqual(check(data(0x01)), 0)
        self.assertEqual(check(data(0x05, 7), require_user_verification=True, stored_sign_count=3), 7)
        # A synced passkey never counts.
        self.assertEqual(check(data(0x01, 0), stored_sign_count=3), 0)
        for bad in (
            lambda: check(data(0x04)),
            lambda: check(data(0x01), require_user_verification=True),
            lambda: check(data(0x01, 3), stored_sign_count=3),
        ):
            with self.assertRaises(ValueError):
                bad()

    def test_a_restore_keeps_revocations_and_used_codes(self):
        for table, column in (("api_access_tokens", "revoked_at"), ("recovery_codes", "used_at")):
            query = next_backup.build_upsert_query(next_backup.TABLE_SPEC_BY_NAME[table]).as_string(None)
            self.assertIn(f'"{column}"=COALESCE("{table}"."{column}", EXCLUDED."{column}")', query)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class Routes(unittest.TestCase):
    def setUp(self):
        next_app.app.testing = True
        self.app = next_app.app
        env = patch.dict(os.environ, {"RP_ID": "discvault.test", "RP_ORIGIN": ORIGIN, "RP_ORIGINS": ORIGIN})
        env.start()
        self.addCleanup(env.stop)
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        previous = self.db.execute("SELECT value FROM app_settings WHERE key='auth_enabled'").fetchone()
        self.addCleanup(self._cleanup, previous)
        name = f"{PREFIX}{uuid.uuid4().hex[:8]}"
        self.user = self.db.execute(
            "INSERT INTO users (username, display_name) VALUES (%s, %s) RETURNING id", (name, name)
        ).fetchone()["id"]
        self.db.execute(
            "INSERT INTO passkey_credentials (id, user_id, public_key) VALUES (%s, %s, %s)",
            (uuid.uuid4().hex, self.user, b"k"),
        )

    def _cleanup(self, previous):
        self.db.execute("DELETE FROM users WHERE username LIKE %s", (PREFIX + "%",))
        self.db.execute("DELETE FROM app_settings WHERE key='auth_enabled'")
        if previous:
            self.db.execute(
                "INSERT INTO app_settings (key, value, is_secret) VALUES ('auth_enabled', %s, false)",
                (psycopg.types.json.Jsonb(previous["value"]),),
            )

    def _sign_in(self, enabled):
        self.db.execute(
            "INSERT INTO app_settings (key, value, is_secret) VALUES ('auth_enabled', to_jsonb(%s::boolean), false) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (enabled,),
        )

    def _me(self, token, as_cookie=False):
        client = self.app.test_client()
        if as_cookie:
            client.set_cookie(next_auth.SESSION_COOKIE_NAME, token, domain="discvault.test")
            return client.get("/api/next/profile", base_url=ORIGIN).status_code
        return client.get(
            "/api/next/profile", headers={"Authorization": f"Bearer {token}"}, base_url=ORIGIN
        ).status_code

    def test_sign_out_ends_that_session_and_no_other(self):
        self._sign_in(True)
        first = next_auth._create_token(str(self.user), "x")
        second = next_auth._create_token(str(self.user), "x")
        self.assertEqual(self._me(first), 200)
        response = self.app.test_client().post(
            "/api/next/auth/logout", headers={"Authorization": f"Bearer {first}"}, base_url=ORIGIN
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._me(first), 401)
        self.assertEqual(self._me(first, as_cookie=True), 401)
        self.assertEqual(self._me(second), 200)

    def test_ending_a_users_sessions_keeps_later_ones(self):
        self._sign_in(True)
        before = next_auth._create_token(str(self.user), "x")
        next_auth.next_end_user_sessions(self.db, self.user)
        after = next_auth._create_token(str(self.user), "x")
        self.assertEqual(self._me(before), 401)
        self.assertEqual(self._me(after), 200)

    def test_health_is_brief_for_an_anonymous_caller(self):
        self._sign_in(True)
        response = self.app.test_client().get("/api/next/health")
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["version"])
        self.assertNotIn("database", payload)
        self.assertNotIn("items", payload["migrations"])

    def test_other_sites_cannot_read_while_sign_in_is_off(self):
        other = {"Origin": "https://elsewhere.example"}
        client = self.app.test_client()
        for enabled, allowed in ((False, False), (True, True)):
            self._sign_in(enabled)
            response = client.get("/api/next/health", headers=other)
            self.assertEqual("Access-Control-Allow-Origin" in response.headers, allowed, enabled)
        self._sign_in(False)
        own = client.get("/api/next/health", headers={"Origin": ORIGIN})
        self.assertEqual(own.headers.get("Access-Control-Allow-Origin"), ORIGIN)

    def test_an_http_page_on_the_same_host_cannot_read_an_https_server(self):
        self._sign_in(False)
        client = self.app.test_client()
        plain = {"Origin": "http://discvault.test"}
        for base, extra in ((ORIGIN, {}), ("http://discvault.test", {"X-Forwarded-Proto": "https"})):
            reply = client.get("/api/next/health", headers={**plain, **extra}, base_url=base)
            self.assertNotIn("Access-Control-Allow-Origin", reply.headers, base)
        # A plain http install, and a TLS proxy that does not say it is one.
        with patch.dict(os.environ, {"RP_ORIGIN": "", "RP_ORIGINS": ""}):
            for origin in ("http://discvault.test", "https://discvault.test"):
                reply = client.get("/api/next/health", headers={"Origin": origin}, base_url="http://discvault.test")
                self.assertEqual(reply.headers.get("Access-Control-Allow-Origin"), origin)

    def test_a_sign_out_that_cannot_revoke_says_so_and_keeps_the_cookie(self):
        self._sign_in(True)
        token = next_auth._create_token(str(self.user), "x")
        client = self.app.test_client()
        with patch.object(next_auth, "next_revoke_session_token", side_effect=psycopg.OperationalError("down")):
            reply = client.post(
                "/api/next/auth/logout", headers={"Authorization": f"Bearer {token}"}, base_url=ORIGIN
            )
        self.assertEqual(reply.status_code, 503)
        self.assertEqual(reply.get_json()["status"], "error")
        self.assertNotIn("Set-Cookie", reply.headers)

    @patch.dict(os.environ, {"LEGACY_AUTH_ENABLED": "true"})
    def test_setting_ones_own_password_as_admin_ends_the_other_sessions(self):
        self._sign_in(True)
        self.db.execute(
            "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key='admin'", (self.user,)
        )
        key = next_auth.LEGACY_AUTH_SETTING
        previous = self.db.execute("SELECT value FROM app_settings WHERE key=%s", (key,)).fetchone()
        self.addCleanup(
            lambda: previous or self.db.execute("DELETE FROM app_settings WHERE key=%s", (key,))
        )
        self.db.execute(
            "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, 'true', false) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (key,),
        )
        path = f"/api/next/auth/users/{self.user}/legacy-credential"
        other = next_auth._create_token(str(self.user), "x")
        for method, body in (("put", {"temporary_password": "Correct-Horse-Battery-9!"}), ("delete", None)):
            mine = next_auth._create_token(str(self.user), "x")
            reply = getattr(self.app.test_client(), method)(
                path, json=body, headers={"Authorization": f"Bearer {mine}"}, base_url=ORIGIN
            )
            self.assertEqual(reply.status_code, 200, reply.get_data(as_text=True))
            self.assertEqual(self._me(other), 401, method)
            self.assertEqual(self._me(mine), 401, method)
            other = reply.get_json()["token"]
            self.assertEqual(self._me(other), 200, method)

    def test_an_unexpected_error_says_nothing_about_itself(self):
        self._sign_in(False)
        with patch.object(next_app, "migration_overview", side_effect=RuntimeError("secret detail")):
            app = next_app.create_app()
            response = app.test_client().get("/api/next/health")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret detail", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()

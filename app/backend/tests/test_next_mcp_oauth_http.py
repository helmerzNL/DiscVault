"""The MCP OAuth server over HTTP, against a real PostgreSQL.

Authorize errors, consent forgery, the token endpoint, and -- the part that
matters most -- the two credentials kept apart: an OAuth token is accepted on
``/mcp`` and nowhere else, and neither a session cookie nor a session JWT is
accepted on ``/mcp``. Both directions are tested because mixing them is the
classic confused-deputy bug.

Spec: App-Guidance projects/discvault/specs/mcp-oauth-ai-apps.md
"""

import os
import sys
import unittest
import uuid
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.abspath(os.path.join(BACKEND, "..", ".."))
for path in (REPO_ROOT, BACKEND):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("JWT_SECRET", "unit-test-secret-not-for-production")

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover
    psycopg = None

DATABASE_URL = os.environ.get("DATABASE_URL")
BASE = "http://localhost"
MCP = BASE + "/mcp"
VERIFIER = "v" * 64
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class McpOauthHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import next_app
        import next_auth
        import next_mcp_oauth

        cls.next_app, cls.next_auth, cls.oauth = next_app, next_auth, next_mcp_oauth
        cls.app = next_app.app
        cls.app.testing = True

    def setUp(self):
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.addCleanup(self._cleanup)
        self.previous = self.db.execute("SELECT value FROM app_settings WHERE key='auth_enabled'").fetchone()
        self.prior_oauth_settings = {
            r["key"]: r["value"]
            for r in self.db.execute("SELECT key, value FROM app_settings WHERE key LIKE 'mcp_oauth.%'").fetchall()
        }
        self.owner = self._user("owner", "owner")
        self.member = self._user("member", "member")
        self._set_auth(True)
        self.client = self.app.test_client()

    def _user(self, label, role):
        row = self.db.execute(
            "INSERT INTO users (username, display_name) VALUES (%s, %s) RETURNING id",
            (f"oauth-http-{label}-{uuid.uuid4()}", f"Test {label}"),
        ).fetchone()
        uid = row["id"]
        self.db.execute(
            "INSERT INTO passkey_credentials (id, user_id, public_key) VALUES (%s, %s, %s)",
            (f"oauth-http-{uuid.uuid4()}", uid, b"k"),
        )
        self.db.execute(
            "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key=%s", (uid, role)
        )
        return uid

    def _set_auth(self, on):
        self.db.execute(
            "INSERT INTO app_settings (key, value, is_secret) VALUES ('auth_enabled', to_jsonb(%s::boolean), false) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (on,),
        )
        self.next_auth.forget_auth_enabled()

    def _cleanup(self):
        self.db.execute("DELETE FROM users WHERE username LIKE 'oauth-http-%'")
        self.db.execute("DELETE FROM mcp_oauth_clients WHERE client_name LIKE 'oauth-http-%'")
        self.db.execute("DELETE FROM app_settings WHERE key LIKE 'mcp_oauth.%'")
        for key, value in self.prior_oauth_settings.items():
            self.db.execute(
                "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, %s::jsonb, false)",
                (key, psycopg.types.json.Jsonb(value)),
            )
        if self.previous is None:
            self.db.execute("DELETE FROM app_settings WHERE key='auth_enabled'")
        else:
            self.db.execute(
                "UPDATE app_settings SET value=%s WHERE key='auth_enabled'", (psycopg.types.json.Jsonb(self.previous["value"]),)
            )
        self.next_auth.forget_auth_enabled()

    # helpers ---------------------------------------------------------------

    def session_client(self, user_id):
        c = self.app.test_client()
        token = self.next_auth._create_token(str(user_id), "x")
        c.set_cookie(self.next_auth.SESSION_COOKIE_NAME, token)
        return c

    def test_a_forwarding_header_does_not_raise_the_registration_limit(self):
        import next_mcp_oauth_http as http

        body = {"client_name": "oauth-http-limit", "redirect_uris": [CALLBACK]}
        with patch.object(http, "REGISTRATION_LIMIT", 1), patch.dict(http._registration_log, clear=True), \
                patch.dict(os.environ, {"DISCVAULT_TRUSTED_PROXIES": ""}):
            codes = [
                self.client.post(
                    "/oauth/register", json=body,
                    headers={"X-Forwarded-For": "8.8.8.8"}, environ_base={"REMOTE_ADDR": "8.8.4.4"},
                ).status_code
                for _ in range(2)
            ]
        self.assertEqual(codes, [201, 429])

    def register(self, uris=None, name="oauth-http-claude"):
        r = self.client.post("/oauth/register", json={"client_name": name, "redirect_uris": uris or [CALLBACK]})
        self.assertEqual(r.status_code, 201, r.data)
        return r.get_json()["client_id"]

    def authorize_params(self, client_id, **over):
        params = {
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "st4te",
            "code_challenge": self.oauth.pkce_s256(VERIFIER), "code_challenge_method": "S256", "resource": MCP,
        }
        params.update(over)
        return {k: v for k, v in params.items() if v is not None}

    def consent(self, client, params):
        r = client.get("/oauth/authorize", query_string=params)
        self.assertEqual(r.status_code, 200, r.data[:300])
        import re

        blob = re.search(r'name="request" value="([^"]+)"', r.get_data(as_text=True)).group(1)
        import html

        return html.unescape(blob), r

    def full_flow(self, user_id=None, *, client_id=None):
        user_id = user_id or self.member
        client_id = client_id or self.register()
        user = self.session_client(user_id)
        blob, _ = self.consent(user, self.authorize_params(client_id))
        r = user.post("/oauth/authorize", data={"request": blob, "decision": "allow"}, headers={"Origin": BASE})
        self.assertEqual(r.status_code, 302, r.data[:300])
        q = parse_qs(urlsplit(r.headers["Location"]).query)
        tok = self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": q["code"][0],
            "redirect_uri": CALLBACK, "code_verifier": VERIFIER, "resource": MCP,
        })
        self.assertEqual(tok.status_code, 200, tok.data)
        return client_id, tok.get_json(), user

    # availability and discovery -----------------------------------------------

    def test_inert_without_login(self):
        self._set_auth(False)
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.post("/oauth/register", json={"redirect_uris": [CALLBACK]}).status_code, 404)

    def test_inert_when_the_owner_switches_it_off_but_api_tokens_keep_working(self):
        owner = self.session_client(self.owner)
        self.assertEqual(owner.put("/api/next/mcp/oauth/settings", json={"enabled": False}).status_code, 200)
        self.assertEqual(self.client.get("/.well-known/oauth-authorization-server").status_code, 404)
        with patch("next_mcp_activity.http_requests.request") as upstream:
            upstream.return_value = MagicMock(status_code=200, content=b"{}", headers={"Content-Type": "application/json"})
            r = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                 headers={"Authorization": "Bearer dvapi_whatever"})
            self.assertEqual(r.status_code, 200, "the dvapi_ path is untouched by the OAuth switch")
            r = self.client.post("/mcp", json={}, headers={"Authorization": "Bearer dvoa_abc"})
            self.assertEqual(r.status_code, 401)

    def test_metadata_documents(self):
        pr = self.client.get("/.well-known/oauth-protected-resource").get_json()
        self.assertEqual(pr["resource"], MCP)
        self.assertEqual(pr["authorization_servers"], [BASE])
        alias = self.client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(alias.status_code, 200)
        am = self.client.get("/.well-known/oauth-authorization-server").get_json()
        self.assertEqual(am["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(am["token_endpoint_auth_methods_supported"], ["none"])
        self.assertEqual(am["registration_endpoint"], BASE + "/oauth/register")
        r = self.client.options("/oauth/token")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "*")

    def test_public_base_url_precedence_setting_env_detected(self):
        owner = self.session_client(self.owner)
        with patch.dict(os.environ, {"DISCVAULT_PUBLIC_URL": "https://env.example.com"}):
            self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").get_json()["resource"], "https://env.example.com/mcp")
            self.assertEqual(owner.put("/api/next/mcp/oauth/settings", json={"publicBaseUrl": "https://Set.Example.com/"}).status_code, 200)
            self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").get_json()["resource"], "https://set.example.com/mcp")
            self.assertEqual(owner.put("/api/next/mcp/oauth/settings", json={"publicBaseUrl": ""}).status_code, 200)
            self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").get_json()["resource"], "https://env.example.com/mcp")
        self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").get_json()["resource"], MCP)
        r = owner.put("/api/next/mcp/oauth/settings", json={"publicBaseUrl": "https://x.example/path"})
        self.assertEqual(r.status_code, 400)

    # authorize -------------------------------------------------------------------

    def test_authorize_never_redirects_on_a_bad_client_or_redirect(self):
        client_id = self.register()
        for params in (
            self.authorize_params("dvc_unknown"),
            self.authorize_params(client_id, redirect_uri="https://evil.example/cb"),
            self.authorize_params(client_id, redirect_uri=None),
        ):
            r = self.session_client(self.member).get("/oauth/authorize", query_string=params)
            self.assertEqual(r.status_code, 400)
            self.assertNotIn("Location", r.headers)

    def test_authorize_errors_after_validation_go_to_the_redirect_uri(self):
        client_id = self.register()
        member = self.session_client(self.member)
        for over, error in (
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"code_challenge": None}, "invalid_request"),
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"resource": "https://other.example/mcp"}, "invalid_target"),
            ({"scope": "admin"}, "invalid_scope"),
        ):
            with self.subTest(over=over):
                r = member.get("/oauth/authorize", query_string=self.authorize_params(client_id, **over))
                self.assertEqual(r.status_code, 302)
                loc = urlsplit(r.headers["Location"])
                self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", CALLBACK)
                q = parse_qs(loc.query)
                self.assertEqual(q["error"], [error])
                self.assertEqual(q["state"], ["st4te"])
                self.assertEqual(q["iss"], [BASE])

    def test_logged_out_start_goes_to_login_with_next(self):
        client_id = self.register()
        r = self.client.get("/oauth/authorize", query_string=self.authorize_params(client_id))
        self.assertEqual(r.status_code, 302)
        loc = r.headers["Location"]
        self.assertTrue(loc.startswith("/?next=%2Foauth%2Fauthorize%3F"), loc)

    def test_consent_page_headers_and_content(self):
        client_id = self.register(name="oauth-http-<b>x</b>")
        _, r = self.consent(self.session_client(self.member), self.authorize_params(client_id))
        csp = r.headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("form-action 'self' https://claude.ai", csp, "only the validated callback joins the policy")
        self.assertNotIn("*", csp)
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        # "no-referrer" makes Chromium send `Origin: null` on the consent POST,
        # which the Origin check refuses: found by the real-browser e2e.
        self.assertEqual(r.headers["Referrer-Policy"], "same-origin")
        self.assertIn("no-store", r.headers["Cache-Control"])
        text = r.get_data(as_text=True)
        self.assertNotIn("<b>x</b>", text, "client name is escaped")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)
        self.assertNotIn("<script", text)

    def test_consent_forgery(self):
        client_id = self.register()
        member = self.session_client(self.member)
        blob, _ = self.consent(member, self.authorize_params(client_id))
        post = lambda c, **kw: c.post("/oauth/authorize", data={"request": kw.pop("blob", blob), "decision": "allow"}, **kw)
        self.assertEqual(post(member, blob="tampered" + blob, headers={"Origin": BASE}).status_code, 400)
        self.assertEqual(post(member, headers={"Origin": "https://evil.example"}).status_code, 400, "foreign Origin")
        self.assertEqual(post(member).status_code, 400, "no Origin and no same-origin fetch metadata")
        self.assertEqual(post(self.client, headers={"Origin": BASE}).status_code, 400, "anonymous")
        other = self.session_client(self.owner)
        r = post(other, headers={"Origin": BASE})
        self.assertEqual(r.status_code, 400, "a different logged-in user than the one who saw the page")
        self.assertNotIn("Location", r.headers)
        ok = post(member, headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(ok.status_code, 302, "same-origin fetch metadata is accepted when Origin is absent")

    def test_deny_returns_access_denied_and_no_code(self):
        client_id = self.register()
        member = self.session_client(self.member)
        blob, _ = self.consent(member, self.authorize_params(client_id))
        r = member.post("/oauth/authorize", data={"request": blob, "decision": "deny"}, headers={"Origin": BASE})
        q = parse_qs(urlsplit(r.headers["Location"]).query)
        self.assertEqual(q["error"], ["access_denied"])
        self.assertNotIn("code", q)
        self.assertEqual(q["state"], ["st4te"])

    def test_allow_redirects_with_code_state_iss(self):
        client_id = self.register()
        member = self.session_client(self.member)
        blob, _ = self.consent(member, self.authorize_params(client_id))
        r = member.post("/oauth/authorize", data={"request": blob, "decision": "allow"}, headers={"Origin": BASE})
        loc = urlsplit(r.headers["Location"])
        q = parse_qs(loc.query)
        self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", CALLBACK)
        self.assertTrue(q["code"][0].startswith("dvoc_"))
        self.assertEqual((q["state"], q["iss"]), (["st4te"], [BASE]))

    # token endpoint ------------------------------------------------------------------

    def test_token_errors(self):
        client_id = self.register()
        for body, error in (
            ({"grant_type": "password", "client_id": client_id}, "unsupported_grant_type"),
            ({"grant_type": "authorization_code", "client_id": "dvc_nope"}, "invalid_client"),
            ({"grant_type": "authorization_code", "client_id": client_id, "code": "dvoc_x", "redirect_uri": CALLBACK, "code_verifier": VERIFIER}, "invalid_grant"),
            ({"grant_type": "refresh_token", "client_id": client_id, "refresh_token": "dvor_x"}, "invalid_grant"),
        ):
            r = self.client.post("/oauth/token", data=body)
            self.assertEqual(r.get_json()["error"], error, body)
            self.assertIn("no-store", r.headers["Cache-Control"])

    def test_token_accepts_json_and_pkce_failure_is_refused(self):
        client_id = self.register()
        member = self.session_client(self.member)
        blob, _ = self.consent(member, self.authorize_params(client_id))
        r = member.post("/oauth/authorize", data={"request": blob, "decision": "allow"}, headers={"Origin": BASE})
        code = parse_qs(urlsplit(r.headers["Location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "client_id": client_id, "code": code, "redirect_uri": CALLBACK}
        bad = self.client.post("/oauth/token", json={**base, "code_verifier": "w" * 64})
        self.assertEqual(bad.get_json()["error"], "invalid_grant")
        good = self.client.post("/oauth/token", json={**base, "code_verifier": VERIFIER})
        self.assertEqual(good.status_code, 200)
        again = self.client.post("/oauth/token", json={**base, "code_verifier": VERIFIER})
        self.assertEqual(again.get_json()["error"], "invalid_grant", "single use")

    def test_token_accepts_the_origin_as_resource_when_authorize_did(self):
        """authorize accepts the MCP URL or its origin as `resource`; the token
        endpoint has to agree, or a client that named the origin is refused
        with invalid_target when it redeems the code."""
        client_id = self.register()
        member = self.session_client(self.member)
        blob, _ = self.consent(member, self.authorize_params(client_id, resource=BASE))
        r = member.post("/oauth/authorize", data={"request": blob, "decision": "allow"}, headers={"Origin": BASE})
        code = parse_qs(urlsplit(r.headers["Location"]).query)["code"][0]
        tok = self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "redirect_uri": CALLBACK, "code_verifier": VERIFIER, "resource": BASE})
        self.assertEqual(tok.status_code, 200, tok.data)

    def test_refusals_leave_a_trace_in_the_mcp_activity_log(self):
        """"Signed in but refused" must leave something to read: the refusal
        happens in requests no screen shows."""
        client_id = self.register()
        self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": "dvoc_nope",
            "redirect_uri": CALLBACK, "code_verifier": VERIFIER})
        self.mcp_post("dvoa_not-a-real-token")
        rows = self.db.execute(
            "SELECT summary, metadata FROM audit_events WHERE event_type='mcp.oauth_failed' ORDER BY created_at DESC LIMIT 5"
        ).fetchall()
        summaries = " | ".join(r["summary"] for r in rows)
        self.assertIn("token request refused: invalid_grant", summaries)
        self.assertIn("/mcp refused a oauth bearer", summaries)
        self.assertNotIn("dvoc_nope", str(rows), "no code, token or verifier is ever recorded")
        self.db.execute("DELETE FROM audit_events WHERE event_type='mcp.oauth_failed'")

    def test_refresh_rotation_and_replay_over_http(self):
        client_id, tokens, _ = self.full_flow()
        r1 = self.client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]})
        self.assertEqual(r1.status_code, 200)
        replay = self.client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]})
        self.assertEqual(replay.status_code, 400)
        newer = self.client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": r1.get_json()["refresh_token"]})
        self.assertEqual(newer.status_code, 400, "the replay revoked the whole family")

    # /mcp: the two credentials kept apart ----------------------------------------------

    def mcp_post(self, bearer=None, client=None, extra=None):
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        headers.update(extra or {})
        with patch("next_mcp_activity.http_requests.request") as upstream:
            upstream.return_value = MagicMock(status_code=200, content=b"{}", headers={"Content-Type": "application/json"})
            r = (client or self.client).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers)
            self.last_upstream = upstream
            return r

    def test_mcp_challenges_without_a_token(self):
        r = self.mcp_post()
        self.assertEqual(r.status_code, 401)
        self.assertEqual(
            r.headers["WWW-Authenticate"],
            f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"',
        )
        self.last_upstream.assert_not_called()
        bad = self.mcp_post("dvoa_not-a-real-token")
        self.assertEqual(bad.status_code, 401)
        self.assertIn('error="invalid_token"', bad.headers["WWW-Authenticate"])

    def test_mcp_refuses_session_cookie_and_session_jwt(self):
        member = self.session_client(self.member)
        r = self.mcp_post(client=member)
        self.assertEqual(r.status_code, 401, "a session cookie is not an MCP credential")
        self.last_upstream.assert_not_called()
        jwt_token = self.next_auth._create_token(str(self.member), "x")
        r = self.mcp_post(jwt_token)
        self.assertEqual(r.status_code, 401, "nor is a session JWT as a bearer")
        self.last_upstream.assert_not_called()

    def test_mcp_with_oauth_token_forwards_an_assertion_never_the_token(self):
        _, tokens, _ = self.full_flow()
        r = self.mcp_post(tokens["access_token"])
        self.assertEqual(r.status_code, 200)
        sent = self.last_upstream.call_args.kwargs["headers"]["Authorization"]
        self.assertTrue(sent.startswith("Bearer dvmcp_"), sent)
        self.assertNotIn(tokens["access_token"], sent)

    def test_oauth_token_is_not_accepted_by_the_rest_api(self):
        _, tokens, _ = self.full_flow()
        for path in ("/api/next/mcp/catalog", "/api/next/api/v1/watchlist", "/api/next/profile"):
            r = self.client.get(path, headers={"Authorization": f"Bearer {tokens['access_token']}"})
            self.assertEqual(r.status_code, 401, path)
        r = self.client.get("/api/next/mcp/catalog", headers={"Authorization": f"Bearer {tokens['refresh_token']}"})
        self.assertEqual(r.status_code, 401)

    def test_assertion_carries_the_ceiling_to_the_rest_api(self):
        _, tokens, _ = self.full_flow(user_id=self.owner)
        self.mcp_post(tokens["access_token"])
        assertion = self.last_upstream.call_args.kwargs["headers"]["Authorization"]
        catalog = self.client.get("/api/next/mcp/catalog", headers={"Authorization": assertion})
        self.assertEqual(catalog.status_code, 200, catalog.data)
        allowed = {t["name"] for t in catalog.get_json()["tools"] if t["allowed"]}
        self.assertIn("search_collection", allowed)
        self.assertNotIn("delete_movie", allowed, "the owner's AI app still cannot delete")
        admin = self.client.get("/api/next/admin/users", headers={"Authorization": assertion})
        self.assertIn(admin.status_code, {401, 403, 404})

    def test_revoking_the_app_ends_it_at_once(self):
        _, tokens, user = self.full_flow()
        self.assertEqual(self.mcp_post(tokens["access_token"]).status_code, 200)
        status = user.get("/api/next/mcp/oauth/status").get_json()
        self.assertEqual(len(status["apps"]), 1)
        self.assertIsNotNone(status["apps"][0]["lastUsedAt"], "real last use, written by the proxy")
        gone = user.delete(f"/api/next/mcp/oauth/apps/{status['apps'][0]['id']}")
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(self.mcp_post(tokens["access_token"]).status_code, 401)

    def test_revoke_endpoint_never_errors_and_kills_the_family(self):
        _, tokens, _ = self.full_flow()
        self.assertEqual(self.client.post("/oauth/revoke", data={"token": "garbage"}).status_code, 200)
        self.assertEqual(self.client.post("/oauth/revoke", data={"token": tokens["refresh_token"]}).status_code, 200)
        self.assertEqual(self.mcp_post(tokens["access_token"]).status_code, 401)

    def test_api_token_path_is_unchanged(self):
        r = self.mcp_post("dvapi_some-token")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.last_upstream.call_args.kwargs["headers"]["Authorization"], "Bearer dvapi_some-token")

    # management API ----------------------------------------------------------------------

    def test_management_api_scoping(self):
        member = self.session_client(self.member)
        owner = self.session_client(self.owner)
        status = member.get("/api/next/mcp/oauth/status").get_json()
        self.assertFalse(status["isOwner"])
        self.assertTrue(owner.get("/api/next/mcp/oauth/status").get_json()["isOwner"])
        self.assertEqual(member.put("/api/next/mcp/oauth/settings", json={"enabled": False}).status_code, 403)
        self.assertEqual(self.client.get("/api/next/mcp/oauth/status").status_code, 401)
        self.assertNotIn("delete_movie", {t["name"] for t in status["tools"]})
        self.assertEqual(status["mcpUrl"], MCP)
        # one person's apps are invisible to everyone else, the owner included
        self.full_flow(user_id=self.member)
        self.assertEqual(len(member.get("/api/next/mcp/oauth/status").get_json()["apps"]), 1)
        self.assertEqual(owner.get("/api/next/mcp/oauth/status").get_json()["apps"], [])
        self.assertNotIn("Access-Control-Allow-Origin", member.get("/api/next/mcp/oauth/status").headers)

    def test_no_login_state_is_reported_to_the_ui(self):
        owner = self.session_client(self.owner)
        self._set_auth(False)
        status = owner.get("/api/next/mcp/oauth/status").get_json()
        self.assertEqual(status["state"], "no_login")
        self.assertTrue(status["reason"])


if __name__ == "__main__":
    unittest.main()

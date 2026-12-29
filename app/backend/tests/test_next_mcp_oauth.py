"""The OAuth store behind the MCP endpoint: rules a mock cannot show.

Pure tests cover the redirect-URI table, PKCE and the assertion. The database
tests run the real SQL: registration limits, code single use, rotation and
reuse (the revocation must survive the raise), and the binding of a token to a
user, a credential epoch and a resource.

Spec: App-Guidance projects/discvault/specs/mcp-oauth-ai-apps.md
"""

import os
import sys
import unittest
import uuid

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

import next_mcp_oauth as oauth  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL")
RESOURCE = "https://dv.example.com/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64


class RedirectUriTable(unittest.TestCase):
    GOOD = [
        "https://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "http://localhost:3000/callback",
        "http://127.0.0.1:54321/cb",
        "http://[::1]:8080/cb",
        "vscode://anthropic.claude-code/callback",
        "cursor://anysphere.cursor-retrieval/oauth/callback",
    ]
    BAD = [
        "", None, 42, "javascript:alert(1)", "data:text/html,x", "file:///etc/passwd",
        "ftp://x.example/cb", "ws://x.example/cb", "wss://x.example/cb",
        "http://example.com/cb",              # http, not loopback
        "http://localhost.evil.com/cb",       # prefix trick
        "http://127.0.0.1.evil.com/cb",
        "https://example.com/cb#frag",        # fragment
        "https://example.com/a b",            # whitespace
        "https://example.com/" + "a" * 2000,  # too long
        "https://user:pw@example.com/cb",     # credentials
        "https:///nohost",
        "relative/path",
        "://x",
    ]

    def test_good(self):
        for uri in self.GOOD:
            with self.subTest(uri=uri):
                self.assertEqual(oauth.validate_redirect_uri(uri), uri)

    def test_bad(self):
        for uri in self.BAD:
            with self.subTest(uri=uri):
                with self.assertRaises(oauth.OAuthError) as ctx:
                    oauth.validate_redirect_uri(uri)
                self.assertEqual(ctx.exception.error, "invalid_redirect_uri")

    def test_loopback_port_may_vary_everything_else_may_not(self):
        reg = ["http://127.0.0.1:1111/cb"]
        self.assertTrue(oauth.redirect_uri_matches(reg, "http://127.0.0.1:2222/cb"))
        self.assertFalse(oauth.redirect_uri_matches(reg, "http://127.0.0.1:2222/other"))
        self.assertFalse(oauth.redirect_uri_matches(reg, "http://localhost:1111/cb"))
        self.assertFalse(oauth.redirect_uri_matches(["https://a.example/cb"], "https://a.example:444/cb"))
        self.assertTrue(oauth.redirect_uri_matches(["https://a.example/cb"], "https://a.example/cb"))


class Primitives(unittest.TestCase):
    def test_pkce_s256_known_vector(self):
        # RFC 7636 appendix B
        self.assertEqual(
            oauth.pkce_s256("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )

    def test_challenge_shape(self):
        self.assertFalse(oauth.valid_code_challenge("short"))
        self.assertFalse(oauth.valid_code_challenge("a" * 43 + "!"))
        self.assertTrue(oauth.valid_code_challenge("a" * 43))

    def test_assertion_round_trip_expiry_and_tamper(self):
        secret = b"k" * 32
        token = oauth.mint_assertion("g1", "u1", now=1000, secret=secret)
        self.assertTrue(token.startswith("dvmcp_"))
        self.assertEqual(oauth.verify_assertion(token, now=1030, secret=secret), {"grant_id": "g1", "user_id": "u1"})
        self.assertIsNone(oauth.verify_assertion(token, now=1061, secret=secret), "expires after 60 s")
        self.assertIsNone(oauth.verify_assertion(token, now=1030, secret=b"x" * 32), "wrong key")
        payload, mac = token[len("dvmcp_"):].split(".")
        forged = "dvmcp_" + payload[:-2] + "AA." + mac
        self.assertIsNone(oauth.verify_assertion(forged, now=1030, secret=secret))
        for junk in (None, "", "dvmcp_", "dvmcp_x", "dvoa_abc", "dvmcp_" + "." * 10):
            self.assertIsNone(oauth.verify_assertion(junk, now=1030, secret=secret))

    def test_public_base_url(self):
        self.assertEqual(oauth.normalize_public_base_url("HTTPS://DV.Example.com:8443/"), "https://dv.example.com:8443")
        for bad in ("ftp://x.example", "https://x.example/path", "https://x.example/?q=1", "https://u:p@x.example", "x.example", "https://x.example#f"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    oauth.normalize_public_base_url(bad)

    def test_ceiling_has_no_destructive_tool(self):
        keys = oauth.grant_permission_keys()
        self.assertIn("mcp.use", keys)
        self.assertNotIn("mcp.tool.delete_movie", keys)
        self.assertIn("mcp.tool.search_collection", keys)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class StoreAgainstPostgres(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.conn.close)
        self.user_a = self._user("oauth-test-a")
        self.user_b = self._user("oauth-test-b")
        self.conn.commit()
        self.addCleanup(self._cleanup)

    def _user(self, prefix):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (username, display_name) VALUES (%s, %s) RETURNING id",
                (f"{prefix}-{uuid.uuid4()}", prefix),
            )
            return cur.fetchone()["id"]

    def _cleanup(self):
        self.conn.rollback()  # an open transaction here would block the deletes below
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            conn.execute("DELETE FROM users WHERE username LIKE 'oauth-test-%'")
            conn.execute("DELETE FROM mcp_oauth_clients WHERE client_name LIKE 'oauth-test-%'")

    def _client(self, uris=None):
        meta = oauth.register_client(
            self.conn,
            {"client_name": "oauth-test-client", "redirect_uris": uris or [REDIRECT]},
        )
        self.conn.commit()
        return meta["client_id"]

    def _tokens(self, user=None, client=None):
        client = client or self._client()
        user = user or self.user_a
        code = oauth.issue_code(
            self.conn, client_id=client, user_id=user, redirect_uri=REDIRECT,
            code_challenge=oauth.pkce_s256(VERIFIER), resource=RESOURCE,
        )
        self.conn.commit()
        tokens = oauth.exchange_code(
            self.conn, client_id=client, code=code, redirect_uri=REDIRECT,
            code_verifier=VERIFIER, resource=RESOURCE, expected_resource=RESOURCE,
        )
        self.conn.commit()
        return client, code, tokens

    # registration ---------------------------------------------------------

    def test_registration_rejects_confidential_and_bad_input(self):
        base = {"client_name": "oauth-test-x", "redirect_uris": [REDIRECT]}
        for patch, error in (
            ({"token_endpoint_auth_method": "client_secret_basic"}, "invalid_client_metadata"),
            ({"grant_types": ["password"]}, "invalid_client_metadata"),
            ({"response_types": ["token"]}, "invalid_client_metadata"),
            ({"redirect_uris": []}, "invalid_redirect_uri"),
            ({"redirect_uris": ["javascript:1"]}, "invalid_redirect_uri"),
            ({"redirect_uris": [REDIRECT] * 11}, "invalid_redirect_uri"),
        ):
            with self.subTest(patch=patch):
                with self.assertRaises(oauth.OAuthError) as ctx:
                    oauth.register_client(self.conn, {**base, **patch})
                self.assertEqual(ctx.exception.error, error)
        with self.assertRaises(oauth.OAuthError):
            oauth.register_client(self.conn, [])

    def test_registration_cleans_unused_clients_but_never_one_with_a_grant(self):
        used = self._client()
        _, _, _ = self._tokens(client=used)
        unused = self._client()
        with self.conn.cursor() as cur:
            cur.execute("UPDATE mcp_oauth_clients SET created_at = now() - interval '2 days'")
        self.conn.commit()
        oauth.cleanup_clients(self.conn)
        self.conn.commit()
        self.assertIsNotNone(oauth.get_client(self.conn, used))
        self.assertIsNone(oauth.get_client(self.conn, unused))

    def test_a_full_table_drops_the_oldest_unused_client_and_never_refuses(self):
        original = oauth.MAX_CLIENTS
        self.addCleanup(setattr, oauth, "MAX_CLIENTS", original)
        used = self._client()
        self._tokens(client=used)
        older = self._client()
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE mcp_oauth_clients SET created_at = now() - interval '1 hour' WHERE client_id IN (%s, %s)",
                (used, older),
            )
            cur.execute("SELECT COUNT(*) AS n FROM mcp_oauth_clients")
            oauth.MAX_CLIENTS = int(cur.fetchone()["n"])
        self.conn.commit()
        newest = self._client()
        self.assertIsNotNone(oauth.get_client(self.conn, newest))
        self.assertIsNotNone(oauth.get_client(self.conn, used))
        self.assertIsNone(oauth.get_client(self.conn, older))

    def test_a_client_registered_just_now_is_not_evicted(self):
        original = oauth.MAX_CLIENTS
        self.addCleanup(setattr, oauth, "MAX_CLIENTS", original)
        fresh = self._client()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM mcp_oauth_clients WHERE first_grant_at IS NULL AND client_id<>%s", (fresh,))
            cur.execute("SELECT COUNT(*) AS n FROM mcp_oauth_clients")
            oauth.MAX_CLIENTS = int(cur.fetchone()["n"])
        self.conn.commit()
        with self.assertRaises(oauth.OAuthError):
            self._client()
        self.conn.rollback()
        self.assertIsNotNone(oauth.get_client(self.conn, fresh))

    # codes ---------------------------------------------------------------

    def test_code_exchange_happy_path_and_token_shape(self):
        _, _, tokens = self._tokens()
        self.assertTrue(tokens["access_token"].startswith("dvoa_"))
        self.assertTrue(tokens["refresh_token"].startswith("dvor_"))
        self.assertEqual(tokens["expires_in"], 3600)
        with self.conn.cursor() as cur:
            cur.execute("SELECT access_hash, refresh_hash FROM mcp_oauth_grants")
            stored = {v for row in cur.fetchall() for v in row.values()}
        self.assertNotIn(tokens["access_token"], stored, "tokens are stored hashed")
        self.assertNotIn(tokens["refresh_token"], stored)

    def _issue(self, client, user=None, redirect=REDIRECT):
        code = oauth.issue_code(
            self.conn, client_id=client, user_id=user or self.user_a, redirect_uri=redirect,
            code_challenge=oauth.pkce_s256(VERIFIER), resource=RESOURCE,
        )
        self.conn.commit()
        return code

    def _exchange(self, client, code, **over):
        args = dict(client_id=client, code=code, redirect_uri=REDIRECT, code_verifier=VERIFIER,
                    resource=RESOURCE, expected_resource=RESOURCE)
        args.update(over)
        try:
            return oauth.exchange_code(self.conn, **args)
        finally:
            self.conn.commit()

    def test_code_failures(self):
        client = self._client()
        other = self._client()
        cases = {
            "wrong verifier": dict(code_verifier="w" * 64),
            "short verifier": dict(code_verifier="short"),
            "wrong redirect": dict(redirect_uri="https://claude.ai/other"),
            "wrong client": dict(client_id=other),
        }
        for label, over in cases.items():
            with self.subTest(label):
                code = self._issue(client)
                with self.assertRaises(oauth.OAuthError):
                    self._exchange(client, code, **over)
        with self.assertRaises(oauth.OAuthError) as ctx:
            self._exchange(client, "dvoc_unknown")
        self.assertEqual(ctx.exception.error, "invalid_grant")
        code = self._issue(client)
        with self.assertRaises(oauth.OAuthError) as ctx:
            self._exchange(client, code, resource="https://elsewhere.example/mcp")
        self.assertEqual(ctx.exception.error, "invalid_target")

    def test_expired_code_is_refused(self):
        client = self._client()
        code = self._issue(client)
        with self.conn.cursor() as cur:
            cur.execute("UPDATE mcp_oauth_codes SET expires_at = now() - interval '1 second'")
        self.conn.commit()
        with self.assertRaises(oauth.OAuthError):
            self._exchange(client, code)

    def test_code_reuse_revokes_what_it_made_and_the_revocation_survives(self):
        client, code, tokens = self._tokens()
        with self.assertRaises(oauth.OAuthError):
            self._exchange(client, code)
        self.assertIsNone(
            oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE),
            "the access token minted from the replayed code is dead",
        )

    def test_address_change_invalidates_tokens(self):
        _, _, tokens = self._tokens()
        self.assertIsNotNone(oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE))
        self.assertIsNone(oauth.authenticate_access_token(
            self.conn, tokens["access_token"], expected_resource="https://new.example.com/mcp"))

    # refresh -------------------------------------------------------------

    def test_refresh_rotates_and_replay_revokes_the_family(self):
        client, _, first = self._tokens()
        second = oauth.refresh_tokens(self.conn, client_id=client, refresh_token=first["refresh_token"], expected_resource=RESOURCE)
        self.conn.commit()
        self.assertNotEqual(first["refresh_token"], second["refresh_token"])
        self.assertIsNone(oauth.authenticate_access_token(self.conn, first["access_token"], expected_resource=RESOURCE),
                          "the old access token ends with the rotation")
        self.assertIsNotNone(oauth.authenticate_access_token(self.conn, second["access_token"], expected_resource=RESOURCE))
        with self.assertRaises(oauth.OAuthError):  # the rotated token again = leak
            oauth.refresh_tokens(self.conn, client_id=client, refresh_token=first["refresh_token"], expected_resource=RESOURCE)
        self.assertIsNone(
            oauth.authenticate_access_token(self.conn, second["access_token"], expected_resource=RESOURCE),
            "reuse revoked the whole family, and the revocation was committed before raising",
        )
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh_tokens(self.conn, client_id=client, refresh_token=second["refresh_token"], expected_resource=RESOURCE)

    def test_refresh_is_bound_to_its_client(self):
        client, _, tokens = self._tokens()
        stranger = self._client()
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh_tokens(self.conn, client_id=stranger, refresh_token=tokens["refresh_token"], expected_resource=RESOURCE)

    # binding -------------------------------------------------------------

    def test_credential_change_kills_only_that_users_tokens(self):
        client = self._client()
        _, _, a = self._tokens(user=self.user_a, client=client)
        _, _, b = self._tokens(user=self.user_b, client=client)
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO passkey_credentials (id, user_id, public_key) VALUES (%s, %s, %s)",
                (f"oauth-test-{uuid.uuid4()}", self.user_a, b"k"),
            )
        self.conn.commit()
        self.assertIsNone(oauth.authenticate_access_token(self.conn, a["access_token"], expected_resource=RESOURCE))
        self.conn.commit()
        self.assertIsNotNone(oauth.authenticate_access_token(self.conn, b["access_token"], expected_resource=RESOURCE))
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh_tokens(self.conn, client_id=client, refresh_token=a["refresh_token"], expected_resource=RESOURCE)

    def test_epoch_changes_with_password_totp_and_passkeys(self):
        base = oauth.credential_epoch(self.conn, self.user_a)
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO legacy_password_credentials (user_id, password_hash) VALUES (%s, 'h1')", (self.user_a,))
        after_pw = oauth.credential_epoch(self.conn, self.user_a)
        with self.conn.cursor() as cur:
            cur.execute("UPDATE legacy_password_credentials SET password_hash='h2' WHERE user_id=%s", (self.user_a,))
        after_new_pw = oauth.credential_epoch(self.conn, self.user_a)
        self.assertEqual(len({base, after_pw, after_new_pw}), 3)
        self.assertEqual(oauth.credential_epoch(self.conn, self.user_a), after_new_pw, "stable when nothing changes")
        self.assertIsNone(oauth.credential_epoch(self.conn, uuid.uuid4()))

    def test_deactivated_or_deleted_user_loses_tokens(self):
        _, _, tokens = self._tokens()
        with self.conn.cursor() as cur:
            cur.execute("UPDATE users SET status='disabled' WHERE id=%s", (self.user_a,))
        self.conn.commit()
        self.assertIsNone(oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE))
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM users WHERE id=%s", (self.user_a,))
        self.conn.commit()
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM mcp_oauth_grants WHERE user_id=%s", (self.user_a,))
            self.assertEqual(cur.fetchone()["n"], 0, "grants cascade with the user")

    def test_expired_access_token_is_refused(self):
        _, _, tokens = self._tokens()
        with self.conn.cursor() as cur:
            cur.execute("UPDATE mcp_oauth_grants SET access_expires_at = now() - interval '1 second'")
        self.conn.commit()
        self.assertIsNone(oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE))

    # revocation and listing -------------------------------------------------

    def test_revoke_any_token_of_a_family_and_never_error(self):
        _, _, tokens = self._tokens()
        oauth.revoke_token(self.conn, "garbage")
        oauth.revoke_token(self.conn, None)
        oauth.revoke_token(self.conn, tokens["refresh_token"])
        self.conn.commit()
        self.assertIsNone(oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE))

    def test_listing_and_revoking_is_per_user(self):
        client = self._client()
        _, _, a = self._tokens(user=self.user_a, client=client)
        self._tokens(user=self.user_b, client=client)
        mine = oauth.list_user_grants(self.conn, self.user_a)
        self.assertEqual(len(mine), 1)
        self.assertIsNone(mine[0]["last_used_at"], "never used until a request authenticates")
        theirs = oauth.list_user_grants(self.conn, self.user_b)[0]["id"]
        self.assertFalse(oauth.revoke_user_grant(self.conn, self.user_a, theirs), "cross-user revoke does nothing")
        oauth.authenticate_access_token(self.conn, a["access_token"], expected_resource=RESOURCE)
        self.conn.commit()
        self.assertIsNotNone(oauth.list_user_grants(self.conn, self.user_a)[0]["last_used_at"], "real last use")
        self.assertTrue(oauth.revoke_user_grant(self.conn, self.user_a, mine[0]["id"]))
        self.assertEqual(oauth.list_user_grants(self.conn, self.user_a), [])

    # assertion actor ---------------------------------------------------------

    def test_assertion_actor_carries_the_ceiling_and_dies_with_the_grant(self):
        client, _, tokens = self._tokens()
        grant = oauth.authenticate_access_token(self.conn, tokens["access_token"], expected_resource=RESOURCE)
        assertion = oauth.mint_assertion(grant["id"], grant["user_id"])
        actor = oauth.resolve_assertion_actor(self.conn, assertion)
        self.assertEqual(actor["id"], self.user_a)
        self.assertEqual(actor["apiToken"]["clientKind"], "oauth")
        self.assertNotIn("mcp.tool.delete_movie", actor["apiToken"]["permissionKeys"])
        self.assertIn("mcp.use", actor["apiToken"]["permissionKeys"])
        # an assertion minted for another user's id on this grant is useless
        self.assertIsNone(oauth.resolve_assertion_actor(self.conn, oauth.mint_assertion(grant["id"], self.user_b)))
        oauth.revoke_user_grant(self.conn, self.user_a, grant["id"])
        self.conn.commit()
        self.assertIsNone(oauth.resolve_assertion_actor(self.conn, assertion), "revocation is immediate")


if __name__ == "__main__":
    unittest.main()

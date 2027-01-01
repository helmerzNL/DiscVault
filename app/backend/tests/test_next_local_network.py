"""Signing in and syncing over plain http on the operator's own network (#1026)."""

import base64
import hashlib
import os
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:
    psycopg = None

from next_local_network import host_is_own_network, request_is_within_own_network

DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "lan-test-"
LAN_URL = "http://192.168.1.20:5000"
LAN_PEER = "192.168.1.50"


def within(remote_addr=LAN_PEER, host="192.168.1.20:5000", **headers):
    return request_is_within_own_network(
        remote_addr=remote_addr,
        host=host,
        headers={name.replace("_", "-"): value for name, value in headers.items()},
    )


class OwnNetworkRules(unittest.TestCase):
    def test_own_hosts(self):
        for host in (
            "10.0.0.1", "172.16.0.1", "172.31.255.254:5000", "192.168.1.20:5000",
            "127.0.0.1", "169.254.4.4", "[::1]:5000", "[fe80::1]", "[fd12:3456::1]:80",
            "[::ffff:192.168.1.20]", "localhost:5000", "tower", "Tower:5000",
            "nas.local", "nas.local.", "disc.lan", "disc.home", "disc.home.arpa",
            "disc.internal", "disc.localdomain", "nas.fritz.box", "app.localhost",
        ):
            self.assertTrue(host_is_own_network(host), host)

    def test_public_and_malformed_hosts(self):
        for host in (
            "", "8.8.8.8", "172.32.0.1", "100.64.0.1", "192.0.2.10", "[2001:db8::1]",
            "[::ffff:8.8.8.8]", "discvault.example.com", "example.com:5000",
            "nas.local.example.com", "evillocal.com", "box.arpa", "fritz.box.example.com",
            "134744072", "0x08080808", "010.8.8.8", "8.8.8.8.nip.io",
            "user@192.168.1.20", "192.168.1.20@example.com", "192.168.1.20/..",
            "192.168.1.20:abc", "a..local", ".local",
        ):
            self.assertFalse(host_is_own_network(host), host)

    def test_the_connection_itself_must_be_local(self):
        self.assertTrue(within())
        self.assertTrue(within(remote_addr="::ffff:192.168.1.50"))
        self.assertTrue(within(remote_addr="fe80::1%eth0"))
        for peer in ("8.8.8.8", "2001:db8::1", "", None, "unix"):
            self.assertFalse(within(remote_addr=peer), peer)
        # Nothing the client sends makes a public connection local.
        self.assertFalse(
            within(remote_addr="8.8.8.8", X_Forwarded_For=LAN_PEER, X_Forwarded_Host="nas.local")
        )

    def test_behind_a_reverse_proxy_the_reported_client_decides(self):
        proxy = "172.18.0.2"
        self.assertTrue(within(remote_addr=proxy, X_Forwarded_For=LAN_PEER))
        self.assertTrue(within(remote_addr=proxy, Forwarded='for="[fd00::5]:4711";host=nas.local'))
        for headers in (
            {"X_Forwarded_For": "8.8.8.8"},
            # A proxy appends the real client after whatever the client claimed.
            {"X_Forwarded_For": f"{LAN_PEER}, 8.8.8.8"},
            {"X_Forwarded_For": f"8.8.8.8, {LAN_PEER}"},
            {"X_Forwarded_For": "unknown"},
            {"X_Real_IP": "8.8.8.8"},
            {"CF_Connecting_IP": "2001:db8::7"},
            {"Forwarded": f"for={LAN_PEER}, for=8.8.8.8"},
            {"Forwarded": "for=_hidden"},
            {"Forwarded": "host=discvault.example.com"},
            {"X_Forwarded_Host": "discvault.example.com"},
        ):
            self.assertFalse(within(remote_addr=proxy, **headers), headers)

    def test_a_local_forwarded_host_does_not_excuse_a_public_host(self):
        self.assertFalse(within(host="discvault.example.com", X_Forwarded_Host="localhost"))


def _challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class AppSignInOverPlainHttp(unittest.TestCase):
    SETTINGS = ("auth_enabled", "legacy_password_login_enabled")

    @classmethod
    def setUpClass(cls):
        import next_app
        import next_legacy_auth

        cls.legacy = next_legacy_auth
        cls.app = next_app.app
        cls.app.testing = True

    def setUp(self):
        env = patch.dict(
            os.environ,
            {"LEGACY_AUTH_ENABLED": "true", "RP_ID": "", "RP_ORIGIN": "", "RP_ORIGINS": ""},
        )
        env.start()
        self.addCleanup(env.stop)
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.previous = self.db.execute(
            "SELECT key, value FROM app_settings WHERE key = ANY(%s)", (list(self.SETTINGS),)
        ).fetchall()
        self.addCleanup(self._cleanup)
        for key in self.SETTINGS:
            self.db.execute(
                "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, 'true', false) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                (key,),
            )

    def _cleanup(self):
        self.db.execute("DELETE FROM users WHERE username LIKE %s", (PREFIX + "%",))
        self.db.execute("DELETE FROM app_settings WHERE key = ANY(%s)", (list(self.SETTINGS),))
        for row in self.previous:
            self.db.execute(
                "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, %s, false)",
                (row["key"], Jsonb(row["value"])),
            )

    def _password_user(self):
        name = f"{PREFIX}{uuid.uuid4().hex[:8]}"
        password = f"synthetic-{uuid.uuid4().hex}"
        secret = self.legacy.generate_totp_secret()
        nonce, ciphertext = self.legacy.encrypt_totp_secret(secret)
        user_id = self.db.execute(
            "INSERT INTO users (username, display_name) VALUES (%s, %s) RETURNING id", (name, name)
        ).fetchone()["id"]
        self.db.execute(
            "INSERT INTO legacy_password_credentials (user_id, password_hash, hash_version, "
            "must_change_password, mfa_required) VALUES (%s, %s, %s, false, true)",
            (user_id, self.legacy.hash_password(password), self.legacy.PASSWORD_HASH_VERSION),
        )
        self.db.execute(
            "INSERT INTO legacy_totp_credentials (user_id, encrypted_secret, nonce, confirmed_at) "
            "VALUES (%s, %s, %s, now())",
            (user_id, ciphertext, nonce),
        )
        self.db.execute(
            "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key='owner'",
            (user_id,),
        )
        return name, password, secret

    def _call(self, client, method, path, *, base_url=LAN_URL, peer=LAN_PEER, **kwargs):
        return client.open(
            path, method=method, base_url=base_url, environ_overrides={"REMOTE_ADDR": peer}, **kwargs
        )

    def _start(self, verifier, **kwargs):
        return self._call(
            self.app.test_client(),
            "GET",
            "/api/next/auth/mobile/start",
            query_string={"callback_scheme": "discvault", "code_challenge": _challenge(verifier)},
            **kwargs,
        )

    def test_public_requests_still_need_https(self):
        for kwargs in (
            {"base_url": "http://discvault.example.com"},
            {"peer": "8.8.8.8"},
            {"headers": {"X-Forwarded-For": "8.8.8.8"}},
            {"headers": {"X-Forwarded-Proto": "http", "X-Forwarded-Host": "discvault.example.com"}},
            # A localhost name does not make a connection local.
            {"peer": "8.8.8.8", "base_url": "http://localhost"},
            {"base_url": "http://discvault.example.com", "headers": {"X-Forwarded-Host": "localhost"}},
        ):
            refused = self._start("v" * 64, **kwargs)
            self.assertEqual(refused.status_code, 400, f"{kwargs}: {refused.data}")
            self.assertIn(b"requires HTTPS", refused.data)

    def test_https_through_a_proxy_is_unchanged(self):
        started = self._start(
            "v" * 64,
            base_url="http://discvault.example.com",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "8.8.8.8"},
        )
        self.assertEqual(started.status_code, 302, started.data)

    def test_password_and_mfa_sign_in_then_sync(self):
        username, password, secret = self._password_user()
        verifier = uuid.uuid4().hex + uuid.uuid4().hex
        browser = self.app.test_client()

        started = self._call(
            browser,
            "GET",
            "/api/next/auth/mobile/start",
            query_string={"callback_scheme": "discvault", "code_challenge": _challenge(verifier)},
        )
        self.assertEqual(started.status_code, 302, started.data)
        mobile_flow = parse_qs(urlsplit(started.headers["Location"]).query)["mobile_flow"][0]

        login = self._call(
            browser,
            "POST",
            "/api/next/auth/legacy/login",
            json={"username": username, "password": password, "mobile_flow": mobile_flow},
        )
        self.assertEqual(login.status_code, 200, login.data)
        challenge = login.get_json()
        self.assertEqual(challenge["stage"], "mfa_challenge", challenge)

        done = self._call(
            browser,
            "POST",
            "/api/next/auth/legacy/mfa/verify",
            json={"flow_token": challenge["flow_token"], "code": self.legacy.totp_code(secret)},
        )
        self.assertEqual(done.status_code, 200, done.data)
        callback = urlsplit(done.get_json()["callbackUrl"])
        self.assertEqual((callback.scheme, callback.netloc), ("discvault", "auth-callback"))

        # The app exchanges and syncs outside the browser: no cookie, only the token.
        app_client = self.app.test_client(use_cookies=False)
        exchanged = self._call(
            app_client,
            "POST",
            "/api/next/auth/mobile/exchange",
            json={"code": parse_qs(callback.query)["code"][0], "code_verifier": verifier},
        )
        self.assertEqual(exchanged.status_code, 200, exchanged.data)
        bearer = {"Authorization": f"Bearer {exchanged.get_json()['token']}"}

        for path in ("/api/next/sync/state", "/api/next/sync/bootstrap", "/api/next/sync/delta"):
            synced = self._call(app_client, "GET", path, headers=bearer)
            self.assertEqual(synced.status_code, 200, f"{path}: {synced.data}")
        anonymous = self._call(app_client, "GET", "/api/next/sync/bootstrap")
        self.assertEqual(anonymous.status_code, 401, anonymous.data)

    def test_browser_session_over_http_gets_a_cookie_without_secure(self):
        username, password, secret = self._password_user()
        browser = self.app.test_client()
        login = self._call(
            browser,
            "POST",
            "/api/next/auth/legacy/login",
            json={"username": username, "password": password},
        )
        done = self._call(
            browser,
            "POST",
            "/api/next/auth/legacy/mfa/verify",
            json={"flow_token": login.get_json()["flow_token"], "code": self.legacy.totp_code(secret)},
        )
        self.assertEqual(done.status_code, 200, done.data)
        cookie = done.headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("dv_next_session="), cookie)
        self.assertNotIn("Secure", cookie)

        # With that session the app is sent straight back.
        started = self._call(
            browser,
            "GET",
            "/api/next/auth/mobile/start",
            query_string={"callback_scheme": "discvault", "code_challenge": _challenge("v" * 64)},
        )
        self.assertTrue(started.headers["Location"].startswith("discvault://auth-callback?"), started.data)


if __name__ == "__main__":
    unittest.main()

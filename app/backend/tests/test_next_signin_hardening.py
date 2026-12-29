"""Who may change sign-in methods, over HTTP, against a real PostgreSQL.

Passkeys, recovery codes and API tokens are account security: only a signed-in
session of the account itself may change them. Also pins the plain-http notice
on the web sign-in screens (a notice, never a refusal).
"""

import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import unittest
import uuid
from unittest.mock import patch

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.abspath(os.path.join(BACKEND, "..", ".."))
for path in (REPO_ROOT, BACKEND):
    if path not in sys.path:
        sys.path.insert(0, path)

from next_views_shared_js import SIGNED_OUT_CLEANUP_JS  # noqa: E402

os.environ.setdefault("JWT_SECRET", "unit-test-secret-not-for-production")

try:
    import cbor2
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover
    psycopg = None

DATABASE_URL = os.environ.get("DATABASE_URL")
RP_ID = "discvault.test"
ORIGIN = f"https://{RP_ID}"
PREFIX = "signin-"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@unittest.skipUnless(shutil.which("node"), "requires node")
class DiscoverCacheAfterSignOut(unittest.TestCase):
    def test_an_answer_asked_for_before_sign_out_is_not_kept(self):
        with open(os.path.join(BACKEND, "next_views_ui.py"), encoding="utf-8") as handle:
            ui = handle.read()
        start = ui.index("const DISCOVER_DETAIL_TTL_MS")
        functions = SIGNED_OUT_CLEANUP_JS + "\n" + ui[start : ui.index('""" + PLUGIN_DISPLAY_NAME_JS', start)]
        script = (
            "const store = new Map();\n"
            "const localStorage = {getItem: (k) => store.has(k) ? store.get(k) : null,"
            " setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k)};\n"
            + functions
            + """
            const before = discoverDetailEpoch();
            discoverDetailCacheClear();
            discoverDetailCacheSet("movie:1", {title: "late"}, before);
            const late = discoverDetailCacheGet("movie:1");
            discoverDetailCacheSet("movie:2", {title: "new"}, discoverDetailEpoch());
            // A write that lost the race with another tab's sign-out.
            const stale = loadDiscoverDetailCache();
            stale["movie:3"] = {cachedAt: Date.now(), epoch: before, detail: {title: "raced"}};
            saveDiscoverDetailCache(stale);
            console.log(JSON.stringify([late, discoverDetailCacheGet("movie:2"), discoverDetailCacheGet("movie:3")]));
            """
        )
        output = subprocess.check_output(["node", "-e", script], text=True)
        self.assertEqual(json.loads(output), [None, {"title": "new"}, None])
        self.assertIn("discoverDetailCacheSet(cacheKey, detail, epoch)", ui)

    def test_every_page_that_signs_out_forgets_the_user(self):
        for page in ("next_views_ui.py", "next_views_collection.py", "next_views_migration.py"):
            with open(os.path.join(BACKEND, page), encoding="utf-8") as handle:
                source = handle.read()
            self.assertIn('""" + SIGNED_OUT_CLEANUP_JS + """', source, page)
            self.assertIn("await forgetSignedInBrowserData();", source, page)


class SignInScreenNotice(unittest.TestCase):
    KEY = "auth.insecureTransportWarning"

    def read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8-sig") as handle:
            return handle.read()

    def test_every_password_and_recovery_form_carries_the_notice(self):
        ui = self.read("app", "backend", "next_views_ui.py")
        for form in ('id="appReviewForm"', 'id="appRecoveryForm"', 'id="startupLegacyFields"'):
            start = ui.index(form)
            self.assertIn("data-insecure-transport-warning", ui[start : start + 500], form)
        collection = self.read("app", "backend", "next_views_collection.py")
        start = collection.index('id="authReviewFields"')
        self.assertIn("data-insecure-transport-warning", collection[start : start + 500])
        for source in (ui, collection):
            self.assertIn('classList.toggle("hidden", window.isSecureContext !== false)', source)

    def test_every_locale_has_the_notice(self):
        folder = os.path.join(REPO_ROOT, "app", "frontend", "i18n", "next")
        for name in os.listdir(folder):
            data = json.loads(self.read("app", "frontend", "i18n", "next", name))
            self.assertTrue(str(data.get(self.KEY) or "").strip(), name)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class SignInMethodOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import next_app
        import next_auth

        cls.next_auth = next_auth
        cls.app = next_app.app
        cls.app.testing = True

    def setUp(self):
        env = patch.dict(os.environ, {"RP_ID": RP_ID, "RP_ORIGIN": ORIGIN, "RP_ORIGINS": ORIGIN})
        env.start()
        self.addCleanup(env.stop)
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.previous = {
            row["key"]: row["value"]
            for row in self.db.execute(
                "SELECT key, value FROM app_settings WHERE key IN ('auth_enabled', 'registration_enabled')"
            ).fetchall()
        }
        self.addCleanup(self._cleanup)
        self.owner, self.owner_name, self.owner_credential = self._user("owner")
        self.admin, self.admin_name, _ = self._user("admin")
        self.member, self.member_name, _ = self._user("member")
        self._set("auth_enabled", True)
        self._set("registration_enabled", True)

    def _set(self, key, value):
        self.db.execute(
            "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, to_jsonb(%s::boolean), false) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (key, value),
        )

    def _cleanup(self):
        self.db.execute("DELETE FROM users WHERE username LIKE %s", (PREFIX + "%",))
        self.db.execute("DELETE FROM app_settings WHERE key IN ('auth_enabled', 'registration_enabled')")
        for key, value in self.previous.items():
            self.db.execute(
                "INSERT INTO app_settings (key, value, is_secret) VALUES (%s, %s, false)",
                (key, psycopg.types.json.Jsonb(value)),
            )

    def _user(self, role):
        name = f"{PREFIX}{role}-{uuid.uuid4().hex[:8]}"
        user_id = self.db.execute(
            "INSERT INTO users (username, display_name) VALUES (%s, %s) RETURNING id", (name, name)
        ).fetchone()["id"]
        credential_id = b64(uuid.uuid4().bytes)
        self.db.execute(
            "INSERT INTO passkey_credentials (id, user_id, public_key, credential_name) VALUES (%s, %s, %s, 'first')",
            (credential_id, user_id, b"k"),
        )
        self.db.execute(
            "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key=%s",
            (user_id, role if role != "member" else "media_viewer"),
        )
        return user_id, name, credential_id

    # helpers ---------------------------------------------------------------

    def anonymous(self):
        return self.app.test_client()

    def session(self, user_id):
        client = self.anonymous()
        client.set_cookie(
            self.next_auth.SESSION_COOKIE_NAME,
            self.next_auth._create_token(str(user_id), "x"),
            domain=RP_ID,
        )
        return client

    def api_token(self, user_id, keys=("api.read", "api.tokens.manage")):
        value = self.next_auth.next_create_api_token_value()
        self.db.execute(
            "INSERT INTO api_access_tokens (user_id, name, token_hash, scopes, permission_keys, created_by) "
            "VALUES (%s, 'signin-token', %s, %s, %s, %s)",
            (
                user_id,
                self.next_auth.next_api_token_hash(value),
                psycopg.types.json.Jsonb(["api"]),
                psycopg.types.json.Jsonb(list(keys)),
                user_id,
            ),
        )
        return {"Authorization": f"Bearer {value}"}

    def post(self, client, path, body=None, **kwargs):
        return client.post(path, json=body or {}, base_url=ORIGIN, **kwargs)

    def options(self, client, username, **kwargs):
        return self.post(client, "/api/next/auth/register/options", {"username": username}, **kwargs)

    def verify(self, client, options, username, credential_id, **kwargs):
        challenge = options.get_json()["options"]["challenge"]
        client_data = json.dumps(
            {"type": "webauthn.create", "challenge": challenge, "origin": ORIGIN}
        ).encode()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: b"\x01" * 32, -3: b"\x02" * 32})
        auth_data = (
            hashlib.sha256(RP_ID.encode()).digest()
            + b"\x45"
            + struct.pack(">I", 0)
            + b"\x00" * 16
            + struct.pack(">H", len(credential_id))
            + credential_id
            + cose
        )
        return self.post(
            client,
            "/api/next/auth/register/verify",
            {
                "user_id": options.get_json()["user_id"],
                "username": username,
                "credential": {
                    "response": {
                        "clientDataJSON": b64(client_data),
                        "attestationObject": b64(cbor2.dumps({"authData": auth_data})),
                    }
                },
            },
            **kwargs,
        )

    def passkeys(self, user_id):
        return [
            row["id"]
            for row in self.db.execute(
                "SELECT id FROM passkey_credentials WHERE user_id=%s ORDER BY created_at", (user_id,)
            ).fetchall()
        ]

    # registration ----------------------------------------------------------

    def test_account_holder_can_add_a_passkey(self):
        client = self.session(self.member)
        options = self.options(client, self.member_name)
        self.assertEqual(options.status_code, 200, options.data)
        done = self.verify(client, options, self.member_name, uuid.uuid4().bytes)
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(len(self.passkeys(self.member)), 2)

    def test_new_account_on_an_open_instance(self):
        client = self.anonymous()
        name = f"{PREFIX}new-{uuid.uuid4().hex[:8]}"
        options = self.options(client, name)
        self.assertEqual(options.status_code, 200, options.data)
        done = self.verify(client, options, name, uuid.uuid4().bytes)
        self.assertEqual(done.status_code, 200, done.data)

    def test_a_registered_passkey_is_never_replaced(self):
        client = self.anonymous()
        name = f"{PREFIX}new-{uuid.uuid4().hex[:8]}"
        options = self.options(client, name)
        raw = base64.urlsafe_b64decode(self.owner_credential + "==")
        done = self.verify(client, options, name, raw)
        self.assertEqual(done.status_code, 409, done.data)
        self.assertEqual(self.passkeys(self.owner), [self.owner_credential])
        row = self.db.execute(
            "SELECT public_key FROM passkey_credentials WHERE id=%s", (self.owner_credential,)
        ).fetchone()
        self.assertEqual(bytes(row["public_key"]), b"k")
        self.assertIsNone(
            self.db.execute("SELECT id FROM users WHERE username=%s", (name,)).fetchone()
        )

    def test_nobody_else_adds_a_passkey_to_an_account(self):
        for caller, target in (
            (self.anonymous(), self.owner_name),
            (self.session(self.member), self.owner_name),
            (self.session(self.admin), self.owner_name),
            (self.session(self.admin), self.member_name),
            (self.session(self.owner), self.member_name),
        ):
            refused = self.options(caller, target)
            self.assertEqual(refused.status_code, 403, refused.data)

    def test_a_token_adds_no_passkey(self):
        for holder, name in ((self.owner, self.owner_name), (self.admin, self.admin_name)):
            refused = self.options(self.anonymous(), name, headers=self.api_token(holder))
            self.assertEqual(refused.status_code, 403, refused.data)
        # A challenge a session asked for cannot be finished with a token.
        options = self.options(self.session(self.owner), self.owner_name)
        refused = self.verify(
            self.anonymous(), options, self.owner_name, uuid.uuid4().bytes,
            headers=self.api_token(self.owner),
        )
        self.assertEqual(refused.status_code, 403, refused.data)
        self.assertEqual(len(self.passkeys(self.owner)), 1)

    def test_closed_instance_needs_an_invite_unless_an_admin_asks(self):
        self._set("registration_enabled", False)
        name = f"{PREFIX}new-{uuid.uuid4().hex[:8]}"
        for client, headers in (
            (self.anonymous(), None),
            (self.session(self.member), None),
            (self.anonymous(), self.api_token(self.admin)),
        ):
            refused = self.options(client, name, headers=headers)
            self.assertEqual(refused.status_code, 403, refused.data)
        self.assertEqual(self.options(self.session(self.admin), name).status_code, 200)
        # A member still adds a passkey to their own account.
        own = self.options(self.session(self.member), self.member_name)
        self.assertEqual(own.status_code, 200, own.data)

    # account security -------------------------------------------------------

    def test_tokens_change_no_account_security(self):
        headers = self.api_token(self.owner)
        client = self.anonymous()
        calls = [
            ("POST", "/api/next/profile/recovery/codes", {}),
            ("DELETE", "/api/next/profile/recovery/codes", None),
            ("PATCH", f"/api/next/profile/passkeys/{self.owner_credential}", {"credential_name": "x"}),
            ("DELETE", f"/api/next/profile/passkeys/{self.owner_credential}", None),
            ("DELETE", f"/api/next/auth/credentials/{self.owner_credential}", None),
            ("POST", "/api/next/profile/api-tokens", {"name": "more"}),
            ("DELETE", f"/api/next/profile/api-tokens/{uuid.uuid4()}", None),
        ]
        for method, path, body in calls:
            refused = client.open(path, method=method, json=body, headers=headers, base_url=ORIGIN)
            self.assertEqual(refused.status_code, 403, f"{method} {path}: {refused.data}")
        self.assertEqual(self.passkeys(self.owner), [self.owner_credential])

    def test_app_sign_in_is_completed_by_a_session_not_a_token(self):
        query = {
            "callback_scheme": "discvault",
            "code_challenge": b64(hashlib.sha256(b"v" * 64).digest()),
        }
        path = "/api/next/auth/mobile/start"
        for_token = self.anonymous().get(
            path, query_string=query, headers=self.api_token(self.owner), base_url=ORIGIN
        )
        self.assertEqual(for_token.status_code, 302, for_token.data)
        self.assertTrue(for_token.headers["Location"].startswith("/?mobile_flow="))
        for_session = self.session(self.owner).get(path, query_string=query, base_url=ORIGIN)
        self.assertTrue(for_session.headers["Location"].startswith("discvault://auth-callback?"))

    def test_a_session_still_manages_its_own_security(self):
        client = self.session(self.member)
        codes = self.post(client, "/api/next/profile/recovery/codes")
        self.assertEqual(codes.status_code, 200, codes.data)
        revoked = client.delete("/api/next/profile/recovery/codes", base_url=ORIGIN)
        self.assertEqual(revoked.status_code, 200, revoked.data)

    def test_only_an_owner_removes_an_owner_passkey(self):
        self.db.execute(
            "INSERT INTO passkey_credentials (id, user_id, public_key) VALUES (%s, %s, %s)",
            (b64(uuid.uuid4().bytes), self.owner, b"k"),
        )
        path = f"/api/next/auth/credentials/{self.owner_credential}"
        refused = self.session(self.admin).delete(path, base_url=ORIGIN)
        self.assertEqual(refused.status_code, 403, refused.data)
        allowed = self.session(self.owner).delete(path, base_url=ORIGIN)
        self.assertEqual(allowed.status_code, 200, allowed.data)


if __name__ == "__main__":
    unittest.main()

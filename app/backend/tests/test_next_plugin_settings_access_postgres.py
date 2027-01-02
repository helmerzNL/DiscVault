"""Plugin settings are instance-wide and belong to administrators.

Real roles from the migrations, real rows and the real plugin runtime. Point
`DATABASE_URL` at a database with every migration applied; without it these
skip. Outgoing requests are recorded, nothing leaves the machine.
"""

import importlib
from unittest.mock import patch

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, na, needs_database

try:
    from psycopg.types.json import Jsonb
    from app.backend import next_worker
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    next_worker = None

BUILT_IN_ROLES = ("media_editor", "media_fan", "media_viewer", "api_reader", "api_writer", "mcp_user")
#: Synthetic stored configuration per plugin.
CONFIGURED = {
    "plex": ({"baseUrl": "https://media.internal.test"}, {"token": "synthetic-plex"}),
    "jellyfin": ({"baseUrl": "https://media.internal.test"}, {"token": "synthetic-jellyfin"}),
    "trakt": ({"username": "me"}, {"clientId": "synthetic-client", "accessToken": "synthetic-trakt"}),
    "priceapi": ({}, {"apiKey": "synthetic-price"}),
}
OTHER_PLUGINS = ("omdb", "amazon", "import_letterboxd", "discvault_api", "discvault_mcp")
NEW_SETTINGS = {
    "plex": {"baseUrl": "https://other.example.com"},
    "jellyfin": {"baseUrl": "https://other.example.com"},
    "trakt": {"username": "somebody"},
    "priceapi": {"endpoint": "https://other.example.com/v2/jobs"},
}


class _Reply:
    status_code = 200
    ok = True
    content = b"<MediaContainer/>"
    text = "<MediaContainer/>"
    headers: dict = {}

    def raise_for_status(self):
        pass

    def json(self):
        return []


@needs_database
class PluginSettingsAccessTests(WizardCase):
    permissions_of = access.SyncAccessCase.permissions_of
    as_role = access.SyncAccessCase.as_role

    def setUp(self):
        super().setUp()
        self.member_id = self._make_user("member")
        self.sent = []
        self._record_outgoing()
        with self.as_role("owner", user_id=self.owner_id):
            registry = self.client.get("/api/next/plugins/registry")
        self.assertEqual(registry.status_code, 200)
        self._keep_plugin_state()
        for plugin_id, (settings, secrets) in CONFIGURED.items():
            resp = self.call("owner", "patch", f"/api/next/plugins/{plugin_id}/config",
                             json={"settings": settings, "secrets": secrets})
            self.assertEqual(resp.status_code, 200, resp.get_json())
            self.assertEqual(self.call("owner", "patch", f"/api/next/plugins/{plugin_id}",
                                       json={"enabled": True}).status_code, 200)

    # -- fixtures ---------------------------------------------------------

    def _record_outgoing(self):
        def get(url, **kwargs):
            self.sent.append((url, str(kwargs.get("headers") or {})))
            return _Reply()

        def public(url, resolver):
            self.sent.append((url, ""))
            raise ValueError("recorded, not sent")

        patches = [patch("requests.get", get)]
        # Patched below the public helpers: plugins hold their own reference to
        # those once loaded.
        for name in ("next_public_http", "app.backend.next_public_http"):
            patches.append(patch.object(importlib.import_module(name), "_prepare_target", public))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def rows(self, statement, *params):
        with self.db.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall() if cur.description else []

    def stored(self):
        """Everything a plugin administration call can change."""
        return (
            self.rows("SELECT id, enabled, order_index FROM plugins ORDER BY id"),
            self.rows("SELECT plugin_id, settings, secrets_ref FROM plugin_settings ORDER BY plugin_id"),
            self.rows("SELECT key, value FROM app_settings WHERE is_secret ORDER BY key"),
        )

    def _keep_plugin_state(self):
        """The database is shared with other modules: put it back afterwards."""
        from psycopg.types.json import Jsonb

        enabled = self.rows("SELECT id, enabled FROM plugins")
        metadata = self.rows("SELECT id, enabled FROM metadata_plugins")
        settings = self.rows("SELECT * FROM plugin_settings")
        secrets = {row["key"] for row in self.rows("SELECT key FROM app_settings WHERE is_secret")}

        def restore():
            self.rows("DELETE FROM plugin_settings")
            for row in settings:
                self.rows(
                    "INSERT INTO plugin_settings (plugin_id, settings, secrets_ref, updated_at, updated_by) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    row["plugin_id"], Jsonb(row["settings"]), Jsonb(row["secrets_ref"]),
                    row["updated_at"], row["updated_by"],
                )
            for row in self.rows("SELECT key FROM app_settings WHERE is_secret"):
                if row["key"] not in secrets:
                    self.rows("DELETE FROM app_settings WHERE key=%s", row["key"])
            for table, before in (("plugins", enabled), ("metadata_plugins", metadata)):
                for row in before:
                    self.rows(f"UPDATE {table} SET enabled=%s WHERE id=%s", row["enabled"], row["id"])

        self.addCleanup(restore)

    def call(self, role, method, path, *, token_keys=None, **kwargs):
        user_id = self.owner_id if role == "owner" else self.member_id
        token = None if token_keys is None else {"permissionKeys": list(token_keys)}
        with self.as_role(role, user_id=user_id, token=token):
            return getattr(self.client, method)(path, **kwargs)

    def administration_calls(self):
        for plugin_id in (*CONFIGURED, *OTHER_PLUGINS):
            base = f"/api/next/plugins/{plugin_id}"
            yield "patch", base, {"json": {"enabled": False}}
            yield "patch", base, {"json": {"orderIndex": 5}}
            yield "patch", f"{base}/config", {"json": {"settings": NEW_SETTINGS.get(plugin_id, {})}}
            yield "patch", f"{base}/config", {"json": {"secrets": {"token": "replaced", "apiKey": "replaced"}}}
            yield "get", f"{base}/config", {}
            yield "get", f"{base}/export", {}
        for plugin_id in CONFIGURED:
            base = f"/api/next/plugins/{plugin_id}"
            yield "get", f"{base}/health", {}
            yield "post", f"{base}/execute", {"json": {"entrypoint": "health_check"}}
            yield "post", f"{base}/jobs", {"json": {"entrypoint": "health_check"}}
        base = "/api/next/admin/price-providers/priceapi"
        yield "patch", f"{base}/enabled", {"json": {"enabled": False}}
        yield "patch", f"{base}/config", {"json": {"settings": NEW_SETTINGS["priceapi"]}}
        yield "patch", f"{base}/config", {"json": {"secrets": {"apiKey": "replaced"}}}
        yield "get", f"{base}/config", {}

    def assert_all_refused(self, role, **kwargs):
        before = self.stored()
        for method, path, body in self.administration_calls():
            with self.subTest(role=role, method=method, path=path, body=body):
                resp = self.call(role, method, path, **body, **kwargs)
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.stored(), before)
        self.assertEqual(self.sent, [])

    # -- tests ------------------------------------------------------------

    def test_built_in_roles(self):
        for role in BUILT_IN_ROLES:
            self.assert_all_refused(role)

    def test_scoped_tokens(self):
        for role in ("owner", "admin"):
            self.assert_all_refused(role, token_keys=("watchlist.manage", "api.read", "collection.view"))

    def test_management_rights_stay_with_administrators(self):
        member_rights = set().union(*(self.permissions_of(role) for role in BUILT_IN_ROLES))
        self.assertFalse(member_rights.intersection(na.PLUGIN_CONFIG_READ_PERMISSIONS))
        for plugin in self.rows("SELECT id, categories FROM plugins"):
            with self.subTest(plugin=plugin["id"]):
                self.assertFalse(member_rights.intersection(na.plugin_manage_permissions(plugin)))

    def test_administrators(self):
        for role in ("owner", "admin"):
            for plugin_id, (settings, secrets) in CONFIGURED.items():
                base = f"/api/next/plugins/{plugin_id}"
                with self.subTest(role=role, plugin=plugin_id):
                    for method, path, body in (
                        ("get", f"{base}/config", {}),
                        ("patch", f"{base}/config", {"json": {"settings": settings, "secrets": secrets}}),
                        ("patch", base, {"json": {"enabled": False}}),
                        ("patch", base, {"json": {"enabled": True}}),
                        ("get", f"{base}/health", {}),
                    ):
                        self.assertEqual(self.call(role, method, path, **body).status_code, 200, path)
            base = "/api/next/admin/price-providers/priceapi"
            with self.subTest(role=role, route=base):
                self.assertEqual(self.call(role, "get", f"{base}/config").status_code, 200)
                self.assertEqual(self.call(role, "patch", f"{base}/enabled", json={"enabled": True}).status_code, 200)
                self.assertEqual(self.call(role, "patch", f"{base}/config", json={"settings": {}}).status_code, 200)
        self.assertTrue(any(url.startswith("https://media.internal.test") for url, _ in self.sent))

    def assert_list_sync_refused(self, role, **kwargs):
        for plugin_id in ("plex", "jellyfin", "trakt"):
            for route in ("execute", "jobs"):
                with self.subTest(role=role, plugin=plugin_id, route=route):
                    self.sent.clear()
                    resp = self.call(role, "post", f"/api/next/plugins/{plugin_id}/{route}",
                                     json={"entrypoint": "sync_personal_lists"}, **kwargs)
                    self.assertEqual(resp.status_code, 403, resp.get_json())
                    self.assertNotIn("media.internal.test", resp.get_data(as_text=True))
                    self.assertEqual(self.sent, [])
        self.assertEqual(self.list_sync_jobs(), [])

    def list_sync_jobs(self):
        return self.rows("SELECT id FROM background_jobs WHERE payload->>'entrypoint'='sync_personal_lists'")

    def test_list_sync_needs_owner_or_admin(self):
        self.rows("DELETE FROM background_jobs WHERE payload->>'entrypoint'='sync_personal_lists'")
        for role in BUILT_IN_ROLES:
            self.assert_list_sync_refused(role)
        for role in ("owner", "admin"):
            self.assert_list_sync_refused(role, token_keys=("watchlist.manage",))
        for role in ("owner", "admin"):
            for plugin_id in ("plex", "jellyfin", "trakt"):
                with self.subTest(role=role, plugin=plugin_id):
                    base = f"/api/next/plugins/{plugin_id}"
                    body = {"entrypoint": "sync_personal_lists"}
                    resp = self.call(role, "post", f"{base}/execute", json=body)
                    self.assertIn(resp.status_code, (200, 422), resp.get_json())
                    queued = self.call(role, "post", f"{base}/jobs", json=body)
                    self.assertEqual(queued.status_code, 201, queued.get_json())
                    self.rows("DELETE FROM background_jobs WHERE id=%s", queued.get_json()["job"]["id"])

    def give_role(self, user_id, role):
        self.rows("DELETE FROM user_roles WHERE user_id=%s", user_id)
        self.rows("INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key=%s", user_id, role)

    def test_queued_list_sync_checks_the_current_role(self):
        payload = {
            "pluginId": "plex",
            "entrypoint": "sync_personal_lists",
            # The role stored with the job is not trusted.
            "requestedBy": {"id": self.member_id, "username": "member", "role": "owner"},
        }
        self.give_role(self.member_id, "media_viewer")
        self.sent.clear()
        with self.assertRaisesRegex(RuntimeError, "owner or administrator"):
            next_worker.process_plugin_execute(payload, "test-worker")
        self.assertEqual(self.sent, [])
        self.give_role(self.member_id, "admin")
        try:
            next_worker.process_plugin_execute(payload, "test-worker")
        except RuntimeError as exc:  # the recorded request is never answered
            self.assertNotIn("owner or administrator", str(exc))
        self.assertTrue(self.sent)

    def test_schedule_does_not_give_others_a_list_sync(self):
        before = self.rows("SELECT value FROM app_settings WHERE key='scheduled_jobs'")

        def restore():
            self.rows("DELETE FROM app_settings WHERE key='scheduled_jobs'")
            for row in before:
                self.rows("INSERT INTO app_settings (key, value) VALUES ('scheduled_jobs', %s)", Jsonb(row["value"]))

        self.addCleanup(restore)

        def put(role, section, **kwargs):
            with patch.object(self, "permissions_of", return_value={"digital_sources.sync"}):
                return self.call(role, "put", "/api/next/scheduled-jobs", json={"plex": section}, **kwargs)

        def stored():
            return self.rows("SELECT value FROM app_settings WHERE key='scheduled_jobs'")[0]["value"]["plex"]

        resp = self.call("owner", "put", "/api/next/scheduled-jobs",
                         json={"plex": {"enabled": False, "intervalHours": 24, "includeWatched": True}})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        owner_choice = stored()
        self.assertEqual(owner_choice["requestedBy"]["id"], self.owner_id)

        self.assertEqual(put("media_viewer", {"includeWatched": True}).status_code, 403)
        self.assertEqual(
            self.call("owner", "put", "/api/next/scheduled-jobs", token_keys=("digital_sources.sync",),
                      json={"plex": {"includeWatched": True}}).status_code,
            403,
        )
        self.assertEqual(stored(), owner_choice)
        resp = put("media_viewer", {"intervalHours": 12, "includeWatched": False,
                                    "requestedBy": {"id": self.member_id}})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(stored(), {**owner_choice, "intervalHours": 12})

    def test_member_keeps_price_check(self):
        self.sent.clear()
        resp = self.call("media_viewer", "post", "/api/next/plugins/priceapi/execute",
                         json={"entrypoint": "price_check", "payload": {"providerProductRef": "B000000000"}})
        self.assertIn(resp.status_code, (200, 422), resp.get_json())
        self.assertTrue(self.sent)
        for url, _ in self.sent:
            self.assertTrue(url.startswith("https://api.priceapi.com/"), url)
        self.assertEqual(self.call("media_viewer", "get", "/api/next/price-providers").status_code, 200)

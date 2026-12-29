"""Where a restore may write, and who may create or fetch account sections."""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_app as na
from app.backend import next_backup as nb
from app.backend.next_views_shared_js import PLUGIN_HTTP_NOTE_JS
from app.backend.tests.test_next_plugin_authorization import _auth_patches, _FakeConnection


def media_row(key, **extra):
    return {"storage_backend": "local", "storage_key": key, **extra}


class RestorePathTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.base / "data"
        (self.data / "plugins").mkdir(parents=True)

    def restore(self, keys):
        archive = self.base / "a.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for key in keys:
                cleaned = nb.clean_storage_key(key)
                if cleaned:
                    zf.writestr(f"media/{cleaned}", b"content")
        return nb.restore_media_files(archive, self.data, {"media_assets": [media_row(k) for k in keys]})

    def test_media_folders_are_restored_including_the_classic_layout(self):
        keys = [
            "media/posters/original/ab/cd/x.jpg",
            "media/movievault_posters/large/ab/cd/x.webp",
            "posters/x.jpg",
            "posters/_variants/backdrop/x.jpg",
            "profiles/x.jpg",
            "avatars/x.png",
        ]
        self.assertEqual(self.restore(keys)["restored"], len(keys))
        for key in keys:
            self.assertEqual((self.data / key).read_bytes(), b"content")

    def test_everything_else_is_skipped(self):
        keys = [
            "plugins/x/plugin.py",
            "backups/x.zip",
            "discvault.db",
            "media",
            "Media/x.jpg",
            "media/../plugins/x/plugin.py",
            "media\\..\\plugins\\x.py",
            str(self.data / "plugins" / "x.py"),
        ]
        self.assertEqual(self.restore(keys)["restored"], 0)
        self.assertEqual([p for p in self.data.rglob("*") if p.is_file()], [])

    def test_symlinks_out_of_a_media_folder_are_not_followed(self):
        (self.data / "media").mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        (self.data / "media" / "plug").symlink_to(self.data / "plugins")
        (self.data / "media" / "out").symlink_to(outside)
        (self.data / "posters").symlink_to(self.data / "plugins")
        (self.data / "media" / "file.jpg").symlink_to(outside / "file.jpg")
        keys = ["media/plug/x.py", "media/out/x.py", "media/file.jpg"]
        self.assertEqual(self.restore(keys)["restored"], 0)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list((self.data / "plugins").iterdir()), [])
        # A media folder that is itself a link stays inside what it points at.
        self.assertIsNone(nb.media_storage_path(self.data, "posters/../x.py"))

    def test_rows_with_other_keys_are_not_restored(self):
        for key in ("plugins/x.py", "backups/x.zip", "/media/x.jpg", "media\\x.jpg", "remote/../x"):
            self.assertIsNone(nb.restorable_media_row(self.data, media_row(key)), key)
        for key in ("media/x.jpg", "posters/x.jpg", "remote/poster/abc"):
            self.assertIsNotNone(nb.restorable_media_row(self.data, media_row(key)), key)
        row = nb.restorable_media_row(self.data, media_row("media/x.jpg", sha256="../../x"))
        self.assertIsNone(row["sha256"])

    def test_export_leaves_other_files_out(self):
        (self.data / "plugins" / "secret").write_bytes(b"s")
        archive = self.base / "out.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            summary = nb.add_media_files(zf, media_rows=[media_row("plugins/secret")], data_dir=self.data)
        self.assertEqual(summary["included"], 0)


class AccountSectionAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.client = na.app.test_client()
        self.backups = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, DISCVAULT_NEXT_BACKUP_DIR=str(self.backups)))
        for name, member in (("accounts.zip", "data/users.json"), ("plain.zip", "data/movies.json")):
            with zipfile.ZipFile(self.backups / name, "w") as zf:
                zf.writestr(member, "[]")

    @contextlib.contextmanager
    def actor(self, role, permissions, token=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(na, "connect", side_effect=lambda: _FakeConnection()))
            for ctx in _auth_patches(role, permissions, api_token_permissions=token):
                stack.enter_context(ctx)
            yield stack.enter_context(patch.object(na, "export_functional_backup", side_effect=RuntimeError("reached")))

    def statuses(self):
        return (
            self.client.post("/api/next/backup/create", json={"scopes": "user_accounts"}).status_code,
            self.client.get("/api/next/backup/export?scopes=user_accounts").status_code,
            self.client.get("/api/next/backup/download/accounts.zip").status_code,
        )

    def test_export_permission_alone_is_not_enough_for_account_sections(self):
        with self.actor("member", {"collection.export_functional"}) as export:
            self.assertEqual(self.statuses(), (403, 403, 403))
            export.assert_not_called()
            self.assertEqual(self.client.get("/api/next/backup/download/plain.zip").status_code, 200)

    def test_api_tokens_are_refused_for_account_sections(self):
        permissions = {"collection.export_functional", "admin.backup"}
        # An empty list is the unscoped token from before scopes existed.
        for token in (set(), {"*"}):
            with self.subTest(token=token), self.actor("owner", permissions, token) as export:
                self.assertEqual(self.statuses(), (403, 403, 403))
                export.assert_not_called()

    def test_backup_administrator_session_keeps_access(self):
        with self.actor("admin", {"admin.backup"}) as export:
            self.assertEqual(self.client.get("/api/next/backup/download/accounts.zip").status_code, 200)
            self.client.post("/api/next/backup/create", json={"scopes": "user_accounts"})
            export.assert_called_once()

    def test_collection_export_still_works_without_account_sections(self):
        with self.actor("member", {"collection.export_functional"}) as export:
            self.client.post("/api/next/backup/create", json={})
            export.assert_called_once()


@unittest.skipUnless(shutil.which("node"), "requires node")
class PlainHttpNoteTests(unittest.TestCase):
    def test_hosts_are_classified(self):
        cases = {
            "http://media.example.org:32400": "public",
            "http://203.0.113.7": "public",
            "http://[2001:db8::1]:8096": "public",
            "http://192.168.1.10:8096": "private",
            "http://172.20.0.2": "private",
            "http://10.1.2.3": "private",
            "http://[fd00::1]": "private",
            "http://plex:32400": "private",
            "http://nas.local": "private",
            "http://localhost:8096": "loopback",
            "http://127.0.0.1": "loopback",
            "https://media.example.org": "",
            "not a url": "",
        }
        script = PLUGIN_HTTP_NOTE_JS + (
            f"\nconsole.log(JSON.stringify({json.dumps(list(cases))}.map(pluginHttpHostKind)));"
        )
        output = subprocess.check_output(["node", "-e", script], text=True)
        self.assertEqual(dict(zip(cases, json.loads(output))), cases)


class MediaFolderLinkTests(unittest.TestCase):
    def test_a_media_folder_linked_outside_the_media_folders_is_refused(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (data / "plugins").mkdir()
        (data / "media").mkdir()
        (data / "posters").symlink_to(data / "plugins", target_is_directory=True)
        self.assertIsNone(nb.media_storage_path(data, "posters/plex/plugin.py"))
        (data / "posters").unlink()
        (data / "posters").symlink_to(data / "media", target_is_directory=True)
        self.assertEqual(nb.media_storage_path(data, "posters/a.jpg"), (data / "media" / "a.jpg").resolve())


class RestoreAccountSectionsGateTests(unittest.TestCase):
    def _actor(self, role):
        return {"id": "1", "username": "u", "role": role, "permissions": ["admin.backup"]}

    def test_only_the_owner_may_restore_accounts(self):
        for role, allowed in (("owner", True), ("admin", False)):
            with self.subTest(role=role), patch.object(
                na, "require_backup_account_sections_actor", return_value=self._actor(role)
            ):
                if allowed:
                    self.assertEqual(na.require_restore_account_sections_actor(None)["role"], role)
                else:
                    with self.assertRaises(na.NextApiError):
                        na.require_restore_account_sections_actor(None)

    def test_privileged_job_types_cannot_be_queued_by_a_client(self):
        self.assertNotIn(na.BACKUP_RESTORE_JOB_TYPE, na.CLIENT_QUEUEABLE_JOB_TYPES)
        self.assertNotIn(na.PLUGIN_EXECUTION_JOB_TYPE, na.CLIENT_QUEUEABLE_JOB_TYPES)


if __name__ == "__main__":
    unittest.main()

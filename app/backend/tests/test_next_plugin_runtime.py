import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

sys.modules.setdefault(
    "requests",
    types.SimpleNamespace(
        get=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("requests is stubbed in tests")),
        HTTPError=Exception,
    ),
)
sys.modules.setdefault("bs4", types.SimpleNamespace(BeautifulSoup=lambda *_args, **_kwargs: None))
psycopg_module = types.ModuleType("psycopg")
psycopg_rows_module = types.ModuleType("psycopg.rows")
psycopg_rows_module.dict_row = object()
psycopg_types_module = types.ModuleType("psycopg.types")
psycopg_types_json_module = types.ModuleType("psycopg.types.json")
psycopg_types_json_module.Jsonb = lambda value: value
sys.modules.setdefault("psycopg", psycopg_module)
sys.modules.setdefault("psycopg.rows", psycopg_rows_module)
sys.modules.setdefault("psycopg.types", psycopg_types_module)
sys.modules.setdefault("psycopg.types.json", psycopg_types_json_module)

from app.backend.next_plugin_runtime import DEFAULT_PLUGIN_DIR
from app.backend.next_plugin_runtime import WITHDRAWN_PLUGIN_IDS
from app.backend.next_plugin_runtime import remove_withdrawn_plugin_dirs
from app.backend.next_plugin_runtime import PLUGIN_INITIALIZED_MARKER
from app.backend.next_plugin_runtime import discover_plugins
from app.backend.next_plugin_runtime import plugin_install_dir
from app.backend.next_plugin_runtime import plugin_paths
from app.backend.next_plugin_runtime import plugin_registry_row
from app.backend.next_plugin_runtime import run_plugin_entrypoint
from app.backend.next_plugin_runtime import seed_default_plugins_if_needed
from app.backend.next_plugin_runtime import reconcile_plugin_replacements
from app.backend.next_plugin_runtime import required_secrets_configured
from app.backend import next_worker
from app.backend.next_worker import apply_collection_import_review
from app.backend.next_worker import import_release_date
from app.backend.next_worker import import_year
from app.backend.next_plugins._collection_import_base import CollectionImportPlugin
from app.backend.next_plugins._collection_import_base import parse_release_date
from app.backend.next_plugins.jellyfin import plugin as jellyfin_plugin
from app.backend.next_plugins.plex import plugin as plex_plugin
from app.backend.next_plugins.trakt import plugin as trakt_plugin
from app.backend.next_plugin_runtime import (
    _plugin_is_active,
    unconfigured_integration_plugins,
)
from app.backend.next_plugin_runtime import _parse_plugin_version
from app.backend.next_plugin_runtime import install_bundled_plugin_update
from app.backend.next_plugin_runtime import installed_plugin_version
from app.backend.next_plugin_runtime import plugin_auto_update_enabled
from app.backend.next_plugin_runtime import plugin_backup_version
from app.backend.next_plugin_runtime import plugin_config_payload
from app.backend.next_plugin_runtime import plugin_has_backup
from app.backend.next_plugin_runtime import plugin_setting_defaults
from app.backend.next_plugin_runtime import resolve_plugin_settings
from app.backend.next_plugin_runtime import plugin_update_state
from app.backend.next_plugin_runtime import rollback_plugin_update
from app.backend.next_plugin_runtime import set_plugin_auto_update_enabled
from app.backend.next_plugin_runtime import upgrade_seeded_default_plugins
from app.backend.next_plugin_runtime import validate_plugin_settings
from app.backend.next_plugin_runtime import write_plugin_auto_update_marker


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload if payload is not None else {}
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code < 400:
            return
        error = FakeHTTPError(f"{self.status_code} error")
        error.response = self
        raise error


class FakeHTTPError(Exception):
    pass


class NextPluginRuntimeTests(unittest.TestCase):
    def test_plugin_defaults_are_typed_and_explicit_values_win(self):
        schema = {
            "settings": [
                {"name": "origin", "type": "url", "required": True, "default": "https://default.example"},
                {"name": "hours", "type": "number", "default": 6, "minimum": 1, "maximum": 24},
                {"name": "fallback", "type": "boolean", "default": False},
            ]
        }

        self.assertEqual(
            plugin_setting_defaults(schema),
            {
                "origin": "https://default.example",
                "hours": 6,
                "fallback": False,
            },
        )
        self.assertEqual(
            resolve_plugin_settings(
                schema,
                {
                    "origin": "https://custom.example",
                    "hours": None,
                    "fallback": True,
                },
            ),
            {
                "origin": "https://custom.example",
                "hours": None,
                "fallback": True,
            },
        )

    def test_plugin_config_payload_resolves_required_defaults(self):
        schema = {
            "settings": [
                {
                    "name": "origin",
                    "type": "url",
                    "required": True,
                    "default": "https://movies2.vaultstack.eu",
                }
            ]
        }

        config = plugin_config_payload(schema, {}, {})

        self.assertTrue(config["settingsConfigured"])
        self.assertEqual(config["settings"]["origin"], "https://movies2.vaultstack.eu")

    def test_plugin_setting_validation_rejects_wrong_types_and_ranges(self):
        schema = {
            "settings": [
                {"name": "origin", "type": "url", "required": True},
                {"name": "hours", "type": "number", "minimum": 1, "maximum": 24},
                {"name": "fallback", "type": "boolean"},
            ]
        }

        with self.assertRaisesRegex(ValueError, "origin is required"):
            validate_plugin_settings(schema, {})
        with self.assertRaisesRegex(ValueError, "hours must be at most 24"):
            validate_plugin_settings(
                schema,
                {"origin": "https://example.test", "hours": 25},
            )
        with self.assertRaisesRegex(ValueError, "fallback must be a boolean"):
            validate_plugin_settings(
                schema,
                {"origin": "https://example.test", "fallback": "false"},
            )

    def test_plugin_import_job_fails_when_persistence_writes_no_rows(self):
        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(next_worker, "connect", return_value=FakeConnection()),
            patch.object(next_worker, "plugin_execution_context_from_db", return_value={}),
            patch.object(
                next_worker,
                "run_plugin_entrypoint",
                return_value={"status": "ok", "result": {"status": "completed", "items": [{"title": "RoboCop"}]}},
            ),
            patch.object(
                next_worker,
                "persist_collection_import",
                return_value={
                    "failed": True,
                    "error": "Import source returned 1 item(s), but none could be written.",
                    "items": 1,
                    "imported": 0,
                    "errors": [{"index": 1, "title": "RoboCop", "error": "database error"}],
                },
            ),
        ):
            with self.assertRaises(next_worker.JobFailure) as raised:
                next_worker.process_plugin_execute(
                    {"pluginId": "import_clz_movies", "entrypoint": "import_source", "payload": {}},
                    "worker-1",
                )

        self.assertEqual(str(raised.exception), "Import source returned 1 item(s), but none could be written.")
        self.assertTrue(raised.exception.result["persistence"]["failed"])
        self.assertEqual(raised.exception.result["persistence"]["imported"], 0)

    def test_collection_import_year_only_release_date_is_not_emitted_as_date(self):
        plugin = CollectionImportPlugin(
            {
                "id": "import_test",
                "name": "Import Test",
                "defaultPath": "",
                "sourceKind": "test_csv",
                "aliases": {},
            }
        )
        item = plugin.normalize_row(
            {"Title": "RoboCop", "Release Date": "1987"},
            Path("movies.csv"),
            1,
        )

        self.assertEqual(item["year"], "1987")
        self.assertNotIn("releaseDate", item)

    def test_collection_import_keeps_full_release_dates(self):
        plugin = CollectionImportPlugin(
            {
                "id": "import_test",
                "name": "Import Test",
                "defaultPath": "",
                "sourceKind": "test_csv",
                "aliases": {},
            }
        )
        item = plugin.normalize_row(
            {"Title": "RoboCop", "Release Date": "17-07-1987"},
            Path("movies.csv"),
            1,
        )

        self.assertEqual(item["year"], "1987")
        self.assertEqual(item["releaseDate"], "1987-07-17")

    def test_collection_import_explicit_box_set_columns_create_proposal(self):
        plugin = CollectionImportPlugin(
            {
                "id": "import_test",
                "name": "Import Test",
                "defaultPath": "",
                "sourceKind": "test_csv",
                "aliases": {},
            }
        )
        item = plugin.normalize_row(
            {
                "Barcode": "883929704736",
                "Title": "The Lord of the Rings: The Motion Picture Trilogy",
                "Year": "2020",
                "Format": "4K UHD",
                "IsBoxSet": "Yes",
                "BoxSetMembers": "The Fellowship of the Ring|The Two Towers|The Return of the King",
                "Region": "US",
                "Verified": "Yes",
            },
            Path("top50_4kuhd_box-sets.csv"),
            1,
        )

        self.assertEqual(item["itemType"], "box_set")
        self.assertTrue(item["isBoxSet"])
        self.assertEqual(item["country"], "US")
        self.assertTrue(item["verified"])
        self.assertEqual(len(item["boxSetMembers"]), 3)
        self.assertEqual(item["boxSetMembers"][0]["format"], "4K UHD")
        self.assertEqual(item["boxSetProposal"]["memberCount"], 3)
        self.assertTrue(item["boxSetProposal"]["boxSetEvidence"]["membersAreExplicit"])
        self.assertEqual(item["containers"][0]["containerType"], "box_set")

    def test_import_worker_release_date_normalization_is_defensive(self):
        self.assertEqual(import_year("Released in 1998"), "1998")
        self.assertIsNone(import_release_date("1998"))
        self.assertIsNone(import_release_date("not a date"))
        self.assertEqual(import_release_date("1998/07/24"), "1998-07-24")
        self.assertEqual(parse_release_date("24-07-1998"), "1998-07-24")

    def test_import_metadata_box_set_proposals_accepts_confirmed_barcode_members(self):
        metadata = {
            "query": {"barcode": "883929704729"},
            "results": [
                {
                    "pluginId": "movievault_26",
                    "boxSetProposal": {
                        "title": "Example Trilogy",
                        "barcode": "883929704729",
                        "provider": "movievault_26",
                        "members": [
                            {"title": "Example One", "year": "2001", "format": "Blu-ray"},
                            {"title": "Example Two", "year": "2002", "format": "Blu-ray"},
                        ],
                        "boxSetEvidence": {
                            "barcodeMatch": True,
                            "membersAreExplicit": True,
                            "memberConfidence": "confirmed",
                            "memberSource": "MovieVault",
                        },
                    },
                }
            ],
        }

        proposals = next_worker.import_metadata_box_set_proposals(metadata)

        self.assertEqual(len(proposals), 1)
        self.assertTrue(next_worker.import_box_set_auto_importable(proposals[0]))
        self.assertEqual(next_worker.import_box_set_member_list(proposals[0])[0]["title"], "Example One")

    def test_import_metadata_box_set_proposals_rejects_candidate_only_sets(self):
        metadata = {
            "query": {"barcode": "883929704729"},
            "results": [
                {
                    "pluginId": "bluray_com",
                    "boxSetProposal": {
                        "title": "Maybe A Set",
                        "barcode": "883929704729",
                        "provider": "bluray_com",
                        "members": [
                            {"title": "Candidate One"},
                            {"title": "Candidate Two"},
                        ],
                        "boxSetEvidence": {
                            "barcodeMatch": True,
                            "membersAreExplicit": False,
                            "memberConfidence": "candidate",
                            "memberSource": "metadata_candidates",
                            "detectedWithoutMembers": True,
                        },
                    },
                }
            ],
        }

        proposals = next_worker.import_metadata_box_set_proposals(metadata)

        self.assertEqual(len(proposals), 1)
        self.assertFalse(next_worker.import_box_set_auto_importable(proposals[0]))

    def test_import_box_set_member_item_does_not_reuse_parent_barcode(self):
        member_item = next_worker.import_box_set_member_item(
            {"title": "Parent Set", "barcode": "883929704729", "format": "Blu-ray"},
            {"barcode": "883929704729", "provider": "movievault_26"},
            {"title": "Member Movie", "year": "1999"},
            1,
        )

        self.assertEqual(member_item["title"], "Member Movie")
        self.assertNotIn("barcode", member_item)
        self.assertEqual(member_item["format"], "Blu-ray")

    def test_import_review_applies_selected_metadata_match(self):
        result = {
            "items": [
                {"title": "A Minecraft Movie 4K Blu-ray (SteelBook) (France)", "year": "2025"},
                {"title": "Skip Me", "year": "2024"},
            ],
            "counts": {"movies": 2},
        }
        reviewed = apply_collection_import_review(
            result,
            {
                "decisions": [
                    {
                        "index": 1,
                        "action": "create",
                        "metadataMatch": {
                            "provider": "tmdb",
                            "sourceLabel": "TMDb",
                            "title": "A Minecraft Movie",
                            "year": "2025",
                            "posterUrl": "https://image.example/poster.jpg",
                            "identifiers": {"tmdb": "950387"},
                        },
                        "manualOverride": {"year": "2025", "imdbId": "tt3566834"},
                    },
                    {"index": 2, "action": "skip"},
                ]
            },
        )

        self.assertEqual(len(reviewed["items"]), 1)
        self.assertEqual(reviewed["items"][0]["title"], "A Minecraft Movie")
        self.assertEqual(reviewed["items"][0]["tmdbId"], "950387")
        self.assertEqual(reviewed["items"][0]["imdbId"], "tt3566834")
        self.assertEqual(reviewed["items"][0]["posterUrl"], "https://image.example/poster.jpg")
        self.assertEqual(reviewed["counts"]["reviewSkipped"], 1)
        self.assertEqual(reviewed["counts"]["reviewMatched"], 1)

    def test_import_review_applies_box_set_proposal(self):
        result = {
            "items": [
                {
                    "title": "Back to the Future Trilogy",
                    "barcode": "5050582369601",
                    "format": "DVD",
                }
            ],
            "counts": {"movies": 1},
        }
        proposal = {
            "provider": "movievault_26",
            "title": "Back to the Future Trilogy",
            "barcode": "5050582369601",
            "format": "DVD",
            "members": [
                {"title": "Back to the Future", "year": "1985", "format": "DVD"},
                {"title": "Back to the Future Part II", "year": "1989", "format": "DVD"},
                {"title": "Back to the Future Part III", "year": "1990", "format": "DVD"},
            ],
            "boxSetEvidence": {
                "barcodeMatch": True,
                "entityType": "box_set",
                "memberConfidence": "identified",
                "membersAreExplicit": True,
                "detectedWithoutMembers": False,
            },
        }

        reviewed = apply_collection_import_review(
            result,
            {"decisions": [{"index": 1, "action": "create", "boxSetProposal": proposal}]},
        )

        item = reviewed["items"][0]
        self.assertEqual(item["itemType"], "box_set")
        self.assertEqual(item["entityType"], "box_set")
        self.assertEqual(item["boxSetTitle"], "Back to the Future Trilogy")
        self.assertEqual(item["boxSetMembers"][1]["title"], "Back to the Future Part II")
        self.assertEqual(item["boxSetMembers"][1]["format"], "DVD")
        self.assertEqual(item["containers"][0]["containerType"], "box_set")
        self.assertEqual(item["containers"][0]["memberCount"], 3)
        self.assertEqual(reviewed["counts"]["reviewMatched"], 1)

    def test_import_metadata_box_set_proposals_tolerates_missing_barcode_fields(self):
        metadata_result = {
            "query": {"barcode": "883929704736"},
            "results": [
                {
                    "pluginId": "movievault_26",
                    "boxSetProposal": {
                        "title": "The Lord of the Rings: The Motion Picture Trilogy",
                        "members": [
                            {"title": "The Fellowship of the Ring"},
                            {"title": "The Two Towers"},
                            {"title": "The Return of the King"},
                        ],
                        "boxSetEvidence": {
                            "barcodeMatch": True,
                            "membersAreExplicit": True,
                            "memberConfidence": "identified",
                        },
                    },
                }
            ],
        }

        proposals = next_worker.import_metadata_box_set_proposals(metadata_result)

        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["provider"], "movievault_26")
        self.assertEqual(len(proposals[0]["members"]), 3)

    def test_legacy_import_plugin_is_not_bundled(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        self.assertNotIn("discvault_legacy_import", plugins)
        self.assertNotIn("movievault", plugins)

    def test_local_bluray_provider_is_retired_but_importer_remains_bundled(self):
        self.assertFalse((DEFAULT_PLUGIN_DIR / "bluray_com" / "manifest.json").exists())
        self.assertTrue((DEFAULT_PLUGIN_DIR / "import_bluray_com" / "manifest.json").exists())

    def test_plugin_install_dir_defaults_to_data_plugins(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": data_dir,
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                },
            ):
                self.assertEqual(plugin_install_dir(), Path(data_dir) / "plugins")

    def test_data_plugins_override_bundled_plugin_ids(self):
        with tempfile.TemporaryDirectory() as data_dir:
            plugin_dir = Path(data_dir) / "plugins" / "tmdb"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "manifest.json").write_text(
                """
                {
                  "id": "tmdb",
                  "name": "TMDb Data Override",
                  "version": "9.9.9",
                  "manifestVersion": 1,
                  "discVaultPluginApi": "next-1",
                  "categories": ["metadata_source"],
                  "capabilities": ["search_title"],
                  "settingsSchemaVersion": 1,
                  "settingsSchema": {"settings": [], "secrets": []}
                }
                """,
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": data_dir,
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                },
            ):
                discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        self.assertEqual(plugins["tmdb"].manifest["name"], "TMDb Data Override")
        self.assertEqual(plugins["tmdb"].manifest["version"], "9.9.9")
        self.assertEqual(plugins["tmdb"].path, plugin_dir.resolve())

    def test_seed_default_plugins_copies_bundled_into_install_dir(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": data_dir,
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                    "DISCVAULT_BUNDLED_PLUGIN_DIR": "",
                },
            ):
                result = seed_default_plugins_if_needed()
                install_dir = Path(data_dir) / "plugins"

                self.assertTrue(result["initialized"])
                self.assertTrue((install_dir / PLUGIN_INITIALIZED_MARKER).exists())
                # A known bundled default now lives in the writable install dir.
                self.assertTrue((install_dir / "tmdb" / "manifest.json").exists())
                self.assertIn("tmdb", result["seeded"])

    def test_plugin_paths_uses_install_dir_only_after_seeding(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": data_dir,
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                    "DISCVAULT_BUNDLED_PLUGIN_DIR": "",
                },
            ):
                paths = plugin_paths()

                install_dir = (Path(data_dir) / "plugins").resolve()
                self.assertIn(install_dir, paths)
                # Bundled dir is no longer a read path once seeding succeeded, so
                # a deleted default cannot reappear from the read-only image.
                self.assertNotIn(DEFAULT_PLUGIN_DIR.resolve(), paths)

    def test_deleted_default_plugin_is_not_reseeded(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": data_dir,
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                    "DISCVAULT_BUNDLED_PLUGIN_DIR": "",
                },
            ):
                seed_default_plugins_if_needed()
                install_dir = Path(data_dir) / "plugins"
                tmdb_dir = install_dir / "tmdb"
                self.assertTrue(tmdb_dir.exists())

                # Simulate deleting a bundled default plugin.
                shutil.rmtree(tmdb_dir)

                # A second discovery must not bring it back (marker gates reseed).
                second = seed_default_plugins_if_needed()
                self.assertTrue(second["initialized"])
                self.assertFalse(tmdb_dir.exists())

                plugins = {plugin.plugin_id for plugin in discover_plugins()["plugins"]}
                self.assertNotIn("tmdb", plugins)
                # Other defaults remain available.
                self.assertIn("movievault_v2", plugins)

    def test_plugin_paths_falls_back_to_bundled_when_data_dir_unavailable(self):
        with tempfile.TemporaryDirectory() as data_dir:
            # Point the install dir under a non-existent data root so seeding is
            # skipped (mimics a read-only/absent data directory).
            missing_root = Path(data_dir) / "does" / "not" / "exist"
            with patch.dict(
                os.environ,
                {
                    "DISCVAULT_DATA_DIR": str(missing_root),
                    "DISCVAULT_PLUGIN_INSTALL_DIR": "",
                    "DISCVAULT_PLUGIN_PATHS": "",
                    "DISCVAULT_BUNDLED_PLUGIN_DIR": "",
                },
            ):
                seed = seed_default_plugins_if_needed()
                self.assertFalse(seed["initialized"])

                paths = plugin_paths()
                self.assertIn(DEFAULT_PLUGIN_DIR.resolve(), paths)
                # Bundled defaults stay discoverable in fallback mode.
                plugins = {plugin.plugin_id for plugin in discover_plugins()["plugins"]}
                self.assertIn("tmdb", plugins)

    def test_known_collection_import_plugins_are_discoverable(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        for plugin_id in ("import_mymovies_dk", "import_letterboxd", "import_bluray_com", "import_clz_movies"):
            with self.subTest(plugin_id=plugin_id):
                plugin = plugins[plugin_id]
                self.assertIn("import_source", plugin.manifest["categories"])
                self.assertIn("inspect_source", plugin.runtime["entrypoints"])
                self.assertIn("plan_import", plugin.runtime["entrypoints"])
                self.assertIn("import_source", plugin.runtime["entrypoints"])

    def test_personal_list_source_plugins_are_discoverable(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        for plugin_id in ("trakt", "plex", "jellyfin"):
            with self.subTest(plugin_id=plugin_id):
                plugin = plugins[plugin_id]
                self.assertIn("personal_list_source", plugin.manifest["categories"])
                self.assertIn("sync_personal_lists", plugin.runtime["entrypoints"])

    def test_tmdb_exposes_person_awards_capability_and_entrypoint(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        plugin = plugins["tmdb"]
        self.assertIn("person_awards", plugin.manifest["capabilities"])
        self.assertIn("person_awards", plugin.runtime["entrypoints"])
        self.assertIn("person_details", plugin.runtime["entrypoints"])

    def test_movievault_does_not_expose_person_details(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        plugin = plugins["movievault_v2"]
        self.assertIn("metadata_source", plugin.manifest["categories"])
        self.assertNotIn("person_details", plugin.manifest["capabilities"])
        self.assertNotIn("person_details", plugin.runtime["entrypoints"])

    def test_movievault_26_is_no_longer_bundled(self):
        """The plugin is removed, not merely disabled.

        A disabled bundled plugin is one admin click away from running again,
        which is not what "removed and uninstalled" means. Nothing may ship it
        back under either id - `movievault_26` or the v25 `movievault` it
        replaced - and migration 080 deletes the matching rows so an existing
        install does not keep a registry entry for something that cannot load.
        """
        plugins = {plugin.plugin_id for plugin in discover_plugins()["plugins"]}

        self.assertNotIn("movievault_26", plugins)
        self.assertNotIn("movievault", plugins)

    def test_movievault_v2_ships_as_the_highest_priority_metadata_source(self):
        """v2 is the source a fresh install reaches first.

        metadata_source_plugins() sorts by (order_index, lower(name)), lowest
        first, so "highest priority" is the smallest orderIndex of every bundled
        metadata_source - strictly smaller, because a tie is broken by name and
        would silently hand the win to whichever plugin sorts earlier.
        """
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        v2 = plugins["movievault_v2"].manifest
        self.assertIs(v2["defaultEnabled"], True)

        others = [
            plugin.manifest
            for plugin in discovery["plugins"]
            if plugin.plugin_id != "movievault_v2"
            and "metadata_source" in (plugin.manifest.get("categories") or [])
        ]
        self.assertTrue(others, "no other bundled metadata sources to rank against")
        for manifest in others:
            with self.subTest(plugin_id=manifest["id"]):
                self.assertLess(v2["orderIndex"], manifest["orderIndex"])

    def _registry_row(self, plugin_id):
        return {
            "id": plugin_id,
            "name": "Test Plugin",
            "version": "1.0.0",
            "enabled": True,
            "installed": True,
            "categories": [],
            "capabilities": [],
            "settings_schema": {},
            "settings": {},
            "secrets_ref": None,
            "order_index": 1,
            "manifest": {},
        }

    def test_movievault_v2_registry_row_reports_the_live_bucket_fallback_flag(self):
        # bucketFallback has no settings-schema control of its own (it's enforced,
        # see ENFORCED_PLUGIN_SETTINGS) - App Admin has nothing to render it from
        # unless the registry row states it directly.
        result = plugin_registry_row(self._registry_row("movievault_v2"))
        self.assertIn("bucketFallbackEnforced", result)
        self.assertIs(result["bucketFallbackEnforced"], True)

    def test_other_plugins_do_not_get_the_bucket_fallback_field(self):
        result = plugin_registry_row(self._registry_row("tmdb"))
        self.assertNotIn("bucketFallbackEnforced", result)

    def test_upcitemdb_is_tagged_as_bootstrap_metadata_source(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}

        plugin = plugins["upcitemdb"]
        self.assertIn("metadata_source", plugin.manifest["categories"])
        self.assertIn("metadata_bootstrap", plugin.manifest["categories"])
        self.assertIn("bootstrap_lookup", plugin.manifest["capabilities"])
        self.assertEqual(plugin.manifest["bootstrap"]["onlyWhen"], "public_barcode_lookup")
        self.assertEqual(plugin.manifest["bootstrap"]["role"], "barcode_title_hint")

    def test_plex_personal_lists_maps_viewed_at_history(self):
        def fake_get(url, headers=None, params=None, timeout=None):
            self.assertEqual(headers, {"X-Plex-Token": "plex-token"})
            self.assertNotIn("X-Plex-Token", params or {})
            if url.endswith("/status/sessions/history/all"):
                return FakeResponse(
                    text="""
                    <MediaContainer>
                      <Video ratingKey="42" title="Back to the Future" year="1985" viewedAt="1772337600">
                        <Guid id="imdb://tt0088763" />
                        <Guid id="tmdb://105" />
                      </Video>
                      <Video ratingKey="43" type="episode" title="Pilot" viewedAt="1772337600"/>
                    </MediaContainer>
                    """
                )
            if url.endswith("/identity"):
                return FakeResponse(text='<MediaContainer machineIdentifier="plex-machine" friendlyName="Plex Home" />')
            if url.endswith("/accounts"):
                return FakeResponse(text="<MediaContainer />")
            raise AssertionError(url)

        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.object(plex_plugin, "requests", fake_requests):
            result = plex_plugin.sync_personal_lists(
                {},
                {"settings": {"baseUrl": "https://plex.local"}, "secrets": {"token": "plex-token"}},
            )

        watched = result["personalLists"]["watched"]
        self.assertEqual(result["counts"]["watched"], 1)
        self.assertEqual(watched[0]["watchedAt"], "2026-03-01T04:00:00+00:00")
        self.assertEqual(watched[0]["imdbId"], "tt0088763")

    def test_plex_history_is_one_accounts_only(self):
        history = (
            '<MediaContainer><Video ratingKey="1" title="Mine" viewedAt="1772337600" accountID="1"/>'
            '<Video ratingKey="2" title="Theirs" viewedAt="1772337600" accountID="7"/></MediaContainer>'
        )
        context = {"settings": {"baseUrl": "https://plex.local"}, "secrets": {"token": "test"}}
        for account, expected in (("", "Mine"), ("7", "Theirs")):
            with self.subTest(account=account), patch.object(
                plex_plugin, "_request_xml", side_effect=lambda url, *a, **k: ET.fromstring(history)
            ), patch.object(plex_plugin, "_server_info", return_value={}):
                result = plex_plugin.sync_personal_lists(
                    {}, {**context, "settings": {**context["settings"], "accountId": account}}
                )
            self.assertEqual([item["title"] for item in result["personalLists"]["watched"]], [expected])

    def test_jellyfin_does_not_guess_whose_history_to_take(self):
        context = {"settings": {"baseUrl": "https://jf.local"}, "secrets": {"token": "test"}}
        with patch.object(jellyfin_plugin, "_get_json", return_value=[{"Id": "a"}, {"Id": "b"}]) as get:
            with self.assertRaisesRegex(RuntimeError, "user ID"):
                jellyfin_plugin.sync_personal_lists({}, context)
        self.assertEqual(get.call_count, 1)

    def test_plex_selected_sections_page_shows_and_episodes_separately_from_films(self):
        context = {"settings": {"baseUrl": "https://plex.local", "libraryIds": "1, 3"}, "secrets": {"token": "test"}}
        pages = [
            '<MediaContainer><Directory type="movie" key="1"/><Directory type="show" key="2"/>'
            '<Directory type="show" key="3"/></MediaContainer>',
            '<MediaContainer machineIdentifier="server-5"/>',
            '<MediaContainer totalSize="1"><Video type="movie" ratingKey="8" title="Film"><Guid id="tmdb://42"/></Video></MediaContainer>',
            '<MediaContainer totalSize="2"><Directory type="show" ratingKey="9" title="TV"><Guid id="tmdb://42"/></Directory></MediaContainer>',
            '<MediaContainer totalSize="2"><Directory type="show" ratingKey="10" title="TV"><Guid id="tvdb://42"/></Directory></MediaContainer>',
            '<MediaContainer totalSize="3"><Video type="episode" ratingKey="11" grandparentRatingKey="9" parentIndex="0" index="2"/></MediaContainer>',
            '<MediaContainer totalSize="3"><Video type="episode" ratingKey="12" grandparentRatingKey="99" parentIndex="1" index="1"/></MediaContainer>',
            '<MediaContainer totalSize="3"><Video type="episode" ratingKey="13" grandparentRatingKey="9" parentIndex="1" index="1">'
            '<Media><Part exists="0"/></Media></Video></MediaContainer>',
        ]
        with patch.object(plex_plugin, "_request_xml", side_effect=map(ET.fromstring, pages)) as request:
            result = plex_plugin.sync_library({"limit": 1}, context)
        self.assertEqual([s["key"] for s in result["libraries"]], ["1", "3"])
        calls = request.call_args_list[2:]
        self.assertEqual([(c.kwargs["type"], c.kwargs["X-Plex-Container-Start"]) for c in calls],
                         [("1", "0"), ("2", "0"), ("2", "1"), ("4", "0"), ("4", "1"), ("4", "2")])
        self.assertTrue(all(c.args[0].endswith("/sections/3/all") for c in calls[1:]))
        film, show, other = result["items"]
        self.assertEqual(film["tmdbId"], "42")
        self.assertEqual(show["tmdbTvId"], "42")
        self.assertNotIn("tmdbId", show)
        self.assertFalse(other["tmdbTvId"])
        self.assertEqual(result["updated"], 3)
        episode, = result["episodes"]
        self.assertEqual(episode["playbackUrl"], "plex://server/server-5/details?key=/library/metadata/11")

    def test_plex_incomplete_or_repeated_episode_pages_do_not_complete(self):
        context = {"settings": {"baseUrl": "https://plex.local"}, "secrets": {"token": "test"}}
        first = '<MediaContainer totalSize="2"><Video type="episode" ratingKey="11" grandparentRatingKey="9"/></MediaContainer>'
        for second in (first, '<MediaContainer size="0"/>', '<MediaContainer totalSize="1"/>'):
            pages = [
                '<MediaContainer><Directory type="show" key="3"/></MediaContainer>',
                '<MediaContainer machineIdentifier="server-5"/>',
                '<MediaContainer><Directory type="show" ratingKey="9" title="TV"/></MediaContainer>',
                first, second,
            ]
            with self.subTest(second=second), patch.object(plex_plugin, "_request_xml", side_effect=map(ET.fromstring, pages)):
                with self.assertRaises(RuntimeError):
                    plex_plugin.sync_library({}, context)

    def test_jellyfin_personal_lists_maps_last_played_date(self):
        def fake_get(url, params=None, headers=None, timeout=None):
            if url.endswith("/Users/user-1/Items"):
                return FakeResponse(
                    {
                        "Items": [
                            {
                                "Id": "jf-42",
                                "Type": "Movie",
                                "Name": "Back to the Future",
                                "ProductionYear": 1985,
                                "ProviderIds": {"Imdb": "tt0088763", "Tmdb": "105"},
                                "UserData": {"Played": True, "PlayCount": 2, "LastPlayedDate": "2026-05-31T20:15:00.0000000Z"},
                            },
                            {
                                "Id": "jf-show",
                                "Type": "Series",
                                "Name": "Fully watched show",
                                "UserData": {"Played": True, "LastPlayedDate": "2026-05-31T20:15:00Z"},
                            },
                        ]
                    }
                )
            raise AssertionError(url)

        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.object(jellyfin_plugin, "requests", fake_requests):
            result = jellyfin_plugin.sync_personal_lists(
                {},
                {"settings": {"baseUrl": "https://jellyfin.local", "userId": "user-1"}, "secrets": {"token": "jf-token"}},
            )

        watched = result["personalLists"]["watched"]
        self.assertEqual(result["counts"]["watched"], 1)
        self.assertEqual(watched[0]["watchedAt"], "2026-05-31T20:15:00.0000000Z")
        self.assertEqual(watched[0]["plays"], 2)

    def test_jellyfin_sync_library_authenticates_with_headers_not_query(self):
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append((url, params, headers))
            return FakeResponse({
                "Items": [{"Id": "jf-1", "Type": "Movie", "Name": "Tron", "ProviderIds": {"Imdb": "tt0084827"}}],
                "TotalRecordCount": 1,
            })

        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.object(jellyfin_plugin, "requests", fake_requests):
            result = jellyfin_plugin.sync_library(
                {}, {"settings": {"baseUrl": "https://jellyfin.local"}, "secrets": {"token": "jf-token"}}
            )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["items"][0]["imdbId"], "tt0084827")
        _url, params, headers = calls[0]
        self.assertNotIn("api_key", params)
        self.assertEqual(headers["Authorization"], 'MediaBrowser Token="jf-token"')
        self.assertEqual(headers["X-Emby-Token"], "jf-token")

    def test_jellyfin_pages_past_5000_and_keeps_series_ids_separate(self):
        films = [
            {"Id": str(i), "Type": "Movie", "Name": "Film", "ProviderIds": {"Tmdb": "42"}}
            for i in range(5000)
        ]
        ids = {"Tmdb": "42", "Tvdb": "99", "Imdb": "tt1234567"}
        show = {"Id": "jf-show", "Type": "Series", "Name": "TV", "ProviderIds": ids}
        episode = {"Id": "jf-episode", "SeriesId": "jf-show", "Type": "Episode", "ParentIndexNumber": 0, "IndexNumber": 1}
        pages = [
            {"Items": films[:4999], "TotalRecordCount": 5001},
            {"Items": films[4999:], "TotalRecordCount": 5001},
            {"Items": [show], "TotalRecordCount": 5001},
            {"Items": [episode], "TotalRecordCount": 2},
            {"Items": [dict(episode, Id="missing", LocationType="Virtual")], "TotalRecordCount": 2},
        ]
        context = {"settings": {"baseUrl": "https://jf.local"}, "secrets": {"token": "test"}}
        with patch.object(jellyfin_plugin, "_get_json", side_effect=pages) as get:
            result = jellyfin_plugin.sync_library({}, context)
        discovery = jellyfin_plugin.discover_library({}, {"settings": {"baseUrl": "https://jf.example"}})
        self.assertEqual([call.kwargs["params"]["StartIndex"] for call in get.call_args_list], ["0", "4999", "5000", "0", "1"])
        self.assertEqual(get.call_args.kwargs["params"]["IncludeItemTypes"], "Episode")
        self.assertEqual(get.call_args.kwargs["params"]["IsMissing"], "false")
        self.assertEqual([e["externalId"] for e in result["episodes"]], ["jf-episode"])
        self.assertEqual(discovery["libraries"], result["libraries"])
        self.assertEqual([lib["type"] for lib in result["libraries"]], ["movie", "show"])
        self.assertEqual(len(result["items"]), 5001)
        film, series = result["items"][0], result["items"][-1]
        self.assertEqual(film["tmdbId"], "42")
        self.assertNotIn("tmdbTvId", film)
        self.assertEqual(series["mediaType"], "show")
        self.assertEqual(series["tmdbTvId"], "42")
        self.assertNotIn("tmdbId", series)
        self.assertEqual(series["metadata"]["providerIds"], ids)
        self.assertEqual(series["playbackUrl"], "https://jf.local/web/index.html#!/details?id=jf-show")

    def test_jellyfin_rejects_incomplete_snapshots_and_handles_absent_totals(self):
        item = {"Id": "1", "Type": "Series", "Name": "TV"}
        first = {"Items": [item], "TotalRecordCount": 2}
        context = {"settings": {"baseUrl": "https://jf.local"}, "secrets": {"token": "test"}}
        for second in (
            first, {}, {"Items": []}, {"Items": [dict(item, Type="Episode")]},
            {"Items": [], "TotalRecordCount": 1}, RuntimeError("unavailable"),
        ):
            with self.subTest(second=second), patch.object(jellyfin_plugin, "_get_json", side_effect=[first, second]):
                with self.assertRaises(RuntimeError):
                    jellyfin_plugin.sync_library({}, context)
        with patch.object(jellyfin_plugin, "_get_json", side_effect=[{"Items": [item]}, {"Items": []}, {"Items": []}]):
            self.assertEqual(jellyfin_plugin.sync_library({}, context)["updated"], 1)
        with patch.object(jellyfin_plugin, "_get_json", side_effect=[
            {"Items": [item], "TotalRecordCount": 1}, {"Items": [], "TotalRecordCount": 1}
        ]):
            with self.assertRaises(RuntimeError):
                jellyfin_plugin.sync_library({}, context)

    def test_jellyfin_requests_do_not_collapse_box_sets(self):
        # With "Group movies into collections" on, Jellyfin folds films that
        # belong to a collection into their box set unless told not to, and
        # those films then never reach DiscVault.
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append((url, params))
            return FakeResponse({"Items": []})

        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        context = {"settings": {"baseUrl": "https://jellyfin.local", "userId": "user-1"}, "secrets": {"token": "jf-token"}}
        with patch.object(jellyfin_plugin, "requests", fake_requests):
            jellyfin_plugin.sync_library({}, context)
            jellyfin_plugin.sync_personal_lists({}, context)

        item_calls = [(url, params) for url, params in calls if url.endswith("/Items")]
        self.assertEqual([url for url, _params in item_calls], ["https://jellyfin.local/Items", "https://jellyfin.local/Users/user-1/Items"])
        self.assertEqual([params["IncludeItemTypes"] for _, params in item_calls], ["Movie,Series", "Movie"])
        for _url, params in item_calls:
            self.assertEqual(params["CollapseBoxSetItems"], "false")

    def test_jellyfin_sync_library_reports_rejected_key_clearly(self):
        fake_requests = types.SimpleNamespace(
            get=Mock(return_value=FakeResponse({}, 401)), HTTPError=FakeHTTPError
        )
        with patch.object(jellyfin_plugin, "requests", fake_requests):
            with self.assertRaisesRegex(RuntimeError, "rejected the API key"):
                jellyfin_plugin.sync_library(
                    {}, {"settings": {"baseUrl": "https://jellyfin.local"}, "secrets": {"token": "bad"}}
                )

    def test_trakt_health_reports_token_status_separately(self):
        def fake_get(url, headers=None, params=None, timeout=None):
            if url.endswith("/movies/tron-legacy-2010"):
                self.assertNotIn("Authorization", headers or {})
                return FakeResponse({"title": "Tron: Legacy"})
            if url.endswith("/users/settings"):
                self.assertEqual(headers.get("Authorization"), "Bearer bad-token")
                return FakeResponse({"error": "unauthorized"}, 401)
            raise AssertionError(url)

        context = {
            "secrets": {"clientId": "client-id", "accessToken": "bad-token"},
            "settings": {"username": "me"},
        }
        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.dict(sys.modules, {"requests": fake_requests}):
            health = trakt_plugin.health_check(context)

        self.assertEqual(health["status"], "available")
        self.assertEqual(health["tokenStatus"], "invalid")
        self.assertEqual(health["tokenHttpStatus"], 401)

    def test_trakt_public_user_sync_does_not_send_bearer_token(self):
        calls = []

        def fake_get(url, headers=None, params=None, timeout=None):
            calls.append((url, headers or {}))
            self.assertNotIn("Authorization", headers or {})
            return FakeResponse([])

        context = {
            "secrets": {"client_id": "client-id", "access_token": "unused-token"},
            "settings": {"username": "public-user"},
        }
        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.dict(sys.modules, {"requests": fake_requests}):
            result = trakt_plugin.sync_personal_lists({}, context)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["counts"], {"watchlist": 0, "watched": 0})
        self.assertTrue(any("/users/public-user/watchlist/movies" in url for url, _ in calls))

    def test_trakt_private_sync_maps_history_dates_to_watched_at(self):
        def fake_get(url, headers=None, params=None, timeout=None):
            self.assertEqual(headers.get("Authorization"), "Bearer access-token")
            if url.endswith("/sync/watchlist/movies"):
                return FakeResponse([])
            if url.endswith("/sync/history/movies"):
                return FakeResponse(
                    [
                        {
                            "id": 991,
                            "watched_at": "2026-05-30T20:15:00.000Z",
                            "movie": {
                                "title": "Back to the Future",
                                "year": 1985,
                                "ids": {"trakt": 3088, "slug": "back-to-the-future-1985", "imdb": "tt0088763", "tmdb": 105},
                            },
                        },
                        {
                            "id": 992,
                            "watched_at": "2026-05-31T20:15:00.000Z",
                            "movie": {
                                "title": "Back to the Future",
                                "year": 1985,
                                "ids": {"trakt": 3088, "slug": "back-to-the-future-1985", "imdb": "tt0088763", "tmdb": 105},
                            },
                        },
                    ]
                )
            raise AssertionError(url)

        context = {
            "secrets": {"clientId": "client-id", "accessToken": "access-token"},
            "settings": {"username": "me"},
        }
        fake_requests = types.SimpleNamespace(get=Mock(side_effect=fake_get), HTTPError=FakeHTTPError)
        with patch.dict(sys.modules, {"requests": fake_requests}):
            result = trakt_plugin.sync_personal_lists({}, context)

        watched = result["personalLists"]["watched"]
        self.assertEqual(result["counts"]["watched"], 2)
        self.assertEqual(watched[0]["watchedAt"], "2026-05-30T20:15:00.000Z")
        self.assertEqual(watched[1]["watchedAt"], "2026-05-31T20:15:00.000Z")
        self.assertEqual(watched[0]["metadata"]["historyId"], 991)

    def test_letterboxd_import_plugin_parses_export_csv(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "watched.csv"
            export_file.write_text(
                "Date,Name,Year,Letterboxd URI\n"
                "2026-05-31,Back to the Future,1985,https://boxd.it/2b8e\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_letterboxd",
                "import_source",
                {"sourcePath": str(export_file)},
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["items"][0]["title"], "Back to the Future")
        self.assertEqual(result["items"][0]["year"], "1985")
        self.assertEqual(result["items"][0]["sourceUrl"], "https://boxd.it/2b8e")

    def test_collection_import_plugins_parse_container_columns(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "movies.csv"
            export_file.write_text(
                "Title,Year,Barcode,Collection,Box Set,Vault\n"
                "The Fellowship of the Ring,2001,123456789012,Fantasy Shelf,The Lord of the Rings,Middle-earth 4K\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_mymovies_dk",
                "import_source",
                {"sourcePath": str(export_file)},
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        self.assertEqual(result["status"], "completed")
        item = result["items"][0]
        self.assertEqual(item["collectionTitle"], "Fantasy Shelf")
        self.assertEqual(item["boxSetTitle"], "The Lord of the Rings")
        self.assertEqual(item["vaultTitle"], "Middle-earth 4K")

    def test_collection_import_plugin_parses_box_set_export_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "top50_4kuhd_box_sets.csv"
            export_file.write_text(
                "Barcode,Title,Year,Format,IsBoxSet,BoxSetMembers,Region,Verified\n"
                "191329144657,Back to the Future: The Ultimate Trilogy,2020,4K UHD,Yes,"
                "Back to the Future|Back to the Future Part II|Back to the Future Part III,US,Yes\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_mymovies_dk",
                "import_source",
                {"sourcePath": str(export_file)},
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        item = result["items"][0]
        proposal = item["boxSetProposal"]
        self.assertEqual(item["itemType"], "box_set")
        self.assertEqual(item["boxSetTitle"], "Back to the Future: The Ultimate Trilogy")
        self.assertEqual(item["country"], "US")
        self.assertEqual(proposal["barcode"], "191329144657")
        self.assertEqual(proposal["boxSetEvidence"]["memberConfidence"], "file_explicit")
        self.assertTrue(proposal["boxSetEvidence"]["membersAreExplicit"])
        self.assertEqual([member["format"] for member in proposal["members"]], ["4K UHD", "4K UHD", "4K UHD"])
        self.assertEqual(
            [member["title"] for member in proposal["members"]],
            ["Back to the Future", "Back to the Future Part II", "Back to the Future Part III"],
        )
        self.assertEqual(result["counts"]["boxSets"], 1)

    def test_collection_import_plugin_detects_box_set_from_member_column_without_flag(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "box_sets.csv"
            export_file.write_text(
                "Barcode,Title,Year,Format,BoxSetMembers\n"
                "883929704736,The Lord of the Rings: The Motion Picture Trilogy,2020,4K UHD,"
                "The Fellowship of the Ring|The Two Towers|The Return of the King\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_mymovies_dk",
                "import_source",
                {"sourcePath": str(export_file)},
                {},
            )

        item = execution["result"]["items"][0]
        self.assertEqual(item["itemType"], "box_set")
        self.assertEqual(item["boxSetProposal"]["memberCount"], 3)
        self.assertTrue(item["boxSetProposal"]["boxSetEvidence"]["membersAreExplicit"])

    def test_import_worker_treats_box_set_export_row_as_container_spec(self):
        item = {
            "itemType": "box_set",
            "title": "Back to the Future: The Ultimate Trilogy",
            "boxSetTitle": "Back to the Future: The Ultimate Trilogy",
            "barcode": "191329144657",
            "format": "4K UHD",
            "boxSetMembers": [
                {"title": "Back to the Future", "format": "4K UHD"},
                {"title": "Back to the Future Part II", "format": "4K UHD"},
                {"title": "Back to the Future Part III", "format": "4K UHD"},
            ],
            "boxSetProposal": {"title": "Back to the Future: The Ultimate Trilogy"},
        }

        specs = next_worker.import_item_container_specs(item)

        self.assertTrue(next_worker.import_item_is_box_set_container(item))
        self.assertEqual(specs[0]["containerType"], "box_set")
        self.assertEqual(specs[0]["barcode"], "191329144657")
        self.assertEqual(specs[0]["format"], "4K UHD")
        self.assertEqual(specs[0]["memberCount"], 3)
        self.assertEqual(specs[0]["boxSetProposal"]["title"], "Back to the Future: The Ultimate Trilogy")

    def test_import_worker_keeps_same_title_box_set_formats_separate(self):
        item = {
            "containers": [
                {"containerType": "box_set", "title": "Back to the Future Trilogy", "format": "DVD"},
                {"containerType": "box_set", "title": "Back to the Future Trilogy", "format": "4K UHD"},
                {"containerType": "box_set", "title": "Back to the Future Trilogy", "format": "DVD"},
            ],
        }

        specs = next_worker.import_item_container_specs(item)

        self.assertEqual(len(specs), 2)
        self.assertEqual([spec["format"] for spec in specs], ["DVD", "4K UHD"])

    def test_import_review_applies_box_set_member_edits_to_worker_result(self):
        result = {
            "status": "completed",
            "items": [
                {
                    "title": "Back to the Future Trilogy",
                    "barcode": "5050582369601",
                }
            ],
            "counts": {},
        }
        reviewed = apply_collection_import_review(
            result,
            {
                "decisions": [
                    {
                        "index": 1,
                        "action": "create",
                        "boxSetProposal": {
                            "title": "Back to the Future Trilogy",
                            "barcode": "5050582369601",
                            "format": "DVD",
                            "members": [
                                {"title": "Back to the Future", "format": "4K UHD"},
                                {"title": "Back to the Future Part II"},
                            ],
                        },
                    }
                ]
            },
        )

        item = reviewed["items"][0]
        self.assertEqual(item["itemType"], "box_set")
        self.assertEqual(item["boxSetMembers"][0]["format"], "DVD")
        self.assertEqual(item["boxSetProposal"]["memberCount"], 2)
        self.assertEqual(item["containers"][0]["boxSetProposal"]["movies"][1]["title"], "Back to the Future Part II")

    def test_collection_import_plugin_supports_manual_column_mapping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "custom.csv"
            export_file.write_text(
                "Filmnaam,Jaarcode,Groep\n"
                "Dune,2021,Sci-Fi Favorites\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_mymovies_dk",
                "import_source",
                {
                    "sourcePath": str(export_file),
                    "columnMapping": {
                        "title": "Filmnaam",
                        "year": "Jaarcode",
                        "collectionTitle": "Groep",
                    },
                },
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        self.assertEqual(result["status"], "completed")
        item = result["items"][0]
        self.assertEqual(item["title"], "Dune")
        self.assertEqual(item["year"], "2021")
        self.assertEqual(item["collectionTitle"], "Sci-Fi Favorites")

    def test_clz_import_plugin_strongly_recognizes_flat_csv(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "clz_movies.csv"
            export_file.write_text(
                "CLZ ID,Title,Year,Barcode,IMDb URL,Format,Collection Status\n"
                "42,Back to the Future,1985,5050582805967,https://www.imdb.com/title/tt0088763/,Blu-ray,Owned\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_clz_movies",
                "inspect_source",
                {"sourcePath": str(export_file)},
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        self.assertEqual(result["recognition"]["label"], "strong")
        self.assertGreaterEqual(result["recognition"]["score"], 70)
        self.assertEqual(result["sample"][0]["imdbId"], "tt0088763")

    def test_collection_import_plugin_parses_common_dutch_flat_csv_headers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            export_file = Path(temp_dir) / "platte-csv.csv"
            export_file.write_text(
                "Titel,Jaar,Streepjescode,IMDb URL,Formaat,Regisseur,Acteurs\n"
                "Dune,2021,8712609644750,https://www.imdb.com/title/tt1160419/,Ultra HD Blu-ray,Denis Villeneuve,Timothee Chalamet\n",
                encoding="utf-8",
            )

            execution = run_plugin_entrypoint(
                "import_mymovies_dk",
                "import_source",
                {"sourcePath": str(export_file)},
                {},
            )

        result = execution["result"]
        self.assertEqual(execution["status"], "ok")
        self.assertEqual(result["status"], "completed")
        item = result["items"][0]
        self.assertEqual(item["title"], "Dune")
        self.assertEqual(item["year"], "2021")
        self.assertEqual(item["barcode"], "8712609644750")
        self.assertEqual(item["imdbId"], "tt1160419")
        self.assertEqual(item["format"], "Ultra HD Blu-ray")
        self.assertEqual(item["director"], "Denis Villeneuve")
        self.assertIn("Timothee", item["actor"])


class UnconfiguredIntegrationPluginsTests(unittest.TestCase):
    @staticmethod
    def _plugin(plugin_id, name, *, enabled=True, requires_secrets=False,
                secrets_configured=False, settings_schema=None, settings_configured=False):
        return {
            "id": plugin_id,
            "name": name,
            "enabled": enabled,
            "requiresSecrets": requires_secrets,
            "secretsConfigured": secrets_configured,
            "settingsConfigured": settings_configured,
            "settingsSchema": settings_schema or {},
        }

    def test_plugin_is_active_requires_enabled_and_secrets(self):
        self.assertFalse(_plugin_is_active(self._plugin("tmdb", "TMDb", enabled=False)))
        self.assertFalse(
            _plugin_is_active(
                self._plugin("tmdb", "TMDb", requires_secrets=True, secrets_configured=False)
            )
        )
        self.assertTrue(
            _plugin_is_active(
                self._plugin("tmdb", "TMDb", requires_secrets=True, secrets_configured=True)
            )
        )

    def test_plugin_is_active_requires_required_settings(self):
        schema = {"settings": [{"name": "baseUrl", "required": True}]}
        self.assertFalse(
            _plugin_is_active(
                self._plugin(
                    "plex", "Plex", requires_secrets=True, secrets_configured=True,
                    settings_schema=schema, settings_configured=False,
                )
            )
        )
        self.assertTrue(
            _plugin_is_active(
                self._plugin(
                    "plex", "Plex", requires_secrets=True, secrets_configured=True,
                    settings_schema=schema, settings_configured=True,
                )
            )
        )

    def test_unconfigured_lists_disabled_and_missing_plugins_in_order(self):
        snapshot = {
            "plugins": [
                # tmdb fully configured -> excluded
                self._plugin("tmdb", "TMDb", requires_secrets=True, secrets_configured=True),
                # Retired local provider must not be surfaced even if a stale
                # registry row still exists after an upgrade.
                self._plugin("bluray_com", "Blu-ray.com", enabled=False),
                # plex enabled but missing secrets -> included
                self._plugin("plex", "Plex", requires_secrets=True, secrets_configured=False),
                # jellyfin fully configured -> excluded
                self._plugin(
                    "jellyfin", "Jellyfin", requires_secrets=True, secrets_configured=True,
                ),
                # trakt not present in snapshot -> included via fallback name
            ]
        }
        with patch(
            "app.backend.next_plugin_runtime.plugin_registry_snapshot",
            return_value=snapshot,
        ):
            result = unconfigured_integration_plugins(Mock(), Mock(), Mock())
        self.assertEqual(
            result,
            [
                {"id": "plex", "name": "Plex"},
                {"id": "trakt", "name": "Trakt"},
            ],
        )

    def test_unconfigured_empty_when_all_active(self):
        snapshot = {
            "plugins": [
                self._plugin("tmdb", "TMDb", requires_secrets=True, secrets_configured=True),
                self._plugin(
                    "plex", "Plex", requires_secrets=True, secrets_configured=True,
                ),
                self._plugin(
                    "jellyfin", "Jellyfin", requires_secrets=True, secrets_configured=True,
                ),
                self._plugin(
                    "trakt", "Trakt", requires_secrets=True, secrets_configured=True,
                ),
            ]
        }
        with patch(
            "app.backend.next_plugin_runtime.plugin_registry_snapshot",
            return_value=snapshot,
        ):
            result = unconfigured_integration_plugins(Mock(), Mock(), Mock())
        self.assertEqual(result, [])


class PluginAutoUpdateTests(unittest.TestCase):
    """Auto-update / manual update / rollback of bundled default plugins."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.bundled_dir = root / "bundled"
        self.install_dir = root / "install"
        self.backup_dir = root / "backups"
        self.bundled_dir.mkdir(parents=True, exist_ok=True)
        self.install_dir.mkdir(parents=True, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "DISCVAULT_PLUGIN_INSTALL_DIR": str(self.install_dir),
                "DISCVAULT_BUNDLED_PLUGIN_DIR": str(self.bundled_dir),
                "DISCVAULT_PLUGIN_BACKUP_DIR": str(self.backup_dir),
                "DISCVAULT_PLUGIN_AUTO_UPDATE": "",
                "DISCVAULT_DATA_DIR": str(root / "data"),
                "DISCVAULT_PLUGIN_PATHS": "",
            },
        )
        self._env.start()
        # Ensure no leftover process override leaks between tests.
        set_plugin_auto_update_enabled(None)

    def tearDown(self):
        set_plugin_auto_update_enabled(None)
        self._env.stop()
        self._tmp.cleanup()

    def _write_plugin(self, base: Path, plugin_id: str, version: str, body: str = "pass\n"):
        plugin_dir = base / plugin_id
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "manifest.json").write_text(
            f'{{"id": "{plugin_id}", "name": "{plugin_id}", "version": "{version}"}}',
            encoding="utf-8",
        )
        (plugin_dir / "plugin.py").write_text(body, encoding="utf-8")
        return plugin_dir

    def _write_full_plugin(self, base: Path, plugin_id: str, version: str = "1.0.0"):
        """A plugin whose manifest passes validation, unlike `_write_plugin`'s minimal one."""
        plugin_dir = base / plugin_id
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "id": plugin_id,
                    "name": plugin_id,
                    "version": version,
                    "categories": ["metadata_source"],
                    "capabilities": ["search_title"],
                }
            ),
            encoding="utf-8",
        )
        (plugin_dir / "plugin.py").write_text("def search_title(payload, context):\n    return {}\n", encoding="utf-8")
        return plugin_dir

    def test_withdrawn_plugin_is_skipped_wherever_its_files_are(self):
        """The discovery skip, tested where the directory sweep cannot reach.

        A configured `DISCVAULT_PLUGIN_PATHS` root belongs to the operator, so
        `remove_withdrawn_plugin_dirs()` deliberately leaves it alone. The plugin
        must still be undiscoverable there - otherwise "removed" would mean only
        "removed from the directory DiscVault happens to manage".
        """
        external = Path(self._tmp.name) / "external-plugins"
        external.mkdir(parents=True, exist_ok=True)
        self._write_full_plugin(external, "movievault_26", "1.8.3")
        self._write_full_plugin(external, "omdb")
        self._mark_initialized()

        with patch.dict(os.environ, {"DISCVAULT_PLUGIN_PATHS": str(external)}):
            discovery = discover_plugins()

        plugins = {plugin.plugin_id for plugin in discovery["plugins"]}
        self.assertNotIn("movievault_26", plugins)
        # A targeted skip, not a broken plugin root.
        self.assertIn("omdb", plugins)
        # Files left by a withdrawn plugin are an expected state on any install
        # that predates its removal. Reporting them would put a permanent
        # complaint in App Admin about something nobody can act on.
        self.assertEqual([item for item in discovery["errors"] if "movievault_26" in str(item)], [])
        # And the operator's own directory is left on disk, untouched.
        self.assertTrue((external / "movievault_26").exists())

    def test_withdrawn_plugin_directory_is_deleted_from_the_install_dir(self):
        """The seeded copy that outlived the image - the actual beta-channel failure.

        Deleting `next_plugins/movievault_26/` only changes what a *fresh*
        install gets. Every install that ever ran an older version copied the
        plugin into its writable install directory and marked it authoritative,
        so the plugin kept being discovered from the data volume and
        `sync_plugin_registry()` re-created the registry row a migration had just
        deleted.
        """
        self._write_plugin(self.install_dir, "movievault_26", "1.8.3")
        self._write_plugin(self.install_dir, "movievault", "1.0.0")
        keep = self._write_plugin(self.install_dir, "tmdb", "1.0.0")

        removed = remove_withdrawn_plugin_dirs(self.install_dir)

        self.assertEqual(sorted(removed), ["movievault", "movievault_26"])
        self.assertFalse((self.install_dir / "movievault_26").exists())
        self.assertFalse((self.install_dir / "movievault").exists())
        self.assertTrue(keep.exists())

        # Idempotent: nothing left to remove, and no error for the absent dirs.
        self.assertEqual(remove_withdrawn_plugin_dirs(self.install_dir), [])

    def test_plugin_paths_sweeps_the_withdrawn_copy(self):
        """The sweep has to sit on the path every discovery already takes.

        `plugin_paths()` is that place - `plugin_source_fingerprint()` and
        `discover_plugins()` both go through it - so a boot cannot reach
        discovery with the stale directory still present.
        """
        self._write_plugin(self.install_dir, "movievault_26", "1.8.3")
        self._mark_initialized()

        plugin_paths()

        self.assertFalse((self.install_dir / "movievault_26").exists())

    def test_no_bundled_plugin_uses_a_withdrawn_id(self):
        """A withdrawn id must never be shipped again under the same name.

        Re-using one would make the plugin undiscoverable with no error saying
        why - the skip is unconditional and does not consult the manifest.
        """
        bundled = {
            path.name
            for path in DEFAULT_PLUGIN_DIR.iterdir()
            if path.is_dir()
        }

        self.assertEqual(bundled & WITHDRAWN_PLUGIN_IDS, set())

    def _mark_initialized(self):
        (self.install_dir / PLUGIN_INITIALIZED_MARKER).write_text("1", encoding="utf-8")

    def _mark_initialized_with_seeded(self, seeded: list[str]):
        (self.install_dir / PLUGIN_INITIALIZED_MARKER).write_text(
            json.dumps(
                {
                    "initializedAt": 1,
                    "source": str(self.bundled_dir),
                    "seeded": seeded,
                }
            ),
            encoding="utf-8",
        )

    def test_parse_plugin_version_orders_versions(self):
        self.assertEqual(_parse_plugin_version("1.5.1"), (1, 5, 1))
        self.assertEqual(_parse_plugin_version("1.5.1-beta"), (1, 5, 1))
        self.assertEqual(_parse_plugin_version(""), ())
        self.assertEqual(_parse_plugin_version("garbage"), ())
        self.assertGreater(_parse_plugin_version("1.5.1"), _parse_plugin_version("1.5.0"))
        self.assertGreater(_parse_plugin_version("2.0"), _parse_plugin_version("1.9.9"))
        self.assertGreater(_parse_plugin_version("1.0"), _parse_plugin_version(""))

    def test_upgrade_replaces_outdated_installed_plugin_and_snapshots_backup(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1", "VERSION = '1.5.1'\n")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0", "VERSION = '1.5.0'\n")
        self._mark_initialized()

        result = upgrade_seeded_default_plugins()

        upgraded = {entry["plugin"]: entry for entry in result["upgraded"]}
        self.assertIn("movievault_26", upgraded)
        self.assertEqual(upgraded["movievault_26"]["from"], "1.5.0")
        self.assertEqual(upgraded["movievault_26"]["to"], "1.5.1")
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.1")
        # New plugin body is live in the install dir.
        self.assertIn(
            "1.5.1",
            (self.install_dir / "movievault_26" / "plugin.py").read_text(encoding="utf-8"),
        )
        # The previous version is preserved for rollback.
        self.assertTrue(plugin_has_backup("movievault_26"))
        self.assertEqual(plugin_backup_version("movievault_26"), "1.5.0")

    def test_upgrade_skips_when_installed_is_equal_or_newer(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.0")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()

        result = upgrade_seeded_default_plugins()

        self.assertIn("movievault_26", result["skipped"])
        self.assertEqual(result["upgraded"], [])
        self.assertFalse(plugin_has_backup("movievault_26"))

    def test_upgrade_respects_auto_update_disabled(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()
        set_plugin_auto_update_enabled(False)

        result = upgrade_seeded_default_plugins()

        self.assertTrue(result.get("disabled"))
        self.assertEqual(result["upgraded"], [])
        # Installed copy untouched.
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.0")

    def test_security_upgrade_applies_when_auto_update_is_disabled(self):
        self._write_plugin(self.bundled_dir, "amazon", "1.0.2", "SAFE = True\n")
        self._write_plugin(self.install_dir, "amazon", "1.0.1", "SAFE = False\n")
        self._mark_initialized()
        set_plugin_auto_update_enabled(False)

        result = upgrade_seeded_default_plugins()

        self.assertTrue(result["disabled"])
        self.assertEqual(
            result["upgraded"],
            [
                {
                    "plugin": "amazon",
                    "from": "1.0.1",
                    "to": "1.0.2",
                    "securityRequired": True,
                }
            ],
        )
        self.assertEqual(installed_plugin_version("amazon"), "1.0.2")
        self.assertIn(
            "SAFE = True",
            (self.install_dir / "amazon" / "plugin.py").read_text(encoding="utf-8"),
        )

    def test_provider_security_upgrades_apply_when_auto_update_is_disabled(self):
        versions = {
            "keepa": ("1.0.0", "1.0.2"),
            "priceapi": ("1.0.0", "1.0.1"),
        }
        for plugin_id, (installed, bundled) in versions.items():
            self._write_plugin(self.bundled_dir, plugin_id, bundled, "SAFE = True\n")
            self._write_plugin(self.install_dir, plugin_id, installed, "SAFE = False\n")
        self._mark_initialized()
        set_plugin_auto_update_enabled(False)

        result = upgrade_seeded_default_plugins()

        self.assertTrue(result["disabled"])
        self.assertEqual(
            result["upgraded"],
            [
                {
                    "plugin": "keepa",
                    "from": "1.0.0",
                    "to": "1.0.2",
                    "securityRequired": True,
                },
                {
                    "plugin": "priceapi",
                    "from": "1.0.0",
                    "to": "1.0.1",
                    "securityRequired": True,
                },
            ],
        )
        for plugin_id, (_installed, bundled) in versions.items():
            self.assertEqual(installed_plugin_version(plugin_id), bundled)

    def test_security_upgrade_does_not_resurrect_deleted_plugin(self):
        self._write_plugin(self.bundled_dir, "amazon", "1.0.2")
        self._mark_initialized_with_seeded(["amazon"])
        set_plugin_auto_update_enabled(False)

        result = upgrade_seeded_default_plugins()

        self.assertEqual(result["upgraded"], [])
        self.assertFalse((self.install_dir / "amazon").exists())

    def test_auto_update_disabled_does_not_add_new_bundled_plugin(self):
        self._write_plugin(self.bundled_dir, "keepa", "1.0.0")
        self._mark_initialized_with_seeded(["movievault_26"])
        set_plugin_auto_update_enabled(False)

        result = upgrade_seeded_default_plugins()

        self.assertEqual(result["added"], [])
        self.assertIn("keepa", result["skipped"])
        self.assertFalse((self.install_dir / "keepa").exists())

    def test_upgrade_does_not_resurrect_deleted_default(self):
        # Bundled has the plugin, but the user deleted it from the install dir.
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._mark_initialized_with_seeded(["movievault_26"])

        result = upgrade_seeded_default_plugins()

        self.assertEqual(result["upgraded"], [])
        self.assertEqual(result["added"], [])
        self.assertFalse((self.install_dir / "movievault_26").exists())

    def test_upgrade_adds_new_bundled_default_when_not_previously_seeded(self):
        self._write_plugin(self.bundled_dir, "keepa", "1.0.0")
        self._mark_initialized_with_seeded(["movievault_26"])

        result = upgrade_seeded_default_plugins()

        self.assertEqual(result["upgraded"], [])
        self.assertIn("keepa", result["added"])
        self.assertTrue((self.install_dir / "keepa").exists())

    def test_upgrade_noop_when_install_dir_not_initialized(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        # No .initialized marker written.

        result = upgrade_seeded_default_plugins()

        self.assertEqual(result["upgraded"], [])
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.0")

    def test_install_bundled_update_writes_new_version_with_backup(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()

        info = install_bundled_plugin_update("movievault_26")

        self.assertEqual(info["from"], "1.5.0")
        self.assertEqual(info["to"], "1.5.1")
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.1")
        self.assertEqual(plugin_backup_version("movievault_26"), "1.5.0")

    def test_install_bundled_update_rejects_when_not_newer(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.0")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()

        with self.assertRaises(ValueError):
            install_bundled_plugin_update("movievault_26")

    def test_install_bundled_update_rejects_unknown_plugin(self):
        self._mark_initialized()
        with self.assertRaises(ValueError):
            install_bundled_plugin_update("does_not_exist")

    def test_rollback_restores_previous_version_and_removes_backup(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0", "VERSION = '1.5.0'\n")
        self._mark_initialized()

        install_bundled_plugin_update("movievault_26")
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.1")

        info = rollback_plugin_update("movievault_26")

        self.assertEqual(info["from"], "1.5.1")
        self.assertEqual(info["to"], "1.5.0")
        self.assertEqual(installed_plugin_version("movievault_26"), "1.5.0")
        self.assertIn(
            "1.5.0",
            (self.install_dir / "movievault_26" / "plugin.py").read_text(encoding="utf-8"),
        )
        # Backup consumed; after rollback bundled is newer again so an update
        # can be re-offered.
        self.assertFalse(plugin_has_backup("movievault_26"))

    def test_rollback_without_backup_raises(self):
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()
        with self.assertRaises(ValueError):
            rollback_plugin_update("movievault_26")

    def test_rollback_rejects_version_below_security_minimum(self):
        self._write_plugin(self.bundled_dir, "amazon", "1.0.2")
        self._write_plugin(self.install_dir, "amazon", "1.0.1")
        self._mark_initialized()
        install_bundled_plugin_update("amazon")

        state = plugin_update_state("amazon")
        self.assertFalse(state["canRollback"])
        self.assertEqual(state["rollbackVersion"], "1.0.1")
        with self.assertRaisesRegex(ValueError, "required security minimum 1.0.2"):
            rollback_plugin_update("amazon")
        self.assertEqual(installed_plugin_version("amazon"), "1.0.2")

    def test_provider_rollbacks_reject_versions_below_security_minimum(self):
        versions = {
            "keepa": ("1.0.0", "1.0.2"),
            "priceapi": ("1.0.0", "1.0.1"),
        }
        for plugin_id, (installed, bundled) in versions.items():
            self._write_plugin(self.bundled_dir, plugin_id, bundled)
            self._write_plugin(self.install_dir, plugin_id, installed)
        self._mark_initialized()

        for plugin_id in versions:
            install_bundled_plugin_update(plugin_id)
            state = plugin_update_state(plugin_id)
            self.assertFalse(state["canRollback"])
            with self.assertRaisesRegex(ValueError, "required security minimum"):
                rollback_plugin_update(plugin_id)
            self.assertEqual(installed_plugin_version(plugin_id), versions[plugin_id][1])

    def test_update_state_reports_update_then_rollback_availability(self):
        self._write_plugin(self.bundled_dir, "movievault_26", "1.5.1")
        self._write_plugin(self.install_dir, "movievault_26", "1.5.0")
        self._mark_initialized()

        state = plugin_update_state("movievault_26")
        self.assertTrue(state["isBundledDefault"])
        self.assertTrue(state["updateAvailable"])
        self.assertEqual(state["bundledVersion"], "1.5.1")
        self.assertFalse(state["canRollback"])

        install_bundled_plugin_update("movievault_26")
        state_after = plugin_update_state("movievault_26")
        self.assertFalse(state_after["updateAvailable"])
        self.assertTrue(state_after["canRollback"])
        self.assertEqual(state_after["rollbackVersion"], "1.5.0")

    def test_auto_update_marker_disables_then_enables(self):
        set_plugin_auto_update_enabled(None)
        self.assertTrue(plugin_auto_update_enabled())
        write_plugin_auto_update_marker(False)
        self.assertFalse(plugin_auto_update_enabled())
        write_plugin_auto_update_marker(True)
        self.assertTrue(plugin_auto_update_enabled())

    def test_auto_update_override_takes_precedence(self):
        write_plugin_auto_update_marker(False)
        set_plugin_auto_update_enabled(True)
        self.assertTrue(plugin_auto_update_enabled())
        set_plugin_auto_update_enabled(None)
        self.assertFalse(plugin_auto_update_enabled())


class RequiredSecretsConfiguredTests(unittest.TestCase):
    """Distinct from ``secretsConfigured`` ("at least one secret exists"), which
    is true as soon as any one field of a multi-secret plugin is filled in."""

    def test_plugin_without_secrets_is_configured(self):
        self.assertTrue(required_secrets_configured({"secrets": []}, {}))
        self.assertTrue(required_secrets_configured({}, {}))

    def test_optional_secrets_do_not_block(self):
        schema = {"secrets": [{"name": "apiKey"}]}
        self.assertTrue(required_secrets_configured(schema, {}))

    def test_missing_required_secret_blocks(self):
        schema = {"secrets": [{"name": "apiKey", "required": True}]}
        self.assertFalse(required_secrets_configured(schema, {}))

    def test_present_required_secret_passes(self):
        schema = {"secrets": [{"name": "apiKey", "required": True}]}
        self.assertTrue(
            required_secrets_configured(schema, {"apiKey": {"configured": True}})
        )

    def test_one_of_several_required_secrets_is_not_enough(self):
        schema = {
            "secrets": [
                {"name": "apiKey", "required": True},
                {"name": "apiSecret", "required": True},
            ]
        }
        refs = {"apiKey": {"configured": True}}
        self.assertFalse(required_secrets_configured(schema, refs))
        refs["apiSecret"] = {"configured": True}
        self.assertTrue(required_secrets_configured(schema, refs))

    def test_tmdb_bundled_manifest_needs_its_api_key(self):
        discovery = discover_plugins()
        plugins = {plugin.plugin_id: plugin for plugin in discovery["plugins"]}
        schema = plugins["tmdb"].manifest["settingsSchema"]
        self.assertFalse(required_secrets_configured(schema, {}))
        self.assertTrue(
            required_secrets_configured(schema, {"apiKey": {"configured": True}})
        )


class ReplacementOrderFloorTests(unittest.TestCase):
    """A replacement inherits the legacy plugin's enabled state, not a licence to
    outrank where DiscVault ships it. A v25 import writes order_index = index*10,
    so a legacy "movievault" row can sit far above movievault_v2."""

    class _Cursor:
        def __init__(self, rows, statements):
            self._rows = rows
            self._statements = statements
            self._last = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._statements.append((" ".join(sql.split()), params))
            self._last = sql

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return None

    class _Conn:
        def __init__(self, rows):
            self.rows = rows
            self.statements = []

        def cursor(self):
            return ReplacementOrderFloorTests._Cursor(self.rows, self.statements)

    def _run(self, legacy_order, manifest_order):
        discovery = types.SimpleNamespace(
            plugin_id="movievault_26",
            manifest={
                "id": "movievault_26",
                "replacesPlugins": ["movievault"],
                "orderIndex": manifest_order,
            },
        )
        conn = self._Conn(
            [
                {"id": "movievault_26", "enabled": False, "order_index": manifest_order},
                {"id": "movievault", "enabled": True, "order_index": legacy_order},
            ]
        )
        reconcile_plugin_replacements(
            conn,
            plugins=[discovery],
            has_plugins_table=False,
            has_metadata_plugins_table=True,
        )
        for sql, params in conn.statements:
            if sql.startswith("UPDATE metadata_plugins SET enabled=true"):
                return params[0]
        self.fail("replacement was never promoted")

    def test_low_legacy_order_cannot_promote_the_replacement(self):
        self.assertEqual(self._run(legacy_order=10, manifest_order=55), 55)

    def test_higher_legacy_order_is_still_inherited(self):
        self.assertEqual(self._run(legacy_order=80, manifest_order=55), 80)


if __name__ == "__main__":
    unittest.main()

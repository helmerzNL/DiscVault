"""The custom-field and rating endpoints, called as HTTP routes.

Everything else written for this feature tests a helper directly or reads the
emitted source as text. Nothing called the routes, and the route is where the
permission check, the argument types and the body parsing live. Two
user-facing bugs came out of that one gap: a JSON body sent without a content
type, so the server parsed an empty dict and complained about a field the user
had filled in; and a movie id passed where a movie entity was expected, which
crashed every save with `'UUID' object is not subscriptable`.

Neither is subtle. Both were invisible to a suite of 3400 tests, because no
test ever issued the request.

**The permission helpers are deliberately not patched.** Supplying an actor by
patching `require_next_permission` is the house pattern and is fine -- it
stands in for the auth layer. Patching `actor_can_edit_visible_movie` is not:
some existing tests do, and a test written that way would have sailed past the
crash, because the broken call is the one that gets mocked away. The actor here
holds every permission so the real helper runs and is exercised against a real
row.

The pairing that caused it is worth naming, since the two functions sit next to
each other and read alike: `actor_can_view_movie` takes a movie **id**, while
`actor_can_edit_visible_movie` takes a movie **entity** and immediately does
`movie["id"]`.
"""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

from app.backend import next_app
from app.backend.next_backup import (
    TABLE_SPEC_BY_NAME,
    export_functional_backup,
    fetch_table_rows,
    restore_functional_backup,
    upsert_rows,
)
from app.backend.next_custom_fields import custom_field_definition_rows, fill_movie_custom_values
from app.backend.next_worker import process_sync_catalog_republish
from app.backend.tests.test_next_backup import empty_tables, write_backup


DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "custom-field-route-test"


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class CustomFieldRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = next_app.app.test_client()
        self.actor = {
            "id": "00000000-0000-0000-0000-0000000000c5",
            "role": "owner",
            "permissions": ["*"],
        }
        self.permission = patch(
            "app.backend.next_app.require_next_permission", return_value=self.actor
        )
        self.permission.start()
        self.addCleanup(self.permission.stop)
        # The audit trail carries a real foreign key to `users`, so the actor
        # standing in for the auth layer has to exist as a row.
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, username) VALUES (%s,%s) ON CONFLICT (id) DO NOTHING",
                    (self.actor["id"], f"{PREFIX}-actor"),
                )
            conn.commit()

    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def tearDown(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM background_jobs WHERE payload->>'fieldId' IN "
                    "(SELECT id::text FROM custom_field_definitions WHERE key LIKE %s)",
                    (PREFIX.replace("-", "_") + "%",),
                )
                cur.execute("DELETE FROM idempotency_records WHERE key LIKE %s", (f"sync:{PREFIX}:%",))
                cur.execute(
                    "DELETE FROM sync_changes WHERE entity_id IN "
                    "(SELECT id::text FROM custom_field_definitions WHERE key LIKE %s "
                    "UNION ALL SELECT id::text FROM movies WHERE title LIKE %s "
                    "UNION ALL SELECT id::text FROM containers WHERE title LIKE %s)",
                    (PREFIX.replace("-", "_") + "%", f"{PREFIX}%", f"{PREFIX}%"),
                )
                cur.execute("DELETE FROM containers WHERE title LIKE %s", (f"{PREFIX}%",))
                cur.execute(
                    "DELETE FROM movie_custom_field_values WHERE field_id IN "
                    "(SELECT id FROM custom_field_definitions WHERE key LIKE %s)",
                    (PREFIX.replace("-", "_") + "%",),
                )
                # The key is a slug, so the hyphens in PREFIX are underscores here.
                cur.execute(
                    "DELETE FROM custom_field_definitions WHERE key LIKE %s",
                    (PREFIX.replace("-", "_") + "%",),
                )
                cur.execute(
                    "DELETE FROM movie_user_ratings WHERE movie_id IN "
                    "(SELECT id FROM movies WHERE title LIKE %s)",
                    (f"{PREFIX}%",),
                )
                cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{PREFIX}%",))
                cur.execute("DELETE FROM audit_events WHERE actor_user_id=%s", (self.actor["id"],))
                cur.execute("DELETE FROM users WHERE username LIKE %s", (f"{PREFIX}%",))
            conn.commit()

    def _movie(self, movie_id=None):
        movie_id = movie_id or uuid.uuid4()
        title = f"{PREFIX}-{movie_id}"
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO movies (id, public_id, title, sort_title) VALUES (%s,%s,%s,%s)",
                    (movie_id, f"{PREFIX}-{movie_id}", title, title),
                )
            conn.commit()
        return movie_id

    def _field(self, field_type="text", name=None, **definition):
        """A field whose name is unique to the calling test.

        The key is a slug of the name, and one test here archives its field.
        Sharing a name across tests would let that archive leak into whichever
        test ran next, which is a failure about ordering rather than about the
        route.
        """
        response = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": name or f"{PREFIX} {uuid.uuid4().hex[:8]}", "fieldType": field_type, **definition},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["field"]

    def _container(self, container_type="vault", *, container_id=None):
        container_id = container_id or uuid.uuid4()
        name = f"{PREFIX}-{container_id}"
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO containers (id, public_id, container_type, title) VALUES (%s,%s,%s,%s)",
                (container_id, name, container_type, name),
            )
        return container_id

    def _container_field(self, field_type="text", **kwargs):
        response = self.client.post("/api/next/admin/custom-fields", json={
            "name": f"{PREFIX} {uuid.uuid4().hex[:8]}",
            "fieldType": field_type,
            "appliesTo": ["container"],
            **kwargs,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["field"]

    def _set_container_values(self, container_id, values):
        return self.client.put(f"/api/next/containers/{container_id}/custom-values", json={"values": values})

    def test_definition_targets_are_add_only_and_limit_writes(self):
        old = self._field()
        self.assertEqual(old["appliesTo"], ["movie"])
        container_id = self._container()
        original = self._set_container_values(container_id, {old["key"]: "wrong target"})
        self.assertEqual(original.status_code, 400)
        self.assertIn("does not apply to container", original.get_json()["error"])
        route = f"/api/next/admin/custom-fields/{old['id']}"
        for invalid in ([], ["series"], ["container"]):
            self.assertEqual(self.client.patch(route, json={"appliesTo": invalid}).status_code, 400)
        added = self.client.patch(route, json={"appliesTo": ["movie", "container"]})
        self.assertEqual(added.get_json()["field"]["appliesTo"], ["movie", "container"])
        self.assertEqual(self._set_container_values(container_id, {old["key"]: "now allowed"}).status_code, 200)
        self.assertEqual(self.client.patch(route, json={"appliesTo": ["movie"]}).status_code, 400)
        container_field = self._container_field()
        result = self.client.put(
            f"/api/next/movies/{self._movie()}/custom-values", json={"values": {container_field["key"]: "wrong target"}},
        )
        self.assertEqual(result.status_code, 400)
        columns = self.client.get("/api/next/collection/export/columns").get_json()["columns"]
        self.assertIn(f"custom:{old['key']}", {column["key"] for column in columns})
        self.assertNotIn(f"custom:{container_field['key']}", {column["key"] for column in columns})

    def test_sparse_container_values_are_readable_on_all_types_and_survive_conversion(self):
        note, boolean = self._container_field(), self._container_field("boolean")
        ids = {kind: self._container(kind) for kind in ("vault", "box_set", "collection")}
        for container_type, container_id in ids.items():
            with self.subTest(container_type=container_type):
                result = self._set_container_values(container_id, {note["id"]: "Shelf A", boolean["key"]: False})
                self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
                values = self._set_container_values(container_id, {note["key"]: None}).get_json()["customValues"]
                self.assertEqual({row["key"]: row["value"] for row in values}, {boolean["key"]: False})
                detail = self.client.get(f"/api/next/containers/{container_id}").get_json()["detail"]
                self.assertEqual(detail["container"]["custom_values"], values)
        summary = {row["id"]: row for row in self.client.get("/api/next/containers").get_json()["items"]}
        self.assertTrue(all(summary[str(container_id)]["custom_values"] for container_id in ids.values()))
        with patch.object(next_app, "require_next_authenticated_user", return_value=self.actor):
            for target in ("box_set", "vault"):
                converted = self.client.patch(
                    f"/api/next/containers/{ids['vault']}", json={"containerType": target},
                )
                self.assertEqual(converted.status_code, 200, converted.get_data(as_text=True))
                self.assertIs(converted.get_json()["detail"]["container"]["custom_values"][0]["value"], False)
        with self.connect() as conn:
            # Barcode imports use the unscoped detail builder; it must not read values.
            self.assertNotIn("custom_values", next_app.container_detail_entity(conn, ids["box_set"])["container"])

    def test_library_snapshot_includes_local_container_values_without_exposing_unscoped_reads(self):
        field = self._container_field("number", syncToApps=False)
        matching, unset = self._container("box_set"), self._container("vault")
        result = self._set_container_values(matching, {field["key"]: 12})
        self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
        with patch.multiple(
            next_app,
            next_auth_effective_enabled=Mock(return_value=True),
            next_auth_current_user=Mock(return_value={"id": self.actor["id"]}),
            next_user_primary_role=Mock(return_value=self.actor["role"]),
            next_user_permission_keys=Mock(return_value=self.actor["permissions"]),
        ):
            response = self.client.get("/api/next/app/snapshot")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        snapshot = response.get_json()["snapshot"]
        with self.connect() as conn:
            unscoped = next_app.collection_dashboard_snapshot(conn)

        rows = {row["id"]: row for row in snapshot["containers"]}
        self.assertEqual(rows[str(matching)]["custom_values"], result.get_json()["customValues"])
        self.assertEqual(rows[str(unset)]["custom_values"], [])
        definition = next(row for row in snapshot["customFields"] if row["key"] == field["key"])
        self.assertEqual(definition["appliesTo"], ["container"])
        self.assertIs(definition["syncToApps"], False)
        public_row = next(row for row in unscoped["containers"] if str(row["id"]) == str(matching))
        self.assertNotIn("custom_values", public_row)
        with patch.object(next_app, "next_auth_effective_enabled", return_value=False):
            response = self.client.get("/api/next/app/snapshot")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        anonymous_snapshot = response.get_json()["snapshot"]
        self.assertIsNone(anonymous_snapshot["user"])
        self.assertEqual(anonymous_snapshot["containers"], snapshot["containers"])

    def test_an_archived_choice_stays_on_its_container_but_cannot_be_newly_assigned(self):
        field = self._container_field("select", options=[{"key": "a", "label": "A"}, {"key": "b", "label": "B"}])
        first, second = self._container(), self._container()
        self.assertEqual(self._set_container_values(first, {field["key"]: "a"}).status_code, 200)
        field_route = f"/api/next/admin/custom-fields/{field['id']}"
        options = [{**option, "archived": option["key"] == "a"} for option in field["options"]]
        self.assertEqual(self.client.patch(field_route, json={"options": options}).status_code, 200)
        unchanged = self._set_container_values(first, {field["key"]: "a"})
        self.assertEqual(unchanged.get_json()["customValues"][0]["value"], "a")
        rejected = self._set_container_values(second, {field["key"]: "a"})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("archived", rejected.get_json()["error"])
        usage = self.client.get(f"{field_route}/usage").get_json()
        self.assertEqual(usage["containerOptions"], {"a": 1, "b": 0})
        self.assertEqual(usage["options"], {"a": 0, "b": 0})

    def test_sync_uses_whole_sets_and_hides_unseen_container_values(self):
        first, second = sorted([self._container(), self._container()])
        note, boolean = self._container_field(), self._container_field("boolean")
        with self.connect() as conn:
            baseline = next_app.current_revision(conn)
        self._set_container_values(first, {note["key"]: "Private", boolean["key"]: True})
        self._set_container_values(second, {note["key"]: "Second"})
        self.client.patch(f"/api/next/admin/custom-fields/{boolean['id']}", json={"archived": True})
        paging_path = "/api/next/sync/bootstrap/container-custom-values"
        after = uuid.UUID(int=first.int - 1)
        first_page = self.client.get(f"{paging_path}?limit=1&after={after}").get_json()
        self.assertEqual(first_page["nextAfter"], str(first))
        self.assertFalse(first_page["done"])
        self.assertEqual(first_page["containerCustomValues"][0]["containerId"], str(first))
        self.assertEqual(len(first_page["containerCustomValues"][0]["values"]), 2)
        later = self.client.get(f"{paging_path}?after={first}").get_json()
        self.assertIn(str(second), [entry["containerId"] for entry in later["containerCustomValues"]])
        self.assertTrue(later["done"])
        self.assertIsNone(later["nextAfter"])
        boot = self.client.get("/api/next/sync/bootstrap?limit=1").get_json()
        self.assertFalse(boot["complete"])
        self.assertTrue(boot["collections"]["containerCustomValues"]["truncated"])
        self.assertEqual(boot["streamId"], first_page["streamId"])
        self.assertGreaterEqual(self.client.get("/api/next/sync/state?counts=1").get_json()["counts"]["containerCustomValues"], 2)
        private_actor = {**self.actor, "role": "member", "permissions": ["collection.view_own", "containers.edit"]}
        with patch.object(next_app, "require_any_next_permission", return_value=private_actor), \
             patch.object(next_app, "require_next_authenticated_user", return_value=private_actor):
            self.assertEqual(self._set_container_values(first, {note["key"]: "hidden"}).status_code, 404)
            self.assertEqual(self.client.get(f"/api/next/containers/{first}").status_code, 404)
            visible_ids = [row["id"] for row in self.client.get("/api/next/containers").get_json()["items"]]
            self.assertNotIn(str(first), visible_ids)
            hidden_page = self.client.get(paging_path).get_json()
            self.assertEqual(hidden_page["containerCustomValues"], [])
            hidden_delta = self.client.get(f"/api/next/sync/delta?since={baseline}&limit=1").get_json()
            self.assertEqual(hidden_delta["changes"], [])
            self.assertTrue(hidden_delta["hasMore"])
        manager_delta = self.client.get(f"/api/next/sync/delta?since={baseline}&limit=1").get_json()
        self.assertEqual(hidden_delta["nextSince"], manager_delta["nextSince"])
        self.assertTrue(any(change["entity_type"] == "container_custom_values" for change in manager_delta["changes"]))

    def test_native_mutations_reject_archived_fields_and_publish_last_clear(self):
        field, container_id = self._container_field(), self._container()
        client_id = f"{PREFIX}-{uuid.uuid4()}"

        def mutate(operation, **payload):
            result = self.client.post("/api/next/sync/mutations", json={
                "clientId": client_id, "mutations": [{
                    "clientMutationId": str(uuid.uuid4()), "entityType": "containerCustomValue",
                    "operation": operation, "payload": {"containerId": str(container_id), **payload},
                }],
            })
            self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
            return result.get_json()["results"][0]

        created = mutate(" upsert ", fieldId=field["id"], value="Mine")
        self.assertEqual(created["status"], "applied")
        self.assertEqual(created["customValues"][0]["value"], "Mine")
        field_route = f"/api/next/admin/custom-fields/{field['id']}"
        self.client.patch(field_route, json={"archived": True})
        self.assertIn("archived", mutate("delete", key=field["key"])["error"])
        self.client.patch(field_route, json={"archived": False})
        cleared = mutate("delete", key=field["key"])
        self.assertEqual(cleared["customValues"], [])
        delta = self.client.get(f"/api/next/sync/delta?since={cleared['revision'] - 1}").get_json()
        self.assertEqual(delta["changes"][0]["payload"]["entity"], {"containerId": str(container_id), "values": []})

    def test_functional_backup_merges_container_values_and_preserves_added_targets_for_old_v2(self):
        field, container_id = self._container_field("boolean"), self._container("box_set")
        self.client.patch(f"/api/next/admin/custom-fields/{field['id']}", json={"appliesTo": ["movie", "container"]})
        self._set_container_values(container_id, {field["key"]: False})
        with tempfile.TemporaryDirectory() as tmp, self.connect() as conn:
            data_dir = Path(tmp)
            archive = data_dir / "current.zip"
            export_functional_backup(conn, archive, data_dir=data_dir, scopes=["collection"])
            with conn.cursor() as cur:
                cur.execute("DELETE FROM container_custom_field_values WHERE container_id=%s", (container_id,))
            restore_functional_backup(conn, archive, data_dir=data_dir, mode="merge")
            values = next_app.custom_values_by_entity(conn, [container_id], target="container", actor=self.actor)
            self.assertIs(values[str(container_id)][0]["value"], False)

            old_archive = data_dir / "old.zip"
            tables = empty_tables()
            definitions = fetch_table_rows(conn, TABLE_SPEC_BY_NAME["custom_field_definitions"])
            old_definition = next(row for row in definitions if str(row["id"]) == field["id"])
            tables["custom_field_definitions"] = [next_app.json_ready({
                key: value for key, value in old_definition.items() if key != "applies_to"
            })]
            write_backup(old_archive, tables, omit_tables=["container_custom_field_values"])
            restore_functional_backup(conn, old_archive, data_dir=data_dir, mode="merge", scopes=["collection"])
            restored = next_app.custom_field_sync_entity(conn, uuid.UUID(field["id"]))
            self.assertEqual(restored["appliesTo"], ["movie", "container"])

    def test_creating_a_field_returns_it(self):
        field = self._field()
        self.assertTrue(field["id"])
        self.assertEqual(field["fieldType"], "text")
        self.assertIs(field["syncToApps"], True)

    def test_local_only_field_is_filtered_from_historical_and_current_app_sync(self):
        with self.connect() as conn:
            since = next_app.current_revision(conn)
        local = self._field()
        public = self._field()
        movie_id = str(self._movie())
        values_route = f"/api/next/movies/{movie_id}/custom-values"
        response = self.client.put(values_route, json={"values": {local["key"]: "private shelf"}})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        def mutate(operation, field, *, mutation_id=None):
            with patch.object(next_app, "require_next_authenticated_user", return_value=self.actor):
                response = self.client.post("/api/next/sync/mutations", json={
                    "clientId": PREFIX,
                    "mutations": [{
                        "clientMutationId": mutation_id or str(uuid.uuid4()),
                        "entityType": "movieCustomValue",
                        "operation": operation,
                        "payload": {"movieId": movie_id, "fieldId": field["id"], "value": "app edit"},
                    }],
                })
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["results"][0]

        def keys(result):
            return {value["key"] for value in result["customValues"]}

        mutation_id = str(uuid.uuid4())
        self.assertEqual(keys(mutate("upsert", public, mutation_id=mutation_id)), {local["key"], public["key"]})
        response = self.client.patch(
            f"/api/next/admin/custom-fields/{local['id']}", json={"syncToApps": False},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIs(response.get_json()["field"]["syncToApps"], False)

        replay = mutate("upsert", public, mutation_id=mutation_id)
        self.assertTrue(replay["replayed"])
        self.assertEqual(keys(replay), {public["key"]})
        self.assertEqual(keys(mutate("delete", public)), set())
        self.assertEqual(keys(mutate("upsert", public)), {public["key"]})
        for operation in ("upsert", "delete"):
            rejected = mutate(operation, local)
            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual(rejected["error"], "field is not synced")

        response = self.client.put(values_route, json={"values": {local["key"]: "server shelf"}})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(keys(response.get_json()), {local["key"], public["key"]})
        detail = self.client.get(f"/api/next/movies/{movie_id}").get_json()["detail"]
        self.assertEqual(
            {entry["key"]: entry["value"] for entry in detail["movie"]["custom_values"]}[local["key"]],
            "server shelf",
        )
        usage = self.client.get(f"/api/next/admin/custom-fields/{local['id']}/usage").get_json()
        self.assertEqual(usage["movies"], 1)

        response = self.client.get("/api/next/sync/bootstrap")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        payload = response.get_json()["payload"]
        definition = next(field for field in payload["customFields"] if field["id"] == local["id"])
        self.assertIs(definition["syncToApps"], False)
        bootstrap_values = next(row["values"] for row in payload["movieCustomValues"] if row["movieId"] == movie_id)
        self.assertEqual({entry["key"] for entry in bootstrap_values}, {public["key"]})

        response = self.client.get(f"/api/next/sync/delta?since={since}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        changes = response.get_json()["changes"]
        local_changes = [row for row in changes if row["entity_id"] == local["id"]]
        self.assertEqual(len(local_changes), 2)
        self.assertTrue(all(row["payload"]["entity"]["syncToApps"] is False for row in local_changes))
        sets = [row["payload"]["entity"]["values"] for row in changes if row["entity_id"] == movie_id]
        self.assertGreaterEqual(len(sets), 4)
        self.assertTrue(all(entry["fieldId"] != local["id"] for values in sets for entry in values))
        with self.connect() as conn:
            stored = conn.execute(
                "SELECT payload->'entity'->'values' AS values FROM sync_changes "
                "WHERE entity_type='movie_custom_values' AND entity_id=%s ORDER BY revision",
                (movie_id,),
            ).fetchall()
        self.assertTrue(any(entry["fieldId"] == local["id"] for entry in stored[0]["values"]))
        self.assertTrue(all(entry["fieldId"] != local["id"] for entry in stored[-1]["values"]))

        # A restore can remove a definition without erasing the sync log.
        with self.connect() as conn:
            conn.execute("DELETE FROM movie_custom_field_values WHERE field_id=%s", (public["id"],))
            conn.execute("DELETE FROM custom_field_definitions WHERE id=%s", (public["id"],))
        try:
            self.assertEqual(mutate("upsert", public, mutation_id=mutation_id)["customValues"], [])
            response = self.client.get(f"/api/next/sync/delta?since={since}")
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            changes = response.get_json()["changes"]
            self.assertTrue(all(
                row["payload"]["entity"]["values"] == []
                for row in changes if row["entity_type"] == "movie_custom_values"
                and row["entity_id"] == movie_id
            ))
        finally:
            with self.connect() as conn:
                conn.execute("DELETE FROM sync_changes WHERE entity_id=%s", (public["id"],))

    def test_local_only_values_are_available_to_import_export_and_backup(self):
        response = self.client.post("/api/next/admin/custom-fields", json={
            "name": f"{PREFIX} {uuid.uuid4().hex[:8]}", "fieldType": "text",
            "appliesTo": ["movie", "container"], "syncToApps": False,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        field = response.get_json()["field"]
        self.assertIs(field["syncToApps"], False)
        movie_id = self._movie()
        container_id = self._container()
        response = self._set_container_values(container_id, {field["key"]: "private box"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        with self.connect() as conn:
            filled, reasons = fill_movie_custom_values(
                conn, movie_id, {field["key"]: "imported shelf"}, fields=custom_field_definition_rows(conn),
            )
            self.assertEqual((filled, reasons), (1, []))

        with tempfile.TemporaryDirectory() as path, self.connect() as conn:
            directory = Path(path)
            archive = directory / "backup.zip"
            export_functional_backup(conn, archive, data_dir=directory, scopes=["collection"])
            with zipfile.ZipFile(archive) as saved:
                definitions = json.loads(saved.read("data/custom_field_definitions.json"))
                values = json.loads(saved.read("data/movie_custom_field_values.json"))
                container_values = json.loads(saved.read("data/container_custom_field_values.json"))
            definition = next(row for row in definitions if row["id"] == field["id"])
            self.assertIs(definition["sync_to_apps"], False)
            self.assertEqual(
                next(row["value_text"] for row in values if row["field_id"] == field["id"]),
                "imported shelf",
            )
            self.assertEqual(
                next(row["value_text"] for row in container_values if row["field_id"] == field["id"]),
                "private box",
            )
            spec = TABLE_SPEC_BY_NAME["custom_field_definitions"]
            legacy = {key: value for key, value in definition.items() if key != "sync_to_apps"}
            self.assertEqual(upsert_rows(conn, spec, [legacy]), {"inserted": 1, "skipped": 0})
            self.assertIs(next_app.custom_field_row(conn, field["id"])["sync_to_apps"], False)
            conn.execute("UPDATE custom_field_definitions SET sync_to_apps=true WHERE id=%s", (field["id"],))
            self.assertEqual(upsert_rows(conn, spec, [definition]), {"inserted": 1, "skipped": 0})
            self.assertIs(next_app.custom_field_row(conn, field["id"])["sync_to_apps"], False)

        with patch.object(next_app, "require_any_next_permission", return_value=self.actor):
            columns = self.client.get("/api/next/collection/export/columns")
        self.assertEqual(columns.status_code, 200, columns.get_data(as_text=True))
        self.assertIn(f"custom:{field['key']}", {column["key"] for column in columns.get_json()["columns"]})

    def test_bootstrap_pages_and_counts_skip_movies_with_only_local_values(self):
        local = self._field()
        shared = self._field()
        response = self.client.patch(
            f"/api/next/admin/custom-fields/{local['id']}", json={"syncToApps": False},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        def count_sets():
            response = self.client.get("/api/next/sync/state?counts=1")
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["counts"]["movieCustomValues"]

        before = count_sets()
        hidden_id = self._movie()
        visible_id = self._movie(uuid.UUID(int=hidden_id.int + 1))
        for owner, values in (
            (hidden_id, {local["key"]: "local only"}),
            (visible_id, {local["key"]: "hidden", shared["key"]: "visible"}),
        ):
            response = self.client.put(f"/api/next/movies/{owner}/custom-values", json={"values": values})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(count_sets(), before + 1)

        response = self.client.get("/api/next/sync/bootstrap/movie-custom-values", query_string={
            "after": str(uuid.UUID(int=hidden_id.int - 1)), "limit": 1,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        sets = response.get_json()["movieCustomValues"]
        self.assertEqual([entry["movieId"] for entry in sets], [str(visible_id)])
        self.assertEqual([entry["fieldId"] for entry in sets[0]["values"]], [shared["id"]])

    def test_toggling_republishes_the_whole_value_set_without_a_new_bootstrap(self):
        field = self._field(appliesTo=["movie", "container"])
        movie_id = str(self._movie())
        container_id = str(self._container("box_set"))
        field_route = f"/api/next/admin/custom-fields/{field['id']}"
        response = self.client.put(
            f"/api/next/movies/{movie_id}/custom-values", json={"values": {field["key"]: "private shelf"}},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        shared = self._container_field()
        response = self._set_container_values(container_id, {
            field["key"]: "private box",
            shared["key"]: "shared box",
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        for synced in (False, True):
            with self.subTest(synced=synced):
                with self.connect() as conn:
                    since = next_app.current_revision(conn)
                for _ in range(2):
                    response = self.client.patch(field_route, json={"syncToApps": synced})
                    self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                with self.connect() as conn:
                    jobs = conn.execute(
                        "SELECT id, payload FROM background_jobs "
                        "WHERE job_type='sync.catalog_republish' AND status='pending' AND payload->>'fieldId'=%s",
                        (field["id"],),
                    ).fetchall()
                    self.assertEqual(len(jobs), 1)
                    summary = process_sync_catalog_republish(jobs[0]["payload"], "custom-field-test")
                    self.assertEqual(summary["emitted"]["movie_custom_values"], 1)
                    self.assertEqual(summary["emitted"]["container_custom_values"], 1)
                    conn.execute("DELETE FROM background_jobs WHERE id=%s", (jobs[0]["id"],))

                response = self.client.get(f"/api/next/sync/delta?since={since}")
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                changes = response.get_json()["changes"]
                matching = [row for row in changes if row["entity_id"] in {field["id"], movie_id, container_id}]
                self.assertEqual([row["entity_type"] for row in matching], [
                    "custom_field", "custom_field", "movie_custom_values", "container_custom_values",
                ])
                values = matching[-2]["payload"]["entity"]["values"]
                self.assertEqual([row["value"] for row in values], ["private shelf"] if synced else [])
                values = matching[-1]["payload"]["entity"]["values"]
                self.assertEqual({row["value"] for row in values}, {
                    "private box", "shared box",
                } if synced else {"shared box"})

    def test_local_container_values_stay_off_every_app_sync_surface(self):
        local, shared = self._container_field(), self._container_field()
        hidden_id = self._container("vault")
        mixed_id = self._container("collection", container_id=uuid.UUID(int=hidden_id.int + 1))

        def native(operation, field, mutation_id=None):
            response = self.client.post("/api/next/sync/mutations", json={
                "clientId": PREFIX,
                "mutations": [{
                    "clientMutationId": mutation_id or str(uuid.uuid4()),
                    "entityType": "containerCustomValue",
                    "operation": operation,
                    "payload": {"containerId": str(mixed_id), "fieldId": field["id"], "value": "shared"},
                }],
            })
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["results"][0]

        def count_sets():
            response = self.client.get("/api/next/sync/state?counts=1")
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["counts"]["containerCustomValues"]

        def field_ids(values):
            return {entry["fieldId"] for entry in values}

        with self.connect() as conn:
            since = next_app.current_revision(conn)
        before = count_sets()
        for owner in (hidden_id, mixed_id):
            response = self._set_container_values(owner, {local["key"]: "local"})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        mutation_id = str(uuid.uuid4())
        self.assertEqual(field_ids(native("upsert", shared, mutation_id)["customValues"]), {
            local["id"], shared["id"],
        })
        self.assertEqual(count_sets(), before + 2)

        switched = self.client.patch(
            f"/api/next/admin/custom-fields/{local['id']}", json={"syncToApps": False},
        )
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        self.assertEqual(count_sets(), before + 1)
        replay = native("upsert", shared, mutation_id)
        self.assertTrue(replay["replayed"])
        self.assertEqual(field_ids(replay["customValues"]), {shared["id"]})
        self.assertEqual(native("delete", shared)["customValues"], [])
        self.assertEqual(field_ids(native("upsert", shared)["customValues"]), {shared["id"]})
        for operation in ("upsert", "delete"):
            result = native(operation, local)
            self.assertEqual((result["status"], result["error"]), ("rejected", "field is not synced"))

        response = self._set_container_values(mixed_id, {local["key"]: "still on the server"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(field_ids(response.get_json()["customValues"]), {local["id"], shared["id"]})

        response = self.client.get("/api/next/sync/bootstrap")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        payload = response.get_json()["payload"]
        definition = next(field for field in payload["customFields"] if field["id"] == local["id"])
        self.assertIs(definition["syncToApps"], False)
        sets = {row["containerId"]: row["values"] for row in payload["containerCustomValues"]}
        self.assertNotIn(str(hidden_id), sets)
        self.assertEqual(field_ids(sets[str(mixed_id)]), {shared["id"]})

        response = self.client.get("/api/next/sync/bootstrap/container-custom-values", query_string={
            "after": str(uuid.UUID(int=hidden_id.int - 1)), "limit": 1,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        sets = response.get_json()["containerCustomValues"]
        self.assertEqual([row["containerId"] for row in sets], [str(mixed_id)])
        self.assertEqual(field_ids(sets[0]["values"]), {shared["id"]})

        response = self.client.get(f"/api/next/sync/delta?since={since}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        sets = [row["payload"]["entity"]["values"] for row in response.get_json()["changes"]
                if row["entity_type"] == "container_custom_values"]
        self.assertGreaterEqual(len(sets), 5)
        self.assertTrue(all(local["id"] not in field_ids(values) for values in sets))

    def test_invalid_sync_flag_is_rejected(self):
        field = self._field()
        response = self.client.patch(
            f"/api/next/admin/custom-fields/{field['id']}", json={"syncToApps": "false"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "syncToApps must be a boolean")

    def test_creating_the_same_field_twice_returns_the_existing_one(self):
        """Re-creating is not a conflict: the key is a natural key on the name.

        That is what makes a create safe to retry from a phone that lost its
        connection mid-request, so the same name has to be sent twice here on
        purpose rather than through the randomising helper.
        """
        name = f"{PREFIX} {uuid.uuid4().hex[:8]}"
        first = self._field(name=name)
        response = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": name, "fieldType": "text"},
        )
        payload = response.get_json()
        self.assertFalse(payload["created"])
        self.assertEqual(payload["field"]["id"], first["id"])

    def test_renaming_a_field_does_not_need_a_name_on_every_patch(self):
        field = self._field()
        rename = self.client.patch(
            f"/api/next/admin/custom-fields/{field['id']}", json={"name": f"{PREFIX} rack"}
        )
        self.assertEqual(rename.status_code, 200, rename.get_data(as_text=True))
        archive = self.client.patch(
            f"/api/next/admin/custom-fields/{field['id']}", json={"archived": True}
        )
        self.assertEqual(archive.status_code, 200, archive.get_data(as_text=True))

    def test_setting_a_value_stores_it(self):
        """The regression: this route passed a movie id where an entity was due.

        `actor_can_edit_visible_movie` dereferences `movie["id"]` on its way in,
        so the request died with a TypeError before reaching any of the value
        handling -- for every user, whatever their permissions.
        """
        field = self._field()
        movie_id = self._movie()
        response = self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        values = {row["key"]: row["value"] for row in response.get_json()["customValues"]}
        self.assertEqual(values.get(field["key"]), "Shelf B")

    def test_clearing_a_value_removes_the_row(self):
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: ""}},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["customValues"], [])

    def test_sync_delete_retains_an_archived_value_until_the_field_is_restored(self):
        field = self._field()
        movie_id = self._movie()
        values_url = f"/api/next/movies/{movie_id}/custom-values"
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        self.assertEqual(self.client.put(values_url, json={"values": {field["key"]: "Shelf B"}}).status_code, 200)

        def delete_via_sync():
            with patch("app.backend.next_app.require_next_authenticated_user", return_value=self.actor):
                response = self.client.post(
                    "/api/next/sync/mutations",
                    json={
                        "clientId": PREFIX,
                        "mutations": [{
                            "clientMutationId": str(uuid.uuid4()),
                            "entityType": "movieCustomValue",
                            "operation": "delete",
                            "payload": {"movieId": str(movie_id), "fieldId": field["id"]},
                        }],
                    },
                )
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return response.get_json()["results"][0]

        self.assertEqual(self.client.patch(field_url, json={"archived": True}).status_code, 200)
        rejected = delete_via_sync()
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["error"], f"Custom field is archived: {field['key']}")
        self.assertEqual(self.client.get(f"{field_url}/usage").get_json()["movies"], 1)

        self.assertEqual(self.client.patch(field_url, json={"archived": False}).status_code, 200)
        applied = delete_via_sync()
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["changed"], 1)
        self.assertEqual(applied["customValues"], [])

    def test_a_stored_value_comes_back_on_the_detail_payload_the_edit_form_reads(self):
        """The round trip, not just the write.

        The write always worked. What did not was reading it back: the edit form
        looked for `detail.customValues`, and the detail payload attaches
        `detail.movie.custom_values`. Every input rendered empty, an empty input
        is sent as a null, and a null deletes the row -- so saving a film for
        any unrelated reason erased its custom values.

        Asserting the payload key here and the accessor in
        `test_next_custom_fields_ui.py` is deliberate: a rename on either side
        alone would restore exactly the same silence.
        """
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.get(f"/api/next/movies/{movie_id}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        detail = response.get_json()["detail"]
        self.assertNotIn("customValues", detail)
        values = {row["key"]: row["value"] for row in detail["movie"]["custom_values"]}
        self.assertEqual(values.get(field["key"]), "Shelf B")

    def test_a_value_on_a_missing_movie_is_a_404(self):
        field = self._field()
        response = self.client.put(
            f"/api/next/movies/{uuid.uuid4()}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        self.assertEqual(response.status_code, 404, response.get_data(as_text=True))

    def test_usage_counts_the_films_holding_a_value(self):
        field = self._field()
        movie_id = self._movie()
        self.client.put(
            f"/api/next/movies/{movie_id}/custom-values",
            json={"values": {field["key"]: "Shelf B"}},
        )
        response = self.client.get(f"/api/next/admin/custom-fields/{field['id']}/usage")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["movies"], 1)

    def test_option_keys_are_permanent_and_usage_counts_include_archived_choices(self):
        field = self._field("select", options=["pending", "done"])
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        movie_url = f"/api/next/movies/{self._movie()}/custom-values"
        self.assertEqual(self.client.put(movie_url, json={"values": {field["key"]: "done"}}).status_code, 200)

        for options, missing in ((["pending"], "done"), (["done"], "pending")):
            with self.subTest(missing=missing):
                rejected = self.client.patch(field_url, json={"options": options})
                self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))
                self.assertIn(f"option removed: {missing}; archive it instead", rejected.get_data(as_text=True))

        options = [
            {"key": "pending", "label": "Pending"},
            {"key": "done", "label": "Completed", "archived": True},
            {"key": "review", "label": "In review"},
        ]
        archive = self.client.patch(field_url, json={"options": options})
        self.assertEqual(archive.status_code, 200, archive.get_data(as_text=True))
        self.assertEqual(archive.get_json()["field"]["options"][1], options[1])
        usage = self.client.get(f"{field_url}/usage").get_json()
        self.assertEqual(usage["movies"], 1)
        self.assertEqual(usage["options"], {"pending": 0, "done": 1, "review": 0})

        retained = self.client.put(movie_url, json={"values": {field["key"]: "done"}})
        self.assertEqual(retained.status_code, 200, retained.get_data(as_text=True))
        self.assertEqual(retained.get_json()["customValues"][0]["value"], "done")
        new_movie_url = f"/api/next/movies/{self._movie()}/custom-values"
        rejected = self.client.put(new_movie_url, json={"values": {field["key"]: "done"}})
        self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))
        self.assertIn("option is archived: done", rejected.get_data(as_text=True))
        options[1]["archived"] = False
        self.assertEqual(self.client.patch(field_url, json={"options": options}).status_code, 200)
        self.assertEqual(self.client.put(new_movie_url, json={"values": {field["key"]: "done"}}).status_code, 200)

    def test_a_select_field_needs_a_live_option_when_created_or_restored(self):
        options = [{"key": "done", "archived": True}]
        rejected_create = self.client.post(
            "/api/next/admin/custom-fields",
            json={"name": f"{PREFIX} all archived", "fieldType": "select", "options": options},
        )
        self.assertEqual(rejected_create.status_code, 400, rejected_create.get_data(as_text=True))
        field = self._field("select", options=["done"])
        field_url = f"/api/next/admin/custom-fields/{field['id']}"
        self.assertEqual(self.client.patch(field_url, json={"options": options}).status_code, 400)
        self.assertEqual(
            self.client.patch(field_url, json={"options": options, "archived": True}).status_code, 200
        )
        self.assertEqual(self.client.patch(field_url, json={"archived": False}).status_code, 400)
        options[0]["archived"] = False
        self.assertEqual(
            self.client.patch(field_url, json={"options": options, "archived": False}).status_code, 200
        )

    def test_a_legacy_unknown_value_can_be_kept_but_not_assigned_to_another_film(self):
        field = self._field("select", options=["pending"])
        movie_id = self._movie()
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movie_custom_field_values (movie_id, field_id, value_text) VALUES (%s, %s, %s)",
                (movie_id, field["id"], "removed"),
            )
        body = {"values": {field["key"]: "removed"}}
        retained = self.client.put(f"/api/next/movies/{movie_id}/custom-values", json=body)
        self.assertEqual(retained.status_code, 200, retained.get_data(as_text=True))
        self.assertEqual(retained.get_json()["customValues"][0]["value"], "removed")
        rejected = self.client.put(f"/api/next/movies/{self._movie()}/custom-values", json=body)
        self.assertEqual(rejected.status_code, 400, rejected.get_data(as_text=True))

    def test_rating_a_film_stores_the_score(self):
        movie_id = self._movie()
        response = self.client.put(f"/api/next/movies/{movie_id}/rating", json={"score": 8.5})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()

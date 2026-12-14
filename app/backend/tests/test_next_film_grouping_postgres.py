"""Series suggestions and edition Vaults against PostgreSQL.

The rules themselves are in test_next_film_grouping. These tests cover what only
the database can show: what gets written, what reaches the apps through sync,
and that nothing is grouped twice. The CI database is shared with other modules,
so every assertion is about this module's own films.
"""

import contextlib
import os
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None
    dict_row = None
    Jsonb = None

try:
    from app.backend import next_app as na
    from app.backend import next_film_grouping_store as store
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"app", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        import next_app as na
        import next_film_grouping_store as store
    except ModuleNotFoundError as inner:
        if inner.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
            raise
        na = None
        store = None

DATABASE_URL = os.environ.get("DATABASE_URL")
HAVE_DATABASE = bool(DATABASE_URL and psycopg is not None and na is not None)
SUGGESTIONS = "/api/next/collection-suggestions"
VAULTS = "/api/next/edition-vaults"


def _tmdb_id():
    return str(10_000_000 + uuid.uuid4().int % 80_000_000)


@unittest.skipUnless(HAVE_DATABASE, "PostgreSQL test database is not configured")
class FilmGroupingPostgresTests(unittest.TestCase):
    def setUp(self):
        self.client = na.app.test_client()
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.prefix = f"grouping-{uuid.uuid4().hex[:8]}"
        self.film_ids = []
        self.series_ids = []
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO users (username) VALUES (%s) RETURNING id", (f"{self.prefix}-owner",))
            self.owner_id = str(cur.fetchone()["id"])
        self.addCleanup(self._cleanup)

    # -- helpers -------------------------------------------------------------

    def _cleanup(self):
        with self.db.cursor() as cur:
            cur.execute(
                "DELETE FROM containers WHERE id IN (SELECT container_id FROM container_identifiers"
                " WHERE identifier = ANY(%s))",
                (self.film_ids + self.series_ids,),
            )
            cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{self.prefix}%",))
            cur.execute("DELETE FROM tmdb_film_series WHERE film_id = ANY(%s)", (self.film_ids,))
            cur.execute("DELETE FROM series_suggestion_answers WHERE user_id = %s", (self.owner_id,))
            cur.execute("DELETE FROM app_settings WHERE key = %s", (store.SETTING_KEY,))
            cur.execute("DELETE FROM users WHERE id = %s", (self.owner_id,))

    @contextlib.contextmanager
    def actor(self, role="owner", permissions=("*",)):
        who = {"id": self.owner_id, "username": f"{self.prefix}-{role}"}
        with patch.object(na, "next_auth_effective_enabled", return_value=True), patch.object(
            na, "next_auth_current_user", side_effect=lambda *_a, **_k: dict(who)
        ), patch.object(na, "next_user_primary_role", return_value=role), patch.object(
            na, "next_user_permission_keys", return_value=set(permissions)
        ):
            yield

    def film(self, series_id=None):
        film_id = _tmdb_id()
        self.film_ids.append(film_id)
        if series_id:
            with self.db.cursor() as cur:
                cur.execute(
                    "INSERT INTO tmdb_film_series (film_id, series_id, series_name, checked_at, retry_after)"
                    " VALUES (%s, %s, %s, now(), now() + interval '1 day')",
                    (film_id, series_id, f"{self.prefix} Collection"),
                )
        return film_id

    def series(self):
        series_id = _tmdb_id()
        self.series_ids.append(series_id)
        return series_id

    def disc(self, film_id, medium="Blu-ray"):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (public_id, title, format, metadata) VALUES (%s, %s, %s, %s) RETURNING id",
                (
                    f"{self.prefix}-{uuid.uuid4().hex[:8]}",
                    f"{self.prefix} {film_id}",
                    medium,
                    Jsonb({"tmdb_id": film_id}),
                ),
            )
            return str(cur.fetchone()["id"])

    def containers_of(self, identifier):
        with self.db.cursor() as cur:
            cur.execute(
                "SELECT c.id, c.container_type, c.metadata FROM containers c"
                " JOIN container_identifiers ci ON ci.container_id = c.id"
                " WHERE ci.identifier = %s AND c.deleted_at IS NULL",
                (identifier,),
            )
            return cur.fetchall()

    def members(self, container_id):
        with self.db.cursor() as cur:
            cur.execute("SELECT movie_id FROM container_movies WHERE container_id = %s", (container_id,))
            return {str(row["movie_id"]) for row in cur.fetchall()}

    def items(self, collection_id):
        with self.db.cursor() as cur:
            cur.execute("SELECT item_id FROM collection_items WHERE collection_id = %s", (collection_id,))
            return {str(row["item_id"]) for row in cur.fetchall()}

    def announced(self, container_id):
        with self.db.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT entity_type FROM sync_changes WHERE entity_id = %s", (str(container_id),)
            )
            return {row["entity_type"] for row in cur.fetchall()}

    def run_automatic(self):
        with patch.object(store, "QUIET_SECONDS", 0), self.db.transaction():
            return store.run_automatic_grouping(na, self.db)

    def suggestion(self, series_id):
        with self.actor():
            payload = self.client.get(SUGGESTIONS).get_json()
        return next((item for item in payload["suggestions"] if item["seriesId"] == series_id), None)

    # -- edition Vaults --------------------------------------------------------

    def test_the_setting_is_off_by_default_and_only_an_admin_changes_it(self):
        with self.actor("collection_manager", ("containers.edit",)):
            status = self.client.get(VAULTS).get_json()
            self.assertFalse(status["enabled"])
            self.assertFalse(status["canChange"])
            self.assertEqual(self.client.put(VAULTS, json={"enabled": True}).status_code, 403)

    def test_preview_then_apply_makes_one_vault_that_reaches_the_apps(self):
        film_id = self.film()
        discs = {self.disc(film_id, "4K UHD"), self.disc(film_id)}
        with self.actor():
            groups = self.client.get(f"{VAULTS}/preview").get_json()["groups"]
            self.assertEqual([g["action"] for g in groups if g["filmId"] == film_id], ["create"])
            applied = self.client.post(f"{VAULTS}/apply", json={"filmIds": [film_id]})
            self.assertEqual(applied.status_code, 200, applied.get_json())
            again = self.client.post(f"{VAULTS}/apply", json={"filmIds": [film_id]})
        self.assertEqual(again.status_code, 409, again.get_json())
        [vault] = self.containers_of(film_id)
        self.assertEqual(vault["container_type"], "vault")
        self.assertEqual(vault["metadata"]["identifier_type"], "edition_film")
        self.assertEqual(self.members(vault["id"]), discs)
        self.assertEqual(self.announced(vault["id"]), {"container", "container_membership"})

    def test_switching_on_groups_only_new_discs_and_respects_a_removal(self):
        old_film = self.film()
        self.disc(old_film)
        self.disc(old_film)
        with self.actor():
            self.assertEqual(self.client.put(VAULTS, json={"enabled": True}).status_code, 200)
        new_film = self.film()
        first, second = self.disc(new_film), self.disc(new_film, "DVD")
        self.run_automatic()
        self.assertEqual(self.containers_of(old_film), [])
        [vault] = self.containers_of(new_film)
        self.assertEqual(self.members(vault["id"]), {first, second})

        with self.db.cursor() as cur:
            cur.execute("DELETE FROM container_movies WHERE container_id = %s AND movie_id = %s", (vault["id"], second))
        self.run_automatic()
        self.assertEqual(self.members(vault["id"]), {first})
        self.assertEqual(len(self.containers_of(new_film)), 1)

    def server_vault(self):
        film_id = self.film()
        self.disc(film_id)
        self.disc(film_id)
        with self.actor():
            self.client.post(f"{VAULTS}/apply", json={"filmIds": [film_id]})
        [vault] = self.containers_of(film_id)
        return film_id, vault

    def upload_vault(self, film_id, title):
        with self.db.transaction():
            return na.apply_sync_mutation(
                self.db,
                client_id=f"{self.prefix}-phone",
                mutation={
                    "clientMutationId": uuid.uuid4().hex,
                    "clientEntityId": str(uuid.uuid4()),
                    "entityType": "container",
                    "operation": "upsert",
                    "payload": {
                        "containerType": "vault",
                        "title": title,
                        "metadata": {"identifier_type": "edition_film", "identifier": film_id},
                    },
                },
            )

    def test_a_standalone_vault_adopts_the_server_vault_on_upload(self):
        film_id, vault = self.server_vault()
        result = self.upload_vault(film_id, f"{self.prefix} {film_id}".upper())
        self.assertEqual(str(result["entityId"]), str(vault["id"]))
        self.assertEqual(len(self.containers_of(film_id)), 1)

    def test_a_vault_with_a_different_title_is_not_merged(self):
        """Sync contract 2b rung 3 checks the title as well as the identifier."""
        film_id, vault = self.server_vault()
        result = self.upload_vault(film_id, f"{self.prefix} another film")
        self.assertNotEqual(str(result["entityId"]), str(vault["id"]))

    # -- series suggestions ----------------------------------------------------

    def test_accepting_creates_the_collection_and_later_films_are_offered(self):
        series_id = self.series()
        first = self.disc(self.film(series_id))
        self.assertIsNone(self.suggestion(series_id))
        second_film = self.film(series_id)
        second = self.disc(second_film)

        offered = self.suggestion(series_id)
        self.assertEqual(offered["kind"], "create")
        film_ids = [film["filmId"] for film in offered["films"]]
        with self.actor():
            accepted = self.client.post(f"{SUGGESTIONS}/{series_id}/accept", json={"filmIds": film_ids})
        self.assertEqual(accepted.status_code, 200, accepted.get_json())
        [collection] = self.containers_of(series_id)
        self.assertEqual(collection["container_type"], "collection")
        self.assertEqual(self.items(collection["id"]), {first, second})
        self.assertEqual(self.announced(collection["id"]), {"container", "container_membership"})
        self.assertIsNone(self.suggestion(series_id))

        third_film = self.film(series_id)
        self.disc(third_film)
        offered = self.suggestion(series_id)
        self.assertEqual(offered["kind"], "add")
        self.assertEqual([film["filmId"] for film in offered["films"]], [third_film])

        with self.actor():
            dismissed = self.client.post(
                f"{SUGGESTIONS}/{series_id}/dismiss", json={"kind": "add", "filmIds": [third_film]}
            )
        self.assertEqual(dismissed.status_code, 200, dismissed.get_json())
        self.assertIsNone(self.suggestion(series_id))


if __name__ == "__main__":
    unittest.main()

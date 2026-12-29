"""Series and Vault suggestions against PostgreSQL.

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
    from app.backend.next_plugins.tmdb import plugin as tmdb_plugin
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"app", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        import next_app as na
        import next_film_grouping_store as store
        from next_plugins.tmdb import plugin as tmdb_plugin
    except ModuleNotFoundError as inner:
        if inner.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
            raise
        na = None
        store = None
        tmdb_plugin = None

DATABASE_URL = os.environ.get("DATABASE_URL")
HAVE_DATABASE = bool(DATABASE_URL and psycopg is not None and na is not None)
SUGGESTIONS = "/api/next/collection-suggestions"
VAULTS = "/api/next/vault-suggestions"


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
            cur.execute("DELETE FROM tmdb_series_films WHERE series_id = ANY(%s)", (self.series_ids,))
            cur.execute("DELETE FROM series_suggestion_answers WHERE user_id = %s", (self.owner_id,))
            cur.execute("DELETE FROM edition_vault_answers WHERE user_id = %s", (self.owner_id,))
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

    def suggestion(self, series_id):
        with self.actor():
            payload = self.client.get(SUGGESTIONS).get_json()
        return next((item for item in payload["suggestions"] if item["seriesId"] == series_id), None)

    # -- Vault suggestions -----------------------------------------------------

    def vault_suggestion(self, film_id):
        with self.actor():
            payload = self.client.get(VAULTS).get_json()
        return next((item for item in payload["suggestions"] if item["filmId"] == film_id), None)

    def answer(self, what, film_id):
        with self.actor():
            return self.client.post(f"{VAULTS}/{what}", json={"ids": [f"film:{film_id}"]})

    def item_rows(self, collection_id):
        with self.db.cursor() as cur:
            cur.execute(
                "SELECT item_type, item_id, sort_order FROM collection_items WHERE collection_id = %s"
                " ORDER BY sort_order, created_at",
                (collection_id,),
            )
            return [(row["item_type"], str(row["item_id"]), row["sort_order"]) for row in cur.fetchall()]

    def test_accepting_makes_one_vault_that_reaches_the_apps(self):
        film_id = self.film()
        discs = {self.disc(film_id, "4K UHD"), self.disc(film_id)}
        self.assertEqual(self.vault_suggestion(film_id)["action"], "create")
        applied = self.answer("accept", film_id)
        self.assertEqual(applied.status_code, 200, applied.get_json())
        self.assertEqual(self.answer("accept", film_id).status_code, 409)
        [vault] = self.containers_of(film_id)
        self.assertEqual(vault["container_type"], "vault")
        self.assertIs(vault["metadata"]["edition_vault"], True)
        self.assertEqual(self.members(vault["id"]), discs)
        self.assertEqual(self.announced(vault["id"]), {"container", "container_membership"})

    def test_the_vault_takes_the_discs_place_and_gives_it_back(self):
        film_id = self.film()
        discs = [self.disc(film_id), self.disc(film_id, "DVD")]
        other = self.disc(self.film())
        collection = self.container("collection")
        with self.db.cursor() as cur:
            for order, movie_id in ((1, discs[0]), (2, other), (3, discs[1])):
                cur.execute(
                    "INSERT INTO collection_items (collection_id, item_type, item_id, sort_order)"
                    " VALUES (%s, 'movie', %s, %s)",
                    (collection, movie_id, order),
                )
        self.assertEqual(self.answer("accept", film_id).status_code, 200)
        [vault] = self.containers_of(film_id)
        self.assertEqual(self.item_rows(collection), [("vault", str(vault["id"]), 1), ("movie", other, 2)])

        with self.actor():
            removed = self.client.delete(f"/api/next/containers/{vault['id']}")
        self.assertEqual(removed.status_code, 200, removed.get_json())
        self.assertEqual({item for _, item, _ in self.item_rows(collection)}, {*discs, other})
        # Taken apart by hand: not asked again, until another disc arrives.
        self.assertIsNone(self.vault_suggestion(film_id))
        self.disc(film_id, "4K UHD")
        self.assertEqual(len(self.vault_suggestion(film_id)["discs"]), 3)

    def test_no_is_remembered_and_the_switch_hides_everything(self):
        film_id = self.film()
        self.disc(film_id)
        self.disc(film_id)
        self.assertEqual(self.answer("dismiss", film_id).status_code, 200)
        self.assertIsNone(self.vault_suggestion(film_id))
        self.disc(film_id)
        self.assertIsNotNone(self.vault_suggestion(film_id))
        with self.db.transaction():
            na.set_app_user_preferences(self.db, self.owner_id, {"suggest_duplicate_vaults": False})
        self.assertIsNone(self.vault_suggestion(film_id))
        with self.actor():
            self.assertFalse(self.client.get(VAULTS).get_json()["enabled"])
            self.assertTrue(self.client.get(f"{VAULTS}?vaults=1").get_json()["enabled"])

    def server_vault(self):
        film_id = self.film()
        self.disc(film_id)
        self.disc(film_id)
        self.answer("accept", film_id)
        [vault] = self.containers_of(film_id)
        return film_id, vault

    def upload_vault(self, film_id, title):
        with self.db.transaction():
            return na.apply_sync_mutation(
                self.db,
                client_id=f"{self.prefix}-phone",
                actor={"id": self.owner_id, "role": "owner"},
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

    # -- missing films -----------------------------------------------------------

    def tmdb(self, *film_ids):
        """TMDB, answering that these films make up any series asked for."""
        calls = []

        def fetch(series_id):
            calls.append(series_id)
            films = [
                {"filmId": film_id, "title": f"{self.prefix} part {film_id}", "releaseDate": f"{1990 + n}-01-01", "posterUrl": ""}
                for n, film_id in enumerate(film_ids)
            ]
            return {"status": "ok", "result": {"status": "hit", "films": films}}

        patcher = patch.object(store, "tmdb_series_films_fetcher", return_value=fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def series_collection(self, series_id, count=2):
        film_ids = [self.film(series_id) for _ in range(count)]
        for film_id in film_ids:
            self.disc(film_id)
        with self.actor():
            accepted = self.client.post(f"{SUGGESTIONS}/{series_id}/accept", json={"filmIds": film_ids}).get_json()
        return film_ids, accepted["containerId"]

    def missing(self, container_id):
        with self.actor():
            answer = self.client.get(f"/api/next/containers/{container_id}/missing-films")
        self.assertEqual(answer.status_code, 200, answer.get_json())
        return answer.get_json()

    def test_a_collection_shows_what_is_missing_and_stores_nothing(self):
        series_id = self.series()
        (first, second), collection_id = self.series_collection(series_id)
        absent = self.film()
        calls = self.tmdb(first, absent, second)
        with self.db.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM movies")
            before = cur.fetchone()["n"]

        found = self.missing(collection_id)
        self.assertEqual((found["state"], found["ownedCount"], found["totalCount"]), ("ok", 2, 3))
        [film] = found["missing"]
        self.assertEqual((film["filmId"], film["year"], film["onWishlist"]), (absent, "1991", False))
        with self.db.cursor() as cur:
            cur.execute("SELECT id FROM movies WHERE metadata->>'tmdb_id' = %s", (first,))
            self.assertEqual(film["afterItemId"], str(cur.fetchone()["id"]))
            cur.execute("SELECT count(*) AS n FROM movies")
            self.assertEqual(cur.fetchone()["n"], before)
        self.assertEqual(len(self.items(collection_id)), 2)

        with self.actor():
            body = {"title": film["title"], "year": film["year"], "tmdbId": absent, "tmdbMediaType": "movie"}
            statuses = [self.client.post("/api/next/lists/wishlist", json=body).status_code for _ in range(2)]
        self.assertEqual(statuses, [201, 200])
        self.assertTrue(self.missing(collection_id)["missing"][0]["onWishlist"])
        # Asked once; the rest came from the cache.
        self.assertEqual(calls, [series_id])

    def test_a_box_set_is_shown_as_its_films_in_series_order(self):
        series_id = self.series()
        first, second, third, absent = (self.film(series_id) for _ in range(4))
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM tmdb_film_series WHERE film_id = %s", (absent,))
            boxed = [self.disc(third), self.disc(first)]
            # As a box set import leaves it: no TMDB id and no year.
            cur.execute(
                "INSERT INTO movies (public_id, title, metadata) VALUES (%s, %s, '{}') RETURNING id",
                (f"{self.prefix}-stub", f"{self.prefix} part {second}"),
            )
            boxed.append(str(cur.fetchone()["id"]))
            ids = {}
            for kind in ("box_set", "collection"):
                cur.execute(
                    "INSERT INTO containers (public_id, container_type, title) VALUES (%s, %s, %s) RETURNING id",
                    (f"{self.prefix}-{kind}", kind, f"{self.prefix} {kind}"),
                )
                ids[kind] = str(cur.fetchone()["id"])
                self.addCleanup(self.db.execute, "DELETE FROM containers WHERE id = %s", (ids[kind],))
            for n, movie_id in enumerate(boxed):
                cur.execute(
                    "INSERT INTO container_movies (container_id, movie_id, sort_order) VALUES (%s, %s, %s)",
                    (ids["box_set"], movie_id, n),
                )
            cur.execute(
                "INSERT INTO container_identifiers (container_id, provider_id, identifier_type, identifier)"
                " VALUES (%s, 'tmdb', 'collection_id', %s)",
                (ids["collection"], series_id),
            )
            cur.execute(
                "INSERT INTO collection_items (collection_id, item_type, item_id, sort_order) VALUES (%s, 'box_set', %s, 1)",
                (ids["collection"], ids["box_set"]),
            )
        self.tmdb(first, second, absent, third)

        found = self.missing(ids["collection"])
        self.assertEqual((found["ownedCount"], found["totalCount"]), (3, 4))
        self.assertEqual(
            [(film["filmId"], film["owned"], [copy["movieId"] for copy in film["copies"]]) for film in found["films"]],
            [(first, True, [boxed[1]]), (second, True, [boxed[2]]), (absent, False, []), (third, True, [boxed[0]])],
        )
        [stub] = found["films"][1]["copies"]
        self.assertEqual(stub["year"], "1991")
        self.assertEqual(
            stub["partOf"],
            {"id": ids["box_set"], "containerType": "box_set", "title": f"{self.prefix} box_set"},
        )
        self.assertEqual((found["others"], found["emptyItemIds"]), ([], []))

    def test_a_suggestion_carries_the_missing_films_once_looked_up(self):
        series_id = self.series()
        film_ids = [self.film(series_id), self.film(series_id)]
        for film_id in film_ids:
            self.disc(film_id)
        absent = self.film()
        self.assertNotIn("missing", self.suggestion(series_id))
        self.assertIn(series_id, store.series_to_look_up(self.db, limit=10_000))
        store.store_series_films(
            self.db,
            series_id,
            {"films": [{"filmId": f, "title": f, "releaseDate": "2000-01-01", "posterUrl": ""} for f in [*film_ids, absent]]},
        )
        offered = self.suggestion(series_id)
        self.assertEqual((offered["ownedCount"], offered["totalCount"]), (2, 3))
        self.assertEqual([film["filmId"] for film in offered["missing"]], [absent])
        self.assertNotIn(series_id, store.series_to_look_up(self.db, limit=10_000))

    def test_the_switch_hides_suggestions_and_missing_films_for_one_user(self):
        series_id = self.series()
        film_ids, collection_id = self.series_collection(series_id)
        self.tmdb(*film_ids)
        self.disc(self.film(series_id))
        self.assertIsNotNone(self.suggestion(series_id))
        with self.db.transaction():
            na.set_app_user_preferences(self.db, self.owner_id, {"film_series_enabled": False})
        self.assertIsNone(self.suggestion(series_id))
        self.assertEqual(self.missing(collection_id)["state"], "off")
        self.assertEqual(len(self.containers_of(series_id)), 1)

    def test_a_device_with_its_own_switch_on_still_reads_them(self):
        series_id = self.series()
        film_ids, collection_id = self.series_collection(series_id)
        self.tmdb(*film_ids)
        self.disc(self.film(series_id))
        self.switch_series(False)
        with self.actor():
            offered = self.client.get(f"{SUGGESTIONS}?filmSeries=1").get_json()
            missing = self.client.get(f"/api/next/containers/{collection_id}/missing-films?filmSeries=1").get_json()
        self.assertTrue(offered["enabled"])
        self.assertIn(series_id, [item["seriesId"] for item in offered["suggestions"]])
        self.assertEqual(missing["state"], "ok")
        self.assertEqual(self.missing(collection_id)["state"], "off")

    def switch_series(self, on):
        with self.db.transaction():
            na.set_app_user_preferences(self.db, self.owner_id, {"film_series_enabled": on})

    def library(self):
        """The ids of the containers in the library, and of those that hold something."""
        with self.actor():
            answer = self.client.get("/api/next/app/snapshot")
        self.assertEqual(answer.status_code, 200, answer.get_json())
        snapshot = answer.get_json()["snapshot"]
        return (
            {str(item["id"]) for item in snapshot["containers"]},
            {str(row["container_id"]) for row in snapshot["containerMembership"]},
            snapshot["counts"]["containers"],
        )

    def container(self, kind, series_id=None):
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO containers (public_id, container_type, title) VALUES (%s, %s, %s) RETURNING id",
                (f"{self.prefix}-{uuid.uuid4().hex[:8]}", kind, f"{self.prefix} {kind}"),
            )
            container_id = str(cur.fetchone()["id"])
            self.addCleanup(self.db.execute, "DELETE FROM containers WHERE id = %s", (container_id,))
            if series_id:
                cur.execute(
                    "INSERT INTO container_identifiers (container_id, provider_id, identifier_type, identifier)"
                    " VALUES (%s, 'tmdb', 'collection_id', %s)",
                    (container_id, series_id),
                )
        return container_id

    def metadata_of(self, container_id):
        with self.db.cursor() as cur:
            cur.execute("SELECT metadata FROM containers WHERE id = %s", (container_id,))
            return cur.fetchone()["metadata"]

    def test_switched_off_the_library_shows_box_sets_instead_of_the_series(self):
        series_id = self.series()
        _, suggested = self.series_collection(series_id)
        own = self.container("collection", self.series())
        box_set = self.container("box_set")
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO container_movies (container_id, movie_id, sort_order) VALUES (%s, %s, 1)",
                (box_set, self.disc(self.film())),
            )
            for collection_id in (suggested, own):
                cur.execute(
                    "INSERT INTO collection_items (collection_id, item_type, item_id, sort_order)"
                    " VALUES (%s, 'box_set', %s, 9)",
                    (collection_id, box_set),
                )
        everything = {suggested, own, box_set}
        listed, holding, count = self.library()
        self.assertLessEqual(everything, listed)
        self.assertLessEqual(everything, holding)

        self.switch_series(False)
        listed, holding, count_off = self.library()
        self.assertEqual(everything & listed, {own, box_set})
        self.assertEqual(everything & holding, {own, box_set})
        self.assertLess(count_off, count)
        self.assertEqual(len(self.containers_of(series_id)), 1)

        self.switch_series(True)
        self.assertEqual(self.library(), (listed | {suggested}, holding | {suggested}, count))

    def test_an_edit_or_an_app_does_not_change_how_a_collection_came_to_be(self):
        _, suggested = self.series_collection(self.series())
        own = self.container("collection")
        with self.actor():
            edited = self.client.patch(f"/api/next/containers/{suggested}", json={"metadata": {"note": "x"}})
        self.assertEqual(edited.status_code, 200, edited.get_json())
        self.assertIs(self.metadata_of(suggested)["series_suggested"], True)
        for container_id, metadata in ((suggested, {}), (own, {"series_suggested": True})):
            with self.db.transaction():
                na.apply_sync_mutation(
                    self.db,
                    client_id=f"{self.prefix}-phone",
                    actor={"id": self.owner_id, "role": "owner"},
                    mutation={
                        "clientMutationId": uuid.uuid4().hex,
                        "entityId": container_id,
                        "entityType": "container",
                        "operation": "upsert",
                        "payload": {"title": f"{self.prefix} renamed", "metadata": metadata},
                    },
                )
        self.assertIs(self.metadata_of(suggested)["series_suggested"], True)
        self.assertNotIn("series_suggested", self.metadata_of(own))

    def test_an_app_says_that_it_made_the_collection_from_a_suggestion(self):
        series_id = self.series()
        with self.db.transaction():
            na.apply_sync_mutation(
                self.db,
                client_id=f"{self.prefix}-phone",
                actor={"id": self.owner_id, "role": "owner"},
                mutation={
                    "clientMutationId": uuid.uuid4().hex,
                    "clientEntityId": str(uuid.uuid4()),
                    "entityType": "container",
                    "operation": "upsert",
                    "payload": {
                        "containerType": "collection",
                        "title": f"{self.prefix} phone",
                        "metadata": {
                            "identifier_type": "collection_id",
                            "identifier": series_id,
                            "series_suggested": True,
                        },
                    },
                },
            )
        [collection] = self.containers_of(series_id)
        self.assertIs(collection["metadata"]["series_suggested"], True)

    def test_collections_from_before_the_marker_are_told_apart_once(self):
        _, suggested = self.series_collection(self.series())
        own = self.container("collection", self.series())
        with self.db.cursor() as cur:
            cur.execute("UPDATE containers SET metadata = metadata - 'series_suggested' WHERE id = %s", (suggested,))
            cur.execute("DELETE FROM sync_changes WHERE entity_id = %s", (suggested,))
        with self.db.transaction():
            self.assertGreaterEqual(store.mark_suggested_collections(self.db, lambda: na), 1)
        self.assertIs(self.metadata_of(suggested)["series_suggested"], True)
        self.assertIs(self.metadata_of(own)["series_suggested"], False)
        # Announced, so an app that is already up to date hears about it.
        self.assertEqual(self.announced(suggested), {"container"})
        self.assertEqual(self.announced(own), set())
        with self.db.transaction():
            self.assertEqual(store.mark_suggested_collections(self.db, self.fail), 0)

    def test_no_key_and_no_answer_are_quiet(self):
        series_id = self.series()
        _, collection_id = self.series_collection(series_id)
        with patch.object(store, "tmdb_series_films_fetcher", return_value=None):
            self.assertEqual(self.missing(collection_id)["state"], "unavailable")
        calls = []

        def fails(asked):
            calls.append(asked)
            raise RuntimeError("TMDB is down")

        with patch.object(store, "tmdb_series_films_fetcher", return_value=fails):
            self.assertEqual(self.missing(collection_id)["state"], "unavailable")
            self.assertEqual(self.missing(collection_id)["state"], "unavailable")
        self.assertEqual(calls, [series_id])


class SeriesFilmsPluginTests(unittest.TestCase):
    @unittest.skipIf(na is None, "Flask is not installed in this test environment")
    def test_the_plugin_lists_a_series_in_release_order(self):
        plugin = tmdb_plugin
        parts = [
            {"id": 3, "title": "Announced", "release_date": ""},
            {"id": 2, "title": "Second", "release_date": "1986-07-18", "poster_path": "/b.jpg"},
            {"id": 1, "title": "First", "release_date": "1979-05-25", "poster_path": None},
        ]
        with patch.object(plugin, "_request_optional", return_value={"parts": parts}) as request:
            answer = plugin.movie_series_films({"seriesId": "8091"}, {})
        self.assertEqual(request.call_args.args[1], "/collection/8091")
        self.assertEqual([film["filmId"] for film in answer["films"]], ["1", "2", "3"])
        self.assertTrue(answer["films"][1]["posterUrl"].endswith("/b.jpg"))
        with patch.object(plugin, "_request_optional", return_value=None):
            self.assertEqual(plugin.movie_series_films({"seriesId": "8091"}, {})["status"], "miss")


if __name__ == "__main__":
    unittest.main()

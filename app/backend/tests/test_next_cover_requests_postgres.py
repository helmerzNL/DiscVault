"""Discs without a cover of their own release (sync-contract §4h), against a real database.

What matters: a general film poster does not count as a cover, the release asked
about is the one the contribution route would send to, a scan on its way stops the
question, and a cover that arrives refreshes the waiting film once.
"""

import os
import sys
import unittest
import uuid
from unittest.mock import patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:
    psycopg = None
    dict_row = None
    Jsonb = None

from app.backend import next_app
from app.backend import next_cover_requests as cover
from app.backend import next_metadata
from app.backend import next_movievault_v2_field_corrections as corrections
from app.backend.next_movievault_v2_contributions import CONTRIBUTION_ENABLED_KEY
from app.backend.next_settings_store import _set_setting

DATABASE_URL = os.environ.get("DATABASE_URL")
CHECKSUM = "a" * 64


def _poster(asset_id, licence):
    variant = {"path": f"/v2/assets/{asset_id}/display", "checksum": CHECKSUM}
    return {"assetId": asset_id, "assetType": "front_cover", "attestation": "original",
            "license": licence, "thumbnail": variant, "display": variant}


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class CoverRequestPostgresTests(unittest.TestCase):
    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def setUp(self):
        self.client = next_app.app.test_client()
        self.generation = uuid.uuid4()
        self.movies, self.releases, self.assets = [], [], []
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT active_generation FROM movievault_v2_sync_state WHERE plugin_id = 'movievault_v2'")
            row = cur.fetchone()
            self.had_sync_state = row is not None
            self.previous_generation = row["active_generation"] if row else None
            cur.execute(
                """
                INSERT INTO movievault_v2_sync_state (plugin_id, origin, active_generation, status)
                VALUES ('movievault_v2', 'https://api.discvault.eu', %s, 'current')
                ON CONFLICT (plugin_id) DO UPDATE SET active_generation = EXCLUDED.active_generation
                """,
                (self.generation,),
            )
            cur.execute("SELECT value FROM app_settings WHERE key = %s", (CONTRIBUTION_ENABLED_KEY,))
            setting = cur.fetchone()
            self.previous_switch = setting["value"] if setting else None
            _set_setting(conn, CONTRIBUTION_ENABLED_KEY, True)
            conn.commit()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM background_jobs WHERE payload ->> 'movieId' = ANY(%s)",
                        ([str(movie) for movie in self.movies],))
            cur.execute("DELETE FROM movievault_v2_asset_contributions WHERE release_id = ANY(%s)", (self.releases,))
            cur.execute("DELETE FROM movies WHERE id = ANY(%s)", (self.movies,))
            cur.execute("DELETE FROM movievault_v2_releases WHERE generation = %s", (self.generation,))
            cur.execute("DELETE FROM movievault_v2_lookup_hashes WHERE generation = %s", (self.generation,))
            cur.execute("DELETE FROM movievault_v2_poster_cache WHERE asset_id = ANY(%s)", (self.assets,))
            if self.had_sync_state:
                cur.execute("UPDATE movievault_v2_sync_state SET active_generation = %s WHERE plugin_id = 'movievault_v2'",
                            (self.previous_generation,))
            else:
                cur.execute("DELETE FROM movievault_v2_sync_state WHERE plugin_id = 'movievault_v2'")
            if self.previous_switch is None:
                cur.execute("DELETE FROM app_settings WHERE key = %s", (CONTRIBUTION_ENABLED_KEY,))
            else:
                cur.execute("UPDATE app_settings SET value = %s WHERE key = %s",
                            (Jsonb(self.previous_switch), CONTRIBUTION_ENABLED_KEY))
            conn.commit()

    def _release(self, poster=None, *, format="Blu-ray"):
        release_id = uuid.uuid4()
        self.releases.append(release_id)
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movievault_v2_releases (generation, release_id, film_id, canonical_title, "
                "release_title, format, revision, poster) VALUES (%s, %s, %s, 'Heat', 'Heat', %s, 1, %s)",
                (self.generation, release_id, uuid.uuid4(), format, Jsonb(poster) if poster else None),
            )
            conn.commit()
        return release_id

    def _movie(self, release_id=None, *, barcode=None, format="Blu-ray", metadata=None):
        movie_id = uuid.uuid4()
        self.movies.append(movie_id)
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (id, public_id, title, sort_title, barcode, format, metadata) "
                "VALUES (%s, %s, 'Heat', 'Heat', %s, %s, %s)",
                (movie_id, f"cover-test-{movie_id}", barcode, format, Jsonb(metadata or {})),
            )
            if release_id:
                cur.execute(
                    "INSERT INTO movie_identifiers (movie_id, provider_id, identifier, identifier_type) "
                    "VALUES (%s, 'movievault_v2', %s, 'movie_id')",
                    (movie_id, str(release_id)),
                )
            conn.commit()
        return movie_id

    def _barcode(self, barcode, release_id):
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movievault_v2_lookup_hashes (generation, lookup_hash, entity_type, entity_id, source_type) "
                "VALUES (%s, %s, 'release', %s, 'release_ean')",
                (self.generation, corrections._barcode_lookup_hashes(barcode)[0], release_id),
            )
            conn.commit()

    def _listed(self):
        response = self.client.get("/api/next/movievault/cover-requests")
        self.assertEqual(response.status_code, 200, response.data[:300])
        ours = {str(movie) for movie in self.movies}
        return {item["movieId"]: item for item in response.get_json()["items"] if item["movieId"] in ours}

    def test_a_film_poster_or_nothing_is_not_a_cover(self):
        fallback = self._movie(self._release(_poster(str(uuid.uuid4()), "unverified-fan-submitted") | {"attestation": "unverified"}))
        bare = self._movie(self._release())
        covered = self._movie(self._release(_poster(str(uuid.uuid4()), "cc0-1.0")))
        demo = self._movie(self._release(), metadata={"demo_library": True})
        listed = self._listed()
        self.assertEqual({str(fallback), str(bare)}, set(listed))
        self.assertEqual("wanted", listed[str(bare)]["state"])
        self.assertNotIn(str(covered), listed)
        self.assertNotIn(str(demo), listed)
        detail = self.client.get(f"/api/next/movies/{bare}").get_json()["detail"]
        self.assertEqual("wanted", detail["coverRequest"]["state"])
        self.assertIsNone(self.client.get(f"/api/next/movies/{covered}").get_json()["detail"]["coverRequest"])

    def test_the_release_asked_about_is_the_one_the_send_goes_to(self):
        """`resolve_releases` is `resolve_target` for many films at once."""
        stored, other, dvd = self._release(), self._release(), self._release(format="DVD")
        self._barcode("8712345000011", other)
        self._barcode("8712345000028", stored)
        self._barcode("8712345000035", other)
        movies = [
            self._movie(stored),
            self._movie(stored, barcode="8712345000011"),  # the barcode names another disc
            self._movie(stored, barcode="8712345000028"),
            self._movie(None, barcode="8712345000035"),
            self._movie(dvd, barcode="8712345999999", format="Blu-ray"),  # unknown barcode, other disc type
            self._movie(stored, barcode="8712345999982"),
            self._movie(None),
        ]
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, barcode, format, metadata FROM movies WHERE id = ANY(%s)", (movies,))
            rows = cur.fetchall()
            batch = cover.resolve_releases(conn, rows)
            for row in rows:
                single = corrections.resolve_target(conn, entity="movie", record=row)
                self.assertEqual(
                    single["entityId"] if single else None,
                    str(batch[str(row["id"])]["release_id"]) if str(row["id"]) in batch else None,
                    row["barcode"],
                )
        self.assertEqual(str(other), str(batch[str(movies[1])]["release_id"]))

    def test_a_scan_on_its_way_stops_the_question_and_a_refusal_asks_again(self):
        release = self._release()
        movie = self._movie(release)
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movievault_v2_asset_contributions (id, media_id, release_id, asset_type, asset_id, movie_id) "
                "VALUES (%s, %s, %s, 'front_cover', %s, %s)",
                (uuid.uuid4(), uuid.uuid4(), release, uuid.uuid4(), movie),
            )
            conn.commit()
        self.assertEqual("sent", self._listed()[str(movie)]["state"])
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE movievault_v2_asset_contributions SET status = 'rejected' WHERE release_id = %s", (release,))
            conn.commit()
        self.assertEqual("wanted", self._listed()[str(movie)]["state"])

    def test_nothing_is_asked_while_sending_is_switched_off(self):
        movie = self._movie(self._release())
        with self.connect() as conn:
            _set_setting(conn, CONTRIBUTION_ENABLED_KEY, False)
            conn.commit()
        self.assertNotIn(str(movie), self._listed())

    def test_an_arriving_cover_refreshes_the_waiting_film_once(self):
        release = self._release()
        movie = self._movie(release)
        locked = self._movie(release, metadata={"poster_locked": True})
        already = self._movie(self._release(_poster(str(uuid.uuid4()), "cc0-1.0")))
        ours = (str(movie), str(locked), str(already))

        def jobs():
            with self.connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT payload ->> 'movieId' AS id FROM background_jobs WHERE payload ->> 'movieId' = ANY(%s)",
                    (list(ours),),
                )
                return [row["id"] for row in cur.fetchall()]

        def run(**kwargs):
            with self.connect() as conn:
                next_metadata.queue_movievault_arrived_cover_refreshes(conn, limit=1000, **kwargs)
                conn.commit()

        run(note_missing=True)
        self.assertEqual([], jobs())

        asset_id = str(uuid.uuid4())
        self.assets.append(asset_id)
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE movievault_v2_releases SET poster = %s WHERE release_id = %s",
                        (Jsonb(_poster(asset_id, "cc0-1.0")), release))
            conn.commit()
        run()  # not downloaded yet
        self.assertEqual([], jobs())
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movievault_v2_poster_cache (asset_id, variant, checksum, status) "
                "VALUES (%s, 'display', %s, 'ready')",
                (asset_id, CHECKSUM),
            )
            conn.commit()
        run()
        run()
        self.assertEqual([str(movie)], jobs())


if __name__ == "__main__":
    unittest.main()

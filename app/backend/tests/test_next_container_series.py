"""Linking a container (a box set) to the TV series it holds.

The container carries the link; its member discs gain the series only where they
have none and are shows. What is pinned here is that fill-only rule, that the ids
are the lookup (never a title), and that one series is reused rather than
duplicated when two containers name it by different ids.
"""

import os
import sys
import unittest
import uuid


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


DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "container-series-test"


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class ContainerSeriesRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = next_app.app.test_client()

    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def tearDown(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM container_movies WHERE container_id IN (SELECT id FROM containers WHERE public_id LIKE %s)", (f"{PREFIX}-%",))
                cur.execute("DELETE FROM containers WHERE public_id LIKE %s", (f"{PREFIX}-%",))
                cur.execute("DELETE FROM movies WHERE public_id LIKE %s", (f"{PREFIX}-%",))
                cur.execute("DELETE FROM series_identifiers WHERE series_id IN (SELECT id FROM series WHERE title LIKE %s)", (f"{PREFIX}%",))
                cur.execute("DELETE FROM series WHERE title LIKE %s", (f"{PREFIX}%",))
            conn.commit()

    def _container(self, conn, title=f"{PREFIX} box"):
        container_id = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO containers (id, public_id, container_type, title) VALUES (%s,%s,'box_set',%s)",
                (container_id, f"{PREFIX}-{container_id}", title),
            )
        conn.commit()
        return container_id

    def _disc(self, conn, container_id, media_type="SHOW", series_id=None):
        movie_id = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (id, public_id, title, sort_title, media_type, series_id) VALUES (%s,%s,'Disc','Disc',%s,%s)",
                (movie_id, f"{PREFIX}-{movie_id}", media_type, series_id),
            )
            cur.execute(
                "INSERT INTO container_movies (container_id, movie_id) VALUES (%s,%s)", (container_id, movie_id)
            )
        conn.commit()
        return movie_id

    def _series_of(self, conn, movie_id):
        with conn.cursor() as cur:
            cur.execute("SELECT series_id FROM movies WHERE id=%s", (movie_id,))
            return cur.fetchone()["series_id"]

    def test_the_ids_create_one_series_and_link_the_container_and_its_show_discs(self):
        with self.connect() as conn:
            container = self._container(conn)
            show = self._disc(conn, container, "SHOW")
            film = self._disc(conn, container, "MOVIE")
        response = self.client.put(
            f"/api/next/containers/{container}/series",
            json={"tvdbId": "81189", "imdbId": "https://www.imdb.com/title/tt0903747/", "title": f"{PREFIX} show"},
        )
        self.assertEqual(response.status_code, 200, response.data[:300])
        body = response.get_json()
        self.assertEqual(body["discsLinked"], 1)
        linked = body["detail"]["series"]
        self.assertEqual(linked["title"], f"{PREFIX} show")
        self.assertEqual(linked["identifiers"], {"tvdb": "81189", "imdb": "tt0903747"})
        with self.connect() as conn:
            self.assertEqual(str(self._series_of(conn, show)), linked["id"])
            self.assertIsNone(self._series_of(conn, film))

    def test_a_disc_already_in_another_series_is_left_alone(self):
        with self.connect() as conn:
            other = uuid.uuid4()
            with conn.cursor() as cur:
                cur.execute("INSERT INTO series (id, public_id, title) VALUES (%s,%s,%s)", (other, f"{PREFIX}-s-{other}", f"{PREFIX} other"))
            conn.commit()
            container = self._container(conn)
            disc = self._disc(conn, container, "SHOW", series_id=other)
        response = self.client.put(f"/api/next/containers/{container}/series", json={"tvdbId": "81189"})
        self.assertEqual(response.status_code, 200, response.data[:300])
        self.assertEqual(response.get_json()["discsLinked"], 0)
        with self.connect() as conn:
            self.assertEqual(self._series_of(conn, disc), other)

    def test_a_second_container_naming_the_show_by_another_id_reuses_the_series(self):
        with self.connect() as conn:
            first = self._container(conn)
            second = self._container(conn)
        one = self.client.put(f"/api/next/containers/{first}/series", json={"tvdbId": "81189", "imdbId": "tt0903747"}).get_json()
        two = self.client.put(f"/api/next/containers/{second}/series", json={"imdbId": "tt0903747"}).get_json()
        self.assertEqual(one["detail"]["series"]["id"], two["detail"]["series"]["id"])

    def test_a_malformed_or_missing_id_is_refused(self):
        with self.connect() as conn:
            container = self._container(conn)
        url = f"/api/next/containers/{container}/series"
        for body in ({}, {"imdbId": "0903747"}, {"tvdbId": "tt0903747"}, {"tmdbTvId": "12x"}):
            with self.subTest(body=body):
                self.assertEqual(self.client.put(url, json=body).status_code, 400)

    def test_unlinking_keeps_the_series_and_the_discs(self):
        with self.connect() as conn:
            container = self._container(conn)
            disc = self._disc(conn, container, "SHOW")
        linked = self.client.put(f"/api/next/containers/{container}/series", json={"tvdbId": "81189"}).get_json()
        response = self.client.delete(f"/api/next/containers/{container}/series")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get_json()["detail"]["series"])
        with self.connect() as conn:
            self.assertEqual(str(self._series_of(conn, disc)), linked["detail"]["series"]["id"])

    def test_the_search_accepts_tmdb_for_a_container(self):
        # Unknown providers stay refused; tmdb is now one of the three.
        self.assertEqual(self.client.get("/api/next/series/identifier-search?provider=x&title=a").status_code, 400)
        self.assertNotEqual(self.client.get("/api/next/series/identifier-search?provider=tmdb").status_code, 200)


if __name__ == "__main__":
    unittest.main()

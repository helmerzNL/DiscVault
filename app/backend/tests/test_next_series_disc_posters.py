"""The discs on a series page show the poster the disc's own page shows."""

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
PREFIX = "series-disc-poster-test"
DEAD_URL = "https://dead.invalid/poster.jpg"


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class SeriesDiscPosterTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.series_id = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO series (id, public_id, title) VALUES (%s,%s,%s)",
                (self.series_id, f"{PREFIX}-{self.series_id}", f"{PREFIX} show"),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM entity_media WHERE entity_id IN (SELECT id FROM movies WHERE public_id LIKE %s)", (f"{PREFIX}-%",))
            cur.execute("DELETE FROM media_assets WHERE storage_key LIKE %s", (f"{PREFIX}/%",))
            cur.execute("DELETE FROM movies WHERE public_id LIKE %s", (f"{PREFIX}-%",))
            cur.execute("DELETE FROM series WHERE id=%s", (self.series_id,))
        self.conn.commit()
        self.conn.close()

    def _disc(self, metadata_poster=None, stored_asset=False):
        movie_id = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (id, public_id, title, sort_title, media_type, series_id, metadata) "
                "VALUES (%s,%s,'Disc','Disc','SHOW',%s,%s::jsonb)",
                (
                    movie_id,
                    f"{PREFIX}-{movie_id}",
                    self.series_id,
                    '{"poster_url": "%s"}' % metadata_poster if metadata_poster else "{}",
                ),
            )
            asset_id = None
            if stored_asset:
                asset_id = uuid.uuid4()
                cur.execute(
                    "INSERT INTO media_assets (id, kind, variant, storage_backend, storage_key, provider_id, sha256) "
                    "VALUES (%s,'poster','original','local',%s,'upload',%s)",
                    (asset_id, f"{PREFIX}/{asset_id}.jpg", str(asset_id).replace("-", "")),
                )
                cur.execute(
                    "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order) "
                    "VALUES ('movie',%s,%s,'poster',true,0)",
                    (movie_id, asset_id),
                )
        self.conn.commit()
        return movie_id, asset_id

    def _posters(self):
        return {str(row["id"]): row["poster_url"] for row in next_app.series_disc_entities(self.conn, self.series_id)}

    def test_a_stored_poster_wins_over_a_metadata_address_that_no_longer_loads(self):
        movie_id, asset_id = self._disc(metadata_poster=DEAD_URL, stored_asset=True)
        self.assertEqual(self._posters()[str(movie_id)], f"/api/next/media/assets/{asset_id}")

    def test_a_disc_without_a_stored_poster_keeps_its_metadata_address(self):
        movie_id, _ = self._disc(metadata_poster=DEAD_URL)
        self.assertEqual(self._posters()[str(movie_id)], DEAD_URL)

    def test_the_joined_asset_columns_do_not_leak_into_the_payload(self):
        self._disc(stored_asset=True)
        row = next_app.series_disc_entities(self.conn, self.series_id)[0]
        self.assertFalse([key for key in row if key.startswith("poster_asset_")])


if __name__ == "__main__":
    unittest.main()

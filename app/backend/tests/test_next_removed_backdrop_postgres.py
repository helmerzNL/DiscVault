"""A removed backdrop stays removed (sync-contract §4.8d), against a real database.

The rule lives in migration 114's triggers because many paths write artwork, so only a real
database can show it holds.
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
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:
    psycopg = None

from app.backend import next_app

DATABASE_URL = os.environ.get("DATABASE_URL")
WRONG = "https://image.tmdb.org/t/p/w1280/wrong.jpg"
RIGHT = "https://image.tmdb.org/t/p/w1280/right.jpg"


@unittest.skipUnless(psycopg and DATABASE_URL, "needs PostgreSQL")
class RemovedBackdropTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def _push(self, entity_id=None, **metadata):
        mutation = {
            "clientMutationId": uuid.uuid4().hex,
            "payload": {"title": "Removed backdrop test", "metadata": metadata},
        }
        if entity_id:
            mutation["entityId"] = str(entity_id)
        else:
            mutation["clientEntityId"] = uuid.uuid4().hex
        result = next_app.apply_movie_upsert(
            self.db, client_id="backdrop-test", idem_key=uuid.uuid4().hex, mutation=mutation
        )
        return uuid.UUID(str(result["entityId"]))

    def _metadata(self, movie_id):
        return self.db.execute("SELECT metadata FROM movies WHERE id=%s", (movie_id,)).fetchone()["metadata"]

    def _asset(self, movie_id, url):
        media_id = uuid.uuid4()
        self.db.execute(
            "INSERT INTO media_assets (id, kind, variant, storage_backend, storage_key, source_url, sha256, metadata) "
            "VALUES (%s, 'backdrop', 'original', 'remote', %s, %s, %s, '{}')",
            (media_id, f"remote/{media_id}", url, media_id.hex),
        )
        self.db.execute(
            "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order) "
            "VALUES ('movie', %s, %s, 'backdrop', true, 0)",
            (movie_id, media_id),
        )
        return media_id

    def _link(self, movie_id, media_id):
        return self.db.execute(
            "SELECT is_primary, hidden_at FROM entity_media WHERE entity_id=%s AND media_id=%s",
            (movie_id, media_id),
        ).fetchone()

    def test_a_removed_backdrop_is_cleared_published_and_hidden(self):
        movie = self._push(backdrop_url=WRONG, backdropIsPinned=True)
        media = self._asset(movie, WRONG)

        self._push(movie, removedBackdropUrls=[WRONG], backdropIsPinned=False)

        metadata = self._metadata(movie)
        self.assertNotIn("backdrop_url", metadata)
        self.assertNotIn("removedBackdropUrls", metadata)
        self.assertFalse(metadata["backdrop_locked"])
        self.assertEqual(metadata["removed_backdrop_urls"], [WRONG])
        link = self._link(movie, media)
        self.assertFalse(link["is_primary"])
        self.assertIsNotNone(link["hidden_at"])

    def test_a_stale_push_or_refresh_does_not_bring_it_back(self):
        movie = self._push(backdrop_url=WRONG)
        self._push(movie, removedBackdropUrls=[WRONG])

        self._push(movie, backdrop_url=WRONG, removed_backdrop_urls=[])
        self.db.execute("UPDATE movies SET metadata = metadata || %s WHERE id=%s", (Jsonb({"backdrop_url": WRONG}), movie))

        self.assertNotIn("backdrop_url", self._metadata(movie))
        self.assertEqual(self._metadata(movie)["removed_backdrop_urls"], [WRONG])

    def test_a_replacement_in_the_same_push_is_kept(self):
        movie = self._push(backdrop_url=WRONG)

        self._push(movie, removedBackdropUrls=[WRONG], backdrop_url=RIGHT)

        self.assertEqual(self._metadata(movie)["backdrop_url"], RIGHT)

    def test_choosing_it_again_takes_it_off_the_list(self):
        for statement in ({"backdropIsPinned": True}, {"restoredBackdropUrls": [WRONG]}):
            with self.subTest(statement=statement):
                movie = self._push(backdrop_url=WRONG)
                self._push(movie, removedBackdropUrls=[WRONG])

                self._push(movie, backdrop_url=WRONG, **statement)

                self.assertEqual(self._metadata(movie)["backdrop_url"], WRONG)
                self.assertEqual(self._metadata(movie)["removed_backdrop_urls"], [])

    def test_unhiding_in_the_gallery_takes_it_off_the_list(self):
        movie = self._push(backdrop_url=WRONG)
        media = self._asset(movie, WRONG)
        self._push(movie, removedBackdropUrls=[WRONG])

        self.db.execute("UPDATE entity_media SET hidden_at=NULL WHERE entity_id=%s AND media_id=%s", (movie, media))

        self.assertEqual(self._metadata(movie)["removed_backdrop_urls"], [])
        self.assertIsNone(self._link(movie, media)["hidden_at"])

    def test_choosing_and_deleting_in_the_web_app(self):
        movie = self._push(backdrop_url=WRONG)
        media = self._asset(movie, WRONG)

        next_app.delete_entity_artwork_media_asset(
            self.db, entity_type="movie", entity_id=movie, media_id=media, kind="backdrop"
        )
        self.assertIn(WRONG, self._metadata(movie)["removed_backdrop_urls"])

        next_app.set_primary_entity_media_asset(
            self.db, entity_type="movie", entity_id=movie, media_id=media, kind="backdrop"
        )
        self.assertEqual(self._metadata(movie)["removed_backdrop_urls"], [])

    def _published(self, movie_id):
        """The film as the last change a linked app can apply shows it."""
        row = self.db.execute(
            "SELECT payload FROM sync_changes WHERE entity_type='movie' AND entity_id=%s "
            "ORDER BY revision DESC LIMIT 1",
            (str(movie_id),),
        ).fetchone()
        return row["payload"]["entity"]["metadata"]

    def test_deleting_and_restoring_in_the_web_app_reaches_the_apps(self):
        movie = self._push(backdrop_url=WRONG)
        media = self._asset(movie, WRONG)

        next_app.delete_entity_artwork_media_asset(
            self.db, entity_type="movie", entity_id=movie, media_id=media, kind="backdrop"
        )
        self.assertIn(WRONG, self._published(movie)["removed_backdrop_urls"])

        next_app.restore_entity_artwork_media_asset(
            self.db, entity_type="movie", entity_id=movie, media_id=media
        )
        self.assertEqual(self._published(movie)["removed_backdrop_urls"], [])

    def test_uploading_it_again_in_the_web_app_takes_it_off_the_list(self):
        movie = self._push(backdrop_url=WRONG)
        upload = {"storageKey": f"upload/{uuid.uuid4().hex}.jpg", "sha256": uuid.uuid4().hex,
                  "contentType": "image/jpeg", "width": 16, "height": 9, "sizeBytes": 1}
        first = next_app.create_uploaded_movie_media_asset(
            self.db, movie_id=movie, kind="backdrop", upload_info=upload, primary=True
        )["media"]
        next_app.delete_entity_artwork_media_asset(
            self.db, entity_type="movie", entity_id=movie, media_id=first["id"], kind="backdrop"
        )

        next_app.create_uploaded_movie_media_asset(
            self.db, movie_id=movie, kind="backdrop", upload_info=upload, primary=True
        )

        self.assertEqual(self._published(movie)["removed_backdrop_urls"], [])
        self.assertEqual(self._published(movie)["backdrop_url"], first["url"])
        self.assertIsNone(self._link(movie, first["id"])["hidden_at"])


if __name__ == "__main__":
    unittest.main()

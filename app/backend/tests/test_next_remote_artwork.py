"""Provider artwork is downloaded once, kept for at most 180 days and served from DiscVault.

The pure parts (which URLs are fetched, how long a copy lives, what a failure does to the row) run
everywhere; the SQL parts (a converted row is still found by `ensure_remote_media_asset`, the sweep picks
exactly what is due) need a database and are skipped without ``DATABASE_URL``, like the other
``*_postgres`` suites.
"""

import io
import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from PIL import Image

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - depends on environment
    psycopg = None
    dict_row = None

from app.backend import next_remote_artwork as ra

DATABASE_URL = os.environ.get("DATABASE_URL")
TMDB = "https://image.tmdb.org/t/p/original/abc123.jpg"


def _jpeg(size=(40, 60)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color=(9, 8, 7)).save(buffer, format="JPEG")
    return buffer.getvalue()


class FetchUrlTests(unittest.TestCase):
    def test_original_is_rewritten_to_a_size_that_fits_the_kind(self):
        self.assertEqual(ra.fetch_url_for("poster", TMDB), "https://image.tmdb.org/t/p/w780/abc123.jpg")
        self.assertEqual(ra.fetch_url_for("backdrop", TMDB), "https://image.tmdb.org/t/p/w1280/abc123.jpg")
        self.assertEqual(ra.fetch_url_for("profile", TMDB), "https://image.tmdb.org/t/p/w342/abc123.jpg")

    def test_only_the_tmdb_image_host_over_https_is_fetched(self):
        for url in (
            "http://image.tmdb.org/t/p/original/a.jpg",
            "https://evil.example/t/p/original/a.jpg",
            "https://image.tmdb.org.evil.example/t/p/original/a.jpg",
            "https://user:pw@image.tmdb.org/t/p/original/a.jpg",
            "https://image.tmdb.org:8443/t/p/original/a.jpg",
            "https://image.tmdb.org/other/path.jpg",
            "https://movievault.example/v2/assets/x/display",
            "", None,
        ):
            with self.subTest(url=url):
                self.assertIsNone(ra.fetch_url_for("poster", url))
        self.assertIsNone(ra.fetch_url_for("still", TMDB))


class TtlTests(unittest.TestCase):
    def test_default_and_ceiling_are_180_days(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DISCVAULT_REMOTE_ARTWORK_TTL_DAYS", None)
            self.assertEqual(ra.ttl_days(), 180)
        for raw, expected in (("30", 30), ("999", 180), ("0", 1), ("-5", 1), ("soon", 180)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"DISCVAULT_REMOTE_ARTWORK_TTL_DAYS": raw}):
                self.assertEqual(ra.ttl_days(), expected)


class _Cursor:
    def __init__(self, row):
        self.row = row  # answers the first SELECT (the locked asset); later ones find nothing
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql, params=None):
        self.statements.append((" ".join(sql.split()), params))

    def fetchone(self):
        row, self.row = self.row, None
        return row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _conn(row):
    cursor = _Cursor(row)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.transaction.return_value.__enter__.return_value = None
    conn.transaction.return_value.__exit__.return_value = False
    return conn, cursor


def _row(**overrides):
    base = {
        "id": "11111111-2222-3333-4444-555555555555",
        "kind": "poster",
        "storage_backend": "local",
        "storage_key": "remote/poster/deadbeef",
        "source_url": TMDB,
        "metadata": {"source": "metadata_refresh"},
    }
    base.update(overrides)
    return base


class CacheRemoteMediaAssetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {"DISCVAULT_LEGACY_DATA_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_remote_row_becomes_a_local_file_that_expires_in_180_days(self):
        conn, cursor = _conn(_row())
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        requested = []

        def get(url):
            requested.append(url)
            return 200, _jpeg(), {"content-type": "image/jpeg"}

        result = ra.cache_remote_media_asset(conn, _row()["id"], get=get, now=now)

        self.assertEqual(result["status"], "cached")
        self.assertEqual(requested, ["https://image.tmdb.org/t/p/w780/abc123.jpg"])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, result["storageKey"])))
        update = [s for s in cursor.statements if s[0].startswith("UPDATE media_assets SET storage_key")][0]
        params = update[1]
        self.assertEqual(params[0], result["storageKey"])
        self.assertEqual(params[1], "image/jpeg")
        meta = params[5].value if hasattr(params[5], "value") else params[5].obj
        self.assertEqual(meta["remoteKey"], "remote/poster/deadbeef")
        self.assertEqual(meta["expiresAt"], (now + timedelta(days=180)).isoformat())
        self.assertNotIn("sha256", update[0].split("WHERE")[0].replace("contentSha256", ""))

    def test_a_missing_file_is_a_permanent_failure_recorded_on_the_row(self):
        conn, cursor = _conn(_row())
        result = ra.cache_remote_media_asset(conn, _row()["id"], get=lambda url: (404, b"", {}))
        self.assertEqual(result, {"status": "failed", "error": "http_status_404"})
        self.assertTrue(any("cacheError" in str(s[1]) or "cacheError" in s[0] for s in cursor.statements))

    def test_rate_limit_and_server_errors_are_transient(self):
        for status in (403, 408, 429, 500, 503):
            with self.subTest(status=status):
                conn, _ = _conn(_row())
                with self.assertRaises(ra.RemoteArtworkError) as ctx:
                    ra.cache_remote_media_asset(conn, _row()["id"], get=lambda url, s=status: (s, b"", {}))
                self.assertTrue(ctx.exception.transient)

    def test_bytes_that_are_not_the_declared_image_are_rejected(self):
        conn, _ = _conn(_row())
        result = ra.cache_remote_media_asset(
            conn, _row()["id"], get=lambda url: (200, b"<html>not an image</html>", {"content-type": "image/jpeg"})
        )
        self.assertEqual(result["error"], "image_decode_invalid")
        conn, _ = _conn(_row())
        result = ra.cache_remote_media_asset(
            conn, _row()["id"], get=lambda url: (200, _jpeg(), {"content-type": "text/html"})
        )
        self.assertEqual(result["error"], "content_type_invalid")

    def test_a_row_that_is_not_a_remote_tmdb_reference_is_left_alone(self):
        for row in (
            _row(source_url="https://elsewhere.example/p.jpg"),
            _row(storage_key="media/uploads/a.jpg"),
            _row(storage_backend="s3"),
        ):
            with self.subTest(row=row["storage_key"] + row["storage_backend"]):
                conn, _ = _conn(row)
                get = MagicMock()
                self.assertEqual(ra.cache_remote_media_asset(conn, row["id"], get=get)["status"], "skipped")
                get.assert_not_called()

    def test_a_refresh_replaces_the_file_and_removes_the_old_one(self):
        old_dir = os.path.join(self.tmp.name, "media", "remote_artwork", "poster", "11")
        os.makedirs(old_dir)
        old_key = "media/remote_artwork/poster/11/old.jpg"
        with open(os.path.join(self.tmp.name, old_key), "wb") as fh:
            fh.write(_jpeg())
        row = _row(storage_key=old_key, metadata={"remoteKey": "remote/poster/deadbeef", "source": "remote_cache"})
        conn, cursor = _conn(row)
        result = ra.cache_remote_media_asset(
            conn, row["id"], get=lambda url: (200, _jpeg((50, 75)), {"content-type": "image/jpeg"})
        )
        self.assertTrue(result["refreshed"])
        self.assertNotEqual(result["storageKey"], old_key)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, old_key)))
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, result["storageKey"])))


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class RemoteArtworkPostgresTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.tmp = tempfile.TemporaryDirectory()
        patcher = patch.dict(os.environ, {"DISCVAULT_LEGACY_DATA_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.url = f"https://image.tmdb.org/t/p/original/{uuid.uuid4().hex}.jpg"

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    def _make(self):
        from app.backend import next_metadata as md

        return md.ensure_remote_media_asset(self.conn, kind="poster", source_url=self.url, provider_id="tmdb")

    def test_a_converted_row_is_found_again_instead_of_inserted_twice(self):
        media_id = self._make()
        result = ra.cache_remote_media_asset(
            self.conn, media_id, get=lambda url: (200, _jpeg(), {"content-type": "image/jpeg"})
        )
        self.assertEqual(result["status"], "cached")
        self.assertFalse(result["storageKey"].startswith("remote/"))
        self.assertEqual(self._make(), media_id)  # same id, no duplicate insert, no PK violation

    def test_creating_a_reference_queues_exactly_one_download(self):
        media_id = self._make()
        self._make()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM background_jobs WHERE job_type = %s AND payload ->> 'mediaId' = %s",
                (ra.REMOTE_CACHE_JOB_TYPE, str(media_id)),
            )
            self.assertEqual(cur.fetchone()["n"], 1)

    def _jobs_for(self, media_id):
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM background_jobs WHERE job_type = %s AND payload ->> 'mediaId' = %s",
                (ra.REMOTE_CACHE_JOB_TYPE, str(media_id)),
            )
            return cur.fetchone()["n"]

    def test_the_sweep_queues_unconverted_and_expired_rows_but_not_fresh_ones(self):
        unconverted = self._make()
        with self.conn.cursor() as cur:  # forget the job the creation queued, so only the sweep can add one
            cur.execute("DELETE FROM background_jobs WHERE payload ->> 'mediaId' = %s", (str(unconverted),))
        ra.run_remote_cache_sweep(self.conn, limit=100000)
        self.assertEqual(self._jobs_for(unconverted), 1, "a reference with no copy yet must be queued")

        fresh = self._make_other()
        ra.cache_remote_media_asset(self.conn, fresh, get=lambda url: (200, _jpeg(), {"content-type": "image/jpeg"}))
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM background_jobs WHERE payload ->> 'mediaId' = %s", (str(fresh),))
        ra.run_remote_cache_sweep(self.conn, limit=100000)
        self.assertEqual(self._jobs_for(fresh), 0, "a copy inside its 180 days must be left alone")

        later = datetime.now(timezone.utc) + timedelta(days=181)
        ra.run_remote_cache_sweep(self.conn, limit=100000, now=later)
        self.assertEqual(self._jobs_for(fresh), 1, "an expired copy must be queued for a refresh")

    def test_a_refused_download_is_asked_again_after_a_week(self):
        media_id = self._make()
        ra.cache_remote_media_asset(self.conn, media_id, get=lambda url: (404, b"", {}))
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM background_jobs WHERE payload ->> 'mediaId' = %s", (str(media_id),))
        ra.run_remote_cache_sweep(self.conn, limit=100000)
        self.assertEqual(self._jobs_for(media_id), 0, "a fresh refusal is left alone")
        later = datetime.now(timezone.utc) + timedelta(days=ra.ERROR_RETRY_DAYS, minutes=1)
        ra.run_remote_cache_sweep(self.conn, limit=100000, now=later)
        self.assertEqual(self._jobs_for(media_id), 1, "never asking again would load it from TMDb for good")

    def test_the_sweep_takes_the_shown_poster_before_the_alternatives(self):
        alternative, shown = self._make(), self._make_other()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM background_jobs WHERE job_type = %s", (ra.REMOTE_CACHE_JOB_TYPE,))
            # Older than anything else in the database, so age alone would pick the alternative.
            cur.execute("UPDATE media_assets SET created_at = '1970-01-01' WHERE id = %s", (alternative,))
            cur.execute("UPDATE media_assets SET created_at = '1971-01-01' WHERE id = %s", (shown,))
            cur.execute(
                "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order)"
                " VALUES ('movie', %s, %s, 'poster', true, 0), ('movie', %s, %s, 'poster', false, 1)",
                (uuid.uuid4(), shown, uuid.uuid4(), alternative),
            )
        ra.run_remote_cache_sweep(self.conn, limit=1)
        self.assertEqual((self._jobs_for(shown), self._jobs_for(alternative)), (1, 0))

    def test_series_and_filmography_show_the_downloaded_copy(self):
        """Both read `metadata.poster_url`, which stays TMDb's address after the download."""
        from app.backend import next_app as na
        from app.backend import next_film_grouping_store as store

        media_id = self._make()
        ra.cache_remote_media_asset(self.conn, media_id, get=lambda url: (200, _jpeg(), {"content-type": "image/jpeg"}))
        tmdb_id = str(uuid.uuid4().int % 10**9 + 10**9)
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (public_id, title, metadata) VALUES (%s, 'Cached', %s) RETURNING id",
                (uuid.uuid4().hex, ra.Jsonb({"tmdb_id": tmdb_id, "poster_url": self.url})),
            )
            movie_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)"
                " VALUES (%s, 'tmdb', 'movie_id', %s)",
                (movie_id, tmdb_id),
            )
            cur.execute(
                "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order)"
                " VALUES ('movie', %s, %s, 'poster', true, 0)",
                (movie_id, media_id),
            )
        local = f"/api/next/media/assets/{media_id}"
        [movie] = [m for m in store.load_movies(na, self.conn) if m["id"] == str(movie_id)]
        self.assertEqual(movie["poster_url"], local)
        [entry] = na.person_filmography_entities(
            self.conn, {"filmography": [{"tmdb_id": tmdb_id, "title": "Cached", "poster_url": self.url}]}
        )
        self.assertEqual(entry["poster_url"], local)

    def _make_other(self):
        from app.backend import next_metadata as md

        url = f"https://image.tmdb.org/t/p/original/{uuid.uuid4().hex}.jpg"
        return md.ensure_remote_media_asset(self.conn, kind="poster", source_url=url, provider_id="tmdb")


if __name__ == "__main__":
    unittest.main()

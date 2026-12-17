import os
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backend import next_app, next_worker
from app.backend.next_plugins.jellyfin import plugin as jellyfin


@unittest.skipUnless(os.environ.get("DATABASE_URL"), "PostgreSQL test database is not configured")
class DigitalSeriesTests(unittest.TestCase):
    def setUp(self):
        self.conn = next_worker.connect()
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        # All worker writes, including replacement of an existing source, roll back with the test.
        self.enterContext(patch.object(next_worker, "connect", return_value=nullcontext(self.conn)))
        self.conn.execute(
            "INSERT INTO plugins(id, name, version, manifest) VALUES ('jellyfin', 'Jellyfin', '1', '{}') "
            "ON CONFLICT DO NOTHING"
        )
        self.number = str(uuid4().int % 10**12)
        self.title = f"Test {uuid4()}"
        self.context = {"settings": {"baseUrl": "https://jf.local"}, "secrets": {"token": "test"}}
        self.show = {
            "Id": "tv", "Type": "Series", "Name": self.title, "ProductionYear": 2020,
            "ProviderIds": {"Tmdb": self.number, "Imdb": "tt1234567", "Tvdb": "123"},
        }

    def series(self):
        series_id = uuid4()
        self.conn.execute(
            "INSERT INTO series(id, public_id, title) VALUES (%s,%s,%s)", (series_id, str(series_id), self.title)
        )
        self.conn.execute(
            "INSERT INTO series_identifiers(series_id, provider_id, identifier_type, identifier) "
            "VALUES (%s,'movievault_v2','tmdb_tv',%s)", (series_id, self.number)
        )
        return series_id

    def disc(self, media_type, series_id=None):
        disc_id = uuid4()
        self.conn.execute(
            "INSERT INTO movies(id, public_id, title, sort_title, year, media_type, series_id) "
            "VALUES (%s,%s,%s,%s,'2020',%s,%s)",
            (disc_id, str(disc_id), self.title, self.title, media_type, series_id),
        )
        return disc_id

    def sync(self, *items):
        with patch.object(jellyfin, "_get_json", return_value={"Items": list(items), "TotalRecordCount": len(items)}):
            snapshot = jellyfin.sync_library({}, self.context)
        return next_worker.persist_digital_sync("jellyfin", snapshot)

    def links(self, disc_id):
        return next_app.movie_digital_item_entities(self.conn, disc_id)

    def test_collision_and_multiple_releases_count_once_per_external_item(self):
        film = self.disc("MOVIE")
        self.conn.execute(
            "INSERT INTO movie_identifiers(movie_id,provider_id,identifier_type,identifier) "
            "VALUES (%s,'tmdb','movie_id',%s)", (film, self.number)
        )
        series = self.series()
        self.conn.execute(
            "INSERT INTO series_identifiers(series_id, provider_id, identifier_type, identifier) "
            "VALUES (%s,'tmdb','tmdb_tv',%s)", (series, self.number)
        )
        discs = [self.disc("SHOW", series) for _ in range(3)]
        unfiled = self.disc("SHOW")
        movie = dict(self.show, Type="Movie", Id="film")
        for _ in range(2):
            self.assertEqual(self.sync(movie, self.show)["matched"], 2)
        self.assertEqual([row["external_id"] for row in self.links(film)], ["film"])
        self.assertEqual(self.links(unfiled), [])
        for disc in discs:
            link, = self.links(disc)
            self.assertEqual(link["web_url"], "https://jf.local/web/index.html#!/details?id=tv")
            self.assertEqual(link["variant_count"], 1)
            self.assertIsNone(link["tmdb_id"])
            self.assertEqual(link["tmdb_tv_id"], self.number)
        rows = next_app.attach_digital_availability(self.conn, [{"id": d} for d in discs + [unfiled]])
        self.assertEqual([row["digital_count"] for row in rows], [1, 1, 1, 0])
        source = next(s for s in next_app.digital_source_entities(self.conn) if s["plugin_id"] == "jellyfin")
        self.assertEqual((source["itemCount"], source["matchedItemCount"]), (2, 2))
        show = next(i for i in next_app.digital_item_entities(self.conn) if i["plugin_id"] == "jellyfin" and i["external_id"] == "tv")
        self.assertEqual(show["matched_series_id"], series)
        self.assertIsNone(show["matched_movie_id"])
        self.sync(self.show, dict(self.show, Id="tv-copy"))
        self.assertEqual(self.links(discs[0])[0]["variant_count"], 2)
        self.conn.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (discs[0],))
        self.assertEqual(self.links(discs[0]), [])

    def test_membership_and_identity_changes_take_effect_without_resync(self):
        self.assertEqual(self.sync(self.show)["matched"], 0)
        series = self.series()
        disc = self.disc("SHOW", series)
        self.assertEqual(len(self.links(disc)), 1)
        duplicate = self.series()
        self.assertEqual(self.links(disc), [])
        self.conn.execute("UPDATE series SET deleted_at=now() WHERE id=%s", (duplicate,))
        self.assertEqual(len(self.links(disc)), 1)
        self.conn.execute("UPDATE movies SET series_id=NULL WHERE id=%s", (disc,))
        self.assertEqual(self.links(disc), [])
        another = self.disc("SHOW", series)
        self.assertEqual(len(self.links(another)), 1)
        self.conn.execute("UPDATE series_identifiers SET identifier='0' WHERE series_id=%s", (series,))
        self.assertEqual(self.links(another), [])

    def test_no_fallback_across_namespaces_or_media_types(self):
        series = self.series()
        disc = self.disc("SHOW", series)
        self.conn.execute(
            "INSERT INTO series_identifiers(series_id, provider_id, identifier_type, identifier) "
            "VALUES (%s,'tvdb','tvdb','123'), (%s,'imdb','imdb','tt1234567')", (series, series)
        )
        self.conn.execute(
            "INSERT INTO movie_identifiers(movie_id,provider_id,identifier_type,identifier) "
            "VALUES (%s,'tmdb','movie_id',%s), (%s,'imdb','movie_id','tt1234567')", (disc, self.number, disc)
        )
        self.assertEqual(self.sync(dict(self.show, Type="Movie"))["matched"], 0)
        film = self.disc("MOVIE")
        for value in ("", "invalid", "999999999999"):
            item = dict(self.show, ProviderIds=dict(self.show["ProviderIds"], Tmdb=value))
            self.assertEqual(self.sync(item)["matched"], 0)
            self.assertEqual(self.links(film), [])
            self.assertEqual(self.links(disc), [])
        self.assertEqual(self.sync(dict(self.show, Type="Movie", ProviderIds={}))["matched"], 1)
        self.assertEqual(len(self.links(film)), 1)

    def test_failed_replacement_preserves_previous_snapshot_but_empty_success_clears_it(self):
        disc = self.disc("SHOW", self.series())
        self.sync(self.show)
        with self.assertRaises(RuntimeError):
            next_worker.persist_digital_sync("jellyfin", {"status": "needs_configuration", "items": []})
        with self.assertRaises(ValueError):
            next_worker.persist_digital_sync("jellyfin", {
                "status": "completed",
                "items": [{"externalId": "other", "title": "Other", "mediaType": "movie"}, {"title": "No ID"}],
            })
        self.assertEqual([row["external_id"] for row in self.links(disc)], ["tv"])
        self.assertEqual(self.sync()["items"], 0)
        self.assertEqual(self.links(disc), [])

    def test_upgrade_keeps_existing_movie_links(self):
        migrations = ROOT / "app" / "backend" / "migrations_next"
        self.conn.execute("CREATE SCHEMA digital_upgrade_test")
        self.conn.execute("SET LOCAL search_path TO digital_upgrade_test, public")
        self.conn.execute((migrations / "008_digital_media_sources.sql").read_text(encoding="utf-8"))
        film = self.disc("MOVIE")
        self.conn.execute(
            "INSERT INTO digital_media_sources(plugin_id,name,source_type) VALUES ('jellyfin','Jellyfin','jellyfin')"
        )
        self.conn.execute(
            "INSERT INTO digital_media_items(source_id,external_id,title,tmdb_id,matched_movie_id) "
            "SELECT id,'old','Old film',%s,%s FROM digital_media_sources", (self.number, film)
        )
        self.conn.execute((migrations / "103_digital_series_links.sql").read_text(encoding="utf-8"))
        link, = self.links(film)
        self.assertEqual(link["tmdb_id"], self.number)
        self.assertIsNone(link["tmdb_tv_id"])

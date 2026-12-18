import json
import os
import shutil
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backend import next_app, next_worker
from app.backend.next_plugins.jellyfin import plugin as jellyfin
from app.backend.next_plugins.plex import plugin as plex
from app.backend.next_views_ui import ui_preview_html


@unittest.skipUnless(os.environ.get("DATABASE_URL"), "PostgreSQL test database is not configured")
class DigitalSeriesTests(unittest.TestCase):
    def setUp(self):
        self.conn = next_worker.connect()
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        # All worker writes, including replacement of an existing source, roll back with the test.
        self.enterContext(patch.object(next_worker, "connect", return_value=nullcontext(self.conn)))
        self.conn.execute(
            "INSERT INTO plugins(id, name, version, manifest) VALUES ('jellyfin', 'Jellyfin', '1', '{}'), "
            "('plex', 'Plex', '1', '{}') "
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

    def sync(self, *items, episodes=()):
        pages = [{"Items": list(rows), "TotalRecordCount": len(rows)} for rows in (items, episodes)]
        with patch.object(jellyfin, "_get_json", side_effect=pages):
            snapshot = jellyfin.sync_library({}, self.context)
        return next_worker.persist_digital_sync("jellyfin", snapshot)

    def plex_snapshot(self, episodes, guid=None):
        context = {"settings": {"baseUrl": "http://plex:32400"}, "secrets": {"token": "test"}}
        pages = [
            '<MediaContainer><Directory type="show" key="3" title="Shows"/></MediaContainer>',
            '<MediaContainer machineIdentifier="server-7" friendlyName="Media"/>',
            f'<MediaContainer><Directory type="show" ratingKey="80" title="{self.title}">'
            f'<Guid id="{guid or "tmdb://" + self.number}"/></Directory></MediaContainer>',
            f'<MediaContainer>{episodes}</MediaContainer>',
        ]
        with patch.object(plex, "_request_xml", side_effect=map(ET.fromstring, pages)):
            return plex.sync_library({}, context)

    def season(self, series_id, number):
        season = uuid4()
        self.conn.execute(
            "INSERT INTO series_seasons(id,public_id,series_id,season_number) VALUES (%s,%s,%s,%s)",
            (season, str(season), series_id, number),
        )
        for index in range(1, 5):
            self.conn.execute(
                "INSERT INTO series_episodes(public_id,series_id,season_id,episode_number,title) "
                "VALUES (%s,%s,%s,%s,'Episode')", (str(uuid4()), series_id, season, index),
            )
        return season

    def links(self, disc_id):
        return next_app.movie_digital_item_entities(self.conn, disc_id)

    def test_overlapping_coverage_links_to_each_episode_without_a_disc(self):
        series = self.series()
        season = self.season(series, 1)
        jf = {"Id": "jf-1", "Type": "Episode", "SeriesId": "tv", "SeasonId": "jf-season",
              "ParentIndexNumber": 1, "IndexNumber": 1}
        self.sync(self.show, episodes=[jf, dict(jf, Id="jf-3", IndexNumber=3)])
        snapshot = self.plex_snapshot(
            '<Video type="episode" ratingKey="92" grandparentRatingKey="80" parentRatingKey="85" parentIndex="1" index="2"/>'
            '<Video type="episode" ratingKey="93" grandparentRatingKey="80" parentRatingKey="85" parentIndex="1" index="3"/>'
        )
        self.assertEqual(next_worker.persist_digital_sync("plex", snapshot)["matched"], 1)
        jf_web = "https://jf.local/web/index.html#!/details?id="
        plex_web = "https://app.plex.tv/desktop/#!/server/server-7/details?key=%2Flibrary%2Fmetadata%2F"
        detail = next_app.series_detail_entity(self.conn, series)
        self.assertEqual(detail["discs"], [])
        self.assertEqual([item["web_url"] for item in detail["digitalItems"]], [jf_web + "tv", plex_web + "80"])
        season_links = detail["series"]["seasons"][0]["digitalItems"]
        self.assertEqual([item["web_url"] for item in season_links], [jf_web + "jf-season", plex_web + "85"])
        self.assertEqual([item["playback_url"] for item in season_links],
                         [jf_web + "jf-season", "plex://server/server-7/details?key=/library/metadata/85"])
        self.assertEqual(next_app.series_list_entities(self.conn, query=self.title)[0][0]["digitalItems"], detail["digitalItems"])
        episodes = next_app.season_episode_entities(self.conn, season)
        self.assertEqual([[link["web_url"] for link in e["digitalItems"]] for e in episodes], [
            [jf_web + "jf-1"], [plex_web + "92"], [jf_web + "jf-3", plex_web + "93"], [],
        ])
        self.assertEqual(episodes[2]["digitalItems"][1]["playback_url"], "plex://server/server-7/details?key=/library/metadata/93")
        self.assertFalse(any(e["discId"] or e["onDisc"] or e["watchedAt"] for e in episodes))
        for source in next_app.digital_source_entities(self.conn):
            if source["plugin_id"] in ("plex", "jellyfin"):
                self.assertEqual((source["itemCount"], source["matchedItemCount"]), (1, 1))
        disc = self.disc("SHOW", series)
        self.assertEqual({item["web_url"] for item in self.links(disc)}, {jf_web + "tv", plex_web + "80"})
        tile = next(row for row in next_app.collection_series_preview_entities(self.conn) if row["id"] == str(series))
        self.assertEqual(tile["digitalItems"], detail["digitalItems"])
        self.sync(self.show)
        with self.assertRaises(ValueError):
            next_worker.persist_digital_sync("plex", dict(snapshot, episodes=[None]))
        with self.assertRaises(RuntimeError):
            next_worker.persist_digital_sync("plex", {"status": "needs_configuration", "items": []})
        remaining = next_app.season_episode_entities(self.conn, season)
        self.assertEqual([[link["external_id"] for link in e["digitalItems"]] for e in remaining], [[], ["92"], ["93"], []])
        self.assertEqual(next_app.season_entities(self.conn, series)[0]["digitalItems"], season_links[1:])
        next_worker.persist_digital_sync("plex", self.plex_snapshot(""))
        self.assertFalse(any(e["digitalItems"] for e in next_app.season_episode_entities(self.conn, season)))
        self.assertEqual(next_app.season_entities(self.conn, series)[0]["digitalItems"], [])

    def test_season_links_require_one_available_parent_per_source_not_local_episodes(self):
        series = self.series()
        self.season(series, 0)
        self.season(series, 1)
        self.conn.execute("DELETE FROM series_episodes WHERE series_id=%s", (series,))

        def ids():
            return [[link["external_id"] for link in season["digitalItems"]]
                    for season in next_app.series_entity(self.conn, series)["seasons"]]

        jf = {"Id": "a", "Type": "Episode", "SeriesId": "tv", "ParentIndexNumber": 0, "IndexNumber": 7}
        self.sync(self.show, episodes=[jf])
        self.assertEqual(ids(), [[], []])
        self.sync(self.show, episodes=[
            dict(jf, SeasonId="shared"), dict(jf, Id="b", SeasonId="shared", ParentIndexNumber=1),
        ])
        self.assertEqual(ids(), [[], []])
        self.sync(self.show, episodes=[
            dict(jf, SeasonId="specials"), dict(jf, Id="virtual", SeasonId="missing", LocationType="Virtual"),
            dict(jf, Id="unknown", SeasonId="other", ParentIndexNumber=None),
            dict(jf, Id="regular", SeasonId="tv", ParentIndexNumber=1),
            dict(jf, Id="another", SeasonId="a", ParentIndexNumber=1),
        ])
        next_worker.persist_digital_sync("plex", self.plex_snapshot(
            '<Video type="episode" ratingKey="92" grandparentRatingKey="80" parentRatingKey="85" parentIndex="0" index="1"/>'
            '<Video type="episode" ratingKey="93" grandparentRatingKey="80" parentRatingKey="86" parentIndex="1" index="2">'
            '<Media><Part accessible="0"/></Media></Video>'
        ))
        self.assertEqual(ids(), [["specials", "85"], []])
        self.sync(self.show, dict(self.show, Id="copy"), episodes=[
            dict(jf, SeasonId="specials"), dict(jf, Id="b", SeriesId="copy", SeasonId="conflict"),
        ])
        self.assertEqual(ids(), [["85"], []])
        self.sync(self.show, episodes=[dict(jf, SeasonId="new", ParentIndexNumber=1)])
        self.assertEqual(ids(), [["85"], ["new"]])
        self.conn.execute("UPDATE digital_media_sources SET enabled=false WHERE plugin_id='plex'")
        self.assertEqual(ids(), [[], ["new"]])
        self.series()
        self.assertEqual(ids(), [[], []])

    def test_specials_ranges_unavailable_data_and_ambiguous_matches(self):
        series = self.series()
        specials = self.season(series, 0)
        regular = self.season(series, 1)
        jf = {"Id": "double", "Type": "Episode", "SeriesId": "tv", "ParentIndexNumber": 0, "IndexNumber": 1}
        self.sync(self.show, episodes=[
            dict(jf, IndexNumberEnd=2), dict(jf, Id="no-season", ParentIndexNumber=None, IndexNumber=3),
            dict(jf, Id="wrong-show", SeriesId="80", IndexNumber=3), dict(jf, Id="rev", IndexNumber=4, IndexNumberEnd=3),
            dict(jf, Id="a", IndexNumber=4), dict(jf, Id="b", IndexNumber=4),
        ])
        video = '<Video type="episode" ratingKey="92" grandparentRatingKey="80" parentIndex="0" index="2" indexEnd="3"/>'
        for guid in ("tvdb://" + self.number, "tmdb://invalid", "imdb://tt1234567"):
            self.assertEqual(next_worker.persist_digital_sync("plex", self.plex_snapshot(video, guid))["matched"], 0)
        next_worker.persist_digital_sync("plex", self.plex_snapshot(video))

        def ids(season):
            return [[link["external_id"] for link in e["digitalItems"]]
                    for e in next_app.season_episode_entities(self.conn, season)]

        self.assertEqual(ids(specials), [["double"], ["double", "92"], ["92"], []])
        self.assertEqual(ids(regular), [[], [], [], []])
        self.conn.execute("UPDATE digital_media_sources SET machine_id=NULL WHERE plugin_id='plex'")
        self.assertEqual(ids(specials), [["double"], ["double"], [], []])
        self.series()
        self.assertEqual(ids(specials), [[], [], [], []])
        self.assertEqual(next_app.series_detail_entity(self.conn, series)["digitalItems"], [])

    @unittest.skipUnless(shutil.which("node"), "Node.js renders the PWA cards")
    def test_read_only_cards_use_only_their_own_web_links(self):
        series = self.series()
        season = self.season(series, 1)
        self.season(series, 2)
        self.sync(self.show, episodes=[
            {"Id": "jf-5", "Type": "Episode", "SeriesId": "tv", "SeasonId": "season-1",
             "ParentIndexNumber": 1, "IndexNumber": 1},
        ])
        next_worker.persist_digital_sync("plex", self.plex_snapshot(
            '<Video type="episode" ratingKey="92" grandparentRatingKey="80" parentRatingKey="85" parentIndex="1" index="1"/>'
        ))
        episodes = next_app.season_episode_entities(self.conn, season)
        seasons = next_app.season_entities(self.conn, series)
        series_row = next_app.series_list_entities(self.conn, query=self.title)[0][0]
        html = ui_preview_html({}, app_mode=True)

        def function(name):
            start = html.index(f"function {name}(")
            return html[start:html.index("\n    }", start) + 6]

        script = "\n".join(function(name) for name in (
            "escapeHtml", "pluginDisplayName", "digitalSourceLogoHtml", "digitalPlaybackLinkCard",
            "seriesDigitalLinksHtml", "seriesEpisodeCode", "seriesEpisodeCardHtml", "seriesPosterCardHtml",
            "seriesSeasonTitle", "seriesSeasonStageHtml",
        ))
        script += f"\nconst episodes = {json.dumps(episodes)}, series = {json.dumps(series_row)};\n"
        script += f"const seasons = {json.dumps(seasons)};\n"
        script += """
const tNext = (_, fallback) => fallback, preferences = {};
const itemMovieRows = () => [], itemPosterUrl = () => 'poster', itemYearLabel = () => '';
const seriesSeasonSummaryText = () => '', debugIdHtml = () => '';
const tile = seriesPosterCardHtml({series}, 1);
preferences.show_digital_badge_on_tiles = false;
episodes[1].digitalItems = [{plugin_id:'plex', playback_url:'plex://server/7'}];
console.log(JSON.stringify([tile, seriesPosterCardHtml({series}, 1),
  ...seasons.map(s => seriesSeasonStageHtml(seasons, new Set(), s)),
  ...episodes.map(e => seriesEpisodeCardHtml(e, 1, false))]));
"""
        result = subprocess.run(["node"], input=script, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        tile, hidden, stage, empty, first, *others = json.loads(result.stdout)
        self.assertLess(tile.index("</button>"), tile.index("<a "))
        self.assertIn("details?id=tv", tile)
        self.assertIn("metadata%2F80", tile)
        self.assertNotIn("<a ", hidden)
        self.assertEqual(stage.count("<a "), 2)
        self.assertIn('href="https://jf.local/web/index.html#!/details?id=season-1"', stage)
        self.assertIn('href="https://app.plex.tv/desktop/#!/server/server-7/details?key=%2Flibrary%2Fmetadata%2F85"', stage)
        self.assertNotIn("<a ", empty)
        self.assertIn('href="https://jf.local/web/index.html#!/details?id=jf-5"', first)
        self.assertIn('href="https://app.plex.tv/desktop/#!/server/server-7/details?key=%2Flibrary%2Fmetadata%2F92"', first)
        self.assertNotIn("<button", first)
        self.assertNotIn("<a ", "".join(others))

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

    def test_upgrade_preserves_movie_and_episode_links_until_resync_supplies_season_ids(self):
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
        self.conn.execute((migrations / "104_digital_episode_links.sql").read_text(encoding="utf-8"))
        series = self.series()
        season = self.season(series, 1)
        self.conn.execute("UPDATE digital_media_sources SET base_url='https://jf.local'")
        self.conn.execute(
            "INSERT INTO digital_media_items(source_id,external_id,title,media_type,tmdb_tv_id) "
            "SELECT id,'tv','Show','show',%s FROM digital_media_sources", (self.number,)
        )
        self.conn.execute(
            "INSERT INTO digital_media_episodes(show_item_id,external_id,season_number,episode_number,episode_number_end,playback_url) "
            "SELECT id,'episode',1,1,1,'https://jf.local/episode' FROM digital_media_items WHERE external_id='tv'"
        )
        self.conn.execute((migrations / "105_digital_season_links.sql").read_text(encoding="utf-8"))
        self.assertEqual(next_app.season_entities(self.conn, series)[0]["digitalItems"], [])
        self.assertEqual(next_app.season_episode_entities(self.conn, season)[0]["digitalItems"][0]["external_id"], "episode")
        link, = self.links(film)
        self.assertEqual(link["tmdb_id"], self.number)
        self.assertIsNone(link["tmdb_tv_id"])
        self.sync(self.show, episodes=[
            {"Id": "episode", "Type": "Episode", "SeriesId": "tv", "SeasonId": "parent",
             "ParentIndexNumber": 1, "IndexNumber": 1},
        ])
        self.assertEqual(next_app.season_entities(self.conn, series)[0]["digitalItems"][0]["external_id"], "parent")

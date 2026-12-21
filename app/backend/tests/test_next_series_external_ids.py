"""A series may be identified by TheTVDB and IMDb ids a person typed.

What is pinned here is the rule around those two ids, not the storing: that a
typed id is checked against its namespace and a pasted page address reduced to
the id, that a source resolves an IMDb or TheTVDB id by *id* and never by title,
and that the television id it finds is stated back so the host can file it.
"""

import os
import sys
import unittest


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins.movievault_v2 import plugin as movievault
from app.backend.next_plugins.omdb import plugin as omdb
from app.backend.next_plugins.tmdb import plugin as tmdb
from app.backend.next_plugins.tvdb import plugin as tvdb
from app.backend.next_series import (
    SERIES_IDENTIFIER_ORDER,
    normalize_series_identifier,
    provider_series_payload,
)


class NormalizeTests(unittest.TestCase):
    def test_imdb_accepts_an_id_and_a_page_address(self):
        for raw in ("tt0903747", " TT0903747 ", "https://www.imdb.com/title/tt0903747/", "imdb.com/nl/title/tt0903747/?ref_=x"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_series_identifier("imdb", raw), "tt0903747")

    def test_imdb_refuses_what_is_not_a_title_id(self):
        for raw in ("0903747", "nm0000001", "tt", "tt12", "breaking bad", ""):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_series_identifier("imdb", raw))

    def test_television_ids_are_numbers_and_urls_are_reduced(self):
        self.assertEqual(normalize_series_identifier("tvdb", "81189"), "81189")
        self.assertEqual(
            normalize_series_identifier("tvdb", "https://thetvdb.com/dereferrer/series?id=81189"), "81189"
        )
        self.assertEqual(
            normalize_series_identifier("tmdb_tv", "https://www.themoviedb.org/tv/1396-breaking-bad"), "1396"
        )
        for kind in ("tvdb", "tmdb_tv"):
            self.assertIsNone(normalize_series_identifier(kind, "tt0903747"))
            self.assertIsNone(normalize_series_identifier(kind, "12a"))

    def test_an_unknown_namespace_is_passed_through_trimmed(self):
        self.assertEqual(normalize_series_identifier("fanart", " abc "), "abc")


class ProviderPayloadTests(unittest.TestCase):
    def test_imdb_is_one_more_stated_namespace_asked_last(self):
        payload = provider_series_payload(
            {"providerId": "x", "title": "T", "imdbId": "tt0903747", "tvdbId": "81189", "tmdbTvId": "1396"}
        )
        self.assertEqual(
            [entry["identifier_type"] for entry in payload["identifiers"]], ["tmdb_tv", "tvdb", "imdb"]
        )
        self.assertEqual(SERIES_IDENTIFIER_ORDER[-1], "imdb")

    def test_a_malformed_imdb_id_is_not_a_statement(self):
        payload = provider_series_payload({"providerId": "x", "title": "T", "tvdbId": "81189", "imdbId": "nope"})
        self.assertEqual([entry["identifier_type"] for entry in payload["identifiers"]], ["tvdb"])


class TmdbResolutionTests(unittest.TestCase):
    def _run(self, identifiers, responses):
        calls = []

        def fake_request(context, path, **params):
            calls.append((path, params))
            return responses.get(path, {})

        original_request, original_details = tmdb._request, tmdb._series_details_request
        tmdb._request = fake_request
        tmdb._series_details_request = lambda context, tv_id: {"id": int(tv_id), "name": "Example"}
        try:
            return tmdb.series_details({"seriesIdentifiers": identifiers}, {}), calls
        finally:
            tmdb._request, tmdb._series_details_request = original_request, original_details

    def test_an_imdb_id_is_resolved_through_find_and_stated_back(self):
        result, calls = self._run(
            {"imdb": "tt0903747"}, {"/find/tt0903747": {"tv_results": [{"id": 1396}]}}
        )
        self.assertEqual(calls[0][0], "/find/tt0903747")
        self.assertEqual(calls[0][1]["external_source"], "imdb_id")
        self.assertEqual(result["status"], "hit")
        self.assertEqual(result["seriesIdentifiers"]["tmdb_tv"], "1396")

    def test_a_tvdb_id_is_resolved_through_find(self):
        result, calls = self._run({"tvdb": "81189"}, {"/find/81189": {"tv_results": [{"id": 1396}]}})
        self.assertEqual(calls[0][1]["external_source"], "tvdb_id")
        self.assertEqual(result["seriesIdentifiers"]["tmdb_tv"], "1396")

    def test_a_film_id_finds_nothing_rather_than_the_wrong_work(self):
        result, _ = self._run({"imdb": "tt0111161"}, {"/find/tt0111161": {"movie_results": [{"id": 278}]}})
        self.assertEqual(result, {"status": "miss", "provider": "tmdb"})

    def test_a_stored_television_id_is_never_re_resolved(self):
        result, calls = self._run({"tmdb_tv": "1396", "imdb": "tt0903747"}, {})
        self.assertEqual(calls, [])
        self.assertNotIn("tmdb_tv", result["seriesIdentifiers"])


class TvdbResolutionTests(unittest.TestCase):
    def _run(self, identifiers, responses):
        calls = []

        def fake_request(context, path, **params):
            calls.append(path)
            return responses.get(path, {"name": "Example", "seasons": []} if "/extended" in path else [])

        original = tvdb._request
        tvdb._request = fake_request
        try:
            return tvdb.series_details({"seriesIdentifiers": identifiers}, {}), calls
        finally:
            tvdb._request = original

    def test_an_imdb_id_is_resolved_through_remoteid(self):
        result, calls = self._run(
            {"imdb": "tt0903747"}, {"/search/remoteid/tt0903747": [{"series": {"id": 81189}}]}
        )
        self.assertEqual(calls[0], "/search/remoteid/tt0903747")
        self.assertEqual(calls[1], "/series/81189/extended")
        self.assertEqual(result["seriesIdentifiers"], {"tvdb": "81189"})

    def test_only_a_series_entry_counts(self):
        result, _ = self._run(
            {"imdb": "tt0111161"}, {"/search/remoteid/tt0111161": [{"movie": {"id": 5}}]}
        )
        self.assertEqual(result, {"status": "miss", "provider": "tvdb"})

    def test_a_stored_tvdb_id_is_used_as_it_is(self):
        result, calls = self._run({"tvdb": "81189", "imdb": "tt0903747"}, {})
        self.assertEqual(calls, ["/series/81189/extended"])
        self.assertNotIn("seriesIdentifiers", result)


class SearchBySeriesTitleTests(unittest.TestCase):
    """A person typing a show's title gets the ids to pick from, as for films."""

    def test_omdb_asks_for_series_only_and_names_the_namespace(self):
        calls = []

        def fake_request(context, **params):
            calls.append(params)
            return {"Search": [
                {"Title": "Breaking Bad", "Year": "2008\u20132013", "imdbID": "tt0903747", "Poster": "N/A"},
                {"Title": "No id", "Year": "2000", "imdbID": ""},
            ]}

        original, omdb._request = omdb._request, fake_request
        try:
            result = omdb.search_series({"title": "Breaking Bad", "year": "2008"}, {})
        finally:
            omdb._request = original
        self.assertEqual(calls[0]["type"], "series")
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual((item["identifierType"], item["identifier"], item["year"]), ("imdb", "tt0903747", "2008"))

    def test_an_empty_title_is_skipped(self):
        self.assertEqual(omdb.search_series({"title": " "}, {})["status"], "skipped")

    def test_the_candidate_search_refuses_an_unknown_provider(self):
        from app.backend.next_metadata import search_series_identifier_candidates

        self.assertEqual(search_series_identifier_candidates(None, "fanart", "Fargo")["status"], "unsupported")


class TmdbSeriesIdFieldTests(unittest.TestCase):
    """The series page has a TMDb field, stored in the television namespace."""

    def test_the_page_has_a_tmdb_field_and_search_button(self):
        from app.backend import next_views_ui

        source = open(next_views_ui.__file__, encoding="utf-8").read()
        self.assertIn('id="seriesTmdbIdInput"', source)
        self.assertIn('data-series-id-search="tmdb"', source)
        self.assertIn('identifierType: "tmdb_tv"', source)

    def test_tmdb_is_searched_in_the_television_namespace(self):
        from app.backend import next_metadata

        self.assertEqual(next_metadata.SERIES_IDENTIFIER_SEARCH_SOURCES["tmdb"], "tmdb")
        self.assertEqual(next_metadata.SERIES_IDENTIFIER_SEARCH_TYPES["tmdb"], "tmdb_tv")


class SeriesEditScreenLayoutTests(unittest.TestCase):
    """The series edit screen is sectioned like the container one."""

    @staticmethod
    def _source():
        from app.backend import next_views_ui

        return open(next_views_ui.__file__, encoding="utf-8").read()

    def test_the_edit_screen_has_release_seasons_identifiers_and_text_sections(self):
        source = self._source()
        card = source.index('id="seriesEditCard"')
        end = source.index('id="seriesDetailDiscsPanel"')
        for section in (
            "seriesEditSectionRelease",
            "seriesEditSectionSeasons",
            "seriesEditSectionIdentifiers",
            "seriesEditSectionText",
        ):
            self.assertIn(f'id="{section}"', source[card:end], section)
        self.assertIn('id="seriesExternalIds"', source[card:end])

    def test_the_discs_and_seasons_cards_are_moved_into_the_edit_screen_not_copied(self):
        source = self._source()
        self.assertEqual(source.count('id="seriesDetailDiscs"'), 1)
        self.assertEqual(source.count('id="seriesDetailSeasons"'), 1)
        self.assertIn('["seriesDetailDiscsCard", "seriesDetailSeasonsCard"]', source)


class MovieVaultSeriesTests(unittest.TestCase):
    """MovieVault states identity and structure, never prose."""

    @staticmethod
    def _record(**overrides):
        record = {
            "recordType": "release",
            "releaseId": "5d1f0c1e-2b0c-4c63-9d0c-111111111111",
            "workType": "tv",
            "canonicalTitle": "Breaking Bad",
            "providerIds": {"tvdb": "81189", "tmdb_tv": "1396", "imdb": "tt0903747"},
            "seasons": [
                {"seasonNumber": 1, "title": "Season 1", "releaseYear": 2008, "episodeCount": 7},
                {"seasonNumber": 2, "episodeCount": 13},
            ],
        }
        record.update(overrides)
        return record

    def _run(self, identifiers, records):
        asked = []

        def callback(request):
            asked.append(request)
            return {"results": records}

        result = movievault.series_details(
            {"seriesIdentifiers": identifiers}, {"movievaultV2Lookup": callback}
        )
        return result, asked

    def test_it_asks_by_id_and_states_the_ids_the_series_lacks(self):
        result, asked = self._run({"tvdb": "81189"}, [self._record()])
        self.assertEqual(asked[0]["kind"], "series")
        self.assertEqual(asked[0]["identifiers"], {"tvdb": "81189"})
        self.assertEqual(result["status"], "hit")
        self.assertEqual(result["seriesIdentifiers"], {"tmdb_tv": "1396", "imdb": "tt0903747"})
        self.assertEqual([s["seasonNumber"] for s in result["seasons"]], [1, 2])
        self.assertEqual(result["seasons"][0]["year"], 2008)

    def test_it_supplies_no_prose_and_no_artwork(self):
        result, _ = self._run({"imdb": "tt0903747"}, [self._record(posterUrl="https://x/p.jpg")])
        self.assertEqual(set(result["series"]), {"title"})

    def test_a_release_of_a_different_show_is_discarded(self):
        other = self._record(providerIds={"tvdb": "99999", "imdb": "tt0903747", "tmdb_tv": "7"})
        result, _ = self._run({"tvdb": "81189", "imdb": "tt0903747"}, [other])
        self.assertEqual(result, {"status": "miss", "provider": "movievault_v2"})

    def test_a_film_record_is_not_a_series(self):
        result, _ = self._run({"imdb": "tt0111161"}, [self._record(workType="film")])
        self.assertEqual(result["status"], "miss")

    def test_no_id_means_no_question(self):
        result, asked = self._run({}, [self._record()])
        self.assertEqual(result["status"], "miss")
        self.assertEqual(asked, [])

    def test_an_unavailable_catalogue_is_a_miss(self):
        def boom(request):
            raise RuntimeError("resync")

        result = movievault.series_details({"seriesIdentifiers": {"tvdb": "1"}}, {"movievaultV2Lookup": boom})
        self.assertEqual(result, {"status": "miss", "provider": "movievault_v2"})


if __name__ == "__main__":
    unittest.main()

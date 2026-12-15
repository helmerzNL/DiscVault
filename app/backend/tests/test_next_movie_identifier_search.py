"""Picking a TMDb or IMDb id from a title search instead of typing it.

The candidate shape is the contract with the edit panel: selecting a result
fills the id, the canonical title, the original title and the year, so each
candidate has to carry all four -- and a source that answers without an id for
the asked provider must not produce a blank row that selects to nothing.
"""

import os
import sys
import unittest
from unittest import mock

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_metadata


PLUGIN = {"id": "tmdb", "capabilities": ["search_title"], "manifest": {}}


def _search(provider, items, plugin_id="tmdb", plugin=PLUGIN):
    plugin = dict(plugin, id=plugin_id)
    execution = {"status": "ok", "result": {"items": items}}
    with mock.patch.object(next_metadata, "metadata_source_plugins", return_value=[plugin]), \
         mock.patch.object(next_metadata, "plugin_config_from_db", return_value={}), \
         mock.patch.object(next_metadata, "plugin_requires_config", return_value=False), \
         mock.patch.object(next_metadata, "plugin_execution_context", return_value={}), \
         mock.patch.object(next_metadata, "run_cached_plugin_entrypoint", return_value=execution) as run:
        return next_metadata.search_movie_identifier_candidates(None, provider, "Heat", "1995"), run


class IdentifierSearchTests(unittest.TestCase):
    def test_tmdb_candidates_carry_what_selecting_fills_in(self):
        result, run = _search("tmdb", [
            {"tmdbId": 949, "title": "Heat", "originalTitle": "Heat", "year": "1995", "posterUrl": "https://x/p.jpg"},
        ])
        self.assertEqual(result["status"], "hit")
        item = result["items"][0]
        self.assertEqual(
            (item["identifier"], item["title"], item["originalTitle"], item["year"]),
            ("949", "Heat", "Heat", "1995"),
        )
        self.assertEqual(run.call_args.args[1:4], ("tmdb", "search_title", {"title": "Heat", "year": "1995"}))

    def test_imdb_is_answered_by_omdb_and_keyed_on_the_imdb_id(self):
        result, run = _search(
            "imdb",
            [{"imdbId": "tt0113277", "title": "Heat", "year": "1995"}, {"title": "no id"}],
            plugin_id="omdb",
        )
        self.assertEqual([i["identifier"] for i in result["items"]], ["tt0113277"])
        self.assertEqual(run.call_args.args[1], "omdb")

    def test_a_source_that_is_not_enabled_is_reported_not_guessed(self):
        with mock.patch.object(next_metadata, "metadata_source_plugins", return_value=[]):
            result = next_metadata.search_movie_identifier_candidates(None, "tmdb", "Heat")
        self.assertEqual(result["status"], "unavailable")

    def test_unknown_provider_and_blank_title_ask_nothing(self):
        self.assertEqual(next_metadata.search_movie_identifier_candidates(None, "tvdb", "Heat")["status"], "unsupported")
        self.assertEqual(next_metadata.search_movie_identifier_candidates(None, "tmdb", "  ")["status"], "skipped")

    def test_a_garbled_year_is_dropped_rather_than_sent(self):
        _, run = _search("tmdb", [])
        with mock.patch.object(next_metadata, "metadata_source_plugins", return_value=[PLUGIN]), \
             mock.patch.object(next_metadata, "plugin_config_from_db", return_value={}), \
             mock.patch.object(next_metadata, "plugin_requires_config", return_value=False), \
             mock.patch.object(next_metadata, "plugin_execution_context", return_value={}), \
             mock.patch.object(next_metadata, "run_cached_plugin_entrypoint", return_value={"status": "ok", "result": {}}) as run:
            next_metadata.search_movie_identifier_candidates(None, "tmdb", "Heat", "19x5")
        self.assertEqual(run.call_args.args[3], {"title": "Heat", "year": ""})


def _movievault_search(result=None, error=None, title="Heat", year="1995"):
    from app.backend import next_app

    next_app._movievault_identifier_search_cache.clear()
    patches = [
        mock.patch.object(next_app, "movievault_v2_release_details_settings", return_value={}),
        mock.patch.object(
            next_app,
            "search_release_details",
            side_effect=error,
            return_value=result,
        ),
    ]
    with patches[0], patches[1] as call:
        out = next_app.search_movievault_identifier_candidates(None, title, year)
        again = next_app.search_movievault_identifier_candidates(None, title, year)
    return out, again, call


CANDIDATES = {
    "contractVersion": "release-technical-1",
    "status": "candidates",
    "film": {
        "title": "Heat",
        "year": 1995,
        "identifiers": {"tmdbMovieId": "949", "imdbId": "tt0113277"},
        "links": {},
    },
    "releases": [
        {"releaseRef": "11111111-1111-4111-8111-111111111111", "source": "canonical",
         "title": "Heat", "edition": "Steelbook", "format": "4K UHD", "countryCode": "NL"},
        {"releaseRef": "provider:abc", "source": "external", "title": "Heat"},
    ],
}


class MovieVaultIdentifierSearchTests(unittest.TestCase):
    def test_only_canonical_releases_are_offered_with_the_films_ids(self):
        out, _, _ = _movievault_search(CANDIDATES)
        self.assertEqual(out["status"], "hit")
        self.assertEqual(len(out["items"]), 1)
        item = out["items"][0]
        self.assertEqual(item["identifier"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual((item["title"], item["year"]), ("Heat", "1995"))
        self.assertEqual((item["tmdbId"], item["imdbId"]), ("949", "tt0113277"))
        self.assertIn("Steelbook", item["detail"])

    def test_a_repeated_search_is_answered_from_the_cache(self):
        _, again, call = _movievault_search(CANDIDATES)
        self.assertEqual(again["status"], "hit")
        self.assertEqual(call.call_count, 1)

    def test_a_search_that_is_still_pending_is_not_an_error_and_not_cached(self):
        from app.backend import next_app

        out, _, call = _movievault_search(
            error=next_app.MovieVaultV2Error("release_details_poll_timeout")
        )
        self.assertEqual(out["status"], "pending")
        self.assertEqual(call.call_count, 2)

    def test_a_failed_answer_is_an_error(self):
        out, _, _ = _movievault_search({"contractVersion": "release-technical-1", "status": "failed", "errorCode": "x"})
        self.assertEqual(out["status"], "error")


class EditPanelWiringTests(unittest.TestCase):
    def test_each_id_has_a_search_button_and_an_embedded_results_area(self):
        path = os.path.join(os.path.dirname(__file__), "..", "next_views_ui.py")
        source = open(path, encoding="utf-8").read()
        for provider in ("tmdb", "imdb", "movievault"):
            self.assertIn(f'data-source-id-search="{provider}"', source)
        self.assertIn('provider: "movievault_v2"', source)
        self.assertIn('id="movieEditSourceIdSearchResults"', source)
        self.assertIn("/api/next/movies/identifier-search", source)


if __name__ == "__main__":
    unittest.main()

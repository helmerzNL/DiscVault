"""The TMDb plugin asks for and prefers posters in the configured language.

Synthetic payloads only: the outbound call is replaced, so no network.
"""

import os
import sys
import unittest
from unittest import mock


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins.tmdb import plugin as tmdb


GERMAN = {"settings": {"language": "de-DE"}}

POSTERS = [
    ("textless", None, 9),
    ("english", "en", 8),
    ("german_low", "de", 1),
    ("german_high", "de", 2),
]


def _answer(posters=POSTERS):
    """A fake `_request` that filters images by language, as TMDb does."""

    def request(context, path, **params):
        wanted = params["include_image_language"].split(",")
        entries = [
            {"file_path": f"/{name}.jpg", "iso_639_1": language, "vote_average": vote}
            for name, language, vote in posters
            if (language or "null") in wanted
        ]
        return {"id": 1, "title": "A film", "name": "A show", "images": {"posters": entries, "backdrops": entries}}

    return request


def _names(urls):
    return [url.rsplit("/", 1)[1].removesuffix(".jpg") for url in urls]


def _call(entrypoint, payload, context, posters=POSTERS):
    with mock.patch.object(tmdb, "_request", _answer(posters)):
        result = getattr(tmdb, entrypoint)(payload, context)
    return result.get("movie") or result["series"]


class PosterLanguageTests(unittest.TestCase):
    ENTRYPOINTS = (
        ("lookup_external_id", {"tmdbId": "1"}),
        ("series_details", {"tmdbTvId": "1"}),
        ("show_details", {"tmdbTvId": "1"}),
    )

    def test_the_configured_language_comes_first_then_english_and_textless_by_vote(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                record = _call(entrypoint, payload, GERMAN)

                self.assertEqual(
                    _names(record["posters"]), ["german_high", "german_low", "textless", "english"]
                )
                self.assertEqual(_names([record["posterUrl"]]), ["german_high"])

    def test_without_a_poster_in_that_language_english_and_textless_still_answer(self):
        record = _call("lookup_external_id", {"tmdbId": "1"}, GERMAN, posters=POSTERS[:2])

        self.assertEqual(_names(record["posters"]), ["textless", "english"])

    def test_english_is_preferred_when_it_is_the_configured_language(self):
        record = _call("lookup_external_id", {"tmdbId": "1"}, {"settings": {}})

        self.assertEqual(_names(record["posters"]), ["english", "textless"])

    def test_backdrops_do_not_take_on_the_configured_language(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                record = _call(entrypoint, payload, GERMAN)

                self.assertEqual(_names(record["backdropUrls"]), ["textless", "english"])


if __name__ == "__main__":
    unittest.main()

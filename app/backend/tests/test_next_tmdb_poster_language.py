"""The TMDb plugin asks for and prefers posters in the configured language.

Synthetic payloads only: the outbound call is replaced, so no network.
"""

import os
import sys
import unittest
import uuid
from unittest import mock


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins.tmdb import plugin as tmdb

try:
    import psycopg
    from psycopg.rows import dict_row

    from app.backend import next_metadata
except ModuleNotFoundError:
    psycopg = next_metadata = dict_row = None


DATABASE_URL = os.environ.get("DATABASE_URL")


GERMAN = {"settings": {"language": "de-DE"}}

POSTERS = [
    ("textless", None, 9),
    ("english", "en", 8),
    ("german_low", "de", 1),
    ("german_high", "de", 2),
]


CROWDED = [(f"german_{n}", "de", n) for n in range(20)] + [(f"english_{n}", "en", n) for n in range(5)]


def _answer(posters=POSTERS, poster_path=None):
    """A fake `_request` that filters images by language, as TMDb does."""

    def request(context, path, **params):
        wanted = params["include_image_language"].split(",")
        entries = [
            {"file_path": f"/{name}.jpg", "iso_639_1": language, "vote_average": vote}
            for name, language, vote in posters
            if (language or "null") in wanted
        ]
        return {"id": 1, "title": "A film", "name": "A show", "images": {"posters": entries, "backdrops": entries}, "poster_path": poster_path}

    return request


def _names(urls):
    return [url.rsplit("/", 1)[1].removesuffix(".jpg") for url in urls]


def _call(entrypoint, payload, context, posters=POSTERS, poster_path=None):
    with mock.patch.object(tmdb, "_request", _answer(posters, poster_path)):
        result = getattr(tmdb, entrypoint)(payload, context)
    return result.get("movie") or result["series"]


class PosterLanguageTests(unittest.TestCase):
    ENTRYPOINTS = (
        ("lookup_external_id", {"tmdbId": "1"}),
        ("series_details", {"tmdbTvId": "1"}),
        ("show_details", {"tmdbTvId": "1"}),
    )

    def test_the_configured_language_comes_first_then_english_then_textless(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                record = _call(entrypoint, payload, GERMAN)

                self.assertEqual(
                    _names(record["posters"]), ["german_high", "german_low", "english", "textless"]
                )
                self.assertEqual(_names([record["posterUrl"]]), ["german_high"])

    def test_without_a_poster_in_that_language_english_and_textless_still_answer(self):
        record = _call("lookup_external_id", {"tmdbId": "1"}, GERMAN, posters=POSTERS[:2])

        self.assertEqual(_names(record["posters"]), ["english", "textless"])

    def test_english_is_preferred_when_it_is_the_configured_language(self):
        record = _call("lookup_external_id", {"tmdbId": "1"}, {"settings": {}})

        self.assertEqual(_names(record["posters"]), ["english", "textless"])

    def test_english_keeps_a_place_when_the_configured_language_fills_the_list(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                record = _call(entrypoint, payload, GERMAN, posters=CROWDED)

                self.assertEqual(
                    _names(record["posters"]),
                    [f"german_{n}" for n in range(19, 12, -1)] + ["english_4", "english_3", "english_2"],
                )
                self.assertEqual(_names([record["posterUrl"]]), ["german_19"])

    def test_a_single_english_poster_takes_only_one_place(self):
        record = _call(
            "lookup_external_id", {"tmdbId": "1"}, GERMAN, posters=CROWDED[:20] + [("english", "en", 0)]
        )

        self.assertEqual(
            _names(record["posters"]), [f"german_{n}" for n in range(19, 10, -1)] + ["english"]
        )

    def test_the_best_english_posters_survive_around_the_list_limit(self):
        for german in (0, 6, 7, 8, 9, 10, 11):
            for english in (0, 1, 2, 3, 4, 5):
                posters = [(f"german_{n}", "de", n) for n in range(german)]
                posters += [(f"english_{n}", "en", n) for n in range(english)]
                # English gets what the German ones leave open, and never less than its three places.
                kept = min(english, max(3, 10 - german))
                expected = [f"german_{n}" for n in reversed(range(german))][: 10 - kept]
                expected += [f"english_{n}" for n in reversed(range(english))][:kept]
                with self.subTest(german=german, english=english):
                    record = _call("lookup_external_id", {"tmdbId": "1"}, GERMAN, posters=posters)

                    self.assertEqual(_names(record["posters"]), expected)

    def test_eight_or_nine_posters_in_the_language_do_not_push_out_english(self):
        english = [(f"english_{n}", "en", n) for n in range(5)]
        for german, kept in ((8, [4, 3, 2]), (9, [4, 3, 2])):
            posters = [(f"german_{n}", "de", n) for n in range(german)] + english
            for entrypoint, payload in self.ENTRYPOINTS:
                with self.subTest(german=german, entrypoint=entrypoint):
                    record = _call(entrypoint, payload, GERMAN, posters=posters)

                    self.assertEqual(
                        _names(record["posters"]),
                        [f"german_{n}" for n in range(german - 1, german - 8, -1)]
                        + [f"english_{n}" for n in kept],
                    )

    def test_without_the_configured_language_english_leads_and_fills_the_list(self):
        posters = [(f"textless_{n}", None, 9) for n in range(12)] + [(f"english_{n}", "en", n) for n in range(12)]
        for entrypoint, payload in self.ENTRYPOINTS:
            for context in (GERMAN, {"settings": {"language": "en-US"}}):
                with self.subTest(entrypoint=entrypoint, context=context):
                    record = _call(entrypoint, payload, context, posters=posters)

                    self.assertEqual(_names(record["posters"]), [f"english_{n}" for n in range(11, 1, -1)])

    def test_poster_path_answers_only_when_no_poster_is_listed(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                empty = _call(entrypoint, payload, GERMAN, posters=[], poster_path="/default.jpg")
                listed = _call(entrypoint, payload, GERMAN, posters=POSTERS[1:2], poster_path="/default.jpg")

                self.assertEqual(_names(empty["posters"]), ["default"])
                self.assertEqual(_names(listed["posters"]), ["english"])

    def test_backdrops_do_not_take_on_the_configured_language(self):
        for entrypoint, payload in self.ENTRYPOINTS:
            with self.subTest(entrypoint=entrypoint):
                record = _call(entrypoint, payload, GERMAN)

                self.assertEqual(_names(record["backdropUrls"]), ["textless", "english"])


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class StoredPosterLanguageTests(unittest.TestCase):
    """What the Posters tab reads: the links, not only the plugin's answer."""

    EXPECTED = [f"german_{n}" for n in range(19, 12, -1)] + ["english_4", "english_3", "english_2"]

    def setUp(self):
        self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        # Nothing is committed: closing the connection leaves the database as found.
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)

    def _result(self, entrypoint, payload):
        with mock.patch.object(tmdb, "_request", _answer(CROWDED)):
            return getattr(tmdb, entrypoint)(payload, GERMAN)

    def _stored(self, entity_type, entity_id):
        rows = self.conn.execute(
            """
            SELECT ma.source_url, em.is_primary
            FROM entity_media em
            JOIN media_assets ma ON ma.id = em.media_id
            WHERE em.entity_type=%s AND em.entity_id=%s AND em.role='poster'
              AND em.deleted_at IS NULL AND em.hidden_at IS NULL
            ORDER BY em.is_primary DESC, em.sort_order
            """,
            (entity_type, entity_id),
        ).fetchall()
        self.assertEqual([row["is_primary"] for row in rows], [True] + [False] * (len(rows) - 1))
        return _names([row["source_url"] for row in rows])

    def test_a_film_and_a_show_store_the_english_posters_too(self):
        for entrypoint, payload, media_type in (
            ("movie_details", {"tmdbId": "1"}, "MOVIE"),
            ("show_details", {"tmdbTvId": "1"}, "SHOW"),
        ):
            with self.subTest(entrypoint=entrypoint):
                movie_id = uuid.uuid4()
                self.conn.execute(
                    "INSERT INTO movies (id, public_id, title, sort_title, media_type) VALUES (%s, %s, 'A', 'a', %s)",
                    (movie_id, f"poster-language-{movie_id}", media_type),
                )
                result = next_metadata.canonicalize_plugin_result(
                    "tmdb", entrypoint, self._result(entrypoint, payload)
                )
                proposal = next_metadata.merge_metadata_results(
                    current={},
                    technical_current={},
                    results=[result],
                    overwrite_enabled=False,
                    target_format="Blu-ray",
                )
                next_metadata.apply_metadata_proposal(self.conn, movie_id, proposal)

                self.assertEqual(self._stored("movie", movie_id), self.EXPECTED)

    def test_a_series_stores_the_english_posters_too(self):
        series_id = uuid.uuid4()
        self.conn.execute(
            "INSERT INTO series (id, public_id, title, sort_title) VALUES (%s, %s, 'A', 'a')",
            (series_id, f"poster-language-{series_id}"),
        )
        merged = next_metadata.merge_series_details(
            [("tmdb", self._result("series_details", {"tmdbTvId": "1"}))]
        )
        next_metadata.apply_series_artwork(self.conn, series_id, merged)

        self.assertEqual(self._stored("series", series_id), self.EXPECTED)


if __name__ == "__main__":
    unittest.main()

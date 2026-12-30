"""The import preview must classify exactly what the writer will do.

`import_source_conflicts` (the preview, in next_app.py) and
`import_movie_existing_id` (the writer, in next_worker.py) used to carry two
hand-written copies of "is this the same film". They drifted: the preview took
whichever row Postgres happened to return first, applied no format check, and
matched against any provider identifier a plugin returned - not just the two
(`tmdb`/`imdb`) the writer ever persists or queries. Worse, the preview never
saw its own earlier items: a batch importing "Alien" twice previewed two
creates while the writer put the second on top of the first (#791).

That in-batch merge is gone on both sides since #1048: two rows of one file
are two discs, so a row never matches a film an earlier row of the same run
wrote, and a library film is matched by one row only.

Both sides now call the shared `resolve_import_identity_match` in
next_common.py. These tests reproduce the batch shapes that used to diverge:
duplicate rows within one import (the direct #791 reproduction), an existing
DB row a batch item should attach to instead of creating, and a plain unique
row that must stay a "new" verdict either way.
"""

from __future__ import annotations

import os
import sys
import unittest


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_app


class FakeCursor:
    """Answers the handful of SELECTs `import_source_conflicts` issues.

    Routes by a substring of the query text rather than modelling a real
    database, since the preview's SQL shapes are the thing under test (they
    must match the writer's) - not a SQL engine.
    """

    def __init__(self, movies: list[dict], identifiers: list[tuple[str, str, str]]):
        self.movies = movies
        self.identifiers = identifiers
        self._pending: list[dict] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, query: str, params: tuple = ()) -> None:
        flat = " ".join(query.split())
        if "to_regclass" in flat:
            self._pending = [{"table_name": "public.movies"}]
            return
        if "FROM movies WHERE barcode" in flat:
            (barcode,) = params
            self._pending = [m for m in self.movies if m.get("barcode") == barcode][:1]
            return
        if "FROM movie_identifiers" in flat:
            provider, identifier = params
            movie_ids = {mid for (p, ident, mid) in self.identifiers if p == provider and ident == identifier}
            rows = [m for m in self.movies if m["id"] in movie_ids]
            rows.sort(key=lambda m: m.get("_order", 0), reverse=True)
            self._pending = rows
            return
        if "lower(title)=lower" in flat:
            match_title, match_year = params
            rows = [
                m
                for m in self.movies
                if m["title"].casefold() == match_title.casefold() and m["year"] == match_year
            ]
            rows.sort(key=lambda m: m.get("_order", 0), reverse=True)
            self._pending = rows
            return
        self._pending = []

    def fetchall(self) -> list[dict]:
        return self._pending

    def fetchone(self):
        return self._pending[0] if self._pending else None


class FakeConn:
    def __init__(self, movies: list[dict], identifiers: list[tuple[str, str, str]] | None = None):
        self.movies = movies
        self.identifiers = identifiers or []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.movies, self.identifiers)


def _movie(id_, title, year, barcode="", format_="", order=0) -> dict:
    return {"id": id_, "title": title, "year": year, "barcode": barcode, "format": format_, "_order": order}


class ImportPreviewMatchesWriterTests(unittest.TestCase):
    def test_two_rows_of_one_batch_never_match_each_other(self):
        """Two rows of one file are two discs. The plugin drops a row that is
        the same row twice before it gets here, so what arrives alike differs
        in something the identity does not read (an edition, a season). The
        writer no longer puts the second on top of the first, and the preview
        no longer calls it already owned (#1048; this replaces the #791 rule)."""
        conn = FakeConn(movies=[])
        items = [
            {"title": "Alien", "year": "1979", "barcode": ""},
            {"title": "Alien", "year": "1979", "barcode": ""},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual([c["state"] for c in conflicts], ["new", "new"])

    def test_a_library_film_is_matched_by_one_row_only(self):
        """The library holds one "Alien"; the file lists two. The first row is
        that film, the second is another disc - not the same film again."""
        conn = FakeConn(movies=[_movie("77777777-7777-7777-7777-777777777777", "Alien", "1979")])
        items = [
            {"title": "Alien", "year": "1979", "barcode": ""},
            {"title": "Alien", "year": "1979", "barcode": ""},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual([c["state"] for c in conflicts], ["existing", "new"])

    def test_a_barcode_held_by_a_claimed_film_does_not_match_again(self):
        conn = FakeConn(movies=[_movie("88888888-8888-8888-8888-888888888888", "Alien", "1979", barcode="111")])
        items = [
            {"title": "Alien", "year": "1979", "barcode": "111"},
            {"title": "Aliens", "year": "1986", "barcode": "111"},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual([c["state"] for c in conflicts], ["existing", "new"])

    def test_in_batch_duplicates_with_incompatible_formats_stay_separate(self):
        """A DVD copy of a film already claimed as Blu-ray in this same batch
        must not attach to it - same rule the writer applies to real rows."""
        conn = FakeConn(movies=[])
        items = [
            {"title": "Aliens", "year": "1986", "format": "Blu-ray"},
            {"title": "Aliens", "year": "1986", "format": "DVD"},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual([c["state"] for c in conflicts], ["new", "new"])

    def test_an_existing_database_row_is_previewed_as_an_update(self):
        """A batch item matching a row already in the database (not another
        batch item) must preview as existing, via barcode."""
        conn = FakeConn(movies=[_movie("11111111-1111-1111-1111-111111111111", "Predator", "1987", barcode="123456")])
        items = [{"title": "Predator", "year": "1987", "barcode": "123456"}]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual(conflicts[0]["state"], "existing")
        self.assertEqual(conflicts[0]["match"]["reason"], "barcode")
        self.assertEqual(conflicts[0]["match"]["id"], "11111111-1111-1111-1111-111111111111")

    def test_an_existing_database_row_matches_by_writer_scoped_identifier(self):
        """Only the two providers the writer itself persists (`tmdb`/`imdb`)
        may drive an existing-row match - a broader identifier set here would
        report a conflict the writer can never actually find."""
        conn = FakeConn(
            movies=[_movie("22222222-2222-2222-2222-222222222222", "The Thing", "1982")],
            identifiers=[("tmdb", "1091", "22222222-2222-2222-2222-222222222222")],
        )
        items = [{"title": "The Thing", "year": "1982", "tmdbId": "1091"}]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual(conflicts[0]["state"], "existing")
        self.assertEqual(conflicts[0]["match"]["reason"], "tmdb")

    def test_a_plugin_only_identifier_never_drives_a_match(self):
        """A plugin's own identifier namespace (anything other than
        tmdb/imdb) is not one the writer ever queries or stores, so it must
        never manufacture a conflict here either."""
        conn = FakeConn(
            movies=[_movie("33333333-3333-3333-3333-333333333333", "Some Other Film", "1990")],
            identifiers=[("movievault", "px-1", "33333333-3333-3333-3333-333333333333")],
        )
        items = [{"title": "Predator 2", "year": "1990", "identifiers": {"movievault": "px-1"}}]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual(conflicts[0]["state"], "new")

    def test_an_unrelated_unique_row_previews_as_a_plain_create(self):
        """A row sharing nothing with any existing movie or any other batch
        item must preview as a plain create, unaffected by the batch pool."""
        conn = FakeConn(movies=[_movie("44444444-4444-4444-4444-444444444444", "Predator", "1987")])
        items = [
            {"title": "Predator", "year": "1987"},
            {"title": "The Terminator", "year": "1984"},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual(conflicts[0]["state"], "existing")
        self.assertEqual(conflicts[1]["state"], "new")
        self.assertIsNone(conflicts[1]["match"])

    def test_a_format_incompatible_database_row_is_no_match_for_either_row(self):
        conn = FakeConn(movies=[_movie("55555555-5555-5555-5555-555555555555", "Predator", "1987", format_="DVD")])
        items = [
            {"title": "Predator", "year": "1987", "format": "Blu-ray"},
            {"title": "Predator", "year": "1987", "format": "Blu-ray"},
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual([c["state"] for c in conflicts], ["new", "new"])

    def test_a_shared_series_provider_id_does_not_match_the_wrong_season(self):
        """A shared TMDb/IMDb id can identify a whole TV series, so a
        provider-identifier row that disagrees with the import on *both*
        title and year is the wrong season and must preview as a create, not
        an update against that row (#793) - the preview must reject it the
        same way the writer does."""
        conn = FakeConn(
            movies=[
                _movie(
                    "66666666-6666-6666-6666-666666666666",
                    "Star Trek: Lower Decks: Season 1",
                    "2020",
                    format_="Blu-ray",
                )
            ],
            identifiers=[("imdb", "tt9184820", "66666666-6666-6666-6666-666666666666")],
        )
        items = [
            {
                "title": "Star Trek: Lower Decks: Season 2",
                "year": "2021",
                "format": "Blu-ray",
                "imdbId": "tt9184820",
            }
        ]

        conflicts = next_app.import_source_conflicts(conn, items)

        self.assertEqual(conflicts[0]["state"], "new")
        self.assertIsNone(conflicts[0]["match"])


if __name__ == "__main__":
    unittest.main()

"""List entries that are read through another copy, and the title they keep.

Real roles from the migrations and real rows, read through the routes. Point
`DATABASE_URL` at a database with every migration applied; without it these skip.
"""

import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from psycopg.types.json import Jsonb

from . import test_next_personal_list_library_view_postgres as lists
from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, needs_database

try:
    from app.backend.next_import import NextImporter
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    NextImporter = None

VIEW_FIELDS = ("ownerUserId", "ownerRating", "ownerRatingBy", "loanRequest")


@needs_database
class ListEntryRowTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.group_id = self.make_group(self.member_id)
        self.addCleanup(self._cleanup_entries)

    _cleanup_groups = access.SyncAccessCase._cleanup_groups
    _cleanup_entries = lists.PersonalListLibraryViewTests._cleanup_entries
    movie = access.SyncAccessCase.movie
    make_group = access.SyncAccessCase.make_group
    share = access.SyncAccessCase.share
    permissions_of = access.SyncAccessCase.permissions_of
    as_role = access.SyncAccessCase.as_role
    sql = lists.PersonalListLibraryViewTests.sql
    film = lists.PersonalListLibraryViewTests.film
    unshare = lists.PersonalListLibraryViewTests.unshare
    add = lists.PersonalListLibraryViewTests.add
    read = lists.PersonalListLibraryViewTests.read

    # -- fixtures ---------------------------------------------------------

    def rows(self, statement, *params):
        with self.db.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall()

    def stored(self):
        return [
            row["movie_id"]
            for row in self.rows(
                "SELECT movie_id::text AS movie_id FROM watchlist_items WHERE user_id=%s", self.member_id
            )
        ]

    def copy_of(self, label, owner):
        """Another record of the same film: same title and year, own barcode."""
        movie_id = self.film(f"{label} copy", owner)
        self.sql("UPDATE movies SET title=%s WHERE id=%s", f"{self.prefix} {label}", movie_id)
        return movie_id

    def listed_for_someone_else(self, label):
        """An entry for a shared film that stops being shared; the member owns a copy."""
        theirs = self.film(label, self.other_id)
        self.share(self.group_id, theirs)
        self.add(theirs, "watchlist")
        self.unshare(theirs)
        return theirs, self.copy_of(label, self.member_id)

    def watchlist(self):
        body, _ = self.read("/api/next/lists/watchlist")
        return [str(item["id"]) for item in body["items"]], body["counts"]["watchlist"]

    def call(self, method, path, **kwargs):
        with self.as_role("media_fan"):
            resp = getattr(self.client, method)(path, **kwargs)
        self.assertLess(resp.status_code, 300, resp.get_data(as_text=True))
        return resp.get_json()

    def remove_in_web_list(self, movie_id):
        return self.call("delete", f"/api/next/movies/{movie_id}/watchlist?includeStandIns=true")

    def tmdb(self, movie_id, value, provider="tmdb"):
        self.sql(
            "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier) "
            "VALUES (%s, %s, 'movie_id', %s)",
            movie_id, provider, f"{self.prefix}-{value}",
        )

    def removals_sent(self):
        return {
            row["entity_id"]
            for row in self.rows(
                "SELECT entity_id::text AS entity_id FROM user_sync_changes "
                "WHERE user_id=%s AND entity_type='watchlist' AND operation='delete'",
                self.member_id,
            )
        }

    # -- own copy ----------------------------------------------------------

    def test_an_entry_is_read_through_the_users_own_copy(self):
        theirs, own = self.listed_for_someone_else("twin")
        for path in ("/api/next/lists/watchlist", "/api/next/api/v1/watchlist", "/api/next/lists"):
            body, _ = self.read(path)
            items = body["items"] if "items" in body else body["watchlist"]
            self.assertEqual([str(item["id"]) for item in items], [own], path)
            self.assertEqual(body["counts"]["watchlist"], 1, path)
        self.assertEqual(self.stored(), [theirs])
        self.assertTrue(self.call("get", f"/api/next/movies/{own}/watched")["userState"]["onWatchlist"])

    def test_the_entry_can_be_removed_through_the_own_copy(self):
        theirs, own = self.listed_for_someone_else("remove")
        state = self.remove_in_web_list(own)["userState"]
        self.assertFalse(state["onWatchlist"])
        self.assertEqual(self.stored(), [])
        self.assertIn(theirs, self.removals_sent())

    def test_watching_the_own_copy_takes_the_entry_off(self):
        theirs, own = self.listed_for_someone_else("seen")
        self.call("post", f"/api/next/movies/{own}/watched", json={})
        self.assertEqual(self.stored(), [])
        self.assertIn(theirs, self.removals_sent())

    def test_a_film_with_its_own_entry_is_listed_once(self):
        _, own = self.listed_for_someone_else("both")
        self.add(own, "watchlist")
        self.assertEqual(self.watchlist(), ([own], 1))
        self.remove_in_web_list(own)
        self.assertEqual(self.stored(), [])

    def test_a_plain_removal_keeps_an_entry_stored_on_another_film(self):
        theirs, own = self.listed_for_someone_else("plain")
        state = self.call("delete", f"/api/next/movies/{own}/watchlist")["userState"]
        self.assertTrue(state["onWatchlist"])
        self.assertEqual(self.stored(), [theirs])
        self.assertNotIn(theirs, self.removals_sent())

    def test_a_plain_removal_still_removes_the_films_own_entry(self):
        theirs, own = self.listed_for_someone_else("mixed")
        self.add(own, "watchlist")
        self.call("delete", f"/api/next/movies/{own}/watchlist")
        self.assertEqual(self.stored(), [theirs])

    def test_the_web_list_asks_for_the_removal_explicitly(self):
        page = (Path(__file__).resolve().parents[1] / "next_views_ui.py").read_text(encoding="utf-8")
        self.assertIn('current ? "?includeStandIns=true" : ""', page)
        self.assertIn("/watchlist${query}`", page)

    # -- another film with the same title ----------------------------------

    def assert_not_a_stand_in(self, theirs, own):
        self.assertEqual(self.watchlist(), ([], 0))
        self.call("post", f"/api/next/movies/{own}/watched", json={})
        self.assertEqual(self.stored(), [theirs])

    def other_film_with_the_same_title(self, label, provider, *, in_snapshot):
        theirs = self.film(label, self.other_id)
        if in_snapshot:
            self.tmdb(theirs, "first", provider)
        self.share(self.group_id, theirs)
        self.add(theirs, "watchlist")
        self.unshare(theirs)
        if not in_snapshot:
            self.tmdb(theirs, "first", provider)
        own = self.copy_of(label, self.member_id)
        self.tmdb(own, "second", provider)
        return theirs, own

    def test_another_tmdb_id_is_another_film(self):
        self.assert_not_a_stand_in(*self.other_film_with_the_same_title("remake", "tmdb", in_snapshot=True))

    def test_another_imdb_id_is_another_film(self):
        self.assert_not_a_stand_in(*self.other_film_with_the_same_title("reboot", "imdb", in_snapshot=True))

    def test_the_stored_films_id_counts_when_the_snapshot_has_none(self):
        self.assert_not_a_stand_in(*self.other_film_with_the_same_title("later", "tmdb", in_snapshot=False))

    def test_a_deleted_film_is_not_replaced_by_another_one(self):
        old = self.film("gone", self.member_id)
        self.add(old, "watchlist")
        self.tmdb(old, "first")
        new = self.copy_of("gone", self.member_id)
        self.tmdb(new, "second")
        self.sql("UPDATE movies SET deleted_at=now() WHERE id=%s", old)
        self.assertEqual(self.watchlist(), ([], 0))

    def test_the_same_id_still_stands_in(self):
        theirs = self.film("same", self.other_id)
        self.tmdb(theirs, "one")
        self.share(self.group_id, theirs)
        self.add(theirs, "watchlist")
        self.unshare(theirs)
        own = self.copy_of("same", self.member_id)
        self.tmdb(own, "one")
        self.assertEqual(self.watchlist(), ([own], 1))

    # -- what a stand-in row shows -----------------------------------------

    def test_a_stand_in_row_shows_only_the_shown_film(self):
        theirs = self.film("details", self.other_id)
        self.share(self.group_id, theirs)
        self.add(theirs, "watchlist")
        self.sql(
            "UPDATE watchlist_items SET snapshot = snapshot || %s WHERE user_id=%s",
            Jsonb({
                "barcode": f"{self.prefix}-old", "public_id": f"{self.prefix}-old",
                "edition": "Old edition", "edition_type": "steelbook",
                "poster_url": "https://example.invalid/old.jpg",
                "digital_sources": [{"source_name": "Old server", "library_name": "Old library"}],
            }),
            self.member_id,
        )
        self.unshare(theirs)
        own = self.copy_of("details", self.member_id)
        self.sql("UPDATE movies SET barcode=NULL, edition=NULL, edition_type=NULL WHERE id=%s", own)
        body, _ = self.read("/api/next/lists/watchlist")
        (row,) = body["items"]
        self.assertEqual(str(row["id"]), own)
        self.assertEqual(row["snapshot"], {})
        for field in ("barcode", "edition", "edition_type", "poster_url", "digital_items", "digital_sources"):
            self.assertFalse(row.get(field), field)
        self.assertNotIn(f"{self.prefix}-old", str(row))
        self.assertNotIn("Old ", str(row))

    # -- replacement copy --------------------------------------------------

    def test_a_replacement_for_a_deleted_copy_is_counted(self):
        old = self.film("replaced", self.member_id)
        self.add(old, "watchlist")
        new = self.copy_of("replaced", self.member_id)
        self.sql("UPDATE movies SET deleted_at=now() WHERE id=%s", old)
        self.assertEqual(self.watchlist(), ([new], 1))

    # -- titles ------------------------------------------------------------

    def test_an_entry_without_a_snapshot_keeps_its_title(self):
        film = self.film("bare", self.other_id)
        self.share(self.group_id, film)
        self.sql(
            "INSERT INTO watch_history (user_id, movie_id, watched_at, snapshot) VALUES (%s, %s, now(), %s)",
            self.member_id, film, Jsonb({}),
        )
        self.read("/api/next/lists/watched")
        self.unshare(film)
        body, _ = self.read("/api/next/lists/watched")
        (row,) = body["items"]
        self.assertIsNone(row["id"])
        self.assertEqual((row["title"], str(row["year"])), (f"{self.prefix} bare", "1999"))

    def test_imported_entries_carry_a_title(self):
        film = self.film("imported", self.member_id)
        source = sqlite3.connect(":memory:")
        self.addCleanup(source.close)
        source.row_factory = sqlite3.Row
        source.executescript(
            "CREATE TABLE watchlist (user_id TEXT, movie_id INTEGER, added_at TEXT);"
            "CREATE TABLE watch_history (id INTEGER, user_id TEXT, movie_id INTEGER, watched_at TEXT, created_at TEXT);"
            "INSERT INTO watchlist VALUES ('u', 1, NULL);"
            "INSERT INTO watch_history VALUES (1, 'u', 1, NULL, NULL);"
        )
        importer = NextImporter.__new__(NextImporter)
        importer.sqlite = source
        importer.user_ids = {"u": self.member_id}
        importer.movie_ids = {"1": film}
        importer.summary = SimpleNamespace(counters=Counter(), skipped=Counter())
        importer.Jsonb = Jsonb
        importer.import_personal_data(self.db)
        for table in ("watchlist_items", "watch_history"):
            (row,) = self.rows(f"SELECT snapshot FROM {table} WHERE user_id=%s", self.member_id)
            self.assertEqual(row["snapshot"]["title"], f"{self.prefix} imported", table)
            self.assertEqual(str(row["snapshot"]["year"]), "1999", table)

    # -- library view ------------------------------------------------------

    def rated_by_someone_else(self):
        film = self.film("rated", self.other_id)
        self.sql(
            "INSERT INTO movie_user_ratings (user_id, movie_id, score) VALUES (%s, %s, 4)", self.other_id, film
        )
        return film

    def assert_follows_view(self, state):
        for field in VIEW_FIELDS:
            self.assertIsNone(state[field], field)
        self.assertFalse(state["canRequestBorrow"])

    def test_clearing_a_rating_follows_the_library_view(self):
        film = self.rated_by_someone_else()
        self.sql(
            "INSERT INTO movie_user_ratings (user_id, movie_id, score) VALUES (%s, %s, 3)", self.member_id, film
        )
        state = self.call("delete", f"/api/next/movies/{film}/rating")["userState"]
        self.assert_follows_view(state)
        self.assertIsNone(state["rating"])
        self.assertEqual(
            self.rows("SELECT 1 FROM movie_user_ratings WHERE user_id=%s", self.member_id), []
        )

    def test_removing_a_tag_follows_the_library_view(self):
        film = self.rated_by_someone_else()
        (tag,) = self.rows(
            "INSERT INTO tags (user_id, name, slug) VALUES (%s, %s, %s) RETURNING id::text AS id",
            self.member_id, self.prefix, self.prefix,
        )
        self.addCleanup(self.sql, "DELETE FROM tags WHERE id=%s", tag["id"])
        self.sql(
            "INSERT INTO movie_tags (user_id, tag_id, movie_id) VALUES (%s, %s, %s)",
            self.member_id, tag["id"], film,
        )
        state = self.call("delete", f"/api/next/movies/{film}/tags/{tag['id']}")["userState"]
        self.assert_follows_view(state)
        self.assertEqual(state["tags"], [])

    def test_cancelling_a_request_follows_the_library_view(self):
        film = self.rated_by_someone_else()
        (request,) = self.rows(
            "INSERT INTO loan_requests (requester_user_id, owner_user_id, movie_id, status, borrow_from, return_by) "
            "VALUES (%s, %s, %s, 'pending', now(), now() + interval '7 days') RETURNING id::text AS id",
            self.member_id, self.other_id, film,
        )
        self.addCleanup(self.sql, "DELETE FROM loan_requests WHERE id=%s", request["id"])
        body = self.call("post", f"/api/next/loan-requests/{request['id']}/cancel")
        self.assert_follows_view(body["userState"])
        self.assertEqual(body["loanRequest"]["status"], "cancelled")

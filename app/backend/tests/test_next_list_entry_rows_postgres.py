"""List entries that are read through another copy, and the title they keep.

Real roles from the migrations and real rows, read through the routes. Point
`DATABASE_URL` at a database with every migration applied; without it these skip.
"""

import sqlite3
from collections import Counter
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
        state = self.call("delete", f"/api/next/movies/{own}/watchlist")["userState"]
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
        self.call("delete", f"/api/next/movies/{own}/watchlist")
        self.assertEqual(self.stored(), [])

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

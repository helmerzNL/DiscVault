"""List sync and list removal answer from the user's library view.

Real roles from the migrations and real rows. Point `DATABASE_URL` at a database
with every migration applied; without it these skip.
"""

import next_worker

from . import test_next_personal_list_library_view_postgres as lists
from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, needs_database

PLUGIN = "trakt"
WATCHED_AT = "2026-03-01T20:00:00+00:00"


@needs_database
class ListSyncLibraryViewTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.group_id = self.make_group(self.member_id)
        self.addCleanup(self._cleanup_entries)
        self.give_role("media_fan")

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
    annotate = lists.PersonalListLibraryViewTests.annotate
    add = lists.PersonalListLibraryViewTests.add

    # -- fixtures ---------------------------------------------------------

    def give_role(self, role):
        self.sql("DELETE FROM user_roles WHERE user_id=%s", self.member_id)
        self.sql(
            "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key=%s",
            self.member_id, role,
        )

    def rows(self, statement, *params):
        with self.db.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall()

    def entries(self, kind):
        table = "watchlist_items" if kind == "watchlist" else "watch_history"
        return self.rows(
            f"SELECT id, movie_id::text AS movie_id, snapshot FROM {table} WHERE user_id=%s ORDER BY id",
            self.member_id,
        )

    def identify(self, movie_id, provider, identifier):
        self.sql(
            "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier) "
            "VALUES (%s, %s, 'movie_id', %s)",
            movie_id, provider, identifier,
        )

    def item(self, label, **extra):
        return {"title": f"{self.prefix} {label}", "year": 1999, "watchedAt": WATCHED_AT, **extra}

    def sync(self, *items):
        return next_worker.persist_personal_list_sync(
            PLUGIN,
            {"personalLists": {"watchlist": list(items), "watched": list(items)}},
            {"id": self.member_id, "username": f"{self.prefix}-member", "role": "media_fan"},
        )

    def assert_unmatched(self, summary):
        for kind in ("watchlist", "watched"):
            self.assertEqual(summary[kind]["matched"], 0, kind)
            self.assertEqual(len(summary[kind]["unmatched"]), 1, kind)

    # -- sync --------------------------------------------------------------

    def test_a_film_never_shared_is_left_unmatched(self):
        film = self.film("private", self.other_id)
        self.identify(film, "tmdb", f"{self.prefix}-tmdb")
        self.identify(film, "imdb", f"{self.prefix}-imdb")
        for extra in ({}, {"tmdbId": f"{self.prefix}-tmdb"}, {"imdbId": f"{self.prefix}-imdb"}):
            with self.subTest(extra=extra):
                self.assert_unmatched(self.sync(self.item("private", **extra)))
                self.assertEqual(self.entries("watchlist"), [])
                self.assertEqual(self.entries("watched"), [])

    def test_a_film_no_longer_shared_is_not_read_again(self):
        film = self.film("lent", self.other_id)
        self.share(self.group_id, film)
        self.sync(self.item("lent"))
        before = {kind: self.entries(kind) for kind in ("watchlist", "watched")}
        self.assertEqual([len(rows) for rows in before.values()], [1, 1])

        self.unshare(film)
        self.sql("UPDATE movies SET edition='later edition' WHERE id=%s", film)
        self.assert_unmatched(self.sync(self.item("lent")))
        for kind, rows in before.items():
            self.assertEqual(self.entries(kind), rows, kind)

    def test_the_users_own_copy_wins_over_one_out_of_view(self):
        own = self.film("twin", self.member_id)
        other = self.film("other twin", self.other_id)
        self.sql("UPDATE movies SET title=%s, updated_at=now() + interval '1 day' WHERE id=%s",
                 f"{self.prefix} twin", other)
        for movie_id in (other, own):
            self.identify(movie_id, "tmdb", f"{self.prefix}-twin")
        for extra in ({}, {"tmdbId": f"{self.prefix}-twin"}):
            with self.subTest(extra=extra):
                self._cleanup_entries()
                self.sync(self.item("twin", **extra))
                for kind in ("watchlist", "watched"):
                    (row,) = self.entries(kind)
                    self.assertEqual(row["movie_id"], own, kind)

    def test_one_viewing_is_not_recorded_twice(self):
        """An entry stored against another copy still counts as this viewing."""
        first = self.film("again", self.other_id)
        self.share(self.group_id, first)
        identified = self.item("again", tmdbId=f"{self.prefix}-again")
        for item in (self.item("again"), identified):
            with self.subTest(item=item):
                self._cleanup_entries()
                self.share_once(first)
                self.sync(item)
                self.unshare(first)
                own = self.film(f"own {len(item)}", self.member_id)
                self.sql("UPDATE movies SET title=%s WHERE id=%s", f"{self.prefix} again", own)
                summary = self.sync(item)
                self.assertEqual(summary["watched"]["existing"], 1)
                (row,) = self.entries("watched")
                self.assertEqual(row["movie_id"], first)
                self.sql("DELETE FROM movies WHERE id=%s", own)

    def share_once(self, movie_id):
        self.unshare(movie_id)
        self.share(self.group_id, movie_id)

    def test_shared_films_and_whole_library_roles_still_match(self):
        shared = self.film("shared", self.other_id)
        self.share(self.group_id, shared)
        self.assertEqual(self.sync(self.item("shared"))["watchlist"]["upserted"], 1)
        self.film("private", self.other_id)
        self.give_role("admin")
        self.assertEqual(self.sync(self.item("private"))["watchlist"]["upserted"], 1)

    def test_the_library_sync_still_matches_the_whole_library(self):
        film = self.film("digital", self.other_id)
        source = f"{self.prefix}-source"
        self.sql("INSERT INTO plugins (id, name, version, manifest) VALUES (%s, %s, '1', '{}')", source, source)
        self.addCleanup(self.sql, "DELETE FROM plugins WHERE id=%s", source)
        self.addCleanup(self.sql, "DELETE FROM digital_media_sources WHERE plugin_id=%s", source)
        next_worker.persist_digital_sync(
            source,
            {"status": "completed", "items": [
                {"externalId": "1", "title": f"{self.prefix} digital", "year": 1999, "mediaType": "movie"}
            ]},
        )
        (row,) = self.rows(
            "SELECT i.matched_movie_id::text AS movie_id FROM digital_media_items i "
            "JOIN digital_media_sources s ON s.id=i.source_id WHERE s.plugin_id=%s",
            source,
        )
        self.assertEqual(row["movie_id"], film)

    # -- removing ----------------------------------------------------------

    def rated_by_owner(self):
        film = self.film("rated", self.other_id)
        self.share(self.group_id, film)
        for user_id, score in ((self.other_id, 4), (self.member_id, 3)):
            self.sql(
                "INSERT INTO movie_user_ratings (user_id, movie_id, score) VALUES (%s, %s, %s)",
                user_id, film, score,
            )
        self.add(film, "watched")
        self.add(film, "watchlist")
        return film

    def remove_both(self, film):
        (entry,) = self.entries("watched")
        states = []
        with self.as_role("media_fan"):
            for path in (f"watchlist", f"watched/{entry['id']}"):
                resp = self.client.delete(f"/api/next/movies/{film}/{path}")
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                states.append(resp.get_json()["userState"])
        self.assertEqual(self.entries("watchlist"), [])
        self.assertEqual(self.entries("watched"), [])
        return states

    def test_removing_entries_for_a_film_out_of_view_returns_only_own_state(self):
        film = self.rated_by_owner()
        self.unshare(film)
        for state in self.remove_both(film):
            self.assertIsNone(state["ownerUserId"])
            self.assertIsNone(state["ownerRating"])
            self.assertIsNone(state["ownerRatingBy"])
            self.assertFalse(state["canRequestBorrow"])
            self.assertEqual(state["rating"], 3)

    def test_removing_entries_for_a_film_in_view_returns_the_full_state(self):
        film = self.rated_by_owner()
        for state in self.remove_both(film):
            self.assertEqual(state["ownerUserId"], self.other_id)
            self.assertEqual(state["ownerRating"], 4)
            self.assertEqual(state["rating"], 3)

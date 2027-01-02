"""The film half of the watchlist and watched list follows the library view.

Real roles from the migrations, real rows, read through the routes. Point
`DATABASE_URL` at a database with every migration applied; without it these
skip.
"""

from psycopg.types.json import Jsonb

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, needs_database

LIST_PATHS = ("/api/next/lists/{kind}", "/api/next/api/v1/{kind}")
NOTE = "shelf seven"


@needs_database
class PersonalListLibraryViewTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.group_id = self.make_group(self.member_id)
        self.addCleanup(self._cleanup_entries)

    def _cleanup_entries(self):
        self.sql("DELETE FROM watch_history WHERE user_id=%s", self.member_id)
        self.sql("DELETE FROM watchlist_items WHERE user_id=%s", self.member_id)

    _cleanup_groups = access.SyncAccessCase._cleanup_groups
    movie = access.SyncAccessCase.movie
    make_group = access.SyncAccessCase.make_group
    share = access.SyncAccessCase.share
    permissions_of = access.SyncAccessCase.permissions_of
    as_role = access.SyncAccessCase.as_role

    # -- fixtures ---------------------------------------------------------

    def sql(self, statement, *params):
        with self.db.cursor() as cur:
            cur.execute(statement, params)

    def film(self, label, owner, *, year=1999):
        movie_id = self.movie(label, owner=owner)
        self.sql(
            "UPDATE movies SET year=%s, barcode=%s WHERE id=%s",
            year, f"{self.prefix}-{movie_id}", movie_id,
        )
        return movie_id

    def unshare(self, movie_id):
        self.sql("DELETE FROM media_group_movies WHERE movie_id=%s", movie_id)

    def annotate(self, movie_id):
        """Details written on the film after the entry was made."""
        self.sql(
            "UPDATE movies SET title=title || ' renamed', metadata=%s WHERE id=%s",
            Jsonb({"notes": NOTE}), movie_id,
        )

    def add(self, movie_id, what):
        with self.as_role("media_fan"):
            resp = self.client.post(f"/api/next/movies/{movie_id}/{what}", json={})
        self.assertLess(resp.status_code, 300, resp.get_data(as_text=True))

    def entry(self, kind, title, *, year=1999):
        """An entry whose film row was hard-deleted: no link, only a snapshot."""
        table, stamp = ("watchlist_items", "added_at") if kind == "watchlist" else ("watch_history", "watched_at")
        self.sql(
            f"INSERT INTO {table} (user_id, movie_id, {stamp}, snapshot) VALUES (%s, NULL, now(), %s)",
            self.member_id, Jsonb({"title": title, "movie_title": title, "year": year}),
        )

    def links(self, kind):
        table = "watchlist_items" if kind == "watchlist" else "watch_history"
        with self.db.cursor() as cur:
            cur.execute(f"SELECT movie_id FROM {table} WHERE user_id=%s", (self.member_id,))
            return [str(row["movie_id"]) if row["movie_id"] else None for row in cur.fetchall()]

    def read(self, path, role=None):
        # No restricted role holds both the web and the public API permission.
        role = role or ("api_reader" if "/api/v1/" in path else "media_fan")
        with self.as_role(role):
            resp = self.client.get(path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json(), resp.get_data(as_text=True)

    # -- reading -----------------------------------------------------------

    def test_entries_follow_group_shares(self):
        for kind in ("watchlist", "watched"):
            with self.subTest(kind=kind):
                self._cleanup_entries()
                film = self.film(f"lent {kind}", self.other_id)
                self.share(self.group_id, film)
                self.add(film, kind)
                self.annotate(film)

                body, text = self.read(f"/api/next/lists/{kind}")
                (row,) = body["items"]
                self.assertIn(NOTE, text)
                self.assertEqual(body["counts"]["watchlist" if kind == "watchlist" else "watchHistory"], 1)

                self.unshare(film)
                paths = [template.format(kind=kind) for template in LIST_PATHS]
                paths.append("/api/next/lists")
                for path in paths:
                    body, text = self.read(path)
                    self.assertNotIn(NOTE, text, path)
                    self.assertNotIn("renamed", text, path)
                    items = body["items"] if "items" in body else body[kind]
                    if kind == "watchlist":
                        self.assertEqual(items, [], path)
                        self.assertEqual(body["counts"]["watchlist"], 0, path)
                    else:
                        (row,) = items
                        self.assertFalse(row["movie_exists"], path)
                        self.assertIsNone(row["id"], path)
                        self.assertFalse(row["metadata"], path)
                        self.assertEqual(row["title"], f"{self.prefix} lent {kind}", path)
                        self.assertEqual(body["counts"]["watchHistory"], 1, path)
                    self.assertNotIn("movie_live", text, path)
                # The entry and its link are kept for when the film comes back.
                self.assertEqual(self.links(kind), [film])

                self.share(self.group_id, film)
                body, text = self.read(f"/api/next/lists/{kind}")
                self.assertEqual(len(body["items"]), 1)
                self.assertIn(NOTE, text)

    def test_the_history_preference_applies_to_deleted_films(self):
        self.sql(
            "INSERT INTO user_preferences (user_id, key, value) VALUES (%s, 'delete_removes_watch_history', %s)",
            self.member_id, Jsonb(True),
        )
        self.addCleanup(self.sql, "DELETE FROM user_preferences WHERE user_id=%s", self.member_id)
        film = self.film("lent", self.other_id)
        self.share(self.group_id, film)
        self.add(film, "watched")
        self.unshare(film)

        body, _ = self.read("/api/next/lists/watched")

        self.assertEqual([row["movie_exists"] for row in body["items"]], [False])
        self.assertEqual(body["counts"]["watchHistory"], 1)

    # -- relinking ---------------------------------------------------------

    def test_relinking_stays_within_the_library_view(self):
        for kind in ("watchlist", "watched"):
            with self.subTest(kind=kind):
                self._cleanup_entries()
                title = f"{self.prefix} twin {kind}"
                self.film(f"twin {kind}", self.other_id)
                self.entry(kind, title)

                for _ in range(2):
                    for template in LIST_PATHS:
                        body, _text = self.read(template.format(kind=kind))
                        if kind == "watchlist":
                            self.assertEqual(body["items"], [])
                        else:
                            self.assertEqual([row["movie_exists"] for row in body["items"]], [False])
                self.assertEqual(self.links(kind), [None])

    def test_relinking_finds_own_and_shared_films(self):
        for kind in ("watchlist", "watched"):
            for source in ("own", "shared"):
                with self.subTest(kind=kind, source=source):
                    self._cleanup_entries()
                    label = f"{source} {kind}"
                    # A second film with this title and year is the newer of the two.
                    film = self.film(label, self.member_id if source == "own" else self.other_id)
                    if source == "shared":
                        self.share(self.group_id, film)
                    twin = self.film(f"{label} twin", self.other_id)
                    self.sql("UPDATE movies SET title=%s WHERE id=%s", f"{self.prefix} {label}", twin)
                    self.entry(kind, f"{self.prefix} {label}")

                    body, _text = self.read(f"/api/next/lists/{kind}")

                    self.assertEqual([row["id"] for row in body["items"]], [film])
                    self.assertEqual(self.links(kind), [film])

    def test_a_role_with_the_whole_library_keeps_every_film(self):
        film = self.film("elsewhere", self.other_id)
        self.sql(
            "INSERT INTO watchlist_items (user_id, movie_id, added_at, snapshot) VALUES (%s, %s, now(), '{}')",
            self.member_id, film,
        )

        body, _ = self.read("/api/next/lists/watchlist", role="admin")

        self.assertEqual([row["id"] for row in body["items"]], [film])
        self.assertEqual(body["counts"]["watchlist"], 1)

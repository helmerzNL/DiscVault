"""Series are shared; counts and disc references follow what the caller may see.

Real roles from the migrations, real rows. Point `DATABASE_URL` at a database
with every migration applied; without it these skip.

The member owns one disc of season 1. Another user owns one of season 1 and one
of season 2, and a disc of a second series the member has nothing of.
"""

import uuid
from unittest.mock import patch

from . import test_next_sync_access_postgres as access
from .sync_wizard_support import WizardCase, na, needs_database


@needs_database
class SeriesVisibilityTests(WizardCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._cleanup_groups)
        self.member_id = self._make_user("member")
        self.series_id, (self.season1, self.season2) = self.series("show", seasons=(1, 2))
        self.other_series_id, (self.other_season,) = self.series("other show", seasons=(1,))
        self.mine = self.disc("mine", self.member_id, self.series_id, self.season1)
        self.theirs1 = self.disc("theirs one", self.other_id, self.series_id, self.season1)
        self.theirs2 = self.disc("theirs two", self.other_id, self.series_id, self.season2)
        self.elsewhere = self.disc("elsewhere", self.other_id, self.other_series_id, self.other_season)
        # E1 is listed on the other user's disc only; the member's disc covers
        # its season. E2 sits in a season only the other user owns.
        self.episode1 = self.episode(self.series_id, self.season1, listed_on=self.theirs1)
        self.episode2 = self.episode(self.series_id, self.season2, listed_on=self.theirs2)
        self.group_id = self.make_group(self.member_id)
        # Runs first: the shared cleanup cannot drop a series that still has these.
        self.addCleanup(self._cleanup_episodes)

    def _cleanup_episodes(self):
        self.sql("DELETE FROM watch_history WHERE user_id=%s", self.member_id)
        self.sql("DELETE FROM watchlist_items WHERE user_id=%s", self.member_id)
        self.sql(
            "DELETE FROM movie_episodes WHERE series_id = ANY(%s::uuid[])",
            [self.series_id, self.other_series_id],
        )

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

    def series(self, label, *, seasons):
        series_id = str(uuid.uuid4())
        self.sql(
            "INSERT INTO series (id, public_id, title) VALUES (%s, %s, %s)",
            series_id, f"{self.prefix}-{series_id}", f"{self.prefix} {label}",
        )
        season_ids = []
        for number in seasons:
            season_id = str(uuid.uuid4())
            self.sql(
                "INSERT INTO series_seasons (id, public_id, series_id, season_number) VALUES (%s, %s, %s, %s)",
                season_id, f"{self.prefix}-{season_id}", series_id, number,
            )
            season_ids.append(season_id)
        return series_id, season_ids

    def disc(self, label, owner, series_id, season_id):
        movie_id = self.movie(label, owner=owner)
        self.sql("UPDATE movies SET media_type='SHOW', series_id=%s WHERE id=%s", series_id, movie_id)
        self.sql(
            "INSERT INTO movie_seasons (movie_id, series_id, season_id) VALUES (%s, %s, %s)",
            movie_id, series_id, season_id,
        )
        return movie_id

    def episode(self, series_id, season_id, *, listed_on):
        episode_id = str(uuid.uuid4())
        self.sql(
            """INSERT INTO series_episodes (id, public_id, series_id, season_id, episode_number, title)
               VALUES (%s, %s, %s, %s, 1, %s)""",
            episode_id, f"{self.prefix}-{episode_id}", series_id, season_id, f"{self.prefix} episode",
        )
        self.sql(
            "INSERT INTO movie_episodes (movie_id, episode_id, season_id, series_id) VALUES (%s, %s, %s, %s)",
            listed_on, episode_id, season_id, series_id,
        )
        return episode_id

    # -- reads -------------------------------------------------------------

    def read(self, role, path, **kwargs):
        with self.as_role(role, **kwargs):
            resp = self.client.get(path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def listed(self, role, **kwargs):
        rows = self.read(role, f"/api/next/series?q={self.prefix}", **kwargs)["series"]
        return {row["id"]: row["discCount"] for row in rows}

    def season_counts(self, series):
        return [season["discCount"] for season in series["seasons"]]

    def episode_of(self, role, season_id, **kwargs):
        (episode,) = self.read(role, f"/api/next/series/seasons/{season_id}/episodes", **kwargs)["episodes"]
        return episode["onDisc"], episode["discId"]

    def personal(self, path, role="media_fan"):
        body = self.read(role, path)
        return [row for row in body["items"] if row.get("kind") == "episode"]

    def mark(self, episode_id, what):
        with self.as_role("media_fan"):
            resp = self.client.post(f"/api/next/series/episodes/{episode_id}/{what}", json={})
        self.assertLess(resp.status_code, 300, resp.get_data(as_text=True))
        return resp.get_json()

    # -- a restricted member ----------------------------------------------

    def test_counts_cover_the_members_own_discs_and_every_series_stays_listed(self):
        for kwargs in ({}, {"token": {"permissionKeys": ["api.read", "collection.view"]}}):
            with self.subTest(token=bool(kwargs)):
                self.assertEqual(
                    self.listed("media_viewer", **kwargs), {self.series_id: 1, self.other_series_id: 0}
                )
                one = self.read("media_viewer", f"/api/next/series/{self.series_id}", **kwargs)["series"]
                self.assertEqual(self.season_counts(one), [1, 0])
                detail = self.read("media_viewer", f"/api/next/series/{self.series_id}/detail", **kwargs)["detail"]
                self.assertEqual(self.season_counts(detail["series"]), [1, 0])
                self.assertEqual([str(disc["id"]) for disc in detail["discs"]], [self.mine])
        empty = self.read("media_viewer", f"/api/next/series/{self.other_series_id}")["series"]
        self.assertEqual(self.season_counts(empty), [0])

    def test_episodes_point_only_at_visible_discs(self):
        self.assertEqual(self.episode_of("media_viewer", self.season1), (False, self.mine))
        self.assertEqual(self.episode_of("media_viewer", self.season2), (False, None))

    def test_episode_writes_answer_within_the_same_scope(self):
        (episode,) = self.mark(self.episode2, "watched")["episodes"]
        self.assertEqual((episode["onDisc"], episode["discId"]), (False, None))

    def test_personal_episode_lists_point_only_at_visible_discs(self):
        self.mark(self.episode1, "watchlist")
        self.mark(self.episode2, "watched")
        for path in ("/api/next/lists/watchlist", "/api/next/lists/watched"):
            with self.subTest(path=path):
                (entry,) = self.personal(path)
                expected = self.mine if path.endswith("watchlist") else None
                self.assertEqual((entry["disc_movie_id"], entry["movie_exists"]), (expected, bool(expected)))
        both = self.read("media_fan", "/api/next/lists")
        self.assertEqual([row["disc_movie_id"] for row in both["watchlist"]], [self.mine])
        self.assertEqual([row["disc_movie_id"] for row in both["watched"]], [None])

    def test_a_group_share_brings_the_disc_into_view(self):
        self.mark(self.episode2, "watched")
        self.share(self.group_id, self.theirs2)
        self.assertEqual(self.listed("media_viewer"), {self.series_id: 2, self.other_series_id: 0})
        one = self.read("media_viewer", f"/api/next/series/{self.series_id}")["series"]
        self.assertEqual(self.season_counts(one), [1, 1])
        self.assertEqual(self.episode_of("media_viewer", self.season2), (True, self.theirs2))
        (entry,) = self.personal("/api/next/lists/watched")
        self.assertEqual(entry["disc_movie_id"], self.theirs2)

    def test_write_answers_and_the_refresh_report_are_scoped(self):
        permissions = self.permissions_of("media_viewer") | {"containers.edit", "metadata.refresh_one"}
        report = {"status": "ok", "discPostersInherited": 3}
        with patch.object(self, "permissions_of", return_value=permissions), patch.object(
            na, "refresh_series_metadata", return_value=report
        ):
            with self.as_role("media_viewer"):
                patched = self.client.patch(f"/api/next/series/{self.series_id}", json={"overview": "x"})
                refreshed = self.client.post(f"/api/next/series/{self.series_id}/metadata/refresh")
        self.assertEqual(self.season_counts(patched.get_json()["series"]), [1, 0])
        body = refreshed.get_json()
        self.assertEqual(body["result"], {"status": "ok"})
        self.assertEqual(self.season_counts(body["detail"]["series"]), [1, 0])

    # -- full view ----------------------------------------------------------

    def test_owner_admin_and_signed_out_servers_see_everything(self):
        everything = {self.series_id: 3, self.other_series_id: 1}
        for role in ("owner", "admin"):
            with self.subTest(role=role):
                self.assertEqual(self.listed(role), everything)
                one = self.read(role, f"/api/next/series/{self.series_id}")["series"]
                self.assertEqual(self.season_counts(one), [2, 1])
                self.assertEqual(self.episode_of(role, self.season2), (True, self.theirs2))
        with patch.object(na, "next_auth_effective_enabled", return_value=False):
            rows = self.client.get(f"/api/next/series?q={self.prefix}").get_json()["series"]
        self.assertEqual({row["id"]: row["discCount"] for row in rows}, everything)

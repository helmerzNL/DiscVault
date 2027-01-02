"""Backup and restore against a real database: what goes in comes back."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

try:
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None

from app.backend import next_backup

SCOPES = list(next_backup.ALL_SELECTABLE_SCOPES)
NO_ACCOUNTS = [scope for scope in SCOPES if scope != next_backup.SCOPE_USER_ACCOUNTS]


@unittest.skipUnless(
    psycopg and os.environ.get("DISCVAULT_TEST_CREATE_DATABASES") == "1",
    "requires disposable database creation",
)
class MigratedDatabase(unittest.TestCase):
    def setUp(self):
        from app.backend import next_database

        source = os.environ["DATABASE_URL"]
        name = f"dv_backup_{uuid4().hex}"
        admin = psycopg.connect(source, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        self.addCleanup(admin.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        dsn = make_conninfo(source, dbname=name)
        with psycopg.connect(dsn) as conn:
            next_database.apply_migrations(conn, next_database.discover_migrations())
        self.conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        self.addCleanup(self.conn.close)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, DISCVAULT_NEXT_BACKUP_DIR=str(self.root / "backups")))
        self.archive = self.root / "backup.zip"


class BackupRestoreRoundTripTests(MigratedDatabase):
    def one(self, query, *params):
        row = self.conn.execute(query, params or None).fetchone()
        return next(iter(row.values())) if row else None

    def rows(self, table):
        spec = next_backup.TABLE_SPEC_BY_NAME[table]
        rows = next_backup.json_ready(next_backup.fetch_table_rows(self.conn, spec))
        return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))

    def seed(self):
        run = self.one
        self.alice = run("INSERT INTO users (username) VALUES ('alice') RETURNING id")
        self.bob = run("INSERT INTO users (username) VALUES ('bob') RETURNING id")
        shelf = run("INSERT INTO locations (public_id, name, qr_token) VALUES ('l1','Room','q1') RETURNING id")
        box = run("INSERT INTO locations (public_id, name, qr_token, parent_id) VALUES ('l2','Shelf','q2',%s) RETURNING id", shelf)
        series = run("INSERT INTO series (public_id, title) VALUES ('s1','Show') RETURNING id")
        season = run("INSERT INTO series_seasons (public_id, series_id, season_number) VALUES ('s1s1',%s,1) RETURNING id", series)
        episode = run(
            "INSERT INTO series_episodes (public_id, series_id, season_id, episode_number) VALUES ('e1',%s,%s,1) RETURNING id",
            series, season,
        )
        self.movie = run(
            "INSERT INTO movies (public_id, title, owner_id, location_id, barcode) VALUES ('m1','Film',%s,%s,'123') RETURNING id",
            self.alice, box,
        )
        self.shop = run("INSERT INTO purchase_places (name, name_key) VALUES ('bol.com','bol.com') RETURNING id")
        run(
            "UPDATE movies SET purchase_date='2026-10-03', purchase_price=19.99, purchase_price_currency='EUR',"
            " purchase_place_id=%s WHERE id=%s RETURNING id",
            self.shop, self.movie,
        )
        self.show = run(
            "INSERT INTO movies (public_id, title, media_type, series_id) VALUES ('m2','Show set','SHOW',%s) RETURNING id",
            series,
        )
        self.gone = run("INSERT INTO movies (public_id, title, deleted_at) VALUES ('m3','Deleted', now()) RETURNING id")
        run("INSERT INTO movie_genres (movie_id, genre_key) SELECT %s, key FROM genres LIMIT 1 RETURNING movie_id", self.movie)
        run("INSERT INTO movie_product_identifiers (movie_id, identifier_type, identifier_value) VALUES (%s,'asin','B1') RETURNING movie_id", self.movie)
        run("INSERT INTO movie_origin_countries (movie_id, country_code) VALUES (%s,'NL') RETURNING movie_id", self.movie)
        disc = run("INSERT INTO movie_discs (public_id, movie_id, label) VALUES ('d1',%s,'Disc 1') RETURNING id", self.show)
        run("INSERT INTO movie_seasons (movie_id, season_id, series_id) VALUES (%s,%s,%s) RETURNING movie_id", self.show, season, series)
        run(
            "INSERT INTO movie_episodes (movie_id, episode_id, season_id, series_id) VALUES (%s,%s,%s,%s) RETURNING movie_id",
            self.show, episode, season, series,
        )
        run("INSERT INTO movie_disc_seasons (disc_id, movie_id, season_id) VALUES (%s,%s,%s) RETURNING disc_id", disc, self.show, season)
        run("INSERT INTO movie_disc_episodes (disc_id, movie_id, episode_id) VALUES (%s,%s,%s) RETURNING disc_id", disc, self.show, episode)
        tag = run("INSERT INTO tags (user_id, name, slug) VALUES (%s,'Fav','fav') RETURNING id", self.bob)
        run("INSERT INTO movie_tags (user_id, tag_id, movie_id) VALUES (%s,%s,%s) RETURNING id", self.bob, tag, self.movie)
        run("INSERT INTO loans (user_id, movie_id, borrower_name) VALUES (%s,%s,'Carol') RETURNING id", self.alice, self.movie)
        for user, score in ((self.alice, 8), (self.bob, 3)):
            run("INSERT INTO movie_user_ratings (user_id, movie_id, score) VALUES (%s,%s,%s) RETURNING movie_id", user, self.movie, score)
            run("INSERT INTO watchlist_items (user_id, movie_id) VALUES (%s,%s) RETURNING id", user, self.movie)
            run("INSERT INTO watch_history (user_id, movie_id, watched_at) VALUES (%s,%s,now()) RETURNING id", user, self.movie)
        run("INSERT INTO watch_history (user_id, movie_id, episode_id, watched_at) VALUES (%s,%s,%s,now()) RETURNING id", self.bob, self.show, episode)
        container = run("INSERT INTO containers (public_id, container_type, title, location_id) VALUES ('c1','box_set','Box',%s) RETURNING id", box)
        run("INSERT INTO containers (public_id, container_type, title, deleted_at) VALUES ('c2','vault','Old',now()) RETURNING id")
        run("INSERT INTO container_movies (container_id, movie_id) VALUES (%s,%s) RETURNING movie_id", container, self.movie)
        run(
            "INSERT INTO collection_value_snapshots (user_id, scope_type, captured_on, base_currency, total_value)"
            " VALUES (%s,'total',CURRENT_DATE,'EUR',10) RETURNING id",
            self.alice,
        )
        self.photo = b"my own photograph"
        self.photo_path = self.root / "media" / "scan.jpg"
        self.photo_path.parent.mkdir()
        self.photo_path.write_bytes(self.photo)
        asset = run(
            "INSERT INTO media_assets (kind, variant, storage_key, sha256) VALUES ('scan','original','media/scan.jpg',%s) RETURNING id",
            hashlib.sha256(self.photo).hexdigest(),
        )
        run(
            "INSERT INTO entity_media (entity_type, entity_id, media_id, role, label, created_by)"
            " VALUES ('movie',%s,%s,'scan','Spine',%s) RETURNING media_id",
            self.movie, asset, self.alice,
        )

    def export(self, scopes=SCOPES):
        next_backup.export_functional_backup(self.conn, self.archive, data_dir=self.root, scopes=scopes)

    def restore(self, **options):
        options.setdefault("personal_list_user_id", self.alice)
        return next_backup.restore_functional_backup(
            self.conn, self.archive, data_dir=self.root, **options
        )

    TABLES = tuple(
        name for name in next_backup.BACKUP_TABLES
        if name not in next_backup.SCOPE_TABLES["user_accounts"]
    )

    def test_round_trip_after_everything_was_changed_or_removed(self):
        self.seed()
        before = {table: self.rows(table) for table in self.TABLES}
        self.export()
        self.photo_path.unlink()
        for statement in (
            "DELETE FROM watchlist_items", "DELETE FROM watch_history", "DELETE FROM movie_tags",
            "DELETE FROM tags", "DELETE FROM loans", "DELETE FROM entity_media", "DELETE FROM media_assets",
            "DELETE FROM containers", "DELETE FROM movies", "DELETE FROM series", "DELETE FROM locations",
            "DELETE FROM purchase_places", "DELETE FROM collection_value_snapshots",
            "INSERT INTO movies (public_id, title) VALUES ('later','Added after the backup')",
        ):
            self.conn.execute(statement)
        self.restore()
        self.assertEqual(self.photo_path.read_bytes(), self.photo)
        for table in self.TABLES:
            with self.subTest(table=table):
                self.assertEqual(self.rows(table), before[table])

    def test_full_restore_over_the_same_library_keeps_it(self):
        self.seed()
        before = {table: self.rows(table) for table in self.TABLES}
        self.export()
        self.conn.execute("UPDATE movies SET title='Changed', deleted_at=now()")
        self.restore()
        for table in self.TABLES:
            with self.subTest(table=table):
                self.assertEqual(self.rows(table), before[table])

    def test_merge_keeps_one_shop_of_a_name(self):
        # The server already has a "bol.com" under another id. The film from
        # the archive has to end up on that one, not without a shop.
        self.seed()
        self.export()
        self.conn.execute("DELETE FROM movies WHERE id=%s", (self.movie,))
        self.conn.execute("DELETE FROM purchase_places")
        here = self.one("INSERT INTO purchase_places (name, name_key) VALUES ('Bol.com','bol.com') RETURNING id")
        self.restore(mode="merge")
        self.assertEqual(self.one("SELECT count(*) FROM purchase_places"), 1)
        self.assertEqual(self.one("SELECT purchase_place_id FROM movies WHERE id=%s", self.movie), here)
        self.assertEqual(str(self.one("SELECT purchase_price FROM movies WHERE id=%s", self.movie)), "19.99")

    def test_deleted_films_stay_deleted(self):
        self.seed()
        self.export()
        self.conn.execute("DELETE FROM movies WHERE id=%s", (self.gone,))
        self.restore()
        self.assertIsNotNone(self.one("SELECT deleted_at FROM movies WHERE id=%s", self.gone))

    def test_full_restore_of_an_older_backup_brings_back_removed_items(self):
        # Older backups have no deletion column. Everything here was live.
        self.seed()
        self.conn.execute("UPDATE movies SET deleted_at=NULL")
        self.conn.execute("UPDATE containers SET deleted_at=NULL")
        self.export()
        self.downgrade_archive()
        self.conn.execute("UPDATE movies SET deleted_at=now()")
        self.conn.execute("UPDATE containers SET deleted_at=now()")
        self.restore()
        for table in ("movies", "containers"):
            with self.subTest(table=table):
                self.assertEqual(self.one(f"SELECT count(*) FROM {table} WHERE deleted_at IS NOT NULL"), 0)

    def test_merge_of_an_older_backup_does_not_undo_a_deletion(self):
        self.seed()
        self.export()
        self.downgrade_archive()
        self.conn.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (self.movie,))
        self.restore(mode="merge")
        self.assertIsNotNone(self.one("SELECT deleted_at FROM movies WHERE id=%s", self.movie))

    def test_merge_does_not_undo_a_deletion(self):
        self.seed()
        self.export()
        self.conn.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (self.movie,))
        self.restore(mode="merge")
        self.assertIsNotNone(self.one("SELECT deleted_at FROM movies WHERE id=%s", self.movie))

    def test_restore_of_collection_only_leaves_the_rest_alone(self):
        self.seed()
        self.export()
        kept = ("watchlist_items", "watch_history", "movie_user_ratings", "entity_media", "media_assets")
        before = {table: self.rows(table) for table in kept}
        self.restore(scopes=["collection"])
        for table in kept:
            with self.subTest(table=table):
                self.assertEqual(self.rows(table), before[table])

    def test_own_photos_travel_without_an_artwork_choice(self):
        self.seed()
        self.export(["collection"])
        with zipfile.ZipFile(self.archive) as zf:
            self.assertEqual(zf.read("media/media/scan.jpg"), self.photo)

    def test_rows_of_a_missing_user_are_not_merged_into_another(self):
        self.seed()
        self.export(NO_ACCOUNTS)
        self.conn.execute("DELETE FROM users WHERE id=%s", (self.bob,))
        summary = self.restore()
        self.assertEqual(self.one("SELECT count(*) FROM watchlist_items"), 1)
        self.assertEqual(self.one("SELECT score FROM movie_user_ratings WHERE user_id=%s", self.alice), 8)
        self.assertGreater(summary["personalLists"]["skippedUnknownUsers"], 0)

    def test_one_unknown_user_is_the_person_restoring_on_a_new_server(self):
        self.seed()
        self.conn.execute("DELETE FROM users WHERE id=%s", (self.bob,))
        self.export(NO_ACCOUNTS)
        self.conn.execute("DELETE FROM users")
        carol = self.one("INSERT INTO users (username) VALUES ('carol') RETURNING id")
        self.restore(personal_list_user_id=carol)
        self.assertEqual(self.one("SELECT user_id FROM loans"), carol)
        self.assertEqual(self.one("SELECT user_id FROM watchlist_items"), carol)

    def test_values_that_moved_between_kept_records_come_back(self):
        self.seed()
        self.conn.execute("UPDATE movies SET barcode='456' WHERE id=%s", (self.show,))
        series = self.one("SELECT series_id FROM movies WHERE id=%s", self.show)
        self.conn.execute(
            "INSERT INTO series_seasons (public_id, series_id, season_number) VALUES ('s1s2',%s,2)", (series,)
        )

        def values():
            return [
                self.conn.execute(query).fetchall() for query in (
                    "SELECT id, barcode FROM movies ORDER BY public_id",
                    "SELECT id, season_number FROM series_seasons ORDER BY public_id",
                )
            ]

        before = values()
        self.export()
        for statement in (
            "UPDATE movies SET barcode=NULL",
            "UPDATE movies SET barcode=CASE public_id WHEN 'm1' THEN '456' ELSE '123' END WHERE public_id IN ('m1','m2')",
            "UPDATE series_seasons SET season_number=9 WHERE public_id='s1s1'",
            "UPDATE series_seasons SET season_number=1 WHERE public_id='s1s2'",
            "UPDATE series_seasons SET season_number=2 WHERE public_id='s1s1'",
        ):
            self.conn.execute(statement)
        self.restore()
        self.assertEqual(values(), before)

    def test_one_of_several_users_is_not_taken_for_the_person_restoring(self):
        self.seed()
        self.export(NO_ACCOUNTS)
        self.conn.execute("DELETE FROM users WHERE id=%s", (self.bob,))
        carol = self.one("INSERT INTO users (username) VALUES ('carol') RETURNING id")
        self.restore(personal_list_user_id=carol)
        for table in ("watch_history", "watchlist_items", "movie_user_ratings", "tags", "loans"):
            with self.subTest(table=table):
                self.assertEqual(self.one(f"SELECT count(*) FROM {table} WHERE user_id=%s", carol), 0)

    def test_a_picture_held_under_another_id_gets_the_archived_pins(self):
        self.seed()
        sha = hashlib.sha256(self.photo).hexdigest()
        self.conn.execute(
            "UPDATE media_assets SET metadata=%s",
            (json.dumps({"lockedPrimary": True, "pinnedFor": [str(self.movie)]}),),
        )
        self.export()
        other = self.one("INSERT INTO movies (public_id, title) VALUES ('later','Later') RETURNING id")
        self.conn.execute("DELETE FROM media_assets")
        current = self.one(
            "INSERT INTO media_assets (kind, variant, storage_key, sha256, metadata)"
            " VALUES ('scan','original','media/scan.jpg',%s,%s) RETURNING id",
            sha, json.dumps({"lockedPrimary": True, "pinnedFor": [str(other)]}),
        )
        self.restore(mode="merge")
        self.assertEqual(self.one("SELECT id FROM media_assets"), current)
        metadata = self.one("SELECT metadata FROM media_assets")
        self.assertTrue(metadata["lockedPrimary"])
        self.assertEqual(metadata["pinnedFor"], sorted([str(self.movie), str(other)]))

    def test_a_picture_held_under_another_id_stays_unpinned(self):
        self.seed()
        sha = hashlib.sha256(self.photo).hexdigest()
        unpinned = json.dumps({"source": "upload", "pinnedFor": []})
        self.conn.execute("UPDATE media_assets SET metadata=%s", (unpinned,))
        self.export()
        self.conn.execute("DELETE FROM media_assets")
        current = self.one(
            "INSERT INTO media_assets (kind, variant, storage_key, sha256)"
            " VALUES ('scan','original','media/scan.jpg',%s) RETURNING id",
            sha,
        )
        self.restore(mode="merge")
        self.assertEqual(self.one("SELECT id FROM media_assets"), current)
        self.assertEqual(self.one("SELECT metadata FROM media_assets")["pinnedFor"], [])

    def downgrade_archive(self):
        """Rewrite the archive as an earlier version made it."""
        old = self.root / "old.zip"
        dropped = {
            "movies": ("release_title", "location_id", "client_id", "deleted_at", "media_type", "series_id", "disc_count"),
            "containers": ("location_id", "deleted_at", "client_id"),
        }
        with zipfile.ZipFile(self.archive) as source, zipfile.ZipFile(old, "w") as target:
            manifest = json.loads(source.read("manifest.json"))
            manifest["options"].pop("includeOwnImages")
            for name in source.namelist():
                if name == "manifest.json" or name.startswith("media/"):
                    continue
                table = name[5:-5]
                if table in next_backup.COLLECTION_TABLES_ADDED_AFTER_V2 and table not in (
                    "custom_field_definitions", "movie_custom_field_values", "container_custom_field_values"
                ):
                    manifest["tables"].pop(table, None)
                    continue
                rows = json.loads(source.read(name))
                if table == "media_assets":
                    rows = [row for row in rows if row["kind"] != "scan"]
                    manifest["tables"][table] = {"count": len(rows)}
                for row in rows:
                    for column in dropped.get(table, ()):
                        row.pop(column, None)
                target.writestr(name, json.dumps(rows))
            target.writestr("manifest.json", json.dumps(manifest))
        self.archive = old

    def test_an_older_backup_with_missing_photos_restores_with_a_warning(self):
        self.seed()
        self.export()
        self.downgrade_archive()
        report = next_backup.validate_backup_zip(self.archive)
        self.assertTrue(report["valid"], report["errors"])
        self.assertTrue(any("own photos" in text for text in report["warnings"]))
        kept = ("movie_genres", "movie_discs", "movie_seasons", "movie_episodes", "movie_tags",
                "loans", "series", "locations", "entity_media", "media_assets", "movies")
        before = {table: self.rows(table) for table in kept}
        # The archive cannot say this film was removed, so it comes back, as
        # the deletion warning of such a backup says.
        for row in before["movies"]:
            if row["id"] == str(self.gone):
                row["deleted_at"] = None
        before["movies"].sort(key=lambda row: json.dumps(row, sort_keys=True))
        self.restore()
        for table in kept:
            with self.subTest(table=table):
                self.assertEqual(self.rows(table), before[table])

    def test_an_older_backup_restores_into_an_empty_library(self):
        self.seed()
        self.export()
        self.downgrade_archive()
        for table in ("movies", "containers", "series", "locations", "entity_media", "media_assets"):
            self.conn.execute(f"DELETE FROM {table}")
        self.restore()
        self.assertEqual(self.one("SELECT count(*) FROM movies"), 3)


class BackupCoverageTests(MigratedDatabase):
    """A new table or column has to be put in the backup or left out on purpose."""

    def test_tables_that_refer_to_the_collection_are_decided_on(self):
        references = self.conn.execute(
            "SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent"
            " FROM pg_constraint c WHERE c.contype='f'"
        ).fetchall()
        found = {"movies", "containers", "series", "locations", "tags", "custom_field_definitions"}
        while True:
            more = {row["child"] for row in references if row["parent"] in found} - found
            if not more:
                break
            found |= more
        columns = self.conn.execute(
            "SELECT c.table_name, array_agg(c.column_name::text) AS names FROM information_schema.columns c"
            " JOIN information_schema.tables t USING (table_schema, table_name)"
            " WHERE c.table_schema='public' AND t.table_type='BASE TABLE' GROUP BY c.table_name"
        ).fetchall()
        for row in columns:
            names = set(row["names"])
            if names & {"movie_id", "container_id"} or {"entity_type", "entity_id"} <= names:
                found.add(row["table_name"])
        undecided = found - set(next_backup.BACKUP_TABLES) - set(next_backup.BACKUP_EXCLUDED_TABLES)
        self.assertEqual(
            undecided, set(),
            "add these to the backup in next_backup.py, or to BACKUP_EXCLUDED_TABLES with a reason",
        )

    def test_every_column_of_a_backed_up_table_is_decided_on(self):
        for spec in next_backup.BACKUP_TABLE_SPECS:
            actual = {
                row["column_name"]
                for row in self.conn.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema='public' AND table_name=%s AND is_generated='NEVER'",
                    (spec.name,),
                )
            }
            excluded = next_backup.BACKUP_EXCLUDED_COLUMNS.get(spec.name, frozenset())
            with self.subTest(table=spec.name):
                self.assertEqual(actual - set(spec.columns) - excluded, set())

    def test_restore_handles_every_table_of_the_backup(self):
        handled = (
            set(next_backup.COLLECTION_UPSERT_ORDER)
            | set(next_backup.USER_OWNED_TABLES)
            | set(next_backup.SCOPE_TABLES["user_accounts"])
            | set(next_backup.SCOPE_TABLES["media_groups"])
        )
        self.assertEqual(set(next_backup.BACKUP_TABLES) - handled, set())


if __name__ == "__main__":
    unittest.main()

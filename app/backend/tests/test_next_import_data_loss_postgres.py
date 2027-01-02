"""Deleting, importing, merging and job claiming must not lose anybody's data.

Against a real database: the rules live in constraints, cascades, sessions and
advisory locks that a fake cursor does not have.
"""

import os
import unittest
import json
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

# CI runs these from app/backend, a local run from the repository root.
try:
    import next_app as na
    import next_worker as worker
    from scripts import sync_dedup_merge as merge
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name not in {"next_app", "next_worker", "scripts", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        from app.backend import next_app as na
        from app.backend import next_worker as worker
        from app.backend.scripts import sync_dedup_merge as merge
    except ModuleNotFoundError:  # minimal environments
        na = worker = merge = None

DATABASE_URL = os.environ.get("DATABASE_URL")
READY = bool(DATABASE_URL and psycopg is not None and na is not None)


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)


class Fixtures(unittest.TestCase):
    """Committed rows, removed again: the import opens its own connection."""

    def setUp(self):
        self.tag = uuid.uuid4().hex[:8]
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.users = []
        self.addCleanup(self._cleanup)
        self.ann = self._user("ann")
        self.bob = self._user("bob")

    def _cleanup(self):
        # An import queues refresh work per film; a job left pointing at a
        # removed film fails in whatever runs the worker next.
        self.db.execute(
            "DELETE FROM background_jobs WHERE payload->>'movieId' IN "
            "(SELECT id::text FROM movies WHERE title LIKE %s)",
            (f"%{self.tag}%",),
        )
        for table in ("containers", "movies"):
            self.db.execute(f"DELETE FROM {table} WHERE title LIKE %s", (f"%{self.tag}%",))
        self.db.execute("DELETE FROM background_jobs WHERE payload->>'tag'=%s", (self.tag,))
        self.db.execute("DELETE FROM users WHERE username LIKE %s", (f"loss-%-{self.tag}",))

    def _user(self, label):
        return self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id", (f"loss-{label}-{self.tag}",)
        ).fetchone()["id"]

    def _actor(self, user_id, *permissions):
        return {"id": str(user_id), "role": "editor", "permissions": list(permissions)}

    def _movie(self, owner, title="Film", **columns):
        values = {"public_id": f"loss-{uuid.uuid4().hex}", "title": f"{title} {self.tag}", "owner_id": owner, **columns}
        return self.db.execute(
            f"INSERT INTO movies ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))}) RETURNING id",
            tuple(values.values()),
        ).fetchone()["id"]

    def _container(self, owner, kind="box_set", title="Set", **columns):
        values = {
            "public_id": f"loss-{uuid.uuid4().hex}", "container_type": kind,
            "title": f"{title} {self.tag}", "owner_id": owner, **columns,
        }
        return self.db.execute(
            f"INSERT INTO containers ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))}) RETURNING id",
            tuple(values.values()),
        ).fetchone()["id"]

    def _row(self, table, record_id):
        return self.db.execute(f"SELECT * FROM {table} WHERE id=%s", (record_id,)).fetchone()

    def _import(self, actor, items):
        return worker.persist_collection_import(
            "import_loss_test", {"status": "ok", "items": items, "sourcePath": self.tag}, actor
        )


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class ContainerDeleteTests(Fixtures):
    def test_only_films_the_person_may_delete_go_and_apps_hear_of_them(self):
        actor = self._actor(self.ann, "collection.view_all", "collection.delete_own", "containers.edit")
        box = self._container(self.ann)
        mine = self._movie(self.ann, "Mine")
        theirs = self._movie(self.bob, "Theirs")
        for order, movie_id in enumerate((mine, theirs)):
            self.db.execute(
                "INSERT INTO container_movies (container_id, movie_id, sort_order) VALUES (%s, %s, %s)",
                (box, movie_id, order),
            )
        with connect() as conn:
            _existing, deleted = na.delete_container_records(conn, box, delete_members=True, actor=actor)
        self.assertEqual(deleted["member_movies_kept"], 1)
        self.assertIsNone(self._row("movies", mine))
        self.assertIsNotNone(self._row("movies", theirs))
        announced = self.db.execute(
            "SELECT entity_id::text AS id FROM sync_changes WHERE entity_type='movie' AND operation='delete' "
            "AND entity_id::text = ANY(%s)",
            ([str(mine), str(theirs)],),
        ).fetchall()
        self.assertEqual([row["id"] for row in announced], [str(mine)])


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class ImportTests(Fixtures):
    def test_a_deleted_film_is_imported_again_as_a_new_record(self):
        item = {"externalId": self.tag, "title": f"Again {self.tag}", "barcode": f"T{self.tag}", "year": "2001"}
        self._import(self._actor(self.ann), [item])
        first = self.db.execute("SELECT id FROM movies WHERE barcode=%s", (item["barcode"],)).fetchone()["id"]
        self.db.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (first,))

        summary = self._import(self._actor(self.ann), [item])

        self.assertEqual((summary["created"], summary["errors"]), (1, []))
        live = self.db.execute("SELECT id FROM movies WHERE barcode=%s AND deleted_at IS NULL", (item["barcode"],))
        second = live.fetchone()["id"]
        self.assertNotEqual(first, second)
        self.assertIsNotNone(self._row("movies", first)["deleted_at"])
        self.assertEqual(self._import(self._actor(self.ann), [item])["updated"], 1)

    def _films(self, like="%"):
        return self.db.execute(
            "SELECT title, barcode, edition FROM movies WHERE title LIKE %s AND title LIKE %s "
            "AND deleted_at IS NULL ORDER BY title, edition",
            (f"%{self.tag}%", like),
        ).fetchall()

    def _file_rows(self, prefix="row"):
        """Four rows as an import plugin hands them over (helmerzNL/DiscVault#1048)."""
        box = f"Quadrilogy {self.tag}"
        return [
            {"externalId": f"{prefix}-1-{self.tag}", "title": f"Alien {self.tag}", "year": "1979", "format": "DVD",
             "boxSetTitle": box, "boxSetBarcode": f"Q{self.tag}"},
            {"externalId": f"{prefix}-2-{self.tag}", "title": f"Aliens {self.tag}", "year": "1986", "format": "DVD",
             "boxSetTitle": box, "boxSetBarcode": f"Q{self.tag}"},
            {"externalId": f"{prefix}-3-{self.tag}", "title": f"Friends {self.tag}", "year": "1994", "format": "DVD",
             "edition": "Season 1"},
            {"externalId": f"{prefix}-4-{self.tag}", "title": f"Friends {self.tag}", "year": "1994", "format": "DVD",
             "edition": "Season 2"},
        ]

    def test_rows_of_one_file_stay_separate_films_and_a_second_import_adds_none(self):
        actor = self._actor(self.ann)

        first = self._import(actor, self._file_rows())

        self.assertEqual((first["created"], first["updated"], first["errors"]), (4, 0, []))
        self.assertEqual(
            [(film["title"], film["edition"]) for film in self._films()],
            [(f"Alien {self.tag}", None), (f"Aliens {self.tag}", None),
             (f"Friends {self.tag}", "Season 1"), (f"Friends {self.tag}", "Season 2")],
        )
        box = self.db.execute(
            "SELECT c.barcode, count(cm.movie_id) AS films FROM containers c "
            "JOIN container_movies cm ON cm.container_id=c.id WHERE c.title=%s GROUP BY c.id",
            (f"Quadrilogy {self.tag}",),
        ).fetchall()
        self.assertEqual([(row["barcode"], row["films"]) for row in box], [(f"Q{self.tag}", 2)])

        again = self._import(actor, self._file_rows())
        self.assertEqual((again["created"], again["updated"], again["errors"]), (0, 4, []))
        # The same file under another name: no row finds its own address, so
        # each finds a film by what it says, and no two rows find the same one.
        renamed = self._import(actor, self._file_rows(prefix="other"))
        self.assertEqual((renamed["created"], renamed["updated"], renamed["errors"]), (0, 4, []))
        self.assertEqual(len(self._films()), 4)

    def test_a_film_already_owned_is_matched_by_one_row_only(self):
        owned = self._movie(self.ann, "Friends", year="1994", format="DVD")

        summary = self._import(self._actor(self.ann), self._file_rows()[2:])

        self.assertEqual((summary["created"], summary["updated"], summary["errors"]), (1, 1, []))
        self.assertEqual(len(self._films("Friends%")), 2)
        self.assertEqual(self._row("movies", owned)["edition"], "Season 1")

    def test_a_barcode_two_rows_share_is_written_once_and_reported(self):
        barcode = f"S{self.tag}"
        summary = self._import(
            self._actor(self.ann),
            [
                {"externalId": f"a-{self.tag}", "title": f"Heat {self.tag}", "year": "1995", "barcode": barcode},
                {"externalId": f"b-{self.tag}", "title": f"Ronin {self.tag}", "year": "1998", "barcode": barcode,
                 "sourceRow": 7},
            ],
        )

        self.assertEqual((summary["created"], summary["errors"]), (2, []))
        self.assertEqual(
            [(film["title"], film["barcode"]) for film in self._films()],
            [(f"Heat {self.tag}", barcode), (f"Ronin {self.tag}", None)],
        )
        self.assertEqual(summary["rowReportCounts"], {"shared_barcode": 1})
        self.assertEqual(
            [(entry["reason"], entry["row"], entry["title"]) for entry in summary["rowReport"]],
            [("shared_barcode", 7, f"Ronin {self.tag}")],
        )
        self.assertIn("import_shared_barcode", [warning["code"] for warning in summary["warnings"]])

    def test_the_same_file_uploaded_again_does_not_make_its_collections_twice(self):
        actor = self._actor(self.ann)
        shelf = f"Shelf {self.tag}"
        rows = [{"externalId": f"c-{self.tag}", "title": f"Shelved {self.tag}", "year": "2001", "format": "DVD",
                 "collectionTitle": shelf}]
        mine = self._container(self.bob, kind="collection", title="x")
        self.db.execute("UPDATE containers SET title=%s WHERE id=%s", (shelf, mine))

        # An upload lands in a new folder every time, and the path is part of
        # what a container's id is derived from.
        for folder in ("first", "second"):
            worker.persist_collection_import(
                "import_loss_test",
                {"status": "ok", "items": [dict(row) for row in rows], "sourcePath": f"/uploads/{folder}/{self.tag}.csv"},
                actor,
            )

        found = self.db.execute(
            "SELECT owner_id FROM containers WHERE container_type='collection' AND title=%s AND deleted_at IS NULL",
            (shelf,),
        ).fetchall()
        # One of the importer's own, beside the other user's that was left alone.
        self.assertEqual(sorted(str(row["owner_id"]) for row in found), sorted([str(self.ann), str(self.bob)]))

    def test_a_file_id_that_now_carries_another_film_does_not_touch_the_first(self):
        actor = self._actor(self.ann)
        key = f"n1-{self.tag}"
        self._import(actor, [{"externalId": key, "title": f"Alien {self.tag}", "year": "1979", "format": "DVD"}])

        # A second file numbers its rows the same way.
        summary = self._import(
            actor,
            [{"externalId": key, "title": f"Heat {self.tag}", "year": "1995", "format": "Blu-ray",
              "barcode": f"H{self.tag}", "sourceRow": 3}],
        )

        self.assertEqual((summary["created"], summary["updated"], summary["errors"]), (1, 0, []))
        self.assertEqual(
            [(film["title"], film["barcode"]) for film in self._films()],
            [(f"Alien {self.tag}", None), (f"Heat {self.tag}", f"H{self.tag}")],
        )
        self.assertEqual(
            [(entry["reason"], entry["row"], entry["otherTitle"]) for entry in summary["rowReport"]],
            [("id_other_film", 3, f"Alien {self.tag}")],
        )
        self.assertIn("import_id_match_check", [warning["code"] for warning in summary["warnings"]])

    def test_a_film_renamed_in_the_file_is_still_the_same_film_and_is_reported(self):
        actor = self._actor(self.ann)
        key = f"n2-{self.tag}"
        self._import(actor, [{"externalId": key, "title": f"Leon {self.tag}", "year": "1994", "format": "DVD"}])

        summary = self._import(
            actor,
            [{"externalId": key, "title": f"The Professional {self.tag}", "year": "1994", "format": "DVD",
              "edition": "Director's Cut", "sourceRow": 2}],
        )

        self.assertEqual((summary["created"], summary["updated"], summary["errors"]), (0, 1, []))
        # Fill, not overwrite: the title the library has stays, the empty edition is filled.
        self.assertEqual(
            [(film["title"], film["edition"]) for film in self._films()],
            [(f"Leon {self.tag}", "Director's Cut")],
        )
        self.assertEqual(
            [(entry["reason"], entry["row"], entry["otherTitle"]) for entry in summary["rowReport"]],
            [("id_title_differs", 2, f"Leon {self.tag}")],
        )

    def test_the_same_title_under_the_same_file_id_is_matched_without_a_notice(self):
        actor = self._actor(self.ann)
        key = f"n3-{self.tag}"
        self._import(actor, [{"externalId": key, "title": f"Ronin {self.tag}", "year": "1998"}])

        summary = self._import(actor, [{"externalId": key, "title": f"RONIN  {self.tag}", "year": "1999"}])

        self.assertEqual((summary["created"], summary["updated"], summary["rowReport"]), (0, 1, []))

    def test_a_film_whose_id_went_to_another_is_still_found_by_its_barcode(self):
        actor = self._actor(self.ann)
        self._import(actor, [
            {"externalId": f"n4-{self.tag}", "title": f"Alien {self.tag}", "year": "1979"},
            {"externalId": f"n5-{self.tag}", "title": f"Heat {self.tag}", "year": "1995", "barcode": f"K{self.tag}"},
        ])

        # The collection was renumbered: Heat now has the id Alien had.
        summary = self._import(
            actor, [{"externalId": f"n4-{self.tag}", "title": f"Heat {self.tag}", "year": "1995", "barcode": f"K{self.tag}"}]
        )

        self.assertEqual((summary["created"], summary["updated"]), (0, 1))
        self.assertEqual(len(self._films()), 2)

    def test_rows_the_plugin_left_out_are_named_in_the_report(self):
        result = {
            "status": "ok", "sourcePath": self.tag,
            "items": [{"externalId": f"only-{self.tag}", "title": f"Lone {self.tag}"}],
            "counts": {"duplicateRows": 2, "rowsWithoutTitle": 1},
            "rowReport": [
                {"reason": "duplicate", "file": "x.csv", "row": 4, "title": f"Lone {self.tag}", "sameAsRow": 1},
                {"reason": "duplicate", "file": "x.csv", "row": 5, "title": f"Lone {self.tag}", "sameAsRow": 1},
                {"reason": "no_title", "file": "x.csv", "row": 9, "title": ""},
            ],
        }

        summary = worker.persist_collection_import("import_loss_test", result, self._actor(self.ann))

        self.assertEqual(summary["rowReportCounts"], {"duplicate": 2, "no_title": 1})
        self.assertEqual([entry["row"] for entry in summary["rowReport"]], [4, 5, 9])
        left_out = [warning for warning in summary["warnings"] if warning["code"] == "import_rows_left_out"]
        self.assertEqual(len(left_out), 1)
        self.assertIn("3 row(s)", left_out[0]["message"])

    def test_another_users_film_and_box_set_are_left_alone(self):
        barcode = f"F{self.tag}"
        film = self._movie(self.bob, "Theirs", barcode=barcode)
        box = self._container(self.bob, barcode=f"B{self.tag}", title="Their set")
        before = (self._row("movies", film), self._row("containers", box))

        summary = self._import(
            self._actor(self.ann),
            [
                {"title": f"Renamed {self.tag}", "barcode": barcode, "overview": "new"},
                {"title": f"Set {self.tag}", "barcode": f"B{self.tag}", "itemType": "box_set",
                 "boxSetTitle": f"Renamed set {self.tag}"},
            ],
        )

        self.assertEqual((summary["skippedOtherOwner"], summary["errors"]), (2, []))
        self.assertEqual((self._row("movies", film), self._row("containers", box)), before)

    def test_an_approved_box_set_brings_its_films(self):
        members = [{"title": f"Part one {self.tag}"}, {"title": f"Part two {self.tag}"}]
        summary = self._import(
            self._actor(self.ann),
            [{"title": f"Saga {self.tag}", "itemType": "box_set", "boxSetTitle": f"Saga {self.tag}",
              "boxSetMembers": members, "format": "Blu-ray"}],
        )
        self.assertEqual((summary["created"], len(summary["rollbackMovieIds"])), (2, 2))
        count = self.db.execute(
            "SELECT count(*) AS n FROM container_movies cm JOIN containers c ON c.id=cm.container_id "
            "WHERE c.title=%s",
            (f"Saga {self.tag}",),
        ).fetchone()["n"]
        self.assertEqual(count, 2)

    def test_a_row_is_not_kept_without_its_checkpoint(self):
        rows = {
            "film": {"title": f"Lone {self.tag}"},
            "box set": {"title": f"Trio {self.tag}", "itemType": "box_set", "boxSetTitle": f"Trio {self.tag}",
                        "boxSetMembers": [{"title": f"Third {self.tag}"}]},
        }
        for label, item in rows.items():
            with self.subTest(label):
                with patch.object(worker, "save_import_checkpoint", side_effect=RuntimeError("worker died")):
                    with self.assertRaises(RuntimeError):
                        self._import(self._actor(self.ann), [item])
                for table in ("movies", "containers"):
                    count = self.db.execute(
                        f"SELECT count(*) AS n FROM {table} WHERE title LIKE %s", (f"%{self.tag}%",)
                    ).fetchone()["n"]
                    self.assertEqual(count, 0, table)

    def test_rows_past_the_limit_are_reported(self):
        items = [{"title": f"Row {n} {self.tag}"} for n in range(3)]
        with patch.object(worker, "IMPORT_ROW_LIMIT", 2):
            summary = self._import(self._actor(self.ann), items)
        self.assertEqual((summary["imported"], summary["rowsNotImported"]), (2, 1))
        self.assertIn("import_row_limit", [warning["code"] for warning in summary["warnings"]])


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class MergeTests(Fixtures):
    def test_a_merge_keeps_what_only_the_loser_had(self):
        winner = self._movie(self.ann, "Twice", notes="first", barcode=None)
        loser = self._movie(
            self.ann, "Twice", notes="second", location="shelf", purchase_price="12.50", barcode=f"M{self.tag}"
        )
        for movie_id, region in ((winner, "[]"), (loser, '["B"]')):
            self.db.execute(
                "INSERT INTO movie_technical_specs (movie_id, regions) VALUES (%s, %s)", (movie_id, region)
            )
        self.db.execute(
            "INSERT INTO loans (user_id, movie_id, borrower_name) VALUES (%s, %s, 'Cas')", (self.ann, loser)
        )
        self.db.execute(
            "INSERT INTO movie_user_ratings (user_id, movie_id, score) VALUES (%s, %s, 8)", (self.ann, loser)
        )
        self.db.execute(
            "INSERT INTO movie_discs (public_id, movie_id, label) VALUES (%s, %s, 'bonus')",
            (f"disc-{self.tag}", loser),
        )
        report = {"groups": [{"winner": str(winner), "losers": [str(loser)]}]}
        with connect() as conn:
            self.assertEqual(merge.execute_merge(conn, report), (1, 0))

        row = self._row("movies", winner)
        self.assertEqual((row["location"], row["barcode"]), ("shelf", f"M{self.tag}"))
        self.assertEqual(row["notes"], "first\n\nsecond")
        self.assertEqual(float(row["purchase_price"]), 12.5)
        for table in ("loans", "movie_user_ratings", "movie_discs", "movie_technical_specs"):
            count = self.db.execute(f"SELECT count(*) AS n FROM {table} WHERE movie_id=%s", (winner,)).fetchone()
            self.assertEqual(count["n"], 1, table)
        regions = self.db.execute("SELECT regions FROM movie_technical_specs WHERE movie_id=%s", (winner,))
        self.assertEqual(regions.fetchone()["regions"], ["B"])
        published = self.db.execute(
            "SELECT 1 FROM sync_changes WHERE entity_id::text=%s AND operation='upsert'", (str(winner),)
        ).fetchone()
        self.assertIsNotNone(published)

    def test_a_merge_moves_the_pin_with_the_picture(self):
        winner, loser = self._movie(self.ann, "Pinned"), self._movie(self.ann, "Pinned")
        other = self._movie(self.ann, "Other")
        asset = self.db.execute(
            "INSERT INTO media_assets (id, kind, variant, storage_backend, storage_key, sha256, metadata)"
            " VALUES (%s, 'poster', 'original', 'local', %s, %s, %s) RETURNING id",
            (
                uuid.uuid4(),
                f"{self.tag}/poster.jpg",
                uuid.uuid4().hex * 2,
                json.dumps({"lockedPrimary": True, "pinnedFor": [str(loser), str(other)]}),
            ),
        ).fetchone()["id"]
        self.addCleanup(self._delete_asset, asset)
        # The winner already has the picture, but not as its poster.
        for movie_id, primary in ((winner, False), (loser, True)):
            self.db.execute(
                "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary) "
                "VALUES ('movie', %s, %s, 'poster', %s)",
                (movie_id, asset, primary),
            )
        report = {"groups": [{"winner": str(winner), "losers": [str(loser)]}]}
        with connect() as conn:
            merge.execute_merge(conn, report)
        owners = self._row("media_assets", asset)["metadata"]["pinnedFor"]
        self.assertEqual(owners, sorted([str(winner), str(other)]))
        link = self.db.execute("SELECT is_primary FROM entity_media WHERE entity_id=%s", (winner,)).fetchone()
        self.assertTrue(link["is_primary"])

    def test_a_live_picture_outlasts_the_winners_deleted_link_and_the_sets_are_sent(self):
        winner, loser = self._movie(self.ann, "Art"), self._movie(self.ann, "Art")
        asset = self.db.execute(
            "INSERT INTO media_assets (kind, variant, storage_key, sha256) VALUES ('poster', 'original', %s, %s)"
            " RETURNING id",
            (f"{self.tag}/art.jpg", uuid.uuid4().hex * 2),
        ).fetchone()["id"]
        self.addCleanup(self._delete_asset, asset)
        for movie_id, deleted in ((winner, True), (loser, False)):
            self.db.execute(
                "INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, deleted_at) "
                "VALUES ('movie', %s, %s, 'poster', true, CASE WHEN %s THEN now() END)",
                (movie_id, asset, deleted),
            )
        with connect() as conn:
            merge.execute_merge(conn, {"groups": [{"winner": str(winner), "losers": [str(loser)]}]})
        link = self.db.execute("SELECT * FROM entity_media WHERE entity_id=%s", (winner,)).fetchone()
        self.assertIsNone(link["deleted_at"])
        self.assertTrue(link["is_primary"])
        sent = self.db.execute(
            "SELECT entity_type FROM sync_changes WHERE entity_id::text=%s", (str(winner),)
        ).fetchall()
        self.assertGreaterEqual(
            {row["entity_type"] for row in sent},
            {"movie", "movie_identifier", "movie_custom_values", "movie_scans"},
        )

    def _delete_asset(self, asset):
        self.db.execute("DELETE FROM entity_media WHERE media_id=%s", (asset,))
        self.db.execute("DELETE FROM media_assets WHERE id=%s", (asset,))

    def test_vaults_of_two_people_with_one_name_stay_apart(self):
        vaults = [self._container(owner, "vault", "Kids") for owner in (self.ann, self.bob)]
        with connect() as conn:
            groups, _ = merge.detect_container_groups(conn, container_types=["vault"])
        for members in groups["titleYear"].values():
            self.assertFalse(set(vaults) <= set(members))


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class JobRecoveryTests(Fixtures):
    def test_a_resumed_import_keeps_the_containers_it_has_not_reached_again(self):
        earlier = str(uuid.uuid4())
        job_id = self.db.execute(
            "INSERT INTO background_jobs (job_type, status, payload, result) VALUES ('loss.test', 'running', "
            "jsonb_build_object('tag', %s::text), jsonb_build_object('importCheckpoint', "
            "jsonb_build_object('containers', jsonb_build_array(%s::text)))) RETURNING id",
            (self.tag, earlier),
        ).fetchone()["id"]
        worker.persist_collection_import(
            "import_loss_test",
            {"status": "ok", "items": [{"externalId": self.tag, "title": f"Row {self.tag}"}], "sourcePath": self.tag},
            self._actor(self.ann, "collection.add", "collection.view_all"),
            job_id=job_id,
        )
        self.assertIn(earlier, self._status(job_id)["result"]["importCheckpoint"]["containers"])

    def _status(self, job_id):
        return self._row("background_jobs", job_id)

    def test_a_job_whose_worker_dies_is_retried_a_few_times_only(self):
        job_id = self.db.execute(
            "INSERT INTO background_jobs (job_type, payload, created_at) "
            "VALUES ('loss.test', jsonb_build_object('tag', %s::text), '2000-01-01') RETURNING id",
            (self.tag,),
        ).fetchone()["id"]
        for run in range(1, worker.MAX_INTERRUPTED_RUNS + 1):
            running = connect()
            self.assertEqual(worker.claim_job(running, "first")["id"], job_id)
            with connect() as other:
                self.assertEqual(self._status(job_id)["status"], "running")
                worker.recover_orphaned_jobs(other)
            # A live worker keeps its job.
            self.assertEqual(self._status(job_id)["status"], "running")
            running.close()
            with connect() as other:
                worker.recover_orphaned_jobs(other)
            row = self._status(job_id)
            self.assertEqual(row["attempts"], run)
        self.assertEqual(row["status"], "failed")


if __name__ == "__main__":
    unittest.main()

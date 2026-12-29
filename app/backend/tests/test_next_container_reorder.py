import os
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    from app.backend import next_app
    from app.backend.next_app import create_app
except ModuleNotFoundError as exc:  # Local minimal test environments may omit Flask.
    if exc.name != "flask":
        raise
    create_app = None


CONTAINER_ID = "00000000-0000-0000-0000-000000000010"
MOVIE_A = UUID("00000000-0000-0000-0000-000000000001")
MOVIE_B = UUID("00000000-0000-0000-0000-000000000002")
MOVIE_TOMBSTONED = UUID("00000000-0000-0000-0000-000000000003")
BOX_SET_C = UUID("00000000-0000-0000-0000-000000000004")


@unittest.skipIf(create_app is None, "Flask is not installed in this test environment")
class NextContainerMemberRouteTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.actor = {
            "id": "00000000-0000-0000-0000-000000000011",
            "role": "owner",
            "permissions": ["*"],
        }
        self.conn = MagicMock()
        self.connect_context = MagicMock()
        self.connect_context.__enter__.return_value = self.conn
        self.connect_context.__exit__.return_value = False
        self.transaction_context = MagicMock()
        self.transaction_context.__enter__.return_value = None
        self.transaction_context.__exit__.return_value = False
        self.conn.transaction.return_value = self.transaction_context
        self.cursor = MagicMock()
        self.cursor.rowcount = 1
        self.cursor_context = MagicMock()
        self.cursor_context.__enter__.return_value = self.cursor
        self.cursor_context.__exit__.return_value = False
        self.conn.cursor.return_value = self.cursor_context

    def container_movie_updates(self):
        return [
            call.args[1]
            for call in self.cursor.execute.call_args_list
            if call.args[0].strip().startswith("UPDATE container_movies")
        ]


class NextContainerReorderRouteTests(NextContainerMemberRouteTestCase):
    def reorder(self, movie_ids, *, linked, visible, kind="vault"):
        # The route reads the raw link set first (for the "is it linked at
        # all" check) and the visibility-filtered member set second.
        self.cursor.fetchall.side_effect = [
            [{"movie_id": movie_id} for movie_id in linked],
            [{"movie_id": movie_id} for movie_id in visible],
        ]
        with (
            patch("app.backend.next_app.connect", return_value=self.connect_context),
            patch("app.backend.next_app.next_auth_effective_enabled", return_value=False),
            patch("app.backend.next_app.require_next_permission", return_value=self.actor),
            patch("app.backend.next_app.table_exists", return_value=True),
            patch("app.backend.next_app.container_type_for_id", return_value=kind),
            patch("app.backend.next_app.emit_container_membership_change") as emit,
            patch("app.backend.next_app.container_detail_entity", return_value={"container": {"id": CONTAINER_ID}}) as detail,
        ):
            response = self.client.patch(
                f"/api/next/containers/{CONTAINER_ID}/movies/order",
                json={"movieIds": [str(movie_id) for movie_id in movie_ids]},
            )
        if response.status_code == 200:
            emit.assert_called_once_with(self.conn, UUID(CONTAINER_ID))
        return response, detail

    def test_box_set_without_an_account_still_uses_shared_order(self):
        self.actor["id"] = None
        response, _ = self.reorder(
            [MOVIE_B, MOVIE_A], linked=[MOVIE_A, MOVIE_B], visible=[MOVIE_A, MOVIE_B], kind="box_set",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([args[2] for args in self.container_movie_updates()], [MOVIE_B, MOVIE_A])

    def test_reorder_succeeds_when_a_tombstoned_link_is_omitted(self):
        # Soft-deleting a movie keeps its container_movies row, but the UI
        # never sees that member, so the posted order cannot include it.
        response, detail = self.reorder(
            [MOVIE_B, MOVIE_A],
            linked=[MOVIE_A, MOVIE_B, MOVIE_TOMBSTONED],
            visible=[MOVIE_A, MOVIE_B],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")
        container_uuid = UUID(CONTAINER_ID)
        self.assertEqual(
            self.container_movie_updates(),
            [(1, container_uuid, MOVIE_B), (2, container_uuid, MOVIE_A)],
        )
        detail.assert_called_once_with(self.conn, container_uuid, actor=self.actor)

    def test_reorder_still_requires_every_visible_member(self):
        response, _ = self.reorder(
            [MOVIE_A],
            linked=[MOVIE_A, MOVIE_B, MOVIE_TOMBSTONED],
            visible=[MOVIE_A, MOVIE_B],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("must include every linked movie", response.get_json()["error"])
        self.assertEqual(self.container_movie_updates(), [])

    def test_reorder_rejects_a_movie_that_is_not_linked(self):
        response, _ = self.reorder(
            [MOVIE_A, MOVIE_B, MOVIE_TOMBSTONED],
            linked=[MOVIE_A, MOVIE_B],
            visible=[MOVIE_A, MOVIE_B],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("not linked to this container", response.get_json()["error"])
        self.assertEqual(self.container_movie_updates(), [])


@unittest.skipUnless(os.environ.get("DATABASE_URL") and create_app, "PostgreSQL test database is not configured")
class BoxSetOrderPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg.rows import dict_row

        self.conn = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.enterContext(patch.object(next_app, "connect", return_value=nullcontext(self.conn)))
        self.enterContext(patch.object(next_app, "next_auth_effective_enabled", return_value=True))
        self.current_user = self.enterContext(patch.object(next_app, "next_auth_current_user"))
        self.editor, self.admin = uuid4(), uuid4()
        for user_id, role in ((self.editor, "media_editor"), (self.admin, "admin")):
            self.conn.execute("INSERT INTO users (id, username) VALUES (%s, %s)", (user_id, str(user_id)))
            self.conn.execute(
                "INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key=%s",
                (user_id, role),
            )
        self.a, self.b, self.c = (self.movie(title) for title in ("A", "B", "C"))
        self.box = self.box_set()

    def movie(self, title):
        movie_id = uuid4()
        self.conn.execute(
            "INSERT INTO movies (id, public_id, title, owner_id) VALUES (%s, %s, %s, %s)",
            (movie_id, str(movie_id), title, self.editor),
        )
        return movie_id

    def box_set(self):
        box = uuid4()
        self.conn.execute(
            "INSERT INTO containers (id, public_id, title, container_type) VALUES (%s, %s, 'Box', 'box_set')",
            (box, str(box)),
        )
        self.link(box, [self.a, self.b, self.c])
        return box

    def link(self, box, movies):
        from app.backend.next_worker import link_import_movie_to_container

        for position, movie_id in enumerate(movies, 1):
            link_import_movie_to_container(
                self.conn, container_id=box, container_type="box_set", movie_id=movie_id, sort_order=position,
            )

    def request(self, user_id, *, box=None, order=None, refresh=False, status=200):
        self.current_user.return_value = {"id": user_id}
        client = next_app.app.test_client()
        url = f"/api/next/containers/{box or self.box}"
        if order is not None:
            result = client.patch(f"{url}/movies/order", json={"movieIds": list(map(str, order))})
        elif refresh:
            result = client.post(f"{url}/metadata/refresh", json={})
        else:
            result = client.get(url)
        self.assertEqual(result.status_code, status, result.get_data(as_text=True)[:500])
        return result.get_json().get("detail")

    def assert_order(self, detail, *expected):
        for key in ("memberMovies", "aggregateMovies"):
            self.assertEqual([str(row["id"]) for row in detail[key]], list(map(str, expected)), key)

    def test_each_account_and_box_has_its_own_order_without_a_membership_change(self):
        a, b, c = self.a, self.b, self.c
        other = self.box_set()
        before = next_app.container_membership_snapshot(self.conn, self.box)
        self.assert_order(self.request(self.editor, order=[c, a, b]), c, a, b)
        self.assert_order(self.request(self.admin), a, b, c)
        self.assert_order(self.request(self.admin, order=[b, a, c]), b, a, c)
        self.assert_order(self.request(self.editor), c, a, b)
        self.assert_order(self.request(self.editor, box=other), a, b, c)
        self.assert_order(next_app.container_detail_entity(self.conn, self.box), a, b, c)
        self.assertEqual(next_app.container_membership_snapshot(self.conn, self.box), before)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sync_changes WHERE entity_type='container_membership' AND entity_id=%s",
            (str(self.box),),
        ).fetchone())

    def test_refresh_reimport_and_membership_changes_preserve_known_ranks(self):
        a, b, c = self.a, self.b, self.c
        self.request(self.editor, order=[b, c, a])
        self.request(self.editor, order=[c, b, a])
        with (
            patch.object(next_app, "fetch_box_set_artwork_from_sources", return_value={}),
            patch.object(next_app, "queue_receiver_payload_to_receivers", return_value={"skipped": True}),
        ):
            self.assert_order(self.request(self.editor, refresh=True), c, b, a)
        self.link(self.box, [a, c, b])
        self.assert_order(self.request(self.admin), a, c, b)
        self.assert_order(self.request(self.editor), c, b, a)
        self.conn.execute("DELETE FROM container_movies WHERE container_id=%s AND movie_id=%s", (self.box, b))
        d, e = self.movie("D"), self.movie("E")
        self.link(self.box, [e, a, d, c])
        self.assert_order(self.request(self.editor), c, a, e, d)
        self.assert_order(self.request(self.admin), e, a, d, c)

    def test_saved_ids_never_grant_visibility_and_only_exact_permutations_are_accepted(self):
        a, b, c = self.a, self.b, self.c
        self.request(self.editor, order=[c, b, a])
        self.conn.execute("UPDATE movies SET owner_id=%s WHERE id=%s", (self.admin, b))
        self.assert_order(self.request(self.editor), c, a)
        self.assert_order(self.request(self.admin), a, b, c)
        for invalid in ([a], [a, c, b], [a, c, uuid4()], [a, c, c]):
            with self.subTest(order=invalid):
                self.request(self.editor, order=invalid, status=400)
        self.assert_order(self.request(self.editor), c, a)
        self.assert_order(self.request(self.editor, order=[a, c]), a, c)
        self.conn.execute("UPDATE movies SET deleted_at=now() WHERE id=%s", (c,))
        self.request(self.editor, order=[a, c], status=400)
        self.assert_order(self.request(self.editor, order=[a]), a)


class NextContainerRemoveMovieRouteTests(NextContainerMemberRouteTestCase):
    def test_remove_container_movie_reports_success(self):
        # Regression: the route used to reference an unassigned `actor` after
        # the delete committed, turning every successful removal into a 500.
        with (
            patch("app.backend.next_app.connect", return_value=self.connect_context),
            patch("app.backend.next_app.next_auth_effective_enabled", return_value=False),
            patch("app.backend.next_app.require_next_permission", return_value=self.actor),
            patch("app.backend.next_app.table_exists", return_value=True),
            patch("app.backend.next_app.container_type_for_id", return_value="box_set"),
            patch("app.backend.next_app.emit_container_membership_change"),
            patch("app.backend.next_app.capture_collection_value_snapshot") as snapshot,
            patch("app.backend.next_app.container_detail_entity", return_value={"container": {"id": CONTAINER_ID}}) as detail,
        ):
            response = self.client.delete(f"/api/next/containers/{CONTAINER_ID}/movies/{MOVIE_A}")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["changed"], 1)
        snapshot.assert_called_once_with(self.conn, self.actor)
        detail.assert_called_once_with(self.conn, UUID(CONTAINER_ID), actor=self.actor)


class NextCollectionReorderRouteTests(NextContainerMemberRouteTestCase):
    def reorder(self, items, *, linked, visible_movies, visible_containers):
        # Raw link rows first, then the visible movie items, then the visible
        # container items.
        self.cursor.fetchall.side_effect = [
            [{"item_type": item_type, "item_id": item_id} for item_type, item_id in linked],
            [{"item_type": item_type, "item_id": item_id} for item_type, item_id in visible_movies],
            [{"item_type": item_type, "item_id": item_id} for item_type, item_id in visible_containers],
        ]
        with (
            patch("app.backend.next_app.connect", return_value=self.connect_context),
            patch("app.backend.next_app.next_auth_effective_enabled", return_value=False),
            patch("app.backend.next_app.require_any_next_permission", return_value=self.actor),
            patch("app.backend.next_app.table_exists", return_value=True),
            patch("app.backend.next_app.container_type_for_id", return_value="collection"),
            patch("app.backend.next_app.container_detail_entity", return_value={"container": {"id": CONTAINER_ID}}),
            patch("app.backend.next_app.emit_container_membership_change"),
        ):
            response = self.client.patch(
                f"/api/next/collections/{CONTAINER_ID}/items/order",
                json={
                    "items": [
                        {"itemType": item_type, "itemId": str(item_id)}
                        for item_type, item_id in items
                    ]
                },
            )
        return response

    def test_reorder_succeeds_when_a_hidden_item_is_omitted(self):
        response = self.reorder(
            [("box_set", BOX_SET_C), ("movie", MOVIE_A)],
            linked=[("movie", MOVIE_A), ("movie", MOVIE_TOMBSTONED), ("box_set", BOX_SET_C)],
            visible_movies=[("movie", MOVIE_A)],
            visible_containers=[("box_set", BOX_SET_C)],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")

    def test_reorder_still_requires_every_visible_item(self):
        response = self.reorder(
            [("movie", MOVIE_A)],
            linked=[("movie", MOVIE_A), ("box_set", BOX_SET_C)],
            visible_movies=[("movie", MOVIE_A)],
            visible_containers=[("box_set", BOX_SET_C)],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("must include every linked item", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()

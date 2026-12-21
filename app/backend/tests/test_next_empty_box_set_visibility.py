import unittest
from unittest import mock

from app.backend import next_app


class EmptyBoxSetVisibilityTests(unittest.TestCase):
    def where(self, actor):
        with mock.patch.object(next_app, "table_exists", return_value=True):
            return next_app.visible_container_where_sql(None, actor, "c")

    def test_user_with_own_scope_sees_containers_they_own_even_when_empty(self):
        actor = {"id": "user-1", "role": "member", "permissions": ["collection.view_own"]}
        sql, params = self.where(actor)
        self.assertIn("c.owner_id=%s", sql)
        self.assertEqual(params[0], "user-1")

    def test_user_without_a_view_scope_does_not_get_the_owner_clause(self):
        actor = {"id": "user-2", "role": "member", "permissions": []}
        sql, _params = self.where(actor)
        self.assertNotIn("c.owner_id=%s", sql)

    def test_full_scope_is_unchanged(self):
        sql, params = self.where({"id": "o", "role": "owner", "permissions": ["*"]})
        self.assertEqual((sql, params), ("TRUE", []))


if __name__ == "__main__":
    unittest.main()

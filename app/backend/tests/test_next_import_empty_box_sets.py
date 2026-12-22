import unittest
from unittest import mock
from uuid import uuid4

from app.backend import next_worker


class ImportBoxSetsWithoutFilmsTests(unittest.TestCase):
    def empty(self, box_sets, filled):
        conn = mock.MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [{"container_id": value} for value in filled]
        with mock.patch.object(next_worker, "table_exists", return_value=True):
            return next_worker.import_box_sets_without_films(conn, box_sets)

    def test_a_set_that_already_existed_and_is_still_empty_is_reported(self):
        empty_id, filled_id = uuid4(), uuid4()
        box_sets = {
            empty_id: {"id": str(empty_id), "title": "Alien Trilogy", "barcode": ""},
            filled_id: {"id": str(filled_id), "title": "Rocky Collection", "barcode": ""},
        }
        self.assertEqual(self.empty(box_sets, [filled_id]), [box_sets[empty_id]])

    def test_no_box_sets_asks_the_database_nothing(self):
        self.assertEqual(next_worker.import_box_sets_without_films(None, {}), [])


if __name__ == "__main__":
    unittest.main()

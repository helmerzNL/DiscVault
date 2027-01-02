"""Sorting and exporting on instance-defined fields.

Filtering on them is done by the filter builder, see test_next_library_rules.py.

The export is a cross-platform contract. `DEFAULT_EXPORT_COLUMN_KEYS` must not
move: a custom column exists on one instance and not another, so a default
selection that included one could never produce the same file twice.
"""

import os
import sys
import unittest


BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
NEXT_VIEWS_UI_PATH = os.path.join(BACKEND_DIR, "next_views_ui.py")

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import next_export_columns  # noqa: E402
from next_common import NextApiError  # noqa: E402


def _source() -> str:
    with open(NEXT_VIEWS_UI_PATH, "r", encoding="utf-8") as handle:
        return handle.read()


FIELDS = [
    {"key": "shelf", "name": "Shelf", "fieldType": "text"},
    {"key": "rip", "name": "Rip status", "fieldType": "select"},
]


class ExportCatalogueTests(unittest.TestCase):
    def test_custom_columns_are_appended_and_default_off(self):
        catalogue = next_export_columns.export_column_catalogue(FIELDS)
        keys = [column["key"] for column in catalogue]
        self.assertEqual(keys[-2:], ["custom:shelf", "custom:rip"])
        for column in catalogue:
            if column["key"].startswith("custom:"):
                with self.subTest(column=column["key"]):
                    self.assertFalse(column["default"])

    def test_the_default_selection_is_untouched_by_custom_fields(self):
        # Two installations legitimately define different fields, so a default
        # selection containing one could never produce the same file twice.
        before = list(next_export_columns.DEFAULT_EXPORT_COLUMN_KEYS)
        next_export_columns.export_column_catalogue(FIELDS)
        self.assertEqual(list(next_export_columns.DEFAULT_EXPORT_COLUMN_KEYS), before)
        self.assertFalse([key for key in before if key.startswith("custom:")])

    def test_a_custom_column_carries_the_owners_label_and_no_i18n_key(self):
        catalogue = next_export_columns.export_column_catalogue(FIELDS)
        shelf = next(column for column in catalogue if column["key"] == "custom:shelf")
        self.assertEqual(shelf["label"], "Shelf")
        self.assertEqual(shelf["i18nKey"], "")

    def test_a_known_custom_column_is_accepted(self):
        self.assertEqual(
            next_export_columns.normalize_columns(["title", "custom:rip"], FIELDS),
            ["title", "custom:rip"],
        )

    def test_an_undefined_custom_column_is_refused_like_a_typo(self):
        with self.assertRaises(NextApiError):
            next_export_columns.normalize_columns(["title", "custom:nope"], FIELDS)

    def test_custom_columns_come_out_in_definition_order_not_request_order(self):
        # A stored column selection must keep producing the same column order.
        self.assertEqual(
            next_export_columns.normalize_columns(["custom:rip", "custom:shelf"], FIELDS),
            ["custom:shelf", "custom:rip"],
        )

    def test_a_request_naming_only_custom_columns_is_valid(self):
        self.assertEqual(
            next_export_columns.normalize_columns(["custom:shelf"], FIELDS), ["custom:shelf"]
        )

    def test_without_definitions_a_custom_column_is_refused(self):
        with self.assertRaises(NextApiError):
            next_export_columns.normalize_columns(["custom:shelf"], [])


class SortingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _source()

    def test_a_custom_sort_key_is_checked_against_the_live_definitions(self):
        start = self.source.index("function normalizeLibraryDetailSort")
        block = self.source[start : start + 1600]
        self.assertIn('raw.startsWith("custom:")', block)
        self.assertIn("customFieldDefinitions().some(", block)

    def test_a_custom_sort_is_desktop_only(self):
        start = self.source.index("function normalizeLibraryDetailSort")
        block = self.source[start : start + 1600]
        self.assertIn("if (!compact && typeof raw === \"string\"", block)

    def test_empty_sorts_last_in_both_directions(self):
        start = self.source.index("function compareCustomFieldValue")
        block = self.source[start : start + 1400]
        self.assertIn("if (!leftHas && !rightHas) return 0;", block)
        self.assertIn("if (!leftHas) return 1;", block)
        self.assertIn("if (!rightHas) return -1;", block)
        # The nulls are decided before the direction is applied, or "descending"
        # would put the blanks first.
        self.assertLess(block.index("if (!leftHas) return 1;"), block.index('direction === "desc"'))

    def test_the_comparator_is_reached_from_the_sorter(self):
        start = self.source.index("function sortLibraryListItems")
        block = self.source[start : start + 1600]
        self.assertIn('state.key.startsWith("custom:")', block)


class ExportClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _source()

    def test_the_row_builder_emits_a_cell_per_field(self):
        start = self.source.index("function libraryExportRow")
        block = self.source[start : start + 1600]
        self.assertIn("...customExportCells(movie)", block)

    def test_a_cell_exports_the_displayed_value_not_the_stored_key(self):
        start = self.source.index("function customValueDisplay")
        block = self.source[start : start + 1200]
        self.assertIn('tNext("common.yes", "Yes")', block)
        self.assertIn("option.label || option.key", block)

    def test_a_removed_option_still_exports_its_stored_value(self):
        start = self.source.index("function customValueDisplay")
        block = self.source[start : start + 1200]
        self.assertIn("return option ? (option.label || option.key) : String(entry.value);", block)

    def test_column_labels_are_the_owners_names(self):
        start = self.source.index("getExportColumnLabels: () => ({")
        block = self.source[start : start + 1400]
        self.assertIn("field.name || field.key", block)
        self.assertNotIn("tNext(field.name", block)


if __name__ == "__main__":
    unittest.main()

"""Filtering, sorting and exporting on instance-defined fields.

The claim that carries the most weight is the one about an **archived field
inside a saved filter**. Saved smart filters live only in each browser's
localStorage, so the server can never repair them, and `normalizeAdvancedSearch`
rebuilds its object on every read: a clause that gets dropped there does not
error, it becomes "any", and the user is shown their whole library as though all
of it matched. Archiving a field must therefore not drop the clause — the field
loses its input row, and keeps filtering.

The export half is a second cross-platform contract. `DEFAULT_EXPORT_COLUMN_KEYS`
must not move: a custom column exists on one instance and not another, so a
default selection that included one could never produce the same file twice.
"""

import os
import shutil
import subprocess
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


# A fixed-width window after the function's name is a proxy for "inside this
# function", and it silently stops being one as soon as the function grows: the
# assertion then fails for a reason that has nothing to do with what it claims.
# Adding the score filter to the same panel pushed three of these windows past
# the function they meant. Brace matching reads the real one, so it cannot go
# stale.
def _function_source(source: str, name: str) -> str:
    start = source.index("function %s(" % name)
    depth = 0
    for position in range(source.index("{", start), len(source)):
        char = source[position]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
    raise AssertionError("unbalanced braces reading %s" % name)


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


class FilterSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _source()

    def test_the_schema_carries_a_custom_object(self):
        block = _function_source(self.source, "advancedSearchDefaults")
        self.assertIn("custom: {}", block)

    def test_a_stored_constraint_is_kept_rather_than_validated_against_data(self):
        # The whole point: an archived field keeps filtering. Dropping the clause
        # would make the filter mean "any" and show everything.
        start = self.source.index("function normalizeCustomFilters")
        block = self.source[start : start + 1400]
        self.assertIn("CUSTOM_FILTER_OPS.includes(source.op)", block)
        self.assertNotIn("customFieldDefinitions()", block)

    def test_a_malformed_field_key_is_dropped_from_a_stored_filter(self):
        start = self.source.index("function normalizeCustomFilters")
        block = self.source[start : start + 1400]
        self.assertIn("/^[a-z][a-z0-9_]{0,47}$/.test(String(key))", block)

    def test_each_constrained_field_counts_towards_the_badge(self):
        block = _function_source(self.source, "advancedSearchActiveCount")
        self.assertIn("Object.keys(normalized.custom || {}).length", block)

    def test_the_controls_are_read_back_by_scanning_the_dom(self):
        # The rows are generated from the definitions, so a literal list of ids
        # like every other filter has cannot work here.
        start = self.source.index("function readCustomFilterControls")
        block = self.source[start : start + 900]
        self.assertIn('querySelectorAll("[data-custom-filter-op]")', block)


class MatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = _source()

    def test_every_operator_is_handled(self):
        start = self.source.index("function customValueMatches")
        block = self.source[start : start + 2000]
        for op in ("set", "unset", "contains", "gte", "lte"):
            with self.subTest(op=op):
                self.assertIn(f'"{op}"', block)

    def test_a_missing_value_fails_every_operator_except_unset(self):
        start = self.source.index("function customValueMatches")
        block = self.source[start : start + 2000]
        self.assertIn('if (op === "unset") return entry === undefined;', block)
        self.assertIn("if (entry === undefined) return false;", block)

    def test_numbers_compare_numerically(self):
        start = self.source.index("function customValueMatches")
        block = self.source[start : start + 2000]
        self.assertIn('if (entry.type === "number")', block)

@unittest.skipUnless(shutil.which("node"), "node is unavailable")
class LibraryCustomFilterBehaviorTests(unittest.TestCase):
    def run_js(self, body):
        source = _source()
        names = (
            "advancedSearchDefaults", "normalizeCustomFilters", "normalizeAdvancedSearch",
            "normalizeScoreBound", "scoreBoundNumber", "normalizeVoteFloor", "voteFloorNumber",
            "normalizeTagSelection", "customFieldDefinitions", "customFilterFieldKeys",
            "customValueMap", "customValueMatches", "entityMatchesCustomFilters",
            "customFilterOperatorsFor", "customFilterValueInputHtml", "renderCustomFilterControls",
            "movieMatchesAdvancedSearch", "movieMatchesTagFilter", "movieYearNumber",
            "movieScoreNumber", "movieVoteCount", "movieMatchesLibraryFilters",
            "movieMatchesGroup", "movieMatchesSearch", "movieMatchesGenre", "movieGenreValues",
            "movieMatchesLocation", "movieMatchesType", "movieMediaType", "movieMatchesBehaviorExclusions",
            "movieMatchesFormat", "normalizedMovieFormat",
            "entityLocationId", "containerOwnSearchText", "containerMatchesSearch", "containerMatchesGroup",
            "containerMatchesFormat", "containerMatchesType", "containerMatchesAdvancedItemType",
            "containerMatchesAdvancedArtwork", "advancedSearchNeedsMemberMovie",
            "containerMatchesAdvancedSearch", "containerMatchesOwnCustomSearch",
            "containerPosterValue", "containerBackdropValue", "containerIsCollection",
            "containerMembershipRows", "containerMemberIndex", "containerMemberMovies", "containerIsNestedChild",
            "libraryDisplayItems", "visibleContainerItems", "editionVaultItems", "isEditionVault", "visibleSeriesItems", "seriesMatchesSearch", "itemMovieRows",
        )
        functions = "\n".join(_function_source(source, name) for name in names)
        fixtures = r"""
const assert = require("node:assert/strict");
const CUSTOM_FILTER_OPS = ["is", "contains", "gte", "lte", "set", "unset"];
const state = {customFields: [
  {key:"copies", name:"Copies", fieldType:"number", appliesTo:["container"], syncToApps:false},
  {key:"shared", name:"Shared", fieldType:"boolean", appliesTo:["movie","container"]},
  {key:"film_note", name:"Film note", fieldType:"text"},
  {key:"retired", name:"Retired", fieldType:"text", appliesTo:["container"], archivedAt:"2026-01-01"}
]};
const normalizeOriginLanguageValue = value => value || "any";
const sortLibraryItems = rows => rows;
const movieGenreSearchText = () => "";
const normalizedMovieFormatValue = value => value;
const locationSubtreeIds = location => new Set([location]);
const escapeHtml = value => String(value);
const tNext = (key, fallback) => fallback;
let query = "", grouping = true, merge = true;
const activeSearchQuery = () => query;
const containerGroupingEnabled = () => grouping;
const mergeEditionsAsTitleEnabled = () => merge;
const effectiveCollectionGroupFilter = () => "";
const seriesMemberMovies = id => movies.filter(movie => movie.series_id === id);
let hideWatched = false, hideWatchlist = false;
let collectionItemFilter = "all", collectionTypeFilter = "all", collectionGenreFilter = "", collectionLocationFilter = "";
let collectionFormatFilters = new Set();
let containerMemberIndexCache = null;
const value = (key, type, value) => ({key, type, value});
const box = (id, container_type, custom_values, extra) => ({id, title:id, container_type, custom_values, ...extra});
const link = (container_id, movie_id) => ({container_id, movie_id});
const lookup = (custom, extra) => libraryDisplayItems(normalizeAdvancedSearch({custom, ...extra}));
const ids = rows => rows.map(row => row.container?.id || row.movie?.id || row.series?.id).sort();
const movieRows = rows => [...new Set(rows.flatMap(itemMovieRows).map(row => row.id))].sort();
let movies = [], containers = [], containerMembership = [], seriesList = [];
"""
        result = subprocess.run(
            [shutil.which("node"), "-"], input=functions + fixtures + body,
            encoding="utf-8", capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_container_only_values_include_empty_and_nested_results_but_not_their_movies(self):
        self.run_js(r"""
movies = [{id:"unrelated", title:"Unrelated"}];
containers = [
  box("parent", "collection", [value("copies", "number", 100)]),
  box("nested", "box_set", [value("copies", "number", 12)]),
  box("empty", "collection", [value("copies", "number", 2)]),
  box("unset", "vault", []),
  box("not_readable", "vault", undefined)
];
containerMembership = [link("nested","unrelated"), {container_id:"parent", child_container_id:"nested"}];
const custom = {copies:{op:"lte", value:"12"}};
assert.deepEqual(ids(lookup(custom)), ["empty","nested"]);
assert.deepEqual(movieRows(lookup(custom)), []);
assert.deepEqual(ids(lookup(custom, {itemType:"box_set"})), ["nested"]);
assert.deepEqual(ids(lookup(custom, {itemType:"movie"})), []);
assert.deepEqual(ids(lookup({copies:{op:"unset"}})), ["unset"]);
assert.deepEqual(ids(lookup({no_such_key:{op:"unset"}})), []);
assert.deepEqual(ids(lookup({retired:{op:"unset"}})), ["empty","nested","parent","unset"]);
merge = false;
grouping = false;
assert.deepEqual(ids(lookup(custom)), ["empty","nested"]);
""")

    def test_shared_field_evaluates_each_target_and_keeps_direct_matches_after_grouping(self):
        self.run_js(r"""
movies = [
  {id:"series_disc", title:"Series disc", series_id:"show", custom_values:[value("shared","boolean",false)]},
  {id:"loose", title:"Loose", custom_values:[value("shared","boolean",false)]},
  {id:"unrelated", title:"Unrelated", custom_values:[value("shared","boolean",true)]},
  {id:"unset_movie", title:"Unset movie"}
];
seriesList = [{id:"show",title:"Show"}];
containers = [
  box("matched", "box_set", [value("shared","boolean",false)]),
  box("empty", "vault", [value("shared","boolean",false)]),
  box("unmatched", "box_set", [value("shared","boolean",true)]),
  box("unset_vault", "vault", [])
];
containerMembership = [link("matched","series_disc"), link("matched","unrelated"), link("unmatched","loose")];
const custom = {shared:{op:"is", value:"false"}};
const found = lookup(custom);
assert.deepEqual(ids(found), ["empty","loose","matched","show"]);
assert.deepEqual(found.find(row => row.container?.id === "matched").visibleMovies, []);
assert.deepEqual(movieRows(found), ["loose","series_disc"]);
assert.deepEqual(ids(lookup(custom, {itemType:"container"})), ["empty","matched"]);
assert.deepEqual(ids(lookup(custom, {itemType:"movie"})), ["loose","show"]);
assert.deepEqual(ids(lookup({shared:{op:"unset"}})), ["unset_movie","unset_vault"]);
query = "matched";
assert.deepEqual(ids(lookup(custom)), ["matched"]);
assert.deepEqual(movieRows(lookup(custom)), []);
""")

    def test_movie_only_grouping_and_and_constraints_do_not_cross_records(self):
        self.run_js(r"""
movies = [
  {id:"text", title:"A film", year:1990, format:"Blu-ray", custom_values:[value("film_note","text","Ripped"),value("shared","boolean",true)]},
  {id:"later", title:"A newer film", year:2020, format:"DVD", custom_values:[value("shared","boolean",false)]}
];
containers = [
  box("group", "box_set", [value("copies","number",2),value("shared","boolean",true)]),
  box("wrong_field", "vault", [value("shared","boolean",false)])
];
containerMembership = [link("group","text"),link("group","later")];
const film = {film_note:{op:"contains",value:"rip"}};
assert.deepEqual(ids(lookup(film)), ["group"]);
assert.deepEqual(movieRows(lookup(film)), ["text"]);
grouping = false;
assert.deepEqual(ids(lookup(film)), ["text"]);
grouping = true;
assert.deepEqual(ids(lookup({...film, shared:{op:"is",value:"false"}})), []);
const own = {copies:{op:"set"}};
assert.deepEqual(ids(lookup({...own, ...film})), []);
assert.deepEqual(ids(lookup({...own, shared:{op:"is",value:"false"}})), []);
assert.deepEqual(ids(lookup(own, {yearFrom:"2000"})), ["group"]);
assert.deepEqual(movieRows(lookup(own, {yearFrom:"2000"})), []);
collectionFormatFilters = new Set(["Blu-ray"]);
assert.deepEqual(ids(lookup(own, {yearFrom:"2000"})), []);
assert.deepEqual(ids(lookup(own, {yearTo:"2000"})), ["group"]);
query = "newer";
assert.deepEqual(ids(lookup(own)), []);
query = "group";
assert.deepEqual(ids(lookup(own)), ["group"]);
""")

    def test_panel_shows_each_live_field_once_with_its_applicable_targets(self):
        self.run_js(r"""
const node = {innerHTML:""};
const document = {getElementById:id => id === "advancedCustomFilters" ? node : null};
const advancedSearch = {custom:{copies:{op:"gte",value:12}}};
renderCustomFilterControls();
assert.match(node.innerHTML, /Copies \(Containers\)/);
assert.match(node.innerHTML, /Shared \(Movies \/ Containers\)/);
assert.equal((node.innerHTML.match(/data-custom-filter-op="shared"/g) || []).length, 1);
assert.match(node.innerHTML, /data-custom-filter-op="film_note"/);
assert.match(node.innerHTML, /<option value="gte" selected>/);
assert.match(node.innerHTML, /type="number" step="any" data-custom-filter-value="copies" value="12"/);
assert.doesNotMatch(node.innerHTML, /Retired/);
""")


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

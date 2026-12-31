"""Column rules for the My Movies and iCollect exports, and the shared reading
rules they declare.

Each rule is stated in App-Guidance `collection-import-normalization.md` (10 and
11) and implemented once, in the shared import base; the plugins only declare
that it applies. The rows below use the column names and values those sections
record from real exports.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins._collection_import_base import (
    CollectionImportPlugin,
    parse_release_date,
    parse_runtime,
    repair_short_row,
    resolve_format_list,
)
from app.backend.next_plugins.import_bluray_com.plugin import SOURCE as BLURAY_SOURCE
from app.backend.next_plugins.import_clz_movies.plugin import SOURCE as CLZ_SOURCE
from app.backend.next_plugins.import_icollect.plugin import SOURCE as ICOLLECT_SOURCE
from app.backend.next_plugins.import_mymovies_dk.plugin import SOURCE as MYMOVIES_SOURCE


MYMOVIES_HEADER = (
    "Collection Number,Title,Original Title,Production Year,Collection Item Type,Media Type,Type,"
    "Disc Type,Barcode,Running Time,IMDB Id,Discs,Audio Tracks,Subtitles,Cover Type,Release Date,"
    "Watched,Personal Rating,Notes"
)
# As the app writes it: `Audio Tracks` and `Subtitles` are one field, so the row
# is one value short of its own header.
MYMOVIES_ROW = (
    '12,100 Feet,100 Feet,2008,Disc Title,Movie,Feature,Blu-ray,5060052416339,1:49,tt0899128,1,'
    '"English DTS-HD",Keep Case,2009-10-27,Yes,8,A note'
)

ICOLLECT_HEADER = (
    "Item ID,Title,Movie Release Year,Release Date,Format,Barcode,Runtime,Discs,Synopsis,Actors,"
    "Directors,Packaging,Date Added, Collection/Wishlist,Notes,Personal Rating"
)


def write(directory: str, name: str, *lines: str) -> Path:
    path = Path(directory) / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load(source: dict, path: Path) -> tuple[CollectionImportPlugin, list[dict]]:
    plugin = CollectionImportPlugin(source)
    items, _warnings, _files, _columns = plugin.load_items(path)
    return plugin, items


class SharedReadingRuleTests(unittest.TestCase):
    def test_runtime_with_a_colon_is_hours_and_minutes(self):
        self.assertEqual(parse_runtime("1:49"), 109)
        self.assertEqual(parse_runtime("2:05:30"), 125)
        self.assertEqual(parse_runtime("0:45"), 45)

    def test_runtime_without_a_colon_is_minutes(self):
        self.assertEqual(parse_runtime("109"), 109)
        self.assertEqual(parse_runtime("109 min"), 109)
        self.assertIsNone(parse_runtime(""))

    def test_slash_date_is_day_first_unless_the_source_says_otherwise(self):
        self.assertEqual(parse_release_date("7/10/2018"), "2018-10-07")
        self.assertEqual(parse_release_date("7/10/2018", slash_month_first=True), "2018-07-10")
        self.assertEqual(parse_release_date("2018-07-10", slash_month_first=True), "2018-07-10")
        # Month 13 is not a date in either reading; nothing is invented.
        self.assertEqual(parse_release_date("13/40/2018", slash_month_first=True), "")

    def test_format_list_ignores_digital_copies(self):
        self.assertEqual(resolve_format_list("Blu-ray, Digital Copy, 4K Ultra HD"), "4K UHD + Blu-ray")
        self.assertEqual(resolve_format_list("4K Ultra HD, Movies Anywhere"), "4K UHD")
        self.assertEqual(resolve_format_list("DVD, Blu-ray, iTunes"), "Blu-ray + DVD")
        self.assertEqual(resolve_format_list("Blu-ray 3D, Blu-ray, DVD"), "Blu-ray 3D")
        self.assertEqual(resolve_format_list("HD DVD, Blu-ray"), "Blu-ray")
        self.assertEqual(resolve_format_list("VHS, Digital Copy"), "VHS")
        self.assertEqual(resolve_format_list("DVD"), "DVD")
        self.assertEqual(resolve_format_list("Digital Copy, Fandango at Home, Google Play"), "")
        self.assertEqual(resolve_format_list(""), "")

    def test_short_row_gets_its_subtitles_field_back(self):
        header = ["Title", "Audio Tracks", "Subtitles", "Cover Type", "Release Date"]
        self.assertEqual(
            repair_short_row(header, ["Alien", "English", "Keep Case", "2009-10-27"]),
            ["Alien", "English", "", "Keep Case", "2009-10-27"],
        )
        # A complete row, and a row short for any other reason, are left alone.
        complete = ["Alien", "English", "Dutch", "Keep Case", "2009-10-27"]
        self.assertEqual(repair_short_row(header, complete), complete)
        self.assertEqual(repair_short_row(["Title", "Year", "Format"], ["Alien", "1979"]), ["Alien", "1979"])


class MyMoviesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        path = write(self.directory.name, "Collection.csv", MYMOVIES_HEADER, MYMOVIES_ROW)
        self.plugin, self.items = load(MYMOVIES_SOURCE, path)
        self.item = self.items[0]

    def test_the_film_year_is_the_production_year(self):
        self.assertEqual(self.item["year"], "2008")

    def test_the_release_date_is_the_discs_and_lines_up_after_the_repair(self):
        self.assertEqual(self.item["editionReleaseDate"], "2009-10-27")
        self.assertNotIn("releaseDate", self.item)

    def test_format_comes_from_disc_type_only(self):
        self.assertEqual(self.item["format"], "Blu-ray")
        # With no Disc Type, neither `Media Type` ("Movie") nor `Type` may stand in.
        path = write(
            self.directory.name,
            "NoDiscType.csv",
            "Title,Production Year,Media Type,Type",
            "Alien,1979,Movie,Feature",
        )
        _plugin, items = load(MYMOVIES_SOURCE, path)
        self.assertNotIn("format", items[0])
        self.assertEqual(items[0]["formatSource"], "none")

    def test_runtime_is_read_as_hours_and_minutes(self):
        self.assertEqual(self.item["runtimeMinutes"], 109)

    def test_identifiers_and_discs(self):
        self.assertEqual(self.item["barcode"], "5060052416339")
        self.assertEqual(self.item["imdbId"], "tt0899128")
        self.assertEqual(self.item["discCount"], 1)
        self.assertEqual(self.item["externalId"], "12")

    def test_personal_columns_are_not_imported(self):
        self.assertNotIn("rating", self.item)
        self.assertNotIn("personal", self.item)

    def test_the_export_is_recognised_by_its_columns(self):
        inspection = self.plugin.inspect_source({"sourcePath": str(Path(self.directory.name) / "Collection.csv")})
        self.assertEqual(inspection["recognition"]["label"], "strong")


class ICollectTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = write(
            self.directory.name,
            "icollect.csv",
            ICOLLECT_HEADER,
            '101,A Quiet Place,2018,2018-07-10,"Blu-ray, Digital Copy, 4K Ultra HD",883929626137,90,2,'
            "Silence.,Emily Blunt,John Krasinski,Standard,2020-01-02,Collection,note,5",
            '102,Jurassic World,2015,10/20/2015,"Blu-ray, Digital Copy",8.83929E+11,124,2,'
            "Dinosaurs.,Chris Pratt,Colin Trevorrow,Box Set,2020-01-03,Collection,,",
            '103,Dune,,3/1/2022,"Digital Copy, Movies Anywhere",883929717446,155,1,'
            "Sand.,Timothee Chalamet,Denis Villeneuve,Standard,2020-01-04,Collection,,",
            '104,Oppenheimer,2023,2023-11-21,4K Ultra HD,191329247792,180,3,'
            "Bomb.,Cillian Murphy,Christopher Nolan,Standard,2020-01-05,Wishlist,,",
        )
        self.plugin, self.items = load(ICOLLECT_SOURCE, self.path)
        self.by_title = {item["title"]: item for item in self.items}

    def test_wishlist_rows_are_counted_and_not_imported(self):
        self.assertNotIn("Oppenheimer", self.by_title)
        self.assertEqual(len(self.items), 3)
        inspection = self.plugin.inspect_source({"sourcePath": str(self.path)})
        self.assertEqual(inspection["sourceCounts"]["wishlist"], 1)
        self.assertEqual(inspection["sourceCounts"]["movies"], 3)

    def test_format_list_becomes_one_format(self):
        self.assertEqual(self.by_title["A Quiet Place"]["format"], "4K UHD + Blu-ray")
        self.assertEqual(self.by_title["Jurassic World"]["format"], "Blu-ray")

    def test_a_digital_only_row_has_no_format_and_is_reported(self):
        self.assertNotIn("format", self.by_title["Dune"])
        inspection = self.plugin.inspect_source({"sourcePath": str(self.path)})
        self.assertEqual(inspection["sourceCounts"]["formatFromDefault"], 1)

    def test_the_disc_date_is_never_the_film_year(self):
        quiet = self.by_title["A Quiet Place"]
        self.assertEqual(quiet["year"], "2018")
        self.assertEqual(quiet["editionReleaseDate"], "2018-07-10")
        # No year column value: no year, never the disc's.
        dune = self.by_title["Dune"]
        self.assertNotIn("year", dune)
        self.assertEqual(dune["editionReleaseDate"], "2022-03-01")

    def test_a_slash_date_is_month_first(self):
        self.assertEqual(self.by_title["Jurassic World"]["editionReleaseDate"], "2015-10-20")

    def test_a_spreadsheet_damaged_barcode_is_dropped_not_repaired(self):
        world = self.by_title["Jurassic World"]
        self.assertNotIn("barcode", world)
        self.assertNotIn("productIdentifiers", world)
        self.assertEqual(world["barcodeDropped"], "spreadsheet_damaged")
        inspection = self.plugin.inspect_source({"sourcePath": str(self.path)})
        self.assertEqual(inspection["sourceCounts"]["barcodesDropped"], 1)

    def test_a_twelve_digit_barcode_is_a_upc(self):
        self.assertEqual(
            self.by_title["A Quiet Place"]["productIdentifiers"],
            [{"type": "upc", "value": "883929626137"}],
        )

    def test_packaging_is_not_box_set_evidence(self):
        self.assertNotIn("isBoxSet", self.by_title["Jurassic World"])

    def test_personal_columns_are_not_imported(self):
        self.assertNotIn("rating", self.by_title["A Quiet Place"])

    def test_text_fields(self):
        quiet = self.by_title["A Quiet Place"]
        self.assertEqual(quiet["overview"], "Silence.")
        self.assertEqual(quiet["actor"], "Emily Blunt")
        self.assertEqual(quiet["director"], "John Krasinski")
        self.assertEqual(quiet["runtimeMinutes"], 90)
        self.assertEqual(quiet["externalId"], "101")

    def test_the_header_with_a_leading_space_is_a_normal_column(self):
        _items, _warnings, _files, columns = self.plugin.load_items(self.path)
        self.assertIn("Collection/Wishlist", columns)


class RecognitionTests(unittest.TestCase):
    """Each export is recognised as itself, and as nothing else."""

    FILES = {
        "import_mymovies_dk": (MYMOVIES_HEADER, MYMOVIES_ROW),
        "import_icollect": (
            ICOLLECT_HEADER,
            "101,A Quiet Place,2018,2018-07-10,Blu-ray,883929626137,90,2,S,A,D,Standard,2020-01-02,Collection,,",
        ),
        "import_bluray_com": (
            "Title,Studio,Country code,UPC,EAN,Release date,Casing,Blu-ray discs,DVD discs,Date added,Watched",
            "Basic Instinct 4K,Studio Canal,FR,,5053083230142,March 1 2023,Standard Blu-ray case,1,0,November 26 2025,0",
        ),
        "import_clz_movies": (
            "CLZ ID,Title,Release Year,Format,Barcode,Nr Discs,IMDb Number,Collection Status,Storage Device,Cover URL",
            "55,Alien,1979,Blu-ray,5039036054560,1,tt0078748,In Collection,Shelf,https://example.test/a.jpg",
        ),
    }
    SOURCES = {
        "import_mymovies_dk": MYMOVIES_SOURCE,
        "import_icollect": ICOLLECT_SOURCE,
        "import_bluray_com": BLURAY_SOURCE,
        "import_clz_movies": CLZ_SOURCE,
    }

    def test_every_export_scores_highest_for_its_own_plugin(self):
        with tempfile.TemporaryDirectory() as directory:
            for owner, lines in self.FILES.items():
                path = write(directory, f"{owner}-export.csv", *lines)
                scores = {
                    plugin_id: CollectionImportPlugin(source).inspect_source({"sourcePath": str(path)})["recognition"]["score"]
                    for plugin_id, source in self.SOURCES.items()
                }
                best = max(scores, key=scores.get)
                self.assertEqual(best, owner, scores)
                self.assertEqual(
                    sum(1 for value in scores.values() if value == scores[owner]), 1, scores
                )


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import unittest
from pathlib import Path


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins._collection_import_base import CollectionImportPlugin
from app.backend.next_plugins.import_clz_movies.plugin import SOURCE as CLZ_SOURCE


class ClzXmlImportTests(unittest.TestCase):
    def setUp(self):
        self.plugin = CollectionImportPlugin(CLZ_SOURCE)

    def read_movie(self, xml: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_file = Path(temp_dir) / "clz_movies.xml"
            source_file.write_text(xml, encoding="utf-8")
            rows = self.plugin.read_xml(source_file)
            self.assertEqual(len(rows), 1)
            return rows[0], self.plugin.normalize_row(rows[0], source_file, 1)

    def test_nested_clz_display_names_match_flat_csv_fields(self):
        row, movie = self.read_movie(
            """<?xml version="1.0" encoding="UTF-8"?>
<movieinfo>
  <movies>
    <movie>
      <title>The Shawshank Redemption</title>
      <releasedate>
        <year>
          <displayname>1994</displayname>
        </year>
      </releasedate>
      <format>
        <displayname>Blu-ray</displayname>
      </format>
      <edition>
        <displayname>Collector's Edition</displayname>
      </edition>
      <imdburl>https://www.imdb.com/title/tt0111161/?ref_=ref_ext_clz</imdburl>
      <barcode>5050582805967</barcode>
    </movie>
  </movies>
</movieinfo>
"""
        )

        self.assertEqual(row["title"], "The Shawshank Redemption")
        self.assertEqual(row["barcode"], "5050582805967")
        self.assertEqual(movie["title"], "The Shawshank Redemption")
        self.assertEqual(movie["year"], "1994")
        self.assertEqual(movie["format"], "Blu-ray")
        self.assertEqual(movie["edition"], "Collector's Edition")
        self.assertEqual(movie["imdbId"], "tt0111161")
        self.assertEqual(movie["barcode"], "5050582805967")

    def test_single_format_inside_formats_wrapper_is_unwrapped(self):
        _row, movie = self.read_movie(
            """<?xml version="1.0" encoding="UTF-8"?>
<movieinfo>
  <movies>
    <movie>
      <title>Dune</title>
      <formats>
        <format>
          <displayname>4K UHD</displayname>
        </format>
      </formats>
    </movie>
  </movies>
</movieinfo>
"""
        )

        self.assertEqual(movie["format"], "4K UHD")

    def test_single_text_bearing_descendant_is_used_without_display_name(self):
        _row, movie = self.read_movie(
            """<?xml version="1.0" encoding="UTF-8"?>
<movieinfo>
  <movies>
    <movie>
      <title>Back to the Future</title>
      <releasedate>
        <year>1985</year>
      </releasedate>
    </movie>
  </movies>
</movieinfo>
"""
        )

        self.assertEqual(movie["year"], "1985")

    def test_multi_valued_nested_structures_are_not_flattened(self):
        row, movie = self.read_movie(
            """<?xml version="1.0" encoding="UTF-8"?>
<movieinfo>
  <movies>
    <movie>
      <title>Dune</title>
      <formats>
        <format><displayname>4K UHD</displayname></format>
        <format><id>bluray</id></format>
      </formats>
      <languages>
        <language><displayname>English</displayname></language>
        <language><displayname>French</displayname></language>
      </languages>
    </movie>
  </movies>
</movieinfo>
"""
        )

        self.assertNotIn("formats", row)
        self.assertNotIn("format", row)
        self.assertNotIn("languages", row)
        self.assertNotIn("language", row)
        self.assertNotIn("format", movie)
        self.assertNotIn("language", movie)

    def test_no_space_disc_count_tag_matches_multi_word_alias(self):
        # CLZ Movies' own XML element is <nrdiscs>, with no separator -- an XML
        # tag can never contain a space. Every alias for discCount in
        # COMMON_ALIASES has one ("Nr Discs", "Disc Count", ...), so this can
        # only pass if the matcher collapses both sides before comparing, not
        # just case-folds them.
        _row, movie = self.read_movie(
            """<?xml version="1.0" encoding="UTF-8"?>
<movieinfo>
  <movies>
    <movie>
      <title>The Shawshank Redemption</title>
      <nrdiscs>2</nrdiscs>
    </movie>
  </movies>
</movieinfo>
"""
        )

        self.assertEqual(movie["discCount"], 2)

    def test_named_box_sets_and_collections_are_counted(self):
        # CLZ lists every film of a box set as its own row that names the set
        # (helmerzNL/DiscVault#1048). No row is a box set itself, so `boxSets`
        # is zero while the import does create the set.
        movie = """
    <movie>
      <id>{id}</id>
      <title>{title}</title>
      <boxset><displayname>{box}</displayname><sortname>{box}</sortname></boxset>
      <collection><displayname>{collection}</displayname></collection>
      <format><displayname>DVD</displayname></format>
    </movie>"""
        rows = "".join(
            movie.format(id=number, title=title, box=box, collection=collection)
            for number, (title, box, collection) in enumerate(
                (
                    ("Alien", "Alien Quadrilogy", "Science fiction"),
                    ("Aliens", "Alien Quadrilogy", "Science fiction"),
                    ("Heat", "Michael Mann Collection", "Crime"),
                ),
                start=1,
            )
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source_file = Path(temp_dir) / "clz_movies.xml"
            source_file.write_text(
                f'<?xml version="1.0" encoding="UTF-8"?><movieinfo><movielist>{rows}</movielist></movieinfo>',
                encoding="utf-8",
            )
            for counts in (
                self.plugin.inspect_source({"sourcePath": str(source_file)})["sourceCounts"],
                self.plugin.import_source({"sourcePath": str(source_file)})["counts"],
            ):
                self.assertEqual(counts["movies"], 3)
                self.assertEqual(counts["boxSets"], 0)
                self.assertEqual(counts["namedBoxSets"], 2)
                self.assertEqual(counts["collections"], 2)

    def import_xml(self, movies: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_file = Path(temp_dir) / "clz_movies.xml"
            source_file.write_text(
                f'<?xml version="1.0" encoding="UTF-8"?><movieinfo><movielist>{movies}</movielist></movieinfo>',
                encoding="utf-8",
            )
            return self.plugin.import_source({"sourcePath": str(source_file)})

    def test_rows_with_their_own_id_or_edition_are_not_duplicates(self):
        # Two seasons without a barcode: same title, year and format. They were
        # dropped as one row (helmerzNL/DiscVault#1048).
        season = (
            "<movie><id>{id}</id><title>Friends</title><format><displayname>DVD</displayname></format>"
            "<releasedate><year>1994</year></releasedate></movie>"
        )
        result = self.import_xml(season.format(id=3) + season.format(id=4) + season.format(id=4))

        self.assertEqual([item["externalId"] for item in result["items"]], ["3", "4"])
        self.assertEqual(result["counts"]["duplicateRows"], 1)
        self.assertEqual(
            result["rowReport"],
            [{"reason": "duplicate", "file": "clz_movies.xml", "row": 3, "title": "Friends", "sameAsRow": 2}],
        )

    def test_without_an_id_the_edition_tells_rows_apart(self):
        season = (
            "<movie><title>Friends</title><format><displayname>DVD</displayname></format>"
            "<edition><displayname>{edition}</displayname></edition></movie>"
        )
        result = self.import_xml(
            season.format(edition="Season 1") + season.format(edition="Season 2") + season.format(edition="Season 2")
        )

        self.assertEqual([item["edition"] for item in result["items"]], ["Season 1", "Season 2"])
        self.assertEqual(result["counts"]["duplicateRows"], 1)

    def test_a_barcode_the_films_of_one_box_set_share_moves_to_the_set(self):
        film = (
            "<movie><id>{id}</id><title>{title}</title><upc>786936292305</upc>"
            "<boxset><displayname>Alien Quadrilogy</displayname></boxset></movie>"
        )
        result = self.import_xml(film.format(id=1, title="Alien") + film.format(id=2, title="Aliens"))

        self.assertEqual(len(result["items"]), 2)
        for item in result["items"]:
            self.assertNotIn("barcode", item)
            self.assertNotIn("productIdentifiers", item)
            self.assertEqual(item["boxSetBarcode"], "786936292305")
        self.assertEqual(result["counts"]["barcodesMovedToBoxSet"], 2)
        self.assertEqual(result["rowReport"], [])

    def test_a_barcode_shared_without_a_box_set_stays_on_the_first_row(self):
        film = "<movie><id>{id}</id><title>{title}</title><upc>786936292305</upc></movie>"
        result = self.import_xml(film.format(id=1, title="Heat") + film.format(id=2, title="Ronin"))

        self.assertEqual([item.get("barcode") for item in result["items"]], ["786936292305", None])
        self.assertEqual(result["counts"]["barcodesSharedLeftOut"], 1)
        self.assertEqual(
            result["rowReport"],
            [{"reason": "shared_barcode", "file": "clz_movies.xml", "row": 2, "title": "Ronin", "sameAsRow": 1}],
        )

    def test_a_second_box_set_row_does_not_keep_the_shared_barcode_on_its_container(self):
        box = "<movie><id>{id}</id><title>{title} 2 Film Collection</title><upc>786936292305</upc></movie>"
        result = self.import_xml(box.format(id=1, title="Heat") + box.format(id=2, title="Ronin"))

        first, second = result["items"]
        self.assertEqual((first.get("itemType"), second.get("itemType")), ("box_set", "box_set"))
        self.assertEqual(first["containers"][0].get("barcode"), "786936292305")
        self.assertIsNone(second["containers"][0].get("barcode"))
        self.assertIsNone(second["boxSetProposal"].get("barcode"))


if __name__ == "__main__":
    unittest.main()

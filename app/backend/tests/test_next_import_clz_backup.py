"""A CLZ Movies backup is read whole, and what it says about a copy is kept.

App-Guidance `projects/discvault/specs/collection-import-normalization.md`
section 16. The backup is the app's own record of a collection, not a table:
a list is an element holding several entries, a date is an element with a year,
a month and a day, and the owner's own fields sit under `udfs`. Read as a table
it lost every list, the purchase, the wishlist and every field of the owner's.

The reading is tested on an invented backup. The writing runs against a real
database and is skipped without ``DATABASE_URL``, like the other
``*_postgres`` suites: the fill-only rule lives in what is already stored.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins import _collection_import_base as base
from app.backend.next_plugins._collection_import_base import CollectionImportPlugin
from app.backend.next_plugins.import_clz_movies.plugin import SOURCE as CLZ

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None
    dict_row = None

try:
    import next_app as na
    import next_worker as worker
    import next_import_copy_data as copy_data
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name not in {"next_app", "next_worker", "next_import_copy_data", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        from app.backend import next_app as na
        from app.backend import next_worker as worker
        from app.backend import next_import_copy_data as copy_data
    except ModuleNotFoundError:  # minimal environments
        na = worker = copy_data = None

DATABASE_URL = os.environ.get("DATABASE_URL")
READY = bool(DATABASE_URL and psycopg is not None and na is not None)


def movie_xml(**parts: str) -> str:
    return "<movie>" + "".join(parts.values()) + "</movie>"


def named(tag: str, *names: str) -> str:
    inner = tag[:-1]
    return f"<{tag}>" + "".join(f"<{inner}><displayname>{name}</displayname></{inner}>" for name in names) + f"</{tag}>"


def clz_date(tag: str, year: str, month: str = "", day: str = "") -> str:
    body = f"<year><displayname>{year}</displayname></year>"
    body += f"<month>{month}</month>" if month else ""
    body += f"<day>{day}</day>" if day else ""
    return f"<{tag}>{body}</{tag}>"


FIELDS = (
    '<udfdefinitions>'
    '<udfdefinition uuid="u-bool" storage="boolean" control="boolean" name="Specs verified"/>'
    '<udfdefinition uuid="u-pick" storage="singlevalue" control="combobox" name="Resolution"/>'
    '<udfdefinition uuid="u-many" storage="multivalue" control="checklist" name="Immersive Sound"/>'
    '<udfdefinition uuid="u-cost" storage="decimal" control="currency" name="Shipping costs"/>'
    '</udfdefinitions>'
)

OWNED = movie_xml(
    ids="<hash>{AAAA-1111}</hash><index>12</index>",
    title="<title>Night Ferry</title><sorttitle>Night Ferry, The</sorttitle>",
    code="<upc>8712345678906</upc>",
    release=clz_date("releasedate", "2015"),
    media=clz_date("mediareleasedate", "2016", "03", "09"),
    formats=named("formats", "4K UHD", "Blu-ray"),
    status='<collectionstatus listid="3">In Collection</collectionstatus>',
    price="<purchaseprice>12.50</purchaseprice><store><displayname>Disc Corner</displayname></store>",
    bought=clz_date("purchasedate", "2020", "08", "02"),
    tags=named("tags", "Signed", "Favourites"),
    audio=named(
        "audiotracks",
        "DTS-HD Master Audio 7.1 [English]",
        "Dolby Atmos [English]",
        "Dolby Digital Mono [Flemish]",
        "Commentary [English]",
        "Dolby Digital 5.1 EX [English]",
    ),
    subs=named("subtitles", "Dutch", "English (SDH)", "English (Foreign Parts Only)", "Klingon"),
    regions=named("regions", "Region B", "Region Free"),
    ratios=named("screenratios", "Theatrical Widescreen (2.39:1)"),
    hdr=named("hdrs", "HDR10", "Dolby Vision"),
    package="<package><displayname>SteelBook\u2122</displayname></package>",
    audience="<audiencerating><displayname>NL - 16</displayname><region>NL</region></audiencerating>",
    seen="<seenhistory><seendate><date><year>2021</year><month>01</month><day>22</day></date></seendate>"
    "<seendate><date><year>2019</year></date></seendate></seenhistory>",
    notes="<notes>Bought new</notes><myrating>8</myrating>",
    tv='<istvseries boolvalue="0">No</istvseries>',
    cover="<coverfrontdefault>https://covers.example/default.jpg</coverfrontdefault>"
    "<coverfront>https://covers.example/own.jpg</coverfront>",
    imdb="<imdbnr>450385</imdbnr>",
    udfs='<udfs><udf uuid="u-bool"><value>1</value></udf>'
    '<udf uuid="u-pick"><value sort="1080p">1080p</value></udf>'
    '<udf uuid="u-many"><values><value>Dolby Atmos</value><value>DTS:X</value></values></udf>'
    '<udf uuid="u-cost"><value>3.95</value></udf></udfs>',
    people="<cast><star><person><displayname>Mira Solberg</displayname></person><character>The Captain</character>"
    "<roleid>dfActor</roleid></star></cast>"
    "<crew><crewmember><person><displayname>Ilja Verhaar</displayname></person><roleid>dfDirector</roleid></crewmember>"
    "<crewmember><person><displayname>Tess Okafor</displayname></person><roleid>dfMakeup</roleid></crewmember></crew>",
)
BOXED = [
    movie_xml(
        ids=f"<hash>{{BBBB-{number}}}</hash>",
        title=f"<title>Harbour {number}</title>",
        code="<upc>5051234567895</upc>" if number == 1 else "",
        formats=named("formats", "DVD"),
        status='<collectionstatus listid="3">In Collection</collectionstatus>',
        box="<boxset><displayname>Harbour Trilogy</displayname><upc>5051234567895</upc></boxset>",
        tv='<istvseries boolvalue="1">Yes</istvseries>',
    )
    for number in (1, 2)
]
TWICE = [
    movie_xml(
        ids=f"<hash>{{CCCC-{number}}}</hash>",
        title="<title>Second Copy</title>",
        code="<upc>4006381333931</upc>",
        release=clz_date("releasedate", "1999"),
        formats=named("formats", "Blu-ray"),
        status='<collectionstatus listid="3">In Collection</collectionstatus>',
    )
    for number in (1, 2)
]
WISH = movie_xml(
    ids="<hash>{DDDD-1}</hash>",
    title="<title>Wanted Film</title>",
    code="<upc>9781234567897</upc>",
    release=clz_date("releasedate", "2024"),
    formats=named("formats", "4K UHD"),
    status='<collectionstatus listid="1">On Wish List</collectionstatus>',
)
GONE = movie_xml(
    ids="<hash>{EEEE-1}</hash>",
    title="<title>Sold Film</title>",
    status='<collectionstatus listid="2">Not in Collection</collectionstatus>',
)
SOLD = movie_xml(
    ids="<hash>{FFFF-1}</hash>",
    title="<title>Parted With</title>",
    status='<collectionstatus listid="3">Sold</collectionstatus>',
)
BACKUP = (
    '<?xml version="1.0" encoding="UTF-8"?><collectorz><data><movieinfo>'
    + FIELDS
    + "<movielist>"
    + OWNED
    + "".join(BOXED)
    + "".join(TWICE)
    + WISH
    + GONE
    + SOLD
    + "</movielist></movieinfo></data></collectorz>"
)


def load_backup():
    plugin = CollectionImportPlugin(CLZ)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "backup.xml"
        path.write_text(BACKUP, encoding="utf-8")
        result = plugin.import_source({"sourcePath": str(path)}, {})
    return plugin, result


class BackupReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin, cls.result = load_backup()
        cls.items = {item["title"]: item for item in cls.result["items"]}
        cls.film = cls.items["Night Ferry"]

    def test_every_owned_entry_is_a_film_and_none_is_a_lookup_row(self):
        self.assertEqual(
            sorted(item["title"] for item in self.result["items"]),
            ["Harbour 1", "Harbour 2", "Night Ferry", "Second Copy", "Second Copy"],
        )
        self.assertEqual(self.result["counts"]["rowsWithoutTitle"], 0)

    def test_a_film_on_two_formats_keeps_a_format(self):
        self.assertEqual(self.film["format"], "4K UHD + Blu-ray")

    def test_the_purchase_is_read_with_its_whole_date(self):
        self.assertEqual(
            (self.film["purchaseDate"], self.film["purchasePrice"], self.film["purchasePlace"]),
            ("2020-08-02", "12.50", "Disc Corner"),
        )

    def test_the_film_year_and_the_disc_date_stay_apart(self):
        self.assertEqual((self.film["year"], self.film["editionReleaseDate"]), ("2015", "2016-03-09"))
        self.assertNotIn("releaseDate", self.film)

    def test_audio_is_structured_only_where_every_part_is_understood(self):
        self.assertEqual(
            self.film["technical"]["audioTracks"],
            [
                {"languageCode": "en", "codec": "dts_hd_ma", "channels": "7.1", "immersiveFormat": None},
                {"languageCode": "en", "codec": "", "channels": None, "immersiveFormat": "dolby_atmos"},
                {"languageCode": "nl-be", "codec": "dolby_digital", "channels": "1.0", "immersiveFormat": None},
                {
                    "languageCode": "en", "codec": "", "channels": None,
                    "immersiveFormat": None, "audioTrackType": "commentary",
                },
                {"languageCode": "en", "codec": "dolby_digital_ex", "channels": "5.1", "immersiveFormat": None},
            ],
        )

    def test_subtitles_carry_their_variant_and_an_unknown_language_stays_text(self):
        self.assertEqual(
            self.film["technical"]["subtitles"],
            [
                {"languageCode": "nl", "subtitleType": "full"},
                {"languageCode": "en", "subtitleType": "sdh"},
                {"languageCode": "en", "subtitleType": "forced"},
                "Klingon",
            ],
        )

    def test_the_other_specifications_use_the_vocabulary_of_the_edit_form(self):
        technical = self.film["technical"]
        self.assertEqual(technical["regions"], ["B", "FREE"])
        self.assertEqual(technical["screenRatios"], ["2.39:1"])
        self.assertEqual(technical["hdr"], ["hdr10", "dolby_vision"])
        self.assertEqual(technical["carrierType"], "steelbook")
        self.assertEqual(technical["contentRatings"], {"NL": "16"})

    def test_tags_are_the_owners_tags_and_the_status_is_not_one(self):
        self.assertEqual(self.film["personal"]["tags"], ["Signed", "Favourites"])

    def test_a_viewing_dated_to_a_year_is_kept_as_its_first_day(self):
        self.assertEqual(self.film["personal"]["watchedDates"], ["2021-01-22", "2019-01-01"])

    def test_note_sort_title_score_cover_and_imdb_are_read(self):
        self.assertEqual(self.film["notes"], "Bought new")
        self.assertEqual(self.film["sortTitle"], "Night Ferry, The")
        self.assertEqual(self.film["userRating"], 8.0)
        self.assertEqual(self.film["posterUrl"], "https://covers.example/own.jpg")
        self.assertEqual(self.film["imdbId"], "tt0450385")
        self.assertEqual(self.film["externalId"], "aaaa-1111")

    def test_the_owners_fields_arrive_with_their_definitions(self):
        definitions = {entry["name"]: entry for entry in self.result["customFieldDefinitions"]}
        self.assertEqual(
            {name: entry["fieldType"] for name, entry in definitions.items()},
            {
                "Specs verified": "boolean",
                "Resolution": "select",
                # A check list is several choices and an amount is money: each
                # field arrives as the type its owner gave it.
                "Immersive Sound": "multiselect",
                "Shipping costs": "currency",
            },
        )
        self.assertEqual(definitions["Resolution"]["options"], ["1080p"])
        self.assertEqual(definitions["Immersive Sound"]["options"], ["Dolby Atmos", "DTS:X"])
        self.assertEqual(
            self.film["customFields"],
            {
                "specs_verified": "true",
                "resolution": "1080p",
                "immersive_sound": ["Dolby Atmos", "DTS:X"],
                "shipping_costs": "3.95",
            },
        )

    def test_the_cast_and_crew_the_owner_listed_are_read(self):
        # A role this server has no job for is left out.
        self.assertEqual(
            self.film["credits"],
            [
                {"job": "actor", "name": "Mira Solberg", "character": "The Captain"},
                {"job": "director", "name": "Ilja Verhaar"},
            ],
        )
        self.assertNotIn("credits", self.items["Harbour 1"])

    def test_a_check_list_too_long_to_be_choices_is_text(self):
        many = "".join(f"<value>Value {number}</value>" for number in range(101))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "backup.xml"
            path.write_text(
                '<collectorz><data><movieinfo><udfdefinitions>'
                '<udfdefinition uuid="u-many" storage="multivalue" control="taglist" name="Keywords"/>'
                "</udfdefinitions><movielist>"
                + movie_xml(title="<title>Night Ferry</title>", udfs=f'<udfs><udf uuid="u-many"><values>{many}</values></udf></udfs>')
                + "</movielist></movieinfo></data></collectorz>",
                encoding="utf-8",
            )
            result = CollectionImportPlugin(CLZ).import_source({"sourcePath": str(path)}, {})
        self.assertEqual(result["customFieldDefinitions"][0]["fieldType"], "text")
        self.assertTrue(result["items"][0]["customFields"]["keywords"].startswith("Value 0, Value 1, "))

    def test_a_film_in_a_box_names_the_box_and_leaves_the_barcode_to_it(self):
        first, second = self.items["Harbour 1"], self.items["Harbour 2"]
        for film in (first, second):
            self.assertEqual((film["boxSetTitle"], film["boxSetBarcode"]), ("Harbour Trilogy", "5051234567895"))
            self.assertNotIn("barcode", film)
        self.assertEqual(first["mediaType"], "tv")

    def test_two_entries_with_one_barcode_are_two_copies(self):
        copies = [item for item in self.result["items"] if item["title"] == "Second Copy"]
        self.assertEqual(len(copies), 2)
        self.assertEqual(self.result["counts"]["duplicateRows"], 0)
        # One barcode is one thing a scanner finds: the second copy is kept
        # without it and named in the report.
        self.assertEqual([bool(copy.get("barcode")) for copy in copies], [True, False])
        self.assertIn("shared_barcode", {entry["reason"] for entry in self.result["rowReport"]})

    def test_a_wish_goes_to_the_wishlist_and_never_to_the_shelf(self):
        self.assertEqual(
            self.result["wishlistItems"],
            [
                {
                    "title": "Wanted Film",
                    "year": "2024",
                    "barcode": "9781234567897",
                    "format": "4K UHD",
                    "externalId": "dddd-1",
                }
            ],
        )
        self.assertEqual(self.result["counts"]["wishlist"], 1)

    def test_a_title_marked_not_in_collection_is_left_out_and_named(self):
        self.assertNotIn("Sold Film", self.items)
        self.assertNotIn("Parted With", self.items)
        self.assertEqual(self.result["counts"]["notInCollection"], 2)
        self.assertIn(
            ("not_in_collection", "Sold Film"),
            {(entry["reason"], entry["title"]) for entry in self.result["rowReport"]},
        )

    def test_the_extras_are_not_offered_as_a_column(self):
        self.assertNotIn(base.IMPORT_EXTRAS_KEY, self.result["mapping"]["availableColumns"])
        self.assertIn("Collection Status", self.result["mapping"]["availableColumns"])


class TableExportTests(unittest.TestCase):
    """The table export keeps working, and gains the purchase columns."""

    def load(self, header: str, *rows: str):
        plugin = CollectionImportPlugin(CLZ)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
            return plugin, plugin.import_source({"sourcePath": str(path)}, {})

    def test_purchase_columns_and_notes_are_read_by_their_header(self):
        _, result = self.load(
            "Title,Purchase Date,Purchase Price,Purchase Store,Notes",
            'Night Ferry,2020-08-02,"€ 1.299,50",Disc Corner,Bought new',
        )
        item = result["items"][0]
        self.assertEqual(
            (item["purchaseDate"], item["purchasePrice"], item["purchasePlace"], item["notes"]),
            ("2020-08-02", "1299.50", "Disc Corner", "Bought new"),
        )

    def test_a_wish_in_the_table_export_goes_to_the_wishlist_too(self):
        _, result = self.load("Title,Collection Status", "Night Ferry,In Collection", "Wanted Film,On Wish List")
        self.assertEqual([item["title"] for item in result["items"]], ["Night Ferry"])
        self.assertEqual([item["title"] for item in result["wishlistItems"]], ["Wanted Film"])

    def test_a_sold_or_gone_row_in_the_table_export_is_left_out_and_counted(self):
        _, result = self.load(
            "Title,Collection Status",
            "Night Ferry,In Collection",
            "Shelf Copy,For Sale",
            "Old Copy,Sold",
            "Gone Film,Not in Collection",
        )
        self.assertEqual([item["title"] for item in result["items"]], ["Night Ferry", "Shelf Copy"])
        self.assertEqual(result["wishlistItems"], [])
        self.assertEqual(result["counts"]["notInCollection"], 2)

    def test_a_price_is_a_plain_decimal_or_nothing(self):
        for raw, expected in (("12.50", "12.50"), ("12,5", "12.5"), ("$ 1,299.00", "1299.00"), ("7", "7"), ("free", "")):
            with self.subTest(raw=raw):
                self.assertEqual(base.parse_price(raw), expected)


@unittest.skipUnless(READY, "PostgreSQL test database is not configured")
class BackupWritingTests(unittest.TestCase):
    """Committed rows, removed again: the import opens its own connection."""

    def setUp(self):
        self.tag = uuid.uuid4().hex[:8]
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.addCleanup(self._cleanup)
        self.user = self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id", (f"clz-{self.tag}",)
        ).fetchone()["id"]
        self.actor = {"id": str(self.user), "role": "owner"}
        _, result = load_backup()
        # Every title and field of the invented backup gets this run's tag, so
        # two runs and the rows of other suites never meet.
        for item in [*result["items"], *result["wishlistItems"]]:
            item["title"] = f"{item['title']} {self.tag}"
            item["externalId"] = f"{item['externalId']}-{self.tag}"
            if item.get("barcode"):
                item["barcode"] = f"{item['barcode']}{self.tag}"
            if item.get("boxSetTitle"):
                item["boxSetTitle"] = f"{item['boxSetTitle']} {self.tag}"
                item["boxSetBarcode"] = f"{item['boxSetBarcode']}{self.tag}"
            item.pop("productIdentifiers", None)
            if item.get("purchasePlace"):
                item["purchasePlace"] = f"{item['purchasePlace']} {self.tag}"
            if isinstance(item.get("personal"), dict):
                item["personal"]["tags"] = [f"{tag} {self.tag}" for tag in item["personal"].get("tags") or []]
            item["customFields"] = {f"{key}_{self.tag}": value for key, value in (item.get("customFields") or {}).items()}
        for definition in result["customFieldDefinitions"]:
            definition["key"] = f"{definition['key']}_{self.tag}"
            definition["name"] = f"{definition['name']} {self.tag}"
        result["sourcePath"] = self.tag
        self.result = result

    def _cleanup(self):
        like = f"%{self.tag}%"
        self.db.execute("DELETE FROM wishlist_items WHERE user_id=%s", (self.user,))
        self.db.execute("DELETE FROM tags WHERE user_id=%s", (self.user,))
        for table in ("containers", "movies"):
            self.db.execute(f"DELETE FROM {table} WHERE title LIKE %s", (like,))
        self.db.execute("DELETE FROM custom_field_definitions WHERE name LIKE %s", (like,))
        self.db.execute("DELETE FROM purchase_places WHERE name LIKE %s", (like,))
        self.db.execute("DELETE FROM users WHERE id=%s", (self.user,))

    def run_import(self, actor=None):
        with patch.object(worker, "detect_import_item_box_set", lambda *args, **kwargs: None), patch.object(
            worker, "queue_import_metadata_refresh_jobs", lambda *args, **kwargs: []
        ):
            return worker.persist_collection_import("import_clz_movies", self.result, actor or self.actor)

    def film(self, title="Night Ferry"):
        return self.db.execute(
            """
            SELECT m.*, p.name AS place, t.audio_tracks, t.subtitles, t.regions, t.screen_ratios, t.hdr,
                   t.carrier_type, t.packaging, t.content_ratings
            FROM movies m
            LEFT JOIN purchase_places p ON p.id = m.purchase_place_id
            LEFT JOIN movie_technical_specs t ON t.movie_id = m.id
            WHERE m.title=%s AND m.deleted_at IS NULL
            ORDER BY m.created_at
            """,
            (f"{title} {self.tag}",),
        ).fetchall()

    def custom_values(self, movie_id):
        rows = self.db.execute(
            """
            SELECT d.name, d.field_type, v.value_text, v.value_number, v.value_boolean
            FROM movie_custom_field_values v JOIN custom_field_definitions d ON d.id = v.field_id
            WHERE v.movie_id=%s
            """,
            (movie_id,),
        ).fetchall()
        return {
            row["name"].replace(f" {self.tag}", ""): (
                row["field_type"],
                row["value_boolean"] if row["field_type"] == "boolean" else row["value_number"] if row["field_type"] in ("number", "currency") else row["value_text"],
            )
            for row in rows
        }

    def test_what_the_backup_says_about_a_copy_lands_on_the_film(self):
        summary = self.run_import()
        self.assertEqual((summary["errors"], summary["created"]), ([], 5))
        film = self.film()[0]
        self.assertEqual(str(film["purchase_date"]), "2020-08-02")
        self.assertEqual(str(film["purchase_price"]), "12.50")
        self.assertEqual(film["place"], f"Disc Corner {self.tag}")
        self.assertEqual(film["notes"], "Bought new")
        self.assertEqual(film["sort_title"], "Night Ferry, The")
        self.assertEqual(film["format"], "4K UHD + Blu-ray")
        self.assertEqual(len(film["audio_tracks"]), 5)
        self.assertEqual(film["audio_tracks"][0]["codec"], "dts_hd_ma")
        self.assertEqual(film["subtitles"][1], {"languageCode": "en", "subtitleType": "sdh"})
        self.assertEqual((film["regions"], film["screen_ratios"], film["hdr"]), (["B", "FREE"], ["2.39:1"], ["hdr10", "dolby_vision"]))
        self.assertEqual((film["carrier_type"], film["packaging"]), ("steelbook", ["steelbook"]))
        self.assertEqual(film["content_ratings"], {"NL": "16"})
        tags = self.db.execute(
            "SELECT t.name FROM movie_tags mt JOIN tags t ON t.id = mt.tag_id WHERE mt.movie_id=%s ORDER BY t.name",
            (film["id"],),
        ).fetchall()
        self.assertEqual([row["name"] for row in tags], [f"Favourites {self.tag}", f"Signed {self.tag}"])
        watched = self.db.execute(
            "SELECT (watched_at AT TIME ZONE 'UTC')::date::text AS day FROM watch_history WHERE movie_id=%s ORDER BY 1",
            (film["id"],),
        ).fetchall()
        self.assertEqual([row["day"] for row in watched], ["2019-01-01", "2021-01-22"])
        score = self.db.execute(
            "SELECT score FROM movie_user_ratings WHERE movie_id=%s AND user_id=%s", (film["id"], self.user)
        ).fetchone()
        self.assertEqual(str(score["score"]).rstrip("0").rstrip("."), "8")
        self.assertEqual(
            summary["copyData"],
            {"purchase": 1, "notes": 1, "technical": 1, "tags": 2, "watched": 2, "rating": 1, "credits": 2, "failed": 0},
        )

    def test_the_owners_fields_are_created_and_filled(self):
        summary = self.run_import()
        self.assertEqual((summary["customFieldsCreated"], summary["customFieldValuesSkipped"]), (4, []))
        values = self.custom_values(self.film()[0]["id"])
        self.assertEqual(values["Specs verified"], ("boolean", True))
        # A choice is stored by its option key; `1080p` cannot be one, so the
        # key gets a letter in front and the label stays what the owner wrote.
        self.assertEqual(values["Resolution"], ("select", "o_1080p"))
        # Several choices are the keys of the choices, in the field's order.
        self.assertEqual(values["Immersive Sound"], ("multiselect", "dolby_atmos dts_x"))
        self.assertEqual((values["Shipping costs"][0], str(values["Shipping costs"][1])), ("currency", "3.95"))
        sound = self.db.execute(
            "SELECT options FROM custom_field_definitions WHERE name=%s", (f"Immersive Sound {self.tag}",)
        ).fetchone()["options"]
        self.assertEqual([option["label"] for option in sound], ["Dolby Atmos", "DTS:X"])
        options = self.db.execute(
            "SELECT options FROM custom_field_definitions WHERE name=%s", (f"Resolution {self.tag}",)
        ).fetchone()["options"]
        self.assertEqual([(option["key"], option["label"]) for option in options], [("o_1080p", "1080p")])

    def test_a_second_run_adds_nothing_and_changes_nothing(self):
        self.run_import()
        film = self.film()[0]
        self.db.execute("UPDATE movies SET notes='My own note', purchase_price=99 WHERE id=%s", (film["id"],))
        summary = self.run_import()
        self.assertEqual((summary["created"], summary["customFieldsCreated"], summary["customFieldsMatched"]), (0, 0, 4))
        self.assertEqual(set(summary["copyData"].values()), {0})
        self.assertEqual(summary["wishlist"], {"added": 0, "alreadyThere": 1, "failed": 0})
        again = self.film()[0]
        self.assertEqual((again["notes"], str(again["purchase_price"])), ("My own note", "99.00"))
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM watch_history WHERE movie_id=%s", (film["id"],)).fetchone()["n"], 2
        )

    def test_a_wish_is_on_the_wishlist_and_not_on_the_shelf(self):
        summary = self.run_import()
        self.assertEqual(summary["wishlist"], {"added": 1, "alreadyThere": 0, "failed": 0})
        wish = self.db.execute("SELECT title, year, format FROM wishlist_items WHERE user_id=%s", (self.user,)).fetchall()
        self.assertEqual([(row["title"], row["year"], row["format"]) for row in wish], [(f"Wanted Film {self.tag}", 2024, "4K UHD")])
        self.assertEqual(self.film("Wanted Film"), [])
        self.assertEqual(self.film("Sold Film"), [])

    def test_films_of_a_box_are_in_the_box_and_a_series_is_a_series(self):
        self.run_import()
        box = self.db.execute(
            "SELECT id, barcode FROM containers WHERE title=%s AND container_type='box_set'",
            (f"Harbour Trilogy {self.tag}",),
        ).fetchall()
        self.assertEqual(len(box), 1)
        self.assertEqual(box[0]["barcode"], f"5051234567895{self.tag}")
        first = self.film("Harbour 1")[0]
        self.assertEqual((first["media_type"], first["barcode"]), ("SHOW", None))
        self.assertEqual(self.film()[0]["media_type"], "MOVIE")

    def test_two_copies_are_two_films(self):
        self.run_import()
        copies = self.film("Second Copy")
        self.assertEqual(len(copies), 2)
        self.assertEqual(sorted(bool(copy["barcode"]) for copy in copies), [False, True])

    def test_a_check_list_meets_a_field_that_exists_as_text(self):
        # A field of that name was made by hand as text: the values arrive as
        # the text of them rather than being refused.
        self.db.execute(
            "INSERT INTO custom_field_definitions (key, name, field_type, applies_to) VALUES (%s, %s, 'text', '{movie}')",
            (f"sound_{self.tag}", f"Immersive Sound {self.tag}"),
        )
        summary = self.run_import()
        self.assertEqual((summary["customFieldsCreated"], summary["customFieldsMatched"]), (3, 1))
        self.assertEqual(self.custom_values(self.film()[0]["id"])["Immersive Sound"], ("text", "Dolby Atmos, DTS:X"))

    def test_the_cast_and_crew_of_the_file_are_on_the_film_and_marked_as_the_files(self):
        self.run_import()
        film = self.film()[0]
        lines = self.db.execute(
            """
            SELECT p.name, mc.credit_type, mc.character, mc.job, mc.source
            FROM movie_credits mc JOIN people p ON p.id = mc.person_id WHERE mc.movie_id=%s ORDER BY p.name
            """,
            (film["id"],),
        ).fetchall()
        self.assertEqual(
            [(row["name"], row["character"], row["job"], row["source"]) for row in lines],
            [("Ilja Verhaar", None, "Director", "user"), ("Mira Solberg", "The Captain", None, "user")],
        )
        edits = self.db.execute(
            "SELECT import_source, job_id, created_by FROM movie_credit_edits WHERE movie_id=%s", (film["id"],)
        ).fetchall()
        self.assertEqual({(row["import_source"], row["job_id"]) for row in edits}, {("import_clz_movies", None)})
        self.assertEqual(len(edits), 2)

        # What a file said is not the owner's own change: it is never offered
        # to MovieVault with those.
        class Refuses:
            def __getattr__(self, name):
                raise AssertionError(f"a line of an import was about to be sent ({name})")

        import next_cast_edits

        self.assertEqual(next_cast_edits.send_edits(self.db, Refuses(), movie_id=film["id"]), 0)

        # A second run adds no line twice.
        self.assertEqual(self.run_import()["copyData"]["credits"], 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM movie_credit_edits WHERE movie_id=%s", (film["id"],)).fetchone()["n"], 2
        )

    def test_a_line_of_the_file_that_somebody_changes_here_becomes_theirs(self):
        import next_cast_edits

        self.run_import()
        film = self.film()[0]
        edit = self.db.execute(
            "SELECT id, to_line FROM movie_credit_edits WHERE movie_id=%s AND to_line->>'job'='actor'", (film["id"],)
        ).fetchone()
        changed = {**edit["to_line"], "character": "The First Mate"}
        next_cast_edits.put_edit(self.db, movie_id=film["id"], edit_id=edit["id"], before=None, after=changed, user_id=self.user)
        self.assertIsNone(
            self.db.execute("SELECT import_source FROM movie_credit_edits WHERE id=%s", (edit["id"],)).fetchone()["import_source"]
        )

    def test_what_the_import_filled_is_noted_per_film_and_never_twice(self):
        import next_import_provenance as provenance

        self.run_import()
        film = self.film()[0]
        rows = self.db.execute(
            "SELECT plugin_id, fields FROM movie_import_provenance WHERE movie_id=%s", (film["id"],)
        ).fetchall()
        self.assertEqual([row["plugin_id"] for row in rows], ["import_clz_movies"])
        self.assertLessEqual(
            {"title", "barcode", "format", "specs.audio_tracks", "specs.subtitles", "metadata.poster_url"},
            set(rows[0]["fields"]),
        )
        # What the owner did with the copy is theirs and is not tracked.
        self.assertFalse({"notes", "purchase_price", "purchase_date"} & set(rows[0]["fields"]))
        # A film that is in a box and a film that was only filled are noted too.
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM movie_import_provenance WHERE movie_id=%s", (self.film("Harbour 1")[0]["id"],)
            ).fetchone()["n"],
            1,
        )
        imported = provenance.imported_fields(self.db, [film["id"]])[str(film["id"])]
        self.assertEqual(imported["specs.audio_tracks"], "import_clz_movies")

        # A second run that changes nothing notes nothing.
        self.run_import()
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM movie_import_provenance WHERE movie_id=%s", (film["id"],)).fetchone()["n"],
            1,
        )

        # A value the owner changes afterwards is their own input.
        self.db.execute("UPDATE movies SET edition='My own words' WHERE id=%s", (film["id"],))
        self.db.execute(
            "UPDATE movie_technical_specs SET subtitles='[{\"languageCode\": \"fy\"}]'::jsonb WHERE movie_id=%s", (film["id"],)
        )
        imported = provenance.imported_fields(self.db, [film["id"]])[str(film["id"])]
        self.assertNotIn("edition", imported)
        self.assertNotIn("specs.subtitles", imported)
        self.assertIn("barcode", imported)

    def test_a_film_that_existed_gets_only_what_the_import_added(self):
        import next_import_provenance as provenance

        existing = self.db.execute(
            "INSERT INTO movies (public_id, title, year, barcode, owner_id) VALUES (%s, %s, '2015', %s, %s) RETURNING id",
            (f"own-{self.tag}", f"Night Ferry {self.tag}", f"8712345678906{self.tag}", self.user),
        ).fetchone()["id"]
        self.run_import()
        rows = self.db.execute(
            "SELECT fields FROM movie_import_provenance WHERE movie_id=%s", (existing,)
        ).fetchall()
        self.assertEqual(len(rows), 1)
        # The title, year and barcode were the owner's already.
        self.assertFalse({"title", "year", "barcode"} & set(rows[0]["fields"]))
        self.assertIn("specs.audio_tracks", rows[0]["fields"])
        self.assertNotIn("title", provenance.imported_fields(self.db, [existing])[str(existing)])

    def test_an_import_from_before_the_note_existed_counts_for_every_field(self):
        import next_import_provenance as provenance

        film = self.db.execute(
            "INSERT INTO movies (public_id, title, year, format, owner_id) VALUES (%s, %s, '1999', 'DVD', %s) RETURNING id",
            (f"old-{self.tag}", f"Old Import {self.tag}", self.user),
        ).fetchone()["id"]
        self.db.execute(
            "INSERT INTO movie_import_provenance (id, movie_id, plugin_id, fields) VALUES (gen_random_uuid(), %s, 'import_csv', %s)",
            (film, psycopg.types.json.Jsonb({"*": None})),
        )
        imported = provenance.imported_fields(self.db, [film])[str(film)]
        self.assertLessEqual({"title", "year", "format"}, set(imported))
        self.assertEqual(set(imported.values()), {"import_csv"})

    def test_somebody_who_may_not_define_fields_does_not(self):
        summary = self.run_import({"id": str(self.user), "role": "member"})
        self.assertEqual((summary["customFieldsCreated"], summary["customFieldsNotAllowed"]), (0, 4))
        self.assertEqual(self.custom_values(self.film()[0]["id"]), {})
        # The rest of the copy still arrives.
        self.assertEqual(str(self.film()[0]["purchase_date"]), "2020-08-02")


if __name__ == "__main__":
    unittest.main()

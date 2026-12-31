"""Blu-ray 3D, Blu-ray + DVD, VHS, Betamax and UMD, in every place that reads a format.

The page, the server and the filter SQL each read `movies.format` themselves, so
one table of spellings is run through the server's two normalisers here, through
the SQL when a database is there, and the page is pinned to the same options.
"""

import os
import re
import sys
import unittest

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_library_rules, next_metadata
from app.backend.next_common import (
    EXTENDED_FORMATS,
    format_kept_from_older_client,
    physical_format_label,
    physical_media_format_key,
)
from app.backend.tests.test_next_technical_enum_parity import js_format_options

SPELLINGS = {
    "Blu-ray 3D": "Blu-ray 3D",
    "BLURAY_3D": "Blu-ray 3D",
    "3D Blu-ray (BD25)": "Blu-ray 3D",
    "Blu-ray 3D + Blu-ray + DVD": "Blu-ray 3D",
    "Blu-ray + DVD": "Blu-ray + DVD",
    "DVD/Blu-ray": "Blu-ray + DVD",
    "BLURAY_DVD": "Blu-ray + DVD",
    "Blu-ray + HD DVD": "Blu-ray",
    "BLURAY": "Blu-ray",
    "Blu-ray": "Blu-ray",
    "DVD": "DVD",
    "VHS": "VHS",
    "vhs tape": "VHS",
    "BETAMAX": "Betamax",
    "Umd": "UMD",
    "4K UHD + Blu-ray 3D": "4K UHD + Blu-ray",
    "4K UHD + Blu-ray + DVD": "4K UHD + Blu-ray",
}


class SpellingTests(unittest.TestCase):
    def test_both_server_normalisers_read_every_spelling_alike(self):
        for raw, expected in SPELLINGS.items():
            with self.subTest(raw=raw):
                self.assertEqual(physical_format_label(raw), expected)
                self.assertEqual(next_metadata.normalize_media_format(raw), expected)

    def test_the_page_offers_every_one_of_them(self):
        self.assertEqual(EXTENDED_FORMATS - set(js_format_options()), set())

    def test_the_identity_key_does_not_move(self):
        # Tiers 3 and 4 key on this. A title that is refined from Blu-ray to 3D
        # has to stay the record it was (sync-contract section 3).
        for raw in ("Blu-ray 3D", "BLURAY_3D", "Blu-ray + DVD", "BLURAY_DVD"):
            self.assertEqual(physical_media_format_key(raw), "blu_ray")

    @unittest.skipUnless(os.environ.get("DATABASE_URL"), "needs PostgreSQL")
    def test_the_filter_sql_reads_every_spelling_alike(self):
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
            for raw, expected in SPELLINGS.items():
                cur.execute(
                    f"SELECT f.v FROM (SELECT %s::text AS format, NULL::text AS edition_type, "
                    f"'{{}}'::jsonb AS metadata) m, LATERAL ({next_library_rules._FORMAT}) f",
                    (raw,),
                )
                values = [row[0] for row in cur.fetchall()]
                with self.subTest(raw=raw):
                    self.assertEqual(values[0], expected)
                    if expected == "Blu-ray + DVD":
                        self.assertEqual(set(values), {"Blu-ray + DVD", "Blu-ray", "DVD"})
                    if expected == "Blu-ray 3D":
                        self.assertEqual(set(values), {"Blu-ray 3D", "Blu-ray"})


class OlderClientTests(unittest.TestCase):
    def test_a_blu_ray_from_an_app_that_cannot_read_the_format_is_not_a_choice(self):
        for stored in EXTENDED_FORMATS:
            for sent in ("BLURAY", "Blu-ray"):
                with self.subTest(stored=stored, sent=sent):
                    self.assertTrue(format_kept_from_older_client(stored, sent, None))
                    self.assertFalse(format_kept_from_older_client(stored, sent, 2))

    def test_any_other_statement_is_taken(self):
        self.assertFalse(format_kept_from_older_client("VHS", "DVD", None))
        self.assertFalse(format_kept_from_older_client("VHS", None, None))
        self.assertFalse(format_kept_from_older_client("DVD", "Blu-ray", None))
        self.assertFalse(format_kept_from_older_client("LaserDisc", "Blu-ray", None))
        self.assertTrue(format_kept_from_older_client("VHS", "Blu-ray", True))

    def test_the_movie_upsert_asks(self):
        source = os.path.join(os.path.dirname(__file__), "..", "next_app.py")
        with open(source, encoding="utf-8") as handle:
            body = handle.read().split("def apply_movie_upsert(", 1)[1].split("\ndef ", 1)[0]
        self.assertRegex(body, re.compile(r"format_kept_from_older_client\(.*?format_vocabulary", re.S))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

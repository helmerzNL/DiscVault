"""For sale and sold: what a sale stores, and the sums on the Sales list."""

import json
import os
import shutil
import subprocess
import unittest
from datetime import date
from decimal import Decimal

try:
    from app.backend.next_movie_sale import SaleError, parse_sale, sold_entity
except ImportError:  # pragma: no cover
    from next_movie_sale import SaleError, parse_sale, sold_entity

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "movie-sale.js")
TODAY = date(2027, 1, 5)


class SaleParsingTests(unittest.TestCase):
    def test_date_defaults_to_today_and_proceeds_may_be_unknown(self):
        self.assertEqual(
            parse_sale({}, TODAY), {"sold_on": TODAY, "proceeds": None, "proceeds_currency": None}
        )

    def test_values_are_tidied(self):
        sale = parse_sale({"soldOn": "2027-01-02", "proceeds": "7,50", "currency": "gbp"}, TODAY)
        self.assertEqual((sale["sold_on"], sale["proceeds"]), (date(2027, 1, 2), Decimal("7.50")))
        self.assertEqual(sale["proceeds_currency"], "GBP")

    def test_refusals(self):
        for body in ({"proceeds": "much"}, {"soldOn": "yesterday"}, {"proceeds": "1", "currency": "euro"}):
            with self.assertRaises(SaleError):
                parse_sale(body, TODAY)

    def test_entity(self):
        entity = sold_entity({"id": "a", "title": "Heat", "sold_on": TODAY, "proceeds": Decimal("7.50")})
        self.assertEqual((entity["soldOn"], entity["proceeds"], entity["purchaseDate"]), ("2027-01-05", 7.5, None))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SaleHelperTests(unittest.TestCase):
    def test_currencies_are_not_added_together(self):
        script = (
            f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify(m.totals(["
            "{proceeds: 0.1, currency: 'EUR'}, {proceeds: 0.2, currency: 'EUR'},"
            " {proceeds: 5, currency: 'GBP'}, {proceeds: null}])));"
        )
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), {"EUR": 0.3, "GBP": 5})

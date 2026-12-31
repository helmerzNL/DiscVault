"""An ordered wish: what the server stores and what the add screen is filled with."""

import json
import os
import shutil
import subprocess
import unittest
from datetime import date
from decimal import Decimal

try:
    from app.backend.next_wishlist_order import OrderError, order_entity, parse_order
except ImportError:  # pragma: no cover
    from next_wishlist_order import OrderError, order_entity, parse_order

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "wishlist-order.js")


class OrderParsingTests(unittest.TestCase):
    def test_every_field_is_optional(self):
        self.assertEqual(
            parse_order({}),
            {"order_shop": None, "order_price": None, "order_currency": None, "expected_date": None},
        )

    def test_values_are_tidied(self):
        order = parse_order({"shop": "  A   Shop ", "price": "9,99", "currency": "eur", "expectedDate": "2027-01-05"})
        self.assertEqual(order["order_shop"], "A Shop")
        self.assertEqual(order["order_price"], Decimal("9.99"))
        self.assertEqual(order["order_currency"], "EUR")
        self.assertEqual(order["expected_date"], date(2027, 1, 5))

    def test_cancelling_and_refusals(self):
        self.assertIsNone(parse_order({"ordered": False}))
        for body in ({"price": "abc"}, {"price": "1", "currency": "euro"}, {"expectedDate": "soon"}):
            with self.assertRaises(OrderError):
                parse_order(body)

    def test_a_wish_that_is_not_ordered_has_no_order(self):
        self.assertIsNone(order_entity({"order_shop": "Shop"}))
        entity = order_entity({"ordered_at": "now", "order_price": Decimal("9.99"), "expected_date": date(2027, 1, 5)})
        self.assertEqual((entity["price"], entity["expectedDate"]), (9.99, "2027-01-05"))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class OrderHelperTests(unittest.TestCase):
    def run_js(self, expression):
        script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_the_add_screen_gets_the_order_and_today(self):
        values = self.run_js(
            "m.arrival({title: 'Heat', year: 1995, order: {price: 9.99, currency: 'EUR', shop: 'Shop'}}, '2027-01-05')"
        )
        self.assertEqual(values["search"], "Heat (1995)")
        self.assertEqual(values["copy"], {"date": "2027-01-05", "price": "9.99", "currency": "EUR", "place": "Shop"})

    def test_the_first_expected_comes_first(self):
        order = self.run_js(
            "m.sorted([{id: 1, order: {}}, {id: 2, order: {expectedDate: '2027-02-01'}},"
            " {id: 3, order: {expectedDate: '2027-01-01'}}]).map((item) => item.id)"
        )
        self.assertEqual(order, [3, 2, 1])

    def test_an_acquired_wish_is_no_longer_ordered(self):
        self.assertFalse(self.run_js("m.isOrdered({order: {}, acquiredAt: 'x'})"))
        self.assertTrue(self.run_js("m.isOrdered({order: {}})"))

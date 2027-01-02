"""The "My copy" panel on the add screen (import-my-copy.js).

Location, purchase, shop and tags are filled in while adding and written
through the routes the film page already uses. The helpers that decide what is
sent and what stays for the next disc run under node.
"""

import json
import os
import shutil
import subprocess
import unittest

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "import-my-copy.js")


def _read(*parts):
    with open(os.path.join(APP_DIR, *parts), encoding="utf-8") as handle:
        return handle.read()


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MyCopyHelperTests(unittest.TestCase):
    def run_js(self, expression):
        script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_empty_fields_send_nothing(self):
        self.assertEqual(self.run_js("m.requests('a', {currency: 'EUR'})"), [])

    def test_each_value_goes_to_its_own_route(self):
        calls = self.run_js(
            "m.requests('a', {date: '2026-12-31', price: '9,99', currency: 'EUR', place: 'Shop',"
            " locationId: 'loc', tags: 'Gift, gift,  Signed  copy,'})"
        )
        self.assertEqual(
            [(call["method"], call["url"]) for call in calls],
            [
                ("PUT", "/api/next/movies/a/purchase"),
                ("PATCH", "/api/next/movies/a"),
                ("POST", "/api/next/movies/a/tags"),
                ("POST", "/api/next/movies/a/tags"),
            ],
        )
        self.assertEqual(
            calls[0]["body"],
            {"purchaseDate": "2026-12-31", "purchasePrice": "9,99",
             "purchasePriceCurrency": "EUR", "purchasePlace": "Shop"},
        )
        self.assertEqual(calls[1]["body"], {"locationId": "loc"})
        self.assertEqual([call["body"]["name"] for call in calls[2:]], ["Gift", "Signed copy"])

    def test_a_price_is_never_carried_to_the_next_disc(self):
        values = "{locationId: 'loc', date: '2026-12-31', place: 'Shop', price: '9.99', tags: 'Gift'}"
        self.assertEqual(
            self.run_js(f"m.carried({values}, true)"),
            {"locationId": "loc", "date": "2026-12-31", "place": "Shop", "price": "", "tags": ""},
        )
        self.assertEqual(set(self.run_js(f"m.carried({values}, false)").values()), {""})

    def test_price_must_be_a_number(self):
        self.assertEqual(
            self.run_js("['', '12', '12,99', '0.5', 'abc', '-1', '1,234.50'].map(m.validPrice)"),
            [True, True, True, True, False, False, False],
        )


class MyCopyWiringTests(unittest.TestCase):
    def test_the_script_is_served_cached_and_loaded(self):
        url = "/api/next/app/js/import-my-copy.js"
        self.assertIn('"import-my-copy.js"', _read("backend", "next_static.py"))
        self.assertIn(url, _read("frontend", "service-worker.js"))
        self.assertIn(url, _read("backend", "next_views_ui.py"))


if __name__ == "__main__":
    unittest.main()

"""What was paid for a disc, when and where (next_purchases.py, movie-purchase.js).

The rules that fail quietly are the ones pinned here:

* a shop is one row, so a rename reaches every film and a rename onto another
  shop's name merges the two instead of refusing;
* a body that names one field touches that field only;
* removing a shop leaves the film's date and price alone;
* totals are per currency and never converted on the server;
* the backup carries the shop list and the two new film columns.
"""

import json
import os
import subprocess
import sys
import unittest
import uuid
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from flask import Flask

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "movie-purchase.js")

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import next_app as na  # noqa: E402
import next_backup  # noqa: E402
import next_purchases as purchases  # noqa: E402
from next_static import NEXT_SCRIPT_ASSETS  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL")
OWNER = {"id": None, "role": "owner", "permissions": ["*"]}


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


UI = _read(os.path.join(BACKEND_DIR, "next_views_ui.py"))
JS = _read(MODULE_PATH)


def _node(expression: str):
    script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify({expression}));"
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


class PurchaseTotalsInThePageTests(unittest.TestCase):
    def test_months_without_a_purchase_are_part_of_the_series(self):
        periods = _node(
            "m.fillPeriods([{period:'2025-11',count:1,pricedCount:1,byCurrency:{EUR:'10'}},"
            "{period:'2026-02',count:1,pricedCount:1,byCurrency:{EUR:'5'}}],'month').map(p=>p.period)"
        )
        self.assertEqual(periods, ["2025-11", "2025-12", "2026-01", "2026-02"])

    def test_years_without_a_purchase_are_part_of_the_series(self):
        periods = _node(
            "m.fillPeriods([{period:'2023',count:1,pricedCount:0,byCurrency:{}},"
            "{period:'2026',count:1,pricedCount:0,byCurrency:{}}],'year').map(p=>p.period)"
        )
        self.assertEqual(periods, ["2023", "2024", "2025", "2026"])

    def test_an_amount_without_a_rate_is_left_out_and_named(self):
        result = _node(
            "m.totalIn({EUR:'10',USD:'20','':'5',XXX:'3'},'EUR',(a,f)=>f==='USD'?a/2:null)"
        )
        # 10 EUR + 20 USD at 0.5 + 5 with no unit, taken at face value.
        self.assertEqual(result["total"], 25)
        self.assertEqual(result["left"], {"XXX": 3})


class PurchaseWiringTests(unittest.TestCase):
    def test_the_module_is_served_and_precached(self):
        self.assertIn("movie-purchase.js", NEXT_SCRIPT_ASSETS)
        self.assertIn("/api/next/app/js/movie-purchase.js", UI)
        self.assertIn("/api/next/app/js/movie-purchase.js", _read(os.path.join(APP_DIR, "frontend", "service-worker.js")))

    def test_the_form_has_the_four_fields_and_a_list_of_shops(self):
        for element in (
            'id="movieEditPurchaseDate" type="date"',
            'id="movieEditPurchasePlace" list="movieEditPurchasePlaceList"',
            'id="movieEditPurchasePrice"',
            'id="movieEditPurchaseCurrency"',
            'id="movieEditPurchasePlacesPanel"',
        ):
            self.assertIn(element, UI)

    def test_the_save_sends_only_what_changed(self):
        # Otherwise every save of an unrelated field moves a shop to the top.
        self.assertIn("if (now.place !== filled.place) body.purchasePlace = now.place;", JS)
        self.assertIn("if (!Object.keys(body).length) return false;", JS)

    def test_enter_in_a_shop_name_does_not_submit_the_film(self):
        self.assertIn('event.target.closest(".movie-edit-purchase-place-row")', JS)
        self.assertIn("event.preventDefault();\n    renamePlace(row);", JS)

    def test_the_backup_carries_shops_and_the_new_columns(self):
        self.assertIn("purchase_places", next_backup.BACKUP_TABLES)
        movies = next_backup.TABLE_SPEC_BY_NAME["movies"].columns
        self.assertIn("purchase_place_id", movies)
        self.assertIn("purchase_price_currency", movies)
        order = next_backup.COLLECTION_UPSERT_ORDER
        self.assertLess(order.index("purchase_places"), order.index("movies"))


class PurchaseBodyTests(unittest.TestCase):
    def test_only_the_fields_the_body_names_are_touched(self):
        updates, place = purchases.parse_purchase_update({"purchaseDate": "2026-12-28"}, api=na)
        self.assertEqual(updates, {"purchase_date": date(2026, 12, 28)})
        self.assertIsNone(place)

    def test_a_comma_price_is_a_price(self):
        updates, _ = purchases.parse_purchase_update({"purchasePrice": "17,499", "purchasePriceCurrency": "eur"}, api=na)
        self.assertEqual(updates["purchase_price"], Decimal("17.50"))
        self.assertEqual(updates["purchase_price_currency"], "EUR")

    def test_empty_values_clear(self):
        updates, place = purchases.parse_purchase_update(
            {"purchaseDate": "", "purchasePrice": "", "purchasePriceCurrency": "", "purchasePlace": "  "}, api=na
        )
        self.assertEqual(updates, {"purchase_date": None, "purchase_price": None, "purchase_price_currency": None})
        self.assertEqual(place, "")

    def test_nonsense_is_refused(self):
        for body in ({"purchasePrice": "abc"}, {"purchasePrice": "-1"}, {"purchasePriceCurrency": "euros"},
                     {"purchaseDate": "2026-13-40"}, {"purchasePlace": "x" * 121}):
            with self.assertRaises(na.NextApiError, msg=str(body)):
                purchases.parse_purchase_update(body, api=na)

    def test_two_spellings_of_one_shop_share_a_key(self):
        self.assertEqual(purchases.place_name_key("Bol.com "), purchases.place_name_key(" bol.COM"))
        self.assertEqual(purchases.place_name_key("Amazon  Nederland"), purchases.place_name_key("amazon nederland"))


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class PurchasePlaceTests(unittest.TestCase):
    def setUp(self):
        # Everything is rolled back: no film and no shop is left behind.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.tag = uuid.uuid4().hex[:8]

    def _movie(self):
        return self.db.execute(
            "INSERT INTO movies (public_id, title) VALUES (%s, %s) RETURNING id",
            (f"purchase-{uuid.uuid4().hex}", f"Purchase test {self.tag}"),
        ).fetchone()["id"]

    def _buy(self, movie_id, **body):
        updates, place = purchases.parse_purchase_update(body, api=na)
        purchases.write_movie_purchase(self.db, movie_id, updates, place)
        return purchases.movie_purchase_entity(self.db, movie_id)

    def _place(self, name):
        return self.db.execute(
            "SELECT id FROM purchase_places WHERE name_key=%s", (purchases.place_name_key(name),)
        ).fetchone()

    def _names(self):
        mine = [place["name"] for place in purchases.list_places(self.db) if self.tag in place["name"].lower()]
        return mine

    def test_typing_a_shop_creates_it_and_the_last_used_comes_first(self):
        first, second = f"Amazon Nederland {self.tag}", f"bol.com {self.tag}"
        self._buy(self._movie(), purchasePlace=first)
        self.db.execute("UPDATE purchase_places SET last_used_at = now() - interval '1 hour' WHERE name=%s", (first,))
        self._buy(self._movie(), purchasePlace=second)
        self.assertEqual(self._names(), [second, first])
        # Using the older one again moves it back to the front.
        self.db.execute("UPDATE purchase_places SET last_used_at = now() - interval '1 minute' WHERE name=%s", (second,))
        self._buy(self._movie(), purchasePlace=f"  amazon  nederland {self.tag} ")
        self.assertEqual(self._names(), [first, second])

    def test_a_rename_reaches_every_film(self):
        old, new = f"Amazon Nederland {self.tag}", f"Amazon NL {self.tag}"
        films = [self._movie() for _ in range(3)]
        for film in films:
            self._buy(film, purchasePlace=old)
        result = purchases.rename_place(self.db, self._place(old)["id"], new, actor=OWNER, api=na)
        self.assertFalse(result["merged"])
        for film in films:
            self.assertEqual(purchases.movie_purchase_entity(self.db, film)["place"]["name"], new)
        self.assertIsNone(self._place(old))

    def test_a_rename_onto_another_shop_merges_the_two(self):
        one, other = f"Amazon Spanje {self.tag}", f"Amazon ES {self.tag}"
        film_one, film_other = self._movie(), self._movie()
        self._buy(film_one, purchasePlace=one)
        self._buy(film_other, purchasePlace=other)
        result = purchases.rename_place(self.db, self._place(one)["id"], other.upper(), actor=OWNER, api=na)
        self.assertTrue(result["merged"])
        self.assertEqual(self._names(), [other.upper()])
        kept = self._place(other)["id"]
        for film in (film_one, film_other):
            self.assertEqual(purchases.movie_purchase_entity(self.db, film)["place"]["id"], str(kept))

    def test_removing_a_shop_keeps_the_date_and_the_price(self):
        name = f"Kringloop {self.tag}"
        film = self._movie()
        self._buy(film, purchaseDate="2025-06-11", purchasePrice="8", purchasePriceCurrency="EUR", purchasePlace=name)
        purchases.delete_place(self.db, self._place(name)["id"], actor=OWNER, api=na)
        after = purchases.movie_purchase_entity(self.db, film)
        self.assertEqual((after["date"], after["price"], after["currency"], after["place"]), (date(2025, 6, 11), "8.00", "EUR", None))

    def test_a_partial_body_leaves_the_rest_alone(self):
        film = self._movie()
        self._buy(film, purchaseDate="2026-10-03", purchasePrice="19.99", purchasePriceCurrency="EUR", purchasePlace=f"Shop {self.tag}")
        after = self._buy(film, purchasePrice="21")
        self.assertEqual(after["price"], "21.00")
        self.assertEqual(after["date"], date(2026, 10, 3))
        self.assertEqual(after["place"]["name"], f"Shop {self.tag}")
        self.assertIsNone(self._buy(film, purchasePlace="")["place"])

    def test_totals_are_per_period_and_per_currency(self):
        shop = f"Shop {self.tag}"
        bought = (
            ("1999-01-03", "10.00", "EUR"), ("1999-01-20", "5.50", "EUR"), ("1999-01-21", "20.00", "USD"),
            ("1999-03-01", "7.00", ""), ("1999-03-02", "", ""), ("", "9.99", "EUR"),
        )
        ids = []
        for day, price, currency in bought:
            film = self._movie()
            ids.append(film)
            self._buy(film, purchaseDate=day, purchasePrice=price, purchasePriceCurrency=currency, purchasePlace=shop)
        scope = {"movie_where": "m.deleted_at IS NULL AND m.id = ANY(%s)", "movie_params": [ids]}
        months = purchases.purchase_totals(self.db, group_by="month", **scope)
        by_period = {entry["period"]: entry for entry in months["periods"]}
        self.assertEqual(sorted(by_period), ["1999-01", "1999-03"])
        self.assertEqual(by_period["1999-01"]["byCurrency"], {"EUR": "15.50", "USD": "20.00"})
        self.assertEqual((by_period["1999-01"]["count"], by_period["1999-01"]["pricedCount"]), (3, 3))
        # A dated film without a price is a film bought, not money spent.
        self.assertEqual(by_period["1999-03"]["byCurrency"], {"": "7.00"})
        self.assertEqual((by_period["1999-03"]["count"], by_period["1999-03"]["pricedCount"]), (2, 1))
        # A price without a date cannot go on a timeline; it is reported apart.
        self.assertEqual(months["undated"], {"count": 1, "pricedCount": 1, "byCurrency": {"EUR": "9.99"}})
        self.assertEqual([entry["place"] for entry in months["places"]], [shop])
        self.assertEqual(months["places"][0]["byCurrency"], {"EUR": "25.49", "USD": "20.00", "": "7.00"})
        years = purchases.purchase_totals(self.db, group_by="year", **scope)
        self.assertEqual([entry["period"] for entry in years["periods"]], ["1999"])
        self.assertEqual(years["periods"][0]["count"], 5)

    def test_a_restore_points_films_at_the_shop_of_that_name_here(self):
        name = f"bol.com {self.tag}"
        self._buy(self._movie(), purchasePlace=name)
        live = str(self._place(name)["id"])
        archived = str(uuid.uuid4())
        mapping = next_backup.live_purchase_place_ids(
            self.db, [{"id": archived, "name_key": purchases.place_name_key(name)}]
        )
        self.assertEqual(mapping[archived], live)
        self.assertEqual(mapping[live], live)
        self.assertNotIn(str(uuid.uuid4()), mapping)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class PurchasePlaceAccessTests(unittest.TestCase):
    """The shop routes against real rows: a shop reaches every film that names it."""

    def setUp(self):
        # Everything is rolled back, the users included.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.tag = uuid.uuid4().hex[:8]
        app = Flask(__name__)
        app.register_error_handler(na.NextApiError, lambda error: ({"error": str(error)}, error.status_code))
        purchases.register_purchase_routes(app, connect=lambda: nullcontext(self.db), api=na)
        self.client = app.test_client()
        self.mine, self.theirs = self._user(), self._user()

    def _user(self):
        return self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id", (f"purchase-{uuid.uuid4().hex}",)
        ).fetchone()["id"]

    def _movie(self, owner, shop, *, deleted=False):
        movie_id = self.db.execute(
            "INSERT INTO movies (public_id, title, owner_id, deleted_at) "
            "VALUES (%s, %s, %s, CASE WHEN %s THEN now() END) RETURNING id",
            (f"purchase-{uuid.uuid4().hex}", f"Purchase test {self.tag}", owner, deleted),
        ).fetchone()["id"]
        purchases.write_movie_purchase(self.db, movie_id, {}, shop)
        return movie_id

    def _shop(self, movie_id):
        place = purchases.movie_purchase_entity(self.db, movie_id)["place"]
        return place and place["name"]

    def _place_id(self, name):
        return self.db.execute(
            "SELECT id FROM purchase_places WHERE name_key=%s", (purchases.place_name_key(name),)
        ).fetchone()["id"]

    def _call(self, method, path, *permissions, **kwargs):
        actor = {
            "id": self.mine,
            "username": "purchase-test",
            "role": "member",
            "permissions": ["watchlist.manage", *(permissions or ("collection.view_all", "collection.edit_own"))],
        }
        with patch.object(na, "require_any_next_permission", return_value=actor), \
                patch.object(na, "require_next_permission", return_value=actor):
            return self.client.open(f"/api/next/purchase-places{path}", method=method, **kwargs)

    def _rename(self, shop, new, *permissions):
        return self._call("PATCH", f"/{self._place_id(shop)}", *permissions, json={"name": new})

    def _delete(self, shop, *permissions):
        return self._call("DELETE", f"/{self._place_id(shop)}", *permissions)

    def test_a_shop_on_another_persons_film_is_not_changed(self):
        shop = f"Shared {self.tag}"
        films = [self._movie(self.mine, shop), self._movie(self.theirs, shop)]
        self.assertEqual(self._rename(shop, f"Renamed {self.tag}").status_code, 403)
        self.assertEqual(self._delete(shop).status_code, 403)
        self.assertEqual([self._shop(film) for film in films], [shop, shop])

    def test_a_deleted_film_of_another_person_counts_too(self):
        # It can be restored, and removing the shop would have emptied it.
        shop = f"Binned {self.tag}"
        film = self._movie(self.theirs, shop, deleted=True)
        self.assertEqual(self._delete(shop).status_code, 403)
        self.assertEqual(self._shop(film), shop)

    def test_a_merge_may_not_respell_another_persons_shop(self):
        own, other = f"Mine {self.tag}", f"Theirs {self.tag}"
        films = [self._movie(self.mine, own), self._movie(self.theirs, other)]
        self.assertEqual(self._rename(own, other.upper()).status_code, 403)
        self.assertEqual([self._shop(film) for film in films], [own, other])
        # Joining it under its own spelling leaves the other films as they were.
        self.assertEqual(self._rename(own, other).status_code, 200)
        self.assertEqual([self._shop(film) for film in films], [other, other])

    def test_a_shop_used_only_by_own_films_can_be_renamed_and_removed(self):
        shop, new = f"Own {self.tag}", f"Own renamed {self.tag}"
        film = self._movie(self.mine, shop)
        self.assertEqual(self._rename(shop, new).status_code, 200)
        self.assertEqual(self._shop(film), new)
        self.assertEqual(self._delete(new).status_code, 200)
        self.assertIsNone(self._shop(film))

    def test_who_edits_every_film_changes_a_shared_shop(self):
        shop, new = f"House {self.tag}", f"House renamed {self.tag}"
        films = [self._movie(self.mine, shop), self._movie(self.theirs, shop)]
        rights = ("collection.view_all", "collection.edit_all")
        self.assertEqual(self._rename(shop, new, *rights).status_code, 200)
        self.assertEqual([self._shop(film) for film in films], [new, new])
        self.assertEqual(self._delete(new, *rights).status_code, 200)

    def test_the_count_covers_only_films_the_person_can_see(self):
        shop = f"Counted {self.tag}"
        self._movie(self.mine, shop)
        self._movie(self.theirs, shop)

        def count(*permissions):
            places = self._call("GET", "", *permissions).get_json()["places"]
            return next(place["movieCount"] for place in places if place["name"] == shop)

        self.assertEqual(count("collection.view_own", "collection.edit_own"), 1)
        self.assertEqual(count("collection.view_all"), 2)


if __name__ == "__main__":
    unittest.main()

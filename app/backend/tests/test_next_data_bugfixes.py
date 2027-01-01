"""Prices, metadata refresh, imports, MovieVault and Trakt data bugs."""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover
    psycopg = None

from app.backend import next_app
from app.backend import next_cast_edits
from app.backend import next_metadata
from app.backend import next_movievault_v2
from app.backend import next_price_alerts
from app.backend import next_worker
from app.backend.next_plugins.amazon import plugin as amazon_plugin
from app.backend.next_plugins.keepa import plugin as keepa_plugin
from app.backend.next_plugins.trakt import plugin as trakt_plugin
from app.backend.next_price_parsing import parse_price, schema_org_price
from app.backend.next_price_provider_detection import extract_amazon_asin

DATABASE_URL = os.environ.get("DATABASE_URL")


class PriceParsingTests(unittest.TestCase):
    def test_thousands_separators(self):
        for text, expected in {
            "1,299.00": 1299.0,
            "1.299,00": 1299.0,
            "1.299": 1299.0,
            "1,299": 1299.0,
            "€ 1.299.000": 1299000.0,
            "29,99": 29.99,
            "12.5": 12.5,
            "€ 12,-": 12.0,
            "0.999": 1.0,
        }.items():
            self.assertEqual(parse_price(text), expected, text)
        self.assertEqual(parse_price(1.299), 1.3)

    def test_the_first_offer_wins(self):
        document = {
            "@type": "Product",
            "isRelatedTo": {"offers": {"price": "1.00"}},
            "offers": [{"price": "19.99", "priceCurrency": "EUR"}, {"price": "5.00"}],
        }
        self.assertEqual(schema_org_price(document), (19.99, "EUR"))

    def test_ten_letter_words_are_no_asin(self):
        self.assertIsNone(extract_amazon_asin("https://www.amazon.nl/collection"))
        self.assertEqual(extract_amazon_asin("https://www.amazon.nl/B09G9HD5XW"), "B09G9HD5XW")

    def test_amazon_link_keeps_its_marketplace(self):
        url, _asin = amazon_plugin._product_url({"url": "https://www.amazon.de/dp/B09G9HD5XW"})
        self.assertEqual(url, "https://www.amazon.de/dp/B09G9HD5XW")

    def test_keepa_has_no_dutch_store(self):
        result = keepa_plugin.price_check(
            {"url": "https://www.amazon.nl/dp/B09G9HD5XW"}, {"secrets": {"apiKey": "live"}}
        )
        self.assertEqual(result["status"], "no_match")


class TextParsingTests(unittest.TestCase):
    def test_runtime_notations(self):
        for text, expected in {"1h 49m": 109, "1:49": 109, "109 min": 109, "PT1H49M": 109}.items():
            self.assertEqual(next_metadata.parse_runtime_minutes(text), expected, text)

    def test_a_suffix_stays_with_its_name(self):
        self.assertEqual(
            next_metadata._flat_credit_names("Sammy Davis, Jr., Frank Sinatra"),
            ["Sammy Davis, Jr.", "Frank Sinatra"],
        )

    def test_title_words_survive(self):
        for title in ("The Final Cut", "The Bone Collector"):
            self.assertEqual(next_metadata._clean_scanned_title(title), title)


class TraktPagingTests(unittest.TestCase):
    def test_history_is_read_to_the_end(self):
        pages = [[{"id": n} for n in range(100)], [{"id": 100}]]
        with mock.patch.object(trakt_plugin, "_get_json", side_effect=pages) as get:
            self.assertEqual(len(trakt_plugin._watch_history({})), 101)
        self.assertEqual(get.call_args.args[2]["page"], 2)


class SourceRestartTests(unittest.TestCase):
    def test_only_a_repeated_and_stale_regression_is_accepted(self):
        old = datetime.now(timezone.utc) - timedelta(hours=72)
        recent = datetime.now(timezone.utc) - timedelta(hours=1)
        restarted = next_movievault_v2._source_restarted
        self.assertFalse(restarted({"last_error_code": None, "last_success_at": old}, 48))
        self.assertFalse(restarted({"last_error_code": "revision_regressed", "last_success_at": recent}, 48))
        self.assertTrue(restarted({"last_error_code": "revision_regressed", "last_success_at": old}, 48))


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class DataPostgresTests(unittest.TestCase):
    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def _user(self, conn, locale=None):
        user_id = uuid.uuid4()
        conn.execute("INSERT INTO users (id, username) VALUES (%s, %s)", (user_id, f"w5-{user_id.hex}"))
        if locale:
            conn.execute(
                "INSERT INTO user_preferences (user_id, key, value) VALUES (%s, 'locale', %s)",
                (user_id, Jsonb(locale)),
            )
        return user_id

    def _movie(self, conn, title="Heat"):
        movie_id = uuid.uuid4()
        conn.execute(
            "INSERT INTO movies (id, public_id, title) VALUES (%s, %s, %s)",
            (movie_id, f"w5-{movie_id.hex}", title),
        )
        return movie_id

    def test_alert_is_translated_and_respects_the_cooldown(self):
        with self.connect() as conn:
            user_id = self._user(conn, "nl-NL")
            item = conn.execute(
                "INSERT INTO wishlist_items (user_id, title, alert_enabled, target_price, price_currency)"
                " VALUES (%s, 'Heat', true, 20, 'EUR') RETURNING *",
                (user_id,),
            ).fetchone()
            self.assertTrue(next_price_alerts.evaluate_price_alert(conn, item, new_price=10.0, currency="EUR"))
            title = conn.execute(
                "SELECT title FROM user_notifications WHERE user_id=%s", (user_id,)
            ).fetchone()["title"]
            self.assertEqual(title, "Prijsmelding: Heat")
            again = conn.execute("SELECT * FROM wishlist_items WHERE id=%s", (item["id"],)).fetchone()
            self.assertFalse(next_price_alerts.evaluate_price_alert(conn, again, new_price=9.0, currency="EUR"))
            conn.rollback()

    def test_lowest_price_is_not_taken_from_another_currency(self):
        with self.connect() as conn:
            user_id = self._user(conn)
            item = conn.execute(
                "INSERT INTO wishlist_items (user_id, title, price_currency) VALUES (%s, 'Heat', 'EUR') RETURNING *",
                (user_id,),
            ).fetchone()
            for name, currency in (("a", "GBP"), ("b", "EUR")):
                conn.execute(
                    "INSERT INTO wishlist_item_shops (user_id, wishlist_item_id, shop_name, price_url, price_currency)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (user_id, item["id"], name, f"https://{name}.example/x", currency),
                )
            prices = {"https://a.example/x": (5.0, "GBP", "og"), "https://b.example/x": (15.0, "EUR", "og")}
            with mock.patch.object(
                next_price_alerts, "extract_price_from_url_with_source", side_effect=lambda url, **_: prices[url]
            ):
                self.assertEqual(next_price_alerts._fetch_item_prices_from_shops(conn, item), (15.0, "EUR"))
            conn.rollback()

    def test_the_same_proposal_twice_changes_nothing_the_second_time(self):
        with self.connect() as conn:
            movie_id = self._movie(conn)
            proposal = {
                "identifiers": {"tmdb": uuid.uuid4().hex},
                "credits": [{"name": f"Actor {uuid.uuid4().hex}", "role": "actor"}],
                "technicalUpdates": {"finishes": ["embossed"], "steelbook_format": "g2"},
            }
            self.assertTrue(next_metadata.apply_metadata_proposal(conn, movie_id, proposal)["changed"])
            before = conn.execute("SELECT updated_at FROM movies WHERE id=%s", (movie_id,)).fetchone()
            self.assertFalse(next_metadata.apply_metadata_proposal(conn, movie_id, proposal)["changed"])
            self.assertEqual(
                conn.execute("SELECT updated_at FROM movies WHERE id=%s", (movie_id,)).fetchone(), before
            )
            specs = next_metadata.movie_technical_specs(conn, movie_id)
            self.assertEqual(specs["steelbook_format"], "g2")
            self.assertTrue(specs["finishes"])
            conn.rollback()

    def test_a_refresh_keeps_a_corrected_person_name(self):
        with self.connect() as conn:
            tmdb_id = uuid.uuid4().hex
            person_id = next_metadata.ensure_metadata_person(conn, {"name": "Old Name", "tmdbId": tmdb_id})
            conn.execute("UPDATE people SET name='Corrected' WHERE id=%s", (person_id,))
            next_metadata.ensure_metadata_person(conn, {"name": "Old Name", "tmdbId": tmdb_id})
            self.assertEqual(
                conn.execute("SELECT name FROM people WHERE id=%s", (person_id,)).fetchone()["name"],
                "Corrected",
            )
            conn.rollback()

    def test_a_person_refresh_keeps_a_name_the_person_recorded(self):
        tmdb_id = str(uuid.uuid4().int)[:12]
        plugin = {"id": "tmdb", "enabled": True}
        details = {"status": "ok", "result": {"provider": "tmdb", "name": "Provider Name", "placeOfBirth": "Utrecht"}}
        with self.connect() as conn:
            # The name as somebody typed it in a cast edit.
            person_id = next_cast_edits._person(
                conn, uuid.uuid4(), {"name": "Recorded Name", "providerIds": {"tmdb": tmdb_id}}
            )
            # refresh_person_metadata commits before it calls the provider.
            conn.commit()
            try:
                with mock.patch.multiple(
                    next_app,
                    person_metadata_source_plugins=mock.Mock(return_value=[plugin]),
                    plugin_config_from_db=mock.Mock(return_value={}),
                    plugin_requires_config_for_entrypoint=mock.Mock(return_value=False),
                    plugin_execution_context=mock.Mock(return_value={}),
                    run_plugin_entrypoint=mock.Mock(
                        side_effect=lambda _id, entrypoint, *_: details
                        if entrypoint == "person_details"
                        else {"status": "miss"}
                    ),
                    sync_person_profile_media=mock.Mock(),
                ):
                    preview = next_app.refresh_person_metadata(conn, person_id, dry_run=True)
                    refreshed = next_app.refresh_person_metadata(conn, person_id)
                for result in (preview, refreshed):
                    self.assertEqual(result["detail"]["person"]["name"], "Recorded Name")
                row = conn.execute("SELECT name, place_of_birth FROM people WHERE id=%s", (person_id,)).fetchone()
                self.assertEqual(row, {"name": "Recorded Name", "place_of_birth": "Utrecht"})
            finally:
                conn.execute("DELETE FROM people WHERE id=%s", (person_id,))
                conn.commit()

    def test_an_identity_lookup_fills_the_discs(self):
        stated = [{"position": 1, "discType": "bluray", "role": "feature"}]
        with self.connect() as conn:
            movie_id = self._movie(conn)
            merged = next_metadata.merge_metadata_results(
                current={},
                technical_current={},
                results=[{"pluginId": "movievault_v2", "entrypoint": "movie_details", "discs": stated}],
                overwrite_enabled=False,
                target_format="Blu-ray",
            )
            self.assertEqual(merged["discs"], stated)
            conn.rollback()

    def test_a_failed_artwork_queue_leaves_the_transaction_usable(self):
        from app.backend import next_remote_artwork

        with self.connect() as conn:
            conn.execute("SELECT 1")
            with mock.patch.object(next_remote_artwork, "REMOTE_CACHE_JOB_TYPE", None):
                self.assertFalse(next_remote_artwork.enqueue_remote_cache(conn, uuid.uuid4()))
            self.assertEqual(conn.execute("SELECT 1 AS ok").fetchone()["ok"], 1)

    def test_an_interrupted_import_keeps_its_rows_and_knows_what_it_created(self):
        marker = uuid.uuid4().hex
        items = [{"externalId": f"{marker}-{n}", "title": f"{marker} {n}", "year": "1995"} for n in range(2)]
        result = {"status": "completed", "items": items, "sourcePath": marker}
        with self.connect() as conn:
            job_id = conn.execute(
                "INSERT INTO background_jobs (job_type, status) VALUES ('w5.import', 'running') RETURNING id"
            ).fetchone()["id"]
        original = next_worker.upsert_import_movie

        def stop_at_second(conn, plugin_id, item, **kwargs):
            if item["title"].endswith(" 1"):
                raise KeyboardInterrupt
            return original(conn, plugin_id, item, **kwargs)

        with mock.patch.dict(os.environ, {"DATABASE_URL": DATABASE_URL}):
            try:
                with mock.patch.object(next_worker, "upsert_import_movie", side_effect=stop_at_second):
                    with self.assertRaises(KeyboardInterrupt):
                        next_worker.persist_collection_import("import_clz_movies", result, None, job_id=job_id)
                summary = next_worker.persist_collection_import("import_clz_movies", result, None, job_id=job_id)
                self.assertEqual(summary["imported"], 2)
                self.assertEqual(len(summary["rollbackMovieIds"]), 2)
            finally:
                with self.connect() as conn:
                    conn.execute(
                        "DELETE FROM background_jobs WHERE payload->>'movieId' IN"
                        " (SELECT id::text FROM movies WHERE title LIKE %s)",
                        (f"{marker}%",),
                    )
                    conn.execute("DELETE FROM movies WHERE title LIKE %s", (f"{marker}%",))
                    conn.execute("DELETE FROM background_jobs WHERE id=%s", (job_id,))


if __name__ == "__main__":
    unittest.main()

import json
import os
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)


from app.backend.next_plugins.arrow import plugin as arrow_plugin
from app.backend.next_plugins.amazon import plugin as amazon_plugin
from app.backend.next_plugins.bol import plugin as bol_plugin
from app.backend.next_plugins.keepa import plugin as keepa_plugin
from app.backend.next_plugins.priceapi import plugin as priceapi_plugin
from app.backend.next_plugins.zavvi import plugin as zavvi_plugin
from app.backend.next_public_http import DEFAULT_BROWSER_USER_AGENT, PublicHttpError


class _Response:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code
        self.content = text.encode("utf-8")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http error")


class TestZavviProviderPlugin(unittest.TestCase):
    def test_health_check_is_available(self):
        result = zavvi_plugin.health_check({})
        self.assertEqual(result.get("status"), "available")

    def test_price_check_uses_schema_org_price(self):
        html = (
            '<script type="application/ld+json">'
            '{"@type":"Product","offers":{"@type":"Offer","price":"21.99","priceCurrency":"GBP"}}'
            "</script>"
        )
        with patch("app.backend.next_plugins.zavvi.plugin.fetch_public_text", return_value=html):
            result = zavvi_plugin.price_check({"url": "https://www.zavvi.com/blu-ray/example/123"}, {})
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("source"), "zavvi")
        self.assertAlmostEqual(result.get("price"), 21.99)
        self.assertEqual(result.get("currency"), "GBP")

    def test_price_check_uses_fallback_currency(self):
        html = '<div class="price">£14.95</div>'
        with patch("app.backend.next_plugins.zavvi.plugin.fetch_public_text", return_value=html):
            result = zavvi_plugin.price_check(
                {"providerProductRef": "https://www.zavvi.com/blu-ray/example/123"},
                {"settings": {"currency": "EUR"}},
            )
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("currency"), "GBP")

    def test_public_http_failure_returns_stable_error(self):
        with patch(
            "app.backend.next_plugins.zavvi.plugin.fetch_public_text",
            side_effect=PublicHttpError("url_blocked"),
        ):
            result = zavvi_plugin.price_check(
                {"url": "https://www.zavvi.com/blu-ray/example/123"},
                {},
            )
        self.assertEqual(result, {"status": "error", "error": "url_blocked"})


class TestArrowProviderPlugin(unittest.TestCase):
    def test_health_check_is_available(self):
        result = arrow_plugin.health_check({})
        self.assertEqual(result.get("status"), "available")

    def test_price_check_uses_open_graph_price(self):
        html = (
            '<meta property="product:price:amount" content="29.50">'
            '<meta property="product:price:currency" content="USD">'
        )
        with patch("app.backend.next_plugins.arrow.plugin.fetch_public_text", return_value=html):
            result = arrow_plugin.price_check({"url": "https://www.arrowfilms.com/product/example"}, {})
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("source"), "arrow")
        self.assertAlmostEqual(result.get("price"), 29.50)
        self.assertEqual(result.get("currency"), "USD")

    def test_price_check_rejects_non_arrow_urls(self):
        result = arrow_plugin.price_check({"url": "https://shop.example.com/item"}, {})
        self.assertEqual(result.get("status"), "no_match")
        self.assertIn("not an Arrow", result.get("error", ""))

    def test_price_check_rejects_spoofed_arrow_hostname(self):
        result = arrow_plugin.price_check(
            {"url": "https://example.com/product?brand=arrowfilms.com"},
            {},
        )
        self.assertEqual(result.get("status"), "no_match")


class TestBolProviderPlugin(unittest.TestCase):
    def test_health_check_is_available(self):
        result = bol_plugin.health_check({})
        self.assertEqual(result.get("status"), "available")

    def test_price_check_uses_schema_org_price(self):
        html = (
            '<script type="application/ld+json">'
            '{"@type":"Product","offers":{"@type":"Offer","price":"19.99","priceCurrency":"EUR"}}'
            "</script>"
        )
        with patch("app.backend.next_plugins.bol.plugin.fetch_public_text", return_value=html):
            result = bol_plugin.price_check({"url": "https://www.bol.com/nl/nl/p/example/9300000000000/"}, {})
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("source"), "bol")
        self.assertAlmostEqual(result.get("price"), 19.99)
        self.assertEqual(result.get("currency"), "EUR")

    def test_price_check_rejects_non_bol_urls(self):
        result = bol_plugin.price_check({"url": "https://shop.example.com/item"}, {})
        self.assertEqual(result.get("status"), "no_match")
        self.assertIn("not a bol.com", result.get("error", ""))

    def test_price_check_rejects_spoofed_bol_hostname(self):
        result = bol_plugin.price_check(
            {"url": "https://bol.com.example.test/product"},
            {},
        )
        self.assertEqual(result.get("status"), "no_match")


class TestAmazonProviderPlugin(unittest.TestCase):
    def test_health_check_is_available(self):
        result = amazon_plugin.health_check({})
        self.assertEqual(result.get("status"), "available")

    def test_price_check_extracts_price_from_offscreen_markup(self):
        html = '<span class="a-offscreen">EUR 105.24</span>'
        with patch("app.backend.next_plugins.amazon.plugin.fetch_public_text", return_value=html):
            result = amazon_plugin.price_check({"url": "https://www.amazon.nl/dp/B09G9HD5XW"}, {})
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("source"), "amazon")
        self.assertEqual(result.get("providerProductRef"), "B09G9HD5XW")
        self.assertAlmostEqual(result.get("price"), 105.24)
        self.assertEqual(result.get("currency"), "EUR")

    def test_price_check_rejects_non_amazon_urls(self):
        result = amazon_plugin.price_check({"url": "https://shop.example.com/item"}, {})
        self.assertEqual(result.get("status"), "no_match")
        self.assertIn("not an Amazon", result.get("error", ""))

    def test_price_check_uses_asin_provider_ref(self):
        html = '<span class="a-offscreen">$12.49</span>'
        with patch("app.backend.next_plugins.amazon.plugin.fetch_public_text", return_value=html):
            result = amazon_plugin.price_check({"providerProductRef": "B09G9HD5XW"}, {})
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("providerProductRef"), "B09G9HD5XW")
        self.assertAlmostEqual(result.get("price"), 12.49)
        self.assertEqual(result.get("currency"), "USD")


class TestKeepaProviderPlugin(unittest.TestCase):
    def test_health_check_needs_configuration_without_key(self):
        result = keepa_plugin.health_check({})
        self.assertEqual(result.get("status"), "needs_configuration")

    def test_price_check_extracts_asin_from_provider_ref(self):
        result = keepa_plugin.price_check(
            {"providerProductRef": "b09g9hd5xw"},
            {"secrets": {"apiKey": "test_keepa"}},
        )
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("providerProductRef"), "B09G9HD5XW")
        self.assertEqual(result.get("source"), "keepa")

    def test_price_check_extracts_asin_from_url(self):
        with patch(
            "app.backend.next_plugins.keepa.plugin.fetch_public_text",
            return_value=json.dumps({"products": [{"stats": {"current": [1500, 1400]}}]}),
        ) as fetch:
            result = keepa_plugin.price_check(
                {"url": "https://www.amazon.nl/dp/B09G9HD5XW?tag=test"},
                {"secrets": {"apiKey": "live_key"}, "settings": {"domainId": "4"}},
            )
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("providerProductRef"), "B09G9HD5XW")
        self.assertAlmostEqual(result.get("price"), 15.00)
        endpoint = urlsplit(fetch.call_args.args[0])
        self.assertEqual(endpoint.hostname, "api.keepa.com")
        self.assertEqual(
            parse_qs(endpoint.query),
            {
                "key": ["live_key"],
                "domain": ["4"],
                "asin": ["B09G9HD5XW"],
                "buybox": ["1"],
                "history": ["0"],
                "stats": ["1"],
            },
        )
        self.assertEqual(fetch.call_args.kwargs["maximum_redirects"], 0)

    def test_public_http_failure_returns_stable_error(self):
        with patch(
            "app.backend.next_plugins.keepa.plugin.fetch_public_text",
            side_effect=PublicHttpError("url_blocked"),
        ):
            result = keepa_plugin.price_check(
                {"providerProductRef": "B09G9HD5XW"},
                {"secrets": {"apiKey": "live_key"}},
            )
        self.assertEqual(result, {"status": "error", "error": "url_blocked"})

    def test_test_mode_does_not_open_network(self):
        with patch("app.backend.next_plugins.keepa.plugin.fetch_public_text") as fetch:
            result = keepa_plugin.price_check(
                {"providerProductRef": "B09G9HD5XW"},
                {"secrets": {"apiKey": "test_keepa"}},
            )
        self.assertEqual(result.get("status"), "ok")
        fetch.assert_not_called()


class TestPriceApiProviderPlugin(unittest.TestCase):
    def test_health_check_needs_configuration_without_key(self):
        result = priceapi_plugin.health_check({})
        self.assertEqual(result.get("status"), "needs_configuration")

    def test_price_check_creates_a_job_and_downloads_its_result(self):
        endpoint = "https://prices.example/v2/jobs"
        download = {"results": [{"success": True, "content": {"price": "1.299,00", "currency": "eur"}}]}
        with patch(
            "app.backend.next_plugins.priceapi.plugin.request_public_text",
            return_value=json.dumps({"job_id": "abc123"}),
        ) as request, patch(
            "app.backend.next_plugins.priceapi.plugin.fetch_public_text",
            side_effect=[json.dumps({"status": "working"}), json.dumps({"status": "finished"}), json.dumps(download)],
        ) as fetch, patch("app.backend.next_plugins.priceapi.plugin.time.sleep"):
            result = priceapi_plugin.price_check(
                {"url": "https://www.amazon.de/dp/B09G9HD5XW"},
                {"secrets": {"apiKey": "live_key"}, "settings": {"endpoint": endpoint}},
            )

        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("price"), 1299.0)
        self.assertEqual(result.get("currency"), "EUR")
        self.assertEqual(request.call_args.args[0], endpoint)
        self.assertEqual(request.call_args.kwargs["maximum_redirects"], 0)
        self.assertEqual(
            parse_qs(request.call_args.kwargs["body"].decode()),
            {
                "token": ["live_key"],
                "source": ["amazon"],
                "country": ["de"],
                "topic": ["product_and_offers"],
                "key": ["id"],
                "values": ["B09G9HD5XW"],
            },
        )
        self.assertEqual(fetch.call_args.args[0], f"{endpoint}/abc123/download?token=live_key")

    def test_a_link_priceapi_cannot_identify_is_not_sent(self):
        with patch("app.backend.next_plugins.priceapi.plugin.request_public_text") as request:
            result = priceapi_plugin.price_check(
                {"url": "https://shop.example/product"}, {"secrets": {"apiKey": "live_key"}}
            )
        self.assertEqual(result.get("status"), "no_match")
        request.assert_not_called()

    def test_public_http_failure_returns_stable_error(self):
        with patch(
            "app.backend.next_plugins.priceapi.plugin.request_public_text",
            side_effect=PublicHttpError("url_blocked"),
        ):
            result = priceapi_plugin.price_check(
                {"providerProductRef": "B09G9HD5XW"},
                {
                    "secrets": {"apiKey": "live_key"},
                    "settings": {"endpoint": "http://127.0.0.1/jobs"},
                },
            )
        self.assertEqual(result, {"status": "error", "error": "url_blocked"})

    def test_test_mode_does_not_open_network(self):
        with patch("app.backend.next_plugins.priceapi.plugin.request_public_text") as request:
            result = priceapi_plugin.price_check(
                {"providerProductRef": "sku-123"},
                {"secrets": {"apiKey": "test_priceapi"}},
            )
        self.assertEqual(result.get("status"), "ok")
        request.assert_not_called()


class TestPriceProviderPluginHardening(unittest.TestCase):
    """Regressions for the price-monitor outage on bol.com and Amazon.

    Two independent defects took the monitor offline. Every scraping plugin
    pinned its own Chrome User-Agent, and Amazon began serving its bot wall to
    Chrome/124 while accepting newer builds. Separately, a plain substring
    block check fired on legitimate product pages, whose footers repeat the
    very boilerplate the check looks for.
    """

    _SCRAPING_PLUGINS = {
        "amazon": amazon_plugin,
        "arrow": arrow_plugin,
        "bol": bol_plugin,
        "zavvi": zavvi_plugin,
    }

    def test_all_scraping_plugins_share_one_user_agent(self):
        for name, module in self._SCRAPING_PLUGINS.items():
            with self.subTest(plugin=name):
                self.assertEqual(module.USER_AGENT, DEFAULT_BROWSER_USER_AGENT)

    def test_block_detection_ignores_full_size_product_pages(self):
        for name, module in self._SCRAPING_PLUGINS.items():
            with self.subTest(plugin=name):
                signature = module.BLOCK_SIGNATURES[0]
                html = "<html>" + ("<div>content</div>" * 8000) + signature + "</html>"
                self.assertGreater(len(html), module.BLOCK_MAX_BYTES)
                self.assertFalse(module._looks_blocked(html))

    def test_block_detection_still_flags_compact_challenge_pages(self):
        for name, module in self._SCRAPING_PLUGINS.items():
            with self.subTest(plugin=name):
                html = "<html><body>" + module.BLOCK_SIGNATURES[0] + "</body></html>"
                self.assertTrue(module._looks_blocked(html))

    def test_extractable_price_wins_over_block_signature(self):
        schema = (
            '<script type="application/ld+json">'
            '{"@type":"Product","offers":{"@type":"Offer","price":"19.99","priceCurrency":"EUR"}}'
            "</script>"
        )
        cases = {
            "bol": (bol_plugin, "https://www.bol.com/nl/nl/p/example/9300000000000/"),
            "zavvi": (zavvi_plugin, "https://www.zavvi.com/blu-ray/example/12345678.html"),
            "arrow": (arrow_plugin, "https://www.arrowfilms.com/product/example"),
        }
        for name, (module, url) in cases.items():
            with self.subTest(plugin=name):
                html = "<html><body>" + module.BLOCK_SIGNATURES[0] + schema + "</body></html>"
                target = f"app.backend.next_plugins.{name}.plugin.fetch_public_text"
                with patch(target, return_value=html):
                    result = module.price_check({"url": url}, {})
                self.assertEqual(result.get("status"), "ok", result)
                self.assertAlmostEqual(result.get("price"), 19.99)

    def test_block_is_reported_when_nothing_could_be_extracted(self):
        cases = {
            "bol": (bol_plugin, "https://www.bol.com/nl/nl/p/example/9300000000000/"),
            "zavvi": (zavvi_plugin, "https://www.zavvi.com/blu-ray/example/12345678.html"),
        }
        for name, (module, url) in cases.items():
            with self.subTest(plugin=name):
                html = "<html><body>" + module.BLOCK_SIGNATURES[0] + "</body></html>"
                target = f"app.backend.next_plugins.{name}.plugin.fetch_public_text"
                with patch(target, return_value=html):
                    result = module.price_check({"url": url}, {})
                self.assertEqual(result.get("status"), "no_match")
                self.assertIn("blocked", result.get("error", "").lower())


if __name__ == "__main__":
    unittest.main()

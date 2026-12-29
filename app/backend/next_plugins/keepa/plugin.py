"""Keepa price-provider plugin (Amazon-focused)."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode, urlparse

try:
    from app.backend.next_public_http import PublicHttpError, fetch_public_text
except ModuleNotFoundError:  # pragma: no cover - direct backend execution
    from next_public_http import PublicHttpError, fetch_public_text


DEFAULT_DOMAIN_ID = 3  # amazon.de
# Keepa's marketplaces. It has none for amazon.nl.
AMAZON_HOST_DOMAIN_IDS = {
    "amazon.com": 1,
    "amazon.co.uk": 2,
    "amazon.de": 3,
    "amazon.fr": 4,
    "amazon.co.jp": 5,
    "amazon.ca": 6,
    "amazon.it": 8,
    "amazon.es": 9,
    "amazon.in": 10,
    "amazon.com.mx": 11,
    "amazon.com.br": 12,
}
DOMAIN_CURRENCIES = {
    1: "USD", 2: "GBP", 3: "EUR", 4: "EUR", 5: "JPY", 6: "CAD",
    8: "EUR", 9: "EUR", 10: "INR", 11: "MXN", 12: "BRL",
}
# Positions in the product's "stats.current" array: Buy Box incl. shipping,
# sold by Amazon, lowest new offer. The list price is not a current price.
CURRENT_PRICE_INDEXES = (18, 0, 1)


def _settings(context: dict[str, Any] | None) -> dict[str, Any]:
    return (context or {}).get("settings") or {}


def _secrets(context: dict[str, Any] | None) -> dict[str, Any]:
    return (context or {}).get("secrets") or {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _api_key(context: dict[str, Any] | None) -> str:
    secrets = _secrets(context)
    return _text(secrets.get("apiKey") or secrets.get("api_key"))


def _domain_id(context: dict[str, Any] | None, url: str = "") -> int | None:
    """The marketplace of the link, else the configured one.

    ``None`` when the link is an Amazon store Keepa does not track.
    """

    host = (urlparse(url).hostname or "").lower()
    host = host[host.find("amazon."):] if "amazon." in host else ""
    if host in AMAZON_HOST_DOMAIN_IDS:
        return AMAZON_HOST_DOMAIN_IDS[host]
    raw = _text(_settings(context).get("domainId") or _settings(context).get("domain_id"))
    try:
        configured = int(raw) if raw else None
    except (TypeError, ValueError):
        configured = None
    # A store Keepa does not track is only answered from another one when the
    # operator chose which.
    if host:
        return configured
    return configured or DEFAULT_DOMAIN_ID


def _extract_asin(payload: dict[str, Any]) -> str:
    from_ref = _text(payload.get("providerProductRef"))
    if re.fullmatch(r"[A-Z0-9]{10}", from_ref.upper()):
        return from_ref.upper()
    url = _text(payload.get("url"))
    patterns = (
        r"/dp/([A-Z0-9]{10})",
        r"/gp/product/([A-Z0-9]{10})",
        r"[?&]asin=([A-Z0-9]{10})",
    )
    for pattern in patterns:
        match = re.search(pattern, url, re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return ""


def _price_from_product(product: dict[str, Any], currency: str = "EUR") -> float | None:
    stats = product.get("stats")
    current = stats.get("current") if isinstance(stats, dict) else None
    if not isinstance(current, list):
        return None
    # Prices are integers in the smallest unit; -1 and -2 mean "none".
    divisor = 1 if currency == "JPY" else 100
    for index in CURRENT_PRICE_INDEXES:
        value = current[index] if index < len(current) else None
        if isinstance(value, int) and value > 0:
            return round(value / divisor, 2)
    return None


def health_check(context=None):
    key = _api_key(context or {})
    if not key:
        return {"status": "needs_configuration", "message": "Configure Keepa API key."}
    if key.startswith("test_"):
        return {"status": "configured", "message": "Keepa test configuration accepted."}
    return {"status": "available", "message": "Keepa configuration present."}


def price_check(payload=None, context=None):
    payload = payload or {}
    context = context or {}
    asin = _extract_asin(payload)
    if not asin:
        return {"status": "no_match", "error": "No ASIN found in providerProductRef or URL."}

    key = _api_key(context)
    if not key:
        return {"status": "not_configured", "error": "Keepa API key is missing."}

    domain_id = _domain_id(context, _text(payload.get("url")))
    if domain_id is None:
        return {"status": "no_match", "error": "Keepa does not track this Amazon store."}
    currency = DOMAIN_CURRENCIES.get(domain_id, "EUR")

    if key.startswith("test_"):
        return {
            "status": "ok",
            "price": 19.99,
            "currency": "EUR",
            "source": "keepa",
            "source_detail": "test-mode",
            "confidence": 0.9,
            "providerProductRef": asin,
        }

    endpoint = "https://api.keepa.com/product?" + urlencode(
        {
            "key": key,
            "domain": domain_id,
            "asin": asin,
            "buybox": 1,
            "history": 0,
            # Without it the response carries no "stats.current".
            "stats": 1,
        }
    )
    try:
        response_text = fetch_public_text(
            endpoint,
            headers={"Accept-Encoding": "gzip"},
            timeout_seconds=15,
            maximum_redirects=0,
        )
    except PublicHttpError as exc:
        return {"status": "error", "error": exc.code}
    data = json.loads(response_text) if response_text else {}
    products = data.get("products") if isinstance(data, dict) else []
    product = products[0] if isinstance(products, list) and products else {}
    price = _price_from_product(product if isinstance(product, dict) else {}, currency)
    if price is None:
        return {"status": "no_match", "error": "Keepa response did not contain a usable current price."}

    return {
        "status": "ok",
        "price": price,
        "currency": currency,
        "source": "keepa",
        "source_detail": asin,
        "confidence": 0.95,
        "providerProductRef": asin,
    }

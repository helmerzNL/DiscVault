"""PriceAPI provider plugin."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlencode, urlparse

try:
    from app.backend.next_public_http import PublicHttpError, fetch_public_text, request_public_text
    from app.backend.next_price_parsing import parse_price
except ModuleNotFoundError:  # pragma: no cover - direct backend execution
    from next_public_http import PublicHttpError, fetch_public_text, request_public_text
    from next_price_parsing import parse_price


DEFAULT_ENDPOINT = "https://api.priceapi.com/v2/jobs"
DEFAULT_COUNTRY = "nl"
# A job runs inside the price check, so the wait is bounded.
POLL_SECONDS = 3
POLL_ATTEMPTS = 8


def _settings(context: dict[str, Any] | None) -> dict[str, Any]:
    return (context or {}).get("settings") or {}


def _secrets(context: dict[str, Any] | None) -> dict[str, Any]:
    return (context or {}).get("secrets") or {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _api_key(context: dict[str, Any] | None) -> str:
    secrets = _secrets(context)
    return _text(secrets.get("apiKey") or secrets.get("api_key"))


def _endpoint(context: dict[str, Any] | None) -> str:
    value = _text(_settings(context).get("endpoint"))
    return value or DEFAULT_ENDPOINT


def _country(context: dict[str, Any] | None) -> str:
    value = _text(_settings(context).get("country")).lower()
    return value or DEFAULT_COUNTRY


def _coerce_price(raw: Any) -> float | None:
    return parse_price(raw)


def _first_price(candidate: Any) -> tuple[float | None, str | None]:
    if isinstance(candidate, dict):
        for key in ("price", "current_price", "sale_price", "min_price", "amount", "value"):
            if key in candidate:
                price = _coerce_price(candidate.get(key))
                if price is not None:
                    currency = _text(
                        candidate.get("currency")
                        or candidate.get("currency_code")
                        or candidate.get("price_currency")
                    ).upper() or None
                    return price, currency
        for nested_key in ("results", "content", "buybox", "result", "data", "product", "offer", "lowest", "current", "prices", "offers", "items"):
            if nested_key in candidate:
                price, currency = _first_price(candidate.get(nested_key))
                if price is not None:
                    return price, currency
    elif isinstance(candidate, list):
        for item in candidate:
            price, currency = _first_price(item)
            if price is not None:
                return price, currency
    return None, None


AMAZON_HOST_COUNTRIES = {
    "amazon.com": "us",
    "amazon.co.uk": "gb",
    "amazon.de": "de",
    "amazon.fr": "fr",
    "amazon.it": "it",
    "amazon.es": "es",
    "amazon.nl": "nl",
}


def _lookup_job(context: dict[str, Any] | None, product_ref: str, product_url: str) -> dict[str, str] | None:
    """The job parameters that identify the product, or ``None``."""

    host = (urlparse(product_url).hostname or "").lower()
    host = host[host.find("amazon."):] if "amazon." in host else ""
    asin_link = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", product_url, re.IGNORECASE)
    asin = ""
    if re.fullmatch(r"B0[A-Z0-9]{8}", product_ref.upper()):
        asin = product_ref.upper()
    elif host and asin_link:
        asin = asin_link.group(1).upper()
    country = AMAZON_HOST_COUNTRIES.get(host) or _country(context)
    if asin:
        key, value = "id", asin
    elif re.fullmatch(r"\d{8}|\d{12,14}", product_ref):
        key, value = "gtin", product_ref
    else:
        return None
    return {
        "source": "amazon",
        "country": country,
        "topic": "product_and_offers",
        "key": key,
        "values": value,
    }


def _run_job(context: dict[str, Any] | None, token: str, job: dict[str, str]) -> Any:
    """Create a job, wait for it and download its results.

    Returns ``None`` when the job is still running after ``POLL_ATTEMPTS``.
    """

    endpoint = _endpoint(context).rstrip("/")
    created = json.loads(
        request_public_text(
            endpoint,
            method="POST",
            body=urlencode({"token": token, **job}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout_seconds=20,
            maximum_redirects=0,
        )
    )
    job_id = _text(created.get("job_id") if isinstance(created, dict) else "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("no job_id")
    query = "?" + urlencode({"token": token})
    for _attempt in range(POLL_ATTEMPTS):
        time.sleep(POLL_SECONDS)
        state = json.loads(
            fetch_public_text(f"{endpoint}/{job_id}{query}", timeout_seconds=10, maximum_redirects=0)
        )
        if _text(state.get("status") if isinstance(state, dict) else "") == "finished":
            return json.loads(
                fetch_public_text(f"{endpoint}/{job_id}/download{query}", timeout_seconds=20)
            )
    return None


def health_check(context=None):
    key = _api_key(context or {})
    if not key:
        return {"status": "needs_configuration", "message": "Configure PriceAPI API key."}
    if key.startswith("test_"):
        return {"status": "configured", "message": "PriceAPI test configuration accepted."}
    return {"status": "available", "message": "PriceAPI configuration present."}


def price_check(payload=None, context=None):
    payload = payload or {}
    context = context or {}
    key = _api_key(context)
    if not key:
        return {"status": "not_configured", "error": "PriceAPI API key is missing."}

    product_ref = _text(payload.get("providerProductRef"))
    product_url = _text(payload.get("url"))
    if not product_ref and not product_url:
        return {"status": "no_match", "error": "Provide providerProductRef or URL for PriceAPI checks."}

    if key.startswith("test_"):
        return {
            "status": "ok",
            "price": 24.99,
            "currency": "EUR",
            "source": "priceapi",
            "source_detail": product_ref or product_url,
            "confidence": 0.85,
            "providerProductRef": product_ref or None,
        }

    job = _lookup_job(context, product_ref, product_url)
    if job is None:
        return {
            "status": "no_match",
            "error": "PriceAPI needs an Amazon product link, an ASIN or a barcode.",
        }
    try:
        data = _run_job(context, key, job)
    except PublicHttpError as exc:
        return {"status": "error", "error": exc.code}
    except ValueError:
        return {"status": "error", "error": "PriceAPI returned an unreadable response."}
    if data is None:
        return {"status": "error", "error": "The PriceAPI job did not finish in time."}

    price, currency = _first_price(data)
    if price is None:
        return {"status": "no_match", "error": "PriceAPI response did not contain a usable current price."}

    return {
        "status": "ok",
        "price": price,
        "currency": currency or "EUR",
        "source": "priceapi",
        "source_detail": product_ref or product_url or "priceapi",
        "confidence": 0.85,
        "providerProductRef": product_ref or None,
    }

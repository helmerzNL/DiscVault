"""Amazon price-provider plugin."""

from __future__ import annotations

import re
from typing import Any

try:
    from ...next_public_http import (
        DEFAULT_BROWSER_USER_AGENT,
        PublicHttpError,
        fetch_public_text,
        public_url_hostname,
    )
    from ...next_price_parsing import extract_schema_org_price, parse_price
except ImportError:  # pragma: no cover - dynamically loaded plugin
    from next_price_parsing import extract_schema_org_price, parse_price
    from next_public_http import (
        DEFAULT_BROWSER_USER_AGENT,
        PublicHttpError,
        fetch_public_text,
        public_url_hostname,
    )


DEFAULT_TIMEOUT = 20
DEFAULT_CURRENCY = "EUR"
DEFAULT_DOMAIN = "www.amazon.nl"
USER_AGENT = DEFAULT_BROWSER_USER_AGENT
BLOCK_SIGNATURES = (
    "robot check",
    "captchacharacters",
    "automated access to amazon data",
    "sorry, we just need to make sure you",
    "/errors/validatecaptcha",
)
# A challenge page is a small standalone document; a real product page is an
# order of magnitude larger and repeats the API-contact sentence in its footer.
BLOCK_MAX_BYTES = 120_000


def _looks_blocked(html: str) -> bool:
    if len(html) > BLOCK_MAX_BYTES:
        return False
    lower_html = html.lower()
    return any(signature in lower_html for signature in BLOCK_SIGNATURES)
PRICE_PATTERNS = (
    r'class=["\'][^"\']*a-offscreen[^"\']*["\'][^>]*>\s*([^<]{2,30})\s*<',
    r'id=["\']priceblock_ourprice["\'][^>]*>\s*([^<]{2,20})\s*<',
    r'id=["\']priceblock_dealprice["\'][^>]*>\s*([^<]{2,20})\s*<',
    r'id=["\']priceblock_saleprice["\'][^>]*>\s*([^<]{2,20})\s*<',
    r'class=["\'][^"\']*a-price-whole[^"\']*["\'][^>]*>\s*([\d.,]*\d).*?'
    r'class=["\'][^"\']*a-price-fraction[^"\']*["\'][^>]*>\s*(\d+)',
)


def _settings(context: dict[str, Any] | None) -> dict[str, Any]:
    return (context or {}).get("settings") or {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _timeout_seconds(context: dict[str, Any] | None) -> int:
    raw = _text(_settings(context).get("timeoutSeconds") or _settings(context).get("timeout_seconds"))
    try:
        value = int(raw) if raw else DEFAULT_TIMEOUT
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT
    return max(5, min(45, value))


def _fallback_currency(context: dict[str, Any] | None) -> str:
    value = _text(_settings(context).get("currency")).upper()
    return value or DEFAULT_CURRENCY


def _default_domain(context: dict[str, Any] | None) -> str:
    value = _text(_settings(context).get("defaultDomain") or _settings(context).get("default_domain")).lower()
    return value or DEFAULT_DOMAIN


def _extract_asin(value: Any) -> str:
    text = _text(value).upper()
    if re.fullmatch(r"[A-Z0-9]{10}", text):
        return text
    patterns = (
        r"/dp/([A-Z0-9]{10})",
        r"/gp/product/([A-Z0-9]{10})",
        r"/exec/obidos/(?:ASIN/)?([A-Z0-9]{10})",
        r"[?&]asin=([A-Z0-9]{10})",
        r"/(B0[A-Z0-9]{8}|\d{9}[\dX])(?:[/?]|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return ""


def _product_url(payload: dict[str, Any], context: dict[str, Any] | None = None) -> tuple[str, str]:
    direct = _text(payload.get("url"))
    asin_from_ref = _extract_asin(payload.get("providerProductRef"))
    asin = asin_from_ref or _extract_asin(direct)
    if asin:
        # Keep the marketplace of the link; the default is for a bare ASIN.
        domain = _default_domain(context)
        for link in (direct, _text(payload.get("providerProductRef"))):
            if link.startswith(("https://", "http://")):
                hostname = public_url_hostname(link)
                if "amazon." in hostname:
                    domain = hostname
                    break
        return f"https://{domain}/dp/{asin}", asin
    if direct.startswith("https://") or direct.startswith("http://"):
        return direct, ""
    return "", ""


def _coerce_price(raw: Any) -> float | None:
    return parse_price(raw)


def _currency_from_text(text: str, fallback: str = "EUR") -> str:
    if "€" in text:
        return "EUR"
    if "£" in text:
        return "GBP"
    if "$" in text:
        return "USD"
    upper = text.upper()
    for code in ("EUR", "GBP", "USD"):
        if code in upper:
            return code
    return fallback


def _extract_from_schema_org(html: str) -> tuple[float | None, str | None]:
    return extract_schema_org_price(html)


def _extract_amazon_price(html: str, fallback_currency: str) -> tuple[float | None, str | None]:
    for pattern in PRICE_PATTERNS:
        try:
            match = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
        except re.error:
            continue
        if not match:
            continue
        groups = [group for group in match.groups() if group and group.strip()]
        if not groups:
            continue
        if len(groups) >= 2 and re.fullmatch(r"[\d.,]+", groups[0]) and re.fullmatch(r"\d+", groups[1]):
            raw_text = f"{re.sub(r'[.,]', '', groups[0])}.{groups[1]}"
        else:
            raw_text = groups[0]
        price = _coerce_price(raw_text)
        if price is not None:
            return price, _currency_from_text(raw_text, fallback_currency)
    return _extract_from_schema_org(html)


def health_check(context=None):
    return {
        "status": "available",
        "message": "Amazon provider is ready. Configure optional fallback currency/timeout if needed.",
    }


def price_check(payload=None, context=None):
    payload = payload or {}
    context = context or {}
    url, asin = _product_url(payload, context)
    if not url:
        return {"status": "no_match", "error": "Provide an Amazon product URL or ASIN in providerProductRef."}
    if "amazon." not in public_url_hostname(url):
        return {"status": "no_match", "error": "URL is not an Amazon product URL."}

    try:
        html = fetch_public_text(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-GB,en;q=0.9,nl;q=0.8",
                "Accept-Encoding": "gzip, deflate",
            },
            timeout_seconds=_timeout_seconds(context),
        )
    except PublicHttpError as exc:
        return {"status": "error", "error": exc.code}

    # Extract first: a page that yields a price was obviously not a challenge
    # page, so block detection can never discard a good result.
    price, currency = _extract_amazon_price(html, _fallback_currency(context))
    if price is None:
        if _looks_blocked(html):
            return {"status": "no_match", "error": "Amazon blocked the request (bot/challenge page)."}
        return {"status": "no_match", "error": "No usable Amazon price found in the product page."}

    return {
        "status": "ok",
        "price": price,
        "currency": currency or _fallback_currency(context),
        "source": "amazon",
        "source_detail": asin or url,
        "confidence": 0.7,
        "providerProductRef": asin or None,
    }

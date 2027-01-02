"""Price parsing shared by the price-alert sweep and the shop price plugins."""

from __future__ import annotations

import json
import re
from typing import Any

# A number as shops print it, thousands separators included.
PRICE_NUMBER_PATTERN = r"\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?"

# Nested products whose price is never the price of the page's own product.
_UNRELATED_SCHEMA_KEYS = {
    "isRelatedTo",
    "isSimilarTo",
    "isAccessoryOrSparePartFor",
    "isConsumableFor",
    "shippingDetails",
}


def parse_price(value: Any) -> float | None:
    """A positive price from a number or a shop's text, or ``None``.

    When both "." and "," occur, the last one is the decimal mark. A single
    separator followed by exactly three digits is a thousands separator
    ("1.299", "1,299"), unless the part before it is zero.
    """

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return round(number, 2) if 0 < number < float("inf") else None
    text = re.sub(r"[^\d.,]", "", str(value))
    text = text.rstrip(".,")
    if not re.match(r"[.,]\d{1,2}$", text):
        text = text.lstrip(".,")
    if not any(char.isdigit() for char in text):
        return None
    dot, comma = text.rfind("."), text.rfind(",")
    if dot >= 0 and comma >= 0:
        decimal = "." if dot > comma else ","
        thousands = "," if decimal == "." else "."
        text = text.replace(thousands, "").replace(decimal, ".")
    elif dot >= 0 or comma >= 0:
        separator = "." if dot >= 0 else ","
        head, *rest = text.split(separator)
        if len(rest) > 1 or (len(rest[0]) == 3 and head.strip("0")):
            text = text.replace(separator, "")
        else:
            text = text.replace(separator, ".")
    try:
        number = float(text)
    except ValueError:
        return None
    return round(number, 2) if number > 0 else None


def schema_org_price(document: Any) -> tuple[float | None, str | None]:
    """The first price of a JSON-LD document, in document order, offers first."""

    stack: list[Any] = [document]
    seen = 0
    while stack and seen < 10_000:
        current = stack.pop()
        seen += 1
        if isinstance(current, dict):
            price = parse_price(current.get("price", current.get("Price")))
            if price is not None:
                currency = str(current.get("priceCurrency") or current.get("PriceCurrency") or "")
                return price, currency.strip().upper() or None
            offer_keys = [key for key in current if key.lower() == "offers"]
            keys = offer_keys + [
                key for key in current if key not in offer_keys and key not in _UNRELATED_SCHEMA_KEYS
            ]
            # Reversed, because the stack hands out the last one first.
            stack.extend(current[key] for key in reversed(keys) if isinstance(current[key], (dict, list)))
        elif isinstance(current, list):
            stack.extend(item for item in reversed(current) if isinstance(item, (dict, list)))
    return None, None


def extract_schema_org_price(html: str) -> tuple[float | None, str | None]:
    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.DOTALL | re.IGNORECASE,
    ):
        try:
            data = json.loads(match.group(1).strip())
        except (TypeError, ValueError):
            continue
        price, currency = schema_org_price(data)
        if price is not None:
            return price, currency
    return None, None

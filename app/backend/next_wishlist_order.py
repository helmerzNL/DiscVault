"""A wish that has been ordered: shop, price and expected date.

Ordered is a state of a wish, so it counts as nothing until the disc arrives.
The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md §4.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from flask import request

_PRICE = re.compile(r"^\d{1,7}([.,]\d{1,2})?$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class OrderError(ValueError):
    """The request is not an order this server can store."""


def parse_order(body: dict[str, Any]) -> dict[str, Any] | None:
    """The columns of one order, or None to say the wish is not ordered."""
    if body.get("ordered") is False:
        return None
    shop = " ".join(str(body.get("shop") or "").split())[:200] or None
    price_text = str(body.get("price") if body.get("price") is not None else "").strip()
    price = None
    currency = None
    if price_text:
        if not _PRICE.match(price_text):
            raise OrderError("price must be a number, for example 12.99")
        price = Decimal(price_text.replace(",", "."))
        currency = str(body.get("currency") or "EUR").strip().upper()
        if not _CURRENCY.match(currency):
            raise OrderError("currency must be a three letter code")
    expected_text = str(body.get("expectedDate") or "").strip()
    expected = None
    if expected_text:
        try:
            expected = date.fromisoformat(expected_text)
        except ValueError as exc:
            raise OrderError("expectedDate must be a date (YYYY-MM-DD)") from exc
    return {"order_shop": shop, "order_price": price, "order_currency": currency, "expected_date": expected}


def order_entity(row: dict[str, Any]) -> dict[str, Any] | None:
    if not row.get("ordered_at"):
        return None
    price = row.get("order_price")
    expected = row.get("expected_date")
    return {
        "orderedAt": row.get("ordered_at"),
        "shop": row.get("order_shop"),
        "price": float(price) if price is not None else None,
        "currency": row.get("order_currency"),
        "expectedDate": expected.isoformat() if expected else None,
    }


def register_wishlist_order_routes(flask_app, *, connect, api) -> None:
    @flask_app.put("/api/next/lists/wishlist/<item_id>/order")
    def set_wishlist_order(item_id: str):
        item_uuid = api.parse_uuid(item_id, "itemId")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise api.NextApiError("Order request body must be an object", 400)
        try:
            order = parse_order(body)
        except OrderError as exc:
            raise api.NextApiError(str(exc), 422) from exc
        with connect() as conn:
            actor = api.require_next_permission(conn, "watchlist.manage")
            user_id = actor.get("id")
            values = order or {"order_shop": None, "order_price": None, "order_currency": None, "expected_date": None}
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE wishlist_items
                        SET ordered_at = CASE WHEN %(ordered)s THEN COALESCE(ordered_at, now()) END,
                            order_shop = %(order_shop)s, order_price = %(order_price)s,
                            order_currency = %(order_currency)s, expected_date = %(expected_date)s
                        WHERE user_id = %(user)s AND id = %(item)s AND acquired_at IS NULL
                        """,
                        {**values, "ordered": order is not None, "user": user_id, "item": item_uuid},
                    )
                    updated = int(cur.rowcount or 0)
                if not updated:
                    raise api.NextApiError("Wishlist entry not found", 404)
                api.emit_wishlist_change(conn, user_id, item_uuid, operation="upsert")
                api.audit_event(
                    conn,
                    event_type="wishlist.ordered" if order else "wishlist.order_cancelled",
                    category="personal",
                    actor=actor,
                    target_type="wishlist_item",
                    target_id=item_uuid,
                    summary="Marked wishlist entry as ordered" if order else "Cancelled an order",
                    metadata={},
                )
            return api.response({"status": "ok", "entry": api.wishlist_sync_entity(conn, user_id, item_uuid)})

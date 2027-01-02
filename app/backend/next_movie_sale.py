"""For sale and sold.

For sale is a label on a film that is still owned. Selling removes the film and
keeps what it was, with the date and the proceeds, on a list of its own.
The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md §4.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from flask import request

try:  # pragma: no cover - package import for tests and local tooling
    from .next_wishlist_order import OrderError, parse_order
except ImportError:  # pragma: no cover - direct module execution
    from next_wishlist_order import OrderError, parse_order

EDIT_PERMISSIONS = ("collection.edit_all", "collection.edit_own", "collection.edit_group")
DELETE_PERMISSIONS = ("collection.delete_all", "collection.delete_own", "collection.delete_group")


class SaleError(ValueError):
    """The request is not a sale this server can store."""


def parse_sale(body: dict[str, Any], today: date) -> dict[str, Any]:
    """Date and proceeds of one sale. Proceeds may be unknown, the date is today."""
    try:
        money = parse_order({"price": body.get("proceeds"), "currency": body.get("currency")})
    except OrderError as exc:
        raise SaleError(str(exc).replace("price", "proceeds")) from exc
    text = str(body.get("soldOn") or "").strip()
    try:
        sold_on = date.fromisoformat(text) if text else today
    except ValueError as exc:
        raise SaleError("soldOn must be a date (YYYY-MM-DD)") from exc
    return {"sold_on": sold_on, "proceeds": money["order_price"], "proceeds_currency": money["order_currency"]}


def _money(value: Any) -> float | None:
    return float(value) if value is not None else None


def sold_entity(row: dict[str, Any]) -> dict[str, Any]:
    purchase_date = row.get("purchase_date")
    return {
        "id": str(row.get("id")),
        "title": row.get("title"),
        "year": row.get("year"),
        "format": row.get("format"),
        "edition": row.get("edition"),
        "barcode": row.get("barcode"),
        "purchaseDate": purchase_date.isoformat() if purchase_date else None,
        "purchasePrice": _money(row.get("purchase_price")),
        "purchaseCurrency": row.get("purchase_currency"),
        "soldOn": row["sold_on"].isoformat(),
        "proceeds": _money(row.get("proceeds")),
        "currency": row.get("proceeds_currency"),
    }


def register_movie_sale_routes(flask_app, *, connect, api) -> None:
    def _movie(conn, actor, movie_id: str, allowed, permission: str):
        movie_uuid = api.parse_uuid(movie_id, "movieId")
        movie = api.movie_entity(conn, movie_uuid) if movie_uuid else None
        if not movie:
            raise api.NextApiError("Movie not found", 404)
        if not allowed(conn, actor, movie):
            raise api.NextApiError(f"Permission required: {permission}", 403)
        return movie_uuid

    @flask_app.put("/api/next/movies/<movie_id>/for-sale")
    def set_for_sale(movie_id: str):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("forSale"), bool):
            raise api.NextApiError("forSale must be true or false", 422)
        with connect() as conn:
            actor = api.require_any_next_permission(conn, EDIT_PERMISSIONS)
            movie_uuid = _movie(conn, actor, movie_id, api.actor_can_edit_visible_movie, "collection.edit_all")
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE movies SET for_sale_at = CASE WHEN %s THEN COALESCE(for_sale_at, now()) END"
                        " WHERE id = %s",
                        (body["forSale"], movie_uuid),
                    )
            return api.response({"status": "ok", "forSale": body["forSale"]})

    @flask_app.post("/api/next/movies/<movie_id>/sell")
    def sell_movie(movie_id: str):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise api.NextApiError("Sale request body must be an object", 400)
        try:
            sale = parse_sale(body, date.today())
        except SaleError as exc:
            raise api.NextApiError(str(exc), 422) from exc
        with connect() as conn:
            actor = api.require_any_next_permission(conn, DELETE_PERMISSIONS)
            movie_uuid = _movie(conn, actor, movie_id, api.actor_can_delete_visible_movie, "collection.delete_all")
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO sold_copies (user_id, title, year, format, edition, barcode,
                            purchase_date, purchase_price, purchase_currency, sold_on, proceeds, proceeds_currency)
                        SELECT %(user)s, title, year, format, edition, barcode,
                            purchase_date, purchase_price, purchase_price_currency,
                            %(sold_on)s, %(proceeds)s, %(proceeds_currency)s
                        FROM movies WHERE id = %(movie)s
                        RETURNING *
                        """,
                        {**sale, "user": actor.get("id"), "movie": movie_uuid},
                    )
                    sold = cur.fetchone()
                if not sold:
                    raise api.NextApiError("Movie not found", 404)
                deleted = api.remove_movie(conn, actor, movie_uuid)
            api.capture_collection_value_snapshot(conn, actor)
            return api.response(
                {"status": "ok", "movieId": str(movie_uuid), "deleted": deleted, "sold": sold_entity(sold)}
            )

    @flask_app.get("/api/next/lists/sale")
    def sale_lists():
        with connect() as conn:
            actor = api.require_next_permission(conn, "watchlist.manage")
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM sold_copies WHERE user_id = %s ORDER BY sold_on DESC, created_at DESC",
                            (actor.get("id"),))
                sold = [sold_entity(row) for row in cur.fetchall()]
                cur.execute(
                    "SELECT id, title, year, format, edition FROM movies"
                    " WHERE for_sale_at IS NOT NULL AND deleted_at IS NULL ORDER BY for_sale_at DESC"
                )
                rows = cur.fetchall()
            for_sale = [
                {"movieId": str(row["id"]), "title": row["title"], "year": row["year"],
                 "format": row["format"], "edition": row["edition"]}
                for row in rows
                if api.actor_can_view_movie(conn, actor, row["id"])
            ]
            return api.response({"status": "ok", "forSale": for_sale, "sold": sold})

    @flask_app.delete("/api/next/lists/sold/<item_id>")
    def remove_sold(item_id: str):
        item_uuid = api.parse_uuid(item_id, "itemId")
        with connect() as conn:
            actor = api.require_next_permission(conn, "watchlist.manage")
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM sold_copies WHERE user_id = %s AND id = %s", (actor.get("id"), item_uuid))
                    removed = int(cur.rowcount or 0)
            return api.response({"status": "ok", "deleted": removed})

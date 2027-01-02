"""What was paid for a disc, when, and where.

`movies.purchase_date` and `movies.purchase_price` are old columns that only an
import ever filled. This module is what lets a person enter them, name the shop,
and see what they spent per month and per year.

Three rules shape it.

**The shop list is the user's own, and a rename is one write.** A shop is a row
in `purchase_places`; a movie points at it. Renaming "Amazon Nederland" to
"Amazon NL" therefore changes every film at once, and renaming one shop to the
name of another *merges* them -- the alternative, refusing with "already
exists", leaves the user holding two shops they just said were one.

**A shop is created by being used.** There is no "add shop" step: saving a film
with a name the list does not know adds it. Using a shop moves it to the front
of the list, which is the whole ordering rule.

**Money is reported in the unit it was entered in.** The totals are buckets per
currency; nothing is converted here and an amount with no currency stays in its
own bucket (``""``). The page converts for display with the same rates it uses
everywhere else, so two views of the same money cannot disagree.

Purchase date and price are sync columns, so a change emits a movie delta. The
shop and the price currency are not on the sync payload yet: that is a contract
change and belongs to the mobile work, not to this module.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from flask import request


MAX_PLACE_NAME = 120
MAX_PRICE = Decimal("99999999.99")
GROUPINGS = {"month": "YYYY-MM", "year": "YYYY"}
_FIELD_KEYS = {
    "date": ("purchaseDate", "purchase_date"),
    "price": ("purchasePrice", "purchase_price"),
    "currency": ("purchasePriceCurrency", "purchase_price_currency"),
    "place": ("purchasePlace", "purchase_place"),
}


def place_name_key(name: str) -> str:
    """The form two spellings of one shop share."""
    folded = unicodedata.normalize("NFKC", str(name or "")).casefold()
    return re.sub(r"\s+", " ", folded).strip()


def clean_place_name(value: Any) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()


def _present(body: dict[str, Any], field: str) -> bool:
    return any(key in body for key in _FIELD_KEYS[field])


def _raw(body: dict[str, Any], field: str) -> Any:
    return next(body[key] for key in _FIELD_KEYS[field] if key in body)


def place_entity(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": str(row.get("id")),
        "name": row.get("name"),
        "movieCount": int(row.get("movie_count") or 0),
        "lastUsedAt": row.get("last_used_at"),
    }


def list_places(
    conn, *, movie_where: str = "m.deleted_at IS NULL", movie_params: tuple[Any, ...] | list[Any] = ()
) -> list[dict[str, Any]]:
    """Every shop, each counting the films ``movie_where`` lets through."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.id, p.name, p.last_used_at, COUNT(m.id)::int AS movie_count
            FROM purchase_places p
            LEFT JOIN movies m ON m.purchase_place_id = p.id AND {movie_where}
            GROUP BY p.id
            ORDER BY p.last_used_at DESC, p.name
            """,
            list(movie_params),
        )
        return [place_entity(row) for row in cur.fetchall()]


def use_place(cur, name: str) -> UUID:
    """The id of the shop called ``name``, created if new, and moved to the front."""
    cur.execute(
        """
        INSERT INTO purchase_places (name, name_key)
        VALUES (%s, %s)
        ON CONFLICT (name_key) DO UPDATE SET last_used_at = now()
        RETURNING id
        """,
        (name, place_name_key(name)),
    )
    return cur.fetchone()["id"]


def movie_purchase_entity(conn, movie_id: UUID) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT m.purchase_date, m.purchase_price, m.purchase_price_currency,
                   p.id AS place_id, p.name AS place_name
            FROM movies m
            LEFT JOIN purchase_places p ON p.id = m.purchase_place_id
            WHERE m.id=%s
            """,
            (movie_id,),
        )
        row = cur.fetchone() or {}
    price = row.get("purchase_price")
    return {
        "date": row.get("purchase_date"),
        "price": None if price is None else str(price),
        "currency": row.get("purchase_price_currency"),
        "place": {"id": str(row["place_id"]), "name": row.get("place_name")} if row.get("place_id") else None,
    }


def purchase_totals(conn, *, movie_where: str, movie_params: list[Any], group_by: str) -> dict[str, Any]:
    """Spending per period and per shop over the films the actor may see."""
    pattern = GROUPINGS[group_by]

    def rows(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() or []

    def fold(found: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        out: dict[Any, dict[str, Any]] = {}
        for row in found:
            entry = out.setdefault(row[key], {key: row[key], "count": 0, "pricedCount": 0, "byCurrency": {}})
            entry["count"] += int(row.get("count") or 0)
            entry["pricedCount"] += int(row.get("priced") or 0)
            if row.get("amount") is not None:
                entry["byCurrency"][row.get("currency") or ""] = str(row["amount"])
        return list(out.values())

    currency = "COALESCE(NULLIF(TRIM(UPPER(m.purchase_price_currency)), ''), '')"
    periods = fold(
        rows(
            f"""
            SELECT to_char(m.purchase_date, '{pattern}') AS period, {currency} AS currency,
                   SUM(m.purchase_price) AS amount, COUNT(*)::int AS count,
                   COUNT(m.purchase_price)::int AS priced
            FROM movies m
            WHERE {movie_where} AND m.purchase_date IS NOT NULL
            GROUP BY 1, 2
            ORDER BY 1
            """,
            list(movie_params),
        ),
        "period",
    )
    places = fold(
        rows(
            f"""
            SELECT COALESCE(p.name, '') AS place, {currency} AS currency,
                   SUM(m.purchase_price) AS amount, COUNT(*)::int AS count,
                   COUNT(m.purchase_price)::int AS priced
            FROM movies m
            LEFT JOIN purchase_places p ON p.id = m.purchase_place_id
            WHERE {movie_where} AND (m.purchase_price IS NOT NULL OR m.purchase_place_id IS NOT NULL)
            GROUP BY 1, 2
            ORDER BY 1
            """,
            list(movie_params),
        ),
        "place",
    )
    # A price with no date cannot go on a timeline. Saying how much that is
    # keeps the chart honest about what it leaves out.
    undated = fold(
        rows(
            f"""
            SELECT 'undated' AS bucket, {currency} AS currency, SUM(m.purchase_price) AS amount,
                   COUNT(*)::int AS count, COUNT(m.purchase_price)::int AS priced
            FROM movies m
            WHERE {movie_where} AND m.purchase_date IS NULL AND m.purchase_price IS NOT NULL
            GROUP BY 1, 2
            """,
            list(movie_params),
        ),
        "bucket",
    )
    return {
        "groupBy": group_by,
        "periods": periods,
        "places": places,
        "undated": {key: value for key, value in (undated[0] if undated else {"count": 0, "pricedCount": 0, "byCurrency": {}}).items() if key != "bucket"},
    }


def require_films_editable(conn, cur, place_ids: list[UUID], *, actor: dict[str, Any], api) -> None:
    """A change to a shop reaches its films, so the actor must be able to edit each.

    Deleted films count: they can be restored, and they still name the shop.
    """
    cur.execute("SELECT id, owner_id FROM movies WHERE purchase_place_id = ANY(%s)", (place_ids,))
    for movie in cur.fetchall():
        if not api.sync_access.can_edit_movie(api, conn, actor, movie):
            raise api.NextApiError("Permission required: collection.edit_all", 403)


def rename_place(conn, place_id: UUID, name: str, *, actor: dict[str, Any], api) -> dict[str, Any]:
    """Rename a shop; onto the name of another shop, the two become one."""
    name = clean_place_name(name)
    if not name:
        raise api.NextApiError("A name is required", 400)
    if len(name) > MAX_PLACE_NAME:
        raise api.NextApiError(f"name must be {MAX_PLACE_NAME} characters or fewer", 400)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM purchase_places WHERE id=%s FOR UPDATE", (place_id,))
            current = cur.fetchone()
            if not current:
                raise api.NextApiError("Purchase place not found", 404)
            cur.execute(
                "SELECT id, name FROM purchase_places WHERE name_key=%s AND id<>%s FOR UPDATE",
                (place_name_key(name), place_id),
            )
            other = cur.fetchone()
            # A merge also respells the other shop when the name differs.
            affected = [place_id, other["id"]] if other and other["name"] != name else [place_id]
            require_films_editable(conn, cur, affected, actor=actor, api=api)
            if other:
                cur.execute(
                    "UPDATE movies SET purchase_place_id=%s WHERE purchase_place_id=%s",
                    (other["id"], place_id),
                )
                cur.execute("DELETE FROM purchase_places WHERE id=%s", (place_id,))
                cur.execute("UPDATE purchase_places SET name=%s WHERE id=%s", (name, other["id"]))
            else:
                cur.execute(
                    "UPDATE purchase_places SET name=%s, name_key=%s WHERE id=%s",
                    (name, place_name_key(name), place_id),
                )
    return {"merged": bool(other), "from": current["name"], "to": name}


def delete_place(conn, place_id: UUID, *, actor: dict[str, Any], api) -> str:
    """Remove a shop. Films keep their date and price (ON DELETE SET NULL)."""
    with conn.transaction():
        with conn.cursor() as cur:
            # The lock keeps another film from taking the shop after the check.
            cur.execute("SELECT name FROM purchase_places WHERE id=%s FOR UPDATE", (place_id,))
            current = cur.fetchone()
            if not current:
                raise api.NextApiError("Purchase place not found", 404)
            require_films_editable(conn, cur, [place_id], actor=actor, api=api)
            cur.execute("DELETE FROM purchase_places WHERE id=%s", (place_id,))
    return current["name"]


def parse_purchase_update(body: dict[str, Any], *, api) -> tuple[dict[str, Any], str | None]:
    """Column updates and, when the body names one, the shop (``""`` clears it).

    Only what the body mentions is touched: a client that sends the date alone
    must not blank the price.
    """
    updates: dict[str, Any] = {}
    if _present(body, "date"):
        updates["purchase_date"] = api.parse_optional_date(_raw(body, "date"), "purchaseDate")
    if _present(body, "price"):
        text = api.clean_text(_raw(body, "price"))
        if not text:
            updates["purchase_price"] = None
        else:
            try:
                price = Decimal(text.replace(",", "."))
            except InvalidOperation:
                raise api.NextApiError("purchasePrice must be a number", 400)
            if not price.is_finite() or price < 0 or price > MAX_PRICE:
                raise api.NextApiError("purchasePrice must be a number", 400)
            updates["purchase_price"] = price.quantize(Decimal("0.01"))
    if _present(body, "currency"):
        code = (api.clean_text(_raw(body, "currency")) or "").upper()
        if code and not re.fullmatch(r"[A-Z]{3}", code):
            raise api.NextApiError("purchasePriceCurrency must be a three-letter ISO 4217 code", 400)
        updates["purchase_price_currency"] = code or None
    place_name = None
    if _present(body, "place"):
        place_name = clean_place_name(_raw(body, "place"))
        if len(place_name) > MAX_PLACE_NAME:
            raise api.NextApiError(f"purchasePlace must be {MAX_PLACE_NAME} characters or fewer", 400)
    return updates, place_name


def write_movie_purchase(conn, movie_id: UUID, updates: dict[str, Any], place_name: str | None) -> bool:
    updates = dict(updates)
    with conn.transaction():
        with conn.cursor() as cur:
            if place_name is not None:
                updates["purchase_place_id"] = use_place(cur, place_name) if place_name else None
            if updates:
                assignments = ", ".join(f"{column}=%s" for column in updates)
                cur.execute(
                    f"UPDATE movies SET {assignments}, updated_at=now() WHERE id=%s",
                    [*updates.values(), movie_id],
                )
    return bool(updates)


def register_purchase_routes(flask_app, *, connect, api) -> None:
    def edit_actor(conn):
        return api.require_any_next_permission(conn, api.sync_access.MOVIE_EDIT_PERMISSIONS)

    def available(conn) -> bool:
        return api.table_exists(conn, "purchase_places")

    def visible_places(conn, actor) -> list[dict[str, Any]]:
        where, params = api.visible_movie_where_sql(conn, actor, "m")
        return list_places(conn, movie_where=where, movie_params=params)

    def json_body() -> dict[str, Any]:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise api.NextApiError("Request body must be an object", 400)
        return body

    @flask_app.get("/api/next/purchase-places")
    def purchase_places_list():
        with connect() as conn:
            actor = api.require_next_permission(conn, "watchlist.manage")
            places = visible_places(conn, actor) if available(conn) else []
            return api.response({"status": "ok", "places": places})

    @flask_app.patch("/api/next/purchase-places/<place_id>")
    def purchase_place_rename(place_id: str):
        place_uuid = api.parse_uuid(place_id, "placeId")
        body = json_body()
        with connect() as conn:
            actor = edit_actor(conn)
            if not available(conn):
                raise api.NextApiError("Purchase places are not available", 503)
            result = rename_place(conn, place_uuid, body.get("name"), actor=actor, api=api)
            api.audit_event(
                conn,
                event_type="purchase_place.merged" if result["merged"] else "purchase_place.renamed",
                category="collection",
                actor=actor,
                target_type="purchase_place",
                target_id=place_uuid,
                summary="Merged purchase place" if result["merged"] else "Renamed purchase place",
                metadata={"from": result["from"], "to": result["to"]},
            )
            return api.response({"status": "ok", "merged": result["merged"], "places": visible_places(conn, actor)})

    @flask_app.delete("/api/next/purchase-places/<place_id>")
    def purchase_place_delete(place_id: str):
        place_uuid = api.parse_uuid(place_id, "placeId")
        with connect() as conn:
            actor = edit_actor(conn)
            if not available(conn):
                raise api.NextApiError("Purchase places are not available", 503)
            name = delete_place(conn, place_uuid, actor=actor, api=api)
            api.audit_event(
                conn,
                event_type="purchase_place.deleted",
                category="collection",
                actor=actor,
                target_type="purchase_place",
                target_id=place_uuid,
                summary="Deleted purchase place",
                metadata={"name": name},
            )
            return api.response({"status": "ok", "places": visible_places(conn, actor)})

    @flask_app.put("/api/next/movies/<movie_id>/purchase")
    def movie_purchase_update(movie_id: str):
        movie_uuid = api.parse_uuid(movie_id, "movieId")
        updates, place_name = parse_purchase_update(json_body(), api=api)
        with connect() as conn:
            actor = edit_actor(conn)
            if not available(conn):
                raise api.NextApiError("Purchase details are not available", 503)
            existing = api.movie_entity(conn, movie_uuid)
            if not existing:
                raise api.NextApiError("Movie not found", 404)
            if not api.actor_can_edit_visible_movie(conn, actor, existing):
                raise api.NextApiError("Permission required: collection.edit_all", 403)
            if write_movie_purchase(conn, movie_uuid, updates, place_name):
                # Date and price are on the sync payload.
                api.emit_movie_change(conn, movie_uuid)
            return api.response(
                {"status": "ok", "purchase": movie_purchase_entity(conn, movie_uuid), "places": visible_places(conn, actor)}
            )

    @flask_app.get("/api/next/stats/purchases")
    def purchase_stats():
        group_by = api.clean_text(request.args.get("groupBy")) or "month"
        if group_by not in GROUPINGS:
            raise api.NextApiError("groupBy must be month or year", 400)
        with connect() as conn:
            actor = api.require_next_permission(conn, "watchlist.manage")
            if not available(conn):
                return api.response({"status": "ok", "groupBy": group_by, "periods": [], "places": [], "undated": {}})
            where, params = api.visible_movie_where_sql(conn, actor, "m")
            return api.response(
                {"status": "ok", **purchase_totals(conn, movie_where=where, movie_params=params, group_by=group_by)}
            )

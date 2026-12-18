"""Paged library data routes for the DiscVault Next backend.

The Library used to receive a single, hard-capped snapshot of 200 movies. This
module exposes a paged endpoint so the frontend can hydrate the full library in
background chunks instead, which is a prerequisite for exporting "all movies".
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import Flask, request

try:  # pragma: no cover - exercised indirectly by both layouts
    from .next_common import NextApiError, response
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_common import NextApiError, response


DEFAULT_PAGE_SIZE = 200
# Above the CHUNK_SIZE that library-paging.js requests (500). When the two are equal
# the clamp in parse_page_params() sits exactly on the client's request, so raising
# the client chunk size alone silently has no effect.
MAX_PAGE_SIZE = 1000


Viewer = dict[str, Any] | None
MovieRows = list[dict[str, Any]]


def parse_page_params(args: Any) -> tuple[int, int]:
    """Return a sanitised ``(limit, offset)`` pair from query arguments."""
    raw_limit = (args.get("limit") or "").strip()
    raw_offset = (args.get("offset") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_PAGE_SIZE
    except ValueError:
        raise NextApiError("limit must be an integer", 400) from None
    try:
        offset = int(raw_offset) if raw_offset else 0
    except ValueError:
        raise NextApiError("offset must be an integer", 400) from None
    if limit < 1:
        raise NextApiError("limit must be greater than zero", 400)
    if offset < 0:
        raise NextApiError("offset must not be negative", 400)
    return min(limit, MAX_PAGE_SIZE), offset


def library_movie_page(
    conn, *, user: Viewer, limit: int, offset: int,
    count_movies: Callable[..., int],
    preview_movies: Callable[..., MovieRows],
    enrich_movies: Callable[[Any, MovieRows, Viewer], MovieRows],
) -> dict[str, Any]:
    """Build one page of library movies plus the paging metadata.

    The rows go through the same enrichment helper as the first-paint snapshot,
    deliberately rather than by listing the steps again here: a page is the rest
    of the very same list, and a row that arrives shaped differently depending on
    which side of offset 200 it fell on is a bug the client cannot repair.
    """
    total = count_movies(conn, actor=user)
    items = preview_movies(conn, limit=limit, offset=offset, actor=user)
    items = enrich_movies(conn, items, user)
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "hasMore": offset + len(items) < total,
    }


def register_next_library_data_routes(
    flask_app: Flask, *, connect,
    resolve_viewer: Callable[[Any], tuple[bool, Viewer]],
    count_movies: Callable[..., int],
    preview_movies: Callable[..., MovieRows],
    enrich_movies: Callable[[Any, MovieRows, Viewer], MovieRows],
) -> None:
    @flask_app.get("/api/next/collection/movies")
    def collection_movies_page():
        limit, offset = parse_page_params(request.args)
        with connect() as conn:
            auth_enabled, user = resolve_viewer(conn)
            if auth_enabled and not user:
                return response({"status": "ok", "items": [], "total": 0, "limit": limit, "offset": offset, "hasMore": False})
            page = library_movie_page(
                conn, user=user, limit=limit, offset=offset,
                count_movies=count_movies, preview_movies=preview_movies, enrich_movies=enrich_movies,
            )
        return response({"status": "ok", **page})

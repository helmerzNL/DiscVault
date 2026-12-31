"""Editions of a film from the local MovieVault catalogue, on the add screen.

The catalogue copy already knows which pressings exist and what their covers
look like. This lists them for a title, and turns the one the person picked into
the same "release candidate" shape the barcode picker produces, so the import
applies it through one path. Rules: App-Guidance
``adding-a-film-and-choosing-an-edition.md``.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from flask import request

try:
    from .next_movievault_v2 import (
        MOVIEVAULT_V2_PLUGIN_ID,
        _enqueue_poster_cache,
        _escape_like,
        _poster_status_fields,
        _release_track_fields,
        enforced_origin,
    )
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_movievault_v2 import (
        MOVIEVAULT_V2_PLUGIN_ID,
        _enqueue_poster_cache,
        _escape_like,
        _poster_status_fields,
        _release_track_fields,
        enforced_origin,
    )

LOGGER = logging.getLogger(__name__)
MAX_EDITIONS = 24

#: What tells two releases apart on screen. Rows that agree on all of it are one
#: choice to a person holding the disc.
_SAME_TO_THE_EYE = (
    "canonical_title", "release_year", "release_title", "edition", "format",
    "country_code", "language_code", "disc_count",
)

_FROM_ACTIVE = """
    FROM movievault_v2_releases r
    JOIN movievault_v2_sync_state s
      ON s.plugin_id = %(plugin)s AND s.active_generation = r.generation
"""


def _rows(conn, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql, {**params, "plugin": MOVIEVAULT_V2_PLUGIN_ID})
        return [dict(row) for row in cur.fetchall()]


def _film_ids(row: dict[str, Any]) -> dict[str, str]:
    ids = row.get("provider_ids")
    return {key: str(value) for key, value in ids.items() if value} if isinstance(ids, dict) else {}


def _cover(conn, poster: Any) -> dict[str, Any]:
    """The local cover, queueing the download when there is none yet.

    Only queued, never fetched in the request: a list of editions must not wait
    for a row of downloads.
    """
    if not isinstance(poster, dict):
        return {"posterUrl": None, "posterStatus": "unavailable"}
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                _enqueue_poster_cache(cur, enforced_origin(), poster)
        fields = _poster_status_fields(conn, poster)
    except Exception:  # noqa: BLE001 - a cover is not worth a failed list
        LOGGER.warning("Edition cover could not be queued", exc_info=True)
        return {"posterUrl": None, "posterStatus": "unavailable"}
    return {"posterUrl": fields.get("posterUrl"), "posterStatus": fields.get("posterStatus")}


def catalogue_editions(conn, *, title: str, year: str = "", tmdb_id: str = "") -> list[dict[str, Any]]:
    """Releases for a film: by TMDB id when known, otherwise by title."""
    title = " ".join(str(title or "").split()).casefold()
    tmdb_id = str(tmdb_id or "").strip()
    release_year = int(year) if str(year or "").strip().isdigit() else None
    params: dict[str, Any] = {"year": release_year, "limit": MAX_EDITIONS * 3}
    if tmdb_id:
        where = "r.provider_ids ->> 'tmdb' = %(tmdb)s"
        params["tmdb"] = tmdb_id
        order = "r.release_year NULLS LAST, r.format, r.release_title, r.release_id"
    elif title:
        where = (
            "(lower(r.canonical_title) LIKE %(pattern)s ESCAPE '\\'"
            " OR lower(r.release_title) LIKE %(pattern)s ESCAPE '\\')"
            " AND (%(year)s::integer IS NULL OR r.release_year = %(year)s::integer)"
        )
        params["pattern"] = f"%{_escape_like(title)}%"
        params["title"] = title
        # The film with exactly this name before the ones that merely contain it.
        order = (
            "(lower(r.canonical_title) = %(title)s) DESC, r.canonical_title,"
            " r.release_year NULLS LAST, r.format, r.release_title, r.release_id"
        )
    else:
        return []
    rows = _rows(conn, f"SELECT r.* {_FROM_ACTIVE} WHERE {where} ORDER BY {order} LIMIT %(limit)s", params)

    folded: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        key = tuple(str(row.get(name) or "").casefold() for name in _SAME_TO_THE_EYE)
        kept = folded.get(key)
        if kept is None or (not kept.get("poster") and row.get("poster")):
            folded[key] = row
    return [
        {
            "releaseId": str(row["release_id"]),
            "canonicalTitle": row["canonical_title"],
            "year": row.get("release_year"),
            "releaseTitle": row["release_title"],
            "edition": row.get("edition"),
            "format": row.get("format"),
            "countryCode": row.get("country_code"),
            "languageCode": row.get("language_code"),
            "discCount": row.get("disc_count"),
            **_cover(conn, row.get("poster")),
        }
        for row in list(folded.values())[:MAX_EDITIONS]
    ]


def picked_edition(conn, release_id: str) -> dict[str, Any] | None:
    """One release as the import wants it, or ``None`` when the catalogue
    no longer has it."""
    try:
        release_uuid = UUID(str(release_id))
    except ValueError:
        return None
    rows = _rows(conn, f"SELECT r.* {_FROM_ACTIVE} WHERE r.release_id = %(release)s", {"release": release_uuid})
    if not rows:
        return None
    row = rows[0]
    audio, subtitles = _release_track_fields(conn, row["generation"], release_uuid)
    ids = _film_ids(row)
    release_date = row.get("release_date")
    candidate = {
        "source": "movievault_catalogue",
        "title": row.get("release_title"),
        "edition": row.get("edition"),
        "format": row.get("format"),
        "countryCode": row.get("country_code"),
        "languageCode": row.get("language_code"),
        "releaseDate": release_date.isoformat() if release_date else None,
        "runtimeMinutes": row.get("runtime_minutes"),
    }
    # Only what the catalogue states: an empty list would clear the field.
    for key, value in (
        ("discRegions", row.get("disc_regions")),
        ("audioTracks", audio),
        ("subtitles", subtitles),
        ("packaging", row.get("packaging")),
        ("finishes", row.get("finishes")),
    ):
        if value:
            candidate[key] = value
    return {
        "releaseId": str(release_uuid),
        "title": row["canonical_title"],
        "year": str(row["release_year"]) if row.get("release_year") else "",
        "tmdbId": ids.get("tmdb", ""),
        "candidate": candidate,
        "film": {"workType": row.get("work_type"), "tmdbTvId": ids.get("tmdb_tv"), "tvdbId": ids.get("tvdb")},
    }


def body_for_edition(body: dict[str, Any], edition: dict[str, Any]) -> dict[str, Any]:
    """The import request, about the picked release's film and no other.

    The search may have turned up a different film of the same name; what it
    proposed must not be mixed into the edition the person chose.
    """
    stale = (
        "barcode", "imdbId", "imdb_id", "tmdbId", "tmdb_id", "selectedMovieCandidate",
        "selectedMovieCandidateKey", "metadataPreview", "releaseCandidate", "releaseCandidateFilm",
        "releaseFallbackManual", "releaseFallbackFilm",
    )
    kept = {key: value for key, value in body.items() if key not in stale}
    return {
        **kept,
        "title": edition["title"],
        "year": edition["year"],
        "tmdbId": edition["tmdbId"],
        "detectBoxSets": False,
        "releaseCandidate": edition["candidate"],
        "releaseFallbackFilm": edition["film"],
    }


def link_movie_to_release(conn, movie_id, release_id: str) -> None:
    """Remember which catalogue release this copy is."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM movie_identifiers WHERE movie_id = %s AND provider_id = %s"
                " AND identifier_type = 'movie_id'",
                (movie_id, MOVIEVAULT_V2_PLUGIN_ID),
            )
            cur.execute(
                "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)"
                " VALUES (%s, %s, 'movie_id', %s) ON CONFLICT DO NOTHING",
                (movie_id, MOVIEVAULT_V2_PLUGIN_ID, release_id),
            )


def register_import_edition_routes(flask_app, *, connect, api) -> None:
    @flask_app.get("/api/next/import/editions")
    def import_editions():
        with connect() as conn:
            api.require_any_next_permission(
                conn, ("collection.add", "collection.add_own", "collection.import", "collection.edit_all")
            )
            if not api.table_exists(conn, "movievault_v2_releases"):
                return api.response({"status": "ok", "editions": []})
            editions = catalogue_editions(
                conn,
                title=request.args.get("title", "")[:500],
                year=request.args.get("year", "")[:4],
                tmdb_id=request.args.get("tmdbId", "")[:20],
            )
        return api.response({"status": "ok", "editions": editions})

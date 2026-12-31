"""Choose another edition for a film already in the collection.

Lists the catalogue releases of the same film, shows per field what picking one
would change, and writes only what was ticked. Rules: App-Guidance
``adding-a-film-and-choosing-an-edition.md`` §5.
"""

from __future__ import annotations

import uuid
from typing import Any

from flask import request

try:
    from .next_import_editions import catalogue_editions, link_movie_to_release, picked_edition
    from .next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from .next_metadata import movie_identifiers, movie_locked_fields
    from .next_technical_specs import DISC_DERIVED_RELEASE_COLUMNS
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_import_editions import catalogue_editions, link_movie_to_release, picked_edition
    from next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from next_metadata import movie_identifiers, movie_locked_fields
    from next_technical_specs import DISC_DERIVED_RELEASE_COLUMNS

#: Offered on screen -> the keys of the edit body it writes. In screen order.
#: Title, year, overview, barcode, purchase data, location, notes and own fields
#: are absent on purpose: choosing an edition never touches them.
FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("format", ("format",)),
    ("edition", ("edition",)),
    ("releaseTitle", ("releaseTitle",)),
    ("country", ("country",)),
    ("language", ("language",)),
    ("releaseDate", ("releaseDate",)),
    ("runtimeMinutes", ("runtimeMinutes",)),
    ("discRegions", ("discRegions",)),
    ("audioTracks", ("audioTracks",)),
    ("subtitles", ("subtitles",)),
    ("packaging", ("carrierType", "outerPackaging")),
    ("finishes", ("finishes",)),
)

#: Body key -> (column the edit writes, place it is stored).
_COLUMNS = {
    "format": "format", "edition": "edition", "releaseTitle": "release_title",
    "country": "country", "language": "language", "releaseDate": "release_date",
    "runtimeMinutes": "runtime_minutes",
}
_SPEC_COLUMNS = {
    "discRegions": "regions", "audioTracks": "audio_tracks", "subtitles": "subtitles",
    "carrierType": "carrier_type", "outerPackaging": "outer_packaging", "finishes": "finishes",
}
_LOCKS = {
    "releaseTitle": ("release_title",), "releaseDate": ("release_date",),
    "runtimeMinutes": ("runtime_minutes",), "discRegions": ("regions",),
    "audioTracks": ("audio_tracks",), "packaging": ("packaging", "carrier_type", "outer_packaging"),
}


def _plain(value: Any) -> Any:
    """A stored and an offered value in one shape, so equal reads as equal."""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items() if _plain(item) is not None}
    return value.isoformat() if hasattr(value, "isoformat") else value


def field_changes(
    api, *, movie: dict[str, Any], specs: dict[str, Any], offered: dict[str, Any], locked: set[str]
) -> tuple[list[dict[str, Any]], bool]:
    """What the release would change, and whether discs decide some fields.

    Both sides go through the ordinary edit's own normalisation, so the preview
    shows what would actually be stored.
    """
    payload = api.movie_update_payload(dict(offered), existing=movie)
    technical = payload.get("technical_edits") or {}
    has_discs = bool(movie.get("discs"))
    changes: list[dict[str, Any]] = []
    held_by_discs = False
    for key, body_keys in FIELDS:
        present = [name for name in body_keys if name in offered]
        if not present:
            continue
        current, new = [], []
        for name in present:
            if name in _COLUMNS:
                column = _COLUMNS[name]
                current.append(_plain(movie.get(column)))
                new.append(_plain(payload.get(column)))
            else:
                column = _SPEC_COLUMNS[name]
                current.append(_plain(specs.get(column)))
                new.append(_plain(technical.get(column)))
        # A value the release does not state never clears one.
        if all(value is None for value in new) or current == new:
            continue
        if has_discs and any(_SPEC_COLUMNS.get(name) in DISC_DERIVED_RELEASE_COLUMNS for name in present):
            held_by_discs = True
            continue
        if key == "packaging":
            current_value, new_value = dict(zip(present, current)), dict(zip(present, new))
        else:
            current_value, new_value = current[0], new[0]
        changes.append({
            "key": key,
            "current": current_value,
            "new": new_value,
            "locked": bool(locked.intersection(_LOCKS.get(key, (key,)))),
        })
    return changes, held_by_discs


def edit_body(offered: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    """The edit for the ticked fields only."""
    wanted = dict(FIELDS)
    return {name: offered[name] for key in keys for name in wanted.get(key, ()) if name in offered}


def _editions_for(conn, api, movie: dict[str, Any], movie_id) -> list[dict[str, Any]]:
    identifiers = movie_identifiers(conn, movie_id)
    tmdb_id = str(identifiers.get("tmdbId") or "")
    editions = catalogue_editions(conn, title="", tmdb_id=tmdb_id) if tmdb_id else []
    if not editions:
        editions = catalogue_editions(conn, title=movie.get("title") or "", year=str(movie.get("year") or ""))
    return editions


def _linked_release(conn, movie_id) -> str:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT identifier FROM movie_identifiers WHERE movie_id = %s AND provider_id = %s"
            " AND identifier_type = 'movie_id' LIMIT 1",
            (movie_id, MOVIEVAULT_V2_PLUGIN_ID),
        )
        row = cur.fetchone()
    return str(row["identifier"]) if row else ""


def _release_cover(conn, api, release_id: str) -> dict[str, Any] | None:
    """The release's cover once it is downloaded, as a local media asset."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.media_asset_id
            FROM movievault_v2_releases r
            JOIN movievault_v2_sync_state s
              ON s.plugin_id = %s AND s.active_generation = r.generation
            JOIN movievault_v2_poster_cache c
              ON c.asset_id::text = r.poster ->> 'assetId' AND c.variant = 'display'
             AND c.checksum = r.poster -> 'display' ->> 'checksum'
            WHERE r.release_id = %s AND c.media_asset_id IS NOT NULL
              AND c.status IN ('ready', 'degraded')
            LIMIT 1
            """,
            (MOVIEVAULT_V2_PLUGIN_ID, release_id),
        )
        row = cur.fetchone()
    return api.media_asset_entity(conn, row["media_asset_id"]) if row else None


def _cover_change(conn, api, movie: dict[str, Any], movie_id, release_id: str) -> dict[str, Any] | None:
    asset = _release_cover(conn, api, release_id)
    if not asset:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ma.id, ma.storage_backend, ma.storage_key, ma.source_url, ma.provider_id, ma.metadata
            FROM entity_media em JOIN media_assets ma ON ma.id = em.media_id
            WHERE em.entity_type = 'movie' AND em.entity_id = %s AND ma.kind = 'poster'
              AND em.deleted_at IS NULL AND em.hidden_at IS NULL
            ORDER BY em.is_primary DESC, em.sort_order, ma.created_at
            LIMIT 1
            """,
            (movie_id,),
        )
        now = cur.fetchone()
    if now and now["id"] == asset["id"]:
        return None
    metadata = movie.get("metadata") or {}
    chosen_before = bool(metadata.get("poster_locked") or ((now or {}).get("metadata") or {}).get("userSelectedPrimary"))
    return {
        "key": "cover",
        "current": api.media_asset_public_url(now) if now else metadata.get("poster_url"),
        "new": api.media_asset_public_url(asset),
        "locked": chosen_before or "poster" in movie_locked_fields(metadata),
        "assetId": str(asset["id"]),
    }


def preview(conn, api, *, movie: dict[str, Any], movie_id, edition: dict[str, Any]) -> dict[str, Any]:
    offered = api.release_candidate_movie_payload(edition["candidate"])
    changes, held_by_discs = field_changes(
        api,
        movie=movie,
        specs=api.movie_technical_spec_entity(conn, movie_id) or {},
        offered=offered,
        locked=movie_locked_fields(movie.get("metadata")),
    )
    cover = _cover_change(conn, api, movie, movie_id, edition["releaseId"])
    if cover:
        changes.insert(0, cover)
    return {"changes": changes, "heldByDiscs": held_by_discs, "offered": offered}


def apply_edition(conn, api, *, actor, movie: dict[str, Any], movie_id, edition, keys: list[str]) -> list[str]:
    """Write the ticked fields and remember the release. Returns what changed.

    Deliberately no push to receivers and no contribution: every value here came
    from MovieVault, so there is nothing to tell it.
    """
    found = preview(conn, api, movie=movie, movie_id=movie_id, edition=edition)
    offered = found["offered"]
    ticked = [change for change in found["changes"] if change["key"] in set(keys)]
    body = edit_body(offered, [change["key"] for change in ticked])
    with conn.transaction():
        if body:
            payload = api.movie_update_payload(body, existing=movie)
            with conn.cursor() as cur:
                api.write_movie_edit_record(cur, movie_id, payload)
        for change in ticked:
            if change["key"] != "cover":
                continue
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order)
                    VALUES ('movie', %s, %s, 'poster', false, 1)
                    ON CONFLICT (entity_type, entity_id, media_id, role)
                    DO UPDATE SET deleted_at = NULL, hidden_at = NULL
                    """,
                    (movie_id, change["assetId"]),
                )
            api.set_primary_movie_media_asset(
                conn, movie_id=movie_id, media_id=uuid.UUID(change["assetId"]), kind="poster", actor=actor
            )
        link_movie_to_release(conn, movie_id, edition["releaseId"])
        api.emit_movie_identifiers_change(conn, movie_id)
        if body and api.table_exists(conn, "sync_state") and api.table_exists(conn, "sync_changes"):
            api.sync_change(
                conn,
                revision=api.next_revision(conn),
                entity_type="movie",
                entity_id=str(movie_id),
                operation="upsert",
                payload={
                    "entity": api.movie_entity(conn, movie_id) or {},
                    "clientId": "next-app",
                    "clientMutationId": f"edition-{uuid.uuid4()}",
                    "actor": api.actor_job_payload(actor),
                },
            )
        changed = [change["key"] for change in ticked]
        api.audit_event(
            conn,
            event_type="movie.updated",
            category="admin",
            actor=actor,
            target_type="movie",
            target_id=movie_id,
            summary=f"Chose another edition for {movie.get('title') or movie_id}",
            metadata={"title": movie.get("title"), "changedFields": changed, "releaseId": edition["releaseId"]},
        )
    return changed


def register_change_edition_routes(flask_app, *, connect, api) -> None:
    def editable_movie(conn, movie_id: str):
        movie_uuid = api.parse_uuid(movie_id, "movieId")
        actor = api.require_any_next_permission(conn, api.sync_access.MOVIE_EDIT_PERMISSIONS)
        movie = api.movie_entity(conn, movie_uuid) if movie_uuid else None
        if not movie or movie.get("deleted_at"):
            raise api.NextApiError("Movie not found", 404)
        if not api.actor_can_edit_visible_movie(conn, actor, movie):
            raise api.NextApiError("Permission required: collection.edit_all", 403)
        return movie_uuid, actor, movie

    def chosen(conn, release_id: str) -> dict[str, Any]:
        edition = (
            picked_edition(conn, release_id) if api.table_exists(conn, "movievault_v2_releases") else None
        )
        if not edition:
            raise api.NextApiError("This edition is no longer in the catalogue", 409)
        return edition

    @flask_app.get("/api/next/movies/<movie_id>/editions")
    def movie_editions(movie_id: str):
        with connect() as conn:
            movie_uuid, _actor, movie = editable_movie(conn, movie_id)
            if not api.table_exists(conn, "movievault_v2_releases"):
                return api.response({"status": "ok", "editions": [], "current": ""})
            editions = _editions_for(conn, api, movie, movie_uuid)
            current = _linked_release(conn, movie_uuid)
        return api.response({"status": "ok", "editions": editions, "current": current})

    @flask_app.get("/api/next/movies/<movie_id>/editions/<release_id>")
    def movie_edition_preview(movie_id: str, release_id: str):
        with connect() as conn:
            movie_uuid, _actor, movie = editable_movie(conn, movie_id)
            found = preview(conn, api, movie=movie, movie_id=movie_uuid, edition=chosen(conn, release_id))
        return api.response(
            {"status": "ok", "changes": found["changes"], "heldByDiscs": found["heldByDiscs"]}
        )

    @flask_app.post("/api/next/movies/<movie_id>/editions/<release_id>")
    def movie_edition_apply(movie_id: str, release_id: str):
        body = request.get_json(silent=True) or {}
        keys = body.get("fields") if isinstance(body, dict) else None
        if not isinstance(keys, list):
            raise api.NextApiError("fields must be a list", 400)
        with connect() as conn:
            movie_uuid, actor, movie = editable_movie(conn, movie_id)
            changed = apply_edition(
                conn, api, actor=actor, movie=movie, movie_id=movie_uuid,
                edition=chosen(conn, release_id), keys=[str(key) for key in keys],
            )
            detail = api.movie_detail_entity(conn, movie_uuid, actor=actor)
        return api.response({"status": "ok", "changed": changed, "detail": detail})

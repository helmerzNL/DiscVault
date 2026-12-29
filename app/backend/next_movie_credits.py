"""Cast and crew for the linked apps.

The worker looks up the cast of every film that has none, newest first, so a film
a phone just pushed is done within seconds and an existing library follows in the
background. It asks TMDB for the film the library already names, by id, and writes
only the credits: unlike a metadata refresh it can never change a field the user
filled in on the phone.

A film TMDB gives no cast for, also because there is no key, gets the list of
MovieVault instead (``next_movievault_credits``).

The list of one film travels as one ``movie_credits`` change, which the app applies
as a whole. See App-Guidance ``projects/discvault/specs/server-cast-and-crew.md``
and sync-contract §4g.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any
from uuid import UUID

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_cast_edits as cast_edits
    from . import next_metadata as metadata
    from . import next_movievault_credits as movievault_credits
    from .next_people import person_credit_type_is_acting
    from .next_plugin_runtime import run_plugin_entrypoint
except ImportError:  # pragma: no cover - direct module execution
    import next_cast_edits as cast_edits
    import next_metadata as metadata
    import next_movievault_credits as movievault_credits
    from next_people import person_credit_type_is_acting
    from next_plugin_runtime import run_plugin_entrypoint

logger = logging.getLogger(__name__)

ENTITY_TYPE = "movie_credits"
TMDB_PLUGIN_ID = "tmdb"
#: Small, because jobs wait while a batch runs.
LOOKUP_BATCH = 10
IDLE_SECONDS = 5.0
#: TMDB says 429, or fails several times in a row.
PAUSE_SECONDS = 120.0
FAILURES_BEFORE_PAUSE = 3
RETRY_HOURS_AFTER_ERROR = 1
#: TMDB may learn a film, or its cast, later on.
RETRY_DAYS_AFTER_MISS = 30

# What a film is looked up by. A show is only ever asked for in the television
# namespace: its `tmdb` row names an unrelated film (#826). For a film the id the
# app stated last wins, as long as it is one of the film's identifiers: a corrected
# id is added next to the old one.
_IDENTITY_SQL = """
CASE WHEN upper(COALESCE(m.media_type, '')) = 'SHOW' THEN
    COALESCE(
        (
            SELECT 'show:tmdb:' || TRIM(si.identifier)
            FROM series_identifiers si
            WHERE si.series_id = m.series_id AND si.identifier_type = 'tmdb_tv'
              AND TRIM(si.identifier) <> ''
            ORDER BY si.provider_id, si.identifier LIMIT 1
        ),
        'show:imdb:' || imdb.identifier,
        ''
    )
ELSE
    COALESCE(
        (
            SELECT 'movie:tmdb:' || TRIM(mi.identifier)
            FROM movie_identifiers mi
            WHERE mi.movie_id = m.id AND lower(mi.provider_id) = 'tmdb'
              AND lower(mi.identifier_type) = 'movie_id' AND TRIM(mi.identifier) <> ''
            ORDER BY (TRIM(mi.identifier) = TRIM(COALESCE(m.metadata->>'tmdb_id', ''))) DESC,
                     mi.identifier
            LIMIT 1
        ),
        'movie:tmdb:' || NULLIF(TRIM(m.metadata->>'tmdb_id'), ''),
        'movie:imdb:' || imdb.identifier,
        ''
    )
END
"""
_IMDB_JOIN = """
LEFT JOIN LATERAL (
    SELECT COALESCE(
        (
            SELECT TRIM(mi.identifier) FROM movie_identifiers mi
            WHERE mi.movie_id = m.id AND lower(mi.provider_id) = 'imdb' AND TRIM(mi.identifier) <> ''
            ORDER BY mi.identifier LIMIT 1
        ),
        NULLIF(TRIM(m.metadata->>'imdb_id'), '')
    ) AS identifier
) imdb ON TRUE
"""
_FILMS_SQL = f"""
SELECT m.id, m.created_at, {_IDENTITY_SQL} AS identity, imdb.identifier AS imdb_id
FROM movies m
{_IMDB_JOIN}
WHERE m.deleted_at IS NULL
  AND COALESCE(m.metadata->>'demo_library', '') <> 'true'
"""


def available(conn) -> bool:
    return metadata.table_exists(conn, "movie_credit_lookups")


def _application_module():
    try:
        from . import next_app
    except ImportError:  # pragma: no cover - direct module execution
        import next_app
    return next_app


# --- The wire ------------------------------------------------------------------


def _credit_lists(conn, movie_ids: list[Any]) -> dict[str, list[dict[str, Any]]]:
    api = _application_module()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT mc.movie_id, mc.person_id, mc.credit_type, mc.character, mc.job, mc.sort_order,
                   p.name, p.birth_date, p.metadata,
                   ma.id AS asset_id, ma.storage_backend, ma.storage_key, ma.source_url,
                   (
                       SELECT pi.identifier FROM person_identifiers pi
                       WHERE pi.person_id = p.id AND lower(pi.provider_id) = 'tmdb'
                       ORDER BY pi.identifier_type, pi.identifier LIMIT 1
                   ) AS tmdb_id
            FROM movie_credits mc
            JOIN people p ON p.id = mc.person_id
            LEFT JOIN media_assets ma ON ma.id = p.profile_asset_id
            WHERE mc.movie_id = ANY(%s)
            ORDER BY mc.movie_id, mc.sort_order, p.name, mc.id
            """,
            (movie_ids,),
        )
        rows = cur.fetchall()
    lists: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        person = row["metadata"] if isinstance(row["metadata"], dict) else {}
        photo = api.media_asset_public_url(
            {
                "id": row["asset_id"],
                "storage_backend": row["storage_backend"],
                "storage_key": row["storage_key"],
                "source_url": row["source_url"],
            }
        ) or api.profile_metadata_image_url(person)
        credit = {
            "personId": str(row["person_id"]),
            "tmdbId": str(row["tmdb_id"] or person.get("tmdb_id") or ""),
            "name": row["name"],
            "department": "cast" if person_credit_type_is_acting(row) else "crew",
            "character": row["character"] or "",
            "job": row["job"] or "",
            "sortOrder": row["sort_order"],
            "profileUrl": photo or "",
        }
        if row["birth_date"]:
            credit["birthday"] = str(row["birth_date"])
        lists.setdefault(str(row["movie_id"]), []).append(credit)
    return lists


def _entity(
    movie_id: Any,
    state: str | None,
    credits: list[dict[str, Any]],
    *,
    can_look_up: bool,
    edits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if state is None:
        # The worker has not reached this film.
        state = "ready" if credits else "pending" if can_look_up else "unavailable"
    entity = {"movieId": str(movie_id), "state": state, "credits": credits}
    if edits:
        entity["edits"] = edits
    return entity


def movie_credits_entity(conn, movie_id: Any) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM movie_credit_lookups WHERE movie_id=%s", (movie_id,))
        row = cur.fetchone()
    credits = _credit_lists(conn, [movie_id]).get(str(movie_id), [])
    return _entity(
        movie_id,
        row["state"] if row else None,
        credits,
        can_look_up=bool(row or credits) or tmdb_context(conn) is not None,
        edits=cast_edits.edits_for(conn, [movie_id]).get(str(movie_id)),
    )


def movie_credits_page(
    conn, *, limit: int, after: UUID | None = None, visibility: tuple[str, list[Any]] | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """Every live film in id order, with its whole list. Never cut inside a film."""
    if not available(conn):
        return [], None
    where, params = visibility or ("TRUE", [])
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT m.id, lookup.state
            FROM movies m
            LEFT JOIN movie_credit_lookups lookup ON lookup.movie_id = m.id
            WHERE m.deleted_at IS NULL AND ({where}) {"AND m.id > %s" if after else ""}
            ORDER BY m.id
            LIMIT %s
            """,
            (*params, *((after,) if after else ()), limit + 1),
        )
        rows = cur.fetchall()
    page = rows[:limit]
    lists = _credit_lists(conn, [row["id"] for row in page])
    can_look_up = tmdb_context(conn) is not None
    edits = cast_edits.edits_for(conn, [row["id"] for row in page])
    entities = [
        _entity(
            row["id"],
            row["state"],
            lists.get(str(row["id"]), []),
            can_look_up=can_look_up,
            edits=edits.get(str(row["id"])),
        )
        for row in page
    ]
    return entities, str(page[-1]["id"]) if len(rows) > limit else None


def emit_movie_credits_change(conn, movie_id: Any, *, only_if_changed: bool = False) -> int:
    """Send the list of one film to the apps. Returns 0 when nothing was sent."""
    if not available(conn) or not metadata.table_exists(conn, "sync_changes"):
        return 0
    entity = movie_credits_entity(conn, movie_id)
    digest = hashlib.sha256(json.dumps(entity, sort_keys=True).encode()).hexdigest()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE movie_credit_lookups SET published_hash=%s"
            " WHERE movie_id=%s AND published_hash IS DISTINCT FROM %s",
            (digest, movie_id, digest),
        )
        if only_if_changed and not cur.rowcount:
            return 0
    revision = metadata.next_revision(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sync_changes (revision, entity_type, entity_id, operation, payload)
            VALUES (%s, %s, %s, 'upsert', %s)
            """,
            (revision, ENTITY_TYPE, str(movie_id), metadata.Jsonb({"id": str(movie_id), "entity": entity})),
        )
    return revision


# --- Storing an answer -----------------------------------------------------------


def _identity(conn, movie_id: Any) -> str | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT identity FROM ({_FILMS_SQL}) film WHERE id=%s", (movie_id,))
        row = cur.fetchone()
    return row["identity"] if row else None


def _remember(
    conn, movie_id: Any, identity: str, state: str, *, retry_hours: int | None, tmdb_cast: bool | None = None
) -> None:
    """``tmdb_cast`` says whether the cast is TMDB's from now on; None leaves that as it is."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO movie_credit_lookups (movie_id, identity, state, retry_after)
            VALUES (%s, %s, %s, now() + make_interval(hours => %s))
            ON CONFLICT (movie_id) DO UPDATE SET
                identity=EXCLUDED.identity, state=EXCLUDED.state,
                checked_at=now(), retry_after=EXCLUDED.retry_after
            """,
            (movie_id, identity, state, retry_hours),
        )
        if tmdb_cast is not None:
            # The cast was replaced or dropped, and MovieVault's people went with it.
            cur.execute(
                "UPDATE movie_credit_lookups SET tmdb_cast=%s, movievault_hash=NULL WHERE movie_id=%s",
                (tmdb_cast, movie_id),
            )


def record_refreshed_credits(conn, movie_id: Any) -> int:
    """A metadata refresh stored the TMDB credits of a film: tell the apps."""
    if not available(conn):
        return 0
    identity = _identity(conn, movie_id)
    if identity is None:
        return 0
    _remember(conn, movie_id, identity, "ready", retry_hours=None, tmdb_cast=True)
    _complete_from_movievault(conn, movie_id)
    cast_edits.apply_edits(conn, movie_id)
    return emit_movie_credits_change(conn, movie_id, only_if_changed=True)


def store_lookup(conn, movie_id: Any, identity: str, result: dict[str, Any] | None) -> None:
    """Store TMDB's answer; ``None`` is a failure, and keeps the list there is."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM movies WHERE id=%s FOR UPDATE", (movie_id,))
        cur.execute("SELECT identity, state FROM movie_credit_lookups WHERE movie_id=%s", (movie_id,))
        known = cur.fetchone()
    if _identity(conn, movie_id) != identity:
        # Deleted or corrected while TMDB was answering. The next pass sees it.
        return
    if result is None:
        same = known and known["identity"] == identity
        _remember(
            conn, movie_id, identity, known["state"] if same else "pending", retry_hours=RETRY_HOURS_AFTER_ERROR
        )
        return
    hit = result.get("status") == "hit"
    credits = (
        metadata.plugin_credit_updates(
            result, {}, plugin_id=TMDB_PLUGIN_ID, source_label="TMDb", source_ref=identity
        )
        if hit
        else []
    )
    dropped = bool(not credits and known and known["identity"] != identity)
    if credits:
        metadata.apply_credit_updates(conn, movie_id=movie_id, credits=credits, replace=True)
    elif dropped:
        # What is stored is the cast of the film this turned out not to be.
        with conn.cursor() as cur:
            cur.execute("DELETE FROM movie_credits WHERE movie_id=%s", (movie_id,))
    _remember(
        conn,
        movie_id,
        identity,
        "ready" if hit else "unavailable",
        retry_hours=None if credits or not identity else RETRY_DAYS_AFTER_MISS * 24,
        tmdb_cast=True if credits else False if dropped else None,
    )
    _complete_from_movievault(conn, movie_id)
    cast_edits.apply_edits(conn, movie_id)
    emit_movie_credits_change(conn, movie_id, only_if_changed=True)


# --- The worker --------------------------------------------------------------------


def tmdb_context(conn) -> dict[str, Any] | None:
    """What a call to the TMDB plugin needs, or None when it cannot be asked."""
    plugin = next(
        (
            item
            for item in metadata.metadata_source_plugins(conn)
            if str(item.get("id") or "") == TMDB_PLUGIN_ID
        ),
        None,
    )
    if not plugin:
        return None
    config = metadata.plugin_config_from_db(conn, TMDB_PLUGIN_ID)
    if metadata.plugin_requires_config(plugin, config, "lookup_external_id"):
        return None
    return metadata.plugin_execution_context(conn, plugin, config)


def tmdb_fetcher(conn):
    context = tmdb_context(conn)
    if context is None:
        return None

    def fetch(identity: str) -> dict[str, Any]:
        kind, namespace, identifier = identity.split(":", 2)
        if kind == "show":
            payload = {"tmdbTvId" if namespace == "tmdb" else "imdbId": identifier}
            return run_plugin_entrypoint(TMDB_PLUGIN_ID, "show_details", payload, context)
        # By id only. `movie_details` would search by title on a miss.
        payload = {"tmdbId" if namespace == "tmdb" else "imdbId": identifier}
        return run_plugin_entrypoint(TMDB_PLUGIN_ID, "lookup_external_id", payload, context)

    return fetch


def adopt_existing_credits(conn) -> None:
    """Films that had a cast before this existed are done; TMDB is not asked again."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO movie_credit_lookups (movie_id, identity, state)
            SELECT film.id, film.identity, 'ready'
            FROM ({_FILMS_SQL}) film
            WHERE NOT EXISTS (SELECT 1 FROM movie_credit_lookups l WHERE l.movie_id = film.id)
              AND EXISTS (
                  SELECT 1 FROM movie_credits mc
                  WHERE mc.movie_id = film.id AND COALESCE(mc.source, '') NOT IN ('movievault', 'user')
              )
            ON CONFLICT (movie_id) DO NOTHING
            """
        )


def films_to_look_up(conn, *, limit: int = LOOKUP_BATCH) -> list[tuple[UUID, str]]:
    """Films never asked about first, the newest before the rest of a big library."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT film.id, film.identity
            FROM ({_FILMS_SQL}) film
            LEFT JOIN movie_credit_lookups lookup ON lookup.movie_id = film.id
            WHERE lookup.movie_id IS NULL
               OR lookup.identity <> film.identity
               OR lookup.retry_after <= now()
            ORDER BY (lookup.movie_id IS NOT NULL AND lookup.identity = film.identity),
                     film.created_at DESC, film.id
            LIMIT %s
            """,
            (limit,),
        )
        return [(row["id"], row["identity"]) for row in cur.fetchall()]


def look_up_credits(conn, fetch, *, limit: int = LOOKUP_BATCH) -> dict[str, Any]:
    """One batch. No transaction is open while TMDB answers."""
    with conn.transaction():
        adopt_existing_credits(conn)
    films = films_to_look_up(conn, limit=limit)
    conn.commit()
    summary: dict[str, Any] = {"requested": len(films), "stored": 0, "failed": 0, "pause": False}
    failures = 0
    for movie_id, identity in films:
        if identity:
            execution = fetch(identity)
            result = execution.get("result") if execution.get("status") == "ok" else None
            if not isinstance(result, dict) or result.get("status") not in {"hit", "miss"}:
                # The error text holds the request address, and with it the key.
                logger.warning("cast lookup failed for %s", identity)
                result = None
                if str(execution.get("error") or "").startswith("429"):
                    summary["pause"] = True
                    break
        else:
            result = {"status": "miss"}
        with conn.transaction():
            store_lookup(conn, movie_id, identity, result)
        conn.commit()
        if result is not None:
            summary["stored"] += 1
            failures = 0
            continue
        summary["failed"] += 1
        failures += 1
        if failures >= FAILURES_BEFORE_PAUSE:
            summary["pause"] = True
            break
    return summary


def fill_from_movievault(conn) -> int:
    """MovieVault's cast for films without one, and its people beside TMDB's; one batch."""
    with conn.transaction():
        films = movievault_credits.fill_films(conn, _FILMS_SQL)
        for movie_id in films:
            cast_edits.apply_edits(conn, movie_id)
            emit_movie_credits_change(conn, movie_id, only_if_changed=True)
    return len(films)


def _complete_from_movievault(conn, movie_id: Any) -> None:
    """The same for one film whose cast was just stored, so the apps get one list and not two."""
    movievault_credits.fill_films(conn, f"SELECT * FROM ({_FILMS_SQL}) one WHERE one.id = '{UUID(str(movie_id))}'")


_next_pass = 0.0


def run_worker_pass(connect) -> None:
    """Called on every poll of the worker; returns at once unless a pass is due."""
    global _next_pass
    if time.monotonic() < _next_pass:
        return
    _next_pass = time.monotonic() + IDLE_SECONDS
    with connect() as conn:
        if not available(conn):
            return
        fetch = tmdb_fetcher(conn)
        conn.commit()
        summary = look_up_credits(conn, fetch) if fetch else {"requested": 0, "pause": False}
        filled = fill_from_movievault(conn)
        with conn.transaction():
            # Changes that waited: for the film to reach MovieVault, or for consent.
            cast_edits.send_edits(conn, _application_module())
    if summary["pause"]:
        _next_pass = time.monotonic() + PAUSE_SECONDS
    elif summary["requested"] == LOOKUP_BATCH or filled == movievault_credits.FILL_BATCH:
        _next_pass = 0.0


# --- Route ---------------------------------------------------------------------------


def register_movie_credits_routes(flask_app, *, connect, api) -> None:
    cast_edits.register_cast_edit_routes(
        flask_app, connect=connect, api=api, entity=movie_credits_entity, emit=emit_movie_credits_change
    )

    @flask_app.get("/api/next/sync/bootstrap/movie-credits")
    def sync_bootstrap_movie_credits():
        """The cast and crew of every film, a page of whole films at a time."""
        from flask import request

        limit = api.parse_int_arg("limit", 100, minimum=1, maximum=500)
        after = api.parse_uuid(request.args.get("after"), "after")
        with connect() as conn:
            if not available(conn):
                raise api.NextApiError("Cast and crew are not available on this server yet", 503)
            actor = api.require_next_authenticated_user(conn)
            visibility = (
                None if api.actor_collection_visibility_scope(actor)["all"]
                else api.visible_movie_where_sql(conn, actor, "m")
            )
            stream_id = api.sync_stream_id(conn)
            entities, next_after = movie_credits_page(conn, limit=limit, after=after, visibility=visibility)
        return api.response(
            {
                "status": "ok",
                "streamId": stream_id,
                "movieCredits": entities,
                "limit": limit,
                "nextAfter": next_after,
                "done": next_after is None,
            }
        )

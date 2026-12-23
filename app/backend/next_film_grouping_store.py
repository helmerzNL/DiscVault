"""Series suggestions and edition Vaults against the database.

The rules live in ``next_film_grouping``. Functions that need the application
take it as ``api`` (the ``next_app`` module), so this module imports nothing from
it; the worker hands it over after importing it late, as it does elsewhere.

Every write adds membership only, and reaches the apps as the ``container``,
``container_membership`` deltas they already apply.

See App-Guidance
``projects/discvault/specs/containers-box-sets-vaults-collections.md`` §5 to §7.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_film_grouping as rules
    from .dedup_identity import MEDIA_TYPE_MOVIE, normalize_media_type
    from .next_demo_library import is_demo_metadata
    from .next_metadata import metadata_source_plugins, normalize_media_format
    from .next_metadata import plugin_config_from_db, plugin_execution_context, plugin_requires_config
    from .next_plugin_runtime import run_plugin_entrypoint
except ImportError:  # pragma: no cover - direct module execution
    import next_film_grouping as rules
    from dedup_identity import MEDIA_TYPE_MOVIE, normalize_media_type
    from next_demo_library import is_demo_metadata
    from next_metadata import metadata_source_plugins, normalize_media_format
    from next_metadata import plugin_config_from_db, plugin_execution_context, plugin_requires_config
    from next_plugin_runtime import run_plugin_entrypoint

try:
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    Jsonb = None

logger = logging.getLogger(__name__)

SETTING_KEY = "library.editionVaults"
#: A new disc is left alone this long, and so is the whole library while a
#: device is still pushing changes: a phone uploading its films sends their
#: Vaults afterwards.
QUIET_SECONDS = 120
#: The answers of an instance without authentication.
ANONYMOUS_USER_ID = uuid.UUID(int=0)
TMDB_PLUGIN_ID = "tmdb"
SERIES_ENTRYPOINT = "movie_series_membership"
SERIES_FILMS_ENTRYPOINT = "movie_series_films"
#: The switch of one user for everything about film series.
SERIES_PREFERENCE = "film_series_enabled"
#: How long a series lookup is trusted. TMDB allows caching for six months.
RECHECK_DAYS_WITH_SERIES = 180
#: A film without a series can still join one when a sequel appears.
RECHECK_DAYS_WITHOUT_SERIES = 90
RECHECK_DAYS_AFTER_ERROR = 1
#: A new sequel should not stay unknown for half a year.
RECHECK_DAYS_SERIES_FILMS = 30
#: Short, because someone may be looking at the Collection.
RECHECK_HOURS_SERIES_FILMS_ERROR = 1
#: The longest TMDB allows its data to be kept.
MAX_CACHE_DAYS = 180
LOOKUP_BATCH = 25
_LOCK_KEY = "discvault.film_grouping"

# The identifier row first, then the two spellings older writes left in metadata.
_FILM_ID_SQL = """
COALESCE(
    (
        SELECT NULLIF(TRIM(mi.identifier), '')
        FROM movie_identifiers mi
        WHERE mi.movie_id = m.id
          AND lower(mi.provider_id) = 'tmdb'
          AND lower(mi.identifier_type) = 'movie_id'
        ORDER BY mi.identifier
        LIMIT 1
    ),
    NULLIF(TRIM(m.metadata->>'tmdb_id'), ''),
    NULLIF(TRIM(m.metadata->>'tmdbId'), '')
)
"""


class GroupingError(Exception):
    """A refused request, with the HTTP status to answer it."""

    def __init__(self, message: str, status: int = 409, code: str = "no_longer_suggested"):
        super().__init__(message)
        self.status = status
        self.code = code


# --- The setting -----------------------------------------------------------


def read_setting(api, conn) -> dict[str, Any]:
    value = api.app_setting_value(conn, SETTING_KEY, {})
    value = value if isinstance(value, dict) else {}
    return {"enabled": bool(value.get("enabled")), "enabledAt": value.get("enabledAt") or None}


def write_setting(api, conn, enabled: bool, actor_id=None) -> dict[str, Any]:
    """Switch automatic grouping on or off.

    ``enabledAt`` is what keeps switching it on from touching anything: only
    discs added from that moment are grouped by themselves. Saving the same
    value again keeps it.
    """
    current = read_setting(api, conn)
    enabled_at = current["enabledAt"] if current["enabled"] and enabled else None
    if enabled and not enabled_at:
        with conn.cursor() as cur:
            cur.execute("SELECT now() AS now")
            enabled_at = cur.fetchone()["now"].isoformat()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM edition_vault_discs WHERE placed = false")
    value = {"enabled": bool(enabled), "enabledAt": enabled_at}
    api.set_app_setting_value(conn, SETTING_KEY, value, actor_id=actor_id)
    return value


# --- Reading the library ----------------------------------------------------


def _own_poster_url(api, movie: dict[str, Any]) -> str:
    """The poster the library shows for this record: DiscVault's own copy first.

    `metadata.poster_url` is the provider's address and stays that after the picture
    was downloaded, so reading it first would load the poster from TMDB every time.
    """
    asset = {
        key: movie.pop(f"poster_asset_{key}", None)
        for key in ("id", "storage_backend", "storage_key", "source_url", "provider_id")
    }
    metadata = movie.get("metadata") if isinstance(movie.get("metadata"), dict) else {}
    return api.media_asset_public_url({**asset, "kind": "poster"}) or api.first_usable_image(
        metadata.get("poster_url")
    )


def load_movies(api, conn, *, enabled_at: str | None = None) -> list[dict[str, Any]]:
    """Every live movie record with the facts the rules ask about."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                m.id,
                m.title,
                m.original_title,
                m.year,
                m.format,
                m.edition,
                m.barcode,
                m.media_type,
                m.metadata,
                m.created_at,
                m.created_at <= now() - make_interval(secs => %s) AS settled,
                COALESCE(m.created_at >= %s::timestamptz, false) AS added_since_enabled,
                {_FILM_ID_SQL} AS film_id,
                poster_asset.id AS poster_asset_id,
                poster_asset.storage_backend AS poster_asset_storage_backend,
                poster_asset.storage_key AS poster_asset_storage_key,
                poster_asset.source_url AS poster_asset_source_url,
                poster_asset.provider_id AS poster_asset_provider_id
            FROM movies m
            LEFT JOIN LATERAL (
                SELECT ma.id, ma.storage_backend, ma.storage_key, ma.source_url, ma.provider_id
                FROM entity_media em
                JOIN media_assets ma ON ma.id = em.media_id
                WHERE em.entity_type='movie' AND em.entity_id=m.id
                  AND em.deleted_at IS NULL AND em.hidden_at IS NULL
                  AND ma.kind='poster'
                ORDER BY em.is_primary DESC, em.sort_order, ma.created_at
                LIMIT 1
            ) poster_asset ON true
            WHERE m.deleted_at IS NULL
            """,
            (QUIET_SECONDS, enabled_at),
        )
        rows = cur.fetchall()
    movies = []
    for row in rows:
        movie = dict(row)
        movie["id"] = str(movie["id"])
        movie["poster_url"] = _own_poster_url(api, movie)
        film_id = str(movie.get("film_id") or "")
        is_movie = (normalize_media_type(movie.get("media_type")) or MEDIA_TYPE_MOVIE) == MEDIA_TYPE_MOVIE
        movie["film_id"] = film_id if is_movie and film_id.isdigit() else None
        movie["is_movie"] = is_movie
        movie["created_at"] = movie["created_at"].astimezone(timezone.utc).isoformat() if movie["created_at"] else ""
        movie["format_key"] = normalize_media_format(movie.get("format"))
        movies.append(movie)
    return movies


def eligible_discs(movies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        movie
        for movie in movies
        if movie["film_id"]
        and rules.is_disc_format(movie.get("format"), movie.get("format_key"))
        and not is_demo_metadata(movie.get("metadata"))
    ]


def with_untagged_films(movies: list[dict[str, Any]], series_films: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same records, those without a TMDB id recognised as a film of this series."""
    found = rules.match_untagged_films(
        series_films, [movie for movie in movies if movie["is_movie"] and not movie["film_id"]]
    )
    return [{**movie, "film_id": found[movie["id"]]} if movie["id"] in found else movie for movie in movies]


def load_containers(conn) -> list[dict[str, Any]]:
    """Live containers with their live members and their TMDB identifiers."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, container_type, title, metadata, created_at FROM containers WHERE deleted_at IS NULL"
        )
        containers = {
            str(row["id"]): {
                "id": str(row["id"]),
                "container_type": row["container_type"],
                "title": row["title"],
                "demo": is_demo_metadata(row["metadata"]),
                "created_at": row["created_at"].astimezone(timezone.utc).isoformat() if row["created_at"] else "",
                "identifiers": {},
                "movie_ids": [],
                "items": [],
            }
            for row in cur.fetchall()
        }
        cur.execute(
            "SELECT container_id, identifier_type, identifier FROM container_identifiers WHERE lower(provider_id)=%s",
            (rules.PROVIDER_ID,),
        )
        for row in cur.fetchall():
            container = containers.get(str(row["container_id"]))
            if container:
                container["identifiers"][row["identifier_type"]] = row["identifier"]
        cur.execute(
            """
            SELECT cm.container_id, cm.movie_id
            FROM container_movies cm
            JOIN movies m ON m.id = cm.movie_id AND m.deleted_at IS NULL
            ORDER BY cm.sort_order, cm.created_at
            """
        )
        for row in cur.fetchall():
            container = containers.get(str(row["container_id"]))
            if container and container["container_type"] != "collection":
                container["movie_ids"].append(str(row["movie_id"]))
        cur.execute("SELECT collection_id, item_type, item_id FROM collection_items ORDER BY sort_order, created_at")
        for row in cur.fetchall():
            container = containers.get(str(row["collection_id"]))
            if container and container["container_type"] == "collection":
                container["items"].append((row["item_type"], str(row["item_id"])))
    return list(containers.values())


def visible_movie_ids(api, conn, actor) -> set[str]:
    where, params = api.visible_movie_where_sql(conn, actor, "m")
    with conn.cursor() as cur:
        cur.execute(f"SELECT m.id FROM movies m WHERE {where}", tuple(params))
        return {str(row["id"]) for row in cur.fetchall()}


def series_cache(conn) -> dict[str, tuple[str, str] | None]:
    with conn.cursor() as cur:
        cur.execute("SELECT film_id, series_id, series_name FROM tmdb_film_series")
        return {
            row["film_id"]: (row["series_id"], row["series_name"] or "") if row["series_id"] else None
            for row in cur.fetchall()
        }


def _answer_user_id(actor) -> Any:
    return actor.get("id") if actor and actor.get("id") else ANONYMOUS_USER_ID


def read_answers(conn, actor) -> set[tuple[str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT series_id, film_id FROM series_suggestion_answers WHERE user_id=%s",
            (_answer_user_id(actor),),
        )
        return {(row["series_id"], row["film_id"]) for row in cur.fetchall()}


def record_answers(conn, actor, series_id: str, kind: str, film_ids: list[str], answer: str) -> None:
    """Remember a dismissed or accepted suggestion, so it does not return."""
    subjects = list(film_ids)
    if kind == "create":
        subjects.append("")
    with conn.cursor() as cur:
        for film_id in subjects:
            cur.execute(
                """
                INSERT INTO series_suggestion_answers (user_id, series_id, film_id, answer, answered_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (user_id, series_id, film_id)
                DO UPDATE SET answer=EXCLUDED.answer, answered_at=now()
                """,
                (_answer_user_id(actor), series_id, film_id, answer),
            )


# --- Writing containers ------------------------------------------------------


def _lock(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_LOCK_KEY,))


def _set_identifier(conn, container_id: str, identifier_type: str, identifier: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO container_identifiers (container_id, provider_id, identifier_type, identifier)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (container_id, rules.PROVIDER_ID, identifier_type, identifier),
        )
        # Also in metadata: that is what travels to the apps with the container.
        cur.execute(
            "UPDATE containers SET metadata = COALESCE(metadata, '{}'::jsonb) || %s, updated_at=now() WHERE id=%s",
            (Jsonb({"identifier_type": identifier_type, "identifier": identifier}), container_id),
        )


def _set_suggested(conn, container_id: str, suggested: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE containers SET metadata = COALESCE(metadata, '{}'::jsonb) || %s WHERE id=%s",
            (Jsonb({rules.SUGGESTED_KEY: suggested}), container_id),
        )


def mark_suggested_collections(conn, load_api) -> int:
    """Tell apart the series Collections made before ``SUGGESTED_KEY`` existed.

    The audit log says which ones a suggestion created. Each Collection is judged
    once. The caller owns the transaction.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, EXISTS (
                SELECT 1 FROM audit_events a
                WHERE a.event_type = 'container.created' AND a.target_id = c.id::text
                  AND a.metadata ? %s
            ) AS suggested
            FROM containers c
            JOIN container_identifiers ci ON ci.container_id = c.id
             AND lower(ci.provider_id) = %s AND ci.identifier_type = %s
            WHERE c.deleted_at IS NULL AND c.container_type = 'collection'
              AND NOT COALESCE(c.metadata, '{}'::jsonb) ? %s
            """,
            (rules.SERIES_IDENTIFIER_TYPE, rules.PROVIDER_ID, rules.SERIES_IDENTIFIER_TYPE, rules.SUGGESTED_KEY),
        )
        rows = cur.fetchall()
    for row in rows:
        _set_suggested(conn, row["id"], row["suggested"])
        if row["suggested"]:
            load_api().emit_container_change(conn, row["id"], operation="upsert")
    return sum(1 for row in rows if row["suggested"])


def without_suggested_collections(
    containers: list[dict[str, Any]], membership: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The library of a user who switched film series off.

    What such a Collection holds is then no longer inside anything, so its box
    sets and films stand in the library themselves. Nothing is deleted.
    """
    hidden = {
        str(item["id"]) for item in containers if (item.get("metadata") or {}).get(rules.SUGGESTED_KEY) is True
    }
    return (
        [item for item in containers if str(item["id"]) not in hidden],
        [row for row in membership if str(row.get("container_id")) not in hidden],
    )


def _create_container(
    api, conn, actor, *, container_type: str, title: str, year: str | None,
    identifier_type: str, identifier: str,
) -> str:
    container_id = uuid.uuid4()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO containers (id, public_id, container_type, title, year, owner_id, metadata, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, '{}'::jsonb, now(), now())
            """,
            (
                container_id,
                f"next-container-{container_id.hex[:12]}",
                container_type,
                title,
                year,
                api.actor_or_instance_owner_id(conn, actor),
            ),
        )
    _set_identifier(conn, str(container_id), identifier_type, identifier)
    api.audit_event(
        conn,
        event_type="container.created",
        category="admin",
        actor=actor or {"role": "system"},
        target_type="container",
        target_id=container_id,
        summary=f"Created {container_type} {title}",
        metadata={"containerType": container_type, "title": title, identifier_type: identifier},
    )
    return str(container_id)


def _add_vault_members(conn, vault_id: str, movie_ids: list[str]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(sort_order), 0)::int AS max_sort FROM container_movies WHERE container_id=%s",
            (vault_id,),
        )
        sort_order = int(cur.fetchone()["max_sort"])
        for movie_id in movie_ids:
            sort_order += 1
            cur.execute(
                """
                INSERT INTO container_movies (container_id, movie_id, sort_order, created_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (container_id, movie_id) DO NOTHING
                """,
                (vault_id, movie_id, sort_order),
            )
        cur.execute("UPDATE containers SET updated_at=now() WHERE id=%s", (vault_id,))


def _add_collection_items(conn, collection_id: str, units: list[tuple[str, str]]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(sort_order), 0)::int AS max_sort FROM collection_items WHERE collection_id=%s",
            (collection_id,),
        )
        sort_order = int(cur.fetchone()["max_sort"])
        for item_type, item_id in units:
            sort_order += 1
            cur.execute(
                """
                INSERT INTO collection_items (collection_id, item_type, item_id, sort_order, created_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (collection_id, item_type, item_id) DO NOTHING
                """,
                (collection_id, item_type, item_id, sort_order),
            )
        cur.execute("UPDATE containers SET updated_at=now() WHERE id=%s", (collection_id,))


def _announce(api, conn, container_id: str) -> None:
    api.emit_container_change(conn, container_id, operation="upsert")
    api.emit_container_membership_change(conn, container_id)


# --- Series suggestions ------------------------------------------------------


def suggestions(api, conn, actor) -> dict[str, Any]:
    movies = load_movies(api, conn)
    visible = visible_movie_ids(api, conn, actor)
    discs = [disc for disc in eligible_discs(movies) if disc["id"] in visible]
    cache = series_cache(conn)
    planned = rules.plan_series_suggestions(
        discs,
        load_containers(conn),
        {movie["id"]: movie["film_id"] for movie in movies},
        {film_id: series for film_id, series in cache.items() if series},
        read_answers(conn, actor),
    )
    known_films = series_films_cache(conn, [item["seriesId"] for item in planned])
    if known_films:
        seen = [movie for movie in movies if movie["id"] in visible]
        wishes = wishlist_films(conn, actor)
        for item in planned:
            if item["seriesId"] in known_films:
                films = known_films[item["seriesId"]]["films"]
                owned = {disc["film_id"] for disc in eligible_discs(with_untagged_films(seen, films))}
                progress = rules.series_progress(films, owned, _today())
                item.update(progress, missing=_public_missing(progress["missing"], wishes))
    return {
        "suggestions": planned,
        # Films whose series has not been looked up yet, so an empty list can
        # say "still looking" instead of "nothing".
        "pendingFilms": len({disc["film_id"] for disc in discs} - set(cache)),
    }


# --- Missing films -----------------------------------------------------------


#: A device that keeps its own preferences (App-Guidance ``display-preferences-sync.md``
#: §4a) says so on a read: ``?filmSeries=1``.
DEVICE_SERIES_ARG = "filmSeries"


def series_enabled(api, conn, actor, *, on_this_device: bool = False) -> bool:
    """The user's switch, unless the asking device has film series on for itself."""
    if on_this_device:
        return True
    preferences = api.app_effective_preferences(conn, actor.get("id") if actor else None)
    return preferences.get(SERIES_PREFERENCE) is not False


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def series_films_cache(conn, series_ids: list[str]) -> dict[str, dict[str, Any]]:
    """``{series_id: {"films": [...], "due": bool}}`` for the series looked up."""
    if not series_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT series_id, films, retry_after <= now() AS due
            FROM tmdb_series_films
            WHERE series_id = ANY(%s)
              AND checked_at > now() - make_interval(days => %s)
              AND jsonb_array_length(films) > 0
            """,
            (series_ids, MAX_CACHE_DAYS),
        )
        return {row["series_id"]: {"films": row["films"], "due": row["due"]} for row in cur.fetchall()}


def wishlist_films(conn, actor) -> dict[str, set]:
    """What this user's wishlist holds: TMDB film ids, and title and year where
    an entry (typed in, imported) carries no TMDB id."""
    wishes: dict[str, set] = {"ids": set(), "titles": set()}
    if not actor or not actor.get("id"):
        return wishes
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT title, year, snapshot->>'tmdb_id' AS tmdb_id,
                   COALESCE(NULLIF(snapshot->>'tmdb_media_type', ''), 'movie') AS media_type
            FROM wishlist_items WHERE user_id=%s
            """,
            (actor["id"],),
        )
        for row in cur.fetchall():
            if not row["tmdb_id"]:
                wishes["titles"].add((rules.title_key(row["title"]), str(row["year"] or "")))
            elif row["media_type"] == "movie":
                wishes["ids"].add(row["tmdb_id"])
    return wishes


def _public_missing(films: list[dict[str, Any]], wishes: dict[str, set]) -> list[dict[str, Any]]:
    public = []
    for film in films:
        year = film["releaseDate"][:4]
        public.append(
            {
                "filmId": film["filmId"],
                "title": film["title"],
                "year": year,
                "posterUrl": film.get("posterUrl") or "",
                "onWishlist": film["filmId"] in wishes["ids"]
                or (rules.title_key(film["title"]), year) in wishes["titles"],
            }
        )
    return public


def _public_films(
    api, conn, actor, series_films, missing, inside, movies, library, film_by_movie, containers
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The Collection as single films in series order, and what is not of the series."""
    by_id = {movie["id"]: movie for movie in movies}
    # A disc in a box set and in a Vault is named after the box set it came in.
    boxes = sorted(
        (item for item in containers if item["container_type"] in {"box_set", "vault"}),
        key=lambda item: (item["container_type"] != "box_set", item["created_at"], item["id"]),
    )
    may_see: dict[str, bool] = {}
    held_in: dict[str, dict[str, Any]] = {}
    for box in boxes:
        for movie_id in box["movie_ids"]:
            if movie_id not in by_id or movie_id in held_in:
                continue
            if box["id"] not in may_see:
                may_see[box["id"]] = api.actor_can_view_container(conn, actor, uuid.UUID(box["id"]))
            if may_see[box["id"]]:
                held_in[movie_id] = {"id": box["id"], "containerType": box["container_type"], "title": box["title"] or ""}

    def public(movie, film=None):
        film = film or {}
        return {
            "movieId": movie["id"],
            "title": movie.get("title") or film.get("title") or "",
            "year": str(movie.get("year") or "") or str(film.get("releaseDate") or "")[:4],
            "format": movie.get("format") or "",
            "posterUrl": movie.get("poster_url") or film.get("posterUrl") or "",
            "partOf": held_in.get(movie["id"]),
        }

    arranged, others = rules.arrange_series(
        series_films,
        {film["filmId"] for film in missing},
        [by_id[movie_id] for movie_id in dict.fromkeys(inside) if movie_id in by_id],
        library,
        film_by_movie,
        {movie_id: box["id"] for movie_id, box in held_in.items()},
    )
    missing_ids = {film["filmId"] for film in missing}
    return [
        {
            "filmId": entry["film"]["filmId"],
            "title": entry["film"]["title"],
            "year": str(entry["film"].get("releaseDate") or "")[:4],
            "releaseDate": entry["film"].get("releaseDate") or "",
            "owned": entry["film"]["filmId"] not in missing_ids,
            "copies": [public(movie, entry["film"]) for movie in entry["copies"]],
        }
        for entry in arranged
    ], [public(movie) for movie in others]


def missing_films(api, conn, actor, container_id: str, *, on_this_device: bool = False) -> dict[str, Any]:
    """The state of a Collection that belongs to a film series.

    ``state`` is ``ok``, or why there is nothing to show: ``off`` (the user's
    switch), ``no_series``, or ``unavailable`` (no TMDB key, or no answer).
    Holds no transaction while TMDB is asked. Creates and changes no record.
    """
    if not series_enabled(api, conn, actor, on_this_device=on_this_device):
        return {"state": "off"}
    containers = load_containers(conn)
    collection = next((item for item in containers if item["id"] == container_id), None)
    if not collection or collection["container_type"] != "collection" or collection["demo"]:
        return {"state": "no_series"}
    movies = load_movies(api, conn)
    film_by_movie = {movie["id"]: movie["film_id"] for movie in movies}
    series_by_film = {film_id: series for film_id, series in series_cache(conn).items() if series}
    series = rules.series_of_collection(collection, containers, film_by_movie, series_by_film)
    if not series:
        return {"state": "no_series"}
    series_id, series_name = series

    # Without the plugin or its key the feature is absent, cached or not: a
    # missing film opens on TMDB data too.
    fetch = tmdb_series_films_fetcher(conn)
    if not fetch:
        return {"state": "unavailable"}
    known = series_films_cache(conn, [series_id]).get(series_id)
    if (known is None or known["due"]) and _series_films_due(conn, series_id):
        _look_up_each(conn, [series_id], fetch, store_series_films)
        known = series_films_cache(conn, [series_id]).get(series_id)
    if known is None:
        return {"state": "unavailable"}

    visible = visible_movie_ids(api, conn, actor)
    movies = with_untagged_films([movie for movie in movies if movie["id"] in visible], known["films"])
    film_by_movie = {movie["id"]: movie["film_id"] for movie in movies}
    library = eligible_discs(movies)
    progress = rules.series_progress(known["films"], {disc["film_id"] for disc in library}, _today())
    containers_by_id = {item["id"]: item for item in containers}
    item_films = []
    inside: list[str] = []
    empty_items = []
    for item_type, item_id in collection["items"]:
        members = {item_id} if item_type == "movie" else rules.collection_movie_ids(item_id, containers_by_id)
        item_films.append((item_id, {film_by_movie.get(movie_id) for movie_id in members & visible}))
        if item_type != "movie" and not members & visible:
            empty_items.append(item_id)
        # In the order of the box set itself, where the item is one.
        order = containers_by_id.get(item_id, {}).get("movie_ids") or []
        inside += [movie_id for movie_id in order if movie_id in members] + sorted(members - set(order))
    anchors = rules.anchor_missing_films(
        known["films"], {film["filmId"] for film in progress["missing"]}, item_films
    )
    missing = _public_missing(progress["missing"], wishlist_films(conn, actor))
    films, others = _public_films(
        api, conn, actor, known["films"], progress["missing"], inside, movies, library, film_by_movie, containers
    )
    return {
        "state": "ok",
        "seriesId": series_id,
        "seriesName": series_name,
        **progress,
        "films": films,
        "others": others,
        # Containers with nothing to take apart, so still shown as they are.
        "emptyItemIds": empty_items,
        "missing": [{**film, "afterItemId": anchors[film["filmId"]]} for film in missing],
    }


def _current_suggestion(api, conn, actor, series_id: str) -> dict[str, Any]:
    for suggestion in suggestions(api, conn, actor)["suggestions"]:
        if suggestion["seriesId"] == series_id:
            return suggestion
    raise GroupingError("This suggestion is no longer open")


def _selected_films(suggestion: dict[str, Any], film_ids: list[str]) -> list[str]:
    offered = [entry["filmId"] for entry in suggestion["films"]]
    selected = [film_id for film_id in offered if film_id in set(film_ids)]
    if not selected:
        raise GroupingError("These films are no longer suggested")
    return selected


def accept_suggestion(api, conn, actor, series_id: str, film_ids: list[str]) -> dict[str, Any]:
    """Create or extend the series' Collection. The caller owns the transaction."""
    _lock(conn)
    suggestion = _current_suggestion(api, conn, actor, series_id)
    selected = _selected_films(suggestion, film_ids)

    # Recomputed for the films actually chosen: the units of an unchosen film
    # must not come along.
    movies = load_movies(api, conn)
    film_by_movie = {movie["id"]: movie["film_id"] for movie in movies}
    containers = load_containers(conn)
    series_by_film = {film_id: series for film_id, series in series_cache(conn).items() if series}
    units: list[tuple[str, str]] = []
    for entry in suggestion["films"]:
        if entry["filmId"] not in selected:
            continue
        for movie_id in entry["movieIds"]:
            unit = rules.unit_for_disc(
                movie_id, entry["filmId"], series_id, containers, film_by_movie, series_by_film
            )
            if unit not in units:
                units.append(unit)

    created = suggestion["kind"] == "create"
    if created:
        collection_id = _create_container(
            api,
            conn,
            actor,
            container_type="collection",
            title=suggestion["seriesName"],
            year=None,
            identifier_type=rules.SERIES_IDENTIFIER_TYPE,
            identifier=series_id,
        )
        _set_suggested(conn, collection_id, True)
    else:
        collection_id = suggestion["collectionId"]
        _set_identifier(conn, collection_id, rules.SERIES_IDENTIFIER_TYPE, series_id)
    _add_collection_items(conn, collection_id, units)
    _announce(api, conn, collection_id)
    record_answers(conn, actor, series_id, suggestion["kind"], selected, "accepted")
    return {"containerId": collection_id, "created": created, "added": len(units)}


def dismiss_suggestion(api, conn, actor, series_id: str, kind: str, film_ids: list[str]) -> None:
    if kind not in {"create", "add"}:
        raise GroupingError("kind must be create or add", 400, "invalid_kind")
    record_answers(conn, actor, series_id, kind, film_ids, "dismissed")


# --- Edition Vaults ----------------------------------------------------------


def edition_preview(api, conn, actor) -> list[dict[str, Any]]:
    movies = load_movies(api, conn)
    visible = visible_movie_ids(api, conn, actor)
    return rules.plan_edition_groups(
        [disc for disc in eligible_discs(movies) if disc["id"] in visible],
        load_containers(conn),
        {movie["id"]: movie["film_id"] for movie in movies},
    )


def _apply_group(api, conn, actor, group: dict[str, Any], years: dict[str, Any]) -> str:
    movie_ids = [disc["movieId"] for disc in group["discs"]]
    if group["action"] == "create":
        vault_id = _create_container(
            api,
            conn,
            actor,
            container_type="vault",
            title=group["title"],
            year=next((years[movie_id] for movie_id in movie_ids if years.get(movie_id)), None),
            identifier_type=rules.EDITION_IDENTIFIER_TYPE,
            identifier=group["filmId"],
        )
    else:
        vault_id = group["vaultId"]
        _set_identifier(conn, vault_id, rules.EDITION_IDENTIFIER_TYPE, group["filmId"])
    _add_vault_members(conn, vault_id, movie_ids)
    _announce(api, conn, vault_id)
    for movie_id in movie_ids:
        _remember_disc(conn, movie_id, placed=True)
    return vault_id


def _remember_disc(conn, movie_id: str, *, placed: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO edition_vault_discs (movie_id, placed, seen_at)
            VALUES (%s, %s, now())
            ON CONFLICT (movie_id)
            DO UPDATE SET placed = edition_vault_discs.placed OR EXCLUDED.placed, seen_at=now()
            """,
            (movie_id, placed),
        )


def apply_edition_groups(api, conn, actor, film_ids: list[str]) -> dict[str, Any]:
    """Group the previewed films the user confirmed. The caller owns the transaction."""
    _lock(conn)
    wanted = set(film_ids)
    groups = [group for group in edition_preview(api, conn, actor) if group["filmId"] in wanted]
    if not groups:
        raise GroupingError("There is nothing left to group for these films")
    years = {movie["id"]: movie.get("year") for movie in load_movies(api, conn)}
    vault_ids = [_apply_group(api, conn, actor, group, years) for group in groups]
    return {
        "vaultIds": vault_ids,
        "created": sum(1 for group in groups if group["action"] == "create"),
        "extended": sum(1 for group in groups if group["action"] == "add"),
    }


def _library_is_quiet(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1 FROM idempotency_records
            WHERE key LIKE 'sync:%%' AND created_at > now() - make_interval(secs => %s)
            LIMIT 1
            """,
            (QUIET_SECONDS,),
        )
        return cur.fetchone() is None


def run_automatic_grouping(api, conn) -> dict[str, Any]:
    """Group discs added since the setting was switched on.

    Each disc is considered once. The caller owns the transaction.
    """
    setting = read_setting(api, conn)
    if not setting["enabled"] or not setting["enabledAt"] or not _library_is_quiet(conn):
        return {"created": 0, "extended": 0}
    _lock(conn)
    movies = load_movies(api, conn, enabled_at=setting["enabledAt"])
    discs = eligible_discs(movies)
    with conn.cursor() as cur:
        cur.execute("SELECT movie_id, placed FROM edition_vault_discs")
        ledger = {str(row["movie_id"]): bool(row["placed"]) for row in cur.fetchall()}
    new = [disc for disc in discs if disc["added_since_enabled"] and disc["id"] not in ledger]
    # A film with a disc that is only just in waits as a whole.
    unsettled = {disc["film_id"] for disc in new if not disc["settled"]}
    new_ids = {disc["id"] for disc in new if disc["film_id"] not in unsettled}
    if not new_ids:
        return {"created": 0, "extended": 0}
    groups = rules.plan_edition_groups(
        [disc for disc in discs if disc["film_id"] not in unsettled],
        load_containers(conn),
        {movie["id"]: movie["film_id"] for movie in movies},
        placed={movie_id for movie_id, placed in ledger.items() if placed},
        new_disc_ids=new_ids,
    )
    years = {movie["id"]: movie.get("year") for movie in movies}
    for group in groups:
        _apply_group(api, conn, None, group, years)
    for movie_id in new_ids:
        _remember_disc(conn, movie_id, placed=False)
    return {
        "created": sum(1 for group in groups if group["action"] == "create"),
        "extended": sum(1 for group in groups if group["action"] == "add"),
    }


# --- The series of a film ----------------------------------------------------


def films_to_look_up(conn, *, limit: int = LOOKUP_BATCH) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT film.film_id
            FROM (
                SELECT {_FILM_ID_SQL} AS film_id, m.created_at
                FROM movies m
                WHERE m.deleted_at IS NULL
                  AND upper(COALESCE(NULLIF(m.media_type, ''), 'MOVIE')) = 'MOVIE'
                  AND COALESCE(m.metadata->>'demo_library', '') <> 'true'
            ) film
            LEFT JOIN tmdb_film_series cached ON cached.film_id = film.film_id
            WHERE film.film_id ~ '^[0-9]+$'
              AND (cached.film_id IS NULL OR cached.retry_after <= now())
            GROUP BY film.film_id
            ORDER BY MIN(film.created_at), film.film_id
            LIMIT %s
            """,
            (limit,),
        )
        return [row["film_id"] for row in cur.fetchall()]


def store_series(conn, film_id: str, series: dict[str, Any] | None, *, failed: bool = False) -> None:
    if failed:
        # Keep what is known; only try again later.
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tmdb_film_series (film_id, checked_at, retry_after)
                VALUES (%s, now(), now() + make_interval(days => %s))
                ON CONFLICT (film_id) DO UPDATE SET retry_after=EXCLUDED.retry_after
                """,
                (film_id, RECHECK_DAYS_AFTER_ERROR),
            )
        return
    series_id = str((series or {}).get("id") or "").strip() or None
    name = str((series or {}).get("name") or "").strip() or None
    if not name:
        series_id = None
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tmdb_film_series (film_id, series_id, series_name, checked_at, retry_after)
            VALUES (%s, %s, %s, now(), now() + make_interval(days => %s))
            ON CONFLICT (film_id) DO UPDATE SET
                series_id=EXCLUDED.series_id,
                series_name=EXCLUDED.series_name,
                checked_at=EXCLUDED.checked_at,
                retry_after=EXCLUDED.retry_after
            """,
            (
                film_id,
                series_id,
                name if series_id else None,
                RECHECK_DAYS_WITH_SERIES if series_id else RECHECK_DAYS_WITHOUT_SERIES,
            ),
        )


def _series_films_due(conn, series_id: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM tmdb_series_films WHERE series_id=%s AND retry_after > now()", (series_id,))
        return cur.fetchone() is None


def series_to_look_up(conn, *, limit: int = LOOKUP_BATCH) -> list[str]:
    """Series with at least two films in the library: the ones suggested."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT film.series_id
            FROM (
                SELECT DISTINCT membership.series_id, membership.film_id
                FROM tmdb_film_series membership
                JOIN (SELECT {_FILM_ID_SQL} AS film_id FROM movies m WHERE m.deleted_at IS NULL) held
                  ON held.film_id = membership.film_id
                WHERE membership.series_id IS NOT NULL
            ) film
            LEFT JOIN tmdb_series_films cached ON cached.series_id = film.series_id
            WHERE cached.series_id IS NULL OR cached.retry_after <= now()
            GROUP BY film.series_id
            HAVING count(*) >= 2
            ORDER BY film.series_id
            LIMIT %s
            """,
            (limit,),
        )
        return [row["series_id"] for row in cur.fetchall()]


def store_series_films(conn, series_id: str, result: dict[str, Any] | None) -> None:
    """Keep the films of a series; ``None`` is a failure, and keeps what is known."""
    films = (result or {}).get("films") or []
    with conn.cursor() as cur:
        if result is None:
            cur.execute(
                """
                INSERT INTO tmdb_series_films (series_id, retry_after)
                VALUES (%s, now() + make_interval(hours => %s))
                ON CONFLICT (series_id) DO UPDATE SET retry_after=EXCLUDED.retry_after
                """,
                (series_id, RECHECK_HOURS_SERIES_FILMS_ERROR),
            )
            return
        cur.execute(
            """
            INSERT INTO tmdb_series_films (series_id, films, checked_at, retry_after)
            VALUES (%s, %s, now(), now() + make_interval(days => %s))
            ON CONFLICT (series_id) DO UPDATE SET
                films=EXCLUDED.films, checked_at=EXCLUDED.checked_at, retry_after=EXCLUDED.retry_after
            """,
            (series_id, Jsonb(films), RECHECK_DAYS_SERIES_FILMS),
        )


def _look_up_each(conn, ids: list[str], fetch, store) -> dict[str, int]:
    """Ask TMDB about each id and store the answer.

    ``fetch(id)`` returns the plugin's execution result; ``store(conn, id,
    result)`` gets None for a failure. No transaction is held while it runs.
    Three failures in a row end the batch.
    """
    conn.commit()
    summary = {"requested": len(ids), "stored": 0, "failed": 0}
    failures = 0
    for item_id in ids:
        try:
            execution = fetch(item_id)
        except Exception:  # noqa: BLE001 - one lookup must not stop the worker
            logger.warning("series lookup failed for TMDB id %s", item_id, exc_info=True)
            execution = None
        if isinstance(execution, dict) and execution.get("state") == "entrypoint_unavailable":
            # An older installed plugin. Nothing to remember.
            break
        result = execution.get("result") if isinstance(execution, dict) else None
        ok = isinstance(execution, dict) and execution.get("status") == "ok" and isinstance(result, dict)
        ok = ok and result.get("status") in {"hit", "miss"}
        with conn.transaction():
            store(conn, item_id, result if ok else None)
        conn.commit()
        if ok:
            summary["stored"] += 1
            failures = 0
        else:
            summary["failed"] += 1
            failures += 1
            if failures >= 3:
                break
    return summary


def look_up_series(conn, fetch, *, limit: int = LOOKUP_BATCH) -> dict[str, int]:
    """Ask TMDB for the series of films not looked up yet."""

    def store(conn, film_id, result):
        store_series(conn, film_id, (result or {}).get("series"), failed=result is None)

    return _look_up_each(conn, films_to_look_up(conn, limit=limit), fetch, store)


def look_up_series_films(conn, fetch, *, limit: int = LOOKUP_BATCH) -> dict[str, int]:
    """Ask TMDB which films are in the series of the library."""
    return _look_up_each(conn, series_to_look_up(conn, limit=limit), fetch, store_series_films)


# --- The worker --------------------------------------------------------------


def _tmdb_fetcher(conn, entrypoint: str, argument: str):
    """``fetch(id)`` over the configured TMDB plugin, or None without one."""
    plugin = next(
        (item for item in metadata_source_plugins(conn) if str(item.get("id") or "") == TMDB_PLUGIN_ID),
        None,
    )
    if not plugin:
        return None
    config = plugin_config_from_db(conn, TMDB_PLUGIN_ID)
    if plugin_requires_config(plugin, config, entrypoint):
        return None
    context = plugin_execution_context(conn, plugin, config)
    return lambda item_id: run_plugin_entrypoint(TMDB_PLUGIN_ID, entrypoint, {argument: item_id}, context)


def tmdb_series_fetcher(conn):
    return _tmdb_fetcher(conn, SERIES_ENTRYPOINT, "tmdbId")


def tmdb_series_films_fetcher(conn):
    return _tmdb_fetcher(conn, SERIES_FILMS_ENTRYPOINT, "seriesId")


def run_worker_pass(conn, load_api) -> dict[str, Any]:
    """One round of the periodic work: group new discs, then look up series.

    ``load_api`` imports the application only when there is grouping to do.
    """
    summary: dict[str, Any] = {}
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM app_settings WHERE key=%s", (SETTING_KEY,))
        row = cur.fetchone()
    conn.commit()
    if row and isinstance(row["value"], dict) and row["value"].get("enabled"):
        api = load_api()
        with conn.transaction():
            summary["vaults"] = run_automatic_grouping(api, conn)
        conn.commit()
    with conn.transaction():
        summary["suggestedCollections"] = mark_suggested_collections(conn, load_api)
    conn.commit()
    fetch = tmdb_series_fetcher(conn)
    conn.commit()
    if fetch:
        summary["series"] = look_up_series(conn, fetch)
        summary["seriesFilms"] = look_up_series_films(conn, tmdb_series_films_fetcher(conn))
    return summary


# --- Routes ------------------------------------------------------------------


def _film_ids(body: dict[str, Any], api) -> list[str]:
    values = body.get("filmIds")
    if not isinstance(values, list) or not values or len(values) > 500:
        raise api.NextApiError("filmIds must be a list of 1 to 500 TMDB film ids", 400)
    return [str(value) for value in values]


def register_film_grouping_routes(flask_app, *, connect, api) -> None:
    """The routes of App-Guidance containers spec §7."""
    from flask import request

    def body_object() -> dict[str, Any]:
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            raise api.NextApiError("Request body must be an object", 400)
        return body

    def on_this_device() -> bool:
        return request.args.get(DEVICE_SERIES_ARG) == "1"

    def refused(exc: GroupingError):
        return api.NextApiError(str(exc), exc.status, exc.code)

    @flask_app.get("/api/next/collection-suggestions")
    def collection_suggestions():
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            if not series_enabled(api, conn, actor, on_this_device=on_this_device()):
                return api.response({"status": "ok", "enabled": False, "suggestions": [], "pendingFilms": 0})
            found = suggestions(api, conn, actor)
        # The units are how the server adds a suggestion, not part of the API.
        public = [{key: value for key, value in item.items() if key != "units"} for item in found["suggestions"]]
        return api.response({"status": "ok", "enabled": True, "suggestions": public, "pendingFilms": found["pendingFilms"]})

    @flask_app.get("/api/next/containers/<container_id>/missing-films")
    def collection_missing_films(container_id: str):
        container_uuid = api.parse_uuid(container_id, "containerId")
        with connect() as conn:
            actor = api.require_any_next_permission(
                conn,
                ("containers.view", "collection.view", "collection.view_own", "collection.view_group", "collection.view_all"),
            )
            if not api.actor_can_view_container(conn, actor, container_uuid):
                raise api.NextApiError("Container not found", 404)
            found = missing_films(api, conn, actor, str(container_uuid), on_this_device=on_this_device())
        return api.response({"status": "ok", **found})

    @flask_app.post("/api/next/collection-suggestions/<series_id>/accept")
    def accept_collection_suggestion(series_id: str):
        body = body_object()
        film_ids = _film_ids(body, api)
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            try:
                with conn.transaction():
                    result = accept_suggestion(api, conn, actor, series_id, film_ids)
            except GroupingError as exc:
                raise refused(exc)
            api.capture_collection_value_snapshot(conn, actor)
        return api.response({"status": "ok", **result})

    @flask_app.post("/api/next/collection-suggestions/<series_id>/dismiss")
    def dismiss_collection_suggestion(series_id: str):
        body = body_object()
        kind = str(body.get("kind") or "")
        film_ids = _film_ids(body, api)
        if not series_id.isdigit():
            raise api.NextApiError("seriesId must be a TMDB series id", 400)
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            try:
                with conn.transaction():
                    dismiss_suggestion(api, conn, actor, series_id, kind, film_ids)
            except GroupingError as exc:
                raise refused(exc)
        return api.response({"status": "ok"})

    def edition_status(conn, actor) -> dict[str, Any]:
        return {
            "status": "ok",
            **read_setting(api, conn),
            "canChange": api.actor_effective_has_permission(actor, "admin.edit_settings"),
        }

    @flask_app.get("/api/next/edition-vaults")
    def edition_vault_status():
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            payload = edition_status(conn, actor)
        return api.response(payload)

    @flask_app.put("/api/next/edition-vaults")
    def set_edition_vaults():
        enabled = body_object().get("enabled")
        if not isinstance(enabled, bool):
            raise api.NextApiError("enabled must be true or false", 400)
        with connect() as conn:
            actor = api.require_next_permission(conn, "admin.edit_settings")
            with conn.transaction():
                write_setting(api, conn, enabled, actor_id=actor.get("id"))
                api.audit_event(
                    conn,
                    event_type="library.edition_vaults_changed",
                    category="admin",
                    actor=actor,
                    target_type="setting",
                    target_id=SETTING_KEY,
                    summary="Switched automatic edition Vaults " + ("on" if enabled else "off"),
                    metadata={"enabled": enabled},
                )
            payload = edition_status(conn, actor)
        return api.response(payload)

    @flask_app.get("/api/next/edition-vaults/preview")
    def preview_edition_vaults():
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            groups = edition_preview(api, conn, actor)
        return api.response({"status": "ok", "groups": groups})

    @flask_app.post("/api/next/edition-vaults/apply")
    def apply_edition_vaults():
        film_ids = _film_ids(body_object(), api)
        with connect() as conn:
            actor = api.require_next_permission(conn, "containers.edit")
            try:
                with conn.transaction():
                    result = apply_edition_groups(api, conn, actor, film_ids)
            except GroupingError as exc:
                raise refused(exc)
            api.capture_collection_value_snapshot(conn, actor)
        return api.response({"status": "ok", **result})

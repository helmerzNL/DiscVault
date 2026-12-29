"""Which films still lack a real cover of their own release, and what happens when one arrives.

MovieVault shows a general film poster where it has no cover of a release. In the
index that poster is marked `license: unverified-fan-submitted`; a release with no
poster at all lacks a cover just the same (App-Guidance sync-contract §4h). DiscVault
asks the owner of such a disc to scan it, and sends the scan over the own-images
contribution route that already exists (`contributing-own-photos-as-posters.md` §5b).

Everything here reads the instance's own copy of the catalogue. Nothing is sent.
"""

from __future__ import annotations

from uuid import UUID
from typing import Any

# The barcode rules live in `next_movievault_v2_field_corrections`, which imports
# `next_metadata`, which imports this module. It is therefore imported where used.
try:
    from .next_demo_library import is_demo_metadata
    from .next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from .next_settings_store import _table_exists, _text
except ImportError:  # pragma: no cover - supports direct module execution
    from next_demo_library import is_demo_metadata
    from next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from next_settings_store import _table_exists, _text

TABLE = "movievault_v2_cover_awaited"

#: The licence MovieVault puts on the general film poster it shows while no cover
#: of the release exists.
FALLBACK_LICENSE = "unverified-fan-submitted"

WANTED = "wanted"
SENT = "sent"


def has_real_cover(poster: Any) -> bool:
    """Whether a release's `poster` is a cover of that release, not a stand-in."""
    return isinstance(poster, dict) and bool(poster) and poster.get("license") != FALLBACK_LICENSE


def _rows(conn: Any, query: str, parameters: tuple[Any, ...]) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(query, parameters)
        return [dict(row) for row in cur.fetchall()]


def resolve_releases(conn: Any, movies: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """`{movie id: release row}` for many films at once.

    The same answer `next_movievault_v2_field_corrections.resolve_target` gives one
    film at a time, which is also what the contribution route sends to. Asking for
    a cover of one release and then sending the scan to another would put a cover
    on the wrong edition, so the two are held together by a test.
    """
    try:
        from .next_movievault_v2_field_corrections import _active_generation, _barcode_lookup_hashes
    except ImportError:  # pragma: no cover - supports direct module execution
        from next_movievault_v2_field_corrections import _active_generation, _barcode_lookup_hashes

    generation = _active_generation(conn) if movies else None
    if not generation:
        return {}
    ids = [movie["id"] for movie in movies]
    stored: dict[str, str] = {}
    for row in _rows(
        conn,
        "SELECT movie_id, identifier FROM movie_identifiers "
        "WHERE provider_id = %s AND identifier_type = 'movie_id' AND movie_id = ANY(%s) "
        "ORDER BY identifier",
        (MOVIEVAULT_V2_PLUGIN_ID, ids),
    ):
        stored.setdefault(str(row["movie_id"]), str(row["identifier"]).lower())

    hashes = {str(movie["id"]): _barcode_lookup_hashes(movie.get("barcode")) for movie in movies}
    claimants: dict[str, set[tuple[str, str]]] = {}
    for row in _rows(
        conn,
        "SELECT lookup_hash, entity_type, entity_id FROM movievault_v2_lookup_hashes "
        "WHERE generation = %s AND lookup_hash = ANY(%s)",
        (generation, sorted({value for values in hashes.values() for value in values})),
    ):
        claimants.setdefault(row["lookup_hash"], set()).add((str(row["entity_type"]), str(row["entity_id"])))

    named: dict[str, set[tuple[str, str]]] = {
        movie_id: set().union(*(claimants.get(value, set()) for value in values)) if values else set()
        for movie_id, values in hashes.items()
    }
    wanted_ids = {value for value in stored.values()}
    wanted_ids |= {entity_id for found in named.values() for kind, entity_id in found if kind == "release"}
    releases = {
        str(row["release_id"]): row
        for row in _rows(
            conn,
            "SELECT release_id, release_title, canonical_title, edition, format, poster "
            "FROM movievault_v2_releases WHERE generation = %s AND release_id = ANY(%s::uuid[])",
            (generation, sorted(value for value in wanted_ids if _is_uuid(value))),
        )
    }

    resolved: dict[str, dict[str, Any]] = {}
    for movie in movies:
        movie_id = str(movie["id"])
        found = named[movie_id]
        only = next(iter(found)) if len(found) == 1 else None
        named_release = only[1] if only and only[0] == "release" else None
        release_id = stored.get(movie_id)
        release = releases.get(release_id) if release_id else None
        if release and (("release", release_id) in found or not named_release):
            theirs = str(release.get("format") or "").casefold()
            ours = str(movie.get("format") or "").casefold()
            other_disc = bool(theirs and ours) and ("dvd" in theirs) != ("dvd" in ours)
            if not (not found and hashes[movie_id] and other_disc):
                resolved[movie_id] = release
            continue
        if named_release and named_release in releases:
            resolved[movie_id] = releases[named_release]
    return resolved


def _is_uuid(value: Any) -> bool:
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _sent_releases(conn: Any, release_ids: list[str]) -> set[str]:
    """Releases for which this server already has a front cover on its way.

    A refused or failed send does not count: the disc still needs a cover, and
    another photograph may well be accepted.
    """
    if not release_ids or not _table_exists(conn, "movievault_v2_asset_contributions"):
        return set()
    return {
        str(row["release_id"])
        for row in _rows(
            conn,
            "SELECT release_id FROM movievault_v2_asset_contributions "
            "WHERE asset_type = 'front_cover' AND status NOT IN ('rejected', 'failed') "
            "AND release_id::text = ANY(%s)",
            (release_ids,),
        )
    }


def cover_requests(conn: Any, movies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The films among `movies` whose release has no real cover, with where that stands.

    Each movie needs `id`, `barcode`, `format` and `metadata`. Demo records are
    invented and are never asked about.
    """
    if not _table_exists(conn, "movievault_v2_releases"):
        return []
    real = [movie for movie in movies if not is_demo_metadata(movie.get("metadata"))]
    missing = {
        movie_id: release
        for movie_id, release in resolve_releases(conn, real).items()
        if not has_real_cover(release.get("poster"))
    }
    sent = _sent_releases(conn, sorted({str(release["release_id"]) for release in missing.values()}))
    return [
        {
            "movieId": movie_id,
            "releaseId": str(release["release_id"]),
            "releaseTitle": _text(release.get("release_title")) or _text(release.get("canonical_title")) or None,
            "edition": _text(release.get("edition")) or None,
            "format": _text(release.get("format")) or None,
            "state": SENT if str(release["release_id"]) in sent else WANTED,
        }
        for movie_id, release in missing.items()
    ]


# --- taking over a cover that arrives ----------------------------------------


def note_awaited(conn: Any, requests: list[dict[str, Any]]) -> None:
    """Remember which films were seen without a real cover."""
    if not requests or not _table_exists(conn, TABLE):
        return
    with conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO {TABLE} (movie_id, release_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(item["movieId"], item["releaseId"]) for item in requests],
        )


def arrived_covers(conn: Any, *, limit: int) -> list[str]:
    """Films that waited for a cover whose release has one now, downloaded and ready.

    Each is returned once: its row goes. A film whose artwork is locked is
    dropped without being returned, because the owner chose what it shows.

    Only a film that was *seen waiting* is ever returned, so an installation that
    upgrades does not have the artwork of its whole library fetched again.
    """
    if not _table_exists(conn, TABLE) or not _table_exists(conn, "movievault_v2_poster_cache"):
        return []
    rows = _rows(
        conn,
        f"""
        SELECT w.movie_id, w.release_id,
               LOWER(COALESCE(m.metadata->>'poster_locked', 'false')) IN ('true', '1', 'yes') AS locked
        FROM {TABLE} w
        JOIN movies m ON m.id = w.movie_id AND m.deleted_at IS NULL
        JOIN movievault_v2_sync_state s ON s.plugin_id = %s
        JOIN movievault_v2_releases r ON r.generation = s.active_generation AND r.release_id = w.release_id
        JOIN movievault_v2_poster_cache pc
          ON pc.asset_id = r.poster->>'assetId'
         AND pc.variant = 'display'
         AND pc.checksum = r.poster->'display'->>'checksum'
         AND pc.status = 'ready'
        WHERE r.poster->>'license' IS DISTINCT FROM %s
        ORDER BY w.created_at, w.movie_id
        LIMIT %s
        FOR UPDATE OF w SKIP LOCKED
        """,
        (MOVIEVAULT_V2_PLUGIN_ID, FALLBACK_LICENSE, int(limit)),
    )
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(
                f"DELETE FROM {TABLE} WHERE movie_id = %s AND release_id = %s",
                (row["movie_id"], row["release_id"]),
            )
    return [str(row["movie_id"]) for row in rows if not row["locked"]]

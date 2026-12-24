"""Cast and crew from MovieVault, completed by TMDB when the server has a key.

MovieVault publishes one list for every client (contract ``credits-1``). It is
downloaded whole and then by what changed, never asked per film: that would tell
MovieVault what is on somebody's shelf. The download follows the catalogue sync;
the worker of ``next_movie_credits`` then fills the films that have no cast of
their own. When TMDB answers as well, a film shows the people of both: TMDB's rows,
and MovieVault's people TMDB does not name. Nothing is added to an imported cast.

What came from MovieVault is marked (``movie_credits.source``), because it has to
go again when MovieVault takes it away, or after ``maxAgeDays`` without contact.
See App-Guidance ``projects/discvault/specs/server-cast-and-crew.md`` §12.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.parse
from typing import Any
from uuid import UUID

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_metadata as metadata
    from .next_movievault_v2 import DEFAULT_MAX_ARTIFACT_BYTES, MovieVaultV2Error, _request, enforced_origin
    from .next_people import person_credit_type_is_acting
except ImportError:  # pragma: no cover - direct module execution
    import next_metadata as metadata
    from next_movievault_v2 import DEFAULT_MAX_ARTIFACT_BYTES, MovieVaultV2Error, _request, enforced_origin
    from next_people import person_credit_type_is_acting

logger = logging.getLogger(__name__)

CONTRACT = "credits-1"
SOURCE = "movievault"
PERSON_PROVIDER = "movievault"
MAX_AGE_DAYS = 180
TIMEOUT_SECONDS = 60
MAX_MANIFEST_BYTES = 64 * 1024
FILL_BATCH = 100
#: The words TMDB uses, so the list reads the same whoever it came from.
JOBS = {
    "director": "Director",
    "writer": "Writer",
    "composer": "Original Music Composer",
    "camera": "Director of Photography",
    "editing": "Editor",
    "producer": "Producer",
}
#: The numbers a person is recognised by, the most certain first.
_PERSON_NUMBERS = ("tmdb", "imdb", "wikidata")
_NUMBER = re.compile(r"[A-Za-z0-9_-]{1,40}")


def available(conn) -> bool:
    return metadata.table_exists(conn, "movievault_credits_state")


# --- Reading the feed ------------------------------------------------------------


def _text(value: Any, maximum: int) -> str:
    return " ".join(value.split())[:maximum] if isinstance(value, str) else ""


def _numbers(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        key: number
        for key, number in value.items()
        if isinstance(key, str) and isinstance(number, str) and _NUMBER.fullmatch(number)
    }


def _uuid(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError as exc:
        raise MovieVaultV2Error("credits_feed_invalid") from exc


def _credits(value: dict[str, Any]) -> list[dict[str, Any]]:
    """One title's cast, then its crew. A job DiscVault does not know is left out."""
    lines: list[dict[str, Any]] = []
    for department in ("cast", "crew"):
        people = value.get(department)
        for person in people if isinstance(people, list) else []:
            name = _text(person.get("name"), 300) if isinstance(person, dict) else ""
            if not name:
                continue
            line = {
                "personId": _uuid(person.get("personId")),
                "name": name,
                "providerIds": {
                    key: number for key, number in _numbers(person.get("providerIds")).items() if key in _PERSON_NUMBERS
                },
            }
            if department == "cast":
                character = _text(person.get("character"), 500)
                if person.get("voice") is True:
                    character = f"{character} (voice)".strip()
                line["character"] = character
            else:
                job = person.get("job")
                if not isinstance(job, str) or job not in JOBS:
                    continue
                line["job"] = JOBS[job]
            lines.append(line)
    return lines


def parse_delta(content: bytes) -> list[tuple[str, dict[str, Any] | None]]:
    """(film id, record) per line; no record means MovieVault no longer has a cast."""
    changes: list[tuple[str, dict[str, Any] | None]] = []
    for raw in content.splitlines():
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise MovieVaultV2Error("credits_feed_invalid") from exc
        if not isinstance(value, dict) or value.get("contractVersion") != CONTRACT:
            raise MovieVaultV2Error("credits_feed_invalid")
        operation = value.get("operation")
        if operation not in {"upsert", "delete"}:
            continue
        credits = _credits(value) if operation == "upsert" else []
        changes.append(
            (
                _uuid(value.get("filmId")),
                {"numbers": _numbers(value.get("providerIds")), "credits": credits} if credits else None,
            )
        )
    return changes


def _manifest(origin: str) -> dict[str, Any]:
    _status, content, _headers = _request(
        f"{origin}/v2/credits/manifest",
        accept="application/json",
        timeout_seconds=TIMEOUT_SECONDS,
        maximum_bytes=MAX_MANIFEST_BYTES,
    )
    try:
        value = json.loads(content)
    except ValueError as exc:
        raise MovieVaultV2Error("credits_manifest_invalid") from exc
    if not isinstance(value, dict) or value.get("contractVersion") != CONTRACT:
        raise MovieVaultV2Error("credits_manifest_invalid")
    age = value.get("maxAgeDays")
    attributions = value.get("attributions")
    return {
        "maxAgeDays": min(max(age, 1), MAX_AGE_DAYS) if type(age) is int else MAX_AGE_DAYS,
        "attributions": [
            {key: _text(item.get(key), 500) for key in ("name", "url", "text")}
            for item in (attributions if isinstance(attributions, list) else [])[:20]
            if isinstance(item, dict) and _text(item.get("text"), 500)
        ],
    }


def _delta(origin: str, since: str | None) -> tuple[int, bytes, str]:
    query = f"?{urllib.parse.urlencode({'since': since})}" if since else ""
    status, content, headers = _request(
        f"{origin}/v2/credits/delta{query}",
        accept="application/x-ndjson",
        timeout_seconds=TIMEOUT_SECONDS,
        maximum_bytes=DEFAULT_MAX_ARTIFACT_BYTES,
        passthrough_statuses=frozenset({400}),
    )
    return status, content, str(headers.get("x-next-cursor") or "")


def _state(conn, *, lock: bool = False) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM movievault_credits_state {'FOR UPDATE' if lock else ''}")
        row = cur.fetchone()
    return dict(row) if row else None


def sync(connect) -> dict[str, Any]:
    """Bring the downloaded list up to date. Raises when MovieVault cannot answer,
    which it also does while its owner has the feed switched off."""
    origin = enforced_origin()
    with connect() as conn:
        if not available(conn):
            return {"status": "unavailable"}
        state = _state(conn)
    since = str(state["cursor"]) if state and state["origin"] == origin else None
    manifest = _manifest(origin)
    status, content, cursor = _delta(origin, since)
    if since and status in {400, 409}:
        since = None
        status, content, cursor = _delta(origin, None)
    if status == 204 and since:
        changes, cursor = [], cursor or since
    elif status == 200 and cursor:
        changes = parse_delta(content)
    else:
        raise MovieVaultV2Error("credits_feed_unavailable")

    with connect() as conn, conn.transaction():
        # Two syncs at once: the second would put its changes on another base.
        with conn.cursor() as cur:
            cur.execute("LOCK TABLE movievault_credits IN SHARE ROW EXCLUSIVE MODE")
        current = _state(conn, lock=True)
        if since and (not current or current["cursor"] != since or current["origin"] != origin):
            return {"status": "superseded"}
        _store(conn, changes, full=since is None)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO movievault_credits_state (origin, cursor, attributions, max_age_days)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (singleton) DO UPDATE SET
                    origin=EXCLUDED.origin, cursor=EXCLUDED.cursor, attributions=EXCLUDED.attributions,
                    max_age_days=EXCLUDED.max_age_days, last_success_at=now()
                """,
                (origin, cursor, metadata.Jsonb(manifest["attributions"]), manifest["maxAgeDays"]),
            )
    return {"status": "synced", "full": since is None, "changed": len(changes)}


def sync_quietly(connect) -> dict[str, Any]:
    """For the catalogue sync, which this may never fail."""
    try:
        return sync(connect)
    except MovieVaultV2Error as exc:
        return {"status": "error", "errorCode": exc.code}
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("MovieVault's cast and crew could not be read", exc_info=True)
        return {"status": "error", "errorCode": type(exc).__name__}


def _store(conn, changes: list[tuple[str, dict[str, Any] | None]], *, full: bool) -> None:
    with conn.cursor() as cur:
        if full:
            cur.execute("DELETE FROM movievault_credits")
        else:
            cur.execute("DELETE FROM movievault_credits WHERE film_id = ANY(%s::uuid[])", ([item[0] for item in changes],))
        # The last line about a title wins, as it would when read one by one.
        rows = []
        for film_id, record in {film_id: record for film_id, record in changes}.items():
            if record is None:
                continue
            numbers, credits = record["numbers"], record["credits"]
            digest = hashlib.sha256(json.dumps(credits, sort_keys=True).encode()).hexdigest()
            rows.append(
                (
                    film_id,
                    numbers.get("tmdb"),
                    numbers.get("tmdb_tv"),
                    numbers.get("imdb"),
                    metadata.Jsonb(credits),
                    digest,
                )
            )
        cur.executemany(
            """
            INSERT INTO movievault_credits (film_id, tmdb, tmdb_tv, imdb, record, record_hash)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            rows,
        )


def expire(conn) -> bool:
    """Drop the download after ``maxAgeDays`` without contact. The contract asks it."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM movievault_credits_state"
            " WHERE last_success_at < now() - make_interval(days => max_age_days) RETURNING 1"
        )
        if not cur.fetchone():
            return False
        cur.execute("DELETE FROM movievault_credits")
    return True


def attributions(conn) -> list[dict[str, str]]:
    """Whom to credit while the download is held."""
    if not available(conn):
        return []
    state = _state(conn)
    return state["attributions"] if state and isinstance(state["attributions"], list) else []


# --- Filling films -----------------------------------------------------------------

# The list each film should show, beside the one it shows. A film's own number
# decides first. The release it was matched to counts only when the numbers do not
# contradict it: somebody who corrects a TMDB id says it is another film. A show is
# matched by its television number, never by `tmdb` (#826).
_FILL_SQL = """
WITH film AS MATERIALIZED ({films})
SELECT film.id, film.identity, wanted.record, wanted.record_hash
FROM film
LEFT JOIN movie_credit_lookups lookup ON lookup.movie_id = film.id
LEFT JOIN LATERAL (
    SELECT feed.record, feed.record_hash
    FROM (
        SELECT 1 AS rank, f.* FROM movievault_credits f
        WHERE film.identity LIKE 'movie:tmdb:%%' AND f.tmdb = split_part(film.identity, ':', 3)
        UNION ALL
        SELECT 1, f.* FROM movievault_credits f
        WHERE film.identity LIKE 'show:tmdb:%%' AND f.tmdb_tv = split_part(film.identity, ':', 3)
        UNION ALL
        SELECT 2, f.* FROM movievault_credits f WHERE f.imdb = film.imdb_id
        UNION ALL
        SELECT 3, f.*
        FROM movie_identifiers mi
        JOIN movievault_v2_sync_state s ON s.plugin_id = 'movievault_v2'
        JOIN movievault_v2_releases r ON r.generation = s.active_generation AND r.release_id::text = mi.identifier
        JOIN movievault_credits f ON f.film_id = r.film_id
        WHERE mi.movie_id = film.id AND mi.provider_id = 'movievault_v2' AND mi.identifier_type = 'movie_id'
          AND (f.imdb IS NULL OR film.imdb_id IS NULL OR f.imdb = film.imdb_id)
    ) feed
    WHERE (film.identity NOT LIKE 'movie:tmdb:%%' OR feed.tmdb IS NULL
           OR feed.tmdb = split_part(film.identity, ':', 3))
      AND (film.identity NOT LIKE 'show:tmdb:%%' OR feed.tmdb_tv IS NULL
           OR feed.tmdb_tv = split_part(film.identity, ':', 3))
    ORDER BY feed.rank, feed.film_id
    LIMIT 1
) wanted ON (lookup.tmdb_cast AND lookup.identity = film.identity) OR NOT EXISTS (
        SELECT 1 FROM movie_credits own WHERE own.movie_id = film.id AND COALESCE(own.source, '') NOT IN ('movievault', 'user')
    )
WHERE wanted.record_hash IS DISTINCT FROM CASE
    WHEN EXISTS (SELECT 1 FROM movie_credits mc WHERE mc.movie_id = film.id AND mc.source = 'movievault')
    THEN COALESCE(lookup.movievault_hash, '')
    -- Beside TMDB's cast there may have been nobody to add.
    WHEN lookup.tmdb_cast THEN lookup.movievault_hash
END
ORDER BY film.created_at DESC, film.id
LIMIT %(limit)s
"""


def fill_films(conn, films_sql: str, *, limit: int = FILL_BATCH) -> list[Any]:
    """Give films MovieVault's list, or take it away. Returns the films that changed."""
    if not available(conn):
        return []
    expire(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS (SELECT 1 FROM movievault_credits_state)
                OR EXISTS (SELECT 1 FROM movie_credits WHERE source='movievault') AS needed
            """
        )
        if not cur.fetchone()["needed"]:
            return []
        cur.execute(_FILL_SQL.format(films=films_sql), {"limit": limit})
        films = cur.fetchall()
    removed = False
    for film in films:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM movies WHERE id=%s FOR UPDATE", (film["id"],))
            cur.execute("DELETE FROM movie_credits WHERE movie_id=%s AND source='movievault' RETURNING 1", (film["id"],))
            removed = bool(cur.fetchone()) or removed
            _write(conn, film["id"], film["record"] or [])
            # 'unavailable' and due: TMDB was not asked, and is once there is a key.
            cur.execute(
                """
                INSERT INTO movie_credit_lookups (movie_id, identity, state, retry_after, movievault_hash)
                VALUES (%s, %s, 'unavailable', now(), %s)
                ON CONFLICT (movie_id) DO UPDATE SET movievault_hash=EXCLUDED.movievault_hash
                """,
                (film["id"], film["identity"], film["record_hash"]),
            )
    if removed:
        _forget_people(conn)
    return [film["id"] for film in films]


def _beside_tmdb(conn, movie_id: Any, credits: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The people the film's own cast does not have, and the place after it.

    A person counts once as cast and once as crew: MovieVault says "Writer" where
    TMDB says "Screenplay". By number, and by name only for somebody without a
    TMDB number, which within one film is safe.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT mc.credit_type, mc.job, mc.character, mc.sort_order, lower(p.name) AS name,
                   COALESCE(p.metadata->>'tmdb_id', (
                       SELECT pi.identifier FROM person_identifiers pi
                       WHERE pi.person_id = p.id AND lower(pi.provider_id) = 'tmdb' LIMIT 1
                   )) AS tmdb
            FROM movie_credits mc JOIN people p ON p.id = mc.person_id
            WHERE mc.movie_id=%s AND mc.source IS DISTINCT FROM 'user'
            """,
            (movie_id,),
        )
        own = cur.fetchall()
    known = {(person_credit_type_is_acting(row), key) for row in own for key in (row["tmdb"], row["name"]) if key}
    named = {(person_credit_type_is_acting(row), row["name"]) for row in own if not row["tmdb"]}

    def is_known(credit: dict[str, Any]) -> bool:
        acting, number, name = not credit.get("job"), credit["providerIds"].get("tmdb"), credit["name"].lower()
        return ((acting, number) in known or (acting, name) in named) if number else (acting, name) in known

    return [credit for credit in credits if not is_known(credit)], max((row["sort_order"] for row in own), default=-1) + 1


def _write(conn, movie_id: Any, credits: list[dict[str, Any]]) -> None:
    credits, first = _beside_tmdb(conn, movie_id, credits)
    with conn.cursor() as cur:
        for index, credit in enumerate(credits, first):
            cur.execute(
                """
                INSERT INTO movie_credits (movie_id, person_id, credit_type, character, job, sort_order, source)
                VALUES (%s, %s, %s, %s, %s, %s, 'movievault')
                ON CONFLICT DO NOTHING
                """,
                (
                    movie_id,
                    _person(conn, credit),
                    "crew" if credit.get("job") else "actor",
                    credit.get("character") or None,
                    credit.get("job") or None,
                    index,
                ),
            )


def _person(conn, credit: dict[str, Any]) -> Any:
    """The person by number, never by name: two people can share one."""
    numbers = credit["providerIds"]
    known = [(key, numbers[key]) for key in _PERSON_NUMBERS if key in numbers] + [(PERSON_PROVIDER, credit["personId"])]
    with conn.cursor() as cur:
        for provider, number in known:
            cur.execute(
                """
                SELECT pi.person_id, p.metadata->>'source_provider' AS owner
                FROM person_identifiers pi
                JOIN people p ON p.id = pi.person_id
                WHERE lower(pi.provider_id)=%s AND pi.identifier=%s
                ORDER BY p.created_at, p.id LIMIT 1
                """,
                (provider, number),
            )
            row = cur.fetchone()
            if row:
                break
        if row and row["owner"] != SOURCE:
            return row["person_id"]
        details: dict[str, Any] = {"source": "movievault_credits", "source_provider": SOURCE}
        if numbers.get("tmdb"):
            details["tmdb_id"] = numbers["tmdb"]
        known_for = "Acting" if not credit.get("job") else credit["job"]
        if row:
            person_id = row["person_id"]
            cur.execute(
                "UPDATE people SET name=%s, metadata=metadata || %s, updated_at=now()"
                " WHERE id=%s AND (name <> %s OR NOT metadata @> %s)",
                (credit["name"], metadata.Jsonb(details), person_id, credit["name"], metadata.Jsonb(details)),
            )
        else:
            cur.execute(
                """
                INSERT INTO people (public_id, name, known_for, metadata) VALUES (%s, %s, %s, %s)
                ON CONFLICT (public_id) DO UPDATE SET name=EXCLUDED.name
                RETURNING id
                """,
                (f"movievault-person-{credit['personId']}", credit["name"], known_for, metadata.Jsonb(details)),
            )
            person_id = cur.fetchone()["id"]
        for provider, number in known:
            cur.execute(
                """
                INSERT INTO person_identifiers (person_id, provider_id, identifier_type, identifier)
                VALUES (%s, %s, 'person_id', %s) ON CONFLICT DO NOTHING
                """,
                (person_id, provider, number),
            )
    return person_id


def _forget_people(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM people p
            WHERE p.metadata->>'source_provider' = 'movievault'
              AND NOT EXISTS (SELECT 1 FROM movie_credits mc WHERE mc.person_id = p.id)
            """
        )

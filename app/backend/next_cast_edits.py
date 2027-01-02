"""Cast and crew a user changed, and sending those changes to MovieVault.

A change is stored beside the list (``movie_credit_edits``) and then applied to
``movie_credits``, so every screen, the apps and the person pages see it without
knowing about it. A row a change wrote is marked ``source = 'user'``; a refresh
from TMDB or MovieVault is followed by applying the changes again.

Only the changed line is ever sent, never the list.
See App-Guidance ``projects/discvault/specs/cast-and-crew-contributions.md``.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_metadata as metadata
    from .next_common import _table_exists_cache
    from .next_people import person_credit_type_is_acting
except ImportError:  # pragma: no cover - direct module execution
    import next_metadata as metadata
    from next_common import _table_exists_cache
    from next_people import person_credit_type_is_acting

logger = logging.getLogger(__name__)

SOURCE = "user"
#: MovieVault's job codes, and the words a crew row carries here.
CREW_JOBS = {
    "director": ("Director",),
    "writer": ("Writer", "Screenplay", "Story"),
    "composer": ("Original Music Composer", "Composer"),
    "camera": ("Director of Photography",),
    "editing": ("Editor",),
    "producer": ("Producer", "Executive Producer"),
}
JOBS = ("actor", "voice", *CREW_JOBS)
NUMBERS = ("wikidata", "imdb", "tmdb")
_VOICE = " (voice)"


class CastEditError(ValueError):
    """The request is not a change this server can store."""


def available(conn) -> bool:
    return metadata.table_exists(conn, "movie_credit_edits")


def has_import_source(conn) -> bool:
    """Whether changes can carry the mark of an import (migration 122).

    A change with that mark is what a file said, not what the owner typed here:
    it is shown like any other, and never sent to MovieVault by ``send_edits``.
    """
    if not available(conn):
        return False
    # Asked once per connection, in the memo ``table_exists`` keeps.
    cache = _table_exists_cache(conn)
    name = "movie_credit_edits.import_source"
    if cache is not None and name in cache:
        return cache[name]
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'movie_credit_edits'
              AND column_name = 'import_source'
            """
        )
        present = cur.fetchone() is not None
    if cache is not None:
        cache[name] = present
    return present


# --- A line ------------------------------------------------------------------------


def _text(value: Any, maximum: int) -> str:
    return " ".join(value.split())[:maximum] if isinstance(value, str) else ""


def parse_line(value: Any) -> dict[str, Any] | None:
    """One line of the wire (sync-contract §4g.6), or None for "no line"."""
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("person"), dict):
        raise CastEditError("A line needs a person and a job")
    person = value["person"]
    name = _text(person.get("name"), 300)
    job = value.get("job")
    if not name or job not in JOBS:
        raise CastEditError("A line needs a person and a job")
    line: dict[str, Any] = {"person": {"name": name}, "job": job}
    if person.get("personId"):
        try:
            line["person"]["personId"] = str(UUID(str(person["personId"])))
        except ValueError as exc:
            raise CastEditError("personId is not an id") from exc
    numbers = person.get("providerIds")
    if isinstance(numbers, dict):
        known = {key: _text(numbers.get(key), 40) for key in NUMBERS}
        if any(known.values()):
            line["person"]["providerIds"] = {key: number for key, number in known.items() if number}
    character = _text(value.get("character"), 500)
    if character and job in ("actor", "voice"):
        line["character"] = character
    job_name = _text(value.get("jobName"), 100)
    if job_name and job in CREW_JOBS:
        line["jobName"] = job_name
    return line


def _row_values(line: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """(credit_type, job, character) of the row a line stands for."""
    job = line["job"]
    if job in CREW_JOBS:
        return "crew", line.get("jobName") or CREW_JOBS[job][0], None
    character = line.get("character") or ""
    if job == "voice" and not character.endswith(_VOICE.strip()):
        character = f"{character}{_VOICE}".strip()
    return "actor", None, character or None


def _rows(conn, movie_id: Any) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT mc.id, mc.person_id, mc.credit_type, mc.job, mc.character, mc.sort_order, mc.source,
                   lower(p.name) AS name,
                   COALESCE(p.metadata->>'tmdb_id', (
                       SELECT pi.identifier FROM person_identifiers pi
                       WHERE pi.person_id = p.id AND lower(pi.provider_id) = 'tmdb' LIMIT 1
                   )) AS tmdb
            FROM movie_credits mc JOIN people p ON p.id = mc.person_id
            WHERE mc.movie_id=%s
            ORDER BY mc.sort_order, mc.id
            """,
            (movie_id,),
        )
        return cur.fetchall()


def _local_person_ids(conn, lines: list[Any]) -> set[str]:
    """The person ids in these lines that name somebody in our own people table."""
    wanted = [line["person"]["personId"] for line in lines if line and line["person"].get("personId")]
    if not wanted:
        return set()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM people WHERE id = ANY(%s::uuid[])", (wanted,))
        return {str(row["id"]) for row in cur.fetchall()}


def _same_person(row: dict[str, Any], person: dict[str, Any], local_ids: set[str]) -> bool:
    if person.get("personId") == str(row["person_id"]):
        return True
    number = (person.get("providerIds") or {}).get("tmdb")
    if number and row["tmdb"]:
        return number == row["tmdb"]
    # One of our own ids points at that person only, not at a namesake.
    if person.get("personId") in local_ids:
        return False
    # Within one film the name is enough to find the line somebody pointed at.
    return person["name"].lower() == row["name"]


def _matches(row: dict[str, Any], line: dict[str, Any], local_ids: set[str]) -> bool:
    if not _same_person(row, line["person"], local_ids):
        return False
    acting = person_credit_type_is_acting(row)
    if line["job"] in CREW_JOBS:
        wanted = (line["jobName"],) if line.get("jobName") else CREW_JOBS[line["job"]]
        return not acting and row["job"] in wanted
    _, _, character = _row_values(line)
    return acting and (row["character"] or "").lower() == (character or "").lower()


# --- People ------------------------------------------------------------------------


def _person(conn, edit_id: Any, person: dict[str, Any]) -> Any:
    """By id or number, never by name alone: two people can share one."""
    numbers = person.get("providerIds") or {}
    with conn.cursor() as cur:
        if person.get("personId"):
            cur.execute("SELECT id FROM people WHERE id=%s", (person["personId"],))
            row = cur.fetchone()
            if row:
                return row["id"]
        for provider, number in numbers.items():
            cur.execute(
                "SELECT person_id FROM person_identifiers WHERE lower(provider_id)=%s AND identifier=%s"
                " ORDER BY person_id LIMIT 1",
                (provider, number),
            )
            row = cur.fetchone()
            if row:
                return row["person_id"]
        details: dict[str, Any] = {"source": "cast_edit", "source_provider": SOURCE}
        if numbers.get("tmdb"):
            details["tmdb_id"] = numbers["tmdb"]
        cur.execute(
            """
            INSERT INTO people (public_id, name, metadata) VALUES (%s, %s, %s)
            ON CONFLICT (public_id) DO UPDATE SET name=EXCLUDED.name
            RETURNING id
            """,
            (f"user-person-{edit_id}", person["name"], metadata.Jsonb(details)),
        )
        person_id = cur.fetchone()["id"]
        for provider, number in numbers.items():
            cur.execute(
                "INSERT INTO person_identifiers (person_id, provider_id, identifier_type, identifier)"
                " VALUES (%s, %s, 'person_id', %s) ON CONFLICT DO NOTHING",
                (person_id, provider, number),
            )
    return person_id


def _forget_people(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM people p
            WHERE p.metadata->>'source_provider' = %s
              AND NOT EXISTS (SELECT 1 FROM movie_credits mc WHERE mc.person_id = p.id)
            """,
            (SOURCE,),
        )


# --- Applying ----------------------------------------------------------------------


def edits_for(conn, movie_ids: list[Any]) -> dict[str, list[dict[str, Any]]]:
    """The changes of these films as the apps read them, oldest first."""
    if not movie_ids or not available(conn):
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.id, e.movie_id, e.from_line, e.to_line, e.job_id, c.status
            FROM movie_credit_edits e
            LEFT JOIN movievault_v2_contributions c ON c.job_id::text = e.job_id
            WHERE e.movie_id = ANY(%s)
            ORDER BY e.created_at, e.id
            """,
            (movie_ids,),
        )
        rows = cur.fetchall()
    found: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        found.setdefault(str(row["movie_id"]), []).append(
            {
                "editId": str(row["id"]),
                "from": row["from_line"],
                "to": row["to_line"],
                "status": _status(row["job_id"], row["status"]),
            }
        )
    return found


def _status(job_id: Any, logged: str | None) -> str:
    if not job_id or logged in (None, "failed"):
        return "local"
    if logged in ("accepted", "duplicate"):
        return "accepted"
    if logged in ("rejected", "ignored"):
        return "rejected"
    return "pending"


def _delete_user_rows(conn, movie_id: Any) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM movie_credits WHERE movie_id=%s AND source=%s", (movie_id, SOURCE))


def apply_edits(conn, movie_id: Any) -> None:
    """Make the film's rows show its changes. Safe to run at any time."""
    if not available(conn):
        return
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM movies WHERE id=%s FOR UPDATE", (movie_id,))
        cur.execute(
            """
            SELECT e.id, e.from_line, e.to_line, e.removed, e.job_id, c.status
            FROM movie_credit_edits e
            LEFT JOIN movievault_v2_contributions c ON c.job_id::text = e.job_id
            WHERE e.movie_id=%s
            ORDER BY e.created_at, e.id
            """,
            (movie_id,),
        )
        edits = cur.fetchall()
    _delete_user_rows(conn, movie_id)
    for edit in edits:
        before, after = edit["from_line"], edit["to_line"]
        rows = _rows(conn, movie_id)
        local_ids = _local_person_ids(conn, [before, after])
        removed = list(edit["removed"] or [])
        place = max((row["sort_order"] for row in rows), default=-1) + 1
        if before:
            replaced = [row for row in rows if row["source"] != SOURCE and _matches(row, before, local_ids)]
            if replaced:
                removed = [
                    {key: row[key] if key != "person_id" else str(row[key])
                     for key in ("person_id", "credit_type", "job", "character", "sort_order", "source")}
                    for row in replaced
                ]
                place = replaced[0]["sort_order"]
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM movie_credits WHERE id = ANY(%s)", ([row["id"] for row in replaced],))
                    cur.execute(
                        "UPDATE movie_credit_edits SET removed=%s WHERE id=%s",
                        (metadata.Jsonb(removed), edit["id"]),
                    )
                rows = _rows(conn, movie_id)
            elif removed:
                place = removed[0]["sort_order"]
        if not after:
            continue
        if any(row["source"] != SOURCE and _matches(row, after, local_ids) for row in rows):
            # The source says the same now: an accepted change has done its work.
            if _status(edit["job_id"], edit["status"]) == "accepted":
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM movie_credit_edits WHERE id=%s", (edit["id"],))
            continue
        credit_type, job, character = _row_values(after)
        person_id = (
            removed[0]["person_id"] if removed and before and before["person"] == after["person"]
            else _person(conn, edit["id"], after["person"])
        )
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO movie_credits (movie_id, person_id, credit_type, character, job, sort_order, source)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (movie_id, person_id, credit_type, character, job, place, SOURCE),
            )


def film_has_line(conn, movie_id: Any, line: dict[str, Any]) -> bool:
    """Whether the film's list already shows this person in this job."""
    local_ids = _local_person_ids(conn, [line])
    if line["job"] in CREW_JOBS:
        return any(_matches(row, line, local_ids) for row in _rows(conn, movie_id))
    # An actor is in the list whatever the part is called there.
    return any(
        person_credit_type_is_acting(row) and _same_person(row, line["person"], local_ids)
        for row in _rows(conn, movie_id)
    )


def films_with_edits(conn, movie_ids: list[Any]) -> list[Any]:
    if not movie_ids or not available(conn):
        return []
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT movie_id FROM movie_credit_edits WHERE movie_id = ANY(%s)", (movie_ids,))
        return [row["movie_id"] for row in cur.fetchall()]


# --- Changing ----------------------------------------------------------------------


def put_edit(conn, *, movie_id: Any, edit_id: Any, before: Any, after: Any, user_id: Any = None) -> bool:
    """Store one change and apply it. False when this exact change was already stored."""
    before, after = parse_line(before), parse_line(after)
    if before is None and after is None:
        raise CastEditError("A change needs a line")
    with conn.cursor() as cur:
        cur.execute("SELECT movie_id, to_line, from_line FROM movie_credit_edits WHERE id=%s", (edit_id,))
        known = cur.fetchone()
        if known and str(known["movie_id"]) != str(movie_id):
            raise CastEditError("This editId belongs to another film")
        if known:
            # A second change of the same line keeps what the source said.
            if known["to_line"] == after:
                return False
            if known["from_line"] is None and after is None:
                delete_edit(conn, movie_id=movie_id, edit_id=edit_id)
                return True
            cur.execute(
                # A line an import brought in that somebody changes here is theirs
                # from then on, so the import's mark goes.
                "UPDATE movie_credit_edits SET to_line=%s, job_id=NULL, queued_at=NULL, created_by=%s"
                f"{', import_source=NULL' if has_import_source(conn) else ''} WHERE id=%s",
                (metadata.Jsonb(after) if after else None, user_id, edit_id),
            )
        else:
            cur.execute(
                "INSERT INTO movie_credit_edits (id, movie_id, from_line, to_line, created_by)"
                " VALUES (%s, %s, %s, %s, %s)",
                (
                    edit_id,
                    movie_id,
                    metadata.Jsonb(before) if before else None,
                    metadata.Jsonb(after) if after else None,
                    user_id,
                ),
            )
    apply_edits(conn, movie_id)
    return True


def delete_edit(conn, *, movie_id: Any, edit_id: Any) -> bool:
    """Show the source's line again. What was already sent stays sent."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM movies WHERE id=%s FOR UPDATE", (movie_id,))
        cur.execute(
            "DELETE FROM movie_credit_edits WHERE id=%s AND movie_id=%s RETURNING removed", (edit_id, movie_id)
        )
        row = cur.fetchone()
    if not row:
        return False
    _delete_user_rows(conn, movie_id)
    with conn.cursor() as cur:
        for old in row["removed"] or []:
            cur.execute(
                """
                INSERT INTO movie_credits (movie_id, person_id, credit_type, character, job, sort_order, source)
                SELECT %s, p.id, %s, %s, %s, %s, %s FROM people p WHERE p.id=%s
                ON CONFLICT DO NOTHING
                """,
                (
                    movie_id,
                    old["credit_type"],
                    old["character"],
                    old["job"],
                    old["sort_order"],
                    old["source"],
                    old["person_id"],
                ),
            )
    apply_edits(conn, movie_id)
    _forget_people(conn)
    return True


# --- MovieVault --------------------------------------------------------------------


def movievault_film(conn, movie_id: Any) -> str | None:
    """MovieVault's id for this film: by its number in their feed, else by its release."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT found.film_id FROM (
                SELECT 1 AS rank, f.film_id FROM movievault_credits f
                JOIN movie_identifiers mi ON mi.movie_id = %(movie)s AND lower(mi.provider_id) = 'imdb'
                 AND f.imdb = mi.identifier
                UNION ALL
                SELECT 2, r.film_id FROM movie_identifiers mi
                JOIN movievault_v2_sync_state s ON s.plugin_id = 'movievault_v2'
                JOIN movievault_v2_releases r
                  ON r.generation = s.active_generation AND r.release_id::text = mi.identifier
                WHERE mi.movie_id = %(movie)s AND mi.provider_id = 'movievault_v2'
                  AND mi.identifier_type = 'movie_id'
            ) found
            WHERE found.film_id IS NOT NULL
            ORDER BY found.rank LIMIT 1
            """,
            {"movie": movie_id},
        )
        row = cur.fetchone()
    return str(row["film_id"]) if row else None


def _published(conn, film_id: str) -> list[dict[str, Any]]:
    """The film's lines as MovieVault published them, in the wire's words."""
    with conn.cursor() as cur:
        cur.execute("SELECT record FROM movievault_credits WHERE film_id=%s", (film_id,))
        row = cur.fetchone()
    codes = {words[0]: code for code, words in CREW_JOBS.items()}
    lines = []
    for credit in (row["record"] if row else []):
        person: dict[str, Any] = {"name": credit["name"], "personId": credit["personId"]}
        if credit.get("providerIds"):
            person["providerIds"] = credit["providerIds"]
        character = credit.get("character") or ""
        if credit.get("job"):
            job = codes.get(credit["job"])
        elif character.endswith(_VOICE.strip()):
            job, character = "voice", character[: -len(_VOICE.strip())].strip()
        else:
            job = "actor"
        if job:
            lines.append({"person": person, "job": job, **({"character": character} if character else {})})
    return lines


def _outgoing(conn, line: dict[str, Any]) -> dict[str, Any]:
    """A line of ours as MovieVault reads it: its own person ids only, with the numbers we know."""
    person = line["person"]
    numbers = dict(person.get("providerIds") or {})
    if person.get("personId"):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT lower(provider_id) AS provider, identifier FROM person_identifiers"
                " WHERE person_id=%s AND lower(provider_id) = ANY(%s)",
                (person["personId"], list(NUMBERS)),
            )
            for row in cur.fetchall():
                numbers.setdefault(row["provider"], row["identifier"])
    value: dict[str, Any] = {"person": {"name": person["name"]}, "job": line["job"]}
    if numbers:
        value["person"]["providerIds"] = numbers
    character = line.get("character") or ""
    if character.endswith(_VOICE.strip()):
        character = character[: -len(_VOICE.strip())].strip()
    if character:
        value["character"] = character
    return value


def _same_person_and_job(published: list[dict[str, Any]], mine: dict[str, Any]) -> dict[str, Any] | None:
    """Their line about this person in this job: by a shared number, else by name."""
    numbers = mine["person"].get("providerIds") or {}
    name = mine["person"]["name"].lower()
    lines = [line for line in published if line["job"] == mine["job"]]
    for line in lines:
        if set(numbers.items()) & set((line["person"].get("providerIds") or {}).items()):
            return line
    for line in lines:
        theirs = line["person"].get("providerIds") or {}
        # Two numbers from one source that differ are two people of one name.
        if line["person"]["name"].lower() == name and not any(
            key in theirs and theirs[key] != number for key, number in numbers.items()
        ):
            return line
    return None


def correction_for(conn, movie_id: Any, before: Any, after: Any) -> dict[str, Any] | None:
    """What to send for one change; None when MovieVault has nothing to learn from it."""
    if before and after and before["person"]["name"].lower() != after["person"]["name"].lower():
        return _renamed(conn, movie_id, before, after)
    return _correction(conn, movie_id, before, after)


def _renamed(conn, movie_id: Any, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any] | None:
    """MovieVault takes one person per line, so a changed name is a removal and an addition."""
    removal = _correction(conn, movie_id, before, None)
    addition = _correction(conn, movie_id, None, after)
    if removal is None:
        return addition
    theirs = removal["changes"][0]["expected"]
    if addition is None:
        # Where they know both names as one person, removing would lose the line.
        film = _published(conn, removal["target"]["entityId"])
        return None if _same_person_and_job(film, _outgoing(conn, after)) == theirs else removal
    if addition["changes"][0].get("expected") == theirs:
        return addition
    changes = [*removal["changes"], *addition["changes"]]
    return {
        "target": removal["target"],
        "changes": [{**change, "field": f"credit:{number}"} for number, change in enumerate(changes, 1)],
    }


def _correction(conn, movie_id: Any, before: Any, after: Any) -> dict[str, Any] | None:
    film_id = movievault_film(conn, movie_id)
    if film_id is None:
        return None
    published = _published(conn, film_id)
    anchor = before or after
    theirs = None
    if before:
        for line in published:
            numbers = line["person"].get("providerIds") or {}
            mine = _outgoing(conn, before)
            shared = set(numbers.items()) & set((mine["person"].get("providerIds") or {}).items())
            if (
                (shared or line["person"]["name"].lower() == anchor["person"]["name"].lower())
                and line["job"] == mine["job"]
                and (line.get("character") or "").lower() == (mine.get("character") or "").lower()
            ):
                theirs = line
                break
    if theirs is None and after:
        # An addition, or a change of a line only another source has, about
        # somebody MovieVault already lists in this job. It keeps one line per
        # person and job and refuses a second, so send what differs instead.
        mine = _outgoing(conn, after)
        theirs = _same_person_and_job(published, mine)
        if theirs and not mine.get("character"):
            return None
    change: dict[str, Any] = {"field": "credit:1"}
    if theirs:
        change["expected"] = theirs
        if after:
            # "The same person" means identical on the other side.
            proposed = _outgoing(conn, after)
            proposed["person"] = theirs["person"]
            if proposed == theirs:
                return None
            change["proposed"] = proposed
    elif after:
        change["proposed"] = _outgoing(conn, after)
    else:
        return None
    return {
        "target": {"entityType": "film_credits", "entityId": film_id, "baseRevision": 1},
        "changes": [change],
    }


def send_edits(conn, api, *, movie_id: Any = None, limit: int = 50) -> int:
    """Queue what has not been sent and may be. A failed send is tried again after a day."""
    if not available(conn):
        return 0
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT e.id, e.movie_id, e.from_line, e.to_line, e.created_by, m.metadata
            FROM movie_credit_edits e
            JOIN movies m ON m.id = e.movie_id AND m.deleted_at IS NULL
            LEFT JOIN movievault_v2_contributions c ON c.job_id::text = e.job_id
            WHERE (e.job_id IS NULL OR (c.status = 'failed' AND e.queued_at < now() - interval '1 day'))
              AND COALESCE(m.metadata->>'demo_library', '') <> 'true'
              {"AND e.import_source IS NULL" if has_import_source(conn) else ""}
              {"AND e.movie_id = %(movie)s" if movie_id else ""}
            ORDER BY e.created_at LIMIT %(limit)s
            """,
            {"movie": movie_id, "limit": limit},
        )
        edits = cur.fetchall()
    sent = 0
    for edit in edits:
        if not api.field_correction_enabled(conn, edit["created_by"]):
            continue
        correction = correction_for(conn, edit["movie_id"], edit["from_line"], edit["to_line"])
        if correction is None:
            continue
        actor = {"id": str(edit["created_by"])} if edit["created_by"] else {}
        job = api.queue_field_correction_job(conn, correction, actor=actor, reason="cast_edit")
        if not job:
            continue
        api.record_contribution(
            conn,
            entity="movie",
            record={"id": edit["movie_id"]},
            target=correction["target"],
            changes=correction["changes"],
            job_id=job.get("id"),
            actor_id=edit["created_by"],
        )
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE movie_credit_edits SET job_id=%s, queued_at=now() WHERE id=%s",
                (str(job.get("id")), edit["id"]),
            )
        sent += 1
    return sent


# --- Routes ------------------------------------------------------------------------


def register_cast_edit_routes(flask_app, *, connect, api, entity, emit) -> None:
    """``entity`` and ``emit`` are the ``movie_credits`` wire of ``next_movie_credits``."""

    def _movie(conn, movie_id: str) -> tuple[dict[str, Any], Any]:
        actor = api.require_next_authenticated_user(conn)
        movie_uuid = api.parse_uuid(movie_id, "movieId")
        movie = api.movie_entity(conn, movie_uuid) if movie_uuid else None
        if not movie:
            raise api.NextApiError("Movie not found", 404)
        if not api.actor_can_edit_visible_movie(conn, actor, movie):
            raise api.NextApiError("Permission required: collection.edit_all", 403)
        if not available(conn):
            raise api.NextApiError("Cast editing is not available on this server yet", 503)
        return actor, movie_uuid

    def _answer(conn, movie_uuid):
        emit(conn, movie_uuid, only_if_changed=True)
        return api.response({"status": "ok", "movieCredits": entity(conn, movie_uuid)})

    def _edit_id(value: str) -> str:
        try:
            return str(UUID(value))
        except ValueError as exc:
            raise api.NextApiError("editId must be an id", 422) from exc

    @flask_app.get("/api/next/movies/<movie_id>/cast-edits")
    def movie_cast_edits(movie_id):
        with connect() as conn:
            _, movie_uuid = _movie(conn, movie_id)
            return api.response({"status": "ok", "movieCredits": entity(conn, movie_uuid)})

    @flask_app.put("/api/next/movies/<movie_id>/cast-edits/<edit_id>")
    def put_movie_cast_edit(movie_id, edit_id):
        from flask import request

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise api.NextApiError("Request body must be an object", 422)
        edit_id = _edit_id(edit_id)
        with connect() as conn:
            actor, movie_uuid = _movie(conn, movie_id)
            try:
                with conn.transaction():
                    changed = put_edit(
                        conn,
                        movie_id=movie_uuid,
                        edit_id=edit_id,
                        before=body.get("from"),
                        after=body.get("to"),
                        user_id=actor.get("id"),
                    )
            except CastEditError as exc:
                raise api.NextApiError(str(exc), 422) from exc
            if changed:
                send_edits(conn, api, movie_id=movie_uuid)
            return _answer(conn, movie_uuid)

    @flask_app.delete("/api/next/movies/<movie_id>/cast-edits/<edit_id>")
    def delete_movie_cast_edit(movie_id, edit_id):
        edit_id = _edit_id(edit_id)
        with connect() as conn:
            _, movie_uuid = _movie(conn, movie_id)
            with conn.transaction():
                delete_edit(conn, movie_id=movie_uuid, edit_id=edit_id)
            return _answer(conn, movie_uuid)

    @flask_app.get("/api/next/people/search")
    def search_people():
        """The people already known, to pick one instead of typing a second copy."""
        from flask import request

        query = _text(request.args.get("q"), 100)
        with connect() as conn:
            actor = api.require_any_next_permission(
                conn, ("collection.view", "collection.view_own", "collection.view_group", "collection.view_all")
            )
            if len(query) < 2:
                return api.response({"status": "ok", "people": []})
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            # Somebody who may not see every film only finds the people in the films they can see.
            visible, params = "", []
            if not api.actor_collection_visibility_scope(actor)["all"]:
                movie_where, params = api.visible_movie_where_sql(conn, actor, "m")
                visible = (
                    "AND EXISTS (SELECT 1 FROM movie_credits mc JOIN movies m ON m.id = mc.movie_id"
                    f" WHERE mc.person_id = p.id AND {movie_where})"
                )
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT p.id, p.name, p.known_for, p.birth_date FROM people p
                    WHERE p.name ILIKE %s {visible}
                    ORDER BY lower(p.name) <> lower(%s), p.name, p.id LIMIT 20
                    """,
                    (pattern, *params, query),
                )
                rows = cur.fetchall()
            return api.response(
                {
                    "status": "ok",
                    "people": [
                        {
                            "personId": str(row["id"]),
                            "name": row["name"],
                            "knownFor": row["known_for"] or "",
                            "birthday": str(row["birth_date"]) if row["birth_date"] else "",
                        }
                        for row in rows
                    ],
                }
            )

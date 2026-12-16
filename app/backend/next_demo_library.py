"""The demo library: invented films for a demo server.

An operator who runs a server for app review sets ``MobileAppReview=True``. An
admin can then fill a new, empty server with the invented films of the iOS
app's demo library, and take exactly those out again.

Three rules hold this together:

* **Both gates are enforced here**, not in the UI: the environment variable,
  and a server without a single film, container or wishlist entry.
* **Removal follows a manifest.** Every id this module creates is written to
  one ``app_settings`` row in the same transaction, and only those ids are
  deleted. The ``demo_library`` marker on a record is never used to delete.
* **No lookup may touch a demo record.** An invented title can match a real
  film, so every path that fetches or sends data asks ``is_demo_*`` first.

The data in ``demo_library/`` is copied from the iOS repository by
``app/scripts/import_demo_library.py``.

Functions that need the application take it as ``api`` (the ``next_app``
module), so this module imports nothing from it and the metadata pipeline can
import the ``is_demo_*`` helpers.

See App-Guidance ``projects/discvault/specs/demo-library.md``.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import request, send_from_directory

try:
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    Jsonb = None

ENV_VAR = "MobileAppReview"
MARKER = "demo_library"
SETTING_KEY = "demo_library_manifest"
COVER_PATH = "/api/next/media/demo-covers/"

DATA_DIR = Path(__file__).resolve().parent / "demo_library"
COVERS_DIR = DATA_DIR / "covers"

#: Fields a refresh must not touch even on a path that forgot to ask. The guard
#: below is what keeps a lookup from happening at all; this is the second lock.
FIELD_LOCKS = ["backdrop", "poster", "title"]

_COVER_NAME = re.compile(r"^[A-Za-z0-9]+\.jpg$")
_CURRENCY = "EUR"
_RATING_COUNTRY = "NL"


class DemoLibraryError(Exception):
    """A request the demo library refuses, with the HTTP status to answer it."""

    def __init__(self, message: str, status: int = 409, code: str = "demo_library"):
        super().__init__(message)
        self.status = status
        self.code = code


# --- The environment gate ------------------------------------------------------


def offered() -> bool:
    """Whether the operator asked for the demo library on this server."""
    return str(os.environ.get(ENV_VAR) or "").strip().lower() == "true"


# --- Recognising a demo record -------------------------------------------------


def is_demo_metadata(metadata: Any) -> bool:
    return isinstance(metadata, dict) and metadata.get(MARKER) is True


def _is_demo_row(conn, table: str, row_id: Any) -> bool:
    try:
        row_uuid = uuid.UUID(str(row_id))
    except (TypeError, ValueError):
        return False
    with conn.cursor() as cur:
        cur.execute(f"SELECT metadata FROM {table} WHERE id=%s", (row_uuid,))
        row = cur.fetchone()
    return bool(row) and is_demo_metadata(row.get("metadata"))


def is_demo_movie(conn, movie_id: Any) -> bool:
    return _is_demo_row(conn, "movies", movie_id)


def is_demo_container(conn, container_id: Any) -> bool:
    return _is_demo_row(conn, "containers", container_id)


def is_demo_payload(conn, payload: Any) -> bool:
    """Whether a receiver-plugin payload describes a demo record."""
    if not isinstance(payload, dict):
        return False
    if payload.get("movieId"):
        return is_demo_movie(conn, payload["movieId"])
    if payload.get("containerId"):
        return is_demo_container(conn, payload["containerId"])
    return False


# --- The data ------------------------------------------------------------------


def load_data() -> dict[str, Any]:
    return json.loads((DATA_DIR / "library.json").read_text(encoding="utf-8"))


def cover_url(name: str | None) -> str | None:
    return f"{COVER_PATH}{name}.jpg" if name else None


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-") or "demo"


def _genre_key(label: str) -> str:
    return label.strip().lower().replace(" ", "_")


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _noon(day: date) -> datetime:
    return datetime.combine(day, time(12, 0), tzinfo=timezone.utc)


# --- State ---------------------------------------------------------------------


def read_manifest(conn, api) -> dict[str, Any] | None:
    value = api.app_setting_value(conn, SETTING_KEY, None)
    return value if isinstance(value, dict) else None


def blockers(conn) -> dict[str, int]:
    """What makes this server not new and empty. Deleted rows count too."""
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for key, table in (
            ("movies", "movies"),
            ("containers", "containers"),
            ("wishlist", "wishlist_items"),
        ):
            cur.execute(f"SELECT COUNT(*)::int AS count FROM {table}")
            count = int(cur.fetchone()["count"])
            if count:
                counts[key] = count
    return counts


def status(conn, api) -> dict[str, Any]:
    manifest = read_manifest(conn, api)
    result: dict[str, Any] = {"loaded": manifest is not None, "blockers": {}}
    if manifest is None:
        result["blockers"] = blockers(conn)
    else:
        result["counts"] = {
            "movies": len(manifest.get("movies") or []),
            "containers": len(manifest.get("containers") or []),
            "accounts": len(manifest.get("users") or []),
        }
    return result


def _lock(conn) -> None:
    """One load or removal at a time, across every API worker."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (SETTING_KEY,))


# --- Loading -------------------------------------------------------------------


def load(conn, api, actor: dict[str, Any]) -> dict[str, Any]:
    """Fill an empty server, or top up accounts made since it was filled."""
    with conn.transaction():
        _lock(conn)
        manifest = read_manifest(conn, api)
        data = load_data()
        created = manifest is None
        if created:
            # The writers are held off until this commits, so "empty" is still
            # true when the last film goes in.
            with conn.cursor() as cur:
                cur.execute("LOCK TABLE movies, containers, wishlist_items IN EXCLUSIVE MODE")
            found = blockers(conn)
            if found:
                detail = ", ".join(f"{count} {name}" for name, count in found.items())
                raise DemoLibraryError(
                    f"The demo library needs a new, empty server. This one holds {detail}.",
                    409,
                    "demo_library_server_not_empty",
                )
            manifest = _create_library(conn, api, actor, data)
        added = _seed_accounts(conn, api, data, manifest)
        api.set_app_setting_value(conn, SETTING_KEY, manifest, actor_id=actor.get("id"))
        api.audit_event(
            conn,
            event_type="demo_library.loaded" if created else "demo_library.topped_up",
            category="admin",
            actor=actor,
            target_type="app_setting",
            target_id=None,
            summary="Loaded the demo library" if created else "Added new accounts to the demo library",
            metadata={"movies": len(manifest["movies"]), "newAccounts": added},
        )
    return {"created": created, "newAccounts": added}


def _create_library(conn, api, actor: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    owner_id = api.actor_or_instance_owner_id(conn, actor)
    manifest: dict[str, Any] = {
        "movies": [],
        "containers": [],
        "people": [],
        "locations": [],
        "films": {},
        "users": [],
        "userRows": {},
        "groupId": None,
        "enabledLoans": False,
    }
    locations: dict[str, str] = {}
    people: dict[str, uuid.UUID] = {}
    movie_ids: list[uuid.UUID] = []
    for film in data["films"]:
        movie_id = uuid.uuid4()
        _insert_movie(conn, api, movie_id, film, owner_id, _location(conn, api, film.get("location"), locations, manifest))
        _insert_credits(conn, movie_id, film, people, manifest)
        movie_ids.append(movie_id)
        manifest["movies"].append(str(movie_id))
        manifest["films"][film["title"]] = str(movie_id)

    container_ids: dict[str, uuid.UUID] = {}
    for box in data["boxSets"]:
        container_id = uuid.uuid4()
        metadata = {
            MARKER: True,
            "poster_url": cover_url(box["poster"]),
            "poster_locked": True,
            "backdrop_locked": True,
        }
        location_id = _location(conn, api, box.get("location"), locations, manifest)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO containers (
                    id, public_id, container_type, title, barcode, year, description,
                    location_id, owner_id, metadata, created_at, updated_at
                )
                VALUES (%s, %s, 'box_set', %s, %s, %s, %s, %s, %s, %s, now(), now())
                """,
                (
                    container_id,
                    f"demo-box-set-{container_id.hex[:12]}",
                    box["name"],
                    box.get("barcode"),
                    str(box["year"]) if box.get("year") else None,
                    box.get("description"),
                    location_id,
                    owner_id,
                    Jsonb(metadata),
                ),
            )
        container_ids[box["name"]] = container_id
        manifest["containers"].append(str(container_id))

    for movie_id in movie_ids:
        api.emit_movie_change(conn, movie_id)
    for container_id in container_ids.values():
        api.emit_container_change(conn, container_id, operation="upsert")
    for film, movie_id in zip(data["films"], movie_ids):
        if film.get("boxSet"):
            api.link_movie_into_container(conn, container_ids[film["boxSet"]], movie_id, actor=actor)

    # A regular account sees a film only as its owner or through a media group,
    # so the demo films share one group that every account is a member of.
    group_id = uuid.uuid4()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO media_groups (id, public_id, name, created_by, metadata, created_at, updated_at)
            VALUES (%s, %s, 'Demo library', %s, %s, now(), now())
            """,
            (group_id, f"demo-library-{group_id.hex[:12]}", actor.get("id"), Jsonb({MARKER: True})),
        )
        for movie_id in movie_ids:
            cur.execute(
                "INSERT INTO media_group_movies (group_id, movie_id) VALUES (%s, %s)",
                (group_id, movie_id),
            )
    manifest["groupId"] = str(group_id)

    # Loans are switched off on a new install, and nine demo loans would be
    # invisible without them.
    if not api.loans_system_enabled(conn):
        api.set_app_setting_value(conn, "loans_system_enabled", True, actor_id=actor.get("id"))
        manifest["enabledLoans"] = True
    return manifest


def _location(conn, api, path: str | None, known: dict[str, str], manifest: dict[str, Any]) -> str | None:
    """The id of ``"Room > Shelf"``, creating whatever part of it is missing."""
    if not path:
        return None
    parent: str | None = None
    walked: list[str] = []
    for name in (part.strip() for part in path.split(">")):
        walked.append(name)
        key = " > ".join(walked)
        if key not in known:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM locations WHERE name=%s AND parent_id IS NOT DISTINCT FROM %s LIMIT 1",
                    (name, parent),
                )
                row = cur.fetchone()
                if row:
                    known[key] = str(row["id"])
                else:
                    location_id = uuid.uuid4()
                    cur.execute(
                        """
                        INSERT INTO locations (id, public_id, parent_id, name, qr_token, metadata)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            location_id,
                            f"demo-location-{location_id.hex[:12]}",
                            parent,
                            name,
                            secrets.token_urlsafe(18),
                            Jsonb({MARKER: True}),
                        ),
                    )
                    known[key] = str(location_id)
                    manifest["locations"].append(str(location_id))
                    api.emit_location_change(conn, location_id, operation="upsert")
        parent = known[key]
    return parent


def _insert_movie(conn, api, movie_id: uuid.UUID, film: dict[str, Any], owner_id: Any, location_id: str | None) -> None:
    added = _date(film.get("added"))
    metadata = {
        MARKER: True,
        "field_locks": FIELD_LOCKS,
        "poster_url": cover_url(film["poster"]),
        "director": film.get("director"),
        "studios": film.get("studio"),
    }
    if film.get("backdrop"):
        metadata["backdrop_url"] = cover_url(film["backdrop"])
    body: dict[str, Any] = {
        "hdr": film.get("hdr") or [],
        "videoResolution": film.get("resolution"),
        "audioTracks": [film["audio"]] if film.get("audio") else [],
        "contentRating": film.get("contentRating"),
        "ratingCountry": _RATING_COUNTRY,
    }
    if film.get("steelbook"):
        body["carrierType"] = "steelbook"
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO movies (
                id, public_id, barcode, title, sort_title, year, format, edition,
                runtime_minutes, overview, rating, purchase_date, estimated_value,
                estimated_value_currency, location_id, owner_id, metadata,
                created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    COALESCE(%s, now()), now())
            """,
            (
                movie_id,
                f"demo-movie-{movie_id.hex[:12]}",
                film.get("barcode"),
                film["title"],
                film["title"],
                str(film["year"]) if film.get("year") else None,
                film.get("format"),
                film.get("edition"),
                film.get("runtime"),
                film.get("overview"),
                str(film["score"]) if film.get("score") is not None else None,
                added,
                film.get("value"),
                _CURRENCY if film.get("value") is not None else None,
                location_id,
                owner_id,
                Jsonb(metadata),
                _noon(added) if added else None,
            ),
        )
        api.upsert_movie_technical_edits(cur, movie_id, api.movie_technical_edits(body))
        for genre in film.get("genres") or []:
            cur.execute(
                """
                INSERT INTO movie_genres (movie_id, genre_key)
                SELECT %s, key FROM genres WHERE key=%s
                ON CONFLICT DO NOTHING
                """,
                (movie_id, _genre_key(genre)),
            )


def _insert_credits(conn, movie_id: uuid.UUID, film: dict[str, Any], people: dict[str, uuid.UUID], manifest: dict[str, Any]) -> None:
    credits = [("cast", name, None, order) for order, name in enumerate(film.get("cast") or [])]
    if film.get("director"):
        credits.append(("crew", film["director"], "Director", 0))
    with conn.cursor() as cur:
        for credit_type, name, job, order in credits:
            if name not in people:
                person_id = uuid.uuid4()
                cur.execute(
                    "INSERT INTO people (id, public_id, name, metadata) VALUES (%s, %s, %s, %s)",
                    (person_id, f"demo-person-{_slug(name)}-{person_id.hex[:6]}", name, Jsonb({MARKER: True})),
                )
                people[name] = person_id
                manifest["people"].append(str(person_id))
            cur.execute(
                """
                INSERT INTO movie_credits (movie_id, person_id, credit_type, job, sort_order)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (movie_id, people[name], credit_type, job, order),
            )


# --- What each account gets ----------------------------------------------------


def _seed_accounts(conn, api, data: dict[str, Any], manifest: dict[str, Any]) -> int:
    """Give every account that has none yet its demo tags, history and lists."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE status='active' ORDER BY created_at, id")
        user_ids = [row["id"] for row in cur.fetchall()]
    seeded = set(manifest.get("users") or [])
    new_users = [user_id for user_id in user_ids if str(user_id) not in seeded]
    if not new_users:
        return 0
    films = [
        (film, uuid.UUID(manifest["films"][film["title"]]))
        for film in data["films"]
        if film["title"] in manifest["films"]
    ]
    snapshots: dict[str, dict[str, Any]] = {}

    def snapshot(film: dict[str, Any], movie_id: uuid.UUID) -> dict[str, Any] | None:
        """``None`` when somebody deleted this demo film since it was loaded."""
        if film["title"] not in snapshots:
            if not api.movie_entity(conn, movie_id):
                return None
            snapshots[film["title"]] = {**api.personal_list_movie_snapshot(conn, movie_id), MARKER: True}
        return snapshots[film["title"]]

    for user_id in new_users:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO media_group_members (group_id, user_id, role)
                SELECT id, %s, 'member' FROM media_groups WHERE id=%s
                ON CONFLICT (group_id, user_id) DO NOTHING
                """,
                (user_id, manifest["groupId"]),
            )
        manifest["userRows"][str(user_id)] = _seed_account(conn, api, data, films, snapshot, user_id)
        manifest["users"].append(str(user_id))
    return len(new_users)


def _seed_account(conn, api, data, films, snapshot, user_id) -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {
        "tags": [], "movieTags": [], "history": [], "watchlist": [], "wishlist": [], "loans": [],
    }
    tags: dict[str, Any] = {}
    with conn.cursor() as cur:
        for tag in data["tags"]:
            cur.execute(
                """
                INSERT INTO tags (user_id, name, slug, color) VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, slug) DO NOTHING
                RETURNING id
                """,
                (user_id, tag["name"], _slug(tag["name"]), tag.get("color")),
            )
            row = cur.fetchone()
            if row:
                rows["tags"].append(str(row["id"]))
                api.emit_tag_change(conn, user_id, row["id"], operation="upsert")
            else:
                # The account's own tag of that name: used, never removed.
                cur.execute("SELECT id FROM tags WHERE user_id=%s AND slug=%s", (user_id, _slug(tag["name"])))
                row = cur.fetchone()
            tags[tag["name"]] = row["id"]

    by_title: dict[str, tuple[dict[str, Any], uuid.UUID]] = {}
    for film, movie_id in films:
        frozen = snapshot(film, movie_id)
        if frozen is None:
            continue
        by_title[film["title"]] = (film, movie_id)
        with conn.cursor() as cur:
            for name in film.get("tags") or []:
                if name not in tags:
                    continue
                cur.execute(
                    """
                    INSERT INTO movie_tags (user_id, tag_id, movie_id) VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING RETURNING id
                    """,
                    (user_id, tags[name], movie_id),
                )
                row = cur.fetchone()
                if row:
                    rows["movieTags"].append(str(row["id"]))
                    api.emit_movie_tag_change(conn, user_id, row["id"], operation="upsert")
            watched = _date(film.get("watched"))
            if watched:
                cur.execute(
                    """
                    INSERT INTO watch_history (user_id, movie_id, watched_at, snapshot)
                    VALUES (%s, %s, %s, %s) RETURNING id
                    """,
                    (user_id, movie_id, _noon(watched), Jsonb(api.json_ready(frozen))),
                )
                entry_id = cur.fetchone()["id"]
                rows["history"].append(str(entry_id))
                api.emit_watch_history_change(conn, user_id, entry_id, operation="upsert", movie_id=movie_id)
            if film.get("watchlist"):
                cur.execute(
                    """
                    INSERT INTO watchlist_items (user_id, movie_id, snapshot) VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING RETURNING id
                    """,
                    (user_id, movie_id, Jsonb(api.json_ready(frozen))),
                )
                row = cur.fetchone()
                if row:
                    rows["watchlist"].append(str(row["id"]))
                    api.emit_watchlist_change(conn, user_id, movie_id, operation="upsert")

    for entry in data["wishlist"]:
        fields = {
            "title": entry["title"],
            "year": entry.get("year"),
            "barcode": entry.get("barcode"),
            "format": entry.get("format"),
            "movievault_id": None,
            "poster_url": cover_url(entry.get("poster")),
            "note": entry.get("note"),
        }
        item_id, created = api._insert_wishlist_item_once(
            conn,
            user_id=user_id,
            created_by_user_id=user_id,
            fields=fields,
            snapshot={**fields, MARKER: True},
        )
        if not created:
            continue
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE wishlist_items
                SET alert_enabled=%s, target_price=%s, last_seen_price=%s, price_currency=%s
                WHERE id=%s
                """,
                (
                    bool(entry.get("alert")),
                    entry.get("target"),
                    entry.get("current"),
                    entry.get("currency") or _CURRENCY,
                    item_id,
                ),
            )
        rows["wishlist"].append(str(item_id))
        api.emit_wishlist_change(conn, user_id, item_id, operation="upsert")

    now = datetime.now(timezone.utc)
    for loan in data["loans"]:
        if loan["film"] not in by_title:
            continue
        film, movie_id = by_title[loan["film"]]
        loaned_at = now - timedelta(days=loan["loanedDaysAgo"])
        due_at = now + timedelta(days=loan["dueInDays"]) if loan.get("dueInDays") is not None else None
        returned_at = (
            loaned_at + timedelta(days=loan["returnedAfterDays"])
            if loan.get("returnedAfterDays") is not None
            else None
        )
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO loans (
                    user_id, created_by_user_id, movie_id, snapshot, borrower_name,
                    loaned_at, due_at, returned_at, note
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                """,
                (
                    user_id,
                    user_id,
                    movie_id,
                    Jsonb(api.json_ready(snapshot(film, movie_id))),
                    loan["borrower"],
                    loaned_at,
                    due_at,
                    returned_at,
                    loan.get("note"),
                ),
            )
            loan_id = cur.fetchone()["id"]
        rows["loans"].append(str(loan_id))
        api.emit_loan_change(conn, user_id, loan_id, operation="upsert", movie_id=movie_id)
    return rows


# --- Removal -------------------------------------------------------------------


def remove(conn, api, actor: dict[str, Any]) -> dict[str, Any]:
    """Take out what `load` put in. Anything added since stays."""
    with conn.transaction():
        _lock(conn)
        manifest = read_manifest(conn, api)
        if manifest is None:
            return {"removed": False, "movies": 0}
        for user_id, rows in (manifest.get("userRows") or {}).items():
            _remove_account_rows(conn, api, user_id, rows)
        movies = sum(_remove_movie(conn, api, movie_id) for movie_id in manifest.get("movies") or [])
        for container_id in manifest.get("containers") or []:
            if api.container_entity(conn, uuid.UUID(container_id)):
                api.delete_container_records(conn, uuid.UUID(container_id), delete_members=False)
                api.emit_container_change(conn, container_id, operation="delete")
        # Tags go after the films: what is still assigned by now is the
        # account's own use of the tag, and that keeps it.
        for user_id, rows in (manifest.get("userRows") or {}).items():
            for tag_id in rows.get("tags") or []:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM tags t WHERE t.id=%s
                          AND NOT EXISTS (SELECT 1 FROM movie_tags mt WHERE mt.tag_id=t.id)
                        RETURNING id
                        """,
                        (tag_id,),
                    )
                    if cur.fetchone():
                        api.emit_tag_change(conn, user_id, tag_id, operation="delete")
        with conn.cursor() as cur:
            if manifest.get("groupId"):
                cur.execute("DELETE FROM media_groups WHERE id=%s", (manifest["groupId"],))
            for person_id in manifest.get("people") or []:
                cur.execute(
                    """
                    DELETE FROM people p WHERE p.id=%s
                      AND NOT EXISTS (SELECT 1 FROM movie_credits c WHERE c.person_id=p.id)
                    """,
                    (person_id,),
                )
        # Deepest first. A location somebody has since put something in stays.
        for location_id in reversed(manifest.get("locations") or []):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM locations l WHERE l.id=%s
                      AND NOT EXISTS (SELECT 1 FROM movies m WHERE m.location_id=l.id)
                      AND NOT EXISTS (SELECT 1 FROM containers c WHERE c.location_id=l.id)
                      AND NOT EXISTS (SELECT 1 FROM locations child WHERE child.parent_id=l.id)
                    RETURNING id
                    """,
                    (location_id,),
                )
                if cur.fetchone():
                    api.emit_location_change(conn, location_id, operation="delete")
        if manifest.get("enabledLoans"):
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM loans LIMIT 1")
                in_use = cur.fetchone()
            if not in_use:
                api.set_app_setting_value(conn, "loans_system_enabled", False, actor_id=actor.get("id"))
        with conn.cursor() as cur:
            cur.execute("DELETE FROM app_settings WHERE key=%s", (SETTING_KEY,))
        api.audit_event(
            conn,
            event_type="demo_library.removed",
            category="admin",
            actor=actor,
            target_type="app_setting",
            target_id=None,
            summary="Removed the demo library",
            metadata={"movies": movies},
        )
    return {"removed": True, "movies": movies}


def _remove_account_rows(conn, api, user_id: str, rows: dict[str, list[str]]) -> None:
    """One account's demo rows, each announced on its private sync stream."""
    for loan_id in rows.get("loans") or []:
        if _delete_returning(conn, "DELETE FROM loans WHERE id=%s RETURNING movie_id", loan_id):
            api.emit_loan_change(conn, user_id, loan_id, operation="delete")
    for item_id in rows.get("wishlist") or []:
        if _delete_returning(conn, "DELETE FROM wishlist_items WHERE id=%s RETURNING id", item_id):
            api.emit_wishlist_change(conn, user_id, item_id, operation="delete")
    for entry_id in rows.get("history") or []:
        deleted = _delete_returning(conn, "DELETE FROM watch_history WHERE id=%s RETURNING movie_id", entry_id)
        if deleted:
            api.emit_watch_history_change(
                conn, user_id, entry_id, operation="delete", movie_id=deleted.get("movie_id")
            )
    for item_id in rows.get("watchlist") or []:
        deleted = _delete_returning(conn, "DELETE FROM watchlist_items WHERE id=%s RETURNING movie_id", item_id)
        if deleted and deleted.get("movie_id"):
            api.emit_watchlist_change(conn, user_id, deleted["movie_id"], operation="delete")
    for movie_tag_id in rows.get("movieTags") or []:
        deleted = _delete_returning(
            conn, "DELETE FROM movie_tags WHERE id=%s RETURNING tag_id, movie_id", movie_tag_id
        )
        if deleted:
            api.emit_movie_tag_change(
                conn, user_id, movie_tag_id, operation="delete",
                tag_id=deleted.get("tag_id"), movie_id=deleted.get("movie_id"),
            )


def _delete_returning(conn, sql: str, row_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(sql, (row_id,))
        return cur.fetchone()


def _remove_movie(conn, api, movie_id: str) -> int:
    movie_uuid = uuid.UUID(movie_id)
    if not api.movie_entity(conn, movie_uuid):
        return 0
    # The film takes other people's tags and ratings of it along by cascade,
    # which says nothing to their sync streams. Say it first.
    with conn.cursor() as cur:
        cur.execute("DELETE FROM movie_tags WHERE movie_id=%s RETURNING id, user_id, tag_id", (movie_uuid,))
        tagged = cur.fetchall()
        cur.execute("DELETE FROM movie_user_ratings WHERE movie_id=%s RETURNING user_id", (movie_uuid,))
        rated = cur.fetchall()
    for row in tagged:
        api.emit_movie_tag_change(
            conn, row["user_id"], row["id"], operation="delete",
            tag_id=row["tag_id"], movie_id=movie_uuid,
        )
    for row in rated:
        api.emit_movie_rating_change(conn, row["user_id"], movie_uuid, operation="delete")
    api.delete_movie_records(conn, movie_uuid)
    api.emit_movie_delete_change(conn, movie_uuid, {"id": str(movie_uuid)})
    return 1


# --- Routes --------------------------------------------------------------------


def register_demo_library_routes(flask_app, *, connect, api) -> None:
    def refuse(error: DemoLibraryError):
        return api.NextApiError(str(error), error.status, error.code)

    def require_offered() -> None:
        # Without the variable the routes do not exist, for anybody.
        if not offered():
            raise api.NextApiError("Not found", 404)

    @flask_app.get("/api/next/admin/demo-library")
    def demo_library_status():
        require_offered()
        with connect() as conn:
            api.require_next_admin_user(conn)
            return api.response({"status": "ok", **status(conn, api)})

    @flask_app.put("/api/next/admin/demo-library")
    def set_demo_library():
        require_offered()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise api.NextApiError("An 'enabled' boolean is required", 400)
        with connect() as conn:
            actor = api.require_next_admin_user(conn)
            try:
                result = load(conn, api, actor) if body["enabled"] else remove(conn, api, actor)
            except DemoLibraryError as error:
                raise refuse(error) from error
            return api.response({"status": "ok", **result, **status(conn, api)})

    @flask_app.get(COVER_PATH + "<name>")
    def demo_library_cover(name: str):
        # Served whether or not the variable is still set: a loaded library must
        # not lose its covers. The pictures are invented.
        if not _COVER_NAME.match(name):
            raise api.NextApiError("Not found", 404)
        return send_from_directory(COVERS_DIR, name, max_age=86400)

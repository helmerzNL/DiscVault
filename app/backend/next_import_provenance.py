"""Which release facts of a film an import wrote.

An import brings in what somebody else's database says about a release. That is
fine in the owner's own collection, but it must be possible to keep it out of,
or take it back from, anything that leaves this server. So every import run
notes, per film, which fields it filled and a fingerprint of the value it
wrote. A value the owner changed afterwards no longer has that fingerprint, and
is then their own input.

The table is only ever added to. It is not part of the sync to the apps and is
never sent anywhere; the full backup carries it, so a restored server still
knows. Cast and crew are not in it: a line an import read is a row of
``movie_credit_edits`` with ``import_source`` set, which says the same per line.

Rules: App-Guidance ``projects/discvault/specs/collection-import-normalization.md`` §17.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

try:  # pragma: no cover - package import for tests and local tooling
    from .next_metadata import Jsonb, table_exists
except ImportError:  # pragma: no cover - direct module execution
    from next_metadata import Jsonb, table_exists

TABLE = "movie_import_provenance"
#: An import from before the table existed: every field, unknown which.
EVERY_FIELD = "*"

#: What says which release this is, as opposed to what the owner did with their
#: copy (purchase, notes, rating, location), which is never shared anyway.
MOVIE_COLUMNS: tuple[str, ...] = (
    "barcode", "title", "original_title", "year", "release_date", "format", "edition",
    "edition_type", "country", "language", "runtime_minutes", "overview", "release_title",
    "media_type", "disc_count",
)
METADATA_KEYS: tuple[str, ...] = ("director", "actor", "poster_url", "backdrop_url")
SPEC_COLUMNS: tuple[str, ...] = (
    "hdr", "packaging", "screen_ratios", "audio_tracks", "subtitles", "regions",
    "content_ratings", "video_resolution", "video_codecs", "carrier_type",
    "steelbook_format", "outer_packaging", "finishes",
)
IDENTIFIERS = "identifiers"


def available(conn) -> bool:
    return table_exists(conn, TABLE)


def fingerprint(value: Any) -> str | None:
    """A short, stable mark of one value; None for "no value"."""
    if isinstance(value, str):
        value = value.strip()
    if value in (None, "", [], {}):
        return None
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def snapshot(conn, movie_id: Any) -> dict[str, str]:
    """The fingerprint of every tracked field the film has a value for."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(MOVIE_COLUMNS)}, metadata FROM movies WHERE id=%s",
            (movie_id,),
        )
        movie = cur.fetchone()
        if not movie:
            return {}
        values: dict[str, Any] = {column: movie.get(column) for column in MOVIE_COLUMNS}
        metadata = movie.get("metadata") if isinstance(movie.get("metadata"), dict) else {}
        for key in METADATA_KEYS:
            values[f"metadata.{key}"] = metadata.get(key)
        if table_exists(conn, "movie_technical_specs"):
            cur.execute(
                f"SELECT {', '.join(SPEC_COLUMNS)} FROM movie_technical_specs WHERE movie_id=%s",
                (movie_id,),
            )
            specs = cur.fetchone() or {}
            for column in SPEC_COLUMNS:
                values[f"specs.{column}"] = specs.get(column)
        cur.execute(
            """
            SELECT provider_id, identifier_type, identifier FROM movie_identifiers
            WHERE movie_id=%s ORDER BY provider_id, identifier_type, identifier
            """,
            (movie_id,),
        )
        values[IDENTIFIERS] = [
            [row["provider_id"], row["identifier_type"], row["identifier"]] for row in cur.fetchall()
        ]
    marks = {field: fingerprint(value) for field, value in values.items()}
    return {field: mark for field, mark in marks.items() if mark}


def record(conn, movie_id: Any, plugin_id: str, before: dict[str, str] | None) -> list[str]:
    """Note what an import run filled on one film. Returns the fields.

    ``before`` is the film's snapshot from before the run wrote anything, and
    nothing for a film the run created. A field whose value is as it was is not
    the import's: a rerun that changes nothing adds no row.
    """
    if not available(conn):
        return []
    after = snapshot(conn, movie_id)
    filled = {field: mark for field, mark in after.items() if (before or {}).get(field) != mark}
    if not filled:
        return []
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {TABLE} (id, movie_id, plugin_id, fields) VALUES (%s, %s, %s, %s)",
            (uuid4(), movie_id, str(plugin_id or "")[:200] or "import", Jsonb(filled)),
        )
    return sorted(filled)


def imported_fields(conn, movie_ids: list[Any]) -> dict[str, dict[str, str]]:
    """Per film: each field whose present value is still what an import wrote.

    The value is the import that wrote it. A film with only an "every field"
    row (an import from before the table) answers with every field it has a
    value for, because nobody recorded which were the import's.
    """
    if not movie_ids or not available(conn):
        return {}
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT movie_id, plugin_id, fields FROM {TABLE}
            WHERE movie_id = ANY(%s) ORDER BY imported_at, id
            """,
            (list(movie_ids),),
        )
        rows = cur.fetchall()
    answer: dict[str, dict[str, str]] = {}
    current: dict[str, dict[str, str]] = {}
    for row in rows:
        movie_id = str(row["movie_id"])
        if movie_id not in current:
            current[movie_id] = snapshot(conn, row["movie_id"])
        fields = row["fields"] if isinstance(row["fields"], dict) else {}
        mine = answer.setdefault(movie_id, {})
        for field, mark in current[movie_id].items():
            if EVERY_FIELD in fields or fields.get(field) == mark:
                mine[field] = row["plugin_id"]
    return {movie_id: fields for movie_id, fields in answer.items() if fields}

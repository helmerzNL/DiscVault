"""Series and season shaping for TV releases.

Migration 063 created ``series``, ``series_seasons`` and the ``movie_seasons``
join, and left them unused: the type was a flag on a disc, with no way to say
*which* series a disc belongs to. This module is the validation half of closing
that gap; the SQL and the routes live in ``next_app.py`` beside the container
endpoints they are modelled on.

Three rules from the schema are worth restating, because they shape the payloads
here rather than being enforced only at write time:

- ``movies_series_requires_show`` — a disc may only carry a ``series_id`` when
  its ``media_type`` is ``SHOW``. Callers get a 400, not a constraint violation.
- ``uq_series_seasons_number_live`` — season numbers are unique per series among
  live rows, so a re-added season number is a conflict rather than a duplicate.
- Zero season links means "the complete series, or unspecified". It is not a
  missing value, so an empty list is a legitimate thing to send.
"""

from __future__ import annotations

import re
import uuid
from typing import Any
from uuid import UUID

try:
    from .next_common import NextApiError
    from .next_import import clean_text
except ImportError:  # pragma: no cover - supports direct module execution
    from next_common import NextApiError
    from next_import import clean_text


SERIES_TEXT_LIMITS = {
    "title": 300,
    "sort_title": 300,
    "original_title": 300,
    "start_year": 40,
    "end_year": 40,
    "overview": 8000,
}

SEASON_TEXT_LIMITS = {
    "title": 300,
    "year": 40,
    "overview": 8000,
}

# Matches the movies table, which stores years as text because a source can
# legitimately hold "1999-2006" or a partial year.
MAX_SEASON_NUMBER = 10_000


def _text_field(
    body: dict[str, Any],
    column: str,
    *aliases: str,
    limits: dict[str, int],
    required: bool = False,
) -> str | None:
    """Read one text column from a body that may use either spelling.

    Presence-keyed like ``movie_media_type_value``: a key that is absent is not
    the same as a key sent empty, and only the latter clears a stored value.
    """
    keys = (column, *aliases)
    if not any(key in body for key in keys):
        if required:
            raise NextApiError(f"{keys[0]} is required", 400)
        return None
    raw = next(body[key] for key in keys if key in body)
    value = clean_text(raw)
    if value is None:
        if required:
            raise NextApiError(f"{keys[0]} is required", 400)
        return None
    limit = limits[column]
    if len(value) > limit:
        raise NextApiError(f"{keys[0]} must be {limit} characters or fewer", 400)
    return value


def series_payload(body: dict[str, Any], *, require_title: bool = True) -> dict[str, Any]:
    """Validate and normalize the writable columns of a series."""
    if not isinstance(body, dict):
        raise NextApiError("Series request body must be an object", 400)
    title = _text_field(body, "title", limits=SERIES_TEXT_LIMITS, required=require_title)
    sort_title = _text_field(
        body, "sort_title", "sortTitle", limits=SERIES_TEXT_LIMITS
    )
    return {
        "title": title,
        # Falling back to the title keeps list ordering stable for a caller that
        # never sends a sort title, which is every caller today.
        "sort_title": sort_title or title,
        "original_title": _text_field(
            body, "original_title", "originalTitle", limits=SERIES_TEXT_LIMITS
        ),
        "start_year": _text_field(
            body, "start_year", "startYear", limits=SERIES_TEXT_LIMITS
        ),
        "end_year": _text_field(body, "end_year", "endYear", limits=SERIES_TEXT_LIMITS),
        "overview": _text_field(body, "overview", limits=SERIES_TEXT_LIMITS),
    }


def season_number_value(body: dict[str, Any]) -> int:
    """A season number, which the schema requires and constrains to >= 0.

    Zero is deliberately allowed: specials are season 0 on TMDB and on the
    printed spine of plenty of box sets.
    """
    keys = ("season_number", "seasonNumber")
    if not any(key in body for key in keys):
        raise NextApiError("seasonNumber is required", 400)
    raw = next(body[key] for key in keys if key in body)
    if isinstance(raw, bool):
        raise NextApiError("seasonNumber must be a whole number", 400)
    try:
        number = int(str(raw).strip())
    except (TypeError, ValueError):
        raise NextApiError("seasonNumber must be a whole number", 400) from None
    if number < 0:
        raise NextApiError("seasonNumber must be zero or greater", 400)
    if number > MAX_SEASON_NUMBER:
        raise NextApiError(
            f"seasonNumber must be {MAX_SEASON_NUMBER} or fewer", 400
        )
    return number


def episode_count_value(body: dict[str, Any]) -> int | None:
    keys = ("episode_count", "episodeCount")
    if not any(key in body for key in keys):
        return None
    raw = next(body[key] for key in keys if key in body)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise NextApiError("episodeCount must be a whole number", 400)
    try:
        count = int(str(raw).strip())
    except (TypeError, ValueError):
        raise NextApiError("episodeCount must be a whole number", 400) from None
    if count < 0:
        raise NextApiError("episodeCount must be zero or greater", 400)
    return count


def season_payload(body: dict[str, Any], *, require_number: bool = True) -> dict[str, Any]:
    """Validate and normalize the writable columns of a season."""
    if not isinstance(body, dict):
        raise NextApiError("Season request body must be an object", 400)
    payload: dict[str, Any] = {
        "title": _text_field(body, "title", limits=SEASON_TEXT_LIMITS),
        "year": _text_field(body, "year", limits=SEASON_TEXT_LIMITS),
        "overview": _text_field(body, "overview", limits=SEASON_TEXT_LIMITS),
        "episode_count": episode_count_value(body),
    }
    has_number = any(key in body for key in ("season_number", "seasonNumber"))
    if require_number or has_number:
        payload["season_number"] = season_number_value(body)
    return payload


def normalize_season_ids(value: Any) -> list[UUID]:
    """Read the season links for a disc, de-duplicated and order-preserving.

    An empty list is meaningful — it is "the complete series, or unspecified" —
    so it is returned as an empty list rather than folded into None. Deciding
    between "no link" and "not stated" is the caller's job, keyed on whether the
    key was present at all.
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise NextApiError("seasonIds must be a list", 400)
    seen: set[UUID] = set()
    season_ids: list[UUID] = []
    for entry in value:
        text = clean_text(entry)
        if text is None:
            continue
        try:
            season_id = UUID(text)
        except (TypeError, ValueError):
            raise NextApiError(f"seasonIds contains an invalid id: {text}", 400) from None
        if season_id in seen:
            continue
        seen.add(season_id)
        season_ids.append(season_id)
    return season_ids


# --------------------------------------------------------------------------
# Resolving a series a metadata source stated
# --------------------------------------------------------------------------
#
# These live here rather than beside the series routes in ``next_app`` for a
# concrete reason: ``next_app`` imports ``next_metadata``, and the caller is
# ``next_metadata``. Putting the SQL where the routes are would close that
# import loop. This module already owns the validation half and has no heavy
# dependencies, so it is the seam that does not cost an import cycle.

# The default namespace, not the only one. It stays the default because the
# MovieVault feed states television identity as a TMDB television id and says so
# by omission -- it names no type at all -- so reading an unstated type as
# anything else would silently re-file every series the feed has ever placed.
# A source that speaks its own namespace says which one, and TheTVDB does.
SERIES_IDENTIFIER_TYPE = "tmdb_tv"

# TheTVDB's series namespace. A sibling of `tmdb_tv`, never folded into it: the
# two number spaces overlap, so the type is what makes an id mean one show.
TVDB_IDENTIFIER_TYPE = "tvdb"

# IMDb's title namespace, stored against the series. An IMDb id names exactly one
# title of either kind, so on a series it is as unambiguous as the other two --
# but it is a *lookup key*, not an anchor: a source that speaks it (TMDB's
# `/find`, TheTVDB's `remoteid`) resolves it to its own id and then describes the
# show by that. It is therefore asked after the two namespaces above, and never
# decides which series a disc belongs to when a stronger id is available.
IMDB_IDENTIFIER_TYPE = "imdb"

# The order in which a series' ids are asked when looking it up. The TMDB
# television id comes first because it is the namespace every series the feed
# ever placed was created under; when two ids name *different* series, the one
# found first wins and the other id is not added to it (App-Guidance
# media-type-and-series-hierarchy §7r). Any other namespace a source states is
# asked after these three.
SERIES_IDENTIFIER_ORDER = (SERIES_IDENTIFIER_TYPE, TVDB_IDENTIFIER_TYPE, IMDB_IDENTIFIER_TYPE)

_IMDB_ID = re.compile(r"^tt\d{5,12}$")
_IMDB_URL = re.compile(r"imdb\.com/(?:[a-z]{2}/)?title/(tt\d+)", re.IGNORECASE)
_TVDB_URL = re.compile(r"thetvdb\.com/.*[?&]id=(\d+)", re.IGNORECASE)
_TMDB_TV_URL = re.compile(r"themoviedb\.org/tv/(\d+)", re.IGNORECASE)


def normalize_series_identifier(identifier_type: str, value: Any) -> str | None:
    """A typed identifier in its canonical form, or None when it is not one.

    Returns None for a value that does not fit the namespace it was typed into;
    a namespace this module does not know is passed through trimmed, because a
    source may speak one nobody here has a format for. A page address is
    accepted and the id taken from it, because whoever is looking an id up has
    that page open -- the same courtesy the edit screen's own fields extend.
    """
    text = clean_text(value)
    if text is None:
        return None
    if identifier_type == IMDB_IDENTIFIER_TYPE:
        match = _IMDB_URL.search(text)
        candidate = (match.group(1) if match else text).lower()
        return candidate if _IMDB_ID.fullmatch(candidate) else None
    if identifier_type in (TVDB_IDENTIFIER_TYPE, SERIES_IDENTIFIER_TYPE):
        pattern = _TVDB_URL if identifier_type == TVDB_IDENTIFIER_TYPE else _TMDB_TV_URL
        match = pattern.search(text)
        candidate = match.group(1) if match else text
        return candidate if candidate.isdigit() and 0 < len(candidate) <= 12 else None
    return text


def series_id_for_identifier(
    cur: Any,
    *,
    provider_id: str,
    identifier: str,
    identifier_type: str = SERIES_IDENTIFIER_TYPE,
) -> UUID | None:
    """The live series carrying this identifier, if one already does.

    ``provider_id`` is accepted for the callers' sake and deliberately not part
    of the match (see the query below): it says which source reported the id,
    which is not part of what the id names.

    Soft-deleted series are ignored rather than resurrected. A deleted series is
    a statement by whoever deleted it, and quietly reviving it because a feed
    mentioned the show again would overrule that with no trace.

    ``identifier_type`` is part of the lookup rather than a constant because an
    id means nothing without the namespace it was issued in: TheTVDB's 305288
    and TMDB's 305288 are different shows, and matching on the number alone
    would hand one series' row to the other.
    """
    # Matched on the namespace and the id, not on which source reported it.
    # `provider_id` records who said so; the identity is the id in its own
    # namespace. A show picked from TMDB in the Add screen is stored under
    # provider `tmdb`, the same show placed by the MovieVault feed under
    # `movievault_v2`, and both carry `tmdb_tv` 4613 -- matching on the
    # provider too made them two series, so a second release of the show was
    # never linked to the first. The identifier editor's clash check
    # (`set_series_identity`) already treats identity this way.
    cur.execute(
        """
        SELECT s.id
        FROM series_identifiers si
        JOIN series s ON s.id = si.series_id
        WHERE si.identifier_type = %s
          AND si.identifier = %s
          AND s.deleted_at IS NULL
        ORDER BY s.created_at, s.id
        LIMIT 1
        """,
        (identifier_type or SERIES_IDENTIFIER_TYPE, identifier),
    )
    row = cur.fetchone()
    if not row:
        return None
    return row["id"] if isinstance(row, dict) else row[0]


def series_id_for_identifiers(
    cur: Any,
    identifiers: list[dict[str, str]],
) -> UUID | None:
    """The live series any of these identifiers names, asked in order.

    ``identifiers`` is the list ``provider_series_payload`` produces: each entry
    an ``identifier_type`` and an ``identifier``, already in
    ``SERIES_IDENTIFIER_ORDER``. The first id that finds a series decides. A
    series is reachable by every id it carries, so a show created under one
    namespace -- picked from TheTVDB in the Add screen, say -- is found again
    when the feed names it by another.
    """
    for entry in identifiers:
        found = series_id_for_identifier(
            cur,
            provider_id="",
            identifier=entry["identifier"],
            identifier_type=entry["identifier_type"],
        )
        if found is not None:
            return found
    return None


def series_identifier_holder(
    cur: Any,
    *,
    identifier_type: str,
    identifier: str,
    other_than: UUID | None = None,
) -> dict[str, Any] | None:
    """The live series other than ``other_than`` that already carries this id.

    One identifier may not name two series: ``series_id_for_identifier`` would
    then return whichever was created first, and discs would start attaching to
    one of two rows by age. So an id another series holds is refused rather
    than added -- the same rule the manual identifier route applies
    (``set_series_identity``), so a filled id and a typed one obey one check.
    """
    cur.execute(
        """
        SELECT s.id, s.title
        FROM series_identifiers si
        JOIN series s ON s.id = si.series_id
        WHERE si.identifier_type = %s AND si.identifier = %s
          AND (%s::uuid IS NULL OR si.series_id <> %s::uuid)
          AND s.deleted_at IS NULL
        ORDER BY s.created_at, s.id
        LIMIT 1
        """,
        (identifier_type, identifier, other_than, other_than),
    )
    row = cur.fetchone()
    if not row:
        return None
    if isinstance(row, dict):
        return {"id": row["id"], "title": row.get("title")}
    return {"id": row[0], "title": row[1]}


def add_missing_series_identifiers(
    cur: Any,
    series_uuid: UUID,
    identifiers: list[dict[str, str]],
    *,
    provider_id: str,
) -> list[dict[str, str]]:
    """Give a series the ids it lacks, and only those. Returns what was added.

    Fill-only, per namespace: a series that already carries a ``tvdb`` id keeps
    it even when a source names a different one. Correcting an id is a person's
    decision (``set_series_identity`` replaces); a refresh that quietly swapped
    one would re-point the series at another show with no trace.

    An id another live series already carries is skipped (see
    ``series_identifier_holder``). That is the case where two ids of one show
    name two different series -- a duplicate somebody has to resolve, and
    merging them here would move discs nobody asked to move.
    """
    cur.execute(
        "SELECT identifier_type FROM series_identifiers WHERE series_id = %s",
        (series_uuid,),
    )
    present = {
        (row["identifier_type"] if isinstance(row, dict) else row[0]) for row in cur.fetchall()
    }
    added: list[dict[str, str]] = []
    for entry in identifiers:
        identifier_type = entry["identifier_type"]
        identifier = entry["identifier"]
        if identifier_type in present:
            continue
        if series_identifier_holder(
            cur,
            identifier_type=identifier_type,
            identifier=identifier,
            other_than=series_uuid,
        ):
            continue
        cur.execute(
            """
            INSERT INTO series_identifiers (series_id, provider_id, identifier_type, identifier)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (series_id, provider_id, identifier_type, identifier) DO NOTHING
            """,
            (series_uuid, provider_id, identifier_type, identifier),
        )
        present.add(identifier_type)
        added.append({"identifier_type": identifier_type, "identifier": identifier})
    return added


def ensure_series(
    cur: Any,
    *,
    provider_id: str,
    identifier: str,
    title: str,
    identifier_type: str = SERIES_IDENTIFIER_TYPE,
    identifiers: list[dict[str, str]] | None = None,
) -> UUID:
    """Find the series this identifier names, or create it once.

    The lookup is by identifier and never by title. A title match would mint a
    fresh series for every edition of the same show, and it is not identity in
    any case: the same show is titled differently across regions, and two
    unrelated shows can share a name. The identifier is the only anchor that
    survives both.

    A created series carries nothing but its title. That is deliberate rather
    than lazy: the feed states identity and structure, and the descriptive
    content -- overview, artwork -- is fetched separately from a source DiscVault
    has its own relationship with. A row with a title and an id is enough to
    hang seasons and discs off, which is what this exists to do.

    ``identifiers`` carries every id the source stated (``tmdb_tv``, ``tvdb``,
    ...). The series is found by any of them; an existing one gains the ids it
    lacks, fill-only; a new one is created with all of them (App-Guidance
    media-type-and-series-hierarchy §7r). Without it the single ``identifier``
    is the whole statement, as before.
    """
    identifier_type = identifier_type or SERIES_IDENTIFIER_TYPE
    stated = identifiers or [{"identifier_type": identifier_type, "identifier": identifier}]
    existing = series_id_for_identifiers(cur, stated)
    if existing is not None:
        add_missing_series_identifiers(cur, existing, stated, provider_id=provider_id)
        return existing
    series_uuid = uuid.uuid4()
    cur.execute(
        """
        INSERT INTO series (id, public_id, title)
        VALUES (%s, %s, %s)
        """,
        (series_uuid, f"next-series-{series_uuid.hex[:12]}", title),
    )
    add_missing_series_identifiers(cur, series_uuid, stated, provider_id=provider_id)
    return series_uuid


def ensure_seasons(cur: Any, series_uuid: UUID, seasons: list[dict[str, Any]]) -> list[UUID]:
    """The season rows for these numbers, creating the ones that do not exist.

    Returns ids in the order given, because that order is the curator's: the
    feed publishes seasons by ``release_seasons.position`` rather than by number,
    since a set may present specials first or lead with the season it is marketed
    on. ``movie_seasons.sort_order`` preserves it.

    An existing season is reused and never rewritten. Its title may have been
    edited locally, and a re-sync is not a reason to overwrite that -- the same
    posture the merge policy takes for every other field a user can touch.
    """
    season_ids: list[UUID] = []
    for season in seasons:
        number = season.get("season_number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        cur.execute(
            """
            SELECT id FROM series_seasons
            WHERE series_id = %s AND season_number = %s AND deleted_at IS NULL
            """,
            (series_uuid, number),
        )
        row = cur.fetchone()
        if row:
            season_ids.append(row["id"] if isinstance(row, dict) else row[0])
            continue
        season_uuid = uuid.uuid4()
        cur.execute(
            """
            INSERT INTO series_seasons (
                id, public_id, series_id, season_number, title, year, episode_count
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                season_uuid,
                f"next-season-{season_uuid.hex[:12]}",
                series_uuid,
                number,
                season.get("title"),
                season.get("year"),
                season.get("episode_count"),
            ),
        )
        season_ids.append(season_uuid)
    return season_ids


def provider_series_payload(value: Any) -> dict[str, Any] | None:
    """Shape a provider's stated series into what the resolver needs.

    Returns None when the source said nothing usable. That is not the same as
    saying "no series": nothing here ever proposes *unlinking*, because a
    provider that stays silent has not disagreed with a link a user made.

    A source may state its identifier in its own namespace (``identifier`` plus
    ``identifierType``) or as the ``tmdbTvId`` this shape started out as. Both
    are accepted, and an unstated type means ``tmdb_tv``: the MovieVault feed
    has always sent a TMDB television id without naming the namespace, so
    reading silence as anything else would re-file every series it ever placed.
    The type travels onward rather than being resolved away here, because which
    namespace an id belongs to is the one thing that makes two equal numbers
    different shows.

    A block may state several ids at once -- ``tmdbTvId`` and ``tvdbId`` side by
    side, as MovieVault sends them since 0.42.0. All of them are returned under
    ``identifiers``, in ``SERIES_IDENTIFIER_ORDER``, one per namespace; the first
    is also returned as ``identifier``/``identifier_type`` for the callers that
    only ever needed one.
    """
    if not isinstance(value, dict):
        return None
    stated: dict[str, str] = {}
    tmdb_tv_id = clean_text(value.get("tmdbTvId"))
    if tmdb_tv_id:
        stated[SERIES_IDENTIFIER_TYPE] = tmdb_tv_id
    tvdb_id = clean_text(value.get("tvdbId"))
    if tvdb_id:
        stated[TVDB_IDENTIFIER_TYPE] = tvdb_id
    imdb_id = normalize_series_identifier(IMDB_IDENTIFIER_TYPE, value.get("imdbId"))
    if imdb_id:
        stated[IMDB_IDENTIFIER_TYPE] = imdb_id
    named = clean_text(value.get("identifier"))
    named_type = (
        clean_text(value.get("identifierType") or value.get("identifier_type"))
        or SERIES_IDENTIFIER_TYPE
    )
    if named and named_type not in stated:
        stated[named_type] = named
    provider_id = clean_text(value.get("providerId") or value.get("provider"))
    title = clean_text(value.get("title"))
    if not stated or not provider_id or not title:
        return None
    ordered_types = [kind for kind in SERIES_IDENTIFIER_ORDER if kind in stated] + [
        kind for kind in stated if kind not in SERIES_IDENTIFIER_ORDER
    ]
    identifiers = [
        {"identifier_type": kind, "identifier": stated[kind]} for kind in ordered_types
    ]
    identifier = identifiers[0]["identifier"]
    identifier_type = identifiers[0]["identifier_type"]
    seasons: list[dict[str, Any]] = []
    seen: set[int] = set()
    for entry in value.get("seasons") or []:
        if not isinstance(entry, dict):
            continue
        number = entry.get("seasonNumber")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        if not 0 <= number <= MAX_SEASON_NUMBER or number in seen:
            continue
        seen.add(number)
        seasons.append(
            {
                "season_number": number,
                "title": clean_text(entry.get("title")),
                "year": clean_text(entry.get("year")),
                "episode_count": (
                    entry["episodeCount"]
                    if isinstance(entry.get("episodeCount"), int)
                    and not isinstance(entry.get("episodeCount"), bool)
                    and entry["episodeCount"] >= 0
                    else None
                ),
            }
        )
    return {
        "provider_id": provider_id,
        "identifier": identifier,
        "identifier_type": identifier_type,
        "identifiers": identifiers,
        "title": title,
        "seasons": seasons,
    }

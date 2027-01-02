"""The filter builder: nested AND / OR / NOT rules over every library field.

The quick filters in the Library run in the browser over the rows it already
holds. Those rows carry what a tile needs, not the audio tracks, the purchase or
the notes, so a filter on *any* field cannot be answered there without sending
the whole database to the page first. It is answered here instead: the page
posts a tree of rules and gets back the ids of the films that match, which it
then combines with everything else it filters on.

A tree is made of two kinds of node::

    {"match": "all" | "any" | "none", "rules": [node, ...]}
    {"field": "format", "op": "any", "value": ["Blu-ray", "4K UHD"]}

Four rules shape it.

**A field is a set of values.** Every field is one small ``SELECT ... AS v`` for
one film, whether the film has one value (a year) or many (its subtitles), and a
condition asks whether one of those values fits. A missing value is an empty
set, so a condition is always true or false and never SQL's third answer: "not
Dutch subtitles" includes the film without any subtitles, and turning a group
into "none of these" returns exactly the films it returned nothing for.

**An unknown field matches nothing, for the whole tree.** A saved filter outlives
the field it names. Dropping that one condition would widen the filter and show
films that were never asked for -- under a "none of" even the entire library --
so the answer is empty and says which field is missing.

**Only what the viewer may see.** The match runs inside the same visibility
clause as the library page, and so do the choices a field offers. What is
personal (watched, tags, own score, lent out) is the viewer's own.

**Nothing from the request becomes SQL.** Field keys are looked up, operators
come from a table, and every value is a bound parameter.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace, field as dataclass_field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from flask import request
from psycopg.types.json import Jsonb

try:  # pragma: no cover - import shape depends on runtime layout
    from .next_common import NextApiError
    from .next_custom_fields import custom_field_definition_rows, field_applies_to
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_common import NextApiError
    from next_custom_fields import custom_field_definition_rows, field_applies_to


MAX_DEPTH = 8
MAX_CONDITIONS = 100
MAX_CHOICES = 200
MAX_TEXT = 200
MAX_DAYS = 36500
#: Choices offered per field. A free-text field that grew past this is searched
#: by typing; the page still accepts a saved value that is not on the list.
MAX_OPTIONS = 500

GROUP_MATCHES = ("all", "any", "none")
OPERATORS: dict[str, tuple[str, ...]] = {
    "text": ("contains", "not_contains", "is", "is_not", "starts", "set", "unset"),
    "choice": ("any", "none", "all", "set", "unset"),
    "number": ("is", "is_not", "gte", "lte", "between", "set", "unset"),
    "date": ("is", "gte", "lte", "between", "last_days", "set", "unset"),
    "boolean": ("is", "set", "unset"),
}


@dataclass(frozen=True)
class RuleField:
    key: str
    type: str
    group: str
    #: ``SELECT <value> AS v [, <label> AS l] ...`` for the film ``m``.
    sql: str
    params: tuple[Any, ...] = ()
    label_key: str = ""
    #: The owner's own words for a custom field; those have no translation.
    label: str = ""
    #: How the page turns a stored code into words ("genre", "language", ...).
    values: str = ""
    options: tuple[dict[str, str], ...] | None = None
    #: Offered only when there is something to tell apart.
    min_options: int = 1
    archived: bool = False
    #: The same question put to the container ``c`` itself instead of to a film.
    container_sql: str = ""
    #: A custom field of which one film can have several choices at once.
    many: bool = False


#: Choice fields of which a film has one value at most. "Has all of" could
#: never be true of two of them, so the page does not offer it.
_SINGLE = frozenset({
    "media_type", "original_language", "release_country", "carrier", "steelbook",
    "resolution", "purchase_place", "owner",
})


class UnknownRuleFields(Exception):
    def __init__(self, keys: list[str]):
        super().__init__(", ".join(keys))
        self.keys = keys


# --------------------------------------------------------------------- fields

def _items(column: str) -> str:
    """One row per element of a jsonb list; a row that is not a list has none."""
    return f"jsonb_array_elements(CASE WHEN jsonb_typeof({column})='array' THEN {column} ELSE '[]'::jsonb END) e"


def _list(column: str) -> str:
    return (
        "SELECT btrim(e) AS v FROM jsonb_array_elements_text("
        f"CASE WHEN jsonb_typeof({column})='array' THEN {column} ELSE '[]'::jsonb END) e"
    )


def _scalar(expression: str) -> str:
    return f"SELECT {expression} AS v"


def _digits(expression: str) -> str:
    """A number that lives in a text column, or nothing when it is not one."""
    text = f"replace(btrim({expression}), ',', '.')"
    return f"CASE WHEN {text} ~ '^[0-9]{{1,12}}([.][0-9]{{1,6}})?$' THEN {text}::numeric END"


_FORMAT_TEXT = "lower(COALESCE(NULLIF(m.format,''), NULLIF(m.edition_type,''), m.metadata->>'format', ''))"
_IS_4K = f"{_FORMAT_TEXT} ~ '4k|uhd|ultra hd'"
_FORMAT_WORDS = f"replace({_FORMAT_TEXT}, '_', ' ')"
_IS_BLURAY = f"{_FORMAT_TEXT} ~ 'blu|(^|[^a-z])bd([^a-z]|$)'"
#: The page's own reading of a format (`normalizedMovieFormatValue`). A set with
#: two discs answers to each of them, as the quick format filter already does.
_FORMAT = f"""
    SELECT unnest(CASE
        WHEN {_IS_4K} AND {_FORMAT_TEXT} ~ 'blu[[:space:]-]?ray|(^|[^a-z])bd([^a-z]|$)' AND {_FORMAT_TEXT} ~ '[+/&]'
            THEN ARRAY['4K UHD + Blu-ray', '4K UHD', 'Blu-ray']
        WHEN {_IS_4K} THEN ARRAY['4K UHD']
        WHEN {_IS_BLURAY} AND {_FORMAT_WORDS} ~ '(^|[^a-z0-9])3 ?-?d([^a-z0-9]|$)' THEN ARRAY['Blu-ray 3D', 'Blu-ray']
        WHEN {_IS_BLURAY} AND ({_FORMAT_TEXT} ~ '[+/&]' OR {_FORMAT_TEXT} ~ 'blu[ -]?ray_dvd')
             AND replace(replace({_FORMAT_WORDS}, 'hd dvd', ''), 'hd-dvd', '') ~ '(^|[^a-z0-9])dvd([^a-z0-9]|$)'
            THEN ARRAY['Blu-ray + DVD', 'Blu-ray', 'DVD']
        WHEN {_IS_BLURAY} THEN ARRAY['Blu-ray']
        WHEN {_FORMAT_WORDS} ~ 'hd dvd' THEN ARRAY['HD DVD']
        WHEN {_FORMAT_TEXT} ~ 'laser' THEN ARRAY['LaserDisc']
        WHEN {_FORMAT_TEXT} ~ 'vcd' THEN ARRAY['VCD/SVCD']
        WHEN {_FORMAT_TEXT} ~ 'dvd' THEN ARRAY['DVD']
        WHEN {_FORMAT_WORDS} ~ '(^|[^a-z0-9])beta ?max([^a-z0-9]|$)' THEN ARRAY['Betamax']
        WHEN {_FORMAT_WORDS} ~ '(^|[^a-z0-9])vhs([^a-z0-9]|$)' THEN ARRAY['VHS']
        WHEN {_FORMAT_WORDS} ~ '(^|[^a-z0-9])umd([^a-z0-9]|$)' THEN ARRAY['UMD']
        ELSE ARRAY[btrim(COALESCE(NULLIF(m.format,''), NULLIF(m.edition_type,''), m.metadata->>'format'))]
    END) AS v
"""

#: Containers this film is in, also the shelf its box set was filed into.
_FILM_CONTAINERS = """
    SELECT c.* FROM containers c
    WHERE c.deleted_at IS NULL AND c.id IN (
        SELECT cm.container_id FROM container_movies cm WHERE cm.movie_id = m.id
        UNION SELECT ci.collection_id FROM collection_items ci WHERE ci.item_type = 'movie' AND ci.item_id = m.id
        UNION SELECT ci.collection_id FROM collection_items ci
              JOIN container_movies cm ON cm.container_id = ci.item_id
              WHERE ci.item_type <> 'movie' AND cm.movie_id = m.id)
"""

#: A place counts for everything stored below it: "Living room" finds the film
#: on shelf 3 of the cabinet that stands there. A film with only the old free
#: text answers to that text.
_LOCATION = """
    WITH RECURSIVE up AS (
        SELECT l.id, l.parent_id FROM locations l WHERE l.id = m.location_id
        UNION SELECT l.id, l.parent_id FROM locations l JOIN up ON l.id = up.parent_id
    )
    SELECT up.id::text AS v FROM up
    UNION ALL SELECT btrim(m.location) WHERE m.location_id IS NULL AND btrim(COALESCE(m.location, '')) <> ''
"""

_ACTING = "lower(mc.credit_type) IN ('cast', 'actor')"
_ARTWORK = """
    SELECT (COALESCE(m.metadata->>'{kind}_url', '') <> '' OR EXISTS (
        SELECT 1 FROM entity_media em JOIN media_assets ma ON ma.id = em.media_id
        WHERE em.entity_type = 'movie' AND em.entity_id = m.id AND em.deleted_at IS NULL
          AND em.hidden_at IS NULL AND ma.kind = '{kind}')) AS v
"""


def _builtin_fields(user_id: Any) -> list[RuleField]:
    F = RuleField
    fields = [
        # Film
        F("title", "text", "film", "SELECT t AS v FROM unnest(ARRAY[m.title, m.original_title, m.release_title]) t", label_key="collection.titleColumn"),
        F("year", "number", "film", _scalar("substring(m.year from '[0-9]{4}')::int"), label_key="collection.yearColumn"),
        F("media_type", "choice", "film", _scalar("m.media_type"), label_key="collection.filterType", values="mediaType", min_options=2),
        F("genre", "choice", "film", "SELECT g.genre_key AS v FROM movie_genres g WHERE g.movie_id = m.id", label_key="movieDetail.genre", values="genre"),
        F("series", "text", "film", "SELECT s.title AS v FROM series s WHERE s.id = m.series_id AND s.deleted_at IS NULL", label_key="movieDetail.series"),
        F("director", "text", "film", """
            SELECT p.name AS v FROM movie_credits mc JOIN people p ON p.id = mc.person_id
            WHERE mc.movie_id = m.id AND lower(btrim(mc.job)) = 'director'
            UNION ALL SELECT m.metadata->>'director'""", label_key="movieDetail.director"),
        F("actor", "text", "film", f"""
            SELECT p.name AS v FROM movie_credits mc JOIN people p ON p.id = mc.person_id
            WHERE mc.movie_id = m.id AND {_ACTING}
            UNION ALL SELECT m.metadata->>'actor'""", label_key="castEdit.job.actor"),
        F("person", "text", "film", """
            SELECT p.name AS v FROM movie_credits mc JOIN people p ON p.id = mc.person_id WHERE mc.movie_id = m.id
            UNION ALL SELECT m.metadata->>k FROM unnest(ARRAY['actor', 'director', 'producer', 'writer']) k""",
          label_key="collection.crewFilter"),
        F("studio", "text", "film", _scalar("m.metadata->>'studios'"), label_key="movieDetail.studio"),
        F("origin_country", "choice", "film", "SELECT upper(o.country_code) AS v FROM movie_origin_countries o WHERE o.movie_id = m.id", label_key="movieDetail.originCountry", values="region"),
        F("original_language", "choice", "film", _scalar("m.original_language"), label_key="movieDetail.originalLanguage", values="language"),
        F("runtime", "number", "film", _scalar("m.runtime_minutes"), label_key="movieDetail.runtime"),
        F("score", "number", "film", _scalar(f"NULLIF({_digits('COALESCE(m.rating, m.metadata->>' + chr(39) + 'rating' + chr(39) + ')')}, 0)"), label_key="collection.scoreFilter"),
        F("votes", "number", "film", _scalar("m.rating_votes"), label_key="rules.fieldVotes"),
        F("content_rating", "choice", "film", """
            SELECT DISTINCT r.key || ' ' || r.value AS v FROM jsonb_each_text(
                CASE WHEN jsonb_typeof(ts.content_ratings)='object' THEN ts.content_ratings ELSE '{}'::jsonb END) r
            WHERE btrim(r.value) <> ''""", label_key="movieDetail.contentRating"),
        F("overview", "text", "film", _scalar("m.overview"), label_key="movieDetail.overview"),
        # This edition
        F("format", "choice", "release", _FORMAT, label_key="movieDetail.format", values="format"),
        F("edition", "text", "release", _scalar("m.edition"), label_key="movieDetail.edition"),
        F("barcode", "text", "release", _scalar("m.barcode"), label_key="movieDetail.barcode"),
        F("release_date", "date", "release", _scalar("m.release_date"), label_key="movieDetail.releaseDate"),
        F("release_country", "choice", "release", _scalar("NULLIF(btrim(m.country), '')"), label_key="movieDetail.releaseCountry", values="region"),
        F("distributor", "text", "release", _scalar("m.metadata->>'distributor'"), label_key="movieDetail.distributor"),
        F("disc_count", "number", "release", _scalar("m.disc_count"), label_key="movieDetail.discCount"),
        F("region", "choice", "release", _list("ts.regions"), label_key="movieDetail.regions", values="discRegion"),
        F("carrier", "choice", "release", _scalar("ts.carrier_type"), label_key="movieDetail.carrierType", values="carrier"),
        F("steelbook", "choice", "release", _scalar("ts.steelbook_format"), label_key="movieDetail.steelbookFormat", values="steelbook"),
        F("outer_packaging", "choice", "release", _list("ts.outer_packaging"), label_key="movieDetail.outerPackaging", values="outerPackaging"),
        F("finish", "choice", "release", _list("ts.finishes"), label_key="movieDetail.finishes", values="finish"),
        # Picture and sound
        F("resolution", "choice", "av", _scalar("ts.video_resolution"), label_key="movieDetail.videoResolution"),
        F("hdr", "choice", "av", _list("ts.hdr"), label_key="movieDetail.hdr", values="hdr"),
        F("video_codec", "choice", "av", _list("ts.video_codecs"), label_key="movieDetail.videoCodecs", values="videoCodec"),
        F("screen_ratio", "choice", "av", _list("ts.screen_ratios"), label_key="movieDetail.screenRatio"),
        F("audio_language", "choice", "av", f"SELECT lower(e->>'languageCode') AS v FROM {_items('ts.audio_tracks')}", label_key="rules.fieldAudioLanguage", values="language"),
        F("audio_codec", "choice", "av", f"SELECT e->>'codec' AS v FROM {_items('ts.audio_tracks')}", label_key="movieDetail.audioTrackCodec", values="audioCodec"),
        F("audio_channels", "choice", "av", f"SELECT e->>'channels' AS v FROM {_items('ts.audio_tracks')}", label_key="rules.fieldAudioChannels"),
        F("audio_immersive", "choice", "av", f"SELECT e->>'immersiveFormat' AS v FROM {_items('ts.audio_tracks')}", label_key="rules.fieldAudioImmersive", values="immersive"),
        F("subtitle_language", "choice", "av", f"SELECT lower(e->>'languageCode') AS v FROM {_items('ts.subtitles')}", label_key="movieDetail.subtitleLanguage", values="language"),
        F("subtitle_type", "choice", "av", f"SELECT e->>'subtitleType' AS v FROM {_items('ts.subtitles')}", label_key="rules.fieldSubtitleType", values="subtitleType"),
        # In the collection
        F("added", "date", "collection", _scalar("m.created_at::date"), label_key="lists.added"),
        F("purchase_date", "date", "collection", _scalar("m.purchase_date"), label_key="purchase.date"),
        F("purchase_price", "number", "collection", _scalar("m.purchase_price"), label_key="purchase.price"),
        F("purchase_place", "choice", "collection", "SELECT p.id::text AS v, p.name AS l FROM purchase_places p WHERE p.id = m.purchase_place_id", label_key="purchase.place"),
        F("estimated_value", "number", "collection", _scalar("m.estimated_value"), label_key="movieDetail.estimatedValue"),
        F("location", "choice", "collection", _LOCATION, label_key="movieDetail.location"),
        F("container", "text", "collection", f"SELECT c.title AS v FROM ({_FILM_CONTAINERS}) c", label_key="rules.fieldContainer", container_sql="SELECT c.title AS v"),
        F("container_type", "choice", "collection", f"SELECT c.container_type AS v FROM ({_FILM_CONTAINERS}) c", label_key="collection.containerType", values="containerType", container_sql="SELECT c.container_type AS v"),
        F("owner", "choice", "collection", "SELECT u.id::text AS v, COALESCE(NULLIF(u.display_name, ''), u.username) AS l FROM users u WHERE u.id = m.owner_id", label_key="lists.loanRequestOwnerLabel", min_options=2),
        F("group", "choice", "collection", "SELECT g.id::text AS v, g.name AS l FROM media_group_movies gm JOIN media_groups g ON g.id = gm.group_id WHERE gm.movie_id = m.id", label_key="bulk.groupTarget"),
        F("digital", "choice", "collection", """
            SELECT ds.id::text AS v, ds.name AS l FROM digital_media_disc_links dl
            JOIN digital_media_items di ON di.id = dl.item_id
            JOIN digital_media_sources ds ON ds.id = di.source_id WHERE dl.movie_id = m.id""", label_key="collection.digitalFilter"),
        F("notes", "text", "collection", _scalar("m.notes"), label_key="movieDetail.fieldNotes"),
        F("has_poster", "boolean", "collection", _ARTWORK.replace("{kind}", "poster"), label_key="collection.posterColumn"),
        F("has_backdrop", "boolean", "collection", _ARTWORK.replace("{kind}", "backdrop"), label_key="locations.backdropField"),
    ]
    if user_id:
        me = (user_id,)
        fields += [
            F("watched", "boolean", "personal", "SELECT EXISTS (SELECT 1 FROM watch_history w WHERE w.movie_id = m.id AND w.user_id = %s) AS v", me, label_key="lists.watched"),
            F("last_watched", "date", "personal", "SELECT max(w.watched_at)::date AS v FROM watch_history w WHERE w.movie_id = m.id AND w.user_id = %s", me, label_key="lists.lastWatched"),
            F("watch_count", "number", "personal", "SELECT count(*) AS v FROM watch_history w WHERE w.movie_id = m.id AND w.user_id = %s", me, label_key="rules.fieldWatchCount"),
            F("watchlist", "boolean", "personal", "SELECT EXISTS (SELECT 1 FROM watchlist_items w WHERE w.movie_id = m.id AND w.user_id = %s) AS v", me, label_key="lists.watchlist"),
            F("my_rating", "number", "personal", "SELECT r.score AS v FROM movie_user_ratings r WHERE r.movie_id = m.id AND r.user_id = %s", me, label_key="lists.myRating"),
            F("tag", "choice", "personal", "SELECT t.id::text AS v, t.name AS l FROM movie_tags mt JOIN tags t ON t.id = mt.tag_id WHERE mt.movie_id = m.id AND mt.user_id = %s", me, label_key="lists.tags"),
            F("on_loan", "boolean", "personal", "SELECT EXISTS (SELECT 1 FROM loans l WHERE l.movie_id = m.id AND l.user_id = %s AND l.returned_at IS NULL) AS v", me, label_key="collection.personalOnLoan"),
        ]
    return fields


#: Which column of a custom value a field type is read from. A type that is not
#: here is still a field: it can be asked for "filled in" or not, as text.
_CUSTOM_TYPES = {
    "text": ("text", "value_text"),
    "number": ("number", "value_number"),
    "date": ("date", "value_date"),
    "boolean": ("boolean", "value_boolean"),
    "select": ("choice", "value_text"),
    "currency": ("number", "value_number"),
    # One row per chosen key, so "is" and "is not" ask about each choice, the
    # way a tag does.
    "multiselect": ("choice", "unnest(string_to_array(v.value_text, ' '))"),
}


def _custom_fields(definitions: list[dict[str, Any]], *, container_visibility: tuple[str, list[Any]]) -> list[RuleField]:
    fields: list[RuleField] = []
    for row in definitions:
        rule_type, column = _CUSTOM_TYPES.get(
            str(row["field_type"]),
            ("text", "COALESCE(v.value_text, v.value_number::text, v.value_date::text, v.value_boolean::text)"),
        )
        value = column if "(" in column else f"v.{column}"
        options = None
        if rule_type == "choice":
            options = tuple(
                {"value": str(option.get("key")), "label": str(option.get("label") or option.get("key"))}
                for option in (row.get("options") or [])
            )
        common = {
            "label": str(row["name"] or row["key"]),
            "options": options,
            "archived": bool(row.get("archived_at")),
            "many": str(row["field_type"]) == "multiselect",
        }
        if field_applies_to(row, "movie"):
            fields.append(RuleField(
                f"custom:{row['key']}", rule_type, "custom",
                f"SELECT {value} AS v FROM movie_custom_field_values v WHERE v.movie_id = m.id AND v.field_id = %s",
                (row["id"],), **common,
            ))
        if field_applies_to(row, "container"):
            where, params = container_visibility
            fields.append(RuleField(
                f"container:{row['key']}", rule_type, "containerCustom",
                f"SELECT {value} AS v FROM container_custom_field_values v JOIN ({_FILM_CONTAINERS}) c ON c.id = v.container_id "
                f"WHERE v.field_id = %s AND {where}",
                (row["id"], *params), **common,
                container_sql=f"SELECT {value} AS v FROM container_custom_field_values v WHERE v.container_id = c.id AND v.field_id = %s",
            ))
    return fields


def rule_fields(conn, user_id: Any, *, container_visibility: tuple[str, list[Any]] = ("TRUE", [])) -> dict[str, RuleField]:
    fields = _builtin_fields(user_id) + _custom_fields(
        custom_field_definition_rows(conn), container_visibility=container_visibility
    )
    return {item.key: item for item in fields}


# ------------------------------------------------------------------ conditions

def _bad(message: str) -> NextApiError:
    return NextApiError(message, 400, "invalid_rules")


def _text(value: Any) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise _bad("a condition needs a text value")
    text = str(value).strip()
    if not text or len(text) > MAX_TEXT:
        raise _bad(f"a text value must be 1 to {MAX_TEXT} characters")
    return text


def _number(value: Any) -> Decimal:
    try:
        number = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        raise _bad("a condition needs a number") from None
    if isinstance(value, bool) or not number.is_finite() or abs(number) > Decimal(10) ** 15:
        raise _bad("a condition needs a number")
    return number


def _date(value: Any) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise _bad("a condition needs a date as YYYY-MM-DD") from None


def _pair(value: Any, parse: Callable[[Any], Any]) -> list[Any]:
    if not isinstance(value, list) or len(value) != 2:
        raise _bad("between needs two values")
    # Typed the wrong way round is still a clear question.
    return sorted(parse(item) for item in value)


def _condition(field: RuleField, op: str, value: Any) -> tuple[str, list[Any]]:
    def exists(test: str, *params: Any, negate: bool = False) -> tuple[str, list[Any]]:
        sql = f"{'NOT ' if negate else ''}EXISTS (SELECT 1 FROM ({field.sql}) x WHERE {test})"
        return sql, [*field.params, *params]

    if op not in OPERATORS[field.type]:
        raise _bad(f"{field.key}: operator {op!r} does not fit this field")
    filled = "x.v IS NOT NULL" + (" AND btrim(x.v) <> ''" if field.type in ("text", "choice") else "")
    if op in ("set", "unset"):
        return exists(filled, negate=op == "unset")
    if field.type == "boolean":
        if not isinstance(value, bool):
            raise _bad(f"{field.key}: value must be true or false")
        return exists("x.v = %s", value)
    if field.type == "choice":
        raw = value if isinstance(value, list) else [value]
        if len(raw) > MAX_CHOICES:
            raise _bad(f"at most {MAX_CHOICES} choices in one condition")
        chosen = list(dict.fromkeys(_text(item) for item in raw))
        if not chosen:
            raise _bad(f"{field.key}: choose at least one value")
        if op == "all":
            parts = [exists("x.v = %s", item) for item in chosen]
            return "(" + " AND ".join(sql for sql, _ in parts) + ")", [param for _, params in parts for param in params]
        return exists("x.v = ANY(%s::text[])", chosen, negate=op == "none")
    if field.type == "text":
        text = _text(value)
        if op in ("contains", "not_contains"):
            return exists("strpos(lower(x.v), lower(%s)) > 0", text, negate=op == "not_contains")
        if op == "starts":
            return exists("starts_with(lower(btrim(x.v)), lower(%s))", text)
        return exists("lower(btrim(x.v)) = lower(%s)", text, negate=op == "is_not")
    if op == "last_days":
        days = _number(value)
        if days != days.to_integral_value() or not 0 <= days <= MAX_DAYS:
            raise _bad("a number of days must be a whole number")
        return exists("x.v BETWEEN current_date - %s::int AND current_date", int(days))
    parse = _number if field.type == "number" else _date
    if op == "between":
        return exists("x.v BETWEEN %s AND %s", *_pair(value, parse))
    comparison = {"is": "=", "is_not": "=", "gte": ">=", "lte": "<="}[op]
    return exists(f"x.v {comparison} %s", parse(value), negate=op == "is_not")


def compile_rules(rules: Any, fields: dict[str, RuleField]) -> tuple[str, list[Any]]:
    """The WHERE clause for a tree, over ``movies m`` and its specs ``ts``.

    Raises ``UnknownRuleFields`` when the tree names a field that is not there;
    a malformed tree is a 400.
    """
    unknown: list[str] = []
    count = 0

    def walk(node: Any, depth: int) -> tuple[str, list[Any]] | None:
        nonlocal count
        if not isinstance(node, dict):
            raise _bad("a rule must be an object")
        if depth > MAX_DEPTH:
            raise _bad(f"groups can be nested {MAX_DEPTH} deep")
        if "rules" in node:
            match = node.get("match")
            if match not in GROUP_MATCHES or not isinstance(node["rules"], list):
                raise _bad("a group needs match (all, any or none) and a list of rules")
            parts = [part for part in (walk(child, depth + 1) for child in node["rules"]) if part]
            if not parts:
                # A group nobody has filled in yet asks nothing, so it does not
                # count -- as an empty OR it would refuse every film.
                return None
            joined = (" AND " if match == "all" else " OR ").join(sql for sql, _ in parts)
            return f"{'NOT ' if match == 'none' else ''}({joined})", [param for _, params in parts for param in params]
        count += 1
        if count > MAX_CONDITIONS:
            raise _bad(f"at most {MAX_CONDITIONS} conditions")
        key = str(node.get("field") or "")
        field = fields.get(key)
        if field is None:
            unknown.append(key[:80])
            return "FALSE", []
        return _condition(field, str(node.get("op") or ""), node.get("value"))

    if not isinstance(rules, dict) or "rules" not in rules:
        raise _bad("rules must be a group")
    compiled = walk(rules, 1)
    if unknown:
        raise UnknownRuleFields(list(dict.fromkeys(unknown)))
    if compiled is None:
        raise _bad("the filter has no conditions")
    return compiled


_FROM = "movies m LEFT JOIN movie_technical_specs ts ON ts.movie_id = m.id"


def matching_movie_ids(conn, rules: Any, fields: dict[str, RuleField], *, visibility: tuple[str, list[Any]]) -> list[str]:
    where, params = compile_rules(rules, fields)
    with conn.cursor() as cur:
        # A tree over many fields is many small lookups. Its estimated cost makes
        # PostgreSQL compile the query first, which took 4 s for a 0.1 s answer.
        cur.execute("SET LOCAL jit = off")
        cur.execute(
            f"SELECT m.id FROM {_FROM} WHERE {visibility[0]} AND m.deleted_at IS NULL AND {where}",
            [*visibility[1], *params],
        )
        return [str(row["id"]) for row in cur.fetchall()]


def asks_about_containers(rules: Any, fields: dict[str, RuleField]) -> bool:
    """Whether a tree is about box sets, vaults and collections themselves.

    It is when it names a custom field of theirs and nothing that only a film
    has. Such a question has containers for an answer, an empty one included,
    and "has no value" is then about the container and not about every film that
    is in none.
    """
    keys: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict) and isinstance(node.get("rules"), list):
            for child in node["rules"]:
                walk(child)
        elif isinstance(node, dict):
            keys.append(str(node.get("field") or ""))

    walk(rules)
    return any(key.startswith("container:") for key in keys) and all(
        key in fields and fields[key].container_sql for key in keys
    )


def matching_containers(
    conn, rules: Any, fields: dict[str, RuleField], *,
    visibility: tuple[str, list[Any]], container_visibility: tuple[str, list[Any]],
) -> tuple[list[str], list[str]]:
    """The containers a tree matches, and the films in them."""
    own = {
        key: replace(item, sql=item.container_sql, params=item.params[:1])
        for key, item in fields.items() if item.container_sql
    }
    where, params = compile_rules(rules, own)
    seen, seen_params = container_visibility
    with conn.cursor() as cur:
        cur.execute("SET LOCAL jit = off")
        cur.execute(
            f"SELECT c.id FROM containers c WHERE c.deleted_at IS NULL AND {seen} AND {where}",
            [*seen_params, *params],
        )
        containers = [str(row["id"]) for row in cur.fetchall()]
        cur.execute(
            f"SELECT m.id FROM {_FROM} WHERE {visibility[0]} AND m.deleted_at IS NULL "
            f"AND EXISTS (SELECT 1 FROM ({_FILM_CONTAINERS}) c WHERE c.id = ANY(%s::uuid[]))",
            [*visibility[1], containers],
        )
        return containers, [str(row["id"]) for row in cur.fetchall()]


# --------------------------------------------------------------------- choices

def _location_labels(conn) -> dict[str, str]:
    """Every place by its full path: "A3" alone exists in each cabinet."""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH RECURSIVE tree AS (
                SELECT id, name, ARRAY[id] AS seen, name AS path FROM locations WHERE parent_id IS NULL
                UNION ALL
                SELECT l.id, l.name, t.seen || l.id, t.path || ' / ' || l.name
                FROM locations l JOIN tree t ON l.parent_id = t.id WHERE NOT l.id = ANY(t.seen)
            )
            SELECT id::text AS id, path FROM tree
            """
        )
        return {row["id"]: row["path"] for row in cur.fetchall()}


def field_payload(conn, fields: dict[str, RuleField], *, visibility: tuple[str, list[Any]]) -> list[dict[str, Any]]:
    """What the page needs to draw the builder, choices included.

    A choice field lists what occurs in the films the viewer may see, so every
    choice finds something. One with nothing to choose is marked hidden and an
    archived one archived: neither is offered for a new condition, but a saved
    filter that names it still has to be drawn with its name.
    """
    payload: list[dict[str, Any]] = []
    for item in fields.values():
        entry: dict[str, Any] = {
            "key": item.key, "type": item.type, "group": item.group,
            "labelKey": item.label_key, "label": item.label, "values": item.values,
            "archived": item.archived,
            "multi": item.many or (item.key not in _SINGLE and item.group != "custom"),
        }
        if item.type == "choice":
            options = list(item.options) if item.options is not None else None
            if options is None:
                has_label = " AS l" in item.sql
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT DISTINCT x.v AS v, {'x.l' if has_label else 'NULL::text'} AS l
                        FROM {_FROM} CROSS JOIN LATERAL ({item.sql}) x
                        WHERE {visibility[0]} AND m.deleted_at IS NULL AND btrim(x.v) <> ''
                        ORDER BY 2, 1 LIMIT {MAX_OPTIONS}
                        """,
                        [*item.params, *visibility[1]],
                    )
                    options = [
                        {"value": row["v"], **({"label": row["l"]} if row["l"] else {})} for row in cur.fetchall()
                    ]
                if item.key == "location":
                    labels = _location_labels(conn)
                    options = [{"value": o["value"], "label": labels.get(o["value"], o["value"])} for o in options]
            if len(options) < item.min_options:
                entry["hidden"] = True
            entry["options"] = options
        payload.append(entry)
    return payload


# --------------------------------------------------------------- saved filters

SMART_FILTERS_KEY = "library_smart_filters"
MAX_SMART_FILTERS = 100
MAX_SMART_FILTER_BYTES = 64 * 1024
_FILTER_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def list_smart_filters(conn, user_id: Any, *, lock: bool = False) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        if lock:
            cur.execute(
                "INSERT INTO user_preferences (user_id, key, value) VALUES (%s, %s, '[]'::jsonb) ON CONFLICT DO NOTHING",
                (user_id, SMART_FILTERS_KEY),
            )
        cur.execute(
            f"SELECT value FROM user_preferences WHERE user_id=%s AND key=%s{' FOR UPDATE' if lock else ''}",
            (user_id, SMART_FILTERS_KEY),
        )
        row = cur.fetchone()
    return row["value"] if row and isinstance(row["value"], list) else []


def _store_smart_filters(conn, user_id: Any, filters: list[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE user_preferences SET value=%s, updated_at=now() WHERE user_id=%s AND key=%s",
            (Jsonb(filters), user_id, SMART_FILTERS_KEY),
        )


def clean_smart_filter(filter_id: str, body: Any) -> dict[str, Any]:
    """Shape and size only. What a clause means is decided when it is used, so a
    filter from a newer page, or naming a field that is gone, survives intact."""
    if not _FILTER_ID.match(str(filter_id or "")):
        raise NextApiError("invalid filter id", 400)
    if not isinstance(body, dict) or not isinstance(body.get("filters"), dict):
        raise NextApiError("a smart filter needs a name and filters", 400)
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:120]
    if not name:
        raise NextApiError("a smart filter needs a name", 400)
    if len(json.dumps(body["filters"])) > MAX_SMART_FILTER_BYTES:
        raise NextApiError("this filter is too large to save", 400)
    return {"id": filter_id, "name": name, "filters": body["filters"]}


def save_smart_filter(conn, user_id: Any, item: dict[str, Any], *, only_new: bool = False) -> list[dict[str, Any]]:
    """Add one filter, or replace the one with its id in place."""
    with conn.transaction():
        filters = list_smart_filters(conn, user_id, lock=True)
        index = next((i for i, entry in enumerate(filters) if entry.get("id") == item["id"]), None)
        if index is not None:
            if only_new:
                return filters
            filters[index] = item
        elif len(filters) >= MAX_SMART_FILTERS:
            raise NextApiError(f"at most {MAX_SMART_FILTERS} smart filters", 409, "too_many_smart_filters")
        else:
            filters.append(item)
        _store_smart_filters(conn, user_id, filters)
    return filters


def delete_smart_filter(conn, user_id: Any, filter_id: str) -> list[dict[str, Any]]:
    with conn.transaction():
        filters = [entry for entry in list_smart_filters(conn, user_id, lock=True) if entry.get("id") != filter_id]
        _store_smart_filters(conn, user_id, filters)
    return filters


# ---------------------------------------------------------------------- routes

VIEW_PERMISSIONS = ("collection.view", "collection.view_own", "collection.view_group", "collection.view_all")


def register_library_rules_routes(flask_app, *, connect, api) -> None:
    def context(conn) -> tuple[dict[str, RuleField], tuple[str, list[Any]], tuple[str, list[Any]]]:
        actor = api.require_any_next_permission(conn, VIEW_PERMISSIONS)
        visibility = api.visible_movie_where_sql(conn, actor, "m")
        container_visibility = api.container_value_visibility(conn, actor)
        fields = rule_fields(conn, actor.get("id"), container_visibility=container_visibility)
        return fields, visibility, container_visibility

    def account(conn) -> UUID | str | None:
        # Without accounts there is nobody to keep a list for; the page then
        # keeps it in the browser, as it always did.
        return api.require_next_authenticated_user(conn).get("id")

    def json_body() -> dict[str, Any]:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise NextApiError("Request body must be an object", 400)
        return body

    @flask_app.get("/api/next/collection/rules/fields")
    def library_rule_fields():
        with connect() as conn:
            fields, visibility, _ = context(conn)
            return api.response({
                "status": "ok",
                "fields": field_payload(conn, fields, visibility=visibility),
                "operators": OPERATORS,
                "limits": {"depth": MAX_DEPTH, "conditions": MAX_CONDITIONS},
            })

    @flask_app.post("/api/next/collection/rules/match")
    def library_rule_match():
        rules = json_body().get("rules")
        with connect() as conn:
            fields, visibility, container_visibility = context(conn)
            containers = None
            try:
                if asks_about_containers(rules, fields):
                    containers, ids = matching_containers(
                        conn, rules, fields, visibility=visibility, container_visibility=container_visibility
                    )
                else:
                    ids = matching_movie_ids(conn, rules, fields, visibility=visibility)
            except UnknownRuleFields as error:
                return api.response({"status": "ok", "movieIds": [], "count": 0, "unknownFields": error.keys})
            return api.response({
                "status": "ok", "movieIds": ids, "count": len(ids), "unknownFields": [],
                # Present only when the containers themselves are the answer.
                **({} if containers is None else {"containerIds": containers}),
            })

    @flask_app.get("/api/next/collection/smart-filters")
    def smart_filters_list():
        with connect() as conn:
            user_id = account(conn)
            return api.response({
                "status": "ok", "stored": bool(user_id),
                "filters": list_smart_filters(conn, user_id) if user_id else [],
            })

    @flask_app.put("/api/next/collection/smart-filters/<filter_id>")
    def smart_filter_save(filter_id: str):
        body = json_body()
        item = clean_smart_filter(filter_id, body)
        with connect() as conn:
            user_id = account(conn)
            if not user_id:
                return api.response({"status": "ok", "stored": False, "filters": []})
            filters = save_smart_filter(conn, user_id, item, only_new=body.get("onlyNew") is True)
            return api.response({"status": "ok", "stored": True, "filters": filters})

    @flask_app.delete("/api/next/collection/smart-filters/<filter_id>")
    def smart_filter_delete(filter_id: str):
        with connect() as conn:
            user_id = account(conn)
            filters = delete_smart_filter(conn, user_id, filter_id) if user_id else []
            return api.response({"status": "ok", "stored": bool(user_id), "filters": filters})

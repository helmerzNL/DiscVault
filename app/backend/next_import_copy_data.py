"""What an import file says about the owner's copy, written beside the film.

`upsert_import_movie` writes what a disc *is*. A collection app's own backup
also says what the owner did with it: what was paid and where, a note, the
tags, when it was watched, a score, the disc's technical details, and the
fields the owner defined. Read as a table all of that was dropped; this
module is where it lands.

Four rules shape it (App-Guidance `collection-import-normalization.md`
section 16):

**It fills, it never overwrites.** The same rule the film's columns follow.
A purchase price, a note, a specification or a score already on the film
stays; only an empty one is taken from the file. Tags and watch dates are
sets, so a file adds the ones that are missing.

**It never ends the run.** A value the database refuses is counted and the
row goes on, as `fill_movie_custom_values` does.

**A wish is a wish.** A row the file marks as wanted goes on the wishlist of
the person importing. It never becomes a film on the shelf.

**The owner's fields arrive with their definition.** A file that defines
fields of its own gets them as custom fields, matched by name to one that
exists and created otherwise -- by somebody who may define fields, never by
an importer who may not.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from psycopg.types.json import Jsonb

try:  # pragma: no cover - import shape depends on runtime layout
    from .next_common import json_ready, table_exists
    from . import next_cast_edits
    from .next_custom_fields import (
        CHOICE_TYPES,
        MAX_SELECT_OPTIONS,
        NAME_LIMIT,
        custom_field_definition_rows,
        normalize_field_key,
        normalize_options,
    )
    from .next_metadata import normalize_audio_tracks, normalize_subtitles
    from .next_packaging import derive_legacy_packaging, normalize_carrier, normalize_outer_packaging
    from .next_purchases import MAX_PLACE_NAME, MAX_PRICE, clean_place_name, use_place
except ImportError:  # pragma: no cover - supports python next_worker.py
    from next_common import json_ready, table_exists
    import next_cast_edits
    from next_custom_fields import (
        CHOICE_TYPES,
        MAX_SELECT_OPTIONS,
        NAME_LIMIT,
        custom_field_definition_rows,
        normalize_field_key,
        normalize_options,
    )
    from next_metadata import normalize_audio_tracks, normalize_subtitles
    from next_packaging import derive_legacy_packaging, normalize_carrier, normalize_outer_packaging
    from next_purchases import MAX_PLACE_NAME, MAX_PRICE, clean_place_name, use_place


def clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _api():
    """The API module, for its sync emitters. Imported late: it builds the app."""
    try:
        from . import next_app as api
    except ImportError:  # pragma: no cover - supports python next_worker.py
        import next_app as api
    return api


#: Who may add a custom field definition through an import. Defining a field
#: changes the edit form of every user, so it follows the permission the
#: settings page asks for (`collection.edit_all`), which these roles carry.
FIELD_DEFINING_ROLES = frozenset({"owner", "admin"})
REGION_VALUES = frozenset({"A", "B", "C", "1", "2", "3", "4", "5", "6", "7", "8", "FREE"})
HDR_VALUES = frozenset({"hdr", "hdr10", "hdr10_plus", "hlg", "dolby_vision"})
RATIO_RE = re.compile(r"^[0-9]{1,2}(?:\.[0-9]{1,3})?:[0-9]{1,2}(?:\.[0-9]{1,3})?$")
TEXT_LIMITS = {"notes": 10000, "location": 200}


def import_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(clean_text(value)[:10])
    except ValueError:
        return None


def import_price(value: Any) -> Decimal | None:
    try:
        price = Decimal(clean_text(value))
    except (InvalidOperation, ValueError):
        return None
    if not price.is_finite() or price < 0 or price > MAX_PRICE:
        return None
    return price.quantize(Decimal("0.01"))


def _option_label_key(value: Any) -> str:
    return " ".join(clean_text(value).casefold().split())


def import_option_entries(labels: list[str], taken: set[str] | None = None) -> list[dict[str, str]]:
    """Choices for a select field from the labels a file uses.

    An option's key must start with a letter and fit the key shape, which a
    label such as `1080p` or `720x576i` does not. The key is then derived with
    a letter in front; the label stays what the owner wrote.
    """
    taken = set(taken or ())
    entries: list[dict[str, str]] = []
    for label in labels:
        base = re.sub(r"[^a-z0-9]+", "_", label.casefold()).strip("_")
        if not base or not base[0].isalpha():
            base = f"o_{base}".strip("_")
        base = base[:44]
        key, counter = base, 2
        while key in taken:
            key, counter = f"{base}_{counter}", counter + 1
        taken.add(key)
        entries.append({"key": key, "label": label[:NAME_LIMIT]})
    return entries


def ensure_import_custom_fields(
    conn, definitions: Any, actor: dict[str, Any] | None
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Match the file's own fields to custom fields, creating the missing ones.

    Returns `(mapping, counts)`. `mapping` is keyed by the key the file's
    reader gave a field and holds the key it has here plus, for a choice
    field, the option key of every label. A field that cannot be matched or
    created is left out of the mapping; its values are then reported by
    `fill_movie_custom_values` as naming no field.
    """
    counts = {"created": 0, "matched": 0, "notAllowed": 0, "optionsAdded": 0}
    mapping: dict[str, dict[str, Any]] = {}
    if not isinstance(definitions, list) or not definitions:
        return mapping, counts
    if not table_exists(conn, "custom_field_definitions"):
        return mapping, counts
    may_define = actor is None or clean_text((actor or {}).get("role")) in FIELD_DEFINING_ROLES
    existing = custom_field_definition_rows(conn)
    by_name = {_option_label_key(row.get("name")): row for row in existing}
    by_key = {clean_text(row.get("key")): row for row in existing}
    emit = None
    for raw in definitions:
        if not isinstance(raw, dict):
            continue
        file_key = clean_text(raw.get("key"))
        name = clean_text(raw.get("name"))[:NAME_LIMIT]
        field_type = clean_text(raw.get("fieldType")) or "text"
        labels = [clean_text(label) for label in raw.get("options") or [] if clean_text(label)]
        if not file_key or not name:
            continue
        row = by_name.get(_option_label_key(name))
        if row is None and file_key in by_key and _option_label_key(by_key[file_key].get("name")) == _option_label_key(name):
            row = by_key[file_key]
        if row is not None:
            counts["matched"] += 1
        elif not may_define:
            counts["notAllowed"] += 1
            continue
        else:
            key = file_key
            suffix = 2
            while key in by_key:
                key, suffix = f"{file_key[:44]}_{suffix}", suffix + 1
            try:
                key = normalize_field_key(key)
                options = (
                    normalize_options(import_option_entries(labels), field_type=field_type)
                    if field_type in CHOICE_TYPES
                    else []
                )
            except Exception:
                # A choice list whose labels make no keys is kept as text
                # rather than lost.
                field_type, options = "text", []
            if field_type in CHOICE_TYPES and (
                not options
                or len(options) > MAX_SELECT_OPTIONS
                # A label too long for an option would be cut, and a cut label
                # no longer matches the value the rows carry.
                or any(len(label) > NAME_LIMIT for label in labels)
            ):
                field_type, options = "text", []
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO custom_field_definitions
                        (key, name, field_type, options, applies_to, sync_to_apps, sort_order)
                    VALUES (%s, %s, %s, %s, %s, FALSE,
                            COALESCE((SELECT MAX(sort_order) + 1 FROM custom_field_definitions), 0))
                    RETURNING id, key, name, field_type, options, archived_at, applies_to
                    """,
                    (key, name, field_type, Jsonb(options), ["movie"]),
                )
                row = cur.fetchone()
            by_key[key] = row
            by_name[_option_label_key(name)] = row
            counts["created"] += 1
            emit = emit or _api().emit_custom_field_change
            emit(conn, row["id"])
        entry: dict[str, Any] = {"key": clean_text(row.get("key")), "fieldType": clean_text(row.get("field_type"))}
        if entry["fieldType"] in CHOICE_TYPES:
            options = [option for option in (row.get("options") or []) if isinstance(option, dict)]
            option_keys = {_option_label_key(option.get("label")): clean_text(option.get("key")) for option in options}
            option_keys.update({clean_text(option.get("key")): clean_text(option.get("key")) for option in options})
            missing = [
                label
                for label in labels
                if _option_label_key(label) not in option_keys and len(label) <= NAME_LIMIT
            ]
            if missing and may_define and len(options) + len(missing) <= MAX_SELECT_OPTIONS:
                # A choice the file uses that the field here does not know yet.
                try:
                    merged = normalize_options(
                        [
                            *options,
                            *import_option_entries(missing, {clean_text(option.get("key")) for option in options}),
                        ],
                        field_type=entry["fieldType"],
                    )
                except Exception:
                    merged = None
                if merged:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE custom_field_definitions SET options=%s, updated_at=now() WHERE id=%s",
                            (Jsonb(merged), row["id"]),
                        )
                    counts["optionsAdded"] += len(merged) - len(options)
                    option_keys = {_option_label_key(option.get("label")): clean_text(option.get("key")) for option in merged}
                    option_keys.update({clean_text(option.get("key")): clean_text(option.get("key")) for option in merged})
                    emit = emit or _api().emit_custom_field_change
                    emit(conn, row["id"])
            entry["options"] = option_keys
        mapping[file_key] = entry
    return mapping, counts


def remap_import_custom_values(values: Any, mapping: dict[str, dict[str, Any]]) -> Any:
    """The row's custom values under the keys, and option keys, they have here."""
    if not isinstance(values, dict) or not mapping:
        return values
    remapped: dict[str, Any] = {}
    for key, value in values.items():
        entry = mapping.get(clean_text(key))
        if entry is None:
            remapped[key] = value
            continue
        options = entry.get("options") or {}
        if entry.get("fieldType") == "multiselect":
            # Each value is one choice; one that is not a choice here stays as
            # it is, and the field then refuses the value with a reason.
            chosen = value if isinstance(value, list) else [value]
            value = [options.get(_option_label_key(item), item) for item in chosen if clean_text(item)]
        elif isinstance(value, list):
            # Several values for a field that holds one: the text of them.
            value = ", ".join(clean_text(item) for item in value if clean_text(item))
        if entry.get("fieldType") == "select":
            value = options.get(_option_label_key(value), value)
        remapped[entry["key"]] = value
    return remapped


def import_technical_edits(technical: Any) -> dict[str, Any]:
    """The technical details of a row in the column shape, each one validated.

    A value outside the vocabulary is dropped, never stored: the edit form
    could not show it and the film would look specified where it is not.
    """
    if not isinstance(technical, dict):
        return {}
    edits: dict[str, Any] = {}
    for key, column, normalizer in (
        ("audioTracks", "audio_tracks", normalize_audio_tracks),
        ("subtitles", "subtitles", normalize_subtitles),
    ):
        if technical.get(key):
            try:
                value = normalizer(technical[key])
            except ValueError:
                value = []
            if value:
                edits[column] = value
    regions = [region for region in technical.get("regions") or [] if region in REGION_VALUES]
    if regions:
        edits["regions"] = regions
    ratios = [ratio for ratio in technical.get("screenRatios") or [] if RATIO_RE.match(clean_text(ratio))]
    if ratios:
        edits["screen_ratios"] = ratios
    hdr = [value for value in technical.get("hdr") or [] if value in HDR_VALUES]
    if hdr:
        edits["hdr"] = hdr
    carrier = normalize_carrier(technical.get("carrierType")) if technical.get("carrierType") else None
    if carrier:
        edits["carrier_type"] = carrier
    outer = normalize_outer_packaging(technical.get("outerPackaging")) if technical.get("outerPackaging") else []
    if outer:
        edits["outer_packaging"] = outer
    ratings = technical.get("contentRatings")
    if isinstance(ratings, dict):
        cleaned = {
            clean_text(country).upper(): clean_text(rating)[:24]
            for country, rating in ratings.items()
            if re.fullmatch(r"[A-Za-z]{2}", clean_text(country)) and clean_text(rating)
        }
        if cleaned:
            edits["content_ratings"] = cleaned
    return edits


def fill_movie_technical_specs(conn, movie_id, technical: Any) -> int:
    """Fill the film's empty technical columns from the row. 1 when any was filled."""
    edits = import_technical_edits(technical)
    if not edits or not table_exists(conn, "movie_technical_specs"):
        return 0
    list_columns = ("audio_tracks", "subtitles", "regions", "screen_ratios", "hdr", "outer_packaging")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO movie_technical_specs (movie_id, updated_at) VALUES (%s, now()) ON CONFLICT (movie_id) DO NOTHING",
            (movie_id,),
        )
        cur.execute(
            """
            SELECT audio_tracks, subtitles, regions, screen_ratios, hdr, outer_packaging,
                   carrier_type, content_ratings, packaging
            FROM movie_technical_specs WHERE movie_id=%s
            """,
            (movie_id,),
        )
        stored = cur.fetchone() or {}
        assignments: list[str] = []
        values: list[Any] = []
        for column in list_columns:
            if column in edits and not stored.get(column):
                assignments.append(f"{column}=%s")
                values.append(Jsonb(json_ready(edits[column])))
        if "carrier_type" in edits and not stored.get("carrier_type"):
            assignments.append("carrier_type=%s")
            values.append(edits["carrier_type"])
        if "content_ratings" in edits:
            new_ratings = {
                country: rating
                for country, rating in edits["content_ratings"].items()
                if country not in (stored.get("content_ratings") or {})
            }
            if new_ratings:
                assignments.append("content_ratings = COALESCE(content_ratings, '{}'::jsonb) || %s")
                values.append(Jsonb(new_ratings))
        filled = len(assignments)
        packaging_changed = any(part.startswith(("carrier_type", "outer_packaging")) for part in assignments)
        if packaging_changed and not stored.get("packaging"):
            # The flat list older clients read, rebuilt from the two axes.
            carrier = edits.get("carrier_type") if not stored.get("carrier_type") else stored.get("carrier_type")
            outer = edits.get("outer_packaging") if not stored.get("outer_packaging") else stored.get("outer_packaging")
            assignments.append("packaging=%s")
            values.append(Jsonb(derive_legacy_packaging(carrier, outer or [])))
        if not assignments:
            return 0
        cur.execute(
            f"UPDATE movie_technical_specs SET {', '.join(assignments)}, updated_at=now() WHERE movie_id=%s",
            [*values, movie_id],
        )
    return 1 if filled else 0


def fill_movie_copy_columns(conn, movie_id, item: dict[str, Any], *, was_created: bool) -> dict[str, int]:
    """Purchase, note, location and series flag: the film's own columns, fill-only."""
    counts = {"purchase": 0, "notes": 0}
    purchase_date = import_date(item.get("purchaseDate"))
    purchase_price = import_price(item.get("purchasePrice"))
    place_name = clean_place_name(item.get("purchasePlace"))[:MAX_PLACE_NAME]
    notes = clean_text(item.get("notes"))[: TEXT_LIMITS["notes"]]
    location = clean_text(item.get("location"))[: TEXT_LIMITS["location"]]
    is_series = clean_text(item.get("mediaType")).casefold() in {"tv", "show", "series"}
    if not (purchase_date or purchase_price is not None or place_name or notes or location or (is_series and was_created)):
        return counts
    with conn.cursor() as cur:
        cur.execute(
            "SELECT purchase_date, purchase_price, purchase_place_id, notes, location, media_type FROM movies WHERE id=%s",
            (movie_id,),
        )
        stored = cur.fetchone() or {}
        updates: dict[str, Any] = {}
        if purchase_date and stored.get("purchase_date") is None:
            updates["purchase_date"] = purchase_date
        if purchase_price is not None and stored.get("purchase_price") is None:
            updates["purchase_price"] = purchase_price
        if place_name and stored.get("purchase_place_id") is None and table_exists(conn, "purchase_places"):
            updates["purchase_place_id"] = use_place(cur, place_name)
        counts["purchase"] = 1 if updates else 0
        if notes and not clean_text(stored.get("notes")):
            updates["notes"] = notes
            counts["notes"] = 1
        if location and not clean_text(stored.get("location")):
            updates["location"] = location
        # Only on a film this import made: on one that was already here the
        # file is not the authority on what it is.
        if is_series and was_created and stored.get("media_type") != "SHOW":
            updates["media_type"] = "SHOW"
        if updates:
            assignments = ", ".join(f"{column}=%s" for column in updates)
            cur.execute(f"UPDATE movies SET {assignments}, updated_at=now() WHERE id=%s", [*updates.values(), movie_id])
    return counts


def watched_timestamp(value: Any) -> datetime | None:
    """A watch date as a moment: noon UTC, so no time zone moves it to another day."""
    day = import_date(value)
    if day is None or day > date.today():
        return None
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)


def fill_movie_personal_data(conn, movie_id, item: dict[str, Any], user_id: Any) -> dict[str, int]:
    """Tags, watch dates and the owner's score, for the person importing."""
    counts = {"tags": 0, "watched": 0, "rating": 0}
    if not user_id:
        return counts
    personal = item.get("personal") if isinstance(item.get("personal"), dict) else {}
    tags = [clean_text(tag)[:80] for tag in personal.get("tags") or [] if clean_text(tag)]
    watched = [moment for moment in (watched_timestamp(day) for day in personal.get("watchedDates") or []) if moment]
    rating = item.get("userRating")
    if not (tags or watched or rating):
        return counts
    api = _api()

    if tags and table_exists(conn, "tags") and table_exists(conn, "movie_tags"):
        for name in dict.fromkeys(tags):
            tag_id, inserted = api._upsert_tag(conn, user_id, name, None)
            if tag_id is None:
                continue
            if inserted:
                api.emit_tag_change(conn, user_id, tag_id, operation="upsert")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO movie_tags (user_id, tag_id, movie_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, tag_id, movie_id) DO NOTHING
                    RETURNING id
                    """,
                    (user_id, tag_id, movie_id),
                )
                row = cur.fetchone()
            if row:
                counts["tags"] += 1
                api.emit_movie_tag_change(
                    conn, user_id, row["id"], operation="upsert", tag_id=tag_id, movie_id=movie_id
                )
    if watched and table_exists(conn, "watch_history"):
        snapshot = json_ready(
            {
                "movie_id": str(movie_id),
                "title": clean_text(item.get("title")),
                "movie_title": clean_text(item.get("title")),
                "year": clean_text(item.get("year")),
                "movie_year": clean_text(item.get("year")),
                "format": clean_text(item.get("format")),
                "movie_format": clean_text(item.get("format")),
                "barcode": clean_text(item.get("barcode")),
                "poster_url": clean_text(item.get("posterUrl")),
                "source": "import",
            }
        )
        for moment in watched:
            with conn.cursor() as cur:
                # The same day twice is the same viewing told twice: a rerun of
                # the file must not double the history.
                cur.execute(
                    """
                    INSERT INTO watch_history (user_id, movie_id, watched_at, snapshot)
                    SELECT %s, %s, %s, %s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM watch_history
                        WHERE user_id=%s AND movie_id=%s
                          AND (watched_at AT TIME ZONE 'UTC')::date = %s
                    )
                    RETURNING id
                    """,
                    (user_id, movie_id, moment, Jsonb(snapshot), user_id, movie_id, moment.date()),
                )
                row = cur.fetchone()
            if row:
                counts["watched"] += 1
                api.emit_watch_history_change(conn, user_id, row["id"], operation="upsert", movie_id=movie_id)
    if rating and table_exists(conn, "movie_user_ratings"):
        try:
            score = api.normalize_movie_rating_score(rating)
        except Exception:
            score = None
        if score is not None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO movie_user_ratings (user_id, movie_id, score)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, movie_id) DO NOTHING
                    RETURNING movie_id
                    """,
                    (user_id, movie_id, score),
                )
                row = cur.fetchone()
            if row:
                counts["rating"] = 1
                api.emit_movie_rating_change(conn, user_id, movie_id, operation="upsert")
    return counts


def fill_import_copy_data(
    conn, movie_id, item: dict[str, Any], *, user_id: Any, was_created: bool
) -> dict[str, int]:
    """Everything a row says about the owner's copy. Runs inside the row's transaction."""
    counts = fill_movie_copy_columns(conn, movie_id, item, was_created=was_created)
    counts["technical"] = fill_movie_technical_specs(conn, movie_id, item.get("technical"))
    counts.update(fill_movie_personal_data(conn, movie_id, item, user_id))
    return counts


#: Names the import's cast and crew changes, so that a rerun stores none twice.
_CREDIT_EDIT_NAMESPACE = uuid.UUID("6a0f6d0e-3f0b-4a55-9d0a-2f6f5a1c7b11")


def fill_import_credits(conn, movie_id, credits: Any, *, plugin_id: str, user_id: Any) -> int:
    """Add the cast and crew a row lists to the film, as changes beside its list.

    A line the film already has is left alone, and so is one an earlier run
    added. Each added line is marked with the import it came from: such a line
    is the file's, not something the owner typed here, and is not sent to
    MovieVault with the owner's own changes. Returns how many were added.
    """
    if not isinstance(credits, list) or not credits or not next_cast_edits.available(conn):
        return 0
    if not next_cast_edits.has_import_source(conn):
        return 0
    added = 0
    for raw in credits[:200]:
        if not isinstance(raw, dict):
            continue
        try:
            line = next_cast_edits.parse_line(
                {
                    "person": {"name": raw.get("name")},
                    "job": raw.get("job"),
                    "character": raw.get("character"),
                }
            )
        except next_cast_edits.CastEditError:
            continue
        if line is None or next_cast_edits.film_has_line(conn, movie_id, line):
            continue
        edit_id = uuid.uuid5(
            _CREDIT_EDIT_NAMESPACE,
            f"{movie_id}:{line['job']}:{line['person']['name'].casefold()}:{line.get('character', '')}",
        )
        try:
            with conn.transaction():
                if not next_cast_edits.put_edit(
                    conn, movie_id=movie_id, edit_id=edit_id, before=None, after=line, user_id=user_id
                ):
                    continue
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE movie_credit_edits SET import_source=%s WHERE id=%s",
                        (clean_text(plugin_id)[:200] or "import", edit_id),
                    )
        except Exception:
            # One line the database refuses costs that line, not the film.
            continue
        added += 1
    return added


def import_wishlist_items(conn, items: Any, *, user_id: Any, plugin_id: str) -> dict[str, int]:
    """Put the rows a file marks as wanted on the importer's wishlist.

    A rerun finds what an earlier run added, by the file's own id for the row
    or else by title, year and barcode, and adds nothing twice.
    """
    counts = {"added": 0, "alreadyThere": 0, "failed": 0}
    if not user_id or not isinstance(items, list) or not items or not table_exists(conn, "wishlist_items"):
        return counts
    api = _api()

    for item in items:
        if not isinstance(item, dict) or not clean_text(item.get("title")):
            continue
        title = clean_text(item.get("title"))[:400]
        year_text = clean_text(item.get("year"))
        year = int(year_text) if year_text.isdigit() else None
        barcode = clean_text(item.get("barcode")) or None
        external_id = clean_text(item.get("externalId"))
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id FROM wishlist_items
                        WHERE user_id=%s AND acquired_at IS NULL AND (
                            (%s <> '' AND snapshot->>'import_source'=%s AND snapshot->>'import_external_id'=%s)
                            OR (lower(title)=lower(%s) AND year IS NOT DISTINCT FROM %s
                                AND COALESCE(barcode, '')=COALESCE(%s, ''))
                        )
                        LIMIT 1
                        """,
                        (user_id, external_id, plugin_id, external_id, title, year, barcode),
                    )
                    if cur.fetchone():
                        counts["alreadyThere"] += 1
                        continue
                    cur.execute(
                        """
                        INSERT INTO wishlist_items
                            (user_id, title, year, barcode, format, poster_url, note, snapshot, created_by_user_id)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            user_id,
                            title,
                            year,
                            barcode,
                            clean_text(item.get("format")) or None,
                            clean_text(item.get("posterUrl")) or None,
                            clean_text(item.get("notes"))[:2000] or None,
                            Jsonb(
                                json_ready(
                                    {
                                        "title": title,
                                        "year": year_text,
                                        "format": clean_text(item.get("format")),
                                        "barcode": barcode or "",
                                        "imdb_id": clean_text(item.get("imdbId")),
                                        "import_source": plugin_id,
                                        "import_external_id": external_id,
                                    }
                                )
                            ),
                            user_id,
                        ),
                    )
                    row = cur.fetchone()
                api.emit_wishlist_change(conn, user_id, row["id"], operation="upsert")
                counts["added"] += 1
        except Exception:
            counts["failed"] += 1
    return counts

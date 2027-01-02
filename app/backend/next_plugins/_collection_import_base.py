"""Shared helpers for file-backed DiscVault Next collection import plugins."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import functools
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Any

try:  # pragma: no cover - import shape depends on runtime layout
    from app.backend.next_common import parse_duration_minutes
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_common import parse_duration_minutes


SUPPORTED_EXTENSIONS = {".csv", ".tsv", ".json", ".xml"}
CSV_DELIMITERS = ",;\t|"

COMMON_ALIASES: dict[str, tuple[str, ...]] = {
    "externalId": ("ID", "Id", "Movie ID", "MovieId", "Film ID", "Collection Number", "Nummer", "Nr", "No"),
    "title": ("Title", "Titel", "Name", "Naam", "Movie", "Movie Title", "Film", "Filmnaam", "Film Titel"),
    "originalTitle": ("Original Title", "Originele titel", "OriginalTitle", "Original Name", "Originele Naam"),
    "year": ("Year", "Jaar", "Release Year", "Movie Year", "Film Year", "Productiejaar", "Releasejaar", "Year Released"),
    "releaseDate": ("Release Date", "Releasedatum", "Date", "Datum", "ReleaseDate", "Release Datum"),
    "barcode": ("Barcode", "UPC", "EAN", "UPC/EAN", "EAN/UPC", "Streepjescode", "UPC EAN", "EAN UPC"),
    # One pressing carries several product codes at once: an EAN for Europe, a
    # UPC for North America, an Amazon ASIN, a catalogue number on the spine.
    # `barcode` can only hold one of them — it resolves a scan, and a list
    # cannot promise one film per scan. These aliases keep the rest instead of
    # dropping them on the floor, each under its own type.
    "ean": ("EAN", "EAN-13", "EAN13", "Barcode EAN"),
    "upc": ("UPC", "UPC-A", "UPCA", "Barcode UPC"),
    "isbn": ("ISBN", "ISBN-13", "ISBN13"),
    "asin": ("ASIN", "Amazon ASIN", "Amazon ID"),
    "catalogNumber": ("Catalog Number", "Catalogue Number", "Catalog No", "Catalog #", "Cat No", "Catalogusnummer"),
    "format": ("Format", "Formaat", "Media Type", "Medium", "Type", "Media", "Drager", "Disc Type"),
    "edition": ("Edition", "Editie", "Release", "Version", "Versie", "Uitgave"),
    "country": ("Country", "Land", "Country Code", "Landcode", "Region", "Regio"),
    "language": ("Language", "Taal", "Languages", "Talen", "Audio Language", "Audio Taal"),
    "overview": ("Plot", "Description", "Beschrijving", "Overview", "Synopsis", "Omschrijving", "Samenvatting"),
    "runtime": ("Runtime", "Running Time", "Length", "Speelduur", "Duur", "Minutes", "Minuten"),
    "rating": ("Rating", "Beoordeling", "My Rating", "IMDb Rating", "IMDB Rating"),
    "director": ("Director", "Directors", "Regisseur", "Regisseurs", "Director(s)"),
    "actor": ("Cast", "Actors", "Acteurs", "Stars", "Starring", "Cast Members"),
    "genre": ("Genre", "Genres"),
    "imdbId": ("IMDb ID", "IMDB ID", "IMDb", "IMDB", "IMDb Number", "IMDB Number", "IMDb URL", "IMDB URL", "imdb_id"),
    "tmdbId": ("TMDb ID", "TMDB ID", "TMDb", "TMDB", "TMDb URL", "TMDB URL", "tmdb_id"),
    "poster": ("Poster", "Poster URL", "Cover", "Cover URL", "Afbeelding", "Hoes", "Cover Image"),
    "backdrop": ("Backdrop", "Backdrop URL", "Background", "Achtergrond"),
    "sourceUrl": ("URL", "Link", "Source URL", "Bron URL"),
    "tags": ("Tags", "Labels", "Status"),
    "collection": ("Collection", "Collectie", "List", "Lijst", "Folder", "Map", "Group", "Groep"),
    # `Series`, `Serie` and `Franchise` are deliberately absent: they name the film
    # series a title belongs to, or the owner's own shelf label, never a box on the
    # shelf (collection-import-normalization.md section 13).
    "boxSet": ("Box Set", "BoxSet", "Boxset", "Set"),
    "isBoxSet": ("IsBoxSet", "Is Box Set", "Box Set?", "Boxset?", "Is Boxset", "Container Type"),
    "boxSetMembers": ("BoxSetMembers", "Box Set Members", "Boxset Members", "Members", "Member Titles", "Box Set Titles"),
    "discCount": (
        "Discs",
        "Disc Count",
        "Disc Total",
        "Number of Discs",
        "No of Discs",
        # CLZ Movies' own column is "Nr Discs" ("Nr" is its abbreviation for
        # "Number", also seen bare in `externalId` above). "Nr of Discs"
        # follows the same "<counter word> of Discs" shape as the two aliases
        # above and is the export's own alternate phrasing for the column.
        "Nr Discs",
        "Nr of Discs",
        "Aantal Discs",
        "Aantal Schijven",
        "Blu-ray discs",
        "DVD discs",
        "4K discs",
    ),
    "vault": ("Vault", "Vault Title", "Version Group", "Edition Group"),
    "watchedAt": ("Watched Date", "Bekeken op", "Date Watched", "Viewed At"),
    "watchlisted": ("Watchlist", "Watchlisted", "In Watchlist", "Kijklijst"),
    "verified": ("Verified", "Verified?", "Geverifieerd", "Confirmed"),
}

#: The typed product identifiers an export can carry, in DiscVault's storage
#: vocabulary (`movie_product_identifiers.identifier_type`, itself a copy of
#: MovieVault's). The import only *reads* columns into these types; whether a
#: value is a valid one of its type is decided on write, by the same validator
#: the manual edit surface uses, so a file can never store what a person could
#: not type.
PRODUCT_IDENTIFIER_FIELDS: tuple[tuple[str, str], ...] = (
    ("ean", "ean"),
    ("upc", "upc"),
    ("isbn", "isbn"),
    ("asin", "asin"),
    ("catalogNumber", "catalog_number"),
)

#: The three types a barcode symbology names, so their type is read off the
#: digits rather than off a column header. The other two are text a person
#: typed and nothing here guesses at them.
SCANNABLE_IDENTIFIER_TYPES: frozenset[str] = frozenset({"ean", "upc", "isbn"})


def classify_scannable_identifier(value: Any) -> tuple[str, str] | None:
    """`(type, digits)` for a GS1 barcode, or None when the shape says nothing.

    Deliberately the same derivation as `classify_scanned_identifier` in
    `next_product_identifiers`, minus the check-digit test: a plugin runs
    sandboxed and cannot import backend modules, and refusing a value here would
    only hide it from the writer that validates properly. Nothing is rewritten —
    a leading zero stays, because upstream matches on the literal value.
    """
    digits = "".join(character for character in text(value) if character.isdigit())
    if not digits or len(digits) not in {8, 12, 13, 14}:
        return None
    if len(digits) == 12:
        return ("upc", digits)
    if len(digits) == 13:
        if digits.startswith(("978", "979")):
            return ("isbn", digits)
        # GS1 made UPC-A a subset of EAN-13 by prefixing a zero, so a leading
        # zero marks a North American UPC rather than an EAN starting with 0.
        if digits.startswith("0"):
            return ("upc", digits)
        return ("ean", digits)
    return ("ean", digits)


#: How a column mapping names an instance-defined custom field rather than one
#: of IMPORT_FIELDS below. Duplicated from `next_custom_fields` on purpose: a
#: plugin is loaded through three different import paths (package, flat, and
#: sys.path injection) and may run outside the backend package entirely, so it
#: cannot depend on importing it. `test_next_import_custom_fields` asserts the
#: two constants and the two key patterns still agree.
CUSTOM_FIELD_MAPPING_PREFIX = "custom:"
CUSTOM_FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


def custom_field_mapping_key(target: Any) -> str:
    """The custom-field key a mapping target names, or `""` for a built-in."""
    raw = text(target)
    if not raw.startswith(CUSTOM_FIELD_MAPPING_PREFIX):
        return ""
    key = raw[len(CUSTOM_FIELD_MAPPING_PREFIX):].strip().lower()
    return key if CUSTOM_FIELD_KEY_RE.match(key) else ""


IMPORT_FIELDS = (
    "externalId",
    "title",
    "originalTitle",
    "year",
    "releaseDate",
    "barcode",
    "ean",
    "upc",
    "isbn",
    "asin",
    "catalogNumber",
    "format",
    "edition",
    "country",
    "language",
    "overview",
    "runtime",
    "rating",
    "director",
    "actor",
    "genre",
    "imdbId",
    "tmdbId",
    "poster",
    "backdrop",
    "sourceUrl",
    "collection",
    "boxSet",
    "isBoxSet",
    "boxSetMembers",
    "discCount",
    "vault",
    "watchedAt",
    "watchlisted",
    "tags",
    "verified",
)


def text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(text(item) for item in value if text(item))
    return str(value).strip()


def xml_local_name(element: ET.Element) -> str:
    return element.tag.split("}")[-1]


def xml_has_repeated_child_tags(element: ET.Element) -> bool:
    for descendant in element.iter():
        child_tags = [xml_local_name(child).casefold() for child in list(descendant)]
        if len(child_tags) != len(set(child_tags)):
            return True
    return False


def xml_scalar_text(element: ET.Element) -> str:
    direct = text(element.text)
    if direct:
        return direct
    if xml_has_repeated_child_tags(element):
        return ""

    display_names = [
        text(descendant.text)
        for descendant in element.iter()
        if descendant is not element
        and xml_local_name(descendant).casefold() == "displayname"
        and text(descendant.text)
    ]
    if len(display_names) == 1:
        return display_names[0]
    if display_names:
        return ""

    descendant_values = [
        text(descendant.text)
        for descendant in element.iter()
        if descendant is not element and text(descendant.text)
    ]
    return descendant_values[0] if len(descendant_values) == 1 else ""


def xml_single_child_keys(element: ET.Element) -> list[str]:
    keys: list[str] = []
    current = element
    while True:
        children = list(current)
        if len(children) != 1:
            return keys
        current = children[0]
        key = xml_local_name(current)
        if key.casefold() == "displayname":
            return keys
        keys.append(key)


def _sniff_csv_dialect(sample: str) -> type[csv.Dialect]:
    if not sample.strip():
        return csv.excel
    header = next((line for line in sample.splitlines() if line.strip()), "")
    last_error: csv.Error | None = None
    for candidate in (sample, header):
        if not candidate.strip():
            continue
        try:
            return csv.Sniffer().sniff(candidate, delimiters=CSV_DELIMITERS)
        except csv.Error as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    return csv.excel


_ALIAS_COLLAPSE_RE = re.compile(r"[^a-z0-9]")


@functools.lru_cache(maxsize=8192)
def _collapse_text(value: str) -> str:
    return _ALIAS_COLLAPSE_RE.sub("", value.casefold())


@functools.lru_cache(maxsize=8192)
def _fold_text(value: str) -> str:
    return value.strip().casefold()


def _collapse_key(value: Any) -> str:
    # Column names and aliases repeat on every row of a file, so the folding
    # is remembered: on a large file it was most of the reading time.
    return _collapse_text(value if isinstance(value, str) else str(value))


def first_value(row: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    if not isinstance(row, dict):
        return ""
    direct = {str(key): value for key, value in row.items()}
    folded = {_fold_text(str(key)): value for key, value in row.items()}
    # An XML element name cannot contain a space, so a multi-word alias like
    # "Disc Count" or "Nr Discs" can never match a tag like <nrdiscs> through
    # the fold above alone. Collapsing both sides to alphanumerics-only makes
    # every alias in COMMON_ALIASES matchable against any source's spelling,
    # not just the ones that happen to already carry a no-space variant.
    collapsed = {_collapse_key(key): value for key, value in row.items()}
    for alias in aliases:
        if alias in direct and direct[alias] not in (None, "", [], {}):
            return direct[alias]
        folded_value = folded.get(_fold_text(alias))
        if folded_value not in (None, "", [], {}):
            return folded_value
        collapsed_value = collapsed.get(_collapse_key(alias))
        if collapsed_value not in (None, "", [], {}):
            return collapsed_value
    return ""


def merge_aliases(field: str, aliases: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    return _merged_aliases(field, tuple(aliases or ()))


@functools.lru_cache(maxsize=4096)
def _merged_aliases(field: str, aliases: tuple[str, ...]) -> tuple[str, ...]:
    values: list[str] = []
    for alias in tuple(aliases or ()) + COMMON_ALIASES.get(field, ()):
        value = text(alias)
        if value and value not in values:
            values.append(value)
    return tuple(values)


def mapped_value(row: dict[str, Any], aliases: tuple[str, ...], column_name: Any = "") -> Any:
    mapped = text(column_name)
    if mapped:
        value = first_value(row, (mapped,))
        if value not in (None, "", [], {}):
            return value
    return first_value(row, aliases)


def parse_year(value: Any) -> str:
    raw = text(value)
    for idx in range(0, max(len(raw) - 3, 0)):
        candidate = raw[idx : idx + 4]
        if candidate.isdigit() and 1800 <= int(candidate) <= 2200:
            return candidate
    return ""


MONTH_NAMES: dict[str, int] = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan", "januari", "januar", "janvier", "enero"),
            ("february", "feb", "februari", "februar", "février", "fevrier", "febrero"),
            ("march", "mar", "maart", "märz", "marz", "mars", "marzo"),
            ("april", "apr", "avril", "abril"),
            ("may", "mei", "mai", "mayo", "maggio"),
            ("june", "jun", "juni", "juin", "junio", "giugno"),
            ("july", "jul", "juli", "juillet", "julio", "luglio"),
            ("august", "aug", "augustus", "août", "aout", "agosto"),
            ("september", "sep", "sept", "septembre", "septiembre", "settembre"),
            ("october", "oct", "okt", "oktober", "octobre", "octubre", "ottobre"),
            ("november", "nov", "novembre", "noviembre", "novembre"),
            ("december", "dec", "dez", "december", "dezember", "décembre", "decembre", "diciembre", "dicembre"),
        ),
        start=1,
    )
    for name in names
}

# "August 15 2012" / "15 August 2012" / "Aug 15, 2012". Blu-ray.com and several
# other shop exports write dates in this long form; without it the whole date is
# dropped and only the bare year survives, which is exactly the value that must
# not be trusted as a film year (see `derive_year_from_release_date`).
MONTH_NAME_DATE_RES = (
    ("mdy", re.compile(r"^([^\W\d_]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$", re.UNICODE)),
    ("dmy", re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?\.?\s+([^\W\d_]+)\.?,?\s+(\d{4})$", re.UNICODE)),
)


def build_date(year: int, month: int, day: int) -> str:
    try:
        if not 1800 <= year <= 2200:
            return ""
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def parse_release_date(value: Any, *, slash_month_first: bool = False) -> str:
    raw = text(value)
    if not raw or re.fullmatch(r"\d{4}", raw):
        return ""
    if slash_month_first:
        # `7/10/2018` is the tenth of July in an export written by a US app and
        # the seventh of October everywhere else. The digits cannot say which,
        # so the source declares it (`slashDatesAreMonthFirst`); a dashed or
        # dotted date is untouched by the flag.
        match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw)
        if match:
            month, day, year = (int(part) for part in match.groups())
            return build_date(year, month, day)
    normalized = raw.replace("/", "-").strip()
    for pattern, order in (
        (r"^(\d{4})-(\d{1,2})-(\d{1,2})$", "ymd"),
        (r"^(\d{1,2})-(\d{1,2})-(\d{4})$", "dmy"),
    ):
        match = re.match(pattern, normalized)
        if not match:
            continue
        parts = [int(part) for part in match.groups()]
        year, month, day = parts if order == "ymd" else (parts[2], parts[1], parts[0])
        return build_date(year, month, day)
    for order, pattern in MONTH_NAME_DATE_RES:
        match = pattern.match(raw.strip())
        if not match:
            continue
        name, day_text, year_text = match.groups() if order == "mdy" else (match.group(2), match.group(1), match.group(3))
        month = MONTH_NAMES.get(name.strip(".").casefold())
        if not month:
            continue
        return build_date(int(year_text), month, int(day_text))
    return ""


# Shop exports append the disc format to the title ("Basic Instinct 4K",
# "Jurassic Park - Trilogie 4K"). The format is packaging data, not part of the
# film's name: left in the title it is shown to the user as if the film were
# called that, and every metadata lookup searches for a title no provider
# knows. Strip it from the title and promote it to the format field instead, so
# nothing is lost. Mirrors the display-side policy `_clean_scanned_title`
# already applies to scanned packaging titles in `next_metadata`.
TITLE_FORMAT_TAIL_RE = re.compile(
    r"[\s,;:/+&|-]+(?:4k(?:\s*(?:uhd|ultra\s*hd|blu[-\s]?ray))?|ultra\s*hd(?:\s*blu[-\s]?ray)?|uhd)\s*$",
    re.IGNORECASE,
)

# A title that *states* it holds several films is a box set even when the export
# has no box-set column at all — which is the case for every Blu-ray.com export.
# Strong phrases name the multi-film release outright and stand on their own.
BOX_SET_STRONG_TITLE_RES = (
    re.compile(r"\b(?:tri|quadri|tetra|penta|hexa|du)logy\b", re.I),
    re.compile(r"\b(?:tri|quadri|tetra|penta|hexa|du)logie\b", re.I),
    re.compile(r"\btrilog[ií]a\b", re.I),
    re.compile(r"\banthology\b|\banthologie\b", re.I),
    re.compile(r"\bbox\s?set\b|\bboxset\b|\bcoffret\b", re.I),
    re.compile(r"\bcomplete\s+(?:collection|collectie|series|serie|saga|set|movie\s+collection|films?)\b", re.I),
    re.compile(r"\bcollection\s+compl[eè]te\b", re.I),
    re.compile(r"\bcollection\s+\d+\s*films?\b|\b\d+\s*films?\s+collection\b", re.I),
    re.compile(r"\b\d+\s*[-–]\s*(?:film|movie|disc)\b", re.I),
    re.compile(r"\b\d+\s*(?:films?|movies?)\b", re.I),
)

# Weak phrases are common in single-film titles too ("The Criterion Collection"),
# so they only count when the row independently reports enough discs to hold
# several films.
BOX_SET_WEAK_TITLE_RES = (
    re.compile(r"\bcollections?\b|\bcollectie\b|\bcollezione\b|\bcolecci[oó]n\b", re.I),
    re.compile(r"\bsaga\b", re.I),
    re.compile(r"\b\d{1,2}\s*[-–]\s*\d{1,2}\b", re.I),
)

# A 4K release of a single film already ships two or three discs (4K, Blu-ray,
# bonus), so only a higher count corroborates a weak title phrase.
BOX_SET_WEAK_DISC_THRESHOLD = 4


def split_title_format_token(value: Any) -> tuple[str, str]:
    """Split a trailing format token off a title.

    Returns the cleaned title and the canonical DiscVault format the token
    named (currently only the 4K/UHD family, the one vocabulary these exports
    append and the one that maps onto a canonical format). A title that is
    nothing *but* a format token is returned unchanged — it carries no film
    name to fall back on.
    """
    raw = text(value)
    cleaned = raw
    detected = ""
    while True:
        match = TITLE_FORMAT_TAIL_RE.search(cleaned)
        if not match:
            break
        head = cleaned[: match.start()].strip()
        if not head:
            break
        cleaned = head
        detected = "4K UHD"
    if not detected:
        return raw, ""
    return cleaned.strip(" -_/|,;:+&") or raw, detected


def sum_disc_counts(row: dict[str, Any], aliases: tuple[str, ...], column_name: Any = "") -> int | None:
    """Total the disc-count columns of a row.

    Exports usually split the count per media type ("Blu-ray discs", "DVD
    discs"), so every matching column is summed rather than taking the first.
    Negative values are Blu-ray.com's "unknown" marker and count as nothing.
    Returns None when the row has no disc-count column at all, which callers
    must treat as "unknown", not as zero.
    """
    mapped = text(column_name)
    source_aliases = (mapped,) if mapped else aliases
    wanted = {alias.casefold() for alias in source_aliases}
    # Same gap as `first_value`: an XML tag like <nrdiscs> can never match a
    # multi-word alias through case folding alone, since the tag can carry no
    # space. Collapsing to alphanumerics-only closes it here too.
    wanted_collapsed = {_collapse_key(alias) for alias in source_aliases}
    total = 0
    found = False
    for key, value in (row or {}).items():
        key_text = text(key)
        if key_text.casefold() not in wanted and _collapse_key(key_text) not in wanted_collapsed:
            continue
        digits = re.fullmatch(r"-?\d+", text(value))
        if not digits:
            continue
        found = True
        total += max(0, int(digits.group(0)))
    return total if found else None


def detect_box_set_title(title: Any, disc_count: int | None) -> str:
    """Return the phrase that marks a title as a box set, or "" if none does."""
    raw = text(title)
    if not raw:
        return ""
    for pattern in BOX_SET_STRONG_TITLE_RES:
        match = pattern.search(raw)
        if match:
            return match.group(0).strip()
    if disc_count is None or disc_count < BOX_SET_WEAK_DISC_THRESHOLD:
        return ""
    for pattern in BOX_SET_WEAK_TITLE_RES:
        match = pattern.search(raw)
        if match:
            return match.group(0).strip()
    return ""


def parse_runtime(value: Any) -> int | None:
    return parse_duration_minutes(text(value))


def is_url(value: Any) -> bool:
    raw = text(value).lower()
    return raw.startswith("http://") or raw.startswith("https://")


def bool_value(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    raw = text(value).casefold()
    if raw in {"1", "true", "yes", "y", "on", "watched", "owned"}:
        return True
    if raw in {"0", "false", "no", "n", "off"}:
        return False
    return default


def split_member_titles(value: Any) -> list[str]:
    raw = text(value)
    if not raw:
        return []
    parts = re.split(r"\s*(?:\||;|\r?\n)\s*", raw)
    members: list[str] = []
    seen: set[str] = set()
    for part in parts:
        title = re.sub(r"\s+", " ", text(part)).strip()
        if not title:
            continue
        key = title.casefold()
        if key in seen:
            continue
        seen.add(key)
        members.append(title)
    return members


def extract_imdb_id(value: Any) -> str:
    raw = text(value)
    if not raw:
        return ""
    match = re.search(r"tt\d{6,10}", raw, flags=re.IGNORECASE)
    if match:
        return match.group(0).lower()
    return raw if re.fullmatch(r"tt\d{6,10}", raw, flags=re.IGNORECASE) else ""


def extract_tmdb_id(value: Any) -> str:
    raw = text(value)
    if not raw:
        return ""
    if raw.isdigit():
        return raw
    match = re.search(r"(?:themoviedb\.org/movie/|tmdb[:#/ ]+)(\d+)", raw, flags=re.IGNORECASE)
    return match.group(1) if match else ""


# A spreadsheet that opened the export turned a 12-digit barcode into
# `8.83929E+11`. The digits behind the exponent are gone, so the value cannot be
# repaired -- and left alone it would be stored as a barcode no scan can match.
SPREADSHEET_DAMAGED_NUMBER_RE = re.compile(r"^\d+(?:[.,]\d+)?[eE]\+?\d+$")


def is_spreadsheet_damaged_number(value: Any) -> bool:
    return bool(SPREADSHEET_DAMAGED_NUMBER_RE.match(text(value)))


# Entries of a format *list* that describe a licence rather than a disc. They
# say nothing about what is on the shelf and are ignored when the list is read.
DIGITAL_FORMAT_ENTRY_RE = re.compile(
    r"digital|itunes|movies\s*anywhere|fandango|vudu|google\s*play|plex|amazon|prime\s*video"
    r"|microsoft|ultraviolet|apple\s*tv|streaming",
    re.IGNORECASE,
)
FORMAT_ENTRY_4K_RE = re.compile(r"4k|uhd|ultra\s*hd", re.IGNORECASE)
FORMAT_ENTRY_BLURAY_RE = re.compile(r"blu[-\s]?ray", re.IGNORECASE)
FORMAT_ENTRY_DVD_RE = re.compile(r"\bdvd\b", re.IGNORECASE)
FORMAT_ENTRY_HD_DVD_RE = re.compile(r"\bhd[-\s]?dvd\b", re.IGNORECASE)
FORMAT_ENTRY_3D_RE = re.compile(r"\b3-?d\b", re.IGNORECASE)


def resolve_format_list(value: Any) -> str:
    """One DiscVault format from a list of what a release holds.

    Some exports list every carrier in the box, digital copies included
    (`Blu-ray, Digital Copy, 4K Ultra HD`). Digital entries are dropped; of the
    physical ones, 4K with Blu-ray is the combo pack, 4K alone is `4K UHD`,
    otherwise a 3D Blu-ray, a Blu-ray with a DVD, a Blu-ray or a DVD. A list with only digital
    entries names no disc at all and returns `""`, so the caller falls back to
    the title token or the source's default -- and can say that it did.
    """
    entries = [entry.strip() for entry in re.split(r"[,;|]", text(value)) if entry.strip()]
    physical = [entry for entry in entries if not DIGITAL_FORMAT_ENTRY_RE.search(entry)]
    if not physical:
        return ""
    has_4k = any(FORMAT_ENTRY_4K_RE.search(entry) for entry in physical)
    has_bluray = any(
        FORMAT_ENTRY_BLURAY_RE.search(entry) and not FORMAT_ENTRY_4K_RE.search(entry) for entry in physical
    )
    if has_4k:
        return "4K UHD + Blu-ray" if has_bluray else "4K UHD"
    has_dvd = any(
        FORMAT_ENTRY_DVD_RE.search(entry) and not FORMAT_ENTRY_HD_DVD_RE.search(entry) for entry in physical
    )
    if has_bluray:
        if any(FORMAT_ENTRY_BLURAY_RE.search(entry) and FORMAT_ENTRY_3D_RE.search(entry) for entry in physical):
            return "Blu-ray 3D"
        return "Blu-ray + DVD" if has_dvd else "Blu-ray"
    if has_dvd:
        return "DVD"
    # Something physical and not one of the above (VHS, LaserDisc, HD DVD): hand
    # the first entry on as written, for `normalize_media_format` to read.
    return physical[0]


# ---------------------------------------------------------------------------
# What an owner records about a copy, beside what the disc is.
#
# The fields above describe a release. These describe one copy on one shelf:
# what was paid, where, the owner's note. They are read from a column by its
# header and are not offered in the mapping step, so an export that names them
# keeps them without the wizard growing a row per field.
# ---------------------------------------------------------------------------
PERSONAL_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "purchaseDate": ("Purchase Date", "Purchased", "Date Purchased", "Aankoopdatum", "Kaufdatum"),
    "purchasePrice": ("Purchase Price", "Price Paid", "Paid", "Aankoopprijs", "Kaufpreis"),
    "purchasePlace": ("Purchase Store", "Store", "Purchased At", "Purchase Place", "Shop", "Winkel"),
    "notes": ("Notes", "Note", "Notities", "Opmerkingen", "Personal Notes"),
}

#: The key a reader puts structured values under that a flat column cannot
#: hold: lists (audio tracks), typed values (a purchase date) and the owner's
#: own fields. Never a column, so it is not offered for mapping.
IMPORT_EXTRAS_KEY = "__import"

PRICE_RE = re.compile(r"-?\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?")


def parse_price(value: Any) -> str:
    """A price as a plain decimal string, or `""` when the cell holds none."""
    raw = text(value)
    match = PRICE_RE.search(raw.replace("\u00a0", "").replace(" ", ""))
    if not match:
        return ""
    number = match.group(0)
    # The last separator followed by one or two digits is the decimal mark;
    # every other one groups thousands.
    decimal = re.search(r"[.,](\d{1,2})$", number)
    whole = number[: decimal.start()] if decimal else number
    whole = re.sub(r"[.,]", "", whole)
    if not whole.lstrip("-").isdigit():
        return ""
    return f"{whole}.{decimal.group(1)}" if decimal else whole


# ---------------------------------------------------------------------------
# CLZ Movies backup (`collectorz/data/movieinfo/movielist/movie`).
#
# Not the CSV or XML *export*, which is a table: the backup is the app's own
# record of a collection. A field is an element with a `displayname`, a list is
# an element holding several of those, and the owner's own fields sit under
# `udfs` by the uuid of their definition. Read as a table it loses every list
# (a film on two formats has no format) and everything with no column.
# ---------------------------------------------------------------------------
CLZ_LANGUAGE_CODES: dict[str, str] = {
    "arabic": "ar", "basque": "eu", "brazilian": "pt-br", "brazilian portuguese": "pt-br",
    "bulgarian": "bg", "cantonese": "yue", "catalan": "ca", "chinese": "zh", "croatian": "hr",
    "czech": "cs", "danish": "da", "dutch": "nl", "english": "en", "estonian": "et",
    "finnish": "fi", "flemish": "nl-be", "french": "fr", "german": "de", "greek": "el",
    "hebrew": "he", "hindi": "hi", "hungarian": "hu", "icelandic": "is", "indonesian": "id",
    "bahasa indonesia": "id", "italian": "it", "japanese": "ja", "kazakh": "kk", "khmer": "km",
    "korean": "ko", "latin": "la", "latvian": "lv", "lithuanian": "lt", "malay": "ms",
    "malaysian": "ms", "mandarin": "cmn", "maori": "mi", "norwegian": "no", "persian": "fa",
    "polish": "pl", "portuguese": "pt", "romanian": "ro", "russian": "ru", "serbian": "sr",
    "slovak": "sk", "slovakian": "sk", "slovenian": "sl", "spanish": "es", "swedish": "sv",
    "tamil": "ta", "telugu": "te", "thai": "th", "turkish": "tr", "ukrainian": "uk",
    "urdu": "ur", "vietnamese": "vi", "welsh": "cy", "irish": "ga", "albanian": "sq",
    "macedonian": "mk", "bengali": "bn", "punjabi": "pa", "afrikaans": "af", "tagalog": "tl",
    "filipino": "tl", "mongolian": "mn", "georgian": "ka", "armenian": "hy", "bosnian": "bs",
}
# Longest name first: "DTS-HD Master Audio" must not be read as "DTS".
CLZ_AUDIO_CODECS: tuple[tuple[str, str], ...] = (
    ("dts-hd master audio", "dts_hd_ma"),
    ("dts-hd ma", "dts_hd_ma"),
    ("dts-hd high resolution", "dts_hd_hr"),
    ("dts-hd hr", "dts_hd_hr"),
    ("dolby digital plus", "dolby_digital_plus"),
    ("dolby truehd", "dolby_truehd"),
    ("dolby digital surround", "dolby_surround"),
    ("dolby surround", "dolby_surround"),
    ("dolby digital ex", "dolby_digital_ex"),
    ("dolby digital", "dolby_digital"),
    ("lpcm", "pcm"),
    ("pcm", "pcm"),
    ("dts-es", "dts_es"),
    ("dts 96/24", "dts_96_24"),
    ("dts", "dts"),
    ("aac", "aac"),
)
CLZ_AUDIO_IMMERSIVE = {
    "dolby atmos": "dolby_atmos", "dts:x": "dts_x", "auro-3d": "auro_3d",
    "dts headphone:x": "dts_headphone_x", "dts headphone: x": "dts_headphone_x",
}
CLZ_AUDIO_TRACK_TYPES = (("commentary", "commentary"), ("descriptive audio", "audio_description"))
CLZ_AUDIO_CHANNELS = {
    "mono": "1.0", "stereo": "2.0",
    **{value: value for value in ("1.0", "2.0", "2.1", "3.0", "3.1", "4.0", "4.1", "5.0", "5.1", "6.0", "6.1", "7.0", "7.1")},
}
CLZ_SUBTITLE_TYPES = {
    "sdh": "sdh",
    "closed captioned": "closed_caption",
    "closed captions": "closed_caption",
    "foreign parts only": "forced",
    "forced": "forced",
    "commentary": "commentary",
}
CLZ_HDR_FORMATS = {"hdr": "hdr", "hdr10": "hdr10", "hdr10+": "hdr10_plus", "dolby vision": "dolby_vision", "hlg": "hlg"}
# CLZ's one `package` list covers what DiscVault keeps on two axes: the case
# the disc sits in and the cardboard around it.
CLZ_CARRIER_TYPES = {
    "keep case": "keep_case", "hd case": "keep_case", "steel case": "steelbook", "steelbook": "steelbook",
    "digipak": "digipak", "digibook": "digibook", "mediabook": "mediabook", "snap case": "other",
    "jewel case": "other", "super jewel box": "other", "custom case": "other", "metal box": "other",
    "cardboard sleeve": "paper_sleeve", "paper sleeve": "paper_sleeve",
}
CLZ_OUTER_PACKAGING = {"slip case": "slipcover", "slipcover": "slipcover", "slipbox": "slipcase", "box": "rigid_box"}
CLZ_WISHLIST_STATUSES = frozenset({"on wish list", "on order", "wish list"})
CLZ_NOT_OWNED_STATUSES = frozenset({"not in collection", "sold"})
CLZ_RATIO_RE = re.compile(r"(\d{1,2}(?:\.\d{1,3})?:\d{1,2}(?:\.\d{1,3})?)")


def clz_audio_track(name: Any) -> dict[str, Any] | str | None:
    """One CLZ audio track (`DTS-HD Master Audio 5.1 [English]`) as DiscVault keeps it.

    A track becomes structured only when every part of its name is understood:
    a language, and a codec or an immersive format, with nothing left over.
    Anything else (`Commentary [English]`, `Dolby Digital 5.1 EX [English]`)
    stays the text the owner chose, which the edit form shows as it is. A wrong
    codec is worse than an unparsed one.
    """
    raw = " ".join(text(name).split())
    raw = re.sub(r"\s*\[\s*\]$", "", raw)
    if not raw:
        return None
    match = re.match(r"^(.*?)\s*\[(.+)\]$", raw)
    if not match:
        return raw[:200]
    label, language = match.group(1).strip().casefold(), CLZ_LANGUAGE_CODES.get(match.group(2).strip().casefold())
    if not language:
        return raw[:200]
    for prefix, track_type in CLZ_AUDIO_TRACK_TYPES:
        rest = label[len(prefix):].strip()
        if label.startswith(prefix) and (not rest or rest in CLZ_AUDIO_CHANNELS):
            return {
                "languageCode": language, "codec": "", "channels": CLZ_AUDIO_CHANNELS.get(rest),
                "immersiveFormat": None, "audioTrackType": track_type,
            }
    # "EX" and "ES" come after the channels: "Dolby Digital 5.1 EX".
    for suffix, base, extended in ((" ex", "dolby digital ", "dolby digital ex "), (" es", "dts ", "dts-es ")):
        if label.startswith(base) and label.endswith(suffix):
            label = extended + label[len(base):-len(suffix)]
    if label in CLZ_AUDIO_IMMERSIVE:
        return {"languageCode": language, "codec": "", "channels": None, "immersiveFormat": CLZ_AUDIO_IMMERSIVE[label]}
    for prefix, codec in CLZ_AUDIO_CODECS:
        if label == prefix:
            return {"languageCode": language, "codec": codec, "channels": None, "immersiveFormat": None}
        if label.startswith(prefix + " "):
            channels = CLZ_AUDIO_CHANNELS.get(label[len(prefix):].strip())
            if not channels:
                return raw[:200]
            return {"languageCode": language, "codec": codec, "channels": channels, "immersiveFormat": None}
    return raw[:200]


def clz_subtitle(name: Any) -> dict[str, Any] | str | None:
    """One CLZ subtitle (`English (SDH)`) as a language and a variant."""
    raw = " ".join(text(name).split())
    if not raw:
        return None
    match = re.match(r"^(.*?)\s*\((.+)\)$", raw)
    language_name, variant = (match.group(1), match.group(2)) if match else (raw, "")
    if raw.casefold().startswith("hard of hearing "):
        language_name, variant = raw[len("hard of hearing "):], "sdh"
    language = CLZ_LANGUAGE_CODES.get(language_name.strip().casefold())
    subtitle_type = CLZ_SUBTITLE_TYPES.get(variant.strip().casefold()) if variant else "full"
    if not language or not subtitle_type:
        return raw[:200]
    return {"languageCode": language, "subtitleType": subtitle_type}


def clz_region(name: Any) -> str:
    value = re.sub(r"^region\s+", "", text(name), flags=re.IGNORECASE).strip().upper()
    if value in {"FREE", "ALL", "0"}:
        return "FREE"
    return value if value in {"A", "B", "C", "1", "2", "3", "4", "5", "6", "7", "8"} else ""


def clz_screen_ratio(name: Any) -> str:
    match = CLZ_RATIO_RE.search(text(name))
    return match.group(1) if match else ""


def clz_date(element: ET.Element | None) -> str:
    """A CLZ date element as ISO text; a date without a month is a year only."""
    if element is None:
        return ""
    year = text(element.findtext("year/displayname") or element.findtext("year"))
    month, day = text(element.findtext("month")), text(element.findtext("day"))
    if not year.isdigit():
        return ""
    if month.isdigit():
        return build_date(int(year), int(month), int(day) if day.isdigit() else 1)
    return year


def clz_day(element: ET.Element | None) -> str:
    """A CLZ date as a whole day, for a column that holds a date and nothing less.

    A purchase the owner dated to a year alone is kept as 1 January of that
    year, and one dated to a month as its first day, rather than dropped: the
    year is what a spending overview groups by first.
    """
    value = clz_date(element)
    return build_date(int(value), 1, 1) if len(value) == 4 else value


#: CLZ's role codes, as the jobs a cast or crew line can have here.
CLZ_CREDIT_JOBS = {
    "dfactor": "actor",
    "dfdirector": "director",
    "dfwriter": "writer",
    "dfproducer": "producer",
    "dfcamera": "camera",
    "dfmusic": "composer",
    "dfeditor": "editing",
}


def clz_credits(movie: ET.Element) -> list[dict[str, str]]:
    """The cast and crew the owner's file lists for one entry, in its order.

    A role this server has no job for is left out, as a line could not show it.
    """
    credits: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for member in [*movie.findall("cast/star"), *movie.findall("crew/crewmember")]:
        name = " ".join(text(member.findtext("person/displayname")).split())
        job = CLZ_CREDIT_JOBS.get(text(member.findtext("roleid") or member.findtext("role")).casefold())
        if not name or not job or (job, name.casefold()) in seen:
            continue
        seen.add((job, name.casefold()))
        line = {"job": job, "name": name[:300]}
        character = " ".join(text(member.findtext("character")).split())
        if character and job == "actor":
            line["character"] = character[:500]
        credits.append(line)
    return credits[:200]


def clz_names(element: ET.Element, path: str) -> list[str]:
    """The display names of a CLZ list, in the owner's order, each once."""
    names: list[str] = []
    for entry in element.findall(path):
        name = text(entry.findtext("displayname") or entry.text)
        if name and name not in names:
            names.append(name)
    return names


def clz_custom_field_key(name: str, taken: set[str]) -> str:
    """A custom-field key for a CLZ field name, unique within the file."""
    base = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
    if not base or not base[0].isalpha():
        base = f"clz_{base}".strip("_")
    base = base[:44]
    key, counter = base, 2
    while key in taken:
        key, counter = f"{base}_{counter}", counter + 1
    taken.add(key)
    return key


# My Movies writes `Audio Tracks` and `Subtitles` as two header columns and one
# data field, so every later value lands one column early (the release date
# under `Cover Type`). When the header has that pair and a row is exactly one
# field short, the missing `Subtitles` field is put back.
SHORT_ROW_REPAIR_PAIRS: tuple[tuple[str, str], ...] = (("audiotracks", "subtitles"),)


def repair_short_row(header: list[str], values: list[str]) -> list[str]:
    if len(values) != len(header) - 1:
        return values
    collapsed = [_collapse_key(name) for name in header]
    for first, second in SHORT_ROW_REPAIR_PAIRS:
        for position in range(len(collapsed) - 1):
            if collapsed[position] == first and collapsed[position + 1] == second:
                return [*values[: position + 1], "", *values[position + 1 :]]
    return values


class CollectionImportPlugin:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.plugin_id = config["id"]
        self.name = config["name"]
        self.default_path = config["defaultPath"]
        self.source_kind = config["sourceKind"]
        self.aliases = config["aliases"]
        self.default_format = config.get("defaultFormat", "")
        self.recognition = config.get("recognition") if isinstance(config.get("recognition"), dict) else {}
        # Normalization policy. The two title rules are on by default because a
        # trailing format token and a "Trilogy" title mean the same thing in any
        # export; a source whose titles genuinely contain them can opt out.
        # The date rule is opt-in: only the source itself knows whether its date
        # column describes the film or the disc.
        self.normalize_title_formats = config.get("normalizeTitleFormats", True) is not False
        self.detect_box_sets_from_title = config.get("detectBoxSetsFromTitle", True) is not False
        self.release_date_is_edition_date = bool(config.get("releaseDateIsEditionDate", False))
        # Per-source reading rules. Each is declared by the source and
        # implemented once, here: a plugin never carries its own variant.
        #   slashDatesAreMonthFirst  `7/10/2018` is July 10th.
        #   formatIsList             the format column lists every carrier in
        #                            the box, digital copies included.
        #   exclusiveAliasFields     fields read from the source's own aliases
        #                            only, never from COMMON_ALIASES -- for
        #                            columns this source has and DiscVault does
        #                            not import from it.
        #   excludedAliases          per field, shared aliases that must not be
        #                            read for it, because in this source that
        #                            header holds something else (`Media Type`
        #                            is "Movie", not a disc format).
        #   notOwned                 the column and the values that mark a row
        #                            as a wish rather than a disc on the shelf;
        #                            `leftOutValues` marks a disc that is gone
        #                            (sold), which is neither.
        self.slash_dates_are_month_first = bool(config.get("slashDatesAreMonthFirst", False))
        self.format_is_list = bool(config.get("formatIsList", False))
        self.exclusive_alias_fields = frozenset(text(field) for field in config.get("exclusiveAliasFields") or ())
        excluded = config.get("excludedAliases") if isinstance(config.get("excludedAliases"), dict) else {}
        self.excluded_aliases = {
            text(field): frozenset(_collapse_key(alias) for alias in aliases or ())
            for field, aliases in excluded.items()
        }
        not_owned = config.get("notOwned") if isinstance(config.get("notOwned"), dict) else {}
        self.not_owned_aliases = tuple(text(alias) for alias in not_owned.get("aliases") or () if text(alias))
        self.not_owned_values = frozenset(text(item).casefold() for item in not_owned.get("values") or () if text(item))
        self.left_out_values = frozenset(text(item).casefold() for item in not_owned.get("leftOutValues") or () if text(item))

    def settings(self, context: dict[str, Any] | None) -> dict[str, Any]:
        return (context or {}).get("settings") or {}

    def source_path(self, payload: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> Path:
        payload = payload or {}
        configured = (
            payload.get("sourcePath")
            or payload.get("source_path")
            or payload.get("file")
            or payload.get("path")
            or self.settings(context).get("sourcePath")
            or os.environ.get(f"{self.plugin_id.upper()}_IMPORT_PATH")
            or self.default_path
        )
        return Path(str(configured)).expanduser()

    def column_mapping(self, payload: dict[str, Any] | None = None) -> dict[str, str]:
        raw = (payload or {}).get("columnMapping") or (payload or {}).get("column_mapping") or {}
        if not isinstance(raw, dict):
            return {}
        return {str(key): text(value) for key, value in raw.items() if text(value)}

    def field_aliases(self, field: str) -> tuple[str, ...]:
        if field in self.exclusive_alias_fields:
            return tuple(text(alias) for alias in self.aliases.get(field, ()) if text(alias))
        excluded = self.excluded_aliases.get(field) or frozenset()
        merged = merge_aliases(field, self.aliases.get(field, ()))
        if not excluded:
            return merged
        return tuple(alias for alias in merged if _collapse_key(alias) not in excluded)

    def row_is_not_owned(self, row: dict[str, Any]) -> bool:
        """True for a wishlist row: something the owner wants, not something owned."""
        if not self.not_owned_aliases or not self.not_owned_values:
            return False
        return text(first_value(row, self.not_owned_aliases)).casefold() in self.not_owned_values

    def row_is_left_out(self, row: dict[str, Any]) -> bool:
        """True for a row about a disc that is gone: neither owned nor wanted."""
        if not self.not_owned_aliases or not self.left_out_values:
            return False
        return text(first_value(row, self.not_owned_aliases)).casefold() in self.left_out_values

    def product_identifiers(
        self,
        row: dict[str, Any],
        aliases: dict[str, tuple[str, ...]],
        column_mapping: dict[str, str],
        *,
        barcode: str = "",
    ) -> list[dict[str, str]]:
        """Every product code in the row, each under its own type.

        `barcode` answers "which film is this scan?" and can hold exactly one
        value, so an export listing a UPC *and* an EAN *and* an ASIN loses two
        of the three the moment it is read as a single barcode. They are not
        alternatives: they are the codes one pressing is genuinely sold under,
        and MovieVault models all five.

        The scanned barcode is emitted here too, classified by digit count, so
        the resolving column and the descriptive rows cannot disagree about a
        value the file stated once — the same reason migration 069 backfills it.

        Values are reported as the file wrote them. Validity is decided on
        write, by the same validator the manual edit surface uses: a file must
        not be able to store what a person could not type.
        """
        entries: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def add(identifier_type: str, value: Any) -> None:
            cleaned = text(value)
            if not cleaned:
                return
            if identifier_type in SCANNABLE_IDENTIFIER_TYPES:
                # The column header states a type; the digits decide it. Export
                # headers are loose — Blu-ray.com files a zero-padded UPC-A under
                # "EAN" — while DiscVault derives the type from the symbology, so
                # trusting the header would store a value under a type its own
                # validator rejects, and drop it on write. A value whose shape
                # says nothing keeps the header's type and is left to the writer.
                cleaned = classify_scannable_identifier(cleaned) or (identifier_type, cleaned)
                identifier_type, cleaned = cleaned
            key = (identifier_type, cleaned.casefold())
            if key in seen:
                return
            seen.add(key)
            entries.append({"type": identifier_type, "value": cleaned})

        for field, identifier_type in PRODUCT_IDENTIFIER_FIELDS:
            add(identifier_type, mapped_value(row, aliases[field], column_mapping.get(field)))
        add("ean", barcode)
        return entries

    def files(self, source_path: Path) -> list[Path]:
        if source_path.is_file() and source_path.suffix.lower() in SUPPORTED_EXTENSIONS:
            return [source_path]
        if not source_path.exists() or not source_path.is_dir():
            return []
        return sorted(
            item
            for item in source_path.rglob("*")
            if item.is_file() and item.suffix.lower() in SUPPORTED_EXTENSIONS
        )

    def digest(self, files: list[Path]) -> str | None:
        if not files:
            return None
        hasher = hashlib.sha256()
        for path in files:
            hasher.update(str(path).encode("utf-8"))
            hasher.update(str(path.stat().st_size).encode("utf-8"))
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    hasher.update(chunk)
        return hasher.hexdigest()

    def read_rows(self, path: Path) -> list[dict[str, Any]]:
        suffix = path.suffix.lower()
        if suffix in {".csv", ".tsv"}:
            return self.read_csv(path, delimiter="\t" if suffix == ".tsv" else None)
        if suffix == ".json":
            return self.read_json(path)
        if suffix == ".xml":
            return self.read_xml(path)
        return []

    def read_csv(self, path: Path, delimiter: str | None = None) -> list[dict[str, Any]]:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            sample = handle.read(4096)
            handle.seek(0)
            if delimiter is not None:
                dialect = csv.excel_tab if delimiter == "\t" else csv.excel
            else:
                dialect = _sniff_csv_dialect(sample)
            reader = csv.reader(
                handle,
                dialect=dialect,
                delimiter=delimiter or dialect.delimiter,
                doublequote=True,
            )
            header: list[str] | None = None
            rows: list[dict[str, Any]] = []
            for values in reader:
                if not any(text(value) for value in values):
                    continue
                if header is None:
                    # Stripped: iCollect writes ` Collection/Wishlist` with a
                    # leading space, and a header nobody can type is a column
                    # nobody can map.
                    header = [text(name) for name in values]
                    continue
                values = repair_short_row(header, values)
                rows.append(
                    {
                        name: (values[position] if position < len(values) else None)
                        for position, name in enumerate(header)
                        if name
                    }
                )
            return rows

    def read_json(self, path: Path) -> list[dict[str, Any]]:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("movies", "items", "collection", "results", "data"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            return [data]
        return []

    def read_xml(self, path: Path) -> list[dict[str, Any]]:
        root = ET.parse(path).getroot()
        if xml_local_name(root).casefold() == "collectorz" and root.find(".//movielist/movie") is not None:
            return self.read_clz_backup(root)
        candidates = []
        for element in root.iter():
            tag = xml_local_name(element).casefold()
            if tag not in {"movie", "title", "item", "entry", "film"}:
                continue
            row: dict[str, Any] = {key: value for key, value in element.attrib.items()}
            for child in list(element):
                key = xml_local_name(child)
                value = xml_scalar_text(child)
                if value:
                    row[key] = value
                    if not text(child.text):
                        for nested_key in xml_single_child_keys(child):
                            row.setdefault(nested_key, value)
            if row:
                candidates.append(row)
        return candidates

    def read_clz_backup(self, root: ET.Element) -> list[dict[str, Any]]:
        """Every entry of a CLZ Movies backup, as a row plus what a row cannot hold.

        The scalar values get the headers of CLZ's own export, so the rest of
        the reader treats the row as it treats that export. Lists, dates, the
        purchase and the owner's own fields go under `IMPORT_EXTRAS_KEY`.
        """
        definitions: dict[str, dict[str, Any]] = {}
        custom_by_row: list[dict[str, Any]] = []
        taken: set[str] = set()
        for definition in root.findall(".//udfdefinitions/*"):
            uuid, name = text(definition.get("uuid")), text(definition.get("name"))
            if not uuid or not name:
                continue
            storage, control = text(definition.get("storage")).casefold(), text(definition.get("control")).casefold()
            if storage == "boolean":
                field_type = "boolean"
            elif storage in {"decimal", "integer", "number"}:
                field_type = "currency" if control == "currency" else "number"
            elif storage == "multivalue":
                # A checklist or a tag list: several of the field's own values.
                field_type = "multiselect"
            elif storage == "date":
                field_type = "date"
            elif storage == "singlevalue":
                field_type = "select"
            else:
                field_type = "text"
            definitions[uuid] = {
                "key": clz_custom_field_key(name, taken),
                "name": name[:80],
                "fieldType": field_type,
                "values": [],
                "source": f"clz:{control or storage}",
            }
        rows: list[dict[str, Any]] = []
        for movie in root.findall(".//movielist/movie"):
            formats = clz_names(movie, "formats/format")
            release_year = text(movie.findtext("releasedate/year/displayname"))
            release_date = clz_date(movie.find("releasedate"))
            imdb = text(movie.findtext("imdburl")) or text(movie.findtext("imdbnr"))
            if imdb.isdigit():
                imdb = f"tt{int(imdb):07d}"
            status = text(movie.findtext("collectionstatus"))
            row: dict[str, Any] = {
                "CLZ ID": text(movie.findtext("hash")).strip("{}").lower(),
                "Title": text(movie.findtext("title")),
                "Original Title": text(movie.findtext("originaltitle")),
                "Year": release_year,
                "Release Date": release_date if len(release_date) > 4 else "",
                "Barcode": text(movie.findtext("upc")),
                "Format": resolve_format_list(", ".join(formats)) if len(formats) > 1 else "".join(formats),
                "Edition": text(movie.findtext("edition/displayname")),
                "Country": text(movie.findtext("country/displayname")),
                "Language": text(movie.findtext("language/displayname")),
                "Plot": text(movie.findtext("plot")),
                "Runtime": text(movie.findtext("runtime")),
                "IMDb URL": imdb,
                "Cover": text(movie.findtext("coverfront")) or text(movie.findtext("coverfrontdefault")),
                "Nr Discs": text(movie.findtext("nrdiscs")),
                "Collection": text(movie.findtext("collection/displayname")),
                "Box Set": text(movie.findtext("boxset/displayname")),
                "Collection Status": status,
            }
            technical: dict[str, Any] = {}
            audio = [track for track in (clz_audio_track(name) for name in clz_names(movie, "audiotracks/audiotrack")) if track]
            subtitles = [entry for entry in (clz_subtitle(name) for name in clz_names(movie, "subtitles/subtitle")) if entry]
            regions = [region for region in (clz_region(name) for name in clz_names(movie, "regions/region")) if region]
            ratios = [ratio for ratio in (clz_screen_ratio(name) for name in clz_names(movie, "screenratios/screenratio")) if ratio]
            hdr = [
                CLZ_HDR_FORMATS[name.casefold()]
                for name in clz_names(movie, "hdrs/hdr")
                if name.casefold() in CLZ_HDR_FORMATS
            ]
            package = text(movie.findtext("package/displayname")).replace("\u2122", "").strip().casefold()
            audience = text(movie.findtext("audiencerating/displayname"))
            audience_region = text(movie.findtext("audiencerating/region")).upper()
            if audio:
                technical["audioTracks"] = audio[:50]
            if subtitles:
                technical["subtitles"] = subtitles[:50]
            if regions:
                technical["regions"] = list(dict.fromkeys(regions))
            if ratios:
                technical["screenRatios"] = list(dict.fromkeys(ratios))[:8]
            if hdr:
                technical["hdr"] = list(dict.fromkeys(hdr))
            if package in CLZ_CARRIER_TYPES:
                technical["carrierType"] = CLZ_CARRIER_TYPES[package]
            if package in CLZ_OUTER_PACKAGING:
                technical["outerPackaging"] = [CLZ_OUTER_PACKAGING[package]]
            if audience and re.fullmatch(r"[A-Z]{2}", audience_region):
                rating = audience.split(" - ", 1)[1].strip() if " - " in audience else audience
                if rating:
                    technical["contentRatings"] = {audience_region: rating[:24]}
            watched: list[str] = []
            for seen in movie.findall("seenhistory/seendate"):
                seen_date = clz_day(seen.find("date"))
                if seen_date and seen_date not in watched:
                    watched.append(seen_date)
            custom: dict[str, str] = {}
            for field in movie.findall("udfs/udf"):
                definition = definitions.get(text(field.get("uuid")))
                if definition is None:
                    continue
                values = [text(value.text) for value in field.iter("value") if text(value.text)]
                if not values:
                    continue
                if definition["fieldType"] == "boolean":
                    value = "true" if values[0].casefold() in {"1", "yes", "true"} else "false"
                elif definition["fieldType"] == "multiselect":
                    value = list(dict.fromkeys(values))
                    definition["values"].extend(item for item in value if item not in definition["values"])
                else:
                    value = ", ".join(dict.fromkeys(values))
                    if definition["fieldType"] == "select" and value not in definition["values"]:
                        definition["values"].append(value)
                custom[definition["key"]] = value
            try:
                rating_value = float(text(movie.findtext("myrating")) or 0)
            except ValueError:
                rating_value = 0.0
            custom_by_row.append(custom)
            extras: dict[str, Any] = {
                "distinctEntry": True,
                "sortTitle": text(movie.findtext("sorttitle")),
                "editionReleaseDate": clz_date(movie.find("mediareleasedate")),
                "purchaseDate": clz_day(movie.find("purchasedate")),
                "purchasePrice": parse_price(movie.findtext("purchaseprice")),
                "purchasePlace": text(movie.findtext("store/displayname")),
                "notes": text(movie.findtext("notes")),
                "location": text(movie.findtext("location/displayname")),
                "tags": clz_names(movie, "tags/tag"),
                "watchedDates": watched,
                # CLZ rates out of ten, as DiscVault does. Zero is "not rated".
                "userRating": rating_value if 0 < rating_value <= 10 else None,
                "mediaType": "tv" if text(movie.find("istvseries").get("boolvalue") if movie.find("istvseries") is not None else "") == "1" else "",
                "boxSetBarcode": text(movie.findtext("boxset/upc")),
                "ownership": (
                    "wishlist"
                    if status.casefold() in CLZ_WISHLIST_STATUSES
                    else "not_owned"
                    if status.casefold() in CLZ_NOT_OWNED_STATUSES
                    else ""
                ),
                "technical": technical,
                "customFields": custom,
                "credits": clz_credits(movie),
            }
            row[IMPORT_EXTRAS_KEY] = {key: value for key, value in extras.items() if value not in (None, "", [], {})}
            rows.append({key: value for key, value in row.items() if value not in (None, "", [], {})})
        self.last_custom_field_definitions = [
            {
                "key": definition["key"],
                "name": definition["name"],
                # A choice list DiscVault cannot hold (too many values) is text.
                "fieldType": "text"
                if definition["fieldType"] in {"select", "multiselect"} and not 0 < len(definition["values"]) <= 100
                else definition["fieldType"],
                "options": definition["values"] if definition["fieldType"] in {"select", "multiselect"} else [],
                "source": definition["source"],
            }
            for definition in definitions.values()
        ]
        as_text = set()
        for definition in self.last_custom_field_definitions:
            if definition["fieldType"] not in {"select", "multiselect"}:
                definition["options"] = []
                as_text.add(definition["key"])
        # A list of values for a field that became text is that text.
        for custom in custom_by_row:
            for key, value in custom.items():
                if key in as_text and isinstance(value, list):
                    custom[key] = ", ".join(value)
        return rows

    def normalize_row(
        self,
        row: dict[str, Any],
        source_file: Path,
        index: int,
        column_mapping: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        column_mapping = column_mapping or {}
        aliases = {field: self.field_aliases(field) for field in IMPORT_FIELDS}
        source_title = text(mapped_value(row, aliases["title"], column_mapping.get("title")))
        if not source_title:
            return {}
        title, title_format = (
            split_title_format_token(source_title) if self.normalize_title_formats else (source_title, "")
        )
        barcode = text(mapped_value(row, aliases["barcode"], column_mapping.get("barcode")))
        damaged_barcode = is_spreadsheet_damaged_number(barcode)
        if damaged_barcode:
            barcode = ""
        product_identifiers = [
            entry
            for entry in self.product_identifiers(row, aliases, column_mapping, barcode=barcode)
            if not is_spreadsheet_damaged_number(entry.get("value"))
        ]
        explicit_format = text(mapped_value(row, aliases["format"], column_mapping.get("format")))
        if self.format_is_list:
            explicit_format = resolve_format_list(explicit_format)
        # A format named by the source's own column always wins; the title token
        # only beats the plugin's static default (e.g. Blu-ray.com's "Blu-ray").
        media_format = explicit_format or title_format or self.default_format
        disc_count = sum_disc_counts(row, aliases["discCount"], column_mapping.get("discCount"))
        poster = text(mapped_value(row, aliases["poster"], column_mapping.get("poster")))
        backdrop = text(mapped_value(row, aliases["backdrop"], column_mapping.get("backdrop")))
        source_url = text(mapped_value(row, aliases["sourceUrl"], column_mapping.get("sourceUrl")))
        collection_title = text(mapped_value(row, aliases["collection"], column_mapping.get("collectionTitle")))
        box_set_title = text(mapped_value(row, aliases["boxSet"], column_mapping.get("boxSetTitle")))
        member_titles = split_member_titles(mapped_value(row, aliases["boxSetMembers"], column_mapping.get("boxSetMembers")))
        is_box_set = bool_value(mapped_value(row, aliases["isBoxSet"], column_mapping.get("isBoxSet")), default=bool(member_titles))
        verified = bool_value(mapped_value(row, aliases["verified"], column_mapping.get("verified")), default=False)
        # Exports that carry no box-set column at all (Blu-ray.com) would import
        # a nine-disc trilogy as a single film. The title phrase is then the only
        # evidence there is, so use it — as a candidate: without member titles
        # the proposal is never auto-importable and lands in the review queue.
        box_set_phrase = ""
        if not is_box_set and self.detect_box_sets_from_title:
            box_set_phrase = detect_box_set_title(title, disc_count)
            is_box_set = bool(box_set_phrase)
        if is_box_set and not box_set_title:
            box_set_title = title
        vault_title = text(mapped_value(row, aliases["vault"], column_mapping.get("vaultTitle")))
        imdb_id = extract_imdb_id(mapped_value(row, aliases["imdbId"], column_mapping.get("imdbId")))
        tmdb_id = extract_tmdb_id(mapped_value(row, aliases["tmdbId"], column_mapping.get("tmdbId")))
        raw_year = mapped_value(row, aliases["year"], column_mapping.get("year"))
        raw_release_date = mapped_value(row, aliases["releaseDate"], column_mapping.get("releaseDate"))
        release_date = parse_release_date(raw_release_date, slash_month_first=self.slash_dates_are_month_first)
        # For shop exports the date column is the *disc* release date, not the
        # film's. Deriving the film year from it dates Basic Instinct (1992) to
        # 2023, the year StudioCanal pressed the 4K disc, and then every
        # metadata lookup searches for a film that does not exist. Such a source
        # only supplies a year when it has a real year column; the disc date is
        # kept separately as edition data.
        if self.release_date_is_edition_date:
            year = parse_year(raw_year)
            edition_release_date = release_date
            release_date = ""
        else:
            year = parse_year(raw_year) or parse_year(raw_release_date)
            edition_release_date = ""
        file_id = text(mapped_value(row, aliases["externalId"], column_mapping.get("externalId")))
        movie = {
            "externalId": file_id or f"{source_file.name}:{index}",
            # Bookkeeping: an id the file wrote names an entry of the owner's;
            # one made up from the row number names nothing.
            "externalIdSource": "column" if file_id else "row",
            "title": title,
            "sourceTitle": source_title if source_title != title else "",
            "originalTitle": text(mapped_value(row, aliases["originalTitle"], column_mapping.get("originalTitle"))),
            "year": year,
            "releaseDate": release_date,
            "editionReleaseDate": edition_release_date,
            "editionReleaseYear": parse_year(edition_release_date),
            "barcode": barcode,
            "productIdentifiers": product_identifiers,
            "format": media_format,
            # Bookkeeping for the import report, never written to a film: which
            # rows got their format from a guess, and which lost a barcode.
            "formatSource": "column" if explicit_format else "title" if title_format else "default" if media_format else "none",
            "barcodeDropped": "spreadsheet_damaged" if damaged_barcode else "",
            "discCount": disc_count,
            "edition": text(mapped_value(row, aliases["edition"], column_mapping.get("edition"))),
            "country": text(mapped_value(row, aliases["country"], column_mapping.get("country"))),
            "language": text(mapped_value(row, aliases["language"], column_mapping.get("language"))),
            "overview": text(mapped_value(row, aliases["overview"], column_mapping.get("overview"))),
            "runtimeMinutes": parse_runtime(mapped_value(row, aliases["runtime"], column_mapping.get("runtime"))),
            "rating": text(mapped_value(row, aliases["rating"], column_mapping.get("rating"))),
            "director": text(mapped_value(row, aliases["director"], column_mapping.get("director"))),
            "actor": text(mapped_value(row, aliases["actor"], column_mapping.get("actor"))),
            # Genre is intentionally not carried through: genres are
            # read-only and sourced only from TMDB (see next_genres.py), so
            # imports never write a genre value even when the source file
            # has a Genre column.
            "imdbId": imdb_id,
            "tmdbId": tmdb_id,
            "posterUrl": poster if is_url(poster) else "",
            "backdropUrl": backdrop if is_url(backdrop) else "",
            "sourceUrl": source_url if is_url(source_url) else "",
            "sourceFile": str(source_file),
            "sourceProvider": self.plugin_id,
            "collectionTitle": collection_title,
            "boxSetTitle": box_set_title,
            "vaultTitle": vault_title,
        }
        if is_box_set:
            members = [
                {
                    "title": member_title,
                    "format": media_format,
                    "source": self.name,
                    "sourceProvider": self.plugin_id,
                    "memberConfidence": "file_explicit" if verified else "needs_member_confirmation",
                    "sortOrder": member_index,
                    "sort_order": member_index,
                }
                for member_index, member_title in enumerate(member_titles, start=1)
            ]
            evidence = {
                "barcodeMatch": bool(barcode),
                "entityType": "box_set",
                "memberSource": "import_file",
                "memberConfidence": "file_explicit" if verified and members else "needs_member_confirmation",
                "memberCount": len(members),
                "membersAreExplicit": bool(members),
                "detectedWithoutMembers": not bool(members),
                "format": media_format,
                "sourceRef": f"{source_file.name}:{index}",
            }
            if box_set_phrase:
                # Record *why* the row was called a box set: a reviewer confirming
                # the proposal can see it came from the title, not from the file.
                evidence["detectionSource"] = "title_phrase"
                evidence["detectionPhrase"] = box_set_phrase
                if disc_count is not None:
                    evidence["discCount"] = disc_count
            proposal = {
                "title": box_set_title or title,
                "name": box_set_title or title,
                "provider": self.plugin_id,
                "source": self.name,
                "sourceRef": f"{source_file.name}:{index}",
                "barcode": barcode,
                "year": year,
                "format": media_format,
                "members": members,
                "movies": members,
                "memberCount": len(members),
                "member_count": len(members),
                "memberSource": evidence["memberSource"],
                "member_source": evidence["memberSource"],
                "memberConfidence": evidence["memberConfidence"],
                "member_confidence": evidence["memberConfidence"],
                "membersAreExplicit": evidence["membersAreExplicit"],
                "members_are_explicit": evidence["membersAreExplicit"],
                "detectedWithoutMembers": evidence["detectedWithoutMembers"],
                "detected_without_members": evidence["detectedWithoutMembers"],
                "boxSetEvidence": evidence,
                "box_set_evidence": evidence,
            }
            movie.update(
                {
                    "itemType": "box_set",
                    "entityType": "box_set",
                    "isBoxSet": True,
                    "verified": verified,
                    "boxSetMemberTitles": member_titles,
                    "boxSetMembers": members,
                    "boxSetProposal": {key: value for key, value in proposal.items() if value not in (None, "", [], {})},
                    "containers": [
                        {
                            "containerType": "box_set",
                            "title": box_set_title or title,
                            "barcode": barcode,
                            "format": media_format,
                            "memberCount": len(members),
                            "membersAreExplicit": bool(members),
                        }
                    ],
                }
            )
        watched_at = text(mapped_value(row, aliases["watchedAt"], column_mapping.get("watchedAt")))
        watchlisted = bool_value(mapped_value(row, aliases["watchlisted"], column_mapping.get("watchlisted")), default=False)
        tags = text(mapped_value(row, aliases["tags"], column_mapping.get("tags")))
        if isinstance(row.get(IMPORT_EXTRAS_KEY), dict):
            # A reader that hands over the owner's tags as a list has already
            # said which they are; the status column beside them is not one.
            tags = ""
        if watched_at or watchlisted or tags:
            movie["personal"] = {
                "watchedAt": watched_at,
                "watchlisted": watchlisted,
                "tags": [item.strip() for item in tags.replace(";", ",").split(",") if item.strip()],
            }
        # Instance-defined fields the owner mapped a column to. Carried as the
        # raw cell text: what "12" or "yes" means depends on the field's
        # declared type, and only the backend holds the definitions. Typing it
        # here would mean guessing, and guessing wrong silently.
        #
        # No aliases, unlike every field above: a custom field is named by the
        # owner at runtime, so there is no vocabulary to auto-detect it from.
        # It is mapped explicitly or not at all.
        custom_fields = {}
        for target, column in (column_mapping or {}).items():
            field_key = custom_field_mapping_key(target)
            if not field_key:
                continue
            value = text(mapped_value(row, (), column))
            if value:
                custom_fields[field_key] = value
        # What a reader found that no column holds, and what the owner recorded
        # about this copy. A reader's typed value wins over a column's text.
        extras = row.get(IMPORT_EXTRAS_KEY) if isinstance(row.get(IMPORT_EXTRAS_KEY), dict) else {}
        for key, value in (extras.get("customFields") or {}).items():
            if not CUSTOM_FIELD_KEY_RE.match(text(key)):
                continue
            if isinstance(value, list):
                # Several values of one field (a reader's multiple choice).
                value = [text(item) for item in value if text(item)]
            else:
                value = text(value)
            if value:
                custom_fields.setdefault(text(key), value)
        if custom_fields:
            movie["customFields"] = custom_fields
        if isinstance(extras.get("credits"), list) and extras["credits"]:
            movie["credits"] = extras["credits"]
        personal_columns = {
            field: text(first_value(row, field_aliases)) for field, field_aliases in PERSONAL_FIELD_ALIASES.items()
        }
        movie["purchaseDate"] = text(extras.get("purchaseDate")) or parse_release_date(
            personal_columns["purchaseDate"], slash_month_first=self.slash_dates_are_month_first
        )
        movie["purchasePrice"] = text(extras.get("purchasePrice")) or parse_price(personal_columns["purchasePrice"])
        movie["purchasePlace"] = text(extras.get("purchasePlace")) or personal_columns["purchasePlace"]
        movie["notes"] = text(extras.get("notes")) or personal_columns["notes"]
        for key in ("sortTitle", "location", "mediaType", "ownership"):
            movie[key] = text(extras.get(key))
        if text(extras.get("editionReleaseDate")):
            movie["editionReleaseDate"] = text(extras.get("editionReleaseDate"))
            movie["editionReleaseYear"] = parse_year(movie["editionReleaseDate"])
        if extras.get("userRating"):
            movie["userRating"] = extras.get("userRating")
        if isinstance(extras.get("technical"), dict):
            movie["technical"] = extras["technical"]
        extra_tags = [text(tag) for tag in extras.get("tags") or [] if text(tag)]
        watched_dates = [text(day) for day in extras.get("watchedDates") or [] if text(day)]
        if extra_tags or watched_dates:
            personal = movie.setdefault("personal", {"watchedAt": "", "watchlisted": False, "tags": []})
            personal["tags"] = list(dict.fromkeys([*(personal.get("tags") or []), *extra_tags]))
            if watched_dates:
                personal["watchedDates"] = watched_dates
                personal["watchedAt"] = personal.get("watchedAt") or watched_dates[-1]
        # The barcode on a box is the box's. A row that names its box and
        # carries that same code is a film inside it, not a second thing with
        # that barcode (section 15).
        box_barcode = text(extras.get("boxSetBarcode"))
        if box_barcode and box_set_title and not is_box_set:
            movie["boxSetBarcode"] = box_barcode
            if box_barcode == barcode:
                self.drop_item_barcode(movie, barcode)
                movie["barcodeShared"] = "box_set"
        if extras.get("distinctEntry") and file_id:
            # The reader vouches that every entry is a copy of its own: two
            # entries with one barcode are two discs the owner has.
            movie["distinctEntry"] = True
        return {key: value for key, value in movie.items() if value not in (None, "", [], {})}

    def load_items(
        self,
        source_path: Path,
        column_mapping: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str], list[Path], list[str]]:
        warnings: list[str] = []
        items: list[dict[str, Any]] = []
        files = self.files(source_path)
        columns: list[str] = []
        seen_columns: set[str] = set()
        # The first row with each identity, for the report: "the same as row 12".
        seen: dict[tuple[str, ...], dict[str, Any]] = {}
        # Rows the file holds that do not become films, by reason. A report that
        # says "done" while rows were left out is the failure this product has
        # hit before, so every row that is dropped here is counted -- and named,
        # in `last_row_report`, so a person can find it in their own file.
        self.last_skipped = {"notOwned": 0, "noTitle": 0, "duplicate": 0, "notInCollection": 0}
        # Rows that are a wish, kept so the import can put them on the wishlist
        # instead of dropping what the owner wrote down.
        self.last_wishlist: list[dict[str, Any]] = []
        # The owner's own fields a reader found defined in the file.
        self.last_custom_field_definitions: list[dict[str, Any]] = []
        self.last_row_report: list[dict[str, Any]] = []
        self.last_shared_barcodes = {"toBoxSet": 0, "leftOut": 0}
        for path in files:
            try:
                rows = self.read_rows(path)
            except Exception as exc:
                warnings.append(f"{path}: {exc}")
                continue
            title_aliases = self.field_aliases("title")
            for index, row in enumerate(rows, start=1):
                for key in row.keys():
                    column = text(key)
                    if column == IMPORT_EXTRAS_KEY:
                        continue
                    if column and column not in seen_columns:
                        seen_columns.add(column)
                        columns.append(column)
                extras = row.get(IMPORT_EXTRAS_KEY) if isinstance(row.get(IMPORT_EXTRAS_KEY), dict) else {}
                ownership = text(extras.get("ownership"))
                if ownership == "not_owned" or self.row_is_left_out(row):
                    # Neither on the shelf nor wanted: a title the owner only
                    # keeps a record of. It is named in the report.
                    self.last_skipped["notInCollection"] += 1
                    self.report_row(
                        "not_in_collection", path, index, text(mapped_value(row, title_aliases, (column_mapping or {}).get("title")))
                    )
                    continue
                if ownership == "wishlist" or self.row_is_not_owned(row):
                    self.last_skipped["notOwned"] += 1
                    self.report_row(
                        "wishlist", path, index, text(mapped_value(row, title_aliases, (column_mapping or {}).get("title")))
                    )
                    wish = self.normalize_row(row, path, index, column_mapping)
                    if wish:
                        self.last_wishlist.append(
                            {
                                key: wish[key]
                                for key in ("title", "year", "barcode", "format", "posterUrl", "notes", "imdbId", "tmdbId", "externalId")
                                if wish.get(key)
                            }
                        )
                    continue
                item = self.normalize_row(row, path, index, column_mapping)
                if not item:
                    self.last_skipped["noTitle"] += 1
                    self.report_row("no_title", path, index, "")
                    continue
                key = self.row_identity(item)
                first = seen.get(key)
                if first is not None:
                    self.last_skipped["duplicate"] += 1
                    self.report_row("duplicate", path, index, text(item.get("title")), same_as=first)
                    continue
                seen[key] = {"file": path.name, "row": index}
                item["sourceRow"] = index
                items.append(item)
        self.resolve_shared_barcodes(items)
        return items, warnings, files, columns

    #: Rows named in a report. The counts beside it are always complete.
    ROW_REPORT_LIMIT = 2000

    def report_row(
        self,
        reason: str,
        path: Path,
        index: int,
        title: str,
        *,
        same_as: dict[str, Any] | None = None,
    ) -> None:
        if len(self.last_row_report) >= self.ROW_REPORT_LIMIT:
            return
        entry: dict[str, Any] = {"reason": reason, "file": path.name, "row": index, "title": title}
        if same_as:
            entry["sameAsRow"] = same_as.get("row")
            if same_as.get("file") != path.name:
                entry["sameAsFile"] = same_as.get("file")
        self.last_row_report.append(entry)

    @staticmethod
    def row_identity(item: dict[str, Any]) -> tuple[str, ...]:
        """What makes two rows of a file the same row.

        Every row of an export is something on the owner's shelf, so two rows
        are one only when nothing tells them apart. With a barcode, the product
        is the identity: the same barcode, title, year and format twice is the
        same disc listed twice. Without one, an id the file gave the row or a
        different edition (`Season 1`, `Season 2`) makes it another disc, which
        is how a series without barcodes lost every season but its first
        (helmerzNL/DiscVault#1048).
        """
        barcode = text(item.get("barcode"))
        key = (
            barcode,
            text(item.get("imdbId") or item.get("tmdbId")),
            f"{text(item.get('title')).casefold()}:{text(item.get('year'))}",
            # A film owned on DVD and on Blu-ray is two discs.
            text(item.get("format")).casefold(),
        )
        if item.get("distinctEntry"):
            return (*key, f"id:{text(item.get('externalId'))}")
        if barcode:
            return key
        if item.get("externalIdSource") == "column":
            return (*key, f"id:{text(item.get('externalId'))}")
        return (*key, f"edition:{text(item.get('edition')).casefold()}")

    def resolve_shared_barcodes(self, items: list[dict[str, Any]]) -> None:
        """One barcode is one thing a scanner can find; decide which.

        Some apps (CLZ) list every film of a box set as its own row and give
        each the barcode on the box. A film's barcode is unique in DiscVault,
        so written as they stand the second film would land on the first and
        the set would hold one film.

        Where the rows name one box set, the barcode is the set's: it moves to
        `boxSetBarcode` and the films carry none. Anywhere else the first row
        (or the row that is the box set) keeps it and the others lose it. No
        row is dropped either way, and both are counted.
        """
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            barcode = text(item.get("barcode"))
            if barcode:
                groups.setdefault(barcode, []).append(item)
        for barcode, group in groups.items():
            if len(group) < 2:
                continue
            containers = [item for item in group if item.get("isBoxSet") is True]
            named = {text(item.get("boxSetTitle")).casefold() for item in group}
            if not containers and len(named) == 1 and "" not in named:
                for item in group:
                    self.drop_item_barcode(item, barcode)
                    item["boxSetBarcode"] = barcode
                    item["barcodeShared"] = "box_set"
                self.last_shared_barcodes["toBoxSet"] += len(group)
                continue
            keeper = containers[0] if containers else group[0]
            for item in group:
                if item is keeper:
                    continue
                self.drop_item_barcode(item, barcode)
                item["barcodeShared"] = "left_out"
                self.last_shared_barcodes["leftOut"] += 1
                if len(self.last_row_report) < self.ROW_REPORT_LIMIT:
                    self.last_row_report.append(
                        {
                            "reason": "shared_barcode",
                            "file": Path(text(item.get("sourceFile"))).name,
                            "row": item.get("sourceRow"),
                            "title": text(item.get("title")),
                            "sameAsRow": keeper.get("sourceRow"),
                        }
                    )

    @staticmethod
    def drop_item_barcode(item: dict[str, Any], barcode: str) -> None:
        item.pop("barcode", None)
        digits = "".join(character for character in barcode if character.isdigit())
        kept = [
            entry
            for entry in item.get("productIdentifiers") or []
            if "".join(character for character in text(entry.get("value")) if character.isdigit()) != digits
            or entry.get("type") not in SCANNABLE_IDENTIFIER_TYPES
        ]
        if kept:
            item["productIdentifiers"] = kept
        else:
            item.pop("productIdentifiers", None)
        # A row that is a box set itself carries the barcode on its container
        # and its proposal too; a second box set may not claim it either.
        for holder in [*(item.get("containers") or []), item.get("boxSetProposal")]:
            if isinstance(holder, dict) and text(holder.get("barcode")) == barcode:
                holder.pop("barcode", None)

    def report_counts(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """What the import report must be able to say about this file."""
        skipped = getattr(self, "last_skipped", {}) or {}
        return {
            # The collections and box sets the rows name. `boxSets` beside it
            # counts only rows that are a box set themselves, which is zero for
            # a file that lists every film of a set as its own row.
            "collections": len({text(item.get("collectionTitle")).casefold() for item in items} - {""}),
            "namedBoxSets": len({text(item.get("boxSetTitle")).casefold() for item in items} - {""}),
            "wishlist": int(skipped.get("notOwned") or 0),
            "rowsWithoutTitle": int(skipped.get("noTitle") or 0),
            "duplicateRows": int(skipped.get("duplicate") or 0),
            "notInCollection": int(skipped.get("notInCollection") or 0),
            "withPurchase": sum(
                1 for item in items if item.get("purchaseDate") or item.get("purchasePrice") or item.get("purchasePlace")
            ),
            "withTechnicalSpecs": sum(1 for item in items if item.get("technical")),
            "customFieldValues": sum(len(item.get("customFields") or {}) for item in items),
            "formatFromDefault": sum(1 for item in items if item.get("formatSource") in {"default", "none"}),
            "barcodesDropped": sum(1 for item in items if item.get("barcodeDropped")),
            # Barcodes several rows shared: moved to the box set the rows name,
            # or kept on one row and left off the others.
            "barcodesMovedToBoxSet": int((getattr(self, "last_shared_barcodes", {}) or {}).get("toBoxSet") or 0),
            "barcodesSharedLeftOut": int((getattr(self, "last_shared_barcodes", {}) or {}).get("leftOut") or 0),
            "withoutBarcode": sum(1 for item in items if not item.get("barcode")),
        }

    def detected_column_mapping(self, columns: list[str]) -> dict[str, str]:
        row = {column: column for column in columns}
        detected: dict[str, str] = {}
        field_aliases = {
            "externalId": self.field_aliases("externalId"),
            "title": self.field_aliases("title"),
            "originalTitle": self.field_aliases("originalTitle"),
            "year": self.field_aliases("year"),
            "releaseDate": self.field_aliases("releaseDate"),
            "barcode": self.field_aliases("barcode"),
            "ean": self.field_aliases("ean"),
            "upc": self.field_aliases("upc"),
            "isbn": self.field_aliases("isbn"),
            "asin": self.field_aliases("asin"),
            "catalogNumber": self.field_aliases("catalogNumber"),
            "format": self.field_aliases("format"),
            "edition": self.field_aliases("edition"),
            "country": self.field_aliases("country"),
            "language": self.field_aliases("language"),
            "overview": self.field_aliases("overview"),
            "runtime": self.field_aliases("runtime"),
            "rating": self.field_aliases("rating"),
            "director": self.field_aliases("director"),
            "actor": self.field_aliases("actor"),
            "genre": self.field_aliases("genre"),
            "imdbId": self.field_aliases("imdbId"),
            "tmdbId": self.field_aliases("tmdbId"),
            "poster": self.field_aliases("poster"),
            "backdrop": self.field_aliases("backdrop"),
            "sourceUrl": self.field_aliases("sourceUrl"),
            "collectionTitle": self.field_aliases("collection"),
            "boxSetTitle": self.field_aliases("boxSet"),
            "isBoxSet": self.field_aliases("isBoxSet"),
            "boxSetMembers": self.field_aliases("boxSetMembers"),
            "discCount": self.field_aliases("discCount"),
            "vaultTitle": self.field_aliases("vault"),
            "watchedAt": self.field_aliases("watchedAt"),
            "watchlisted": self.field_aliases("watchlisted"),
            "tags": self.field_aliases("tags"),
        }
        for field, aliases in field_aliases.items():
            value = text(first_value(row, aliases))
            if value:
                detected[field] = value
        return detected

    def recognition_profile(
        self,
        *,
        source_path: Path,
        files: list[Path],
        columns: list[str],
        items: list[dict[str, Any]],
        detected_mapping: dict[str, str],
    ) -> dict[str, Any]:
        evidence: list[str] = []
        score = 0
        filenames = " ".join([source_path.name, *(path.name for path in files)]).casefold()
        for hint in self.recognition.get("fileNameHints") or ():
            if text(hint).casefold() and text(hint).casefold() in filenames:
                score += 18
                evidence.append(f"filename:{hint}")
                break
        folded_columns = {column.casefold(): column for column in columns}
        for hint in self.recognition.get("columnHints") or ():
            hint_text = text(hint).casefold()
            if hint_text and hint_text in folded_columns:
                score += 12
                evidence.append(f"column:{folded_columns[hint_text]}")
        # A set of columns that together name the export beyond doubt. Compared
        # on letters and digits only, so `Collection/Wishlist` and
        # ` collection wishlist` are the same header. The iOS app recognises a
        # shared file by these same sets (collection-import-ios.md, 3b).
        collapsed_columns = {_collapse_key(column) for column in columns}
        for column_set in self.recognition.get("columnSets") or ():
            wanted = [_collapse_key(column) for column in column_set if text(column)]
            if wanted and all(column in collapsed_columns for column in wanted):
                score += 60
                evidence.append("columns:" + "+".join(text(column) for column in column_set))
                break
        for field in self.recognition.get("requiredMappedFields") or ():
            if text(field) in detected_mapping:
                score += 10
                evidence.append(f"field:{field}")
        if items:
            score += 18
            evidence.append("readable_items")
        if len(items) >= 5:
            score += 8
            evidence.append("multiple_items")
        score = max(0, min(score, 100))
        label = "strong" if score >= 70 else "possible" if score >= 35 else "generic"
        return {"score": score, "label": label, "evidence": evidence[:10]}

    def inspect_source(self, payload: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
        source_path = self.source_path(payload, context)
        column_mapping = self.column_mapping(payload)
        items, warnings, files, columns = self.load_items(source_path, column_mapping)
        found = bool(files)
        readable = bool(items)
        detected_mapping = self.detected_column_mapping(columns)
        effective_mapping = {**detected_mapping, **column_mapping}
        recognition = self.recognition_profile(
            source_path=source_path,
            files=files,
            columns=columns,
            items=items,
            detected_mapping=detected_mapping,
        )
        return {
            "status": "ok" if readable else "not_found" if not found else "empty",
            "sourceKind": self.source_kind,
            "provider": self.plugin_id,
            "sourcePath": str(source_path),
            "dataDir": str(source_path.parent if source_path.is_file() else source_path),
            "found": found,
            "readable": readable,
            "sourceDatabaseHash": self.digest(files),
            "sourceCounts": {
                "files": len(files),
                "movies": len(items),
                "boxSets": sum(1 for item in items if item.get("itemType") == "box_set" or item.get("isBoxSet") is True),
                "watchlist": sum(1 for item in items if (item.get("personal") or {}).get("watchlisted")),
                "watched": sum(1 for item in items if (item.get("personal") or {}).get("watchedAt")),
                **self.report_counts(items),
            },
            "mediaExtensions": {},
            "options": {
                "includeSecurity": False,
                "includePersonal": True,
                "importMediaReferences": True,
            },
            "sample": items[:5],
            "rowReport": list(getattr(self, "last_row_report", []) or [])[:200],
            "mapping": {
                "availableColumns": columns,
                "detected": detected_mapping,
                "effective": effective_mapping,
                "fields": [
                    "title",
                    "originalTitle",
                    "year",
                    "barcode",
                    "ean",
                    "upc",
                    "isbn",
                    "asin",
                    "catalogNumber",
                    "format",
                    "edition",
                    "country",
                    "language",
                    "overview",
                    "director",
                    "actor",
                    "genre",
                    "imdbId",
                    "tmdbId",
                    "poster",
                    "backdrop",
                    "sourceUrl",
                    "collectionTitle",
                    "boxSetTitle",
                    "isBoxSet",
                    "boxSetMembers",
                    "discCount",
                    "vaultTitle",
                    "watchedAt",
                    "watchlisted",
                    "tags",
                ],
            },
            "recognition": recognition,
            "warnings": warnings,
        }

    def plan_import(self, payload: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
        inspection = self.inspect_source(payload, context)
        can_start = bool(inspection.get("readable"))
        return {
            "status": "ready" if can_start else "blocked",
            "canStart": can_start,
            "source": inspection,
            "jobType": "plugin.execute",
            "jobPayload": {
                "pluginId": self.plugin_id,
                "entrypoint": "import_source",
                "payload": {
                    "sourcePath": inspection.get("sourcePath"),
                    "sourceDatabaseHash": inspection.get("sourceDatabaseHash"),
                },
                "importSource": {
                    "pluginId": self.plugin_id,
                    "sourceKind": self.source_kind,
                },
            },
        }

    def import_source(self, payload: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
        source_path = self.source_path(payload, context)
        items, warnings, files, columns = self.load_items(source_path, self.column_mapping(payload))
        expected_hash = text((payload or {}).get("sourceDatabaseHash") or (payload or {}).get("source_database_hash"))
        actual_hash = self.digest(files)
        if expected_hash and actual_hash and expected_hash != actual_hash:
            return {
                "status": "blocked",
                "provider": self.plugin_id,
                "error": "Source files changed after planning; inspect the source again.",
            }
        return {
            "status": "completed",
            "provider": self.plugin_id,
            "sourceKind": self.source_kind,
            "sourcePath": str(source_path),
            "sourceDatabaseHash": actual_hash,
            "items": items,
            "counts": {
                "files": len(files),
                "movies": len(items),
                "boxSets": sum(1 for item in items if item.get("itemType") == "box_set" or item.get("isBoxSet") is True),
                **self.report_counts(items),
            },
            "rowReport": list(getattr(self, "last_row_report", []) or []),
            "wishlistItems": list(getattr(self, "last_wishlist", []) or []),
            "customFieldDefinitions": list(getattr(self, "last_custom_field_definitions", []) or []),
            "mapping": {
                "availableColumns": columns,
                "effective": self.column_mapping(payload),
            },
            "warnings": warnings,
        }

    def health_check(self, context: dict[str, Any] | None = None) -> dict[str, Any]:
        inspection = self.inspect_source({}, context or {})
        if inspection["readable"]:
            return {
                "status": "available",
                "message": f"{self.name} export files detected.",
                "sourceCounts": inspection.get("sourceCounts", {}),
            }
        return {
            "status": "no_source",
            "message": f"No readable {self.name} export files detected.",
            "sourcePath": inspection.get("sourcePath"),
        }

"""What to group: series Collections and edition Vaults.

Two rules, both about the records one library holds for a film:

* **Series suggestions.** TMDB files films into series. A film missing from its
  series' Collection is suggested for it, and a Collection is suggested once two
  films of a series are owned.
* **Edition Vaults.** The discs of one film can be put into a Vault.

Both only ever add membership. No record is merged, moved, changed or deleted.

This module decides; it reads and writes nothing, so it runs without Flask or a
database. ``next_film_grouping_store`` does the rest. The rules are written down
in App-Guidance
``projects/discvault/specs/containers-box-sets-vaults-collections.md`` §5 and §6,
which the iOS and Android apps implement too.

Ids are compared as strings. A "disc" is one live movie record that may take part:
media type movie, a TMDB id, a disc format or none, and not a demo record.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping

PROVIDER_ID = "tmdb"
#: ``container_identifiers.identifier_type`` of a series' Collection.
SERIES_IDENTIFIER_TYPE = "collection_id"
#: ``container_identifiers.identifier_type`` of an edition Vault.
EDITION_IDENTIFIER_TYPE = "edition_film"
#: ``containers.metadata`` key of a Collection a series suggestion made, as opposed
#: to one of the user's own that a suggestion only added films to. Switching film
#: series off takes the first kind out of the library view and leaves the second.
SUGGESTED_KEY = "series_suggested"
#: The only (identifier_type, container_type) pairs a client may store.
ACCEPTED_IDENTIFIERS = {
    SERIES_IDENTIFIER_TYPE: "collection",
    EDITION_IDENTIFIER_TYPE: "vault",
}

#: One trailing word that only says "this is a collection", already normalised
#: (lowercase, diacritics folded).
_SERIES_SUFFIXES = frozenset(
    {
        "collection",
        "collectie",
        "kollektion",
        "filmreihe",
        "coleccion",
        "collezione",
        "colecao",
        "kolekcja",
        "колекція",
        "samling",
        "saga",
    }
)

_FORMAT_RANK = {"4K UHD + Blu-ray": 0, "4K UHD": 0, "Blu-ray": 1, "HD DVD": 2, "DVD": 3}


def format_rank(format_key: str) -> int:
    """4K first, then Blu-ray, then the rest."""
    return _FORMAT_RANK.get(format_key or "", 4)


def is_disc_format(raw_format: Any, normalized_format: str) -> bool:
    """Empty or a disc format DiscVault knows. A digital copy is not a disc."""
    return not str(raw_format or "").strip() or bool(normalized_format)


def title_key(title: Any) -> str:
    """Sync contract §2 normalisation, keeping letters of every script."""
    folded = unicodedata.normalize("NFKD", str(title or ""))
    folded = "".join(char for char in folded if not unicodedata.combining(char)).lower()
    words = re.sub(r"[\W_]+", " ", folded).split()
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def series_title_key(title: Any) -> str:
    words = title_key(title).split()
    if len(words) > 1 and words[-1] in _SERIES_SUFFIXES:
        words = words[:-1]
    return " ".join(words)


def _age_key(item: Mapping[str, Any]) -> tuple[str, str]:
    return (str(item.get("created_at") or ""), str(item.get("id")))


def _members_all(container: Mapping[str, Any], predicate) -> bool:
    members = container.get("movie_ids") or []
    return bool(members) and all(predicate(movie_id) for movie_id in members)


def edition_vaults(
    film_id: str,
    containers: Iterable[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
) -> list[Mapping[str, Any]]:
    """The Vaults that hold this film's editions, best first.

    A Vault carrying the identifier, or one whose members are all discs of the
    film. Vaults mixing films are the user's own shelf and are left alone.
    """
    found = []
    for container in containers:
        if container.get("container_type") != "vault":
            continue
        marked = (container.get("identifiers") or {}).get(EDITION_IDENTIFIER_TYPE) == film_id
        only_this_film = _members_all(container, lambda movie_id: film_by_movie.get(movie_id) == film_id)
        if only_this_film or (marked and not container.get("movie_ids")):
            found.append((0 if marked else 1, _age_key(container), container))
    return [entry[2] for entry in sorted(found, key=lambda entry: entry[:2])]


def collection_movie_ids(collection_id: str, containers_by_id: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Every movie inside a Collection, through any depth of containers."""
    movies: set[str] = set()
    seen: set[str] = set()
    pending = [collection_id]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        container = containers_by_id.get(current)
        if not container:
            continue
        if container.get("container_type") != "collection":
            movies.update(container.get("movie_ids") or [])
            continue
        for item_type, item_id in container.get("items") or []:
            if item_type == "movie":
                movies.add(item_id)
            else:
                pending.append(item_id)
    return movies


def series_collection(
    series_id: str,
    series_name: str,
    containers: Iterable[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """The Collection of a series: by identifier, else by name.

    Merely containing a film of the series does not make a Collection the
    series' own, and one carrying another series' id is never matched by name.
    """
    collections = sorted(
        (item for item in containers if item.get("container_type") == "collection"),
        key=_age_key,
    )
    for collection in collections:
        if (collection.get("identifiers") or {}).get(SERIES_IDENTIFIER_TYPE) == series_id:
            return collection
    wanted = series_title_key(series_name)
    if not wanted:
        return None
    for collection in collections:
        if (collection.get("identifiers") or {}).get(SERIES_IDENTIFIER_TYPE):
            continue
        if series_title_key(collection.get("title")) == wanted:
            return collection
    return None


def unit_for_disc(
    movie_id: str,
    film_id: str,
    series_id: str,
    containers: list[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
    series_by_film: Mapping[str, tuple[str, str]],
) -> tuple[str, str]:
    """What stands for one disc in a series' Collection.

    Its edition Vault, else a box set wholly of this series, else itself.
    """
    holding = [item for item in containers if movie_id in (item.get("movie_ids") or [])]
    for vault in edition_vaults(film_id, holding, film_by_movie):
        return ("vault", str(vault["id"]))
    for box in sorted((item for item in holding if item.get("container_type") == "box_set"), key=_age_key):
        if _members_all(
            box,
            lambda member: (series_by_film.get(film_by_movie.get(member) or "") or ("",))[0] == series_id,
        ):
            return ("box_set", str(box["id"]))
    return ("movie", movie_id)


def series_of_collection(
    collection: Mapping[str, Any],
    containers: list[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
    series_by_film: Mapping[str, tuple[str, str]],
) -> tuple[str, str] | None:
    """The series a Collection belongs to, as ``(series_id, name)``.

    The other direction of ``series_collection``, by the same rule: only a
    series whose Collection is this one counts. Without an identifier the series
    is looked for among the films inside.
    """
    if collection.get("container_type") != "collection":
        return None
    title = str(collection.get("title") or "")
    marked = (collection.get("identifiers") or {}).get(SERIES_IDENTIFIER_TYPE)
    if marked:
        name = next((series[1] for series in series_by_film.values() if series[0] == marked), "")
        return (marked, name or title)
    collection_id = str(collection["id"])
    members = collection_movie_ids(collection_id, {str(item["id"]): item for item in containers})
    inside = {series_by_film.get(film_by_movie.get(movie_id) or "") for movie_id in members}
    for series in sorted(item for item in inside if item):
        found = series_collection(series[0], series[1], containers)
        if found and str(found["id"]) == collection_id:
            return series
    return None


def series_progress(
    series_films: Iterable[Mapping[str, Any]],
    owned_film_ids: set[str],
    today: str,
) -> dict[str, Any]:
    """How complete a series is, and which released films are missing.

    ``today`` is an ISO date. An owned film counts whatever date TMDB gives it; a
    film nobody can own yet does not make a series incomplete.
    """
    owned = 0
    missing = []
    for film in series_films:
        if film["filmId"] in owned_film_ids:
            owned += 1
        elif film.get("releaseDate") and film["releaseDate"] <= today:
            missing.append(film)
    return {"ownedCount": owned, "totalCount": owned + len(missing), "missing": missing}


def anchor_missing_films(
    series_films: Iterable[Mapping[str, Any]],
    missing_ids: set[str],
    item_films: list[tuple[str, set[str]]],
) -> dict[str, str]:
    """After which Collection item each missing film is shown.

    The user orders a Collection, so a missing film follows the item holding the
    film released before it. "" means before everything.
    """
    anchors = {}
    anchor = ""
    for film in series_films:
        film_id = film["filmId"]
        if film_id in missing_ids:
            anchors[film_id] = anchor
            continue
        holding = [item_id for item_id, films in item_films if film_id in films]
        if holding:
            anchor = holding[-1]
    return anchors


def match_untagged_films(
    series_films: Iterable[Mapping[str, Any]],
    movies: Iterable[Mapping[str, Any]],
) -> dict[str, str]:
    """``{movie_id: film_id}`` for records without a TMDB id, by title.

    The films of a box set often arrive without one. Within a single series the
    title is enough. A record older than the film is another film of that name
    (Casino Royale of 1967 and of 2006); a later year can be that of the disc.
    """
    by_title: dict[str, list[Mapping[str, Any]]] = {}
    for film in series_films:
        by_title.setdefault(title_key(film.get("title")), []).append(film)
    found = {}
    for movie in movies:
        year = str(movie.get("year") or "")[:4]
        year = int(year) if year.isdigit() else None
        for name in (movie.get("title"), movie.get("original_title")):
            candidates = by_title.get(title_key(name), []) if name else []
            if year:
                candidates = [
                    film for film in candidates
                    if film.get("releaseDate") and int(film["releaseDate"][:4]) <= year + 1
                ]
            if len(candidates) == 1:
                found[str(movie["id"])] = candidates[0]["filmId"]
                break
    return found


def arrange_series(
    series_films: Iterable[Mapping[str, Any]],
    missing_ids: set[str],
    inside: list[Mapping[str, Any]],
    library: Iterable[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
    holders: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[Mapping[str, Any]]]:
    """A series' Collection as single films: ``(films, others)``.

    ``films`` follows the series, each with the records to show for it. A box set
    or Vault (``holders``: movie id to container id) is taken apart, and holds one
    place per film however many editions are in it; loose discs are all shown.
    ``inside`` are the records in the Collection, ``library`` every disc: an owned
    film the user has not filed in the Collection is still not a gap.
    ``others`` are the records of the Collection that TMDB does not file into the
    series, in their own order.
    """
    series_films = list(series_films)
    in_series = {film["filmId"] for film in series_films}

    def by_film(movies):
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for movie in movies:
            grouped.setdefault(film_by_movie.get(str(movie["id"])) or "", []).append(movie)
        return grouped

    def one_per_holder(movies):
        ranked = sorted(movies, key=lambda movie: (format_rank(movie.get("format_key") or ""), _age_key(movie)))
        shown, seen = [], set()
        for movie in ranked:
            holder = holders.get(str(movie["id"]))
            if holder and holder in seen:
                continue
            seen.add(holder)
            shown.append(movie)
        return shown

    collected, owned = by_film(inside), by_film(library)
    films = []
    for film in series_films:
        film_id = film["filmId"]
        copies = one_per_holder(collected.get(film_id, [])) or one_per_holder(owned.get(film_id, []))[:1]
        if copies or film_id in missing_ids:
            films.append({"film": film, "copies": copies})
    others = [movie for movie in inside if film_by_movie.get(str(movie["id"])) not in in_series]
    return films, others


def plan_series_suggestions(
    discs: Iterable[Mapping[str, Any]],
    containers: list[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
    series_by_film: Mapping[str, tuple[str, str]],
    answers: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """The open suggestions for one user.

    ``discs`` are the ones that user may see. ``film_by_movie`` covers every live
    record, so that "every member of this box set" means all of them.
    ``answers`` holds ``(series_id, "")`` for an answered *create* and
    ``(series_id, film_id)`` for an answered *add*.
    """
    by_series: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for disc in discs:
        film_id = str(disc["film_id"])
        series = series_by_film.get(film_id)
        if not series:
            continue
        by_series.setdefault(series[0], {}).setdefault(film_id, []).append(disc)

    containers_by_id = {str(item["id"]): item for item in containers}
    suggestions = []
    for series_id, films in by_series.items():
        series_name = series_by_film[next(iter(films))][1]
        collection = series_collection(series_id, series_name, containers)
        if collection is None:
            if len(films) < 2 or (series_id, "") in answers:
                continue
            if any(
                item.get("container_type") in {"box_set", "vault"}
                and all(
                    any(str(disc["id"]) in (item.get("movie_ids") or []) for disc in film_discs)
                    for film_discs in films.values()
                )
                for item in containers
            ):
                # One box set or Vault already holds them all.
                continue
            missing = list(films)
        else:
            members = collection_movie_ids(str(collection["id"]), containers_by_id)
            covered = {film_by_movie.get(movie_id) for movie_id in members}
            missing = [
                film_id
                for film_id in films
                if film_id not in covered and (series_id, film_id) not in answers
            ]
            if not missing:
                continue

        entries = []
        units: list[tuple[str, str]] = []
        for film_id in missing:
            film_discs = sorted(films[film_id], key=_age_key)
            first = film_discs[0]
            entries.append(
                {
                    "filmId": film_id,
                    "title": first.get("title") or "",
                    "year": first.get("year") or "",
                    "posterUrl": first.get("poster_url") or "",
                    "movieIds": [str(disc["id"]) for disc in film_discs],
                }
            )
        entries.sort(key=lambda entry: (entry["year"], entry["title"]))
        for entry in entries:
            for movie_id in entry["movieIds"]:
                unit = unit_for_disc(
                    movie_id, entry["filmId"], series_id, containers, film_by_movie, series_by_film
                )
                if unit not in units:
                    units.append(unit)

        suggestion = {
            "seriesId": series_id,
            "seriesName": series_name,
            "kind": "create" if collection is None else "add",
            "films": entries,
            "units": units,
        }
        if collection is not None:
            suggestion["collectionId"] = str(collection["id"])
            suggestion["collectionTitle"] = collection.get("title") or ""
        suggestions.append(suggestion)
    suggestions.sort(key=lambda item: (series_title_key(item["seriesName"]), item["seriesId"]))
    return suggestions


def plan_edition_groups(
    discs: Iterable[Mapping[str, Any]],
    containers: list[Mapping[str, Any]],
    film_by_movie: Mapping[str, str | None],
    *,
    placed: set[str] | None = None,
    new_disc_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """The Vaults to create or extend.

    Without ``new_disc_ids`` this is the preview of every existing duplicate.
    With it, this is the automatic pass: only a film with a new disc is touched,
    and discs in ``placed`` (grouped once, then loose again) stay loose.
    """
    held = {
        movie_id
        for item in containers
        if item.get("container_type") in {"box_set", "vault"}
        for movie_id in item.get("movie_ids") or []
    }
    by_film: dict[str, list[Mapping[str, Any]]] = {}
    for disc in discs:
        movie_id = str(disc["id"])
        if movie_id in held:
            continue
        if new_disc_ids is not None and movie_id in (placed or set()):
            continue
        by_film.setdefault(str(disc["film_id"]), []).append(disc)

    groups = []
    for film_id, loose in by_film.items():
        if new_disc_ids is not None and not any(str(disc["id"]) in new_disc_ids for disc in loose):
            continue
        vaults = edition_vaults(film_id, containers, film_by_movie)
        vault = vaults[0] if vaults else None
        if vault is None and len(loose) < 2:
            continue
        earliest = min(loose, key=_age_key)
        ordered = sorted(loose, key=lambda disc: (format_rank(disc.get("format_key") or ""), _age_key(disc)))
        group = {
            "filmId": film_id,
            "title": earliest.get("title") or "",
            "action": "create" if vault is None else "add",
            "discs": [
                {
                    "movieId": str(disc["id"]),
                    "title": disc.get("title") or "",
                    "format": disc.get("format") or "",
                    "edition": disc.get("edition") or "",
                    "barcode": disc.get("barcode") or "",
                }
                for disc in ordered
            ],
        }
        if vault is not None:
            group["vaultId"] = str(vault["id"])
            group["vaultTitle"] = vault.get("title") or ""
        groups.append(group)
    groups.sort(key=lambda item: (title_key(item["title"]), item["filmId"]))
    return groups

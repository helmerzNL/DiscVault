import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests


def _settings(context):
    return (context or {}).get("settings") or {}


def _secrets(context):
    return (context or {}).get("secrets") or {}


def _base_url(context):
    return str(_settings(context).get("baseUrl") or "").strip().rstrip("/")


def _token(context):
    return str(_secrets(context).get("token") or "").strip()


def _library_ids(context):
    value = _settings(context).get("libraryIds") or []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _configured(context):
    return bool(_base_url(context) and _token(context))


def _request_xml(url, token, timeout=12, **params):
    response = requests.get(url, headers={"X-Plex-Token": token}, params=params, timeout=timeout)
    response.raise_for_status()
    return ET.fromstring(response.text)


def _ids_from_video(video):
    tmdb_id = ""
    imdb_id = ""
    guid = video.get("guid", "")
    if "themoviedb" in guid or "tmdb" in guid:
        match = re.search(r"(?:themoviedb|tmdb)[:/]+(\d+)", guid)
        if match:
            tmdb_id = match.group(1)
    elif "imdb" in guid:
        match = re.search(r"tt\d+", guid)
        if match:
            imdb_id = match.group(0)
    for child in video.findall("Guid"):
        child_id = child.get("id", "")
        if child_id.startswith("tmdb://"):
            tmdb_id = child_id[7:]
        elif child_id.startswith("imdb://"):
            imdb_id = child_id[7:]
    return tmdb_id, imdb_id


def _server_info(context):
    base_url = _base_url(context)
    token = _token(context)
    if not _configured(context):
        return {"machineIdentifier": "", "friendlyName": "Plex"}
    if base_url.endswith(".example"):
        return {"machineIdentifier": "example-plex", "friendlyName": "Plex Example"}
    try:
        root = _request_xml(f"{base_url}/identity", token, timeout=6)
        return {
            "machineIdentifier": root.get("machineIdentifier", ""),
            "friendlyName": root.get("friendlyName", "Plex"),
        }
    except Exception:
        return {"machineIdentifier": "", "friendlyName": "Plex"}


def _library_sections(context):
    base_url = _base_url(context)
    token = _token(context)
    configured_ids = set(_library_ids(context))
    root = _request_xml(f"{base_url}/library/sections", token, timeout=12)
    if (root.tag != "MediaContainer" or int(root.get("size", len(root))) != len(root)
            or int(root.get("totalSize", len(root))) != len(root)):
        raise RuntimeError("Plex returned an invalid library list.")
    sections = [
        {
            "key": item.get("key", ""),
            "title": item.get("title", ""),
            "type": item.get("type", ""),
        }
        for item in root.findall(".//Directory")
        if item.get("type") in ("movie", "show")
    ]
    if any(not section["key"] for section in sections):
        raise RuntimeError("Plex returned a library without a section ID.")
    if configured_ids:
        sections = [section for section in sections if section["key"] in configured_ids]
    return sections


def _section_rows(context, section, kind, page_size):
    seen = set()
    total = None
    while True:
        root = _request_xml(
            f"{_base_url(context)}/library/sections/{section['key']}/all",
            _token(context),
            timeout=30,
            type={"movie": "1", "show": "2", "episode": "4"}[kind],
            includeGuids="1",
            **{"X-Plex-Container-Start": str(len(seen)), "X-Plex-Container-Size": str(page_size)},
        )
        if (root.tag != "MediaContainer" or int(root.get("size", len(root))) != len(root)
                or int(root.get("offset", len(seen))) != len(seen)):
            raise RuntimeError("Plex returned an invalid library page.")
        if root.get("totalSize") is not None:
            count = int(root.get("totalSize"))
            if total is not None and total != count:
                raise RuntimeError("Plex returned an inconsistent library size.")
            total = count
        if total is not None and (len(seen) + len(root) > total or (not len(root) and len(seen) < total)):
            raise RuntimeError("Plex returned an incomplete library.")
        for row in root:
            key = row.get("ratingKey", "").strip()
            if (row.tag != ("Directory" if kind == "show" else "Video") or row.get("type", kind) != kind
                    or not key or key in seen):
                raise RuntimeError("Plex returned an invalid or repeated library item.")
            seen.add(key)
            yield row, key
        if not len(root) or len(seen) == total or (total is None and len(root) < page_size):
            return


def _playback_url(machine_id, key):
    return f"plex://server/{machine_id}/details?key=/library/metadata/{key}"


def _show_tmdb_id(show):
    # Only a show-level TMDB GUID identifies the series. Conflicting GUIDs
    # cannot be resolved by their order in the XML.
    ids = set()
    for guid in [show.get("guid", ""), *(child.get("id", "") for child in show.findall("Guid"))]:
        match = re.fullmatch(r"(?:tmdb|com\.plexapp\.agents\.themoviedb)://([1-9][0-9]*)(?:\?.*)?", guid)
        if match:
            ids.add(match.group(1))
    return ids.pop() if len(ids) == 1 else ""


def _plex_datetime(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromtimestamp(int(text), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return text


def _history_account_id(context):
    """The one Plex account whose history may be taken over, or "" for no filter.

    A server owner's token sees every account's history, and is account 1. A
    token that may not list the accounts is an ordinary user's, which Plex
    already limits to that user's own history.
    """
    configured = str(_settings(context).get("accountId") or "").strip()
    if configured:
        return configured
    try:
        _request_xml(f"{_base_url(context)}/accounts", _token(context), timeout=12)
    except requests.HTTPError as exc:
        if getattr(exc.response, "status_code", None) in (401, 403):
            return ""
        raise
    return "1"


def _watched_history_items(context):
    base_url = _base_url(context)
    token = _token(context)
    account_id = _history_account_id(context)
    root = _request_xml(
        f"{base_url}/status/sessions/history/all",
        token,
        timeout=30,
        type="1",
        includeGuids="1",
        **({"accountID": account_id} if account_id else {}),
    )
    machine_id = _server_info(context).get("machineIdentifier", "")
    items = []
    for video in root.findall(".//Video"):
        if video.get("type", "movie") != "movie":
            continue
        if account_id and video.get("accountID", account_id) != account_id:
            continue
        viewed_at = _plex_datetime(video.get("viewedAt") or video.get("lastViewedAt"))
        if not viewed_at:
            continue
        external_id = video.get("ratingKey", "") or video.get("key", "").split("/")[-1]
        tmdb_id, imdb_id = _ids_from_video(video)
        items.append(
            {
                "externalId": external_id,
                "title": video.get("title", ""),
                "year": str(video.get("year", "") or ""),
                "tmdbId": tmdb_id,
                "imdbId": imdb_id,
                "watchedAt": viewed_at,
                "lastWatchedAt": viewed_at,
                "plays": 1,
                "source": "plex",
                "sourceUrl": _playback_url(machine_id, external_id) if machine_id and external_id else "",
                "metadata": {
                    "guid": video.get("guid", ""),
                    "ratingKey": external_id,
                    "historyKey": video.get("historyKey", ""),
                    "viewedAt": video.get("viewedAt", ""),
                },
            }
        )
    return items


def health_check(context=None):
    context = context or {}
    if not _configured(context):
        return {"status": "needs_configuration", "message": "Configure Server URL and Plex token."}
    base_url = _base_url(context)
    if base_url.endswith(".example"):
        return {"status": "configured", "message": "Plex example configuration accepted without a network call."}
    try:
        root = _request_xml(f"{base_url}/", _token(context), timeout=8)
        return {
            "status": "available",
            "message": "Plex server reachable.",
            "machineIdentifier": root.get("machineIdentifier", ""),
            "friendlyName": root.get("friendlyName", "Plex"),
        }
    except requests.HTTPError as exc:
        return {"status": "unavailable", "message": f"HTTP {exc.response.status_code}"}
    except Exception as exc:
        return {"status": "unavailable", "message": str(exc)}


def discover_library(payload=None, context=None):
    context = context or {}
    if not _configured(context):
        return {"status": "needs_configuration", "connector": "plex", "libraries": [], "items": []}
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "plex",
            "source": {"name": "Plex Example", "type": "plex", "baseUrl": _base_url(context), "machineId": "example-plex"},
            "libraries": [{"key": "1", "title": "Movies", "type": "movie"},
                          {"key": "2", "title": "TV Shows", "type": "show"}],
            "items": [],
        }
    sections = _library_sections(context)
    server = _server_info(context)
    return {
        "status": "available",
        "connector": "plex",
        "source": {
            "name": server.get("friendlyName") or "Plex",
            "type": "plex",
            "baseUrl": _base_url(context),
            "machineId": server.get("machineIdentifier", ""),
        },
        "libraries": sections,
        "items": [],
    }


def sync_library(payload=None, context=None):
    context = context or {}
    if not _configured(context):
        return {"status": "needs_configuration", "connector": "plex", "items": []}
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "plex",
            "source": {"name": "Plex Example", "type": "plex", "baseUrl": _base_url(context), "machineId": "example-plex"},
            "items": [],
            "created": 0,
            "updated": 0,
            "deleted": 0,
        }
    sections = _library_sections(context)
    server = _server_info(context)
    machine_id = server["machineIdentifier"].strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", machine_id):
        raise RuntimeError("Plex did not return a server identity; keeping the previous library.")
    page_size = max(1, int((payload or {}).get("limit") or 1000))
    items = []
    episodes = []
    for section in sections:
        is_show = section["type"] == "show"
        show_keys = set()
        for row, key in _section_rows(context, section, section["type"], page_size):
            if is_show:
                show_keys.add(key)
                tmdb_id, imdb_id = _show_tmdb_id(row), ""
            else:
                tmdb_id, imdb_id = _ids_from_video(row)
            items.append({
                "externalId": key,
                "title": row.get("title", ""),
                "year": row.get("year", ""),
                "tmdbTvId" if is_show else "tmdbId": tmdb_id,
                "imdbId": imdb_id,
                "mediaType": section["type"],
                "playbackUrl": _playback_url(machine_id, key),
                "libraryId": section["key"],
                "libraryTitle": section["title"],
                "metadata": {
                    "guid": row.get("guid", ""),
                    "ratingKey": key,
                    "thumb": row.get("thumb", ""),
                    "duration": row.get("duration", ""),
                },
            })
        if not show_keys:
            continue
        for row, key in _section_rows(context, section, "episode", page_size):
            parent = row.get("grandparentRatingKey")
            if parent not in show_keys or row.get("deletedAt"):
                continue
            parts = row.findall("Media/Part")
            if parts and all(part.get("exists") == "0" or part.get("accessible") == "0" for part in parts):
                continue
            episodes.append({
                "seriesExternalId": parent,
                "seasonExternalId": row.get("parentRatingKey"),
                "externalId": key,
                "seasonNumber": row.get("parentIndex"),
                "episodeNumber": row.get("index"),
                "episodeNumberEnd": row.get("indexEnd"),
                "playbackUrl": _playback_url(machine_id, key),
            })
    return {
        "status": "completed",
        "connector": "plex",
        "source": {
            "name": server.get("friendlyName") or "Plex",
            "type": "plex",
            "baseUrl": _base_url(context),
            "machineId": machine_id,
        },
        "libraries": sections,
        "items": items,
        "episodes": episodes,
        "created": 0,
        "updated": len(items),
        "deleted": 0,
    }


def sync_personal_lists(payload=None, context=None):
    context = context or {}
    if not _configured(context):
        return {
            "status": "needs_configuration",
            "connector": "plex",
            "source": {"name": "Plex", "type": "plex"},
            "personalLists": {"watchlist": [], "watched": []},
            "counts": {"watchlist": 0, "watched": 0},
        }
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "plex",
            "source": {"name": "Plex Example", "type": "plex", "baseUrl": _base_url(context), "machineId": "example-plex"},
            "personalLists": {"watchlist": [], "watched": []},
            "counts": {"watchlist": 0, "watched": 0},
        }
    watched = _watched_history_items(context)
    server = _server_info(context)
    return {
        "status": "completed",
        "connector": "plex",
        "source": {
            "name": server.get("friendlyName") or "Plex",
            "type": "plex",
            "baseUrl": _base_url(context),
            "machineId": server.get("machineIdentifier", ""),
        },
        "personalLists": {"watchlist": [], "watched": watched},
        "counts": {"watchlist": 0, "watched": len(watched)},
    }

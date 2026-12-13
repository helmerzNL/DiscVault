import requests


def _settings(context):
    return (context or {}).get("settings") or {}


def _secrets(context):
    return (context or {}).get("secrets") or {}


def _base_url(context):
    return str(_settings(context).get("baseUrl") or "").strip().rstrip("/")


def _token(context):
    return str(_secrets(context).get("token") or "").strip()


def _configured(context):
    return bool(_base_url(context) and _token(context))


def _headers(context):
    # Header auth only: newer Jellyfin servers refuse the legacy ?api_key= query
    # parameter, and a key in the URL also ends up in proxy and server logs.
    token = _token(context)
    return {
        "Authorization": f'MediaBrowser Token="{token}"',
        "X-MediaBrowser-Token": token,
        "X-Emby-Token": token,
        "Accept": "application/json",
    }


def _get_json(context, url, **kwargs):
    try:
        response = requests.get(url, headers=_headers(context), **kwargs)
        response.raise_for_status()
    except requests.HTTPError as exc:
        status = getattr(exc.response, "status_code", "unknown")
        if status in (401, 403):
            raise RuntimeError(
                f"Jellyfin rejected the API key (HTTP {status}). Create a new API key under Dashboard > API Keys."
            ) from exc
        raise RuntimeError(f"Jellyfin request to {url.replace(_base_url(context), '') or '/'} failed (HTTP {status}).") from exc
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError(
            "Jellyfin returned a non-JSON response. Check that the Server URL points at Jellyfin itself, not a login page or proxy."
        ) from exc


def _user_id(context):
    configured = str(_settings(context).get("userId") or "").strip()
    if configured:
        return configured
    users = _get_json(context, f"{_base_url(context)}/Users", timeout=15)
    if isinstance(users, list) and users:
        return str((users[0] or {}).get("Id") or "")
    return ""


def _item_to_watched(context, item):
    user_data = item.get("UserData") if isinstance(item.get("UserData"), dict) else {}
    watched_at = str(user_data.get("LastPlayedDate") or "").strip()
    if not watched_at:
        return None
    provider_ids = item.get("ProviderIds") or {}
    external_id = str(item.get("Id", ""))
    return {
        "externalId": external_id,
        "title": item.get("Name", ""),
        "year": str(item.get("ProductionYear", "") or ""),
        "tmdbId": str(provider_ids.get("Tmdb") or provider_ids.get("tmdb") or ""),
        "imdbId": str(provider_ids.get("Imdb") or provider_ids.get("imdb") or ""),
        "watchedAt": watched_at,
        "lastWatchedAt": watched_at,
        "plays": user_data.get("PlayCount"),
        "source": "jellyfin",
        "sourceUrl": f"{_base_url(context)}/web/index.html#!/details?id={external_id}" if external_id else "",
        "metadata": {
            "providerIds": provider_ids,
            "itemId": external_id,
            "played": bool(user_data.get("Played")),
            "playCount": user_data.get("PlayCount"),
        },
    }


def health_check(context=None):
    context = context or {}
    if not _base_url(context):
        return {"status": "needs_configuration", "message": "Configure Server URL."}
    if _base_url(context).endswith(".example"):
        return {"status": "configured", "message": "Jellyfin example configuration accepted without a network call."}
    try:
        response = requests.get(f"{_base_url(context)}/System/Info/Public", timeout=8)
        response.raise_for_status()
        info = response.json()
        return {
            "status": "available",
            "message": f"Jellyfin {info.get('Version', 'server reachable')}",
            "serverName": info.get("ServerName", "Jellyfin"),
            "version": info.get("Version", ""),
        }
    except requests.HTTPError as exc:
        return {"status": "unavailable", "message": f"HTTP {exc.response.status_code}"}
    except Exception as exc:
        return {"status": "unavailable", "message": str(exc)}


def discover_library(payload=None, context=None):
    context = context or {}
    if not _base_url(context):
        return {"status": "needs_configuration", "connector": "jellyfin", "libraries": [], "items": []}
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "jellyfin",
            "source": {"name": "Jellyfin Example", "type": "jellyfin", "baseUrl": _base_url(context), "machineId": ""},
            "libraries": [{"key": "movies", "title": "Movies", "type": "movie"}],
            "items": [],
        }
    health = health_check(context)
    return {
        "status": health.get("status", "unknown"),
        "connector": "jellyfin",
        "source": {
            "name": health.get("serverName") or "Jellyfin",
            "type": "jellyfin",
            "baseUrl": _base_url(context),
            "machineId": "",
        },
        "libraries": [{"key": "movies", "title": "Movies", "type": "movie"}],
        "items": [],
    }


def sync_library(payload=None, context=None):
    context = context or {}
    if not _configured(context):
        return {"status": "needs_configuration", "connector": "jellyfin", "items": []}
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "jellyfin",
            "source": {"name": "Jellyfin Example", "type": "jellyfin", "baseUrl": _base_url(context), "machineId": ""},
            "items": [],
            "created": 0,
            "updated": 0,
            "deleted": 0,
        }

    data = _get_json(
        context,
        f"{_base_url(context)}/Items",
        params={
            "IncludeItemTypes": "Movie",
            # Without this, "Group movies into collections" folds every film
            # that belongs to a box set into the box set, and the box set is not
            # a Movie either, so those films never reach DiscVault.
            "CollapseBoxSetItems": "false",
            "Recursive": "true",
            "Fields": "ProviderIds",
            "Limit": str((payload or {}).get("limit") or 5000),
        },
        timeout=30,
    )
    items = []
    for item in (data or {}).get("Items", []):
        provider_ids = item.get("ProviderIds") or {}
        external_id = str(item.get("Id", ""))
        items.append(
            {
                "externalId": external_id,
                "title": item.get("Name", ""),
                "year": str(item.get("ProductionYear", "") or ""),
                "tmdbId": str(provider_ids.get("Tmdb") or provider_ids.get("tmdb") or ""),
                "imdbId": str(provider_ids.get("Imdb") or provider_ids.get("imdb") or ""),
                "mediaType": "movie",
                "playbackUrl": f"{_base_url(context)}/web/index.html#!/details?id={external_id}" if external_id else "",
                "metadata": {"providerIds": provider_ids},
            }
        )
    return {
        "status": "completed",
        "connector": "jellyfin",
        "source": {"name": "Jellyfin", "type": "jellyfin", "baseUrl": _base_url(context), "machineId": ""},
        "libraries": [{"key": "movies", "title": "Movies", "type": "movie"}],
        "items": items,
        "created": 0,
        "updated": len(items),
        "deleted": 0,
    }


def sync_personal_lists(payload=None, context=None):
    context = context or {}
    if not _configured(context):
        return {
            "status": "needs_configuration",
            "connector": "jellyfin",
            "source": {"name": "Jellyfin", "type": "jellyfin"},
            "personalLists": {"watchlist": [], "watched": []},
            "counts": {"watchlist": 0, "watched": 0},
        }
    if _base_url(context).endswith(".example"):
        return {
            "status": "configured",
            "connector": "jellyfin",
            "source": {"name": "Jellyfin Example", "type": "jellyfin", "baseUrl": _base_url(context), "machineId": ""},
            "personalLists": {"watchlist": [], "watched": []},
            "counts": {"watchlist": 0, "watched": 0},
        }

    user_id = _user_id(context)
    params = {
        "IncludeItemTypes": "Movie",
        # Same as sync_library: keep films inside collections in the response.
        "CollapseBoxSetItems": "false",
        "Recursive": "true",
        "Fields": "ProviderIds,UserData",
        "Filters": "IsPlayed",
        "Limit": str((payload or {}).get("limit") or 5000),
    }
    url = f"{_base_url(context)}/Users/{user_id}/Items" if user_id else f"{_base_url(context)}/Items"
    data = _get_json(context, url, params=params, timeout=30)
    watched = []
    for item in (data or {}).get("Items", []):
        entry = _item_to_watched(context, item)
        if entry:
            watched.append(entry)
    return {
        "status": "completed",
        "connector": "jellyfin",
        "source": {"name": "Jellyfin", "type": "jellyfin", "baseUrl": _base_url(context), "machineId": "", "userId": user_id},
        "personalLists": {"watchlist": [], "watched": watched},
        "counts": {"watchlist": 0, "watched": len(watched)},
    }

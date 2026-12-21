"""What's new: tells a signed-in person what the release they are running changed.

App-Guidance ``shared/guidelines/whats-new.md``. The text is written once, by the
change that made it, in ``app/changelog.d/*.json``; CI turns those fragments into
``app/changelog/<X.Y.Z>.json`` when it raises ``app/VERSION`` (see
``app/scripts/changelog.py``), and the folder ships in the image. This module only
*reads* those files and serves them at ``GET /api/next/whats-new``:

* it makes **no call to GitHub** and sends nothing about the installation - the
  content ships with the code;
* it is **not** an administrator route: what changed is for everybody who uses
  the app, so any signed-in user may read it;
* a file that cannot be read is skipped with a warning. The changelog is never a
  reason for a page not to load or the app not to start, and no folder at all is
  an empty list.

``?since=X.Y.Z`` returns only newer versions (a value that is not a version
counts as "none remembered"), ``?limit=N`` only the newest N, ``?lang=<locale>``
picks the text language (Dutch for a ``nl`` locale, English otherwise - the
languages release text is written in). Versions newer than the one running are
left out, so a checkout of an unreleased branch never announces what it lacks.
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from flask import Flask, request

try:  # pragma: no cover - exercised indirectly by both layouts
    from .next_common import response
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_common import response

LOGGER = logging.getLogger(__name__)

TEXT_LANGUAGES = ("en", "nl")
ENTRY_TYPES = ("new", "improved", "fix")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_LEADING_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")
MAX_LIMIT = 100


def parse_version(value: object) -> tuple[int, int, int] | None:
    """``"27.0.9"`` -> ``(27, 0, 9)``; anything else -> ``None``. Compared numerically."""
    match = _VERSION_RE.match(str(value or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def running_version_number(build_version: str) -> tuple[int, int, int] | None:
    """The X.Y.Z the build identifies as; ``None`` for a development build (a git
    describe, ``dev``, ``unknown``) - those announce nothing."""
    match = _LEADING_VERSION_RE.match(str(build_version or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def default_changelog_dir() -> Path:
    # app/backend/next_whatsnew.py -> app/changelog (and /opt/discvault/changelog in the image).
    return Path(__file__).resolve().parent.parent / "changelog"


@lru_cache(maxsize=4)
def _load_versions(directory: str) -> tuple[dict[str, Any], ...]:
    """Read every versioned file once, newest first. Unreadable files are skipped."""
    folder = Path(directory)
    if not folder.is_dir():
        return ()
    versions: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")):
        number = parse_version(path.stem)
        if number is None:
            LOGGER.warning("whats-new: ignoring %s, its name is not a version", path.name)
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            entries = [entry for entry in data["entries"] if _entry_ok(entry)]
            date = str(data.get("date") or "")
        except Exception as exc:  # noqa: BLE001 - the changelog must never break the app
            LOGGER.warning("whats-new: skipping %s (%s)", path.name, exc)
            continue
        if not entries:
            continue
        versions.append({"version": path.stem, "date": date, "number": number, "entries": entries})
    versions.sort(key=lambda item: item["number"], reverse=True)
    return tuple(versions)


def _entry_ok(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("type") in ENTRY_TYPES
        and any(isinstance(entry.get(lang), str) and entry[lang].strip() for lang in TEXT_LANGUAGES)
    )


def clear_cache() -> None:
    _load_versions.cache_clear()


def text_language(lang: object) -> str:
    """Dutch for a ``nl`` locale; English for everything else (and for a missing text)."""
    return "nl" if str(lang or "").strip().lower().startswith("nl") else "en"


def whats_new_payload(
    *,
    changelog_dir: Path | str,
    build_version: str,
    lang: object = "",
    since: object = "",
    limit: object = "",
) -> dict[str, Any]:
    wanted = text_language(lang)
    current = running_version_number(build_version)
    since_number = parse_version(since)
    try:
        limit_number = max(1, min(MAX_LIMIT, int(str(limit).strip()))) if str(limit or "").strip() else None
    except ValueError:
        limit_number = None
    out: list[dict[str, Any]] = []
    if current is not None:
        for item in _load_versions(str(changelog_dir)):
            if item["number"] > current:
                continue  # never announce what this build does not have
            if since_number is not None and item["number"] <= since_number:
                continue
            fallback = "en" if wanted == "nl" else "nl"
            out.append(
                {
                    "version": item["version"],
                    "date": item["date"],
                    "entries": [
                        {
                            "type": entry["type"],
                            "text": (entry.get(wanted) or entry.get(fallback) or "").strip(),
                        }
                        for entry in item["entries"]
                    ],
                }
            )
    if limit_number is not None:
        out = out[:limit_number]
    return {
        "current": ".".join(str(part) for part in current) if current else "",
        "versions": out,
    }


def register_next_whatsnew_routes(
    flask_app: Flask,
    *,
    connect: Callable[[], Any],
    require_user: Callable[[Any], dict[str, Any]],
    build_version: Callable[[], str],
    changelog_dir: Callable[[], Path] = default_changelog_dir,
) -> None:  # pragma: no cover - Flask integration
    @flask_app.get("/api/next/whats-new")
    def next_whats_new():
        with connect() as conn:
            require_user(conn)
        payload = whats_new_payload(
            changelog_dir=changelog_dir(),
            build_version=build_version(),
            lang=request.args.get("lang", ""),
            since=request.args.get("since", ""),
            limit=request.args.get("limit", ""),
        )
        return response(payload)

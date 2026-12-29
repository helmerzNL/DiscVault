"""Problem-report diagnostics for the DiscVault Next backend.

Backs the *Report a problem* flow (App-Guidance
``projects/discvault/specs/problem-report.md``). It gives the browser three
things and nothing else:

* an ``X-Request-Id`` on every response, so a failed call the user saw can be
  matched to the server log lines it produced;
* a small, bounded, **redacted** record of recent server warnings/errors;
* ``POST /api/next/diagnostics/report`` returning a header (version, channel,
  health) plus the records that match the request ids the *client* names.

Design rules, all load-bearing:

* **Shared across workers.** Gunicorn runs several workers, so an in-process
  ring would miss half the lines. Records go to one JSONL file in the
  container's temp dir, appended under a file lock and trimmed in place. It is
  deliberately not in the database: a logging handler must never open a
  connection, and the data is disposable.
* **Redacted at write time.** Nothing sensitive is ever stored, so no later
  code path can leak it. Titles, barcodes, e-mail addresses, tokens and query
  strings are removed from every message.
* **Scoped by default.** A normal user only receives lines for request ids their
  own browser reported. Only the owner can read the whole recent ring, and only
  the owner can switch on time-boxed verbose logging.
* **Nothing leaves the server by itself.** The user previews the file and sends
  it through their own mail or share action.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

try:  # fcntl is POSIX-only; the container is Linux. Degrade to no locking.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX development hosts
    fcntl = None  # type: ignore[assignment]

from flask import Flask, g, has_request_context, request

try:  # pragma: no cover - exercised indirectly by both layouts
    from .next_common import NextApiError, response
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_common import NextApiError, response


REQUEST_ID_HEADER = "X-Request-Id"
DIAGNOSTICS_DIR_ENV = "DISCVAULT_DIAGNOSTICS_DIR"
LOG_FILENAME = "discvault-diagnostics.jsonl"
VERBOSE_FILENAME = "discvault-diagnostics-verbose"

MAX_RECORDS = 500
# Trim when the file passes this size, so a burst of long messages cannot grow it.
MAX_FILE_BYTES = 512 * 1024
MAX_MESSAGE_CHARS = 600
MAX_REQUEST_IDS = 100
VERBOSE_MAX_MINUTES = 30
VERBOSE_DEFAULT_MINUTES = 30

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)[?#][^\s]*")
_URL_HOST_RE = re.compile(r"\b(https?|wss?)://[^\s/?#'\"]+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_KEYED_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api[_-]?key|apikey|authorization|cookie|session)\b(\s*[=:]\s*)[^\s,;&]+"
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
# Barcodes (EAN/UPC are 8-14 digits) and other long digit runs. Ids that are
# short integers survive; anything that could be a barcode does not.
_LONG_DIGITS_RE = re.compile(r"\b\d{8,}\b")
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
_PATH_INT_RE = re.compile(r"(?<=/)\d+(?=/|$)")
# Quoted free text is where titles end up ("could not refresh 'Alien'"). Drop
# the content and keep the quotes, so the sentence still reads.
_QUOTED_RE = re.compile(r"(['\"])(?:(?!\1).){3,200}?\1")

_write_lock = threading.Lock()


# ---------------------------------------------------------------- redaction


def redact_text(value: Any) -> str:
    """Strip anything that could identify a person or a collection entry."""
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ⏎ ")
    text = _BEARER_RE.sub(r"\1 ***", text)
    text = _KEYED_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _URL_QUERY_RE.sub(r"\1?…", text)
    text = _EMAIL_RE.sub("<email>", text)
    text = _URL_HOST_RE.sub(r"\1://<server>", text)
    text = _IPV4_RE.sub("<server>", text)
    text = _UUID_RE.sub("<id>", text)
    text = _LONG_DIGITS_RE.sub("<number>", text)
    text = _LONG_TOKEN_RE.sub("<token>", text)
    text = _QUOTED_RE.sub(lambda m: f"{m.group(1)}…{m.group(1)}", text)
    text = _PATH_INT_RE.sub(":id", text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 1] + "…"
    return text


def normalise_path(path: str) -> str:
    """``/api/next/movies/42/edit?x=1`` -> ``/api/next/movies/:id/edit``."""
    path = (path or "").split("?", 1)[0].split("#", 1)[0]
    path = _UUID_RE.sub(":id", path)
    path = _PATH_INT_RE.sub(":id", path)
    return path[:200]


def clean_request_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and _REQUEST_ID_RE.match(item) and item not in result:
            result.append(item)
        if len(result) >= MAX_REQUEST_IDS:
            break
    return result


# ------------------------------------------------------------------- storage


def diagnostics_dir() -> Path:
    configured = os.environ.get(DIAGNOSTICS_DIR_ENV, "").strip()
    base = Path(configured) if configured else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


def log_path() -> Path:
    return diagnostics_dir() / LOG_FILENAME


def verbose_path() -> Path:
    return diagnostics_dir() / VERBOSE_FILENAME


class _FileLock:
    """Advisory cross-process lock on a sidecar file (no-op without fcntl)."""

    def __init__(self, path: Path):
        self._path = path
        self._handle = None

    def __enter__(self):
        if fcntl is None:  # pragma: no cover
            return self
        self._handle = open(self._path.with_suffix(".lock"), "a")
        fcntl.flock(self._handle, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._handle is not None:
            try:
                fcntl.flock(self._handle, fcntl.LOCK_UN)
            finally:
                self._handle.close()
        return False


def _trim(path: Path) -> None:
    """Keep only the newest MAX_RECORDS lines. Caller holds the lock."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines[-MAX_RECORDS:]) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_record(record: dict[str, Any]) -> None:
    path = log_path()
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _write_lock, _FileLock(path):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                _trim(path)
        except OSError:
            pass


def read_records() -> list[dict[str, Any]]:
    path = log_path()
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.splitlines()[-MAX_RECORDS:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def clear_records() -> None:
    path = log_path()
    with _write_lock, _FileLock(path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


# ------------------------------------------------------------- verbose window


def verbose_until() -> float:
    """Epoch seconds the verbose window ends, or 0 when it is off."""
    try:
        value = float(verbose_path().read_text().strip() or 0)
    except (FileNotFoundError, ValueError, OSError):
        return 0.0
    return value if value > time.time() else 0.0


def set_verbose(minutes: int | None) -> float:
    """Open (minutes>0) or close (None/0) the window. Returns the end time."""
    path = verbose_path()
    if not minutes or minutes <= 0:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return 0.0
    minutes = min(int(minutes), VERBOSE_MAX_MINUTES)
    until = time.time() + minutes * 60
    path.write_text(str(until))
    return until


# ------------------------------------------------------------ logging handler


class DiagnosticsHandler(logging.Handler):
    """Writes redacted WARNING+ records (INFO+ in a verbose window) to the file."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - thin
        try:
            if record.levelno < logging.WARNING and not verbose_until():
                return
            request_id = None
            path = None
            if has_request_context():
                request_id = getattr(g, "diagnostics_request_id", None)
                path = normalise_path(request.path)
            message = redact_text(record.getMessage())
            if record.exc_info and record.exc_info[0] is not None:
                message += f" [{record.exc_info[0].__name__}]"
            append_record(
                {
                    "ts": round(record.created, 3),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": message,
                    "requestId": request_id,
                    "path": path,
                    "pid": os.getpid(),
                }
            )
        except Exception:
            # A diagnostics failure must never break the request being served.
            self.handleError(record)


_handler_installed = False
_base_level: int | None = None


def install_handler() -> None:
    """Attach the handler to the root logger once per process."""
    global _handler_installed
    if _handler_installed:
        return
    logging.getLogger().addHandler(DiagnosticsHandler())
    _handler_installed = True


def _sync_verbose_level() -> None:
    """Lower the root level while the window is open; restore it afterwards."""
    global _base_level
    root = logging.getLogger()
    if verbose_until():
        if _base_level is None:
            _base_level = root.level
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
    elif _base_level is not None:
        root.setLevel(_base_level)
        _base_level = None


# --------------------------------------------------------------------- report


def build_header(*, version: str, sha: str, channel: str | None, healthy: bool | None) -> dict[str, Any]:
    return {
        "serverVersion": version,
        "serverBuild": (sha or "")[:12],
        "updateChannel": channel or "",
        "databaseReachable": healthy,
        "generatedAt": int(time.time()),
        "verboseUntil": verbose_until() or None,
    }


def select_records(request_ids: list[str], *, everything: bool) -> list[dict[str, Any]]:
    records = read_records()
    if everything:
        return records
    wanted = set(request_ids)
    return [item for item in records if item.get("requestId") in wanted]


def register_next_diagnostics_routes(
    flask_app: Flask,
    *,
    connect: Callable[[], Any],
    require_user: Callable[[Any], dict[str, Any]],
    require_owner: Callable[[Any], dict[str, Any]],
    build_version: Callable[[], str],
    build_sha: Callable[[], str],
    update_channel: Callable[[Any], str | None] | None = None,
) -> None:  # pragma: no cover - Flask integration
    install_handler()

    @flask_app.before_request
    def diagnostics_request_id():
        supplied = request.headers.get(REQUEST_ID_HEADER, "")
        g.diagnostics_request_id = supplied if _REQUEST_ID_RE.match(supplied) else uuid.uuid4().hex[:16]
        try:
            _sync_verbose_level()
        except Exception:
            pass
        return None

    @flask_app.after_request
    def diagnostics_response_header(resp):
        request_id = getattr(g, "diagnostics_request_id", None)
        if request_id:
            resp.headers[REQUEST_ID_HEADER] = request_id
            # fetch() in the browser may only read headers the server exposes.
            existing = resp.headers.get("Access-Control-Expose-Headers", "")
            if REQUEST_ID_HEADER.lower() not in existing.lower():
                resp.headers["Access-Control-Expose-Headers"] = (
                    f"{existing}, {REQUEST_ID_HEADER}" if existing else REQUEST_ID_HEADER
                )
        return resp

    def _is_owner(conn) -> bool:
        try:
            require_owner(conn)
            return True
        except NextApiError:
            return False

    @flask_app.post("/api/next/diagnostics/report")
    def diagnostics_report():
        payload = request.get_json(silent=True) or {}
        ids = clean_request_ids(payload.get("requestIds"))
        with connect() as conn:
            require_user(conn)
            owner = _is_owner(conn)
            healthy: bool | None
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                healthy = True
            except Exception:
                healthy = False
            channel = update_channel(conn) if update_channel else None
        wants_all = bool(payload.get("includeAll")) and owner
        return response(
            {
                "status": "ok",
                "header": build_header(
                    version=build_version(), sha=build_sha(), channel=channel, healthy=healthy
                ),
                "scope": "all" if wants_all else "requests",
                "canIncludeAll": owner,
                "records": select_records(ids, everything=wants_all),
            }
        )

    @flask_app.get("/api/next/diagnostics/verbose")
    def diagnostics_verbose_status():
        with connect() as conn:
            require_owner(conn)
        until = verbose_until()
        return response({"status": "ok", "active": bool(until), "until": until or None})

    @flask_app.post("/api/next/diagnostics/verbose")
    def diagnostics_verbose_set():
        payload = request.get_json(silent=True) or {}
        with connect() as conn:
            require_owner(conn)
        if payload.get("enabled") is False:
            until = set_verbose(None)
        else:
            try:
                minutes = int(payload.get("minutes") or VERBOSE_DEFAULT_MINUTES)
            except (TypeError, ValueError):
                raise NextApiError("minutes must be a number", 400)
            until = set_verbose(max(1, minutes))
        _sync_verbose_level()
        return response({"status": "ok", "active": bool(until), "until": until or None})

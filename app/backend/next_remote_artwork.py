"""Download provider artwork once and serve it from DiscVault.

TMDb posters used to be stored as a reference only: `ensure_remote_media_asset`
wrote a `media_assets` row whose `storage_key` starts with ``remote/`` and whose
`source_url` is the `image.tmdb.org` address, and every client -- the web app and
the iOS app alike -- loaded the picture from TMDb itself, on every view.

This turns such a row into a real local asset. The bytes are fetched once,
validated, and written under the data directory; the row's `storage_key` then
points at that file, so every existing reader (`media_asset_public_url`, the sync
payload, the artwork picker) sees an ordinary local asset and serves it through
`/api/next/media/assets/<id>` without a single code change.

What changes in the row, and what deliberately does not:

- `storage_key` becomes the local file. The original ``remote/...`` key is kept in
  `metadata.remoteKey`, because `ensure_remote_media_asset` finds an existing row by
  that key: without the pointer a converted row would be looked up, not found, and
  inserted again under the same deterministic id.
- `sha256` is left alone. It carries a fingerprint of the URL for these rows, and
  `UNIQUE(kind, variant, sha256)` would turn two URLs that happen to serve the same
  bytes into a constraint failure. The digest of the bytes is `metadata.contentSha256`.
- `source_url` is kept, since a refresh needs it.

How long a copy is kept
-----------------------

TMDb allows caching its content for a limited time, which the owner has put at 180
days. `metadata.expiresAt` is set that far ahead and never further (the configured
value is clamped to 180 days). A sweep refetches what has expired. A refresh that
fails leaves the existing copy serving -- an image that is a day past its date is
better than a hole in the library -- and is tried again at the next sweep.

Only `image.tmdb.org` is fetched. Anything else stays a remote reference, as before.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests as http_requests
from PIL import Image, UnidentifiedImageError

try:
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - test environments without psycopg
    class Jsonb:  # type: ignore[no-redef]
        def __init__(self, value: Any) -> None:
            self.value = value

REMOTE_CACHE_JOB_TYPE = "artwork.remote_cache"
REMOTE_CACHE_SWEEP_JOB_TYPE = "artwork.remote_cache_sweep"

#: Hosts whose artwork is downloaded. Fixed, not configurable: a fetch of a URL taken
#: from a database row is only safe when the set of places it can go is closed.
ALLOWED_HOSTS = frozenset({"image.tmdb.org"})

#: TMDb serves each image at many sizes under `/t/p/<size>/`. The stored URL is
#: `original`, several megabytes for a poster nobody displays above a few hundred
#: pixels wide, so a smaller size is requested.
SIZE_BY_KIND = {"poster": "w780", "backdrop": "w1280", "profile": "w342"}

MAX_TTL_DAYS = 180
DEFAULT_TTL_DAYS = 180
FETCH_TIMEOUT_SECONDS = 20
MAX_BYTES = 8 * 1024 * 1024
MAX_DIMENSION = 6000
CONTENT_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

#: Minutes before each retry of a transient failure.
RETRY_BACKOFF_MINUTES = (2, 10, 30, 120, 360, 720)

#: How long a refused download is left alone before the sweep asks again. A refusal can
#: be the CDN's bad day rather than a picture that is gone, and never asking again would
#: load that picture from TMDb for good.
ERROR_RETRY_DAYS = 7

SWEEP_BATCH = 200
SWEEP_CONTINUE_SECONDS = 60

_SIZE_SEGMENT = re.compile(r"^/t/p/(original|w\d+|h\d+)/")


class RemoteArtworkError(Exception):
    """A failure with a stable code; `transient` says whether another attempt can help."""

    def __init__(self, code: str, *, transient: bool = False):
        super().__init__(code)
        self.code = code
        self.transient = transient


def ttl_days() -> int:
    """The configured keep time, never more than the 180 days TMDb allows."""
    raw = os.environ.get("DISCVAULT_REMOTE_ARTWORK_TTL_DAYS", "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TTL_DAYS
    return max(1, min(MAX_TTL_DAYS, value))


def data_dir() -> Path:
    """Same data directory `next_app.legacy_data_dir` resolves, kept local so the
    worker needs no Flask app to find it."""
    raw = (
        os.environ.get("DISCVAULT_LEGACY_DATA_DIR")
        or os.environ.get("DISCVAULT_SQLITE_IMPORT_DATA")
        or "/data"
    )
    return Path(raw).expanduser()


def fetch_url_for(kind: str, source_url: str | None) -> str | None:
    """The address to download for a stored `source_url`, or None when this is not
    something to cache (another host, a non-https URL, an unknown kind)."""
    text = str(source_url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme != "https" or (parts.hostname or "") not in ALLOWED_HOSTS or parts.port not in (None, 443):
        return None
    if parts.username or parts.password:
        return None
    size = SIZE_BY_KIND.get(kind)
    if not size:
        return None
    path = _SIZE_SEGMENT.sub(f"/t/p/{size}/", parts.path, count=1)
    if path == parts.path and not _SIZE_SEGMENT.match(parts.path):
        return None  # not a `/t/p/<size>/<file>` address: nothing to resize, nothing known about it
    return f"https://{parts.hostname}{path}"


def is_cacheable(kind: str, source_url: str | None) -> bool:
    return fetch_url_for(kind, source_url) is not None


def _row_value(row: Any, key: str, index: int = 0) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    return row[index]


def _http_get(url: str) -> tuple[int, bytes, dict[str, str]]:
    """One anonymous GET: no cookies, no credentials, no redirects, bounded size."""
    try:
        with http_requests.get(
            url,
            timeout=FETCH_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
            headers={"Accept": ", ".join(CONTENT_TYPES), "User-Agent": "DiscVault"},
        ) as response:
            headers = {key.lower(): value for key, value in response.headers.items()}
            if response.status_code != 200:
                return response.status_code, b"", headers
            declared = headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_BYTES:
                raise RemoteArtworkError("byte_limit_invalid")
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise RemoteArtworkError("byte_limit_invalid")
            return 200, bytes(body), headers
    except http_requests.RequestException as exc:
        raise RemoteArtworkError("network_error", transient=True) from exc


def _validate_image(content: bytes, content_type: str) -> tuple[int, int]:
    expected = CONTENT_TYPES[content_type]
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.verify()
        with Image.open(io.BytesIO(content)) as image:
            if image.format != expected:
                raise RemoteArtworkError("image_decode_invalid")
            width, height = image.size
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise RemoteArtworkError("image_decode_invalid") from exc
    if width <= 0 or height <= 0 or width > MAX_DIMENSION or height > MAX_DIMENSION:
        raise RemoteArtworkError("image_dimensions_invalid")
    return width, height


def _store(content: bytes, *, kind: str, media_id: str, digest: str, extension: str) -> str:
    """Write the bytes atomically and return the key relative to the data directory."""
    root = data_dir().resolve()
    folder = root / "media" / "remote_artwork" / kind / media_id[:2]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{media_id}-{digest[:12]}.{extension}"
    if not target.exists():
        temp = folder / f".{media_id}.{uuid.uuid4().hex}.tmp"
        temp.write_bytes(content)
        os.replace(temp, target)
    return target.relative_to(root).as_posix()


def _fetch(kind: str, source_url: str, get: Callable[[str], tuple[int, bytes, dict[str, str]]]) -> tuple[bytes, str, int, int]:
    url = fetch_url_for(kind, source_url)
    if not url:
        raise RemoteArtworkError("not_cacheable")
    status, content, headers = get(url)
    # 403 is how a CDN answers a client it finds too busy, which a first run over a large
    # library is. A picture that is gone answers 404.
    if status in (403, 408, 429) or status >= 500:
        raise RemoteArtworkError(f"http_status_{status}", transient=True)
    if status != 200:
        raise RemoteArtworkError(f"http_status_{status}")
    content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in CONTENT_TYPES:
        raise RemoteArtworkError("content_type_invalid")
    if not content or len(content) > MAX_BYTES:
        raise RemoteArtworkError("byte_limit_invalid")
    width, height = _validate_image(content, content_type)
    return content, content_type, width, height


def cache_remote_media_asset(
    conn: Any,
    media_id: Any,
    *,
    get: Callable[[str], tuple[int, bytes, dict[str, str]]] = _http_get,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Make one remote asset local, or refresh one whose copy has expired.

    Failures never leave the row half-converted: the file is written first and the
    row updated last, in one statement, so a reader sees either the old reference or
    the finished local asset. A permanent failure is recorded in `metadata.cacheError`
    so the sweep leaves it alone for `ERROR_RETRY_DAYS`; a transient one raises `RemoteArtworkError` for the
    worker to retry."""
    now = now or datetime.now(timezone.utc)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, kind, storage_backend, storage_key, source_url, metadata
                FROM media_assets WHERE id = %s FOR UPDATE
                """,
                (str(media_id),),
            )
            row = cur.fetchone()
            if row is None:
                return {"status": "skipped", "reason": "asset_missing"}
            kind = str(_row_value(row, "kind", 1) or "")
            backend = str(_row_value(row, "storage_backend", 2) or "")
            key = str(_row_value(row, "storage_key", 3) or "")
            source_url = _row_value(row, "source_url", 4)
            metadata = _row_value(row, "metadata", 5)
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            remote_key = metadata.get("remoteKey") or (key if key.startswith("remote/") else None)
            if backend != "local" or not remote_key or not is_cacheable(kind, source_url):
                return {"status": "skipped", "reason": "not_remote"}

            try:
                content, content_type, width, height = _fetch(kind, str(source_url), get)
            except RemoteArtworkError as exc:
                if exc.transient:
                    raise
                cur.execute(
                    "UPDATE media_assets SET metadata = metadata || %s WHERE id = %s",
                    (Jsonb({"cacheError": exc.code, "cacheErrorAt": now.isoformat()}), str(media_id)),
                )
                return {"status": "failed", "error": exc.code}

            digest = hashlib.sha256(content).hexdigest()
            try:
                new_key = _store(
                    content, kind=kind, media_id=str(media_id), digest=digest, extension=EXTENSIONS[content_type]
                )
            except OSError as exc:
                raise RemoteArtworkError(f"storage_error:{exc.__class__.__name__}", transient=True) from exc
            cur.execute(
                """
                UPDATE media_assets
                SET storage_key = %s,
                    content_type = %s,
                    width = %s,
                    height = %s,
                    size_bytes = %s,
                    metadata = (metadata - 'cacheError' - 'cacheErrorAt') || %s
                WHERE id = %s
                """,
                (
                    new_key,
                    content_type,
                    width,
                    height,
                    len(content),
                    Jsonb(
                        {
                            "remoteKey": remote_key,
                            "contentSha256": digest,
                            "cachedAt": now.isoformat(),
                            "expiresAt": (now + timedelta(days=ttl_days())).isoformat(),
                            "source": "remote_cache",
                        }
                    ),
                    str(media_id),
                ),
            )
    if not key.startswith("remote/") and key != new_key:
        _remove_if_unreferenced(conn, key)
    return {"status": "cached", "mediaId": str(media_id), "storageKey": new_key, "refreshed": not key.startswith("remote/")}


def _remove_if_unreferenced(conn: Any, storage_key: str) -> None:
    """Delete the file a refresh replaced, unless some row still points at it."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM media_assets WHERE storage_key = %s LIMIT 1", (storage_key,))
            if cur.fetchone():
                return
        root = data_dir().resolve()
        target = (root / storage_key).resolve()
        target.relative_to(root)
        target.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def enqueue_remote_cache(conn: Any, media_id: Any) -> bool:
    """Queue the download of one asset, unless one is already waiting. Best effort:
    a queue that cannot be written must not fail the metadata write that asked."""
    try:
        # A savepoint: a failed statement must not abort the caller's transaction.
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1 FROM background_jobs
                WHERE job_type = %s AND status IN ('pending', 'running')
                  AND payload ->> 'mediaId' = %s
                LIMIT 1
                """,
                (REMOTE_CACHE_JOB_TYPE, str(media_id)),
            )
            if cur.fetchone():
                return False
            cur.execute(
                "INSERT INTO background_jobs (job_type, payload) VALUES (%s, %s)",
                (REMOTE_CACHE_JOB_TYPE, Jsonb({"mediaId": str(media_id)})),
            )
        return True
    except Exception:  # noqa: BLE001
        return False


_PENDING_SQL = """
    SELECT ma.id
    FROM media_assets ma
    WHERE ma.storage_backend = 'local'
      AND ma.kind IN ('poster', 'backdrop', 'profile')
      AND (
            (ma.storage_key LIKE 'remote/%%'
             AND ma.source_url LIKE 'https://image.tmdb.org/%%'
             AND (coalesce(ma.metadata ->> 'cacheError', '') = ''
                  OR coalesce((ma.metadata ->> 'cacheErrorAt')::timestamptz, '-infinity') < %(retry_before)s))
         OR (ma.metadata ->> 'source' = 'remote_cache'
             AND (ma.metadata ->> 'expiresAt')::timestamptz < %(now)s)
      )
      AND NOT EXISTS (
            SELECT 1 FROM background_jobs j
            WHERE j.job_type = %(job)s AND j.status IN ('pending', 'running')
              AND j.payload ->> 'mediaId' = ma.id::text
      )
    -- What the library shows comes before the alternatives nobody has picked, so a large
    -- backlog reaches every cover first.
    ORDER BY ma.id IN (
                SELECT em.media_id FROM entity_media em
                WHERE em.is_primary AND em.deleted_at IS NULL AND em.hidden_at IS NULL
             ) DESC,
             ma.created_at
    LIMIT %(limit)s
"""


def run_remote_cache_sweep(conn: Any, *, limit: int = SWEEP_BATCH, now: datetime | None = None) -> dict[str, Any]:
    """Queue a download for every remote asset that has none yet and every local copy
    past its date. Bounded per run so a large library is converted over several runs,
    not in one burst; `more` says whether to come back."""
    now = now or datetime.now(timezone.utc)
    with conn.cursor() as cur:
        cur.execute(
            _PENDING_SQL,
            {
                "now": now,
                "retry_before": now - timedelta(days=ERROR_RETRY_DAYS),
                "job": REMOTE_CACHE_JOB_TYPE,
                "limit": int(limit) + 1,
            },
        )
        rows = cur.fetchall()
    ids = [_row_value(row, "id", 0) for row in rows]
    more = len(ids) > limit
    queued = 0
    with conn.transaction():
        for media_id in ids[:limit]:
            if enqueue_remote_cache(conn, media_id):
                queued += 1
    return {"queued": queued, "more": more}


def notify_sync_clients(conn: Any, media_id: Any) -> int:
    """Tell connected apps that the artwork they hold is now a local address.

    Moving a cover from `image.tmdb.org` to `/api/next/media/assets/<id>` changes
    what the movie carries on the wire without changing a movie row, and a delta
    carries changes. Without this a device that already synced keeps loading the
    cover from TMDb. Best effort: the conversion has already succeeded."""
    emitted = 0
    try:
        try:
            from .next_app import emit_container_change, emit_movie_change
        except ImportError:  # pragma: no cover - supports direct module execution
            from next_app import emit_container_change, emit_movie_change
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT entity_type, entity_id FROM entity_media
                WHERE media_id = %s AND deleted_at IS NULL AND entity_type IN ('movie', 'container')
                """,
                (str(media_id),),
            )
            links = cur.fetchall()
        for link in links:
            entity_type = _row_value(link, "entity_type", 0)
            entity_id = _row_value(link, "entity_id", 1)
            with conn.transaction():
                if entity_type == "movie":
                    emitted += 1 if emit_movie_change(conn, entity_id) else 0
                else:
                    emitted += 1 if emit_container_change(conn, entity_id, operation="upsert") else 0
    except Exception:  # noqa: BLE001
        return emitted
    return emitted

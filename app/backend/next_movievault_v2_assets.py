"""An own cover scan, sent to MovieVault through this server.

A client with a linked server may not contribute an image itself: it would sign
as a second contributor beside this server, and one person would be two
(App-Guidance `contributing-own-photos-as-posters.md` §5). So it asks here, over
`/api/next/movies/<id>/images/<mediaId>/movievault-contribution` (§5b there),
and this server sends under the one MovieVault instance its other
contributions already use.

What can go wrong is mostly about which bytes leave and under what claim:

- Only the scan as the own-images feature stored it travels -- never a case
  drawn around it, never a logo (§2.1). The case is drawn by clients at display
  time and is not the user's photograph.
- The bytes are re-encoded without any metadata before their digest is taken.
  The stored scan has been through Pillow once already, but "already clean" is
  a property of a code path that can change; the send states it itself.
- Only `front` and `back` qualify, only on a film, only for the release the
  film resolves to in the catalogue mirror (§3.4). A film id is not a release.

And about doing it once. One image sent to one release as one side is one row
here, with one `assetId` minted the first time and kept. The two legs upstream
-- metadata, then bytes -- are repeated until the bytes have arrived, and
because leg 1 is idempotent on its payload, repeating it returns the same
contribution rather than opening another.
"""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

try:
    from .next_movievault_v2_contributions import MovieVaultContributionError
    from .next_movievault_v2_field_corrections import resolve_target
    from .next_settings_store import _table_exists, _text
except ImportError:  # pragma: no cover - supports direct module execution
    from next_movievault_v2_contributions import MovieVaultContributionError
    from next_movievault_v2_field_corrections import resolve_target
    from next_settings_store import _table_exists, _text

TABLE = "movievault_v2_asset_contributions"

#: Own-image label to MovieVault asset type. Every other label is refused:
#: a spine or a disc is not a cover, and `disc`/`other` as community assets
#: is a separate decision (§2, "Still open" in §6).
COVER_ASSET_TYPES = {"front": "front_cover", "back": "back_cover"}

#: MovieVault's `COMMUNITY_ASSET_QUALITY` for both cover types
#: (contribution-1, "Asset Upload"). Ratios as integer fractions, compared
#: by cross-multiplying, exactly as MovieVault compares them -- a float
#: division here could pass an image there refuses at the boundary.
MIN_SHORT_SIDE = 600
MIN_LONG_SIDE = 850
MIN_ASPECT = (62, 100)
MAX_ASPECT = (85, 100)

#: MovieVault's hourly asset bucket per instance
#: (`MOVIEVAULT_CONTRIBUTION_ASSET_LIMIT_PER_HOUR`, default 20). Every user of
#: this server shares that one instance, so the server keeps the count itself
#: and says "later" before upstream does.
SENDS_PER_HOUR = 20

#: The re-encode. High, because this is a second generation on top of the
#: q90 the upload stored, and MovieVault re-encodes once more after it.
JPEG_QUALITY = 95

#: Upstream statuses in which MovieVault still accepts the upload. Anything
#: else answered by leg 1 ends the send: `asset_contribution_closed` would
#: follow.
UPLOAD_OPEN_STATUSES = frozenset({"pending", "quarantined"})
#: The verdicts, plus our own `failed`. The same vocabulary as the field
#: correction log, so a reader needs one list of states.
SETTLED_STATUSES = frozenset({"accepted", "partially_accepted", "rejected", "failed"})


class AssetContributionRefused(Exception):
    """A send refused before anything is queued, with the route's code."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --- what may be sent --------------------------------------------------------


def asset_type_for_label(label: Any) -> str | None:
    return COVER_ASSET_TYPES.get((_text(label) or "").strip().lower())


def cover_shape_problem(width: Any, height: Any) -> str | None:
    """`image_too_small`, `image_aspect_invalid`, or None when it would pass.

    Measured on the image as it will be sent, after rotation. Integer
    arithmetic only: `62·h ≤ 100·w ≤ 85·h`, both ends inclusive, which is
    MovieVault's own comparison.
    """
    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        return "image_too_small"
    if w <= 0 or h <= 0:
        return "image_too_small"
    short_side, long_side = sorted((w, h))
    if short_side < MIN_SHORT_SIDE or long_side < MIN_LONG_SIDE:
        return "image_too_small"
    if w * MIN_ASPECT[1] < h * MIN_ASPECT[0]:
        return "image_aspect_invalid"
    if w * MAX_ASPECT[1] > h * MAX_ASPECT[0]:
        return "image_aspect_invalid"
    return None


def strip_metadata(data: bytes) -> tuple[bytes, int, int]:
    """The bytes that are sent: JPEG, rotation applied, nothing but pixels.

    The pixels are copied into a fresh image before encoding. Saving the
    decoded image directly would not be enough: Pillow carries `info` along,
    and depending on the version a JPEG comment, an ICC profile or XMP rides
    into the output from there. A new image has no `info` to carry.
    """
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        image = ImageOps.exif_transpose(source)
        if image.mode != "RGB":
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                flattened = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                flattened.alpha_composite(rgba)
                image = flattened.convert("RGB")
            else:
                image = image.convert("RGB")
        clean = Image.frombytes("RGB", image.size, image.tobytes())
    output = io.BytesIO()
    clean.save(output, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return output.getvalue(), clean.width, clean.height


def stored_image_path(data_dir: Path, storage_key: Any) -> Path | None:
    """The stored scan on disk, or None when it is not where it should be.

    The same containment check the artwork promotion makes: a storage key is a
    value from the database, and a read derived from one must not leave the
    data directory.
    """
    key = _text(storage_key)
    if not key:
        return None
    root = data_dir.resolve()
    path = (root / key).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path if path.is_file() else None


def measure_image(path: Path) -> tuple[int, int]:
    """Width and height as the image will be sent, after EXIF rotation.

    Reads the header only. A stored scan carries no orientation tag, but a
    measurement that ignored one would pass a landscape photograph that the
    re-encode then turns upright.
    """
    with Image.open(path) as image:
        width, height = image.size
        try:
            orientation = int(image.getexif().get(0x0112) or 1)
        except Exception:  # pragma: no cover - an unreadable tag is no rotation
            orientation = 1
    if orientation in (5, 6, 7, 8):
        return height, width
    return width, height


# --- the release -------------------------------------------------------------


def release_summary(conn: Any, release_id: Any) -> dict[str, Any] | None:
    """How the mirror names a release, for the confirmation sheet."""
    if not release_id or not _table_exists(conn, "movievault_v2_releases"):
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.release_id, r.release_title, r.canonical_title, r.edition,
                   r.format, r.release_year
            FROM movievault_v2_releases r
            JOIN movievault_v2_sync_state s ON s.active_generation = r.generation
            WHERE r.release_id = %s
            LIMIT 1
            """,
            (release_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    row = dict(row)
    return {
        "releaseId": str(row["release_id"]),
        "title": _text(row.get("release_title")) or _text(row.get("canonical_title")) or None,
        "filmTitle": _text(row.get("canonical_title")) or None,
        "edition": _text(row.get("edition")) or None,
        "format": _text(row.get("format")) or None,
        "year": row.get("release_year"),
    }


def resolve_release(conn: Any, movie: dict[str, Any]) -> dict[str, Any] | None:
    """The MovieVault release this film resolves to, or None.

    The resolution the field corrections use: the stored v2 release id first,
    an unambiguous barcode in the mirror second. A box set the barcode lands
    on is not a release and resolves to nothing here.
    """
    target = resolve_target(conn, entity="movie", record=movie)
    if not target or target.get("entityType") != "release":
        return None
    summary = release_summary(conn, target.get("entityId"))
    if summary:
        return summary
    return {"releaseId": str(target.get("entityId")), "title": None, "filmTitle": None,
            "edition": None, "format": None, "year": None}


# --- the log -----------------------------------------------------------------

_COLUMNS = (
    "id, media_id, movie_id, release_id, asset_type, asset_id, job_id, contribution_id, "
    "status, uploaded, uploaded_at, last_error, submitted_by, created_at, updated_at"
)


def find_contribution(conn: Any, *, media_id: Any, release_id: Any, asset_type: str) -> dict[str, Any] | None:
    if not _table_exists(conn, TABLE):
        return None
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE media_id = %s AND release_id = %s AND asset_type = %s",
            (media_id, release_id, asset_type),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def contribution_by_id(conn: Any, row_id: Any) -> dict[str, Any] | None:
    if not row_id or not _table_exists(conn, TABLE):
        return None
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE id = %s", (row_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def create_contribution(
    conn: Any,
    *,
    media_id: Any,
    movie_id: Any,
    release_id: Any,
    asset_type: str,
    submitted_by: Any = None,
) -> tuple[dict[str, Any], bool]:
    """The row for this image, release and side, and whether this call made it.

    `ON CONFLICT DO NOTHING` on the unique triple, then a read: two requests
    racing the same first send produce one row and one `assetId`, and the loser
    reports the winner's row as not new.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {TABLE} (id, media_id, movie_id, release_id, asset_type, asset_id, submitted_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (media_id, release_id, asset_type) DO NOTHING
            RETURNING id
            """,
            (uuid.uuid4(), media_id, movie_id, release_id, asset_type, uuid.uuid4(), submitted_by),
        )
        created = cur.fetchone() is not None
    row = find_contribution(conn, media_id=media_id, release_id=release_id, asset_type=asset_type)
    if row is None:  # pragma: no cover - the insert or the conflict guarantees a row
        raise RuntimeError("Asset contribution row could not be read back")
    return row, created


def update_contribution(conn: Any, row_id: Any, **values: Any) -> None:
    """Update the columns the caller set; silent when there is no row."""
    allowed = ("job_id", "contribution_id", "status", "uploaded", "last_error")
    assignments = [f"{name} = %s" for name in allowed if name in values]
    if not row_id or not assignments or not _table_exists(conn, TABLE):
        return
    parameters = [values[name] for name in allowed if name in values]
    if values.get("uploaded") is True:
        assignments.append("uploaded_at = COALESCE(uploaded_at, now())")
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE {TABLE} SET {', '.join(assignments)}, updated_at = now() WHERE id = %s",
            (*parameters, row_id),
        )


def settle_by_contribution_id(conn: Any, contribution_id: Any, status: str) -> dict[str, Any] | None:
    """Record a verdict; return the row only on the transition into it.

    The guard is in the WHERE clause, as for the field correction log, so two
    polls racing one verdict notify once.
    """
    key = _text(contribution_id)
    status = _text(status)
    if not key or not status or not _table_exists(conn, TABLE):
        return None
    with conn.cursor() as cur:
        if status not in SETTLED_STATUSES:
            cur.execute(
                f"UPDATE {TABLE} SET status = %s, updated_at = now() "
                f"WHERE contribution_id = %s AND NOT (status = ANY(%s))",
                (status, key, list(SETTLED_STATUSES)),
            )
            return None
        cur.execute(
            f"""
            UPDATE {TABLE} SET status = %s, updated_at = now()
            WHERE contribution_id = %s AND NOT (status = ANY(%s))
            RETURNING id, asset_type, movie_id, submitted_by, status
            """,
            (status, key, list(SETTLED_STATUSES)),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def recent_send_count(conn: Any, *, now: datetime | None = None) -> tuple[int, int]:
    """Sends started in the last hour, and seconds until one falls out."""
    if not _table_exists(conn, TABLE):
        return 0, 0
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) AS sent, min(created_at) AS oldest FROM {TABLE} "
            "WHERE created_at > now() - interval '1 hour'"
        )
        row = dict(cur.fetchone() or {})
    sent = int(row.get("sent") or 0)
    oldest = row.get("oldest")
    if not sent or oldest is None:
        return sent, 0
    current = now or datetime.now(timezone.utc)
    elapsed = int((current - oldest).total_seconds())
    return sent, max(1, 3600 - elapsed)


def send_in_flight(conn: Any, row: dict[str, Any]) -> bool:
    """Whether the job last queued for this row has yet to finish."""
    job_id = row.get("job_id")
    if not job_id or not _table_exists(conn, "background_jobs"):
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM background_jobs WHERE id = %s AND status IN ('pending', 'running')",
            (job_id,),
        )
        return cur.fetchone() is not None


def needs_send(row: dict[str, Any]) -> bool:
    """A row whose send has not finished and was not refused for good."""
    status = _text(row.get("status")) or "queued"
    if row.get("uploaded") or status in SETTLED_STATUSES:
        return False
    return status == "queued" or status in UPLOAD_OPEN_STATUSES


def contribution_state(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """The wire shape of §5b.5."""
    if not row:
        return None
    status = _text(row.get("status")) or "queued"
    return {
        "assetId": str(row["asset_id"]),
        "assetType": _text(row.get("asset_type")),
        "releaseId": str(row["release_id"]),
        "contributionId": _text(row.get("contribution_id")) or None,
        "status": status,
        "uploaded": bool(row.get("uploaded")),
        "settled": status in SETTLED_STATUSES,
        "error": _text(row.get("last_error")) or None,
        "createdAt": row.get("created_at"),
        "updatedAt": row.get("updated_at"),
    }


def asset_payload(row: dict[str, Any]) -> dict[str, Any]:
    """The leg 1 payload. Fixed apart from the three ids: `original`, because
    the user confirmed they made it; CC0, because the contributor is
    pseudonymous and an attribution licence would have nobody to name (§6)."""
    return {
        "assetId": str(row["asset_id"]),
        "releaseId": str(row["release_id"]),
        "assetType": _text(row.get("asset_type")),
        "attestation": "original",
        "rightsAttestationVersion": "asset-rights-1",
        "license": "cc0-1.0",
    }


# --- the offer ---------------------------------------------------------------


def evaluate_offer(
    conn: Any,
    *,
    movie: dict[str, Any],
    scan: dict[str, Any],
    data_dir: Path,
    owner_enabled: bool,
) -> dict[str, Any]:
    """Everything the confirmation sheet shows, and the first refusal, if any.

    The same function answers `GET` and guards `POST`, so the sheet can never
    offer what the send then refuses. The order of the checks is the order of
    usefulness to the reader: a back that is not a cover first, a switch they
    cannot flip next, then the facts of this image.
    """
    asset_type = asset_type_for_label(scan.get("label"))
    release = resolve_release(conn, movie) if asset_type else None
    check: dict[str, Any] = {"width": None, "height": None, "passes": False, "reason": None}
    path = stored_image_path(data_dir, scan.get("storage_key"))
    if path is not None:
        try:
            width, height = measure_image(path)
        except Exception:
            path = None
        else:
            problem = cover_shape_problem(width, height)
            check = {"width": width, "height": height, "passes": problem is None, "reason": problem}
    reason: str | None = None
    if not asset_type:
        reason = "not_a_cover"
    elif not owner_enabled:
        reason = "contribution_disabled"
    elif not release:
        reason = "release_unresolved"
    elif path is None:
        reason = "image_unavailable"
    elif check["reason"]:
        reason = check["reason"]
    return {
        "assetType": asset_type,
        "release": release,
        "check": check,
        "reason": reason,
    }


REFUSAL_STATUS = {
    "not_a_cover": 409,
    "contribution_disabled": 403,
    "release_unresolved": 409,
    "image_unavailable": 409,
    "image_too_small": 422,
    "image_aspect_invalid": 422,
}

REFUSAL_MESSAGES = {
    "not_a_cover": "Only an image labelled front or back can be sent as a cover.",
    "contribution_disabled": "Contributions to MovieVault are switched off on this server.",
    "release_unresolved": "This film does not resolve to a MovieVault release.",
    "image_unavailable": "The stored image file is missing.",
    "image_too_small": "A cover needs at least 600 by 850 pixels.",
    "image_aspect_invalid": "A cover must be between 0.62 and 0.85 as wide as it is high.",
}


def refusal(code: str) -> AssetContributionRefused:
    return AssetContributionRefused(code, REFUSAL_MESSAGES.get(code, code), REFUSAL_STATUS.get(code, 409))


# --- the send ----------------------------------------------------------------


def run_send(
    row: dict[str, Any],
    *,
    read_image: Callable[[], bytes],
    submit: Callable[[dict[str, Any]], dict[str, Any]],
    upload: Callable[[str, bytes], dict[str, Any]],
    update: Callable[..., None],
) -> dict[str, Any]:
    """Both legs, for one row, as far as they will go.

    Repeats leg 1 on every attempt until the bytes have arrived: MovieVault
    returns the contribution it holds for the same key, so an attempt that died
    between the legs finishes here instead of leaving a contribution without an
    image. A transport failure is raised for the caller to retry; a refusal is
    recorded as `failed` and ends the send.

    The callables are the network and the database, passed in so the order and
    the decisions can be tested without either.
    """
    if not needs_send(row):
        return {"outcome": "nothing_to_do", "status": _text(row.get("status"))}

    try:
        body, width, height = strip_metadata(read_image())
    except AssetContributionRefused as exc:
        update(status="failed", last_error=exc.code)
        return {"outcome": "refused", "error": exc.code}
    except (OSError, ValueError, Image.DecompressionBombError):
        # A file that no longer decodes is as gone as a missing one.
        update(status="failed", last_error="image_unavailable")
        return {"outcome": "refused", "error": "image_unavailable"}
    problem = cover_shape_problem(width, height)
    if problem:
        # The route checked the stored image; this checks what is actually
        # sent. They agree unless the file changed in between, and if it did
        # the second answer is the one that counts.
        update(status="failed", last_error=problem)
        return {"outcome": "refused", "error": problem}

    try:
        answer = submit(asset_payload(row))
    except MovieVaultContributionError as exc:
        if not exc.retryable:
            update(status="failed", last_error=exc.code)
        raise
    contribution_id = _text(answer.get("contributionId"))
    status = _text(answer.get("status")) or "pending"
    update(contribution_id=contribution_id or None, status=status, last_error=None)
    if status not in UPLOAD_OPEN_STATUSES:
        # Decided before the bytes arrived (a moderator rejected it, or it is a
        # re-proposal MovieVault closed). An upload would be refused.
        return {"outcome": "closed", "contributionId": contribution_id, "status": status}

    try:
        upload(str(row["asset_id"]), body)
    except MovieVaultContributionError as exc:
        if exc.code != "asset_upload_closed":
            if not exc.retryable:
                # A 422 included: MovieVault would take a better image under
                # this assetId, but a media asset's bytes never change, so the
                # same bytes would be refused again (§5b.6 item 9).
                update(status="failed", last_error=exc.code)
            raise
        # Accepted earlier, answer lost: the image is there.
    update(uploaded=True, last_error=None)
    return {"outcome": "uploaded", "contributionId": contribution_id, "status": status}

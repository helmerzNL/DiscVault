"""Barcodes of a collection, shared with MovieVault after consent.

MovieVault looks them up at its own sources, so the next person who scans that disc gets an
answer at once. Only numbers the downloaded catalogue does not know are sent. The audio tracks
and discs of those releases follow in requests of their own, when somebody here recorded them.
Rules: App-Guidance ``projects/movievault/shared-collections.md``.

What was sent is stored here (``movievault_shared_barcodes``). Every pass compares that with what
may be shared now and first takes back the difference: MovieVault forgets who sent those
barcodes and keeps the numbers. Switching off, deleting a film, removing an
account and the owner's switch all end up there, so none of them needs code of its own.
"""

from __future__ import annotations

import hashlib
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_movievault_v2_contributions as contributions
    from .next_audit import audit_event
    from .next_movievault_v2_field_corrections import (
        _active_generation,
        _audio_tracks,
        _barcode_lookup_hashes,
    )
    from .next_ownership import actor_or_instance_owner_id
    from .next_product_identifiers import gs1_check_digit_ok
    from .next_settings_store import _set_setting, _setting_value, _table_exists
except ImportError:  # pragma: no cover - direct module execution
    import next_movievault_v2_contributions as contributions
    from next_audit import audit_event
    from next_movievault_v2_field_corrections import (
        _active_generation,
        _audio_tracks,
        _barcode_lookup_hashes,
    )
    from next_ownership import actor_or_instance_owner_id
    from next_product_identifiers import gs1_check_digit_ok
    from next_settings_store import _set_setting, _setting_value, _table_exists

logger = logging.getLogger(__name__)

TABLE = "movievault_shared_barcodes"
CONSENTS = "movievault_shared_barcode_consents"
STATE_KEY = "movievault_shared_barcodes_state"
BATCH = 100
#: A film added today was probably just looked up anonymously. Sending its barcode with our
#: signature in the same minutes would tie the two together.
QUIET_AFTER_ADDING = timedelta(days=1)
#: Between two batches, in minutes.
SPREAD_MINUTES = (10, 20)
PASS_SECONDS = 60
#: A reset waits for the withdrawal, but not for ever.
RESET_SECONDS = 20
#: One request with tracks and discs, and the size it stays under (the route takes 256 KiB).
DISC_BATCH = 25
DISC_BYTES = 200_000
#: What `shared-discs-1` takes for one release.
MAX_TRACKS = 50
MAX_DISCS = 30
#: How long to wait before looking again, when every disc was sent.
DISCS_IDLE = timedelta(hours=1)
#: The import plugin whose details need the declaration, and are marked as coming from there.
CLZ_IMPORT = "import_clz_movies"
#: MovieVault refuses everything from this identity, a withdrawal included.
IDENTITY_GONE = frozenset({"instance_blocked", "instance_retired"})


def available(conn) -> bool:
    return _table_exists(conn, TABLE)


# --- Which barcodes ----------------------------------------------------------------


def printed_barcode(value: Any) -> str | None:
    """The barcode as MovieVault keeps it, or None when it is not one."""
    digits = re.sub(r"[\s-]", "", str(value or ""))
    if len(digits) not in (8, 12, 13, 14) or not digits.isascii() or not gs1_check_digit_ok(digits):
        return None
    # A camera reads a UPC with a 0 in front.
    return digits[1:] if len(digits) == 13 and digits.startswith("0") else digits


def _collection(conn, users: list[Any], *, owner_id: Any, added_before: datetime | None = None) -> set[str]:
    """The barcodes on the films and box sets of these users."""
    if not users:
        return set()
    # Rows from before accounts existed belong to nobody, which is the instance owner.
    where = """
        t.deleted_at IS NULL AND t.barcode IS NOT NULL
        AND COALESCE(t.owner_id, %(owner)s) = ANY(%(users)s::uuid[])
        AND COALESCE(t.metadata->>'demo_library', '') <> 'true'
        AND (%(before)s::timestamptz IS NULL OR t.created_at < %(before)s::timestamptz)
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT t.barcode FROM movies t WHERE {where}
            UNION
            SELECT t.barcode FROM containers t WHERE {where} AND t.container_type = 'box_set'
            """,
            {"owner": owner_id, "users": [str(user) for user in users], "before": added_before},
        )
        rows = cur.fetchall()
    return {barcode for barcode in (printed_barcode(row["barcode"]) for row in rows) if barcode}


def unknown_barcodes(conn, barcodes: set[str]) -> set[str] | None:
    """Those the catalogue does not have. None without a catalogue: then nobody can tell."""
    generation = _active_generation(conn)
    if not generation:
        return None
    hashes = {barcode: _barcode_lookup_hashes(barcode) for barcode in barcodes}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT lookup_hash FROM movievault_v2_lookup_hashes"
            " WHERE generation = %s AND lookup_hash = ANY(%s)",
            (generation, [value for values in hashes.values() for value in values]),
        )
        known = {row["lookup_hash"] for row in cur.fetchall()}
    return {barcode for barcode, values in hashes.items() if not known.intersection(values)}


# --- What is on them ---------------------------------------------------------------

#: The films whose disc details may travel. Without `import_source` somebody entered them here.
#: The last import wins that key, so any other import means the barcode alone.
_DISC_FILMS = f"""
    FROM movies m
    LEFT JOIN movie_technical_specs s ON s.movie_id = m.id
    LEFT JOIN {CONSENTS} c ON c.user_id = COALESCE(m.owner_id, %(owner)s)
    WHERE m.deleted_at IS NULL AND m.barcode IS NOT NULL
      AND COALESCE(m.owner_id, %(owner)s) = ANY(%(users)s::uuid[])
      AND COALESCE(m.metadata->>'demo_library', '') <> 'true'
"""


def _disc_type(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if re.fullmatch(r"[a-z0-9_]{1,40}", text) else None


def _shared_discs(rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The discs of a release in order, or None when one of them cannot be told in full."""
    if not 0 < len(rows) <= MAX_DISCS:
        return None
    discs = []
    for row in rows:
        disc: dict[str, Any] = {}
        for wire, column in (("discType", "disc_type"), ("discRole", "disc_role")):
            if value := _disc_type(row.get(column)):
                disc[wire] = value
        if row.get("audio_tracks"):
            tracks = _audio_tracks(row["audio_tracks"])
            if tracks is None or len(tracks) > MAX_TRACKS:
                return None
            disc["audioTracks"] = tracks
        discs.append(disc)
    return discs


def disc_item(row: dict[str, Any]) -> dict[str, Any] | None:
    """What this release may tell about its discs, or None when that is nothing.

    A value a source filled in stays home: MovieVault would hear its own answer back as if
    somebody had read it off the disc.
    """
    source = row.get("import_source")
    if source and not (source == CLZ_IMPORT and row.get("own_copies")):
        return None
    barcode = printed_barcode(row["barcode"])
    if barcode is None:
        return None
    filled = set(row.get("filled_by_source") or ())
    item: dict[str, Any] = {}
    if not filled & {"audio_tracks", "audioTracks", "discs"}:
        tracks = _audio_tracks(row.get("audio_tracks"))
        if tracks and len(tracks) <= MAX_TRACKS:
            item["audioTracks"] = tracks
        if discs := _shared_discs(row.get("discs") or []):
            item["discs"] = discs
    if "discs" in item:
        item["discCount"] = len(item["discs"])
    elif not filled & {"disc_count", "discCount"} and row.get("disc_count") in range(1, 100):
        item["discCount"] = row["disc_count"]
    if not item:
        return None
    return {"barcode": barcode, "origin": "clz" if source else "own", **item}


def _item_hash(item: dict[str, Any]) -> str:
    return hashlib.sha256(contributions.canonical_json(item)).hexdigest()


def _waiting_discs(conn, users: list[Any], *, owner_id: Any) -> dict[str, dict[str, Any]]:
    """Per shared barcode what MovieVault was not told yet, by the hash of what it would get."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT barcode, discs_hash FROM {TABLE}")
        told = {row["barcode"]: row["discs_hash"] for row in cur.fetchall()}
        if not told or not users:
            return {}
        cur.execute(
            f"""
            SELECT m.barcode, m.disc_count, m.metadata->>'import_source' AS import_source,
                   s.audio_tracks, c.own_copies,
                   (SELECT jsonb_agg(jsonb_build_object(
                               'disc_type', d.disc_type, 'disc_role', d.disc_role,
                               'audio_tracks', d.audio_tracks) ORDER BY d.sort_order, d.created_at)
                      FROM movie_discs d WHERE d.movie_id = m.id) AS discs,
                   (SELECT array_agg(DISTINCT p.field_name) FROM metadata_field_provenance p
                     WHERE p.entity_type = 'movie' AND p.entity_id = m.id) AS filled_by_source
            {_DISC_FILMS}
            ORDER BY m.created_at, m.id
            """,
            {"owner": owner_id, "users": [str(user) for user in users]},
        )
        rows = cur.fetchall()
    waiting: dict[str, dict[str, Any]] = {}
    # Of two copies of one release the first with something to tell speaks for both.
    seen: set[str] = set()
    for row in rows:
        item = disc_item(row)
        if item is None or item["barcode"] not in told or item["barcode"] in seen:
            continue
        seen.add(item["barcode"])
        digest = _item_hash(item)
        if digest != told[item["barcode"]]:
            waiting[digest] = item
    return waiting


def _send_discs(conn, users: list[Any], *, owner_id: Any) -> int:
    waiting = _waiting_discs(conn, users, owner_id=owner_id)
    if not waiting:
        return 0
    batch: list[tuple[str, dict[str, Any]]] = []
    size = 0
    for digest, item in random.sample(sorted(waiting.items()), min(DISC_BATCH, len(waiting))):
        size += len(contributions.canonical_json(item)) + 1
        if batch and size > DISC_BYTES:
            break
        batch.append((digest, item))
    contributions.submit_shared_discs(conn, [item for _, item in batch])
    with conn.cursor() as cur:
        cur.executemany(
            f"UPDATE {TABLE} SET discs_hash = %s WHERE barcode = %s",
            [(digest, item["barcode"]) for digest, item in batch],
        )
    return len(batch)


def _sent(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT barcode FROM {TABLE}")
        return {row["barcode"] for row in cur.fetchall()}


def _consenting_users(conn) -> list[Any]:
    if not contributions.owner_contribution_enabled(conn):
        return []
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT c.user_id FROM {CONSENTS} c JOIN users u ON u.id = c.user_id AND u.status = 'active'"
            " WHERE c.enabled"
        )
        return [row["user_id"] for row in cur.fetchall()]


# --- Sending -----------------------------------------------------------------------


def _state(conn) -> dict[str, Any]:
    value = _setting_value(conn, STATE_KEY, {})
    return value if isinstance(value, dict) else {}


def _due(state: dict[str, Any], key: str, now: datetime) -> bool:
    try:
        return datetime.fromisoformat(state[key]) <= now
    except (KeyError, TypeError, ValueError):
        return True


def _wait_after(exc: contributions.MovieVaultContributionError) -> timedelta:
    # A day for the daily limit, and for a MovieVault from before this route existed.
    return timedelta(hours=1) if exc.retryable and exc.code != "rate_limited" else timedelta(days=1)


def _forget(conn, barcodes: list[str] | None = None) -> None:
    with conn.cursor() as cur:
        if barcodes is None:
            cur.execute(f"DELETE FROM {TABLE}")
        else:
            cur.execute(f"DELETE FROM {TABLE} WHERE barcode = ANY(%s)", (barcodes,))


def _withdraw(conn, barcodes: list[str]) -> None:
    # Without an identity nothing was sent under it, and one is never made to say goodbye.
    if contributions.registration_state(conn).get("registered"):
        contributions.submit_shared_barcodes(conn, barcodes, withdraw=True)
    _forget(conn, barcodes)


def run_pass(conn, *, now: datetime | None = None) -> dict[str, int]:
    """One step: take back at most one batch, else send at most one of barcodes or of discs."""
    now = now or datetime.now(timezone.utc)
    result = {"sent": 0, "withdrawn": 0, "discs": 0}
    if not available(conn):
        return result
    with conn.cursor() as cur:
        # Two workers would send the same batch.
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS mine", (TABLE,))
        if not cur.fetchone()["mine"]:
            return result
    users = _consenting_users(conn)
    sent = _sent(conn)
    if not users and not sent:
        return result
    state = _state(conn)
    if not _due(state, "retryAt", now):
        return result
    owner_id = actor_or_instance_owner_id(conn)
    gone = sorted(sent - _collection(conn, users, owner_id=owner_id))
    try:
        if gone:
            batch = gone[:BATCH]
            _withdraw(conn, batch)
            result["withdrawn"] = len(batch)
        elif _due(state, "sendAfter", now):
            settled = _collection(conn, users, owner_id=owner_id, added_before=now - QUIET_AFTER_ADDING)
            waiting = sorted(unknown_barcodes(conn, settled - sent) or ())
            if waiting:
                # A random pick, so a batch does not show which discs came in together.
                batch = random.sample(waiting, min(BATCH, len(waiting)))
                contributions.submit_shared_barcodes(conn, batch)
                with conn.cursor() as cur:
                    cur.executemany(
                        f"INSERT INTO {TABLE} (barcode) VALUES (%s) ON CONFLICT DO NOTHING",
                        [(barcode,) for barcode in batch],
                    )
                result["sent"] = len(batch)
            elif users and _due(state, "discsAfter", now):
                try:
                    result["discs"] = _send_discs(conn, users, owner_id=owner_id)
                except contributions.MovieVaultContributionError as exc:
                    if exc.code in IDENTITY_GONE:
                        raise
                    # A MovieVault without this route still takes barcodes.
                    logger.warning("Sharing discs with MovieVault stopped for now: %s", exc.code)
                    state["discsAfter"] = (now + _wait_after(exc)).isoformat()
                    _set_setting(conn, STATE_KEY, state)
                    return result
                if not result["discs"]:
                    state["discsAfter"] = (now + DISCS_IDLE).isoformat()
                    _set_setting(conn, STATE_KEY, state)
            if result["sent"] or result["discs"]:
                state["sendAfter"] = (now + timedelta(minutes=random.uniform(*SPREAD_MINUTES))).isoformat()
    except contributions.MovieVaultContributionError as exc:
        logger.warning("Sharing barcodes with MovieVault stopped for now: %s", exc.code)
        if exc.code in IDENTITY_GONE:
            contributions.disable_after_block(conn)
            _forget(conn)
        state["retryAt"] = (now + _wait_after(exc)).isoformat()
        state["lastError"] = exc.code
        _set_setting(conn, STATE_KEY, state)
        return result
    if any(result.values()):
        state.pop("retryAt", None)
        state.pop("lastError", None)
        _set_setting(conn, STATE_KEY, state)
    return result


def withdraw_all(conn) -> bool:
    """Before this installation drops its identity: afterwards MovieVault cannot tell which were ours."""
    if not available(conn):
        return True
    waiting = sorted(_sent(conn))
    complete = True
    deadline = time.monotonic() + RESET_SECONDS
    try:
        for start in range(0, len(waiting), BATCH):
            if time.monotonic() > deadline:
                complete = False
                break
            _withdraw(conn, waiting[start : start + BATCH])
    except contributions.MovieVaultContributionError as exc:
        logger.warning("Not every shared barcode was withdrawn before the reset: %s", exc.code)
        complete = False
    _forget(conn)
    _set_setting(conn, STATE_KEY, {})
    return complete


_next_pass = 0.0


def run_worker_pass(connect) -> None:
    """Called on every poll of the worker; returns at once unless a pass is due."""
    global _next_pass
    if time.monotonic() < _next_pass:
        return
    _next_pass = time.monotonic() + PASS_SECONDS
    with connect() as conn, conn.transaction():
        run_pass(conn)


# --- The screen --------------------------------------------------------------------


def _owner_never_chose(conn) -> bool:
    return _setting_value(conn, contributions.CONTRIBUTION_ENABLED_KEY, None) is None


def overview(conn, user_id: Any) -> dict[str, Any]:
    """The numbers somebody sees before deciding, and afterwards how far it is."""
    if not user_id or not available(conn):
        return {"available": False}
    with conn.cursor() as cur:
        cur.execute(f"SELECT enabled, own_copies FROM {CONSENTS} WHERE user_id = %s", (user_id,))
        answer = cur.fetchone()
        owner_id = actor_or_instance_owner_id(conn)
        cur.execute(
            f"SELECT count(*) AS films {_DISC_FILMS} AND m.metadata->>'import_source' = %(clz)s",
            {"owner": owner_id, "users": [str(user_id)], "clz": CLZ_IMPORT},
        )
        from_clz = cur.fetchone()["films"]
    owner_allows = contributions.owner_contribution_enabled(conn)
    # The owner answers for the server as well, as long as they never set that switch. A switch
    # they turned off themselves stays off.
    opens_server = not owner_allows and str(user_id) == str(owner_id) and _owner_never_chose(conn)
    mine = _collection(conn, [user_id], owner_id=owner_id)
    unknown = unknown_barcodes(conn, mine)
    return {
        "available": True,
        "ownerAllows": owner_allows or opens_server,
        "opensServer": opens_server,
        "answered": answer is not None,
        "enabled": bool(answer and answer["enabled"]),
        "clzFilms": from_clz,
        # None: not asked yet.
        "ownCopies": answer["own_copies"] if answer else None,
        "total": len(mine),
        "unknown": None if unknown is None else len(unknown),
        "sent": len(mine & _sent(conn)),
        "lastError": _state(conn).get("lastError") or None,
    }


def set_consent(conn, user_id: Any, enabled: bool, own_copies: bool | None = None) -> None:
    """Store the answer. Without `own_copies` that part stays as it was."""
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {CONSENTS} (user_id, enabled, own_copies) VALUES (%s, %s, %s)"
            " ON CONFLICT (user_id) DO UPDATE SET enabled = EXCLUDED.enabled,"
            f" own_copies = COALESCE(EXCLUDED.own_copies, {CONSENTS}.own_copies)",
            (user_id, enabled, own_copies),
        )
    # What may travel changed, so do not wait for the next look.
    state = _state(conn)
    if state.pop("discsAfter", None):
        _set_setting(conn, STATE_KEY, state)


def register_shared_barcode_routes(flask_app, *, connect, api) -> None:
    @flask_app.route("/api/next/movievault/shared-barcodes", methods=["GET", "PUT"])
    def shared_barcodes():
        from flask import request

        with connect() as conn:
            actor = api.require_next_authenticated_user(conn)
            user_id = actor_or_instance_owner_id(conn, actor)
            if request.method == "PUT":
                # Consent is a person's own answer on the screen with the numbers.
                api.deny_api_token_actor(conn, actor, surface="movievault_shared_barcodes")
                body = request.get_json(silent=True)
                if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
                    raise api.NextApiError("enabled must be true or false", 422)
                if not isinstance(body.get("ownCopies"), (bool, type(None))):
                    raise api.NextApiError("ownCopies must be true or false", 422)
                if not user_id or not available(conn):
                    raise api.NextApiError("Sharing barcodes is not available on this server yet", 503)
                state = overview(conn, user_id)
                if body["enabled"] and not state["ownerAllows"]:
                    raise api.NextApiError("The owner has not allowed contributions to MovieVault", 409)
                with conn.transaction():
                    if body["enabled"] and state["opensServer"]:
                        _set_setting(conn, contributions.CONTRIBUTION_ENABLED_KEY, True)
                        audit_event(
                            conn,
                            event_type="movievault.release_contribution_setting_changed",
                            category="plugins",
                            actor=actor,
                            target_type="setting",
                            target_id=contributions.CONTRIBUTION_ENABLED_KEY,
                            summary="MovieVault release contribution setting changed",
                            metadata={"enabled": True},
                        )
                    set_consent(conn, user_id, body["enabled"], body.get("ownCopies"))
            return api.response({"status": "ok", "sharedBarcodes": overview(conn, user_id)})

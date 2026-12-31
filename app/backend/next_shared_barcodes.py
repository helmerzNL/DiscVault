"""Barcodes of a collection, shared with MovieVault after consent.

MovieVault looks them up at its own sources, so the next person who scans that disc gets an
answer at once. Only numbers the downloaded catalogue does not know are sent, and never anything
beside them. Rules: App-Guidance ``projects/movievault/shared-collections.md``.

What was sent is stored here (``movievault_shared_barcodes``). Every pass compares that with what
may be shared now and first takes back the difference: MovieVault forgets who sent those
barcodes and keeps the numbers. Switching off, deleting a film, removing an
account and the owner's switch all end up there, so none of them needs code of its own.
"""

from __future__ import annotations

import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

try:  # pragma: no cover - package import for tests and local tooling
    from . import next_movievault_v2_contributions as contributions
    from .next_audit import audit_event
    from .next_movievault_v2_field_corrections import _active_generation, _barcode_lookup_hashes
    from .next_ownership import actor_or_instance_owner_id
    from .next_product_identifiers import gs1_check_digit_ok
    from .next_settings_store import _set_setting, _setting_value, _table_exists
except ImportError:  # pragma: no cover - direct module execution
    import next_movievault_v2_contributions as contributions
    from next_audit import audit_event
    from next_movievault_v2_field_corrections import _active_generation, _barcode_lookup_hashes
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
    """One step: take back at most one batch, else send at most one."""
    now = now or datetime.now(timezone.utc)
    result = {"sent": 0, "withdrawn": 0}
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
    if result["sent"] or result["withdrawn"]:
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
        cur.execute(f"SELECT enabled FROM {CONSENTS} WHERE user_id = %s", (user_id,))
        answer = cur.fetchone()
    owner_id = actor_or_instance_owner_id(conn)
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
        "total": len(mine),
        "unknown": None if unknown is None else len(unknown),
        "sent": len(mine & _sent(conn)),
        "lastError": _state(conn).get("lastError") or None,
    }


def set_consent(conn, user_id: Any, enabled: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {CONSENTS} (user_id, enabled) VALUES (%s, %s)"
            " ON CONFLICT (user_id) DO UPDATE SET enabled = EXCLUDED.enabled",
            (user_id, enabled),
        )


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
                    set_consent(conn, user_id, body["enabled"])
            return api.response({"status": "ok", "sharedBarcodes": overview(conn, user_id)})

"""Which titles an artwork pin belongs to.

The pin flags live on ``media_assets.metadata``, and one asset serves every
title that carries the same image. ``pinnedFor`` names the titles that asked
for the pin. An asset pinned before it existed has no list, and its flags keep
applying to every title, as they did.
"""

from __future__ import annotations

from typing import Any

PIN_OWNERS_KEY = "pinnedFor"
PIN_FLAGS = ("lockedPrimary", "locked_primary", "userSelectedPrimary", "user_selected_primary")
OPERATOR_SOURCES = ("upload", "user_upload", "manual_selection")


def pin_flagged(metadata: dict[str, Any]) -> bool:
    return any(metadata.get(flag) for flag in PIN_FLAGS) or metadata.get("source") in OPERATOR_SOURCES


def pinned_for(metadata: dict[str, Any], entity_id: Any) -> bool:
    owners = metadata.get(PIN_OWNERS_KEY)
    return pin_flagged(metadata) and (not isinstance(owners, list) or str(entity_id) in owners)


def pin_owners(cur, media_id: Any, metadata: dict[str, Any]) -> list[str]:
    """The titles this asset is pinned for now."""
    owners = metadata.get(PIN_OWNERS_KEY)
    if isinstance(owners, list):
        return [str(owner) for owner in owners]
    if not pin_flagged(metadata):
        return []
    cur.execute(
        "SELECT entity_id FROM entity_media WHERE media_id=%s AND is_primary=true AND deleted_at IS NULL",
        (media_id,),
    )
    return [str(row["entity_id"] if isinstance(row, dict) else row[0]) for row in cur.fetchall()]


def owners_with(owners: list[str], entity_id: Any) -> list[str]:
    return sorted({*owners, str(entity_id)})

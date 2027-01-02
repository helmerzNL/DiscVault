"""Functional collection backup and restore helpers for DiscVault Next.

The optional user-account scope includes password hashes and Legacy policy, but
never passkeys, decryptable TOTP secrets, recovery material, active auth flows,
invite codes, plugin secrets, subscription state, or notifications.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

try:  # package import for tests and local tooling
    from . import next_media_pins as media_pins
except ImportError:  # gunicorn next_app:app
    import next_media_pins as media_pins


BACKUP_FORMAT = "discvault-next-functional-backup"
BACKUP_FORMAT_VERSION = 2
SUPPORTED_BACKUP_FORMAT_VERSIONS = frozenset({1, 2})
BACKUP_RESTORE_JOB_TYPE = "backup.restore_functional"

DEFAULT_BACKUP_DESCRIPTION = "DiscVault movie collection backup"

# Where the per-archive summaries live, and how they are invalidated. Listing the
# stored backups used to reopen and re-read every archive on every call; the
# summary is now computed once and kept beside the archive it describes. Bump the
# version whenever the stored shape changes -- an entry written by an older build
# is then a miss rather than a wrong answer.
BACKUP_SUMMARY_DIR_NAME = ".summaries"
BACKUP_SUMMARY_CACHE_VERSION = 2

EXCLUDED_SCOPES = (
    "passkeys",
    "totp_secrets",
    "legacy_recovery_codes",
    "legacy_auth_flows",
    "invite_codes",
    "plugin_configuration",
    "plugin_secrets",
    "subscriptions",
    "personal_watchlists",
    "watch_history",
    "wishlist",
    "notifications",
    "push_subscriptions",
)

OPTIONAL_PERSONAL_SCOPES = ("personal_watchlists", "watch_history")

# The top-level data-directory folders that hold media files. ``media`` is where
# DiscVault writes; the others come from the classic library layout.
MEDIA_STORAGE_ROOTS = ("media", "posters", "profiles", "avatars")


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]
    jsonb_columns: frozenset[str] = frozenset()
    conflict: tuple[str, ...] = ()
    #: Rows that stay out of the archive, as a condition on the ones that go in.
    where: str = ""


# MovieVault's cast and crew is downloaded again, and its contract asks to keep it
# out of a backup. A person with a credit from elsewhere goes along.
_NOT_FROM_MOVIEVAULT = (
    "NOT EXISTS (SELECT 1 FROM people held WHERE held.id = {person}"
    " AND held.metadata->>'source_provider' = 'movievault'"
    " AND NOT EXISTS (SELECT 1 FROM movie_credits own"
    " WHERE own.person_id = held.id AND own.source IS DISTINCT FROM 'movievault'))"
)

CORE_BACKUP_TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec(
        "media_assets",
        (
            "id",
            "kind",
            "variant",
            "storage_backend",
            "storage_key",
            "source_url",
            "provider_id",
            "content_type",
            "width",
            "height",
            "size_bytes",
            "sha256",
            "metadata",
            "created_at",
        ),
        frozenset({"metadata"}),
    ),
    # Locations and series come before the films that point at them.
    TableSpec(
        "locations",
        ("id", "public_id", "parent_id", "name", "description", "qr_token", "sort_order",
         "metadata", "created_at", "updated_at"),
        frozenset({"metadata"}),
    ),
    # The shops a film was bought at: the user's own list, before the films.
    TableSpec(
        "purchase_places",
        ("id", "name", "name_key", "created_at", "last_used_at"),
    ),
    TableSpec(
        "series",
        ("id", "public_id", "client_id", "title", "sort_title", "original_title", "start_year",
         "end_year", "overview", "owner_id", "metadata", "deleted_at", "created_at", "updated_at"),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "series_identifiers",
        ("series_id", "provider_id", "identifier_type", "identifier", "created_at"),
    ),
    TableSpec(
        "series_seasons",
        ("id", "public_id", "client_id", "series_id", "season_number", "title", "year", "overview",
         "episode_count", "metadata", "deleted_at", "created_at", "updated_at"),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "series_episodes",
        ("id", "public_id", "client_id", "series_id", "season_id", "episode_number", "title",
         "overview", "air_date", "runtime_minutes", "still_url", "metadata", "deleted_at",
         "created_at", "updated_at"),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "movies",
        (
            "id",
            "public_id",
            "barcode",
            "title",
            "sort_title",
            "original_title",
            "year",
            "release_date",
            "format",
            "edition",
            "edition_type",
            "country",
            "language",
            "original_language",
            "runtime_minutes",
            "overview",
            "notes",
            "rating",
            "rating_votes",
            "purchase_date",
            "purchase_price",
            "purchase_price_currency",
            "for_sale_at",
            "purchase_place_id",
            "estimated_value",
            "estimated_value_currency",
            "location",
            "owner_id",
            "metadata",
            "created_at",
            "updated_at",
            "release_title",
            "location_id",
            "client_id",
            "deleted_at",
            "media_type",
            "series_id",
            "disc_count",
        ),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "movie_identifiers",
        ("movie_id", "provider_id", "identifier", "identifier_type", "created_at"),
    ),
    TableSpec(
        "movie_origin_countries",
        ("movie_id", "country_code", "sort_order", "created_at"),
    ),
    TableSpec("movie_genres", ("movie_id", "genre_key", "created_at")),
    TableSpec(
        "movie_product_identifiers",
        ("movie_id", "identifier_type", "identifier_value", "created_at"),
    ),
    TableSpec(
        "movie_discs",
        ("id", "public_id", "movie_id", "sort_order", "disc_type", "disc_role", "disc_type_other",
         "label", "video_resolution", "video_codecs", "hdr", "screen_ratios", "audio_tracks",
         "subtitles", "regions", "notes", "metadata", "created_at", "updated_at"),
        frozenset({"video_codecs", "hdr", "screen_ratios", "audio_tracks", "subtitles",
                   "regions", "metadata"}),
    ),
    TableSpec("movie_seasons", ("movie_id", "season_id", "series_id", "sort_order", "created_at")),
    TableSpec(
        "movie_episodes",
        ("movie_id", "episode_id", "season_id", "series_id", "sort_order", "created_at"),
    ),
    TableSpec("movie_disc_seasons", ("disc_id", "movie_id", "season_id", "sort_order", "created_at")),
    TableSpec("movie_disc_episodes", ("disc_id", "movie_id", "episode_id", "sort_order", "created_at")),
    # Definitions and values are user data, not recoverable from metadata
    # providers. New backups include them even though older v2 archives may omit them.
    TableSpec(
        "custom_field_definitions",
        ("id", "key", "name", "field_type", "options", "sort_order",
         "archived_at", "created_at", "updated_at", "applies_to", "sync_to_apps"),
        frozenset({"options"}),
    ),
    TableSpec(
        "movie_custom_field_values",
        ("movie_id", "field_id", "value_text", "value_number", "value_date",
         "value_boolean", "created_at", "updated_at"),
    ),
    TableSpec(
        "movie_localizations",
        ("movie_id", "lang", "title", "overview", "created_at", "updated_at"),
    ),
    TableSpec(
        "movie_technical_specs",
        (
            "movie_id",
            "hdr",
            "packaging",
            "carrier_type",
            "outer_packaging",
            "finishes",
            "steelbook_format",
            "screen_ratios",
            "audio_tracks",
            "subtitles",
            "regions",
            "content_ratings",
            "video_resolution",
            "video_codecs",
            "updated_at",
        ),
        # hdr and screen_ratios joined the jsonb set in migration 055;
        # outer_packaging and finishes in 067. Missing one here means every
        # backup taken afterwards restores that column corrupt.
        frozenset(
            {
                "audio_tracks",
                "subtitles",
                "regions",
                "content_ratings",
                "packaging",
                "outer_packaging",
                "finishes",
                "hdr",
                "screen_ratios",
                "video_codecs",
            }
        ),
    ),
    TableSpec(
        "people",
        (
            "id",
            "public_id",
            "name",
            "birth_date",
            "death_date",
            "place_of_birth",
            "known_for",
            "profile_asset_id",
            "metadata",
            "created_at",
            "updated_at",
        ),
        frozenset({"metadata"}),
        where=_NOT_FROM_MOVIEVAULT.format(person="people.id"),
    ),
    TableSpec(
        "person_identifiers",
        ("person_id", "provider_id", "identifier_type", "identifier", "created_at"),
        where=_NOT_FROM_MOVIEVAULT.format(person="person_identifiers.person_id"),
    ),
    TableSpec(
        "person_localizations",
        ("person_id", "lang", "biography", "created_at", "updated_at"),
        where=_NOT_FROM_MOVIEVAULT.format(person="person_localizations.person_id"),
    ),
    TableSpec(
        "movie_credits",
        (
            "id",
            "movie_id",
            "person_id",
            "credit_type",
            "character",
            "job",
            "sort_order",
            "source",
            "created_at",
        ),
        where="source IS DISTINCT FROM 'movievault'",
    ),
    TableSpec(
        "movie_credit_edits",
        ("id", "movie_id", "from_line", "to_line", "removed", "created_by", "job_id", "queued_at", "created_at",
         "import_source"),
        jsonb_columns=frozenset({"from_line", "to_line", "removed"}),
    ),
    # Which release facts an import wrote. Carried so that a restored server
    # still knows what to keep out of anything it shares.
    TableSpec(
        "movie_import_provenance",
        ("id", "movie_id", "plugin_id", "fields", "imported_at"),
        jsonb_columns=frozenset({"fields"}),
    ),
    TableSpec(
        "containers",
        (
            "id",
            "public_id",
            "container_type",
            "title",
            "barcode",
            "badge_label",
            "year",
            "description",
            "notes",
            "primary_movie_id",
            "owner_id",
            "estimated_value",
            "estimated_value_currency",
            "metadata",
            "created_at",
            "updated_at",
            "location_id",
            "deleted_at",
            "client_id",
        ),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "container_custom_field_values",
        ("container_id", "field_id", "value_text", "value_number", "value_date",
         "value_boolean", "created_at", "updated_at"),
    ),
    TableSpec(
        "series_suggestion_answers",
        ("user_id", "series_id", "film_id", "answer", "answered_at"),
    ),
    TableSpec(
        "edition_vault_answers",
        ("user_id", "movie_id", "answered_at"),
    ),
    TableSpec(
        "container_identifiers",
        ("container_id", "provider_id", "identifier_type", "identifier", "created_at"),
    ),
    TableSpec(
        "container_movies",
        ("container_id", "movie_id", "sort_order", "created_at"),
    ),
    TableSpec(
        "collection_items",
        ("collection_id", "item_type", "item_id", "sort_order", "created_at"),
    ),
    TableSpec(
        "entity_media",
        (
            "entity_type",
            "entity_id",
            "media_id",
            "role",
            "is_primary",
            "sort_order",
            "hidden_at",
            "created_at",
            "deleted_at",
            "deleted_by",
            "purge_after",
            "restore_metadata",
            "client_id",
            "label",
            "updated_at",
            "created_by",
        ),
        frozenset({"restore_metadata"}),
    ),
)

# The user's own tags and loans. Part of every backup: nothing else can bring
# them back.
USER_COLLECTION_TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec("tags", ("id", "user_id", "name", "slug", "color", "created_at")),
    TableSpec("movie_tags", ("id", "user_id", "tag_id", "movie_id", "created_at")),
    TableSpec(
        "loans",
        ("id", "user_id", "movie_id", "snapshot", "borrower_name", "borrower_user_id",
         "loaned_at", "due_at", "returned_at", "note", "created_at", "created_by_user_id"),
        frozenset({"snapshot"}),
    ),
    TableSpec(
        "loan_requests",
        ("id", "movie_id", "requester_user_id", "owner_user_id", "snapshot", "borrow_from",
         "return_by", "status", "note", "resulting_loan_id", "decided_at", "created_at",
         "updated_at"),
        frozenset({"snapshot"}),
    ),
)

MEDIA_GROUP_BACKUP_TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec(
        "media_groups",
        (
            "id",
            "public_id",
            "name",
            "created_by",
            "hide_digital",
            "metadata",
            "created_at",
            "updated_at",
        ),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "media_group_movies",
        ("group_id", "movie_id", "metadata", "created_at", "updated_at"),
        frozenset({"metadata"}),
    ),
    TableSpec(
        "media_group_members",
        ("group_id", "user_id", "role", "created_at"),
    ),
)

USER_ACCOUNT_BACKUP_TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec(
        "users",
        (
            "id",
            "username",
            "display_name",
            "first_name",
            "last_name",
            "avatar_asset_id",
            "status",
            "created_at",
            "updated_at",
        ),
    ),
    TableSpec(
        "roles",
        ("id", "key", "name", "description", "system", "created_by", "created_at", "updated_at"),
    ),
    TableSpec(
        "role_permissions",
        ("role_id", "permission_key"),
    ),
    TableSpec(
        "user_roles",
        ("user_id", "role_id", "scope_type", "scope_id", "assigned_by", "assigned_at"),
    ),
    TableSpec(
        "legacy_password_credentials",
        (
            "user_id",
            "password_hash",
            "hash_version",
            "must_change_password",
            "mfa_required",
            "passkey_registration_allowed",
            "credential_expires_at",
            "password_changed_at",
            "last_login_at",
            "created_by",
            "created_at",
            "updated_at",
        ),
    ),
    TableSpec(
        "recovery_codes",
        (
            "id",
            "user_id",
            "code_hash",
            "legacy_code_hash",
            "label",
            "created_at",
            "used_at",
            "expires_at",
        ),
    ),
    TableSpec(
        "api_access_tokens",
        (
            "id",
            "user_id",
            "name",
            "token_hash",
            "scopes",
            "permission_keys",
            "created_by",
            "created_at",
            "last_used_at",
            "expires_at",
            "revoked_at",
            "client_kind",
            "device_id",
            "device_label",
            "device_model",
            "user_agent",
            "last_seen_ip",
            "last_seen_ip_source",
        ),
        frozenset({"scopes", "permission_keys"}),
    ),
)

PERSONAL_LIST_BACKUP_TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec(
        "sold_copies",
        ("id", "user_id", "title", "year", "format", "edition", "barcode", "purchase_date",
         "purchase_price", "purchase_currency", "sold_on", "proceeds", "proceeds_currency", "created_at"),
    ),
    TableSpec(
        "watchlist_items",
        ("id", "user_id", "movie_id", "added_at", "snapshot", "episode_id"),
        frozenset({"snapshot"}),
    ),
    TableSpec(
        "watch_history",
        ("id", "user_id", "movie_id", "watched_at", "created_at", "snapshot", "episode_id"),
        frozenset({"snapshot"}),
    ),
    # Personal scope, so it lands in OPTIONAL_BACKUP_TABLES by derivation and an
    # archive taken before it existed still restores. No jsonb columns.
    TableSpec(
        "movie_user_ratings",
        ("user_id", "movie_id", "score", "rated_at", "created_at", "updated_at"),
    ),
    TableSpec(
        "collection_value_snapshots",
        ("id", "user_id", "scope_type", "scope_id", "captured_on", "base_currency", "total_value",
         "by_currency", "priced_count", "unpriced_count", "captured_at"),
        frozenset({"by_currency"}),
    ),
)

BACKUP_TABLE_SPECS: tuple[TableSpec, ...] = (
    *CORE_BACKUP_TABLE_SPECS,
    *USER_COLLECTION_TABLE_SPECS,
    *MEDIA_GROUP_BACKUP_TABLE_SPECS,
    *USER_ACCOUNT_BACKUP_TABLE_SPECS,
    *PERSONAL_LIST_BACKUP_TABLE_SPECS,
)

BACKUP_TABLES = tuple(spec.name for spec in BACKUP_TABLE_SPECS)
TABLE_SPEC_BY_NAME = {spec.name: spec for spec in BACKUP_TABLE_SPECS}

# Tables that point at films, containers or series and deliberately stay out.
# tests/test_next_backup_restore_postgres.py fails for a table that is in
# neither list, so a new one has to be decided on.
BACKUP_EXCLUDED_TABLES: dict[str, str] = {
    "client_id_mappings": "sync bookkeeping",
    "digital_media_items": "read again from the media server",
    "domain_events": "event log",
    "digital_media_episodes": "read again from the media server",
    "idempotency_records": "sync bookkeeping",
    "movievault_v2_lookup_hashes": "MovieVault catalogue, downloaded again",
    "metadata_field_provenance": "written again by a metadata refresh",
    "movie_credit_lookups": "lookup state, rebuilt",
    "movie_genre_migration_audit": "one-time migration record",
    "edition_vault_discs": "suggestion bookkeeping, rebuilt",
    "movievault_v2_asset_contributions": "outbox and receipts of this server",
    "movievault_v2_contributions": "outbox and receipts of this server",
    "movievault_v2_cover_awaited": "download state",
    "movievault_shared_barcodes": "receipts of this server",
    "movievault_shared_barcode_consents": "consent is asked again on a restored server",
    "sync_changes": "sync feed",
    "user_sync_changes": "sync feed",
    "user_notifications": "notifications",
    "wishlist_items": "the wish list is not part of this backup yet",
    "wishlist_item_shops": "the wish list is not part of this backup yet",
    "wishlist_item_shop_prices": "the wish list is not part of this backup yet",
}
# Columns of backed-up tables that stay out.
BACKUP_EXCLUDED_COLUMNS: dict[str, frozenset[str]] = {
    # Restoring it could undo a sign-out of all sessions.
    "users": frozenset({"sessions_valid_after"}),
    # A restore clears the sign-in lockout.
    "legacy_password_credentials": frozenset({"failed_attempt_count", "first_failed_at", "locked_until"}),
}

# Who a row belongs to. These rows are only restored to a user that exists.
USER_OWNED_TABLES: dict[str, tuple[str, ...]] = {
    "tags": ("user_id",),
    "movie_tags": ("user_id",),
    "loans": ("user_id",),
    "loan_requests": ("requester_user_id", "owner_user_id"),
    "sold_copies": ("user_id",),
    "watchlist_items": ("user_id",),
    "watch_history": ("user_id",),
    "movie_user_ratings": ("user_id",),
    "collection_value_snapshots": ("user_id",),
}
# References to a user that are left alone when that user does not exist.
OPTIONAL_USER_COLUMNS = (
    "created_by", "created_by_user_id", "borrower_user_id", "deleted_by",
)

# Upsert conflict targets (primary key / unique business key) per table. Used so a
# merge restore can update existing rows and a full restore (after wipe) inserts
# cleanly through the same code path.
CONFLICT_KEYS: dict[str, tuple[str, ...]] = {
    "media_assets": ("id",),
    "movies": ("id",),
    "movie_identifiers": ("movie_id", "provider_id", "identifier_type", "identifier"),
    "movie_localizations": ("movie_id", "lang"),
    "movie_user_ratings": ("user_id", "movie_id"),
    "movie_origin_countries": ("movie_id", "country_code"),
    "custom_field_definitions": ("id",),
    "movie_custom_field_values": ("movie_id", "field_id"),
    "movie_technical_specs": ("movie_id",),
    "people": ("id",),
    "person_identifiers": ("person_id", "provider_id", "identifier_type", "identifier"),
    "person_localizations": ("person_id", "lang"),
    "movie_credits": ("id",),
    "movie_credit_edits": ("id",),
    "movie_import_provenance": ("id",),
    "containers": ("id",),
    "container_custom_field_values": ("container_id", "field_id"),
    "container_identifiers": ("container_id", "provider_id", "identifier_type", "identifier"),
    "series_suggestion_answers": ("user_id", "series_id", "film_id"),
    "edition_vault_answers": ("user_id", "movie_id"),
    "container_movies": ("container_id", "movie_id"),
    "collection_items": ("collection_id", "item_type", "item_id"),
    "entity_media": ("entity_type", "entity_id", "media_id", "role"),
    "media_groups": ("id",),
    "media_group_movies": ("group_id", "movie_id"),
    "media_group_members": ("group_id", "user_id"),
    "users": ("id",),
    "roles": ("key",),
    "role_permissions": ("role_id", "permission_key"),
    "user_roles": ("user_id", "role_id", "scope_type", "scope_id"),
    "legacy_password_credentials": ("user_id",),
    "recovery_codes": ("id",),
    "api_access_tokens": ("id",),
    "sold_copies": ("id",),
    "watchlist_items": ("id",),
    "watch_history": ("id",),
    "locations": ("id",),
    "purchase_places": ("id",),
    "series": ("id",),
    "series_identifiers": ("series_id", "provider_id", "identifier_type", "identifier"),
    "series_seasons": ("id",),
    "series_episodes": ("id",),
    "movie_genres": ("movie_id", "genre_key"),
    "movie_product_identifiers": ("movie_id", "identifier_type", "identifier_value"),
    "movie_discs": ("id",),
    "movie_seasons": ("movie_id", "season_id"),
    "movie_episodes": ("movie_id", "episode_id"),
    "movie_disc_seasons": ("disc_id", "season_id"),
    "movie_disc_episodes": ("disc_id", "episode_id"),
    "tags": ("id",),
    "movie_tags": ("user_id", "tag_id", "movie_id"),
    "loans": ("id",),
    "loan_requests": ("id",),
    "collection_value_snapshots": ("id",),
}

# Selectable backup scopes. ``collection`` is mandatory; the rest are opt-in. The two
# artwork scopes share the ``media_assets``/``entity_media`` tables but are filtered by
# media ``kind`` / entity_media ``entity_type`` so film and people artwork stay
# independently selectable.
SCOPE_COLLECTION = "collection"
SCOPE_PEOPLE = "people"
SCOPE_FILM_ARTWORK = "film_artwork"
SCOPE_PEOPLE_ARTWORK = "people_artwork"
SCOPE_MEDIA_GROUPS = "media_groups"
SCOPE_USER_ACCOUNTS = "user_accounts"
SCOPE_PERSONAL_LISTS = "personal_lists"

SCOPE_TABLES: dict[str, tuple[str, ...]] = {
    SCOPE_COLLECTION: (
        "movies",
        "movie_identifiers",
        "movie_origin_countries",
        "custom_field_definitions",
        "movie_custom_field_values",
        "movie_localizations",
        "movie_technical_specs",
        "movie_import_provenance",
        "containers",
        "container_custom_field_values",
        "container_identifiers",
        "container_movies",
        "collection_items",
        "series_suggestion_answers",
        "edition_vault_answers",
        "locations",
        "purchase_places",
        "series",
        "series_identifiers",
        "series_seasons",
        "series_episodes",
        "movie_genres",
        "movie_product_identifiers",
        "movie_discs",
        "movie_seasons",
        "movie_episodes",
        "movie_disc_seasons",
        "movie_disc_episodes",
        "tags",
        "movie_tags",
        "loans",
        "loan_requests",
    ),
    SCOPE_PEOPLE: ("people", "person_identifiers", "person_localizations", "movie_credits", "movie_credit_edits"),
    SCOPE_MEDIA_GROUPS: ("media_groups", "media_group_movies", "media_group_members"),
    SCOPE_USER_ACCOUNTS: (
        "users",
        "roles",
        "role_permissions",
        "user_roles",
        "legacy_password_credentials",
        "recovery_codes",
        "api_access_tokens",
    ),
    SCOPE_PERSONAL_LISTS: (
        "sold_copies",
        "watchlist_items",
        "watch_history",
        "movie_user_ratings",
        "collection_value_snapshots",
    ),
}

ARTWORK_SCOPES: dict[str, dict[str, frozenset[str]]] = {
    SCOPE_FILM_ARTWORK: {
        "kinds": frozenset({"poster", "backdrop", "still", "logo"}),
        "entities": frozenset({"movie", "container", "series"}),
    },
    SCOPE_PEOPLE_ARTWORK: {
        "kinds": frozenset({"profile"}),
        "entities": frozenset({"person"}),
    },
}

# The user's own photographs. No other source has them, so they are part of the
# mandatory collection scope rather than of an artwork choice.
OWN_IMAGE_KIND = "scan"
OWN_IMAGE_ROLE = "scan"
OWN_IMAGE_ENTITIES = frozenset({"movie", "container", "series"})

ALL_SELECTABLE_SCOPES: tuple[str, ...] = (
    SCOPE_COLLECTION,
    SCOPE_PEOPLE,
    SCOPE_FILM_ARTWORK,
    SCOPE_PEOPLE_ARTWORK,
    SCOPE_MEDIA_GROUPS,
    SCOPE_USER_ACCOUNTS,
    SCOPE_PERSONAL_LISTS,
)

# Collection-scope tables that did not exist when the current format version was
# set, and are therefore absent from every archive taken before them.
#
# OPTIONAL_BACKUP_TABLES below is *derived*: everything outside the collection
# scope is optional, everything inside it is mandatory. That rule is right for
# the tables the format was designed around and wrong for any added afterwards --
# adding one to the collection scope makes it required, and every existing
# archive then fails to restore with nothing to warn the user, because
# BACKUP_FORMAT_VERSION has not moved and cannot: the archive is still valid, it
# simply predates the table.
#
# So a collection table added after the fact is named here instead. Bumping the
# format version would be the alternative and is worse -- it would refuse the old
# archives outright rather than reading them as what they are.
COLLECTION_TABLES_ADDED_AFTER_V2: tuple[str, ...] = (
    "movie_origin_countries",
    "custom_field_definitions",
    "movie_custom_field_values",
    "container_custom_field_values",
    "movie_import_provenance",
    "series_suggestion_answers",
    "edition_vault_answers",
    "locations",
    "purchase_places",
    "series",
    "series_identifiers",
    "series_seasons",
    "series_episodes",
    "movie_genres",
    "movie_product_identifiers",
    "movie_discs",
    "movie_seasons",
    "movie_episodes",
    "movie_disc_seasons",
    "movie_disc_episodes",
    "tags",
    "movie_tags",
    "loans",
    "loan_requests",
)

# Tables that older (v1) backups always omitted, plus the new scope-gated tables, are
# all optional members so any scope subset validates and restores. Only the mandatory
# ``collection`` scope tables are strictly required.
OPTIONAL_BACKUP_TABLES = tuple(
    name
    for name in BACKUP_TABLES
    if name not in SCOPE_TABLES[SCOPE_COLLECTION]
    or name in COLLECTION_TABLES_ADDED_AFTER_V2
)

# Full restore removes what the archive replaces, children before parents. A
# table is only touched when the archive carries it and its scope is restored.
# Rows of the tables in RESTORE_STALE_ONLY are kept when the archive has them
# too: deleting and re-adding them would cascade into data it may not carry.
RESTORE_DELETE_ORDER = (
    "media_group_members",
    "media_group_movies",
    "sold_copies",
    "watchlist_items",
    "watch_history",
    "movie_user_ratings",
    "collection_value_snapshots",
    "loan_requests",
    "loans",
    "movie_tags",
    "tags",
    "collection_items",
    "container_movies",
    "container_identifiers",
    "series_suggestion_answers",
    "edition_vault_answers",
    "container_custom_field_values",
    "movie_import_provenance",
    "movie_credit_edits",
    "movie_credits",
    "movie_disc_episodes",
    "movie_disc_seasons",
    "movie_episodes",
    "movie_seasons",
    "movie_discs",
    "movie_technical_specs",
    "movie_localizations",
    "movie_custom_field_values",
    "movie_origin_countries",
    "movie_identifiers",
    "movie_genres",
    "movie_product_identifiers",
    "series_identifiers",
    "containers",
    "movies",
    "series_episodes",
    "series_seasons",
    "series",
    "custom_field_definitions",
    "locations",
    "purchase_places",
    "person_localizations",
    "person_identifiers",
    "people",
)
RESTORE_STALE_ONLY = frozenset({
    "tags", "loans", "loan_requests", "containers", "movies", "series_episodes",
    "series_seasons", "series", "custom_field_definitions", "locations", "purchase_places", "people",
})


def normalize_scopes(scopes: Any) -> list[str]:
    """Return a validated, ordered scope list that always includes ``collection``."""
    if scopes is None:
        return list(ALL_SELECTABLE_SCOPES)
    if isinstance(scopes, str):
        requested = {scopes}
    else:
        requested = {str(scope) for scope in scopes}
    requested.add(SCOPE_COLLECTION)
    return [scope for scope in ALL_SELECTABLE_SCOPES if scope in requested]


def scope_tables_for(scopes: list[str]) -> set[str]:
    """All whole-table backup members covered by the selected scopes."""
    names: set[str] = set()
    for scope in scopes:
        names.update(SCOPE_TABLES.get(scope, ()))
    if SCOPE_COLLECTION in scopes or any(scope in ARTWORK_SCOPES for scope in scopes):
        names.update({"media_assets", "entity_media"})
    return names


def selected_media_kinds(scopes: list[str]) -> set[str]:
    kinds: set[str] = set()
    for scope in scopes:
        if scope in ARTWORK_SCOPES:
            kinds.update(ARTWORK_SCOPES[scope]["kinds"])
    return kinds


def selected_entity_types(scopes: list[str]) -> set[str]:
    entities: set[str] = set()
    for scope in scopes:
        if scope in ARTWORK_SCOPES:
            entities.update(ARTWORK_SCOPES[scope]["entities"])
    return entities




class BackupError(RuntimeError):
    """Raised when a backup archive cannot be validated or restored."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def json_ready(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_ready(item) for item in value]
    if isinstance(value, tuple):
        return [json_ready(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    return value


def backup_storage_dir(data_dir: Path | None = None) -> Path:
    configured = os.environ.get("DISCVAULT_NEXT_BACKUP_DIR") or os.environ.get("BACKUP_DIR")
    if configured:
        return Path(configured).expanduser()
    root = data_dir or Path(os.environ.get("DISCVAULT_LEGACY_DATA_DIR") or "/data")
    return root / "backups"


def safe_backup_filename(value: str) -> str:
    name = Path(str(value or "")).name
    if not name.lower().endswith(".zip") or name in {"", ".", ".."}:
        raise BackupError("Invalid backup file name")
    if "/" in name or "\\" in name:
        raise BackupError("Invalid backup file name")
    return name


def stored_backup_path(backup_dir: Path, file_name: str) -> Path:
    safe_name = safe_backup_filename(file_name)
    root = backup_dir.resolve()
    path = (root / safe_name).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise BackupError("Backup file is outside the backup directory") from exc
    return path


def backup_summary_cache_path(archive: Path) -> Path:
    return archive.parent / BACKUP_SUMMARY_DIR_NAME / f"{archive.name}.json"


def read_backup_summary_cache(archive: Path, stat: os.stat_result) -> dict[str, Any] | None:
    """Return the stored summary for this archive, or None when it cannot be trusted.

    The key is the archive's size and modification time. Anything that rewrites
    the file moves at least one of them, so an archive replaced or edited outside
    DiscVault reads as a miss and is recomputed rather than reported from a stale
    entry.
    """

    try:
        with backup_summary_cache_path(archive).open("r", encoding="utf-8") as handle:
            cached = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(cached, dict):
        return None
    if cached.get("cacheVersion") != BACKUP_SUMMARY_CACHE_VERSION:
        return None
    if cached.get("sizeBytes") != stat.st_size or cached.get("mtimeNs") != stat.st_mtime_ns:
        return None
    return cached


def write_backup_summary_cache(archive: Path, summary: dict[str, Any]) -> bool:
    path = backup_summary_cache_path(archive)
    temp = path.parent / f"{path.name}.{os.getpid()}.tmp"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(summary, handle)
        # Replace rather than write in place: two workers may be listing at the
        # same moment, and a half-written file must never be readable.
        temp.replace(path)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def compute_backup_summary(archive: Path, stat: os.stat_result) -> dict[str, Any]:
    report = validate_backup_zip(archive)
    generator = report.get("generator") or {}
    return {
        "cacheVersion": BACKUP_SUMMARY_CACHE_VERSION,
        "sizeBytes": stat.st_size,
        "mtimeNs": stat.st_mtime_ns,
        "sha256": sha256_file(archive),
        "createdAt": report.get("createdAt"),
        "valid": bool(report.get("valid")),
        "scope": report.get("scope"),
        "description": generator.get("description") or DEFAULT_BACKUP_DESCRIPTION,
        "tables": report.get("tables") or {},
        "warnings": report.get("warnings") or [],
        "errors": report.get("errors") or [],
    }


def backup_archive_summary(archive: Path, *, refresh: bool = False) -> dict[str, Any]:
    """Describe one stored archive for the backup screen.

    Everything expensive -- opening the ZIP, parsing every table out of it,
    validating the relationships between them, and hashing the file -- happens
    once and is then read from a sidecar. `refresh=True` recomputes regardless.
    """

    stat = archive.stat()
    cached = None if refresh else read_backup_summary_cache(archive, stat)
    if cached is None:
        cached = compute_backup_summary(archive, stat)
        # A backup being written right now would be summarised from a partial
        # file. Storing the pre-read stat would make that summary permanent, so
        # only cache when the archive did not move underneath the read.
        try:
            after = archive.stat()
        except OSError:
            after = None
        if after is not None and (after.st_size, after.st_mtime_ns) == (stat.st_size, stat.st_mtime_ns):
            write_backup_summary_cache(archive, cached)
    return {
        "fileName": archive.name,
        "sizeBytes": stat.st_size,
        "modifiedAt": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "createdAt": cached.get("createdAt"),
        "valid": bool(cached.get("valid")),
        "scope": cached.get("scope"),
        "description": cached.get("description") or DEFAULT_BACKUP_DESCRIPTION,
        "sha256": cached.get("sha256"),
        "tables": cached.get("tables") or {},
        "warnings": cached.get("warnings") or [],
        "errors": cached.get("errors") or [],
    }


def prune_backup_summary_cache(backup_dir: Path) -> int:
    """Drop sidecars whose archive is gone, so deleting a backup frees its entry."""

    cache_dir = backup_dir / BACKUP_SUMMARY_DIR_NAME
    removed = 0
    try:
        entries = sorted(cache_dir.glob("*.zip.json"))
    except OSError:
        return 0
    for entry in entries:
        if (backup_dir / entry.name[: -len(".json")]).exists():
            continue
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def list_backup_archives(
    backup_dir: Path,
    *,
    limit: int = 10,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    if not backup_dir.exists():
        return []
    prune_backup_summary_cache(backup_dir)
    items: list[dict[str, Any]] = []
    for path in sorted(backup_dir.glob("*.zip"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            items.append(backup_archive_summary(path, refresh=refresh))
        except OSError:
            continue
        if len(items) >= limit:
            break
    return items


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_storage_key(value: Any) -> str | None:
    text = str(value or "").replace("\\", "/").strip().lstrip("/")
    if not text or text.startswith("remote/"):
        return None
    parts = [part for part in text.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    return "/".join(parts)


def archive_path_for_storage_key(storage_key: str) -> str:
    return f"media/{storage_key}"


def is_media_storage_key(storage_key: str) -> bool:
    """True when a cleaned storage key names a file inside a media folder."""
    parts = storage_key.split("/")
    return (
        len(parts) > 1
        and "\x00" not in storage_key
        and parts[0] in MEDIA_STORAGE_ROOTS
        and clean_storage_key(storage_key) == storage_key
    )


def media_storage_path(data_dir: Path, storage_key: Any) -> Path | None:
    """Resolve a storage key to a file location inside a media folder, or None.

    Symlinks are followed. The folder the key names must resolve to a media
    folder inside the data directory, and the result must stay inside it.
    """
    key = clean_storage_key(storage_key)
    if not key or not is_media_storage_key(key):
        return None
    parts = key.split("/")
    root = data_dir.resolve()
    try:
        media_root = (root / parts[0]).resolve()
        inside = media_root.relative_to(root).parts
        target = (root / Path(*parts)).resolve()
        target.relative_to(media_root)
    except (OSError, ValueError):
        return None
    return target if inside and inside[0] in MEDIA_STORAGE_ROOTS else None


def restorable_media_row(data_dir: Path, row: dict[str, Any]) -> dict[str, Any] | None:
    """Return the media row to restore, or None when its key is not acceptable."""
    key = str(row.get("storage_key") or "")
    if key.startswith("remote/"):
        if "\\" in key or ".." in key.split("/"):
            return None
    elif clean_storage_key(key) != key or media_storage_path(data_dir, key) is None:
        return None
    # The checksum is later used to build file names.
    if row.get("sha256") and not re.fullmatch(r"[A-Za-z0-9_:-]+", str(row["sha256"])):
        row["sha256"] = None
    return row


def backup_includes_user_accounts(backup_zip: Path) -> bool:
    """Whether an archive carries account sections. Unreadable counts as yes."""
    try:
        with zipfile.ZipFile(backup_zip) as zf:
            names = set(zf.namelist())
    except (OSError, zipfile.BadZipFile, ValueError):
        return True
    return any(f"data/{table}.json" in names for table in SCOPE_TABLES[SCOPE_USER_ACCOUNTS])


def safe_zip_name(name: str) -> bool:
    text = str(name or "").replace("\\", "/")
    if not text or text.startswith("/") or ":" in text:
        return False
    parts = [part for part in text.split("/") if part]
    return bool(parts) and all(part not in {".", ".."} for part in parts)


def table_exists(conn, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) AS table_name", (f"public.{table_name}",))
        row = cur.fetchone()
    return bool(row and row.get("table_name"))


def fetch_table_rows(conn, spec: TableSpec) -> list[dict[str, Any]]:
    if not table_exists(conn, spec.name):
        return []
    from psycopg import sql

    columns = [sql.Identifier(column) for column in spec.columns]
    query = sql.SQL("SELECT {columns} FROM {table}").format(
        columns=sql.SQL(", ").join(columns),
        table=sql.Identifier(spec.name),
    )
    if spec.where:
        query += sql.SQL(" WHERE " + spec.where)
    with conn.cursor() as cur:
        cur.execute(query)
        return [dict(row) for row in cur.fetchall()]


def backup_specs(scopes: list[str]) -> tuple[TableSpec, ...]:
    """Return the table specs to export for the selected scopes, in dependency order."""
    selected = scope_tables_for(scopes)
    return tuple(spec for spec in BACKUP_TABLE_SPECS if spec.name in selected)


def write_json(zf: zipfile.ZipFile, name: str, payload: Any) -> None:
    zf.writestr(
        name,
        json.dumps(json_ready(payload), ensure_ascii=False, indent=2, sort_keys=True),
    )


def add_media_files(
    zf: zipfile.ZipFile,
    *,
    media_rows: list[dict[str, Any]],
    data_dir: Path,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    included = 0
    missing = 0
    skipped = 0

    for row in media_rows:
        if str(row.get("storage_backend") or "local") != "local":
            skipped += 1
            continue
        storage_key = clean_storage_key(row.get("storage_key"))
        if not storage_key:
            skipped += 1
            continue
        archive_path = archive_path_for_storage_key(storage_key)
        candidate = media_storage_path(data_dir, storage_key)
        if candidate is None:
            skipped += 1
            continue
        item = {
            "mediaId": row.get("id"),
            "storageKey": storage_key,
            "archivePath": archive_path,
            "sourceUrl": row.get("source_url"),
            "sha256": row.get("sha256"),
            "status": "missing",
        }
        if candidate.is_file():
            zf.write(candidate, archive_path)
            item["status"] = "included"
            item["sizeBytes"] = candidate.stat().st_size
            included += 1
        else:
            missing += 1
        items.append(item)

    return {
        "mode": "embedded_local_files",
        "included": included,
        "missing": missing,
        "skipped": skipped,
        "items": items,
    }


def redact_owner_ids(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**row, "owner_id": None} for row in rows]


def export_functional_backup(
    conn,
    output_path: Path,
    *,
    data_dir: Path,
    scopes: list[str] | None = None,
    include_personal_lists: bool = False,
    generator: dict[str, Any] | None = None,
    requested_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if scopes is None:
        # Backward-compatible default: everything except user accounts; personal
        # lists gated by the legacy flag.
        scopes = [
            SCOPE_COLLECTION,
            SCOPE_PEOPLE,
            SCOPE_FILM_ARTWORK,
            SCOPE_PEOPLE_ARTWORK,
            SCOPE_MEDIA_GROUPS,
        ]
        if include_personal_lists:
            scopes.append(SCOPE_PERSONAL_LISTS)
    scopes = normalize_scopes(scopes)
    include_user_accounts = SCOPE_USER_ACCOUNTS in scopes
    include_personal_lists = SCOPE_PERSONAL_LISTS in scopes
    media_kinds = selected_media_kinds(scopes)
    entity_types = selected_entity_types(scopes)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tables: dict[str, list[dict[str, Any]]] = {}
    table_summary: dict[str, dict[str, Any]] = {}
    for spec in backup_specs(scopes):
        rows = fetch_table_rows(conn, spec)
        if spec.name == "media_assets":
            rows = [row for row in rows if str(row.get("kind") or "") in media_kinds | {OWN_IMAGE_KIND}]
        elif spec.name == "entity_media":
            media_ids = {str(r.get("id")) for r in tables.get("media_assets", [])}
            available = {
                "series": {str(r.get("id")) for r in tables.get("series", []) if r.get("id")},
                "movie": {str(r.get("id")) for r in tables.get("movies", []) if r.get("id")},
                "container": {str(r.get("id")) for r in tables.get("containers", []) if r.get("id")},
                "person": {str(r.get("id")) for r in tables.get("people", []) if r.get("id")},
            }
            rows = [
                row
                for row in rows
                if (
                    str(row.get("entity_type") or "") in entity_types
                    or (
                        row.get("role") == OWN_IMAGE_ROLE
                        and str(row.get("entity_type") or "") in OWN_IMAGE_ENTITIES
                    )
                )
                and str(row.get("media_id")) in media_ids
                and str(row.get("entity_id")) in available.get(str(row.get("entity_type") or ""), set())
            ]
        elif spec.name in {"movies", "containers", "series"} and not include_user_accounts:
            rows = redact_owner_ids(rows)
        elif spec.name == "media_groups" and not include_user_accounts:
            rows = [{**row, "created_by": None} for row in rows]
        tables[spec.name] = rows
        table_summary[spec.name] = {"count": len(rows)}

    excluded_scopes = [
        scope
        for scope in EXCLUDED_SCOPES
        if not (include_personal_lists and scope in OPTIONAL_PERSONAL_SCOPES)
    ]
    manifest = {
        "format": BACKUP_FORMAT,
        "formatVersion": BACKUP_FORMAT_VERSION,
        "scope": "functional_collection",
        "scopes": list(scopes),
        "createdAt": utc_now(),
        "generator": generator or {},
        "requestedBy": {
            "role": requested_by.get("role") if requested_by else None,
        },
        "options": {
            "includePersonalLists": bool(include_personal_lists),
            "includeMediaGroups": SCOPE_MEDIA_GROUPS in scopes,
            "includePeople": SCOPE_PEOPLE in scopes,
            "includeFilmArtwork": SCOPE_FILM_ARTWORK in scopes,
            "includePeopleArtwork": SCOPE_PEOPLE_ARTWORK in scopes,
            "includeUserAccounts": include_user_accounts,
            "includeOwnImages": True,
        },
        "excludedScopes": excluded_scopes,
        "tables": table_summary,
    }

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for table_name, rows in tables.items():
            write_json(zf, f"data/{table_name}.json", tables[table_name])
        manifest["media"] = add_media_files(
            zf,
            media_rows=tables.get("media_assets") or [],
            data_dir=data_dir,
        )
        write_json(zf, "manifest.json", manifest)

    # Summarise the archive we just wrote: it stores the checksum the caller
    # reports, it warms the sidecar so the next backup screen costs nothing, and
    # it reads the ZIP back once -- so a truncated or unwritable archive is
    # caught here instead of sitting on disk looking like a good backup.
    summary = backup_archive_summary(output_path, refresh=True)
    return {
        "fileName": output_path.name,
        "path": str(output_path),
        "sizeBytes": summary["sizeBytes"],
        "sha256": summary.get("sha256"),
        "manifest": manifest,
    }


def load_json_member(zf: zipfile.ZipFile, name: str) -> Any:
    try:
        with zf.open(name) as handle:
            return json.loads(handle.read().decode("utf-8"))
    except KeyError as exc:
        raise BackupError(f"Missing archive member: {name}") from exc
    except json.JSONDecodeError as exc:
        raise BackupError(f"Invalid JSON in archive member: {name}") from exc


def load_backup_tables(zf: zipfile.ZipFile) -> dict[str, list[dict[str, Any]]]:
    tables: dict[str, list[dict[str, Any]]] = {}
    names = set(zf.namelist())
    for table_name in BACKUP_TABLES:
        member = f"data/{table_name}.json"
        if member not in names and table_name in OPTIONAL_BACKUP_TABLES:
            tables[table_name] = []
            continue
        rows = load_json_member(zf, member)
        if not isinstance(rows, list):
            raise BackupError(f"Backup member must be a JSON array: {member}")
        tables[table_name] = [row for row in rows if isinstance(row, dict)]
        if len(tables[table_name]) != len(rows):
            raise BackupError(f"Backup member contains non-object rows: {member}")
    return tables


def validate_relationships(tables: dict[str, list[dict[str, Any]]]) -> list[str]:
    errors: list[str] = []
    movie_ids = {str(row.get("id")) for row in tables.get("movies", []) if row.get("id")}
    person_ids = {str(row.get("id")) for row in tables.get("people", []) if row.get("id")}
    container_ids = {str(row.get("id")) for row in tables.get("containers", []) if row.get("id")}
    custom_field_ids = {str(row.get("id")) for row in tables.get("custom_field_definitions", []) if row.get("id")}
    media_group_ids = {str(row.get("id")) for row in tables.get("media_groups", []) if row.get("id")}
    container_type_by_id = {
        str(row.get("id")): str(row.get("container_type") or "")
        for row in tables.get("containers", [])
        if row.get("id")
    }
    media_ids = {str(row.get("id")) for row in tables.get("media_assets", []) if row.get("id")}

    def check(table: str, column: str, valid: set[str], label: str) -> None:
        for index, row in enumerate(tables.get(table, []), start=1):
            value = row.get(column)
            if value and str(value) not in valid:
                errors.append(f"{table}[{index}].{column} references missing {label}: {value}")

    check("movie_identifiers", "movie_id", movie_ids, "movie")
    check("movie_localizations", "movie_id", movie_ids, "movie")
    check("movie_technical_specs", "movie_id", movie_ids, "movie")
    check("person_identifiers", "person_id", person_ids, "person")
    check("person_localizations", "person_id", person_ids, "person")
    check("movie_credits", "movie_id", movie_ids, "movie")
    check("movie_credits", "person_id", person_ids, "person")
    check("movie_credit_edits", "movie_id", movie_ids, "movie")
    check("movie_import_provenance", "movie_id", movie_ids, "movie")
    check("container_identifiers", "container_id", container_ids, "container")
    check("container_custom_field_values", "container_id", container_ids, "container")
    check("container_custom_field_values", "field_id", custom_field_ids, "custom field")
    check("container_movies", "container_id", container_ids, "container")
    check("container_movies", "movie_id", movie_ids, "movie")
    check("collection_items", "collection_id", container_ids, "collection container")
    if tables.get("media_group_movies"):
        check("media_group_movies", "group_id", media_group_ids, "media group")
        check("media_group_movies", "movie_id", movie_ids, "movie")
    if tables.get("media_group_members"):
        check("media_group_members", "group_id", media_group_ids, "media group")
    if tables.get("watchlist_items"):
        check("watchlist_items", "movie_id", movie_ids, "movie")
    if tables.get("watch_history"):
        check("watch_history", "movie_id", movie_ids, "movie")

    for index, row in enumerate(tables.get("containers", []), start=1):
        primary = row.get("primary_movie_id")
        if primary and str(primary) not in movie_ids:
            errors.append(f"containers[{index}].primary_movie_id references missing movie: {primary}")

    valid_collection_item_sets = {
        "movie": movie_ids,
        "vault": container_ids,
        "box_set": container_ids,
        "collection": container_ids,
    }
    for index, row in enumerate(tables.get("collection_items", []), start=1):
        item_type = str(row.get("item_type") or "")
        item_id = row.get("item_id")
        valid = valid_collection_item_sets.get(item_type)
        if not valid:
            errors.append(f"collection_items[{index}].item_type is invalid: {item_type}")
        elif item_id and str(item_id) not in valid:
            errors.append(f"collection_items[{index}].item_id references missing {item_type}: {item_id}")
        elif item_type in {"vault", "box_set", "collection"} and item_id:
            actual_type = container_type_by_id.get(str(item_id))
            if actual_type != item_type:
                errors.append(
                    f"collection_items[{index}].item_id references {actual_type or 'unknown'} container, expected {item_type}: {item_id}"
                )

    valid_entity_sets = {
        "movie": movie_ids,
        "person": person_ids,
        "container": container_ids,
    }
    for index, row in enumerate(tables.get("entity_media", []), start=1):
        media_id = row.get("media_id")
        entity_type = str(row.get("entity_type") or "")
        entity_id = row.get("entity_id")
        if media_id and str(media_id) not in media_ids:
            errors.append(f"entity_media[{index}].media_id references missing media asset: {media_id}")
        valid = valid_entity_sets.get(entity_type)
        if valid is not None and entity_id and str(entity_id) not in valid:
            errors.append(f"entity_media[{index}].entity_id references missing {entity_type}: {entity_id}")

    return errors


def validate_backup_zip(backup_zip: Path | str) -> dict[str, Any]:
    backup_zip = Path(backup_zip)
    errors: list[str] = []
    warnings: list[str] = []
    if not backup_zip.exists() or not backup_zip.is_file():
        return {
            "valid": False,
            "errors": [f"Backup ZIP not found: {backup_zip}"],
            "warnings": warnings,
        }

    try:
        with zipfile.ZipFile(backup_zip) as zf:
            names = set(zf.namelist())
            unsafe = sorted(name for name in names if not safe_zip_name(name))
            if unsafe:
                errors.append(f"Archive contains unsafe paths: {', '.join(unsafe[:5])}")
            manifest = load_json_member(zf, "manifest.json")
            if manifest.get("format") != BACKUP_FORMAT:
                errors.append(f"Unsupported backup format: {manifest.get('format')}")
            if int(manifest.get("formatVersion") or 0) not in SUPPORTED_BACKUP_FORMAT_VERSIONS:
                errors.append(f"Unsupported backup format version: {manifest.get('formatVersion')}")
            if manifest.get("scope") != "functional_collection":
                errors.append(f"Unsupported backup scope: {manifest.get('scope')}")
            tables = load_backup_tables(zf)
            # Backups made before own photos travelled point at pictures they do
            # not hold. Everything else in them is fine to restore.
            media_ids = {str(row.get("id")) for row in tables.get("media_assets", [])}
            without_photo = [
                row
                for row in tables.get("entity_media", [])
                if row.get("role") == OWN_IMAGE_ROLE and str(row.get("media_id")) not in media_ids
            ]
            checked = dict(tables)
            if without_photo:
                checked["entity_media"] = [
                    row for row in tables["entity_media"] if row not in without_photo
                ]
                warnings.append(
                    f"{len(without_photo)} of your own photos are not in this backup and cannot be restored from it."
                )
            errors.extend(validate_relationships(checked))
            if any("deleted_at" not in row for row in tables.get("movies", [])):
                warnings.append(
                    "This backup does not record deletions; films deleted before it was made may come back."
                )

            table_report = {table: {"count": len(rows)} for table, rows in tables.items()}
            manifest_tables = manifest.get("tables") or {}
            for table, report in table_report.items():
                expected = (manifest_tables.get(table) or {}).get("count")
                if expected is not None and int(expected) != report["count"]:
                    warnings.append(
                        f"Manifest count for {table} is {expected}, but archive contains {report['count']} rows."
                    )

            missing_media = 0
            embedded_media = 0
            outside_media = 0
            for row in tables.get("media_assets", []):
                if str(row.get("storage_backend") or "local") != "local":
                    continue
                storage_key = clean_storage_key(row.get("storage_key"))
                if not storage_key:
                    continue
                if not is_media_storage_key(storage_key):
                    outside_media += 1
                    continue
                archive_path = archive_path_for_storage_key(storage_key)
                if archive_path in names:
                    embedded_media += 1
                else:
                    missing_media += 1
            if outside_media:
                warnings.append(
                    f"{outside_media} media entries are outside the media folders and will not be restored."
                )
            if missing_media:
                warnings.append(f"{missing_media} local media assets are referenced but not embedded in the ZIP.")

            return {
                "valid": not errors,
                "format": manifest.get("format"),
                "formatVersion": manifest.get("formatVersion"),
                "scope": manifest.get("scope"),
                "scopes": manifest.get("scopes") if isinstance(manifest.get("scopes"), list) else None,
                "createdAt": manifest.get("createdAt"),
                "generator": manifest.get("generator") or {},
                "excludedScopes": manifest.get("excludedScopes") or [],
                "tables": table_report,
                "media": {
                    "embedded": embedded_media,
                    "missing": missing_media,
                    "manifest": manifest.get("media") or {},
                },
                "errors": errors,
                "warnings": warnings,
            }
    except (BackupError, zipfile.BadZipFile, OSError, ValueError) as exc:
        return {
            "valid": False,
            "errors": [str(exc)],
            "warnings": warnings,
        }


def backup_restore_plan(conn, backup_zip: Path | str) -> dict[str, Any]:
    backup_zip = Path(backup_zip)
    report = validate_backup_zip(backup_zip)
    if not report.get("valid"):
        return {"valid": False, "report": report, "mediaGroups": {"missing": [], "existing": []}}
    with zipfile.ZipFile(backup_zip) as zf:
        tables = load_backup_tables(zf)

    backup_groups = tables.get("media_groups") or []
    if not backup_groups or not table_exists(conn, "media_groups"):
        return {"valid": True, "report": report, "mediaGroups": {"missing": [], "existing": []}}

    with conn.cursor() as cur:
        cur.execute("SELECT id, public_id, name FROM media_groups")
        existing_rows = [dict(row) for row in cur.fetchall()]
    existing_by_id = {str(row.get("id") or ""): row for row in existing_rows}
    existing_by_public_id = {str(row.get("public_id") or ""): row for row in existing_rows}
    existing_by_name = {str(row.get("name") or "").strip().lower(): row for row in existing_rows}

    missing: list[dict[str, Any]] = []
    existing: list[dict[str, Any]] = []
    for group in backup_groups:
        public_id = str(group.get("public_id") or "")
        name = str(group.get("name") or "")
        source_id = str(group.get("id") or "")
        match = existing_by_id.get(source_id) or existing_by_public_id.get(public_id) or existing_by_name.get(name.strip().lower())
        item = {
            "backupGroupId": group.get("id"),
            "publicId": public_id,
            "name": name,
            "movieCount": sum(1 for row in tables.get("media_group_movies", []) if str(row.get("group_id")) == str(group.get("id"))),
        }
        if match:
            existing.append(
                {
                    **item,
                    "targetGroupId": match.get("id"),
                    "targetPublicId": match.get("public_id"),
                    "targetName": match.get("name"),
                }
            )
        else:
            missing.append(item)
    return {
        "valid": True,
        "report": report,
        "mediaGroups": {
            "missing": missing,
            "existing": existing,
            "availableTargets": existing_rows,
        },
    }


def normalize_group_resolution(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"create": [], "map": {}, "skip": [], "createMissing": False}
    create = value.get("create") if isinstance(value.get("create"), list) else []
    skip = value.get("skip") if isinstance(value.get("skip"), list) else []
    mapping = value.get("map") if isinstance(value.get("map"), dict) else {}
    return {
        "create": [str(item) for item in create],
        "skip": [str(item) for item in skip],
        "map": {str(key): str(target) for key, target in mapping.items() if target},
        "createMissing": bool(value.get("createMissing")),
    }


def group_resolution_key(group: dict[str, Any]) -> str:
    return str(group.get("public_id") or group.get("id") or group.get("name") or "")


def restore_media_files(backup_zip: Path, data_dir: Path, tables: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    restored = 0
    missing = 0
    skipped = 0
    with zipfile.ZipFile(backup_zip) as zf:
        names = set(zf.namelist())
        for row in tables.get("media_assets", []):
            if str(row.get("storage_backend") or "local") != "local":
                skipped += 1
                continue
            storage_key = clean_storage_key(row.get("storage_key"))
            if not storage_key:
                skipped += 1
                continue
            archive_path = archive_path_for_storage_key(storage_key)
            if archive_path not in names:
                missing += 1
                continue
            target = media_storage_path(data_dir, storage_key)
            if target is None:
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(archive_path) as source, target.open("wb") as destination:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    destination.write(chunk)
            restored += 1
    return {"restored": restored, "missing": missing, "skipped": skipped}


def adapt_value(spec: TableSpec, column: str, value: Any) -> Any:
    if spec.name == "custom_field_definitions" and column == "applies_to" and value is None:
        return ["movie"]  # Backups made before container fields were film-only.
    if value is None and column in {"from_line", "to_line"}:
        return None  # "No line" is what adds or removes.
    if column in spec.jsonb_columns:
        from psycopg.types.json import Jsonb

        empty = {} if column in {"metadata", "content_ratings", "snapshot", "by_currency", "restore_metadata"} else []
        return Jsonb(value if value is not None else empty)
    return value


# An archive older than a revocation or a use must not undo it.
KEEP_ONCE_SET = frozenset({("api_access_tokens", "revoked_at"), ("recovery_codes", "used_at")})


def build_upsert_query(spec: TableSpec, *, columns: tuple[str, ...] | None = None, merge: bool = False):
    from psycopg import sql

    columns = spec.columns if columns is None else columns
    conflict = CONFLICT_KEYS.get(spec.name, ())
    insert = sql.SQL("INSERT INTO {table} ({columns}) VALUES ({placeholders})").format(
        table=sql.Identifier(spec.name),
        columns=sql.SQL(", ").join(sql.Identifier(column) for column in columns),
        placeholders=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )
    if not conflict:
        return insert
    update_cols = [col for col in columns if col not in conflict]
    if not update_cols:
        return insert + sql.SQL(" ON CONFLICT ({cols}) DO NOTHING").format(
            cols=sql.SQL(", ").join(sql.Identifier(col) for col in conflict),
        )
    assignments = [
        sql.SQL("{col}=COALESCE({table}.{col}, EXCLUDED.{col})").format(
            table=sql.Identifier(spec.name), col=sql.Identifier(col)
        )
        # A merge adds what is in the archive; it does not undo a deletion.
        if (spec.name, col) in KEEP_ONCE_SET or (merge and col == "deleted_at")
        else sql.SQL("{col}=EXCLUDED.{col}").format(col=sql.Identifier(col))
        for col in update_cols
        if not (merge and spec.name == "custom_field_definitions" and col == "applies_to")
    ]
    if merge and spec.name == "custom_field_definitions" and "applies_to" in update_cols:
        assignments.append(sql.SQL(
            "applies_to=ARRAY(SELECT DISTINCT unnest(custom_field_definitions.applies_to || EXCLUDED.applies_to) ORDER BY 1 DESC)"
        ))
    return insert + sql.SQL(" ON CONFLICT ({cols}) DO UPDATE SET ").format(
        cols=sql.SQL(", ").join(sql.Identifier(col) for col in conflict),
    ) + sql.SQL(", ").join(assignments)


def upsert_rows(
    conn,
    spec: TableSpec,
    rows: list[dict[str, Any]],
    *,
    transform=None,
    merge: bool = True,
) -> dict[str, int]:
    """Upsert rows one at a time, skipping any row that violates a constraint.

    Each row runs inside its own savepoint so a single bad foreign-key or unique
    collision is skipped instead of aborting the whole restore. This makes any
    scope subset safe to restore in either full or merge mode. Only the columns
    a row holds are written: an older archive must not blank what it never knew.
    """
    if not rows or not table_exists(conn, spec.name):
        return {"inserted": 0, "skipped": 0}
    from psycopg import errors as pg_errors

    queries: dict[tuple[str, ...], Any] = {}
    inserted = 0
    skipped = 0
    pending: list[tuple[tuple[str, ...], list[Any]]] = []
    with conn.cursor() as cur:
        for row in rows:
            data = transform(dict(row)) if transform else row
            if data is None:
                skipped += 1
                continue
            columns = tuple(column for column in spec.columns if column in data)
            if spec.name == "custom_field_definitions" and "applies_to" not in columns:
                columns = (*columns, "applies_to")
            if not columns:
                skipped += 1
                continue
            pending.append((columns, [adapt_value(spec, column, data.get(column)) for column in columns]))
        # A second round for rows that had to wait for another row: a parent
        # further down, or a unique value another row was about to give up.
        for final in (False, True):
            failed = []
            for columns, params in pending:
                if columns not in queries:
                    queries[columns] = build_upsert_query(spec, columns=columns, merge=merge)
                try:
                    with conn.transaction():
                        cur.execute(queries[columns], params)
                    inserted += 1
                except pg_errors.IntegrityError:
                    failed.append((columns, params))
            pending = failed
            if final:
                skipped += len(failed)
    return {"inserted": inserted, "skipped": skipped}


def existing_id_set(conn, table: str, column: str = "id") -> set[str]:
    if not table_exists(conn, table):
        return set()
    from psycopg import sql

    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT {col} FROM {table}").format(
            col=sql.Identifier(column), table=sql.Identifier(table)
        ))
        return {str(row[column]) for row in cur.fetchall() if row.get(column) is not None}


def live_purchase_place_ids(conn, archived: list[dict[str, Any]]) -> dict[str, str]:
    """Archive shop id -> id of the shop with that name on this server."""
    if not table_exists(conn, "purchase_places"):
        return {}
    with conn.cursor() as cur:
        cur.execute("SELECT id, name_key FROM purchase_places")
        live = cur.fetchall()
    by_key = {str(row["name_key"]): str(row["id"]) for row in live}
    mapping = {str(row["id"]): str(row["id"]) for row in live}
    for row in archived:
        target = by_key.get(str(row.get("name_key") or ""))
        if row.get("id") and target:
            mapping[str(row["id"])] = target
    return mapping


def map_users(
    conn,
    tables: dict[str, list[dict[str, Any]]],
    names: list[str],
    *,
    fallback_user_id: Any | None,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Give each user-owned row the user it belongs to on this server.

    A user that exists keeps their rows. When all rows in the archive belong to
    one user this server does not know, those are the restoring person's: the
    usual move to a new server. An archive of several users says nothing about
    which of them that person is, so unknown users' rows are left out.
    """
    user_ids = existing_id_set(conn, "users")
    fallback = str(fallback_user_id) if str(fallback_user_id or "") in user_ids else None
    # Every user-owned table of the archive counts, also outside the restore.
    sources = {
        str(row[column])
        for name, columns in USER_OWNED_TABLES.items()
        for row in tables.get(name) or []
        for column in columns
        if row.get(column)
    }
    mapping = {user: user for user in sources & user_ids}
    if len(sources) == 1 and not mapping and fallback:
        mapping[sources.pop()] = fallback

    mapped: dict[str, list[dict[str, Any]]] = {}
    skipped = 0
    for name in names:
        mapped[name] = []
        for row in tables.get(name) or []:
            row = dict(row)
            usable = True
            for column in USER_OWNED_TABLES[name]:
                source = str(row.get(column) or "")
                if source in mapping:
                    row[column] = mapping[source]
                elif source or name != "watch_history":
                    usable = False
            for column in OPTIONAL_USER_COLUMNS:
                if column in row and row[column] and str(row[column]) not in user_ids:
                    row[column] = None
            if usable:
                mapped[name].append(row)
            else:
                skipped += 1
    return mapped, skipped


def remap_tags(conn, tables: dict[str, list[dict[str, Any]]]) -> None:
    """Point rows at the tag a user already has under the same name."""
    if not tables.get("tags") or not table_exists(conn, "tags"):
        return
    with conn.cursor() as cur:
        cur.execute("SELECT id, user_id, slug FROM tags")
        existing = {(str(row["user_id"]), row["slug"]): str(row["id"]) for row in cur.fetchall()}
    remap: dict[str, str] = {}
    for row in tables["tags"]:
        target = existing.get((str(row.get("user_id")), row.get("slug")))
        if target and target != str(row.get("id")):
            remap[str(row.get("id"))] = target
            row["id"] = target
    for row in tables.get("movie_tags") or []:
        row["tag_id"] = remap.get(str(row.get("tag_id")), row.get("tag_id"))


def restored_asset_metadata(
    cur, asset: dict[str, Any], row: dict[str, Any], links: list[dict[str, Any]],
    restored_ids: set[str], *, merge: bool,
) -> dict[str, Any]:
    """The archive's metadata for an asset that now lives under another id.

    A full restore decides the pins of the titles it holds; other titles keep theirs.
    """
    current = dict(asset.get("metadata") or {})
    archived = dict(row.get("metadata") or {})
    kept = [
        owner for owner in media_pins.pin_owners(cur, asset["id"], current)
        if merge or owner not in restored_ids
    ]
    wanted = archived.get(media_pins.PIN_OWNERS_KEY)
    if not isinstance(wanted, list):
        wanted = [
            str(link.get("entity_id")) for link in links
            if media_pins.pin_flagged(archived) and str(link.get("media_id")) == str(row.get("id"))
            and link.get("is_primary") and not link.get("deleted_at")
        ]
    owners = sorted({*kept, *(str(owner) for owner in wanted)})
    metadata = {**current, **archived}
    if owners:
        if not media_pins.pin_flagged(metadata):
            metadata["lockedPrimary"] = True
        metadata[media_pins.PIN_OWNERS_KEY] = owners
    else:
        if media_pins.pin_flagged(current) and not media_pins.pin_flagged(archived):
            for flag in media_pins.PIN_FLAGS:
                metadata.pop(flag, None)
        # An empty list means "pinned for no title"; without it an upload is
        # read as an old pin that holds for every title.
        if isinstance(metadata.get(media_pins.PIN_OWNERS_KEY), list):
            metadata[media_pins.PIN_OWNERS_KEY] = []
    return metadata


def remap_media_assets(
    conn, tables: dict[str, list[dict[str, Any]]], *, data_dir: Path, merge: bool = False
) -> None:
    """Reuse the asset row that already holds the same picture.

    ``(kind, variant, sha256)`` is unique, so inserting the archive's row under
    another id would fail and take every link to the picture with it.
    """
    if not tables.get("media_assets") or not table_exists(conn, "media_assets"):
        return
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, kind, variant, sha256, storage_backend, storage_key, metadata"
            " FROM media_assets WHERE sha256 IS NOT NULL"
        )
        existing = {(row["kind"], row["variant"], row["sha256"]): row for row in cur.fetchall()}
    restored_ids = {
        str(row.get("id"))
        for name in ("movies", "containers", "series")
        for row in tables.get(name) or []
    }
    remap: dict[str, str] = {}
    kept: list[dict[str, Any]] = []
    for row in tables["media_assets"]:
        match = existing.get((row.get("kind"), row.get("variant"), row.get("sha256")))
        if not match or str(match["id"]) == str(row.get("id")):
            kept.append(row)
            continue
        remap[str(row.get("id"))] = str(match["id"])
        current = media_storage_path(data_dir, match["storage_key"])
        restored = media_storage_path(data_dir, row.get("storage_key"))
        if current is not None and not current.is_file() and restored is not None and restored.is_file():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE media_assets SET storage_key=%s WHERE id=%s",
                    (clean_storage_key(row.get("storage_key")), match["id"]),
                )
            match["storage_key"] = row.get("storage_key")
        # The archive's row is written over the one that holds the picture.
        merged = {**row, "id": str(match["id"])}
        merged["storage_backend"] = match["storage_backend"]
        merged["storage_key"] = match["storage_key"]
        if "metadata" in row:
            with conn.cursor() as cur:
                merged["metadata"] = restored_asset_metadata(
                    cur, match, row, tables.get("entity_media") or [], restored_ids, merge=merge
                )
        kept.append(merged)
    tables["media_assets"] = kept
    for name, column in (("entity_media", "media_id"), ("people", "profile_asset_id"), ("users", "avatar_asset_id")):
        for row in tables.get(name) or []:
            if str(row.get(column)) in remap:
                row[column] = remap[str(row[column])]


def delete_replaced_rows(
    conn,
    tables: dict[str, list[dict[str, Any]]],
    names: set[str],
) -> None:
    """Remove what a full restore replaces, for the tables in ``names`` only."""
    from psycopg import sql

    with conn.cursor() as cur:
        for name in RESTORE_DELETE_ORDER:
            if name not in names or not table_exists(conn, name):
                continue
            spec = TABLE_SPEC_BY_NAME[name]
            conditions = [sql.SQL(spec.where)] if spec.where else []
            params: list[Any] = []
            if name in USER_OWNED_TABLES:
                # Only the users the archive speaks for.
                column = USER_OWNED_TABLES[name][-1]
                users = list({str(row[column]) for row in tables.get(name) or [] if row.get(column)})
                if not users:
                    continue
                conditions.append(sql.SQL("{}::text = ANY(%s)").format(sql.Identifier(column)))
                params.append(users)
            if name in RESTORE_STALE_ONLY:
                conditions.append(sql.SQL("NOT (id::text = ANY(%s))"))
                params.append([str(row.get("id")) for row in tables.get(name) or []])
            if name == "custom_field_definitions":
                # Still filled in somewhere the archive says nothing about.
                conditions.extend(
                    sql.SQL("NOT EXISTS (SELECT 1 FROM {table} v WHERE v.field_id = custom_field_definitions.id)")
                    .format(table=sql.Identifier(table))
                    for table in ("movie_custom_field_values", "container_custom_field_values")
                )
            query = sql.SQL("DELETE FROM {}").format(sql.Identifier(name))
            if conditions:
                # ``spec.where`` uses no placeholders, but may hold a literal percent sign.
                query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
                    sql.SQL("(") + condition + sql.SQL(")") for condition in conditions
                )
            cur.execute(query, params or None)


# Unique values that can have moved between records a full restore keeps.
RELEASABLE_UNIQUE_COLUMNS = {
    "movies": ("barcode", "client_id"),
    "containers": ("client_id",),
    "series": ("client_id",),
    "series_seasons": ("client_id", "season_number"),
    "series_episodes": ("client_id", "episode_number"),
}
# NOT NULL numbers, parked above any real one until the upsert writes them back.
PARKED_NUMBER_OFFSET = 1_000_000_000


def release_unique_values(conn, tables: dict[str, list[dict[str, Any]]], names: set[str]) -> None:
    """Let kept rows give up unique values before any of them takes its own back.

    Two films that swapped barcodes since the backup would otherwise block each
    other. Deleting them instead would cascade into data outside the restore.
    """
    from psycopg import sql

    with conn.cursor() as cur:
        for name, columns in RELEASABLE_UNIQUE_COLUMNS.items():
            if name not in names or not table_exists(conn, name):
                continue
            for column in columns:
                for row in tables.get(name) or []:
                    if not row.get("id") or column not in row:
                        continue
                    params: list[Any] = [row["id"], row[column]]
                    if column.endswith("_number"):
                        value = sql.SQL("{column} + {offset}").format(
                            column=sql.Identifier(column), offset=sql.Literal(PARKED_NUMBER_OFFSET)
                        )
                        changed = sql.SQL("({column} IS DISTINCT FROM %s OR (deleted_at IS NOT NULL) <> %s)")
                        params.append(bool(row.get("deleted_at")))
                    else:
                        value = sql.SQL("NULL")
                        changed = sql.SQL("{column} IS DISTINCT FROM %s")
                    cur.execute(
                        sql.SQL("UPDATE {table} SET {column}={value} WHERE id=%s AND ").format(
                            table=sql.Identifier(name), column=sql.Identifier(column), value=value
                        )
                        + changed.format(column=sql.Identifier(column)),
                        params,
                    )


def delete_replaced_media_links(
    conn,
    rows: list[dict[str, Any]],
    *,
    kinds: set[str],
    entity_types: set[str],
    own_images: bool,
) -> None:
    """Remove the artwork links a full restore replaces."""
    if not table_exists(conn, "entity_media") or not table_exists(conn, "media_assets"):
        return
    # An archive that does not record the trash leaves it as it is.
    keep_trash = not all("deleted_at" in row for row in rows)
    trash = " AND em.deleted_at IS NULL" if keep_trash else ""
    with conn.cursor() as cur:
        if kinds and entity_types:
            cur.execute(
                "DELETE FROM entity_media em USING media_assets ma"
                " WHERE ma.id = em.media_id AND ma.kind = ANY(%s) AND em.entity_type = ANY(%s)" + trash,
                (sorted(kinds), sorted(entity_types)),
            )
        if own_images:
            cur.execute(
                "DELETE FROM entity_media em WHERE em.role = %s AND em.entity_type = ANY(%s)" + trash,
                (OWN_IMAGE_ROLE, sorted(OWN_IMAGE_ENTITIES)),
            )


def _row_by_uuid(conn, table: str, row_id: Any) -> dict[str, Any] | None:
    if not row_id or not table_exists(conn, table):
        return None
    from psycopg import sql

    with conn.cursor() as cur:
        cur.execute(
            sql.SQL("SELECT * FROM {table} WHERE id=%s").format(table=sql.Identifier(table)),
            (row_id,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def restore_media_group_links(
    conn,
    tables: dict[str, list[dict[str, Any]]],
    *,
    group_resolution: dict[str, Any] | None = None,
    restore_members: bool = False,
) -> dict[str, Any]:
    if not table_exists(conn, "media_groups") or not table_exists(conn, "media_group_movies"):
        return {"groupsCreated": 0, "groupsMapped": 0, "groupsSkipped": 0, "linksRestored": 0, "membersRestored": 0, "missing": []}

    resolution = normalize_group_resolution(group_resolution)
    backup_groups = tables.get("media_groups") or []
    links = tables.get("media_group_movies") or []
    members = tables.get("media_group_members") or []
    user_ids = existing_id_set(conn, "users")
    with conn.cursor() as cur:
        cur.execute("SELECT id, public_id, name FROM media_groups")
        existing_rows = [dict(row) for row in cur.fetchall()]
    existing_by_id = {str(row.get("id") or ""): row for row in existing_rows}
    existing_by_public_id = {str(row.get("public_id") or ""): row for row in existing_rows}
    existing_by_name = {str(row.get("name") or "").strip().lower(): row for row in existing_rows}

    group_map: dict[str, Any] = {}
    created = 0
    mapped = 0
    skipped = 0
    missing: list[dict[str, Any]] = []

    with conn.cursor() as cur:
        for group in backup_groups:
            source_id = str(group.get("id") or "")
            public_id = str(group.get("public_id") or "")
            name = str(group.get("name") or "")
            key = group_resolution_key(group)
            if key in resolution["skip"] or source_id in resolution["skip"] or public_id in resolution["skip"]:
                skipped += 1
                continue
            explicit_target = (
                resolution["map"].get(source_id)
                or resolution["map"].get(public_id)
                or resolution["map"].get(key)
            )
            if explicit_target:
                target = _row_by_uuid(conn, "media_groups", explicit_target)
                if target:
                    group_map[source_id] = target["id"]
                    mapped += 1
                    continue
            match = existing_by_id.get(source_id) or existing_by_public_id.get(public_id) or existing_by_name.get(name.strip().lower())
            if match:
                group_map[source_id] = match["id"]
                mapped += 1
                continue
            should_create = resolution["createMissing"] or key in resolution["create"] or source_id in resolution["create"] or public_id in resolution["create"]
            if not should_create:
                missing.append(
                    {
                        "backupGroupId": source_id,
                        "publicId": public_id,
                        "name": name,
                        "movieCount": sum(1 for row in links if str(row.get("group_id")) == source_id),
                    }
                )
                continue
            cur.execute(
                """
                INSERT INTO media_groups (
                    id, public_id, name, created_by, hide_digital, metadata, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, now()), COALESCE(%s, now()))
                ON CONFLICT (public_id) DO UPDATE SET
                    name=EXCLUDED.name,
                    hide_digital=EXCLUDED.hide_digital,
                    metadata=EXCLUDED.metadata,
                    updated_at=now()
                RETURNING id
                """,
                (
                    group.get("id"),
                    public_id or f"restored-group-{source_id[:12]}",
                    name or "Restored group",
                    group.get("created_by") if str(group.get("created_by") or "") in user_ids else None,
                    bool(group.get("hide_digital")),
                    adapt_value(TABLE_SPEC_BY_NAME["media_groups"], "metadata", group.get("metadata") or {}),
                    group.get("created_at"),
                    group.get("updated_at"),
                ),
            )
            row = cur.fetchone()
            if row:
                group_map[source_id] = row["id"]
                created += 1

        restored = 0
        for link in links:
            target_group_id = group_map.get(str(link.get("group_id") or ""))
            movie_id = link.get("movie_id")
            if not target_group_id or not movie_id:
                continue
            cur.execute(
                """
                INSERT INTO media_group_movies (group_id, movie_id, metadata, created_at, updated_at)
                VALUES (%s, %s, %s, COALESCE(%s, now()), COALESCE(%s, now()))
                ON CONFLICT (group_id, movie_id) DO UPDATE SET
                    metadata=EXCLUDED.metadata,
                    updated_at=now()
                """,
                (
                    target_group_id,
                    movie_id,
                    adapt_value(TABLE_SPEC_BY_NAME["media_group_movies"], "metadata", link.get("metadata") or {}),
                    link.get("created_at"),
                    link.get("updated_at"),
                ),
            )
            restored += 1

        members_restored = 0
        if restore_members and table_exists(conn, "media_group_members"):
            for member in members:
                target_group_id = group_map.get(str(member.get("group_id") or ""))
                member_user_id = member.get("user_id")
                if not target_group_id or not member_user_id:
                    continue
                if str(member_user_id) not in user_ids:
                    continue
                cur.execute(
                    """
                    INSERT INTO media_group_members (group_id, user_id, role, created_at)
                    VALUES (%s, %s, COALESCE(%s, 'member'), COALESCE(%s, now()))
                    ON CONFLICT (group_id, user_id) DO UPDATE SET
                        role=EXCLUDED.role
                    """,
                    (
                        target_group_id,
                        member_user_id,
                        member.get("role"),
                        member.get("created_at"),
                    ),
                )
                members_restored += 1

    if missing:
        raise BackupError("Media group restore resolution is required")
    return {
        "groupsCreated": created,
        "groupsMapped": mapped,
        "groupsSkipped": skipped,
        "linksRestored": restored,
        "membersRestored": members_restored,
        "missing": missing,
    }


def restore_user_rows(
    conn,
    tables: dict[str, list[dict[str, Any]]],
    names: list[str],
    *,
    merge: bool,
) -> dict[str, dict[str, int]]:
    return {
        name: upsert_rows(conn, TABLE_SPEC_BY_NAME[name], tables.get(name) or [], merge=merge)
        for name in names
    }


def bump_restore_revision(conn, summary: dict[str, Any]) -> int | None:
    if not table_exists(conn, "sync_state"):
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sync_state (id, revision)
            VALUES ('global', 0)
            ON CONFLICT (id) DO NOTHING
            """
        )
        cur.execute(
            """
            UPDATE sync_state
            SET revision = revision + 1,
                updated_at = now()
            WHERE id='global'
            RETURNING revision
            """
        )
        row = cur.fetchone()
        revision = int(row["revision"]) if row else None
        if revision and table_exists(conn, "sync_changes"):
            from psycopg.types.json import Jsonb

            cur.execute(
                """
                INSERT INTO sync_changes (revision, entity_type, entity_id, operation, payload)
                VALUES (%s, 'collection', 'functional', 'restore', %s)
                """,
                (revision, Jsonb(summary)),
            )
    return revision


def restore_user_accounts(conn, tables: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Upsert user accounts: users, roles (remapped by key), permissions, recovery
    codes and API tokens. Passkeys and TOTP secrets are never restored. Legacy
    users with MFA policy enabled are left without a TOTP row so their next
    password login enters enrollment rather than locking them out.
    """
    if not table_exists(conn, "users"):
        return {"skipped": "users table missing"}
    from psycopg import errors as pg_errors

    summary: dict[str, Any] = {}
    media_ids = existing_id_set(conn, "media_assets")

    def user_transform(row: dict[str, Any]) -> dict[str, Any]:
        if str(row.get("avatar_asset_id") or "") not in media_ids:
            row["avatar_asset_id"] = None
        return row

    summary["users"] = upsert_rows(
        conn, TABLE_SPEC_BY_NAME["users"], tables.get("users") or [], transform=user_transform
    )

    user_ids = existing_id_set(conn, "users")

    def legacy_credential_transform(row: dict[str, Any]) -> dict[str, Any] | None:
        if str(row.get("user_id") or "") not in user_ids:
            return None
        if str(row.get("created_by") or "") not in user_ids:
            row["created_by"] = None
        return row

    summary["legacy_password_credentials"] = upsert_rows(
        conn,
        TABLE_SPEC_BY_NAME["legacy_password_credentials"],
        tables.get("legacy_password_credentials") or [],
        transform=legacy_credential_transform,
    )
    restored_legacy_ids = [
        row.get("user_id")
        for row in tables.get("legacy_password_credentials") or []
        if str(row.get("user_id") or "") in user_ids
    ]
    if restored_legacy_ids:
        with conn.cursor() as cur:
            if table_exists(conn, "legacy_password_credentials"):
                cur.execute(
                    """
                    UPDATE legacy_password_credentials
                    SET failed_attempt_count=0, first_failed_at=NULL,
                        locked_until=NULL, updated_at=now()
                    WHERE user_id = ANY(%s)
                    """,
                    (restored_legacy_ids,),
                )
            if table_exists(conn, "legacy_auth_flows"):
                cur.execute("DELETE FROM legacy_auth_flows WHERE user_id = ANY(%s)", (restored_legacy_ids,))
            if table_exists(conn, "legacy_mfa_recovery_codes"):
                cur.execute(
                    "DELETE FROM legacy_mfa_recovery_codes WHERE user_id = ANY(%s)",
                    (restored_legacy_ids,),
                )
            if table_exists(conn, "legacy_totp_credentials"):
                cur.execute(
                    "DELETE FROM legacy_totp_credentials WHERE user_id = ANY(%s)",
                    (restored_legacy_ids,),
                )
        summary["legacy_mfa"] = {
            "requires_reenrollment": sum(
                1
                for row in tables.get("legacy_password_credentials") or []
                if row.get("mfa_required") and str(row.get("user_id") or "") in user_ids
            )
        }

    # Roles: upsert by business key and build a source-id -> target-id remap so
    # role_permissions / user_roles attach to the right (instance-specific) role ids.
    role_remap: dict[str, Any] = {}
    roles_inserted = 0
    roles_skipped = 0
    if table_exists(conn, "roles"):
        with conn.cursor() as cur:
            for role in tables.get("roles") or []:
                key = role.get("key")
                if not key:
                    roles_skipped += 1
                    continue
                created_by = role.get("created_by") if str(role.get("created_by") or "") in user_ids else None
                try:
                    with conn.transaction():
                        cur.execute(
                            """
                            INSERT INTO roles (id, key, name, description, system, created_by, created_at, updated_at)
                            VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, now()), COALESCE(%s, now()))
                            ON CONFLICT (key) DO UPDATE SET
                                name=EXCLUDED.name,
                                description=EXCLUDED.description,
                                updated_at=now()
                            RETURNING id
                            """,
                            (
                                role.get("id"),
                                key,
                                role.get("name") or str(key),
                                role.get("description"),
                                bool(role.get("system")),
                                created_by,
                                role.get("created_at"),
                                role.get("updated_at"),
                            ),
                        )
                        target = cur.fetchone()
                    if target:
                        role_remap[str(role.get("id") or "")] = target["id"]
                        roles_inserted += 1
                except pg_errors.IntegrityError:
                    roles_skipped += 1
    summary["roles"] = {"inserted": roles_inserted, "skipped": roles_skipped}

    def remap_role(row: dict[str, Any]) -> dict[str, Any] | None:
        source = str(row.get("role_id") or "")
        target = role_remap.get(source)
        if not target:
            return None
        row["role_id"] = target
        return row

    summary["role_permissions"] = upsert_rows(
        conn, TABLE_SPEC_BY_NAME["role_permissions"], tables.get("role_permissions") or [], transform=remap_role
    )

    def user_role_transform(row: dict[str, Any]) -> dict[str, Any] | None:
        remapped = remap_role(row)
        if remapped is None:
            return None
        if str(remapped.get("user_id") or "") not in user_ids:
            return None
        if str(remapped.get("assigned_by") or "") not in user_ids:
            remapped["assigned_by"] = None
        return remapped

    summary["user_roles"] = upsert_rows(
        conn, TABLE_SPEC_BY_NAME["user_roles"], tables.get("user_roles") or [], transform=user_role_transform
    )

    summary["recovery_codes"] = upsert_rows(
        conn, TABLE_SPEC_BY_NAME["recovery_codes"], tables.get("recovery_codes") or []
    )

    def token_transform(row: dict[str, Any]) -> dict[str, Any]:
        if str(row.get("created_by") or "") not in user_ids:
            row["created_by"] = None
        return row

    summary["api_access_tokens"] = upsert_rows(
        conn, TABLE_SPEC_BY_NAME["api_access_tokens"], tables.get("api_access_tokens") or [], transform=token_transform
    )
    return summary


# Master FK-safe upsert order for the collection/people/artwork domains. User
# accounts are inserted before movies (owner_id FK); media groups, personal lists
# and people are handled by dedicated helpers / scope gating.
COLLECTION_UPSERT_ORDER = (
    "media_assets",
    "locations",
    "purchase_places",
    "series",
    "series_identifiers",
    "series_seasons",
    "series_episodes",
    "movies",
    "movie_identifiers",
    "movie_origin_countries",
    "custom_field_definitions",
    "movie_custom_field_values",
    "movie_localizations",
    "movie_technical_specs",
    "movie_import_provenance",
    "movie_genres",
    "movie_product_identifiers",
    "movie_discs",
    "movie_seasons",
    "movie_episodes",
    "movie_disc_seasons",
    "movie_disc_episodes",
    "people",
    "person_identifiers",
    "person_localizations",
    "movie_credits",
    "movie_credit_edits",
    "containers",
    "container_custom_field_values",
    "container_identifiers",
    "container_movies",
    "collection_items",
    "series_suggestion_answers",
    "edition_vault_answers",
    "entity_media",
)


def restore_owned_resource(
    row: dict[str, Any],
    *,
    include_user_accounts: bool,
    owner_ids: set[str],
) -> dict[str, Any]:
    if not include_user_accounts or str(row.get("owner_id") or "") not in owner_ids:
        row["owner_id"] = None
    return row


def parents_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order a tree so that every row follows its parent."""
    by_id = {str(row.get("id")): row for row in rows}

    def depth(row: dict[str, Any]) -> int:
        seen: set[str] = set()
        level = 0
        parent = str(row.get("parent_id") or "")
        while parent in by_id and parent not in seen:
            seen.add(parent)
            level += 1
            parent = str(by_id[parent].get("parent_id") or "")
        return level

    return sorted(rows, key=depth)


def restore_functional_backup(
    conn,
    backup_zip: Path,
    *,
    data_dir: Path,
    dry_run: bool = False,
    mode: str = "full",
    scopes: Any | None = None,
    include_personal_lists: bool = False,
    personal_list_user_id: Any | None = None,
    group_resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    report = validate_backup_zip(backup_zip)
    if not report.get("valid"):
        raise BackupError("; ".join(report.get("errors") or ["Backup validation failed"]))

    mode = "merge" if str(mode).lower() == "merge" else "full"

    with zipfile.ZipFile(backup_zip) as zf:
        tables = load_backup_tables(zf)
        members = set(zf.namelist())
        manifest = load_json_member(zf, "manifest.json")
    present = {name for name in BACKUP_TABLES if f"data/{name}.json" in members}

    # Resolve which scopes to restore. Explicit selection wins; otherwise fall back to
    # the backup manifest scopes, then to the legacy personal-lists flag.
    if scopes is None:
        manifest_scopes = report.get("scopes") if isinstance(report.get("scopes"), list) else None
        if manifest_scopes:
            scopes = manifest_scopes
        else:
            scopes = [
                SCOPE_COLLECTION,
                SCOPE_PEOPLE,
                SCOPE_FILM_ARTWORK,
                SCOPE_PEOPLE_ARTWORK,
                SCOPE_MEDIA_GROUPS,
            ]
            if include_personal_lists:
                scopes.append(SCOPE_PERSONAL_LISTS)
    restore_scopes = normalize_scopes(scopes)

    include_user_accounts = SCOPE_USER_ACCOUNTS in restore_scopes
    include_people = SCOPE_PEOPLE in restore_scopes
    include_groups = SCOPE_MEDIA_GROUPS in restore_scopes
    restore_tables = scope_tables_for(restore_scopes)

    if dry_run:
        return {
            "validated": True,
            "dryRun": True,
            "mode": mode,
            "scopes": restore_scopes,
            "report": report,
        }

    wanted_kinds = selected_media_kinds(restore_scopes) | {OWN_IMAGE_KIND}
    wanted_entities = selected_entity_types(restore_scopes)
    # Which pictures the archive itself holds decides what a full restore may
    # replace, whatever was asked for.
    archive_scopes = report.get("scopes")
    archive_kinds = (
        selected_media_kinds(archive_scopes)
        if isinstance(archive_scopes, list)
        else {str(row.get("kind")) for row in tables.get("media_assets", [])}
    )
    replaced_kinds = selected_media_kinds(restore_scopes) & archive_kinds
    replaced_entities = wanted_entities - (set() if "series" in present else {"series"})

    all_media = {str(row.get("id")): row for row in tables.get("media_assets", [])}
    tables["media_assets"] = [
        row for row in tables.get("media_assets", []) if str(row.get("kind")) in wanted_kinds
    ]

    def wanted_link(row: dict[str, Any]) -> bool:
        asset = all_media.get(str(row.get("media_id")))
        if asset is not None and str(asset.get("kind")) not in wanted_kinds:
            return False
        return row.get("role") == OWN_IMAGE_ROLE or str(row.get("entity_type")) in wanted_entities

    tables["entity_media"] = [row for row in tables.get("entity_media", []) if wanted_link(row)]

    media_summary = restore_media_files(backup_zip, data_dir, tables)
    counters: dict[str, Any] = {}
    owned_names = [name for name in USER_OWNED_TABLES if name in restore_tables and name in present]
    with conn.transaction():
        remap_media_assets(conn, tables, data_dir=data_dir, merge=mode == "merge")
        if include_user_accounts:
            counters["user_accounts"] = restore_user_accounts(conn, tables)

        mapped, unknown_user_rows = map_users(
            conn, tables, owned_names, fallback_user_id=personal_list_user_id
        )
        tables.update(mapped)
        remap_tags(conn, tables)

        if mode == "full":
            delete_replaced_media_links(
                conn,
                tables["entity_media"],
                kinds=replaced_kinds,
                entity_types=replaced_entities,
                own_images=bool((manifest.get("options") or {}).get("includeOwnImages")),
            )
            names = {name for name in restore_tables if name in present}
            if not include_user_accounts:
                names.discard("media_group_members")
            delete_replaced_rows(conn, tables, names)
            release_unique_values(conn, tables, names)

        merge = mode == "merge"
        owner_ids = existing_id_set(conn, "users") if include_user_accounts else set()
        user_ids = existing_id_set(conn, "users")
        media_ids_after = existing_id_set(conn, "media_assets")
        location_ids: set[str] = set()
        series_ids: set[str] = set()
        # Archive shop id -> the shop of that name on this server. A merge onto
        # a server that already has "bol.com" keeps one shop, and the films
        # from the archive point at it.
        purchase_place_ids: dict[str, str] = {}

        def owned_resource_transform(row: dict[str, Any]) -> dict[str, Any]:
            row = restore_owned_resource(
                row,
                include_user_accounts=include_user_accounts,
                owner_ids=owner_ids,
            )
            # An owner the archive cannot name leaves the one already there.
            if row["owner_id"] is None:
                del row["owner_id"]
            # A location or series that could not be restored must not cost the row.
            for column, known in (("location_id", location_ids), ("series_id", series_ids)):
                if row.get(column) and str(row[column]) not in known:
                    del row[column]
            if row.get("purchase_place_id"):
                mapped = purchase_place_ids.get(str(row["purchase_place_id"]))
                if mapped:
                    row["purchase_place_id"] = mapped
                else:
                    del row["purchase_place_id"]
            # An archive without the deletion column cannot say what was removed,
            # so a full restore brings its items back. A merge leaves them removed.
            if mode == "full":
                row.setdefault("deleted_at", None)
            return row

        def link_transform(row: dict[str, Any]) -> dict[str, Any]:
            for column in OPTIONAL_USER_COLUMNS:
                if column in row and str(row[column] or "") not in user_ids:
                    del row[column]
            return row

        def person_transform(row: dict[str, Any]) -> dict[str, Any]:
            if str(row.get("profile_asset_id") or "") not in media_ids_after:
                row.pop("profile_asset_id", None)
            return row

        for table_name in COLLECTION_UPSERT_ORDER:
            if table_name not in restore_tables:
                continue
            spec = TABLE_SPEC_BY_NAME[table_name]
            rows = tables.get(table_name) or []
            transform = None
            if table_name in {"movies", "containers"}:
                location_ids = existing_id_set(conn, "locations")
                series_ids = existing_id_set(conn, "series")
                purchase_place_ids = live_purchase_place_ids(conn, tables.get("purchase_places") or [])
            if table_name == "media_assets":
                transform = lambda row: restorable_media_row(data_dir, row)
            elif table_name in {"movies", "containers", "series"}:
                transform = owned_resource_transform
            elif table_name == "people":
                transform = person_transform
            elif table_name == "entity_media":
                transform = link_transform
            elif table_name == "locations":
                rows = parents_first(rows)
            counters[table_name] = upsert_rows(conn, spec, rows, transform=transform, merge=merge)
            if table_name == "media_assets":
                media_ids_after = existing_id_set(conn, "media_assets")

        owned = restore_user_rows(conn, tables, owned_names, merge=merge)
        counters.update(owned)

        group_summary = (
            restore_media_group_links(
                conn,
                tables,
                group_resolution=group_resolution,
                restore_members=include_user_accounts,
            )
            if include_groups
            else {"groupsCreated": 0, "groupsMapped": 0, "groupsSkipped": 0, "linksRestored": 0, "membersRestored": 0, "missing": []}
        )
        personal_summary = {
            "watchlist_items": owned.get("watchlist_items", {}).get("inserted", 0),
            "watch_history": owned.get("watch_history", {}).get("inserted", 0),
            "skippedUnknownUsers": unknown_user_rows,
        }
        revision = bump_restore_revision(
            conn,
            {
                "backupFile": backup_zip.name,
                "mode": mode,
                "scopes": restore_scopes,
                "tables": counters,
                "media": media_summary,
                "mediaGroups": group_summary,
                "personalLists": personal_summary,
            },
        )

    return {
        "validated": True,
        "dryRun": False,
        "mode": mode,
        "scopes": restore_scopes,
        "backupFile": backup_zip.name,
        "tables": counters,
        "media": media_summary,
        "mediaGroups": group_summary,
        "personalLists": personal_summary,
        "revision": revision,
        "report": report,
    }

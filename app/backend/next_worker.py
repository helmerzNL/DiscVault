"""DiscVault Next background worker.

The worker is intentionally small at this stage: it proves the runtime pattern
for long-running work without coupling metadata providers or imports into API
requests. Jobs are claimed with PostgreSQL row locks so multiple workers can run
without processing the same job twice.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import signal
import sys
import time
import unicodedata
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

try:
    from .next_import import ImportError as NextImportError
    from .next_import import NextImporter
    from .next_import import clean_text
    from .next_series import SERIES_IDENTIFIER_TYPE, normalize_series_identifier
    from .next_common import physical_media_format_key
    from .next_common import EDITION_MAX_LENGTH
    from .next_common import shorten_edition
    from .next_common import physical_media_formats_compatible
    from .next_common import import_writer_identifiers
    from .next_common import resolve_import_identity_match
    from .next_common import IMPORT_ROW_LIMIT
    from .next_ownership import actor_or_instance_owner_id
    from .next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from .next_movievault_v2 import movievault_v2_plugin_context
    from .next_plugin_runtime import plugin_config_payload as resolved_plugin_config_payload
    from .next_plugin_runtime import run_plugin_entrypoint
    from .next_metadata import METADATA_REFRESH_JOB_TYPE
    from .next_metadata import PERSON_METADATA_REFRESH_JOB_TYPE
    from .next_metadata import SERIES_METADATA_REFRESH_JOB_TYPE
    from .next_metadata import MOVIE_ORIGIN_BACKFILL_JOB_TYPE
    from .next_metadata import MOVIE_RATING_VOTES_BACKFILL_JOB_TYPE
    from .next_metadata import backfill_movie_rating_votes
    from .next_metadata import backfill_movie_origins
    from .next_metadata import refresh_series_metadata
    from .next_metadata import lookup_metadata_sources
    from .next_product_identifiers import add_movie_identifiers
    from .next_metadata import refresh_movie_metadata
    from .next_metadata import queue_movievault_identity_refreshes
    from .next_metadata import queue_movievault_arrived_cover_refreshes
    from .next_metadata import queue_movievault_remote_poster_refreshes
    from .next_movievault_v2 import enqueue_collection_poster_cache
    from .next_backup import BACKUP_RESTORE_JOB_TYPE
    from .next_scheduled_jobs import SCHEDULED_BACKUP_JOB_TYPE
    from .next_scheduled_jobs import enqueue_due_jobs as enqueue_due_scheduled_jobs
    from .next_film_grouping_store import run_worker_pass as run_film_grouping_pass
    from .next_scheduled_jobs import run_scheduled_backup
    from .next_backup import BackupError as NextBackupError
    from .next_backup import backup_storage_dir
    from .next_audit import audit_event
    from .next_backup import restore_functional_backup
    from .next_price_alerts import PRICE_ALERT_JOB_TYPE
    from .next_price_alerts import run_price_alert_sweep
    from .next_artwork_trash import ARTWORK_TRASH_PURGE_JOB_TYPE
    from . import next_movie_credits
    from . import next_import_provenance
    from . import next_shared_barcodes
    from . import next_movievault_credits
    from . import next_remote_artwork
    from .next_artwork_trash import purge_expired_artwork_trash
    from .next_artwork_trash import purge_interval_hours
    from .next_sync_republish import SYNC_CATALOG_REPUBLISH_JOB_TYPE
    from .next_sync_republish import run_catalog_republish
    from .next_custom_fields import custom_field_definition_rows
    from .next_custom_fields import fill_movie_custom_values
    from .next_database import db_wait_timeout
    from .next_database import discover_migrations
    from .next_database import wait_for_database
    from .next_runtime_secrets import validate_runtime_secrets
    from .next_movievault_v2 import RELEASE_CONTRIBUTION_JOB_TYPE
    from .next_movievault_v2 import CONTRIBUTION_STATUS_JOB_TYPE
    from .next_movievault_v2 import FIELD_CORRECTION_JOB_TYPE
    from .next_movievault_v2 import ASSET_CONTRIBUTION_JOB_TYPE
    from . import next_movievault_v2_assets as movievault_assets
    from .next_movievault_v2_field_corrections import update_contribution_by_contribution_id
    from .next_notifications import create_user_notification
    from .next_movievault_v2_field_corrections import update_contribution_by_job
    from .next_movievault_v2_contributions import (
        TERMINAL_CONTRIBUTION_STATUSES,
        MovieVaultContributionError,
        disable_after_block,
        read_contribution,
        record_failure,
        submit_field_correction,
        submit_release_technical,
        submit_asset,
        upload_asset,
    )
    from .next_movievault_v2_posters import POSTER_CACHE_JOB_TYPE
    from .next_movievault_v2_posters import POSTER_RETRY_BACKOFF_MINUTES
    from .next_movievault_v2_posters import is_transient_poster_error
    from .next_movievault_v2_posters import POSTER_CLEANUP_JOB_TYPE
    from .next_movievault_v2_posters import link_box_set_poster_to_containers
    from .next_movievault_v2_posters import run_poster_cache_job
    from .next_movievault_v2_posters import run_poster_cleanup
    from .next_installation_count import schedule_check as schedule_installation_count_check
    from . import next_import_copy_data
except ImportError:  # pragma: no cover - supports python next_worker.py
    import next_import_copy_data
    from next_import import ImportError as NextImportError
    from next_import import NextImporter
    from next_import import clean_text
    from next_series import SERIES_IDENTIFIER_TYPE, normalize_series_identifier
    from next_common import physical_media_format_key
    from next_common import EDITION_MAX_LENGTH
    from next_common import shorten_edition
    from next_common import physical_media_formats_compatible
    from next_common import import_writer_identifiers
    from next_common import resolve_import_identity_match
    from next_common import IMPORT_ROW_LIMIT
    from next_ownership import actor_or_instance_owner_id
    from next_movievault_v2 import MOVIEVAULT_V2_PLUGIN_ID
    from next_movievault_v2 import movievault_v2_plugin_context
    from next_plugin_runtime import plugin_config_payload as resolved_plugin_config_payload
    from next_plugin_runtime import run_plugin_entrypoint
    from next_metadata import METADATA_REFRESH_JOB_TYPE
    from next_metadata import PERSON_METADATA_REFRESH_JOB_TYPE
    from next_metadata import SERIES_METADATA_REFRESH_JOB_TYPE
    from next_metadata import MOVIE_ORIGIN_BACKFILL_JOB_TYPE
    from next_metadata import MOVIE_RATING_VOTES_BACKFILL_JOB_TYPE
    from next_metadata import backfill_movie_rating_votes
    from next_metadata import backfill_movie_origins
    from next_metadata import refresh_series_metadata
    from next_metadata import lookup_metadata_sources
    from next_product_identifiers import add_movie_identifiers
    from next_metadata import refresh_movie_metadata
    from next_metadata import queue_movievault_identity_refreshes
    from next_metadata import queue_movievault_arrived_cover_refreshes
    from next_metadata import queue_movievault_remote_poster_refreshes
    from next_movievault_v2 import enqueue_collection_poster_cache
    from next_backup import BACKUP_RESTORE_JOB_TYPE
    from next_scheduled_jobs import SCHEDULED_BACKUP_JOB_TYPE
    from next_scheduled_jobs import enqueue_due_jobs as enqueue_due_scheduled_jobs
    from next_film_grouping_store import run_worker_pass as run_film_grouping_pass
    from next_scheduled_jobs import run_scheduled_backup
    from next_backup import BackupError as NextBackupError
    from next_backup import backup_storage_dir
    from next_audit import audit_event
    from next_backup import restore_functional_backup
    from next_price_alerts import PRICE_ALERT_JOB_TYPE
    from next_price_alerts import run_price_alert_sweep
    from next_artwork_trash import ARTWORK_TRASH_PURGE_JOB_TYPE
    import next_movie_credits
    import next_import_provenance
    import next_shared_barcodes
    import next_movievault_credits
    import next_remote_artwork
    from next_artwork_trash import purge_expired_artwork_trash
    from next_artwork_trash import purge_interval_hours
    from next_sync_republish import SYNC_CATALOG_REPUBLISH_JOB_TYPE
    from next_sync_republish import run_catalog_republish
    from next_custom_fields import custom_field_definition_rows
    from next_custom_fields import fill_movie_custom_values
    from next_database import db_wait_timeout
    from next_database import discover_migrations
    from next_database import wait_for_database
    from next_runtime_secrets import validate_runtime_secrets
    from next_movievault_v2 import RELEASE_CONTRIBUTION_JOB_TYPE
    from next_movievault_v2 import CONTRIBUTION_STATUS_JOB_TYPE
    from next_movievault_v2 import FIELD_CORRECTION_JOB_TYPE
    from next_movievault_v2 import ASSET_CONTRIBUTION_JOB_TYPE
    import next_movievault_v2_assets as movievault_assets
    from next_movievault_v2_field_corrections import update_contribution_by_contribution_id
    from next_notifications import create_user_notification
    from next_movievault_v2_field_corrections import update_contribution_by_job
    from next_movievault_v2_contributions import (
        TERMINAL_CONTRIBUTION_STATUSES,
        MovieVaultContributionError,
        disable_after_block,
        read_contribution,
        record_failure,
        submit_field_correction,
        submit_release_technical,
        submit_asset,
        upload_asset,
    )
    from next_movievault_v2_posters import POSTER_CACHE_JOB_TYPE
    from next_movievault_v2_posters import POSTER_RETRY_BACKOFF_MINUTES
    from next_movievault_v2_posters import is_transient_poster_error
    from next_movievault_v2_posters import POSTER_CLEANUP_JOB_TYPE
    from next_movievault_v2_posters import link_box_set_poster_to_containers
    from next_movievault_v2_posters import run_poster_cache_job
    from next_movievault_v2_posters import run_poster_cleanup
    from next_installation_count import schedule_check as schedule_installation_count_check


STOP = False
MOVIEVAULT_V2_SCHEDULER_LOCK_KEY = 2_026_262


class JobFailure(RuntimeError):
    """Raise when a job produced a useful failure summary."""

    def __init__(self, message: str, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result = result or {}


def database_url() -> str:
    value = os.environ.get("DATABASE_URL", "").strip()
    if not value:
        raise RuntimeError("DATABASE_URL is required for the DiscVault Next worker.")
    return value


def connect():
    import psycopg

    return psycopg.connect(database_url(), row_factory=dict_row, autocommit=False)


def background_jobs_ready(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.background_jobs') AS table_name")
        row = cur.fetchone()
    return bool(row and row.get("table_name"))


@functools.lru_cache(maxsize=None)
def shipped_migration_versions() -> tuple[str, ...]:
    """The migrations this code was built with, read once per process."""
    return tuple(migration.version for migration in discover_migrations())


def pending_migrations(conn) -> list[str]:
    """Shipped migrations that `schema_migrations` does not record yet.

    Versions in the database that this code does not know are ignored: a newer
    release may already have migrated it.
    """
    applied: set[str] = set()
    if table_exists(conn, "schema_migrations"):
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM schema_migrations")
            applied = {row["version"] for row in cur.fetchall()}
    return [version for version in shipped_migration_versions() if version not in applied]


def wait_for_migrations(
    connect_fn,
    timeout: float | None = None,
    *,
    initial_delay: float = 0.5,
    max_delay: float = 5.0,
    sleep=time.sleep,
    monotonic=time.monotonic,
    log=None,
) -> bool:
    """Poll until every shipped migration is applied; True once it is.

    `next-api` applies the migrations while the worker is already starting.
    On an upgrade the tables and the queue exist from the start, so a job queued
    by one migration could be claimed before the later ones it needs have run,
    and fail for good. There is therefore no giving up: a slow or failed
    migration keeps the worker here, saying so once per `timeout`. Returns
    False only when the worker is asked to stop while waiting.
    """
    log = log or (lambda message: print(message, file=sys.stderr, flush=True))
    if timeout is None:
        timeout = db_wait_timeout()

    started = monotonic()
    next_report = started
    delay = initial_delay

    while not STOP:
        with connect_fn() as conn:
            pending = pending_migrations(conn)
        if not pending:
            if next_report > started:
                log("Database migrations are complete; starting to claim jobs.")
            return True
        now = monotonic()
        if now >= next_report:
            log(
                f"Waiting for {len(pending)} database migration(s) "
                f"({pending[0]} to {pending[-1]}) after {now - started:.0f}s; "
                "no jobs are claimed until they are applied. If this lasts, "
                "check the next-api log for a failed migration."
            )
            next_report = now + timeout
        sleep(min(delay, max_delay))
        delay = min(delay * 2, max_delay)
    return False


def table_exists(conn, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) AS table_name", (f"public.{table_name}",))
        row = cur.fetchone()
    return bool(row and row.get("table_name"))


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


def bool_value(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


# physical_media_format_key/physical_media_formats_compatible and the shared
# barcode -> identifier -> title+year precedence live in next_common.py so the
# writer and the import preview cannot drift back apart - see
# resolve_import_identity_match for why.


def import_container_release_key(
    container_type: str,
    title: str,
    *,
    barcode: Any = "",
    media_format: Any = "",
) -> tuple[str, str, str]:
    type_key = clean_text(container_type)
    title_key = (clean_text(title) or "").casefold()
    if type_key == "box_set":
        barcode_key = (clean_text(barcode) or "").casefold()
        if barcode_key:
            return (type_key, "barcode", barcode_key)
        format_key = physical_media_format_key(media_format)
        if format_key:
            return (type_key, "title_format", f"{title_key}:{format_key}")
    return (type_key, "title", title_key)


def plugin_config_from_db(conn, plugin_id: str) -> dict[str, Any]:
    if not table_exists(conn, "plugin_settings"):
        return resolved_plugin_config_payload({}, {}, {})
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT p.settings_schema, s.settings, s.secrets_ref
            FROM plugins AS p
            LEFT JOIN plugin_settings AS s ON s.plugin_id = p.id
            WHERE p.id=%s
            """,
            (plugin_id,),
        )
        row = cur.fetchone()
    return resolved_plugin_config_payload(
        row.get("settings_schema") if row else {},
        row.get("settings") if row else {},
        row.get("secrets_ref") if row else {},
    )


def plugin_secret_values(conn, config: dict[str, Any]) -> dict[str, Any]:
    refs = config.get("secretsRef") or {}
    keys = [
        str(ref.get("key"))
        for ref in refs.values()
        if isinstance(ref, dict) and ref.get("key")
    ]
    if not keys or not table_exists(conn, "app_settings"):
        return {}
    values: dict[str, Any] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT key, value
            FROM app_settings
            WHERE key = ANY(%s) AND is_secret = true
            """,
            (keys,),
        )
        rows = cur.fetchall()
    by_key = {row["key"]: row["value"] for row in rows}
    for name, ref in refs.items():
        key = ref.get("key") if isinstance(ref, dict) else None
        if key in by_key:
            values[str(name)] = by_key[key]
    return values


def plugin_record(conn, plugin_id: str) -> dict[str, Any]:
    if not table_exists(conn, "plugins"):
        return {
            "id": plugin_id,
            "name": plugin_id,
            "enabled": True,
            "categories": [],
            "capabilities": [],
            "manifest": {},
        }
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, enabled, categories, capabilities, manifest
            FROM plugins
            WHERE id=%s
            """,
            (plugin_id,),
        )
        row = cur.fetchone()
    if not row:
        raise RuntimeError(f"Plugin not found: {plugin_id}")
    return row


def plugin_requires_config(plugin: dict[str, Any], config: dict[str, Any], entrypoint: str) -> bool:
    if entrypoint in {"health_check", "discover_library", "playback_deeplink"}:
        return False
    plugin_id = str(plugin.get("id") or "")
    if plugin_id == MOVIEVAULT_V2_PLUGIN_ID:
        # Origin is enforced (hardcoded default + optional MOVIEVAULT_V2_ORIGIN env),
        # never user-supplied, so v2 requires no user config for any entrypoint.
        return False
    manifest = plugin.get("manifest") or {}
    return bool(manifest.get("requiresSecrets")) and not bool(config.get("secretsConfigured"))


def plugin_execution_context_from_db(
    conn,
    plugin_id: str,
    entrypoint: str,
    queued_actor: dict[str, Any] | None,
) -> dict[str, Any]:
    plugin = plugin_record(conn, plugin_id)
    if entrypoint != "health_check" and not plugin.get("enabled"):
        raise RuntimeError("Plugin must be enabled before execution")
    config = plugin_config_from_db(conn, plugin_id)
    if plugin_requires_config(plugin, config, entrypoint):
        raise RuntimeError("Plugin configuration is incomplete")
    manifest = plugin.get("manifest") or {}
    context = {
        "pluginId": plugin.get("id"),
        "pluginName": plugin.get("name"),
        "enabled": bool(plugin.get("enabled")),
        "categories": plugin.get("categories") or manifest.get("categories") or [],
        "capabilities": plugin.get("capabilities") or manifest.get("capabilities") or [],
        "distributionContractRange": manifest.get("distributionContractRange"),
        "settings": config.get("settings") or {},
        "secrets": plugin_secret_values(conn, config),
        "settingsConfigured": bool(config.get("settingsConfigured")),
        "secretNames": config.get("secretNames") or [],
        "secretsConfigured": bool(config.get("secretsConfigured")),
        "actor": queued_actor or {"id": None, "username": None, "role": None},
    }
    return movievault_v2_plugin_context(
        conn,
        plugin_id,
        context,
        connection_factory=connect,
    )


#: First half of the advisory lock a worker holds on the job it is running.
JOB_LOCK_NAMESPACE = 0x44564A42
#: How often a job may lose its worker before it is given up.
MAX_INTERRUPTED_RUNS = 3


def recover_orphaned_jobs(conn) -> int:
    """Put back the running jobs whose worker is gone, and give up on repeat ones.

    A worker holds a session advisory lock on its job for as long as its
    connection lives, so a lock that can be taken names a job nobody is running,
    however many workers there are and however long a live job takes.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM background_jobs WHERE status='running'")
        running = [row["id"] for row in cur.fetchall()]
    conn.commit()
    recovered = 0
    for job_id in running:
        lock = (JOB_LOCK_NAMESPACE, str(job_id))
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s)) AS locked", lock)
            locked = cur.fetchone()["locked"]
        conn.commit()
        if not locked:
            continue
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT result FROM background_jobs WHERE id=%s AND status='running' FOR UPDATE",
                        (job_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        continue
                    result = dict(row["result"] or {})
                    result["interruptedRuns"] = int(result.get("interruptedRuns") or 0) + 1
                    give_up = result["interruptedRuns"] >= MAX_INTERRUPTED_RUNS
                    cur.execute(
                        """
                        UPDATE background_jobs
                        SET status=%s,
                            attempts=attempts + 1,
                            result=%s,
                            error=%s,
                            started_at=NULL,
                            finished_at=CASE WHEN %s THEN now() END
                        WHERE id=%s
                        """,
                        (
                            "failed" if give_up else "pending",
                            Jsonb(json_ready(result)),
                            f"The worker stopped while running this job ({result['interruptedRuns']} time(s))"
                            + ("; given up" if give_up else ""),
                            give_up,
                            job_id,
                        ),
                    )
                    recovered += 1
        finally:
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", lock)
            conn.commit()
    return recovered


def claim_job(conn, worker_id: str) -> dict[str, Any] | None:
    """Claim the next job and commit, so the claim outlives a crash of this run."""
    job = None
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM background_jobs
                WHERE status='pending'
                  AND (run_after IS NULL OR run_after <= now())
                ORDER BY created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    "SELECT pg_advisory_lock(%s, hashtext(%s))", (JOB_LOCK_NAMESPACE, str(row["id"]))
                )
                cur.execute(
                    """
                    UPDATE background_jobs
                    SET status='running',
                        started_at=now(),
                        result = result || %s
                    WHERE id=%s
                    RETURNING
                        id,
                        job_type,
                        status,
                        payload,
                        result,
                        attempts,
                        created_at,
                        started_at
                    """,
                    (Jsonb({"workerId": worker_id}), row["id"]),
                )
                job = cur.fetchone()
    conn.commit()
    return job


def complete_job(conn, job_id: UUID, result: dict[str, Any]) -> None:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET status='completed',
                    result=%s,
                    error=NULL,
                    finished_at=now()
                WHERE id=%s
                """,
                (Jsonb(json_ready(result)), job_id),
            )


def fail_job(conn, job_id: UUID, error: str, result: dict[str, Any] | None = None) -> None:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET status='failed',
                    result=%s,
                    error=%s,
                    finished_at=now()
                WHERE id=%s
                """,
                (Jsonb(json_ready(result or {})), error, job_id),
            )


def reschedule_job(
    conn,
    job_id: UUID,
    *,
    delay_seconds: int,
    error: str,
    result: dict[str, Any] | None = None,
) -> None:
    """Return a job to the queue to be picked up again later.

    Back to 'pending' rather than a new row, so the retry keeps the job's
    identity, its `created_at` position in the queue and its attempt count.
    `error` is kept on the row while it waits: a job that is retrying for the
    fourth time because MovieVault is unreachable should say so to anyone
    looking, not present as an ordinary pending job.
    """
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET status='pending',
                    attempts=attempts + 1,
                    run_after=now() + make_interval(secs => %s),
                    result=%s,
                    error=%s,
                    started_at=NULL,
                    finished_at=NULL
                WHERE id=%s
                """,
                (int(delay_seconds), Jsonb(json_ready(result or {})), error, job_id),
            )


class JobRetry(Exception):
    """Raised by a handler that wants another attempt after ``delay_seconds``.

    A handler cannot reschedule itself: the run loop owns the job row and the
    connection it is claimed on. Raising carries the decision out to that loop
    with the two things only the handler knows - how long to wait, and why.
    """

    def __init__(self, reason: str, *, delay_seconds: int, result: dict[str, Any] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.delay_seconds = delay_seconds
        self.result = result or {}


def process_job(job: dict[str, Any], worker_id: str) -> dict[str, Any]:
    job_type = job["job_type"]
    payload = job.get("payload") or {}

    if job_type == "sync.noop":
        return {
            "workerId": worker_id,
            "handled": True,
            "jobType": job_type,
            "message": payload.get("message") or "No operation executed.",
            "echo": payload,
        }

    if job_type == "migration.import_sqlite":
        return process_sqlite_import(payload, worker_id)

    if job_type == "plugin.execute":
        return process_plugin_execute({**payload, "_jobId": job.get("id")}, worker_id)

    if job_type == METADATA_REFRESH_JOB_TYPE:
        return process_metadata_refresh(payload, worker_id)

    if job_type == PERSON_METADATA_REFRESH_JOB_TYPE:
        return process_person_metadata_refresh(payload, worker_id)

    if job_type == SERIES_METADATA_REFRESH_JOB_TYPE:
        return process_series_metadata_refresh(payload, worker_id)

    if job_type == MOVIE_ORIGIN_BACKFILL_JOB_TYPE:
        return process_movie_origin_backfill(payload, worker_id)

    if job_type == MOVIE_RATING_VOTES_BACKFILL_JOB_TYPE:
        return process_movie_rating_votes_backfill(payload, worker_id)

    if job_type == BACKUP_RESTORE_JOB_TYPE:
        return process_functional_restore(payload, worker_id)

    if job_type == SCHEDULED_BACKUP_JOB_TYPE:
        return process_scheduled_backup(payload, worker_id)

    if job_type == PRICE_ALERT_JOB_TYPE:
        return process_price_alert_sweep(payload, worker_id)

    if job_type == ARTWORK_TRASH_PURGE_JOB_TYPE:
        return process_artwork_trash_purge(payload, worker_id)

    if job_type == next_remote_artwork.REMOTE_CACHE_JOB_TYPE:
        return process_remote_artwork_cache(job, payload, worker_id)

    if job_type == next_remote_artwork.REMOTE_CACHE_SWEEP_JOB_TYPE:
        return process_remote_artwork_sweep(payload, worker_id)

    if job_type == SYNC_CATALOG_REPUBLISH_JOB_TYPE:
        return process_sync_catalog_republish(payload, worker_id)

    if job_type == RELEASE_CONTRIBUTION_JOB_TYPE:
        return process_movievault_v2_release_contribution(job, payload, worker_id)

    if job_type == FIELD_CORRECTION_JOB_TYPE:
        return process_movievault_v2_field_correction(job, payload, worker_id)

    if job_type == CONTRIBUTION_STATUS_JOB_TYPE:
        return process_movievault_v2_contribution_status(job, payload, worker_id)

    if job_type == ASSET_CONTRIBUTION_JOB_TYPE:
        return process_movievault_v2_asset_contribution(job, payload, worker_id)

    if job_type == POSTER_CACHE_JOB_TYPE:
        return process_movievault_v2_poster_cache(job, payload, worker_id)

    if job_type == POSTER_CLEANUP_JOB_TYPE:
        return process_movievault_v2_poster_cleanup(payload, worker_id)

    raise RuntimeError(f"Unsupported job type: {job_type}")


def process_movie_origin_backfill(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Fill country of origin and original language for films that have neither.

    A batch of movie ids, or the next `limit` films that still need it. Narrow
    on purpose: unlike a metadata refresh it asks TMDB for the bare record and
    writes two fields, so it can run over a whole library in minutes instead of
    hours and without rewriting artwork, credits or provenance on the way.
    """
    raw_ids = payload.get("movieIds") or payload.get("movie_ids") or []
    movie_ids = [clean_text(item) for item in raw_ids if clean_text(item)] if isinstance(raw_ids, list) else []
    limit = int(payload.get("limit") or 100)
    with connect() as conn:
        summary = backfill_movie_origins(conn, movie_ids or None, limit=limit)
    return {"workerId": worker_id, "summary": summary}


def process_movie_rating_votes_backfill(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Fill the vote count behind the score for films that have none.

    A batch of movie ids, or the next `limit` films that still need one.
    Narrow like its origin sibling above: it asks TMDB for the bare record
    and writes a single integer, so it runs over a whole library in minutes
    rather than the hours a metadata refresh takes, and it rewrites no
    artwork, credits or provenance on the way.
    """
    raw_ids = payload.get("movieIds") or payload.get("movie_ids") or []
    movie_ids = [clean_text(item) for item in raw_ids if clean_text(item)] if isinstance(raw_ids, list) else []
    limit = int(payload.get("limit") or 100)
    with connect() as conn:
        summary = backfill_movie_rating_votes(conn, movie_ids or None, limit=limit)
    return {"workerId": worker_id, "summary": summary}


def process_series_metadata_refresh(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Fill a series' description, queued when the series was first created.

    Takes no dry-run and no actor, unlike its movie counterpart. Nothing invokes
    this from a screen: it exists because a series row appeared with nothing in
    it, and there is no proposal for anyone to preview or approve. The moment a
    person is choosing what a series says, they are editing it through the series
    API and this job must not overwrite them - which is why the refresh only ever
    fills what is empty.
    """
    series_id = clean_text(payload.get("seriesId") or payload.get("series_id"))
    if not series_id:
        raise RuntimeError("seriesId is required for series metadata refresh jobs")
    with connect() as conn:
        result = refresh_series_metadata(conn, series_id)
    return {"workerId": worker_id, "seriesId": series_id, "result": result}


def process_metadata_refresh(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    movie_id = clean_text(payload.get("movieId") or payload.get("movie_id"))
    if not movie_id:
        raise RuntimeError("movieId is required for metadata refresh jobs")
    dry_run = bool_value(payload.get("dryRun", payload.get("dry_run")), default=False)
    refresh_people = bool_value(payload.get("refreshPeople", payload.get("refresh_people")), default=False)
    force = bool_value(payload.get("force"), default=True)
    person_refresh_scope = clean_text(
        payload.get("personRefreshScope")
        or payload.get("person_refresh_scope")
        or payload.get("refreshPeopleScope")
        or payload.get("refresh_people_scope")
        or "all"
    )
    if person_refresh_scope.lower() != "crew":
        person_refresh_scope = "all"
    actor = payload.get("requestedBy") or payload.get("requested_by") or {}
    if not isinstance(actor, dict):
        actor = {}
    with connect() as conn:
        result = refresh_movie_metadata(conn, movie_id, dry_run=dry_run, actor=actor, force=force)
        # A demo film's cast is invented too.
        if refresh_people and result.get("skipped") != "demo_library":
            try:
                from .next_app import refresh_movie_person_metadata_cascade
            except ImportError:  # pragma: no cover - supports python next_worker.py
                from next_app import refresh_movie_person_metadata_cascade
            result["personRefresh"] = refresh_movie_person_metadata_cascade(
                conn, movie_id, dry_run=dry_run, actor=actor, scope=person_refresh_scope, force=force
            )
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": METADATA_REFRESH_JOB_TYPE,
        "movieId": movie_id,
        "dryRun": dry_run,
        "refreshPeople": refresh_people,
        "personRefreshScope": person_refresh_scope,
        "result": result,
    }


def process_person_metadata_refresh(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    person_id = clean_text(payload.get("personId") or payload.get("person_id"))
    if not person_id:
        raise RuntimeError("personId is required for person metadata refresh jobs")
    force = bool_value(payload.get("force"), default=True)
    refresh_filmography = bool_value(payload.get("refreshFilmography", payload.get("refresh_filmography")), default=False)
    actor = payload.get("requestedBy") or payload.get("requested_by") or {}
    if not isinstance(actor, dict):
        actor = {}
    try:
        person_uuid = UUID(person_id)
    except ValueError as exc:
        raise RuntimeError("personId must be a valid UUID") from exc
    try:
        from .next_app import refresh_person_metadata, refresh_person_filmography
    except ImportError:  # pragma: no cover - supports python next_worker.py
        from next_app import refresh_person_metadata, refresh_person_filmography
    with connect() as conn:
        result = refresh_person_metadata(conn, person_uuid, dry_run=False, actor=actor, force=force)
        if refresh_filmography:
            result["filmographyRefresh"] = refresh_person_filmography(conn, person_uuid, dry_run=False, actor=actor, force=force)
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": PERSON_METADATA_REFRESH_JOB_TYPE,
        "personId": person_id,
        "result": result,
    }


def process_functional_restore(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    backup_zip = Path(str(payload.get("backupZip") or "")).expanduser()
    data_dir = Path(str(payload.get("dataDir") or "/data")).expanduser()
    if not backup_zip.exists() or not backup_zip.is_file():
        raise RuntimeError(f"Backup ZIP not found: {backup_zip}")
    if not data_dir.exists() or not data_dir.is_dir():
        raise RuntimeError(f"DiscVault data directory not found: {data_dir}")
    try:
        with connect() as conn:
            summary = restore_functional_backup(
                conn,
                backup_zip,
                data_dir=data_dir,
                mode=str(payload.get("mode") or "full"),
                scopes=payload.get("scopes") if isinstance(payload.get("scopes"), list) else None,
                include_personal_lists=bool_value(payload.get("includePersonalLists"), default=False),
                personal_list_user_id=payload.get("personalListUserId"),
                group_resolution=payload.get("groupResolution") if isinstance(payload.get("groupResolution"), dict) else {},
            )
    except NextBackupError as exc:
        raise RuntimeError(str(exc)) from exc
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": BACKUP_RESTORE_JOB_TYPE,
        "phase": "completed",
        "source": {
            "backupZip": str(backup_zip),
            "dataDir": str(data_dir),
        },
        "summary": summary,
    }


def process_scheduled_backup(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    from pathlib import Path as _Path

    data_dir = _Path(
        os.environ.get("DISCVAULT_LEGACY_DATA_DIR") or os.environ.get("DISCVAULT_SQLITE_IMPORT_DATA") or "/data"
    ).expanduser()
    if not data_dir.is_dir():
        raise RuntimeError(f"DiscVault data directory not found: {data_dir}")
    try:
        from .versioning import build_sha, packaged_version
    except ImportError:  # pragma: no cover - supports python next_worker.py
        from versioning import build_sha, packaged_version
    try:
        with connect() as conn:
            result = run_scheduled_backup(
                conn,
                backup_dir=backup_storage_dir(data_dir),
                data_dir=data_dir,
                generator={"service": "DiscVault Next", "version": packaged_version(), "sha": build_sha()},
            )
            if result.get("status") == "created":
                audit_event(
                    conn,
                    event_type="backup.created",
                    category="backup",
                    actor={"role": "system"},
                    target_type="backup",
                    target_id=result.get("fileName"),
                    summary="Created scheduled functional collection backup",
                    metadata={"fileName": result.get("fileName"), "sha256": result.get("sha256"), "scheduled": True},
                )
    except NextBackupError as exc:
        raise RuntimeError(str(exc)) from exc
    return {"workerId": worker_id, "handled": True, "jobType": SCHEDULED_BACKUP_JOB_TYPE, **result}


def process_price_alert_sweep(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    limit = int(payload.get("limit") or 50)
    with connect() as conn:
        summary = run_price_alert_sweep(conn, limit=limit)
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": PRICE_ALERT_JOB_TYPE,
        **summary,
    }


def process_artwork_trash_purge(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Delete artwork whose retention window has run out.

    This used to run inside `GET /api/next/health`, on every ten-second
    container probe. Nothing about the deletion changed -- only that a probe no
    longer waits for it.
    """

    with connect() as conn:
        summary = purge_expired_artwork_trash(conn)
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": ARTWORK_TRASH_PURGE_JOB_TYPE,
        **summary,
    }


def process_remote_artwork_cache(job: dict[str, Any], payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Download one provider image and keep it, retrying what deserves a retry."""
    media_id = payload.get("mediaId")
    if not media_id:
        raise RuntimeError("Remote artwork job carries no mediaId")
    attempts = int(job.get("attempts") or 0)
    try:
        with connect() as conn:
            summary = next_remote_artwork.cache_remote_media_asset(conn, media_id)
            if summary.get("status") == "cached":
                summary["syncEmitted"] = next_remote_artwork.notify_sync_clients(conn, media_id)
    except next_remote_artwork.RemoteArtworkError as exc:
        if exc.transient and attempts < len(next_remote_artwork.RETRY_BACKOFF_MINUTES):
            raise JobRetry(
                exc.code,
                delay_seconds=next_remote_artwork.RETRY_BACKOFF_MINUTES[attempts] * 60,
                result={"jobType": next_remote_artwork.REMOTE_CACHE_JOB_TYPE, "attempt": attempts + 1},
            ) from exc
        # Out of attempts: the reference stays as it was and the next sweep asks again.
        return {"workerId": worker_id, "handled": True, "status": "failed", "error": exc.code}
    return {"workerId": worker_id, "handled": True, "jobType": next_remote_artwork.REMOTE_CACHE_JOB_TYPE, **summary}


def process_remote_artwork_sweep(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Queue downloads for remote artwork that has none yet and for copies past their
    date, in bounded batches. A large library is converted over several runs; while
    there is more to do the sweep schedules the next run a minute out."""
    with connect() as conn:
        summary = next_remote_artwork.run_remote_cache_sweep(conn)
        if summary.get("more"):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO background_jobs (job_type, payload, run_after)
                    VALUES (%s, %s, now() + make_interval(secs => %s))
                    """,
                    (
                        next_remote_artwork.REMOTE_CACHE_SWEEP_JOB_TYPE,
                        Jsonb({"source": "continue", "workerId": worker_id}),
                        next_remote_artwork.SWEEP_CONTINUE_SECONDS,
                    ),
                )
    return {"workerId": worker_id, "handled": True, "jobType": next_remote_artwork.REMOTE_CACHE_SWEEP_JOB_TYPE, **summary}


def _maybe_enqueue_remote_artwork_sweep(worker_id: str) -> None:
    """Queue the sweep at most once a day; it is what converts existing TMDb
    references on first run and refreshes copies as they come due."""
    try:
        with connect() as conn:
            if not table_exists(conn, "background_jobs"):
                return
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM background_jobs
                    WHERE job_type = %s
                      AND (status IN ('pending', 'running') OR created_at >= now() - interval '1 day')
                    LIMIT 1
                    """,
                    (next_remote_artwork.REMOTE_CACHE_SWEEP_JOB_TYPE,),
                )
                if cur.fetchone():
                    return
                cur.execute(
                    "INSERT INTO background_jobs (job_type, payload) VALUES (%s, %s)",
                    (
                        next_remote_artwork.REMOTE_CACHE_SWEEP_JOB_TYPE,
                        Jsonb(json_ready({"source": "scheduler", "workerId": worker_id})),
                    ),
                )
    except Exception:  # noqa: BLE001 - never crash the poll loop
        pass


def process_sync_catalog_republish(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    """Write the catalog back into the delta stream, above every client cursor.

    Enqueued by migration 084, so the repair happens on upgrade with nobody
    rolling anything out. It exists because a device stranded by the old cursor
    behaviour cannot be detected: its cursor sits within range and reads exactly
    like a device that is up to date.

    The work runs here rather than in the API process for the reason every job
    does -- one claimant, atomic, retried on failure, visible in the job list --
    and `run_catalog_republish` refuses rather than reporting a quiet success
    when it cannot build a payload. A job that says it repaired the stream while
    publishing nothing would be worse than the failure it hides.
    """

    if payload.get("visibility"):
        try:
            from . import next_app, next_sync_access
        except ImportError:
            import next_app
            import next_sync_access
        with connect() as conn:
            counts = next_sync_access.republish_visibility(next_app, conn)
        return {
            "workerId": worker_id,
            "handled": True,
            "jobType": SYNC_CATALOG_REPUBLISH_JOB_TYPE,
            "reason": payload.get("reason"),
            **counts,
        }

    entities = payload.get("entities")
    if entities is not None and not isinstance(entities, list):
        raise RuntimeError("entities must be a list of entity kinds when provided")
    field_id = payload.get("fieldId")
    if field_id is not None:
        field_id = str(UUID(field_id))
    with connect() as conn:
        summary = run_catalog_republish(
            conn, entities=[str(kind) for kind in entities] if entities else None, field_id=field_id
        )
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": SYNC_CATALOG_REPUBLISH_JOB_TYPE,
        "reason": payload.get("reason"),
        **summary,
    }


#: Minutes to wait before each retry. Five attempts, spread over about
#: fourteen hours: long enough to ride out a MovieVault restart or a rate-limit
#: window, short enough that a contribution is not still trying next week.
RELEASE_CONTRIBUTION_BACKOFF_MINUTES = (1, 5, 30, 120, 720)


def process_movievault_v2_release_contribution(
    job: dict[str, Any], payload: dict[str, Any], worker_id: str
) -> dict[str, Any]:
    """Send one contributed release, retrying only what deserves a retry.

    Never surfaces to the user: the import that produced this already returned
    successfully, and a catalogue contribution failing is not the importer's
    problem. It is recorded on the job and, for conditions an owner must act
    on, on the settings the owner screen reads.
    """
    contribution = payload.get("contribution")
    if not isinstance(contribution, dict) or not contribution:
        raise RuntimeError("Release contribution job carries no payload")
    attempts = int(job.get("attempts") or 0)
    try:
        with connect() as conn:
            result = submit_release_technical(conn, contribution)
    except MovieVaultContributionError as exc:
        with connect() as conn:
            if exc.code == "instance_blocked":
                # MovieVault refuses everything from a blocked instance, so
                # continuing to queue would pile up failures nobody reads.
                disable_after_block(conn)
                raise RuntimeError("MovieVault blocked this instance: contribution disabled") from exc
            record_failure(conn, exc.code)
        if exc.retryable and attempts < len(RELEASE_CONTRIBUTION_BACKOFF_MINUTES):
            raise JobRetry(
                exc.code,
                delay_seconds=RELEASE_CONTRIBUTION_BACKOFF_MINUTES[attempts] * 60,
                result={"jobType": RELEASE_CONTRIBUTION_JOB_TYPE, "attempt": attempts + 1},
            ) from exc
        # A payload MovieVault refuses is a mapping bug here, and it will fail
        # identically forever. Loud and terminal is the correct outcome.
        raise RuntimeError(f"MovieVault rejected the contribution: {exc.code}") from exc
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": RELEASE_CONTRIBUTION_JOB_TYPE,
        "contributionId": str(result.get("contributionId") or ""),
        "status": str(result.get("status") or ""),
        "duplicateOf": result.get("duplicateOf"),
    }


# Moderation is a person reading a queue, so the first useful moment to ask is
# an hour out and the last is weeks later. Deliberately bounded rather than
# open-ended: a contribution nobody ever decides is a fact about MovieVault,
# and polling it forever would leave a job pending in every DiscVault that ever
# corrected a field.
CONTRIBUTION_STATUS_BACKOFF_MINUTES = (60, 360, 1440, 4320, 10080, 10080, 10080)


def process_movievault_v2_field_correction(
    job: dict[str, Any], payload: dict[str, Any], worker_id: str
) -> dict[str, Any]:
    """Send one field correction, then start watching for its verdict.

    The retry classification is `submit_release_technical`'s, because the
    failures are the transport's rather than the payload's - the one difference
    is that a rejected payload here is a bug in the eligible-field rules, which
    live entirely on this side.
    """
    correction = payload.get("correction")
    if not isinstance(correction, dict) or not correction:
        raise RuntimeError("Field correction job carries no payload")
    attempts = int(job.get("attempts") or 0)
    try:
        with connect() as conn:
            result = submit_field_correction(conn, correction)
    except MovieVaultContributionError as exc:
        retrying = exc.retryable and attempts < len(RELEASE_CONTRIBUTION_BACKOFF_MINUTES)
        with connect() as conn:
            if exc.code == "instance_blocked":
                disable_after_block(conn)
                update_contribution_by_job(conn, job.get("id"), status="failed", last_error=exc.code)
                raise RuntimeError("MovieVault blocked this instance: contribution disabled") from exc
            record_failure(conn, exc.code)
            # The error is recorded either way; only a final attempt settles
            # the row. A reader who sees `queued` with a last error knows it is
            # still being tried, which is the honest state.
            update_contribution_by_job(
                conn,
                job.get("id"),
                last_error=exc.code,
                **({} if retrying else {"status": "failed"}),
            )
        if retrying:
            raise JobRetry(
                exc.code,
                delay_seconds=RELEASE_CONTRIBUTION_BACKOFF_MINUTES[attempts] * 60,
                result={"jobType": FIELD_CORRECTION_JOB_TYPE, "attempt": attempts + 1},
            ) from exc
        raise RuntimeError(f"MovieVault rejected the correction: {exc.code}") from exc

    contribution_id = str(result.get("contributionId") or "")
    status = str(result.get("status") or "")
    with connect() as conn:
        update_contribution_by_job(
            conn,
            job.get("id"),
            status=status or "pending",
            contribution_id=contribution_id or None,
            duplicate_of=result.get("duplicateOf"),
            last_error=None,
        )
    if contribution_id and status not in TERMINAL_CONTRIBUTION_STATUSES:
        # Only when there is something still to learn. A duplicate is already
        # final on arrival, and polling it would ask a question with an answer
        # in hand.
        _queue_contribution_status_poll(contribution_id, worker_id)
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": FIELD_CORRECTION_JOB_TYPE,
        "contributionId": contribution_id,
        "status": status,
        "duplicateOf": result.get("duplicateOf"),
    }


def _stored_scan_bytes(media_id: Any) -> bytes:
    """The stored clean scan of one own image, as the upload saved it.

    Read by media id rather than through the film's image list: a scan hidden
    since the user confirmed is still the image they confirmed, and the row
    already names it.
    """
    try:
        from .next_app import legacy_data_dir
    except ImportError:  # pragma: no cover - supports python next_worker.py
        from next_app import legacy_data_dir
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT storage_key FROM media_assets WHERE id = %s", (media_id,))
        row = cur.fetchone()
    path = movievault_assets.stored_image_path(legacy_data_dir(), (row or {}).get("storage_key"))
    if path is None:
        raise movievault_assets.refusal("image_unavailable")
    return path.read_bytes()


def process_movievault_v2_asset_contribution(
    job: dict[str, Any], payload: dict[str, Any], worker_id: str
) -> dict[str, Any]:
    """Send one own cover scan: leg 1, then the bytes, until they have arrived.

    The retry ladder is the field correction's. What differs is that one
    attempt is two requests, and an attempt that stops between them is
    finished by the next one: leg 1 is sent again (MovieVault answers with the
    contribution it holds) and the upload follows.
    """
    row_id = clean_text(payload.get("assetContributionId"))
    if not row_id:
        raise RuntimeError("Asset contribution job carries no row id")
    attempts = int(job.get("attempts") or 0)
    with connect() as conn:
        row = movievault_assets.contribution_by_id(conn, row_id)
    if not row:
        # The log row was removed; there is nothing left to send for.
        return {"workerId": worker_id, "handled": True, "jobType": ASSET_CONTRIBUTION_JOB_TYPE, "outcome": "gone"}

    def update(**values: Any) -> None:
        with connect() as conn:
            movievault_assets.update_contribution(conn, row_id, **values)

    def submit(asset_payload: dict[str, Any]) -> dict[str, Any]:
        with connect() as conn:
            return submit_asset(conn, asset_payload)

    def upload(asset_id: str, body: bytes) -> dict[str, Any]:
        with connect() as conn:
            return upload_asset(conn, asset_id, body)

    try:
        outcome = movievault_assets.run_send(
            row,
            read_image=lambda: _stored_scan_bytes(row["media_id"]),
            submit=submit,
            upload=upload,
            update=update,
        )
    except MovieVaultContributionError as exc:
        retrying = exc.retryable and attempts < len(RELEASE_CONTRIBUTION_BACKOFF_MINUTES)
        with connect() as conn:
            if exc.code == "instance_blocked":
                disable_after_block(conn)
                movievault_assets.update_contribution(conn, row_id, status="failed", last_error=exc.code)
                raise RuntimeError("MovieVault blocked this instance: contribution disabled") from exc
            record_failure(conn, exc.code)
            movievault_assets.update_contribution(
                conn,
                row_id,
                last_error=exc.code,
                **({} if retrying or not exc.retryable else {"status": "failed"}),
            )
        if retrying:
            raise JobRetry(
                exc.code,
                delay_seconds=RELEASE_CONTRIBUTION_BACKOFF_MINUTES[attempts] * 60,
                result={"jobType": ASSET_CONTRIBUTION_JOB_TYPE, "attempt": attempts + 1},
            ) from exc
        raise RuntimeError(f"MovieVault refused the image: {exc.code}") from exc

    contribution_id = clean_text(outcome.get("contributionId"))
    status = clean_text(outcome.get("status"))
    if outcome.get("outcome") == "uploaded" and contribution_id and status not in TERMINAL_CONTRIBUTION_STATUSES:
        _queue_contribution_status_poll(contribution_id, worker_id, log=ASSET_STATUS_LOG)
    elif outcome.get("outcome") == "closed" and contribution_id:
        # Decided before the upload: record the verdict the way a poll would,
        # so the person hears about it once, like any other verdict.
        with connect() as conn:
            settled = movievault_assets.settle_by_contribution_id(conn, contribution_id, status)
            if settled:
                notify_asset_contribution_settled(conn, settled)
    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": ASSET_CONTRIBUTION_JOB_TYPE,
        **outcome,
    }


#: Which log a status poll writes its answer to. Absent means the field
#: correction log, so polls queued before image sends existed keep working.
ASSET_STATUS_LOG = "asset"


def _queue_contribution_status_poll(contribution_id: str, worker_id: str, *, log: str | None = None) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM background_jobs
            WHERE job_type = %s
              AND status IN ('pending', 'running')
              AND payload ->> 'contributionId' = %s
            LIMIT 1
            """,
            (CONTRIBUTION_STATUS_JOB_TYPE, contribution_id),
        )
        if cur.fetchone():
            return
        cur.execute(
            """
            INSERT INTO background_jobs (job_type, payload, run_after)
            VALUES (%s, %s, now() + make_interval(mins => %s))
            """,
            (
                CONTRIBUTION_STATUS_JOB_TYPE,
                Jsonb({"contributionId": contribution_id, "workerId": worker_id, **({"log": log} if log else {})}),
                CONTRIBUTION_STATUS_BACKOFF_MINUTES[0],
            ),
        )


def process_movievault_v2_contribution_status(
    job: dict[str, Any], payload: dict[str, Any], worker_id: str
) -> dict[str, Any]:
    """Ask what became of one contribution, until there is an answer or a cap.

    Every non-terminal status is a retry, which makes "still pending" and "the
    request failed" the same handling - correct here, because both mean the same
    thing to the person waiting: not yet. What separates them is the ladder
    running out, and that ends the job rather than failing it: nothing is wrong
    with a contribution a moderator has not reached.
    """
    contribution_id = clean_text(payload.get("contributionId"))
    if not contribution_id:
        raise RuntimeError("Contribution status job carries no contribution id")
    attempts = int(job.get("attempts") or 0)
    try:
        with connect() as conn:
            result = read_contribution(conn, contribution_id)
    except MovieVaultContributionError as exc:
        if exc.code == "contribution_not_found":
            # The instance was reset, or the contribution belongs to an identity
            # this DiscVault no longer holds. Nothing further to learn.
            raise RuntimeError("MovieVault does not know this contribution") from exc
        if attempts < len(CONTRIBUTION_STATUS_BACKOFF_MINUTES):
            raise JobRetry(
                exc.code,
                delay_seconds=CONTRIBUTION_STATUS_BACKOFF_MINUTES[attempts] * 60,
                result={"jobType": CONTRIBUTION_STATUS_JOB_TYPE, "attempt": attempts + 1},
            ) from exc
        raise RuntimeError(f"Gave up reading the contribution status: {exc.code}") from exc

    status = str(result.get("status") or "")
    summary = {
        "workerId": worker_id,
        "handled": True,
        "jobType": CONTRIBUTION_STATUS_JOB_TYPE,
        "contributionId": contribution_id,
        "status": status,
        "canonicalTargetType": result.get("canonicalTargetType"),
        "canonicalTargetId": result.get("canonicalTargetId"),
        "duplicateOf": result.get("duplicateOf"),
    }
    with connect() as conn:
        if payload.get("log") == ASSET_STATUS_LOG:
            # An image send keeps its own log; the update guards the
            # transition the same way, so the verdict is announced once.
            settled_asset = movievault_assets.settle_by_contribution_id(conn, contribution_id, status or "pending")
            if settled_asset:
                notify_asset_contribution_settled(conn, settled_asset)
        else:
            settled = update_contribution_by_contribution_id(
                conn,
                contribution_id,
                status=status or "pending",
                canonical_target_id=result.get("canonicalTargetId"),
                duplicate_of=result.get("duplicateOf"),
            )
            # Only on the transition, and only once - the update guards it. A
            # verdict arrives days after the person stopped looking, so this is the
            # difference between a decision they find and one they are told.
            if settled:
                notify_contribution_settled(conn, settled)
    if status in TERMINAL_CONTRIBUTION_STATUSES:
        return summary
    if attempts < len(CONTRIBUTION_STATUS_BACKOFF_MINUTES):
        raise JobRetry(
            "contribution_pending",
            delay_seconds=CONTRIBUTION_STATUS_BACKOFF_MINUTES[attempts] * 60,
            result={**summary, "attempt": attempts + 1},
        )
    return {**summary, "gaveUp": True}


CONTRIBUTION_VERDICT_TITLES = {
    "accepted": "Your correction was accepted",
    "partially_accepted": "Part of your correction was accepted",
    "rejected": "Your correction was declined",
}


def notify_contribution_settled(conn, settled: dict[str, Any]) -> None:
    """Tell the contributor what a moderator decided.

    Silent when nobody can be told: a contribution submitted before the log
    recorded an actor, or by a user since removed, still has to settle. Failing
    the job over an undeliverable notification would retry a verdict that has
    already been recorded.
    """
    user_id = settled.get("submittedBy")
    if not user_id:
        return
    title = CONTRIBUTION_VERDICT_TITLES.get(settled.get("status") or "")
    if not title:
        return
    names = settled.get("fields") or []
    cast = names and all(str(name).startswith("credit:") for name in names)
    fields = "cast and crew" if cast else ", ".join(names)
    detail = f" ({fields})" if fields else ""
    try:
        create_user_notification(
            conn,
            user_id,
            title=title,
            body=f"MovieVault reviewed the correction you sent{detail}.",
            url="/profile",
            pref_key="contributions",
            payload={"contributionStatus": settled.get("status")},
        )
    except Exception:  # pragma: no cover - delivery is never the job's problem
        pass


ASSET_CONTRIBUTION_VERDICT_TITLES = {
    "accepted": "MovieVault accepted your cover photo",
    "partially_accepted": "MovieVault accepted your cover photo",
    "rejected": "MovieVault declined your cover photo",
}


def notify_asset_contribution_settled(conn, settled: dict[str, Any]) -> None:
    """Tell the person who confirmed a send what a moderator decided.

    `failed` is ours, not a verdict, and is not announced: the sheet shows it
    the next time it is opened. Silent when nobody can be told, for the reason
    `notify_contribution_settled` gives.
    """
    user_id = settled.get("submitted_by")
    title = ASSET_CONTRIBUTION_VERDICT_TITLES.get(str(settled.get("status") or ""))
    if not user_id or not title:
        return
    side = "back" if settled.get("asset_type") == "back_cover" else "front"
    if settled.get("status") == "rejected":
        body = f"The {side} cover you sent was not accepted."
    elif side == "front":
        body = "The front cover you sent is now a candidate cover for its release."
    else:
        body = "The back cover you sent is now an approved image on its release."
    try:
        create_user_notification(
            conn,
            user_id,
            title=title,
            body=body,
            pref_key="contributions",
            payload={
                "contributionStatus": settled.get("status"),
                "movieId": str(settled["movie_id"]) if settled.get("movie_id") else None,
            },
        )
    except Exception:  # pragma: no cover - delivery is never the job's problem
        pass


def process_movievault_v2_poster_cache(
    job: dict[str, Any], payload: dict[str, Any], worker_id: str
) -> dict[str, Any]:
    with connect() as conn:
        summary = run_poster_cache_job(conn, payload)
    attempts = int(job.get("attempts") or 0)
    error = str(summary.get("error") or "")
    if (
        summary.get("outcome") == "failed"
        and is_transient_poster_error(error)
        and attempts < len(POSTER_RETRY_BACKOFF_MINUTES)
    ):
        # The cache row already says 'error'/'degraded'; the job goes back to the
        # queue rather than finishing, so a rate limit that outlasts the in-job
        # wait is retried later instead of stranding the cover.
        raise JobRetry(
            error,
            delay_seconds=POSTER_RETRY_BACKOFF_MINUTES[attempts] * 60,
            result={**summary, "attempt": attempts + 1},
        )
    with connect() as conn:
        # Auto-link ready display posters to matching DiscVault containers.
        if summary.get("outcome") == "ready" and str(payload.get("variant", "")) == "display":
            asset_id = str(summary.get("assetId") or payload.get("assetId") or "")
            media_asset_id = str(summary.get("mediaAssetId") or "")
            if asset_id and media_asset_id:
                linked = link_box_set_poster_to_containers(
                    conn, asset_id=asset_id, media_asset_id=media_asset_id
                )
                summary["containersLinked"] = linked
        if summary.get("outcome") == "ready" and str(payload.get("variant", "")) == "display":
            # The download a waiting film was for may be this one.
            summary["arrivedCoverRefresh"] = queue_movievault_arrived_cover_refreshes(conn)
    return {
        "workerId": worker_id,
        "jobType": POSTER_CACHE_JOB_TYPE,
        **summary,
    }


def process_movievault_v2_poster_cleanup(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    limit = int(payload.get("limit") or 200)
    with connect() as conn:
        summary = run_poster_cleanup(conn, limit=limit)
    return {
        "workerId": worker_id,
        "jobType": POSTER_CLEANUP_JOB_TYPE,
        **summary,
    }


def process_plugin_execute(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    plugin_id = clean_text(payload.get("pluginId"))
    entrypoint = clean_text(payload.get("entrypoint"))
    if not plugin_id:
        raise RuntimeError("pluginId is required for plugin execution jobs")
    if not entrypoint:
        raise RuntimeError("entrypoint is required for plugin execution jobs")

    execution_payload = payload.get("payload") or {}
    if not isinstance(execution_payload, dict):
        raise RuntimeError("Plugin execution payload must be an object")
    queued_actor = payload.get("requestedBy") or payload.get("requested_by") or None
    if not isinstance(queued_actor, dict):
        queued_actor = None
    legacy_context = payload.get("context") or {}
    if not isinstance(legacy_context, dict):
        legacy_context = {}
    with connect() as conn:
        context = plugin_execution_context_from_db(conn, plugin_id, entrypoint, queued_actor)
    if legacy_context:
        # Backward compatibility for jobs queued before context was loaded at worker time.
        for key, value in legacy_context.items():
            if key not in {"settings", "secrets", "actor"} and key not in context:
                context[key] = value
    context = {
        **context,
        "queued": True,
        "workerId": worker_id,
    }
    execution = run_plugin_entrypoint(plugin_id, entrypoint, execution_payload, context)
    if execution.get("status") != "ok":
        raise RuntimeError(str(execution.get("error") or execution.get("state") or "Plugin execution failed"))
    persist_summary = {}
    if entrypoint == "sync_library":
        library = execution.get("result") or {}
        persist_summary = persist_digital_sync(plugin_id, library)
        # Do not retain a second copy of every episode in each background job.
        if plugin_id in ("plex", "jellyfin"):
            library.pop("episodes", None)
    elif entrypoint == "sync_personal_lists":
        persist_summary = persist_personal_list_sync(plugin_id, execution.get("result") or {}, queued_actor)
    elif entrypoint == "sync_index" and plugin_id == MOVIEVAULT_V2_PLUGIN_ID:
        # The sync only updates the local index. Discs already in the
        # collection whose release changed what it says it is -- a film that
        # MovieVault now knows is a series, a new TMDB television id, newly
        # linked seasons -- are refreshed here, or they would keep the old
        # identity until somebody refreshed them by hand.
        sync_result = execution.get("result") or {}
        with connect() as conn:
            persist_summary = {
                "identityRefresh": queue_movievault_identity_refreshes(
                    conn,
                    sync_result.get("identityChangedReleaseIds")
                    if isinstance(sync_result, dict)
                    else None,
                ),
                # Posters are queued for the collection only, never for the
                # whole mirrored catalogue (see enqueue_collection_poster_cache).
                "posterCache": enqueue_collection_poster_cache(conn),
                "remotePosterRefresh": queue_movievault_remote_poster_refreshes(conn),
                "arrivedCoverRefresh": queue_movievault_arrived_cover_refreshes(conn, note_missing=True),
            }
            conn.commit()
        persist_summary["credits"] = next_movievault_credits.sync_quietly(connect)
    elif entrypoint == "import_source":
        reviewed_result = apply_collection_import_review(
            execution.get("result") or {},
            payload.get("importReview") or payload.get("import_review") or {},
        )
        execution = {**execution, "result": reviewed_result}
        persist_summary = persist_collection_import(
            plugin_id, reviewed_result, queued_actor, job_id=payload.get("_jobId")
        )
    job_result = {
        "workerId": worker_id,
        "handled": True,
        "jobType": "plugin.execute",
        "pluginId": plugin_id,
        "entrypoint": entrypoint,
        "execution": execution,
        "persistence": persist_summary,
    }
    if persist_summary.get("failed"):
        raise JobFailure(
            clean_text(persist_summary.get("error")) or "Plugin execution persistence failed",
            job_result,
        )
    return job_result


def apply_collection_import_review(result: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict) or not isinstance(review, dict):
        return result
    items = result.get("items")
    decisions = review.get("decisions")
    if not isinstance(items, list) or not isinstance(decisions, list):
        return result
    decision_by_index: dict[int, dict[str, Any]] = {}
    for raw in decisions:
        if not isinstance(raw, dict):
            continue
        try:
            index = int(raw.get("index"))
        except (TypeError, ValueError):
            continue
        action = clean_text(raw.get("action"))
        if index >= 1 and action in {"import", "update", "create", "skip"}:
            decision_by_index[index] = raw
    if not decision_by_index:
        return result

    def apply_review_values(item: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
        reviewed = dict(item)

        def apply_value(target: str, value: Any, *, only_blank: bool = False) -> None:
            text = clean_text(value)
            if not text:
                return
            if only_blank and clean_text(reviewed.get(target)):
                return
            reviewed[target] = text

        def apply_match(match: dict[str, Any], *, only_blank: bool) -> None:
            apply_value("title", match.get("title"), only_blank=only_blank)
            apply_value("year", match.get("year"), only_blank=only_blank)
            apply_value("format", match.get("format"), only_blank=only_blank)
            apply_value("overview", match.get("overview"), only_blank=only_blank)
            apply_value("posterUrl", match.get("posterUrl"), only_blank=only_blank)
            apply_value("backdropUrl", match.get("backdropUrl"), only_blank=only_blank)
            identifiers = match.get("identifiers") if isinstance(match.get("identifiers"), dict) else {}
            tmdb_id = match.get("tmdbId") or match.get("tmdb_id") or identifiers.get("tmdb")
            imdb_id = match.get("imdbId") or match.get("imdb_id") or identifiers.get("imdb")
            apply_value("tmdbId", tmdb_id, only_blank=only_blank)
            apply_value("imdbId", imdb_id, only_blank=only_blank)

        metadata_match = decision.get("metadataMatch")
        manual_override = decision.get("manualOverride")
        box_set_proposal = decision.get("boxSetProposal") or decision.get("box_set_proposal")
        if isinstance(metadata_match, dict):
            apply_match(metadata_match, only_blank=False)
            reviewed["importReviewMatch"] = {
                key: value
                for key, value in metadata_match.items()
                if value not in (None, "", [], {})
            }
        if isinstance(manual_override, dict):
            apply_match(manual_override, only_blank=False)
            reviewed["importReviewManualOverride"] = {
                key: value
                for key, value in manual_override.items()
                if value not in (None, "", [], {})
            }
        if isinstance(box_set_proposal, dict):
            proposal_format = clean_text(box_set_proposal.get("format") or reviewed.get("format"))
            members = []
            for index, raw_member in enumerate(
                (
                    box_set_proposal.get("members")
                    or box_set_proposal.get("movies")
                    or box_set_proposal.get("boxSetMovies")
                    or box_set_proposal.get("box_set_movies")
                    or []
                ),
                start=1,
            ):
                if not isinstance(raw_member, dict):
                    continue
                member_title = clean_text(raw_member.get("title") or raw_member.get("name"))
                if not member_title:
                    continue
                member = dict(raw_member)
                member["title"] = member_title
                member_format = clean_text(member.get("format"))
                if proposal_format and (not member_format or not physical_media_formats_compatible(member_format, proposal_format)):
                    member["format"] = proposal_format
                else:
                    member["format"] = member_format
                member["sortOrder"] = int(member.get("sortOrder") or member.get("sort_order") or index)
                members.append({key: value for key, value in member.items() if value not in (None, "", [], {})})
            proposal_payload = {
                key: value
                for key, value in box_set_proposal.items()
                if value not in (None, "", [], {})
            }
            if members:
                proposal_payload["members"] = members
                proposal_payload["movies"] = members
                proposal_payload["boxSetMovies"] = members
                proposal_payload["box_set_movies"] = members
                proposal_payload["memberCount"] = len(members)
                proposal_payload["member_count"] = len(members)
                proposal_payload["membersAreExplicit"] = True
                proposal_payload["members_are_explicit"] = True
            reviewed.update(
                {
                    "itemType": "box_set",
                    "entityType": "box_set",
                    "isBoxSet": True,
                    "title": clean_text(box_set_proposal.get("title") or box_set_proposal.get("name") or reviewed.get("title")),
                    "boxSetTitle": clean_text(box_set_proposal.get("title") or box_set_proposal.get("name") or reviewed.get("boxSetTitle") or reviewed.get("title")),
                    "barcode": clean_text(box_set_proposal.get("barcode") or reviewed.get("barcode")),
                    "format": proposal_format,
                    "boxSetProposal": proposal_payload,
                    "boxSetMembers": members,
                    "containers": [
                        {
                            "containerType": "box_set",
                            "title": clean_text(box_set_proposal.get("title") or box_set_proposal.get("name") or reviewed.get("title")),
                            "barcode": clean_text(box_set_proposal.get("barcode") or reviewed.get("barcode")),
                            "format": proposal_format,
                            "memberCount": len(members),
                            "membersAreExplicit": bool(members),
                            "boxSetProposal": proposal_payload,
                        }
                    ],
                }
            )
            reviewed["importReviewBoxSetProposal"] = reviewed["boxSetProposal"]
        return reviewed

    kept: list[Any] = []
    skipped: list[dict[str, Any]] = []
    reviewed = 0
    for index, item in enumerate(items, start=1):
        decision = decision_by_index.get(index, {"action": "import"})
        action = clean_text(decision.get("action")) or "import"
        if action == "skip":
            skipped.append(
                {
                    "index": index,
                    "title": item.get("title") if isinstance(item, dict) else None,
                    "reason": "review_skip",
                }
            )
            continue
        if isinstance(item, dict):
            item = apply_review_values(item, decision)
            item = {**item, "importReviewAction": action}
            if decision.get("metadataMatch") or decision.get("manualOverride") or decision.get("boxSetProposal") or decision.get("box_set_proposal"):
                reviewed += 1
        kept.append(item)
    counts = dict(result.get("counts") or {})
    counts["movies"] = len(kept)
    counts["reviewSkipped"] = len(skipped)
    counts["reviewMatched"] = reviewed
    return {
        **result,
        "items": kept,
        "counts": counts,
        "review": {
            "decisions": len(decision_by_index),
            "matched": reviewed,
            "skipped": skipped[:100],
        },
    }


def stable_uuid(seed: str) -> UUID:
    import uuid

    return uuid.uuid5(uuid.UUID("0e3a8e91-caf6-4b6e-911f-59d5f4cf8d9e"), seed)


def source_public_id(prefix: str, value: str, *, fallback: str) -> str:
    raw = clean_text(value) or fallback
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw).strip("-").lower()[:90]
    return f"{prefix}-{safe or fallback}"


class ImportForeignRecord(RuntimeError):
    """The row is a film or box set of another user, which an import never changes."""

    def __init__(self, entity_type: str, record_id: Any) -> None:
        super().__init__(f"This {entity_type} belongs to another user and was left unchanged")
        self.entity_type = entity_type
        self.record_id = record_id


def import_belongs_to_other(owner_id: Any, importer_id: Any) -> bool:
    return bool(owner_id and importer_id and str(owner_id) != str(importer_id))


def import_match_title_key(value: Any) -> str:
    return re.sub(r"[^0-9a-z]+", "", unicodedata.normalize("NFKD", clean_text(value) or "").casefold())


def import_id_match_verdict(item: dict[str, Any], film: dict[str, Any]) -> str:
    """Whether the film that holds a row's file id is the film the row describes.

    The id is the row's number in somebody's export. It is the same film when a
    person re-exports their collection, and another film when a second file
    numbers its rows the same way. So the id alone decides nothing:

    - ``same``: a title of the row is a title of the film, or one of the two
      is the other with a tail ("... 4K").
    - ``renamed``: the titles differ, and year, format and barcode do not
      contradict. Taken as the same film, and reported.
    - ``other``: the titles differ and the year, the format or the barcode does
      too. Not this film; the caller looks further and reports it.
    """
    row_titles = {import_match_title_key(item.get(key)) for key in ("title", "originalTitle", "original_title")} - {""}
    film_titles = {import_match_title_key(film.get(key)) for key in ("title", "original_title")} - {""}
    if not row_titles or not film_titles or row_titles & film_titles:
        return "same"
    # "Bohemian Rhapsody" and "Bohemian Rhapsody 4K": one title carrying a
    # format or edition tail the other does not is the same title.
    if any(
        len(shorter) >= 3 and longer.startswith(shorter)
        for row_title in row_titles
        for film_title in film_titles
        for shorter, longer in (sorted((row_title, film_title), key=len),)
    ):
        return "same"
    row_year = clean_text(item.get("year")) or import_year(item.get("releaseDate") or item.get("release_date"))
    film_year = clean_text(film.get("year"))
    if row_year and film_year and row_year != film_year:
        return "other"
    if not physical_media_formats_compatible(film.get("format"), item.get("format")):
        return "other"
    row_barcode = clean_text(item.get("barcode"))
    film_barcode = clean_text(film.get("barcode"))
    if row_barcode and film_barcode and row_barcode != film_barcode:
        return "other"
    return "renamed"


def import_movie_existing_id(
    conn,
    item: dict[str, Any],
    *,
    public_id: str = "",
    owner_id: Any = None,
    exclude_ids: Any = None,
    notes: dict[str, Any] | None = None,
) -> UUID | None:
    """The live film an import row describes, the importer's own before others'.

    A deleted film never matches: adding it again makes a new record
    (sync-contract §7). `public_id` is only the address of an earlier import of
    the same file, so it counts for the importer's own films alone.

    `exclude_ids` are the films other rows of this same import already wrote.
    Two rows of one file are two discs, so a row never matches one of those on
    barcode, identifier or title: it would land on the other row's film and
    the file would be one film short without anything saying so. `public_id`
    is exempt, because it is this row's own address.
    """
    excluded = set(exclude_ids or ())

    def not_excluded(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Filtered here, not in SQL: the set grows with every row of the run.
        return [row for row in rows if row["id"] not in excluded] if excluded else rows

    barcode = clean_text(item.get("barcode")) or ""
    item_format = clean_text(item.get("format")) or ""
    title = clean_text(item.get("title")) or ""
    year = clean_text(item.get("year")) or ""
    identifiers = import_writer_identifiers(item)

    with conn.cursor() as cur:
        public_id = clean_text(public_id)
        if public_id:
            cur.execute(
                """
                SELECT id, owner_id, title, original_title, year, format, barcode
                FROM movies WHERE public_id=%s AND deleted_at IS NULL LIMIT 1
                """,
                (public_id,),
            )
            row = cur.fetchone()
            if row and not import_belongs_to_other(row.get("owner_id"), owner_id):
                verdict = import_id_match_verdict(item, row)
                if verdict != "other":
                    if verdict == "renamed" and notes is not None:
                        notes["idMatchTitleDiffers"] = clean_text(row.get("title")) or "-"
                    return row["id"]
                # Another film holds this id. The ladder below may still find
                # the row's own film; either way the row says what happened.
                if notes is not None:
                    notes["idHeldByOtherFilm"] = clean_text(row.get("title")) or "-"

        def barcode_candidates() -> list[dict[str, Any]]:
            cur.execute("SELECT id FROM movies WHERE barcode=%s AND deleted_at IS NULL LIMIT 1", (barcode,))
            return not_excluded(cur.fetchall())

        def identifier_candidates(provider: str, identifier: str) -> list[dict[str, Any]]:
            if not table_exists(conn, "movie_identifiers"):
                return []
            cur.execute(
                """
                SELECT m.id AS id, m.title, m.year, m.format
                FROM movie_identifiers mi
                JOIN movies m ON m.id = mi.movie_id
                WHERE mi.provider_id=%s AND mi.identifier_type='movie_id' AND mi.identifier=%s
                  AND m.deleted_at IS NULL
                ORDER BY (m.owner_id IS NULL OR m.owner_id IS NOT DISTINCT FROM %s) DESC, m.updated_at DESC
                """,
                (provider, identifier, owner_id),
            )
            return not_excluded(cur.fetchall())

        def title_year_candidates(match_title: str, match_year: str) -> list[dict[str, Any]]:
            cur.execute(
                """
                SELECT id, title, year, format
                FROM movies
                WHERE lower(title)=lower(%s) AND year=%s AND deleted_at IS NULL
                ORDER BY (owner_id IS NULL OR owner_id IS NOT DISTINCT FROM %s) DESC, updated_at DESC
                """,
                (match_title, match_year, owner_id),
            )
            return not_excluded(cur.fetchall())

        match = resolve_import_identity_match(
            barcode=barcode,
            identifiers=identifiers,
            title=title,
            year=year,
            item_format=item_format,
            barcode_candidates=barcode_candidates,
            identifier_candidates=identifier_candidates,
            title_year_candidates=title_year_candidates,
        )
        if match:
            _, row = match
            return row["id"]
    return None


# The metadata keys an import writes that describe the FILM. They follow the
# fill-don't-overwrite rule like any other film field, so a value already stored
# survives a re-import. Every other key `import_movie_metadata` produces
# (import_source, source_provider, source_file, source_url) describes the import
# itself and is deliberately allowed to change: "which import last touched this
# row" is only a true statement if the newest import may write it.
IMPORT_METADATA_FILM_KEYS = ("director", "actor", "poster_url", "backdrop_url", "personal")

# Movie columns an import writes, and the review field that can confirm each.
# `None` means no reviewer decision covers the column, so it is always fill-only.
# `sort_title` follows `title`: it is derived from it, so protecting one while
# rewriting the other would leave the film sorted under a name it no longer has.
IMPORT_MOVIE_COLUMNS: tuple[tuple[str, str | None, bool], ...] = (
    ("barcode", None, True),
    ("title", "title", True),
    ("sort_title", "title", True),
    ("original_title", None, True),
    ("year", "year", True),
    ("release_date", None, False),
    ("format", "format", True),
    ("edition", None, True),
    ("country", None, True),
    ("language", None, True),
    ("runtime_minutes", None, False),
    ("overview", "overview", True),
    ("rating", None, True),
    ("disc_count", None, False),
)

# Review fields that map onto a metadata key rather than a column.
IMPORT_REVIEW_METADATA_FIELDS = {"posterUrl": "poster_url", "backdropUrl": "backdrop_url"}

IMPORT_REVIEW_FIELDS = ("title", "year", "format", "overview", "posterUrl", "backdropUrl")


def import_product_identifiers(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The typed product identifiers on an import item, in wire shape.

    Accepts both the list an import plugin emits and the loose per-type keys an
    older or hand-built payload may carry, so a caller that never heard of
    `productIdentifiers` still gets its ASIN stored. Validation happens on write.
    """
    entries: list[dict[str, Any]] = []
    raw = item.get("productIdentifiers") or item.get("product_identifiers")
    if isinstance(raw, list):
        entries.extend(entry for entry in raw if isinstance(entry, dict))
    for key, identifier_type in (
        ("ean", "ean"),
        ("upc", "upc"),
        ("isbn", "isbn"),
        ("asin", "asin"),
        ("catalogNumber", "catalog_number"),
        ("catalog_number", "catalog_number"),
    ):
        value = clean_text(item.get(key))
        if value:
            entries.append({"type": identifier_type, "value": value})
    return entries


def import_review_confirmed_fields(item: dict[str, Any]) -> set[str]:
    """The fields a human explicitly confirmed in the import review.

    Fill-don't-overwrite protects a film from a *file*. It must not protect it
    from its owner: picking a metadata match or typing a manual override is a
    deliberate edit to this film, and silently declining it would report
    "applied" while changing nothing — a failure that comes back as success.

    Only fields carrying an actual value count. `apply_review_values` skips
    blank ones, so a key present-but-empty in the match was never applied and
    must not license an overwrite.
    """
    confirmed: set[str] = set()
    for key in ("importReviewMatch", "importReviewManualOverride"):
        raw = item.get(key)
        if not isinstance(raw, dict):
            continue
        for field in IMPORT_REVIEW_FIELDS:
            if clean_text(raw.get(field)):
                confirmed.add(field)
    return confirmed


def import_movie_conflict_assignments(confirmed_fields: set[str]) -> str:
    """Build the ON CONFLICT SET list, one rule per column.

    A column the reviewer confirmed reads EXCLUDED-first (the new value wins);
    every other column reads existing-first, so a value already on the film
    survives and only a blank one is filled. NULLIF treats '' as blank: a column
    emptied by an earlier write is not a value worth protecting.
    """
    assignments = []
    for column, review_field, is_text in IMPORT_MOVIE_COLUMNS:
        if review_field and review_field in confirmed_fields:
            assignments.append(f"{column}=COALESCE(EXCLUDED.{column}, movies.{column})")
        elif is_text:
            assignments.append(f"{column}=COALESCE(NULLIF(movies.{column}, ''), EXCLUDED.{column})")
        else:
            assignments.append(f"{column}=COALESCE(movies.{column}, EXCLUDED.{column})")
    return ",\n                ".join(assignments)


def import_movie_metadata(item: dict[str, Any], plugin_id: str) -> dict[str, Any]:
    metadata = {
        "import_source": plugin_id,
        "source_provider": item.get("sourceProvider") or plugin_id,
        "source_file": item.get("sourceFile"),
        "source_url": item.get("sourceUrl"),
        "director": item.get("director"),
        "actor": item.get("actor"),
        "poster_url": item.get("posterUrl") or item.get("poster_url"),
        "backdrop_url": item.get("backdropUrl") or item.get("backdrop_url"),
        "personal": item.get("personal"),
    }
    return {key: value for key, value in metadata.items() if value not in (None, "", [], {})}


def import_item_is_box_set_container(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    item_type = clean_text(item.get("itemType") or item.get("item_type") or item.get("entityType") or item.get("entity_type"))
    return item_type == "box_set" or item.get("isBoxSet") is True or item.get("is_box_set") is True


def import_item_container_specs(item: dict[str, Any]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for container_type, title in (
        ("collection", item.get("collectionTitle") or item.get("collection") or item.get("collection_title")),
        ("box_set", item.get("boxSetTitle") or item.get("boxSet") or item.get("box_set") or item.get("box_set_title")),
        ("vault", item.get("vaultTitle") or item.get("vault") or item.get("vault_title")),
    ):
        clean_title = clean_text(title)
        if clean_title:
            spec: dict[str, Any] = {"containerType": container_type, "title": clean_title}
            if container_type == "box_set" and import_item_is_box_set_container(item):
                spec.update(
                    {
                        "barcode": clean_text(item.get("barcode")),
                        "format": clean_text(item.get("format")),
                        "memberCount": len(item.get("boxSetMembers") or []),
                        "membersAreExplicit": bool(item.get("boxSetMembers")),
                        "boxSetProposal": item.get("boxSetProposal") if isinstance(item.get("boxSetProposal"), dict) else {},
                    }
                )
            elif container_type == "box_set" and clean_text(item.get("boxSetBarcode")):
                # The barcode the films of this set shared in the file: it is
                # the box's, so a scan finds the set (normalization, section 15).
                spec["barcode"] = clean_text(item.get("boxSetBarcode"))
            specs.append(spec)
    for raw in item.get("containers") or []:
        if not isinstance(raw, dict):
            continue
        container_type = clean_text(raw.get("containerType") or raw.get("type") or raw.get("container_type"))
        if container_type in {"boxset", "box-set"}:
            container_type = "box_set"
        if container_type not in {"collection", "box_set", "vault"}:
            continue
        title = clean_text(raw.get("title") or raw.get("name"))
        if title:
            specs.append(
                {
                    "containerType": container_type,
                    "title": title,
                    "barcode": clean_text(raw.get("barcode")),
                    "format": clean_text(raw.get("format")),
                    "memberCount": raw.get("memberCount") or raw.get("member_count"),
                    "membersAreExplicit": raw.get("membersAreExplicit") or raw.get("members_are_explicit"),
                    "boxSetProposal": raw.get("boxSetProposal") if isinstance(raw.get("boxSetProposal"), dict) else {},
                }
            )
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict[str, Any]] = []
    for spec in specs:
        key = import_container_release_key(
            spec["containerType"],
            spec["title"],
            barcode=spec.get("barcode"),
            media_format=spec.get("format"),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(spec)
    return unique


def import_box_set_member_list(proposal: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(proposal, dict):
        return []
    for key in ("members", "movies", "boxSetMovies", "box_set_movies", "items", "releases"):
        value = proposal.get(key)
        if isinstance(value, list):
            members = [item for item in value if isinstance(item, dict) and clean_text(item.get("title") or item.get("name"))]
            if members:
                return members
    return []


def import_box_set_evidence(proposal: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(proposal, dict):
        return {}
    evidence = proposal.get("boxSetEvidence") or proposal.get("box_set_evidence")
    return evidence if isinstance(evidence, dict) else {}


def import_box_set_evidence_bool(evidence: dict[str, Any], *keys: str) -> bool:
    for key in keys:
        if key in evidence:
            return bool_value(evidence.get(key))
    return False


def import_box_set_provider_text(proposal: dict[str, Any]) -> str:
    return (clean_text(
        proposal.get("provider")
        or proposal.get("source")
        or proposal.get("sourceLabel")
        or proposal.get("memberSource")
        or proposal.get("member_source")
    ) or "").casefold()


def import_box_set_candidate_only(proposal: dict[str, Any]) -> bool:
    evidence = import_box_set_evidence(proposal)
    confidence = (clean_text(
        evidence.get("memberConfidence")
        or evidence.get("member_confidence")
        or proposal.get("memberConfidence")
        or proposal.get("member_confidence")
    ) or "").casefold()
    member_source = (clean_text(
        evidence.get("memberSource")
        or evidence.get("member_source")
        or proposal.get("memberSource")
        or proposal.get("member_source")
    ) or "").casefold()
    return (
        bool_value(proposal.get("candidateOnly") or proposal.get("candidate_only"))
        or bool_value(proposal.get("detectedWithoutMembers") or proposal.get("detected_without_members"))
        or bool_value(evidence.get("detectedWithoutMembers") or evidence.get("detected_without_members"))
        or confidence in {"candidate", "fallback", "needs_confirmation"}
        or member_source in {"metadata_candidates", "candidate_search"}
    )


def import_box_set_auto_importable(proposal: dict[str, Any]) -> bool:
    if "upcitemdb" in import_box_set_provider_text(proposal):
        return False
    members = import_box_set_member_list(proposal)
    if len(members) < 2 or import_box_set_candidate_only(proposal):
        return False
    evidence = import_box_set_evidence(proposal)
    explicit = import_box_set_evidence_bool(evidence, "membersAreExplicit", "members_are_explicit")
    if not explicit:
        confidence = (clean_text(proposal.get("memberConfidence") or proposal.get("member_confidence")) or "").casefold()
        explicit = confidence in {"confirmed", "exact", "source_verified", "needs_member_confirmation"}
    barcode_match = import_box_set_evidence_bool(evidence, "barcodeMatch", "barcode_match")
    return barcode_match and explicit


def import_metadata_box_set_proposals(metadata_result: dict[str, Any]) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    seen: set[str] = set()
    query = metadata_result.get("query") if isinstance(metadata_result.get("query"), dict) else {}
    query_barcode = clean_text(query.get("externalBarcode") or query.get("barcode"))
    for result in metadata_result.get("results") or []:
        if not isinstance(result, dict):
            continue
        raw = result.get("raw") if isinstance(result.get("raw"), dict) else {}
        candidates: list[dict[str, Any]] = []
        for key in ("boxSetProposal", "box_set_proposal"):
            value = result.get(key)
            if isinstance(value, dict):
                candidates.append(value)
            raw_value = raw.get(key)
            if isinstance(raw_value, dict):
                candidates.append(raw_value)
        for key in ("boxSetProposals", "box_set_proposals"):
            value = result.get(key)
            if isinstance(value, list):
                candidates.extend(item for item in value if isinstance(item, dict))
            raw_value = raw.get(key)
            if isinstance(raw_value, list):
                candidates.extend(item for item in raw_value if isinstance(item, dict))
        for candidate in candidates:
            members = import_box_set_member_list(candidate)
            if len(members) < 2:
                continue
            normalized = {**candidate, "members": members, "movies": members}
            normalized.setdefault(
                "provider",
                clean_text(result.get("pluginId") or result.get("provider") or candidate.get("provider") or candidate.get("source")),
            )
            evidence = dict(import_box_set_evidence(normalized))
            if query_barcode and clean_text(normalized.get("barcode")) == query_barcode:
                evidence["barcodeMatch"] = True
            if evidence:
                normalized["boxSetEvidence"] = evidence
                normalized["box_set_evidence"] = evidence
            key = "|".join(
                [
                    clean_text(normalized.get("provider")) or "",
                    clean_text(normalized.get("barcode")) or "",
                    (clean_text(normalized.get("title") or normalized.get("name")) or "").casefold(),
                    ",".join((clean_text(member.get("title") or member.get("name")) or "").casefold() for member in members[:20]),
                ]
            )
            if key in seen:
                continue
            seen.add(key)
            proposals.append(normalized)
    return sorted(proposals, key=import_box_set_sort_key)


def import_box_set_sort_key(proposal: dict[str, Any]) -> tuple[int, int, int, int]:
    provider = import_box_set_provider_text(proposal)
    evidence = import_box_set_evidence(proposal)
    exact = import_box_set_evidence_bool(evidence, "barcodeMatch", "barcode_match")
    explicit = import_box_set_evidence_bool(evidence, "membersAreExplicit", "members_are_explicit")
    members = len(import_box_set_member_list(proposal))
    if "movievault" in provider:
        provider_rank = 1
    elif "bluray" in provider or "blu-ray" in provider:
        provider_rank = 2
    else:
        provider_rank = 5
    return (0 if exact and explicit else 1, provider_rank, 1 if import_box_set_candidate_only(proposal) else 0, -members)


def detect_import_item_box_set(conn, item: dict[str, Any], actor: dict[str, Any] | None) -> dict[str, Any] | None:
    barcode = clean_text(item.get("barcode"))
    if not barcode:
        return None
    query = {
        "barcode": barcode,
        "externalBarcode": barcode,
        "title": clean_text(item.get("title")),
        "year": clean_text(item.get("year")),
        "format": clean_text(item.get("format")),
        "detectBoxSets": True,
        "importBoxSets": True,
        "previewMode": True,
    }
    try:
        metadata_result = lookup_metadata_sources(conn, query, actor)
    except Exception as exc:
        return {"error": str(exc), "barcode": barcode}
    for proposal in import_metadata_box_set_proposals(metadata_result):
        if import_box_set_auto_importable(proposal):
            return {"proposal": proposal, "metadata": metadata_result, "barcode": barcode}
    return None


def import_container_id(
    plugin_id: str,
    source_hash: str,
    container_type: str,
    title: str,
    *,
    barcode: Any = "",
    media_format: Any = "",
) -> UUID:
    release_key = import_container_release_key(
        container_type,
        title,
        barcode=barcode,
        media_format=media_format,
    )
    return stable_uuid(f"container-import:{plugin_id}:{source_hash}:{':'.join(release_key)}")


def import_container_public_id(
    plugin_id: str,
    source_hash: str,
    container_type: str,
    title: str,
    container_id: UUID,
    *,
    barcode: Any = "",
    media_format: Any = "",
) -> str:
    """Readable, unique ``public_id`` for a container created by an import.

    The slug alone is not unique: ``source_public_id`` folds every run of
    punctuation into one ``-`` and cuts at 90 characters, so "Mission: Impossible"
    and "Mission Impossible" (two different container ids) share one slug and the
    second insert died on ``containers_public_id_key``. The container id is
    already deterministic per release, so its first digits make the public_id
    unique without making a re-import produce a different one.
    """
    barcode = clean_text(barcode) or ""
    media_format = clean_text(media_format) or ""
    identity = f"{plugin_id}-{source_hash[:12]}-{title}"
    if container_type == "box_set" and (barcode or media_format):
        identity = f"{identity}-{barcode or media_format}"
    slug = source_public_id(f"import-{container_type}", identity, fallback=str(container_id))
    return f"{slug}-{container_id.hex[:8]}"


def import_box_sets_without_films(conn, box_sets: dict[UUID, dict[str, str]]) -> list[dict[str, str]]:
    """The given box sets that have no film in them, in the order they were seen."""
    if not box_sets or not table_exists(conn, "container_movies"):
        return []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT container_id FROM container_movies WHERE container_id = ANY(%s)",
            (list(box_sets),),
        )
        filled = {str(row["container_id"]) for row in cur.fetchall()}
    return [entry for container_id, entry in box_sets.items() if str(container_id) not in filled]


def upsert_import_container(
    conn,
    *,
    plugin_id: str,
    source_hash: str,
    container_type: str,
    title: str,
    source_path: str,
    source_kind: str,
    barcode: str = "",
    metadata_extra: dict[str, Any] | None = None,
    actor: dict[str, Any] | None = None,
) -> tuple[UUID, bool]:
    """Create or update the container an import names; never another user's.

    A box set of somebody else found by barcode raises `ImportForeignRecord`.
    Where only the derived id collides, with a deleted or a foreign container,
    the importer gets one of their own.
    """
    metadata_extra = metadata_extra if isinstance(metadata_extra, dict) else {}
    owner_id = actor_or_instance_owner_id(conn, actor)
    incoming_format = clean_text(metadata_extra.get("format") or metadata_extra.get("media_format"))
    barcode = clean_text(barcode)
    container_id = import_container_id(
        plugin_id,
        source_hash,
        container_type,
        title,
        barcode=barcode,
        media_format=incoming_format,
    )
    with conn.cursor() as cur:
        if barcode:
            cur.execute(
                """
                SELECT id, owner_id
                FROM containers
                WHERE container_type=%s AND barcode=%s AND deleted_at IS NULL
                ORDER BY (owner_id IS NULL OR owner_id IS NOT DISTINCT FROM %s) DESC
                LIMIT 1
                """,
                (container_type, barcode, owner_id),
            )
            row = cur.fetchone()
            if row:
                if import_belongs_to_other(row.get("owner_id"), owner_id):
                    raise ImportForeignRecord("box set", row["id"])
                container_id = row["id"]
        elif container_type == "box_set" and incoming_format:
            cur.execute(
                """
                SELECT id, barcode, metadata
                FROM containers
                WHERE container_type=%s AND lower(title)=lower(%s) AND deleted_at IS NULL
                  AND (owner_id IS NULL OR owner_id IS NOT DISTINCT FROM %s)
                ORDER BY updated_at DESC
                """,
                (container_type, title, owner_id),
            )
            for row in cur.fetchall():
                existing_barcode = clean_text(row.get("barcode"))
                existing_metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
                existing_format = clean_text(existing_metadata.get("format") or existing_metadata.get("media_format"))
                if not existing_barcode and existing_format and physical_media_formats_compatible(existing_format, incoming_format):
                    container_id = row["id"]
                    break
        elif container_type != "box_set":
            # A collection has no barcode and no format to be told apart by, so
            # its title is what it is. The derived id below holds the file's
            # path, and an uploaded file gets a new folder every time: without
            # this, importing the same file again made every collection twice.
            cur.execute(
                """
                SELECT id
                FROM containers
                WHERE container_type=%s AND lower(title)=lower(%s) AND deleted_at IS NULL
                  AND (owner_id IS NULL OR owner_id IS NOT DISTINCT FROM %s)
                ORDER BY (owner_id IS NOT DISTINCT FROM %s) DESC, created_at
                LIMIT 1
                """,
                (container_type, title, owner_id, owner_id),
            )
            row = cur.fetchone()
            if row:
                container_id = row["id"]
        derived_id = container_id
        for attempt in range(2, 101):
            cur.execute("SELECT owner_id, deleted_at FROM containers WHERE id=%s", (container_id,))
            row = cur.fetchone()
            exists = bool(row)
            if not row or (not row.get("deleted_at") and not import_belongs_to_other(row.get("owner_id"), owner_id)):
                break
            container_id = stable_uuid(f"{derived_id}:{attempt}")
        else:
            raise RuntimeError("Could not allocate an id for this import container")
        # Only an INSERT stores this: the ON CONFLICT (id) branch below leaves the
        # public_id of an existing container alone.
        public_id = import_container_public_id(
            plugin_id,
            source_hash,
            container_type,
            title,
            container_id,
            barcode=barcode,
            media_format=incoming_format,
        )
        metadata = {
            "import_source": plugin_id,
            "source_kind": source_kind,
            "source_path": source_path,
            "source_hash": source_hash,
        }
        metadata.update({key: value for key, value in metadata_extra.items() if value not in (None, "", [], {})})
        cur.execute(
            """
            INSERT INTO containers (
                id, public_id, container_type, title, barcode, owner_id, metadata, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now())
            ON CONFLICT (id) DO UPDATE SET
                title=EXCLUDED.title,
                barcode=COALESCE(NULLIF(containers.barcode, ''), EXCLUDED.barcode),
                metadata=containers.metadata || EXCLUDED.metadata,
                updated_at=now()
            """,
            (
                container_id,
                public_id,
                container_type,
                title,
                barcode or None,
                owner_id,
                Jsonb(
                    json_ready(
                        metadata
                    )
                ),
            ),
        )
    return container_id, not exists


def link_import_movie_to_container(
    conn,
    *,
    container_id: UUID,
    container_type: str,
    movie_id: UUID,
    sort_order: int,
) -> bool:
    if container_type == "collection":
        if not table_exists(conn, "collection_items"):
            return False
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO collection_items (collection_id, item_type, item_id, sort_order, created_at)
                VALUES (%s, 'movie', %s, %s, now())
                ON CONFLICT (collection_id, item_type, item_id) DO UPDATE SET sort_order=EXCLUDED.sort_order
                """,
                (container_id, movie_id, sort_order),
            )
        return True
    if not table_exists(conn, "container_movies"):
        return False
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO container_movies (container_id, movie_id, sort_order, created_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (container_id, movie_id) DO UPDATE SET sort_order=EXCLUDED.sort_order
            """,
            (container_id, movie_id, sort_order),
        )
    return True


def import_year(value: Any) -> str:
    # `clean_text` returns None, not "", for an absent value — so the `or ""` is
    # load-bearing. Without it every row that carries neither a year nor a
    # release date died on `len(None)` inside the per-item try, was recorded as
    # "object of type 'NoneType' has no len()" and never written. That is the
    # normal shape of a row from a source whose date column describes the disc
    # rather than the film (see `releaseDateIsEditionDate`), which is exactly
    # when this function is reached.
    raw = clean_text(value) or ""
    for idx in range(0, max(len(raw) - 3, 0)):
        candidate = raw[idx : idx + 4]
        if candidate.isdigit() and 1800 <= int(candidate) <= 2200:
            return candidate
    return ""


def import_release_date(value: Any) -> str | None:
    raw = clean_text(value)
    if not raw or re.fullmatch(r"\d{4}", raw):
        return None
    normalized = raw.replace("/", "-").strip()
    for pattern, order in (
        (r"^(\d{4})-(\d{1,2})-(\d{1,2})$", "ymd"),
        (r"^(\d{1,2})-(\d{1,2})-(\d{4})$", "dmy"),
    ):
        match = re.match(pattern, normalized)
        if not match:
            continue
        parts = [int(part) for part in match.groups()]
        year, month, day = parts if order == "ymd" else (parts[2], parts[1], parts[0])
        try:
            if not 1800 <= year <= 2200:
                return None
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def import_new_movie_id(conn, seed: str, owner_id: Any) -> tuple[UUID, UUID | None]:
    """A repeatable id for a new import row, and the same id again if it exists.

    The id derived from the row can already be taken by a deleted film or by
    another user's; neither may be written, so the next derived id is tried.
    """
    for attempt in range(1, 100):
        movie_id = stable_uuid(f"movie:{seed}" if attempt == 1 else f"movie:{seed}:{attempt}")
        with conn.cursor() as cur:
            cur.execute("SELECT owner_id, deleted_at FROM movies WHERE id=%s", (movie_id,))
            row = cur.fetchone()
        if not row:
            return movie_id, None
        if not row.get("deleted_at") and not import_belongs_to_other(row.get("owner_id"), owner_id):
            return movie_id, movie_id
    raise RuntimeError("Could not allocate an id for this import row")


def release_deleted_codes(conn, item: dict[str, Any]) -> None:
    """Free the codes a deleted film still holds, for the new record that replaces it.

    `movies.barcode` and the scannable product codes are unique, tombstones
    included, so the new record could not carry them otherwise.
    """
    barcode = clean_text(item.get("barcode"))
    codes = [
        value
        for value in [barcode, *(clean_text(entry.get("value")) for entry in import_product_identifiers(item))]
        if value
    ]
    if not codes:
        return
    with conn.cursor() as cur:
        if barcode:
            cur.execute("UPDATE movies SET barcode=NULL WHERE barcode=%s AND deleted_at IS NOT NULL", (barcode,))
        if table_exists(conn, "movie_product_identifiers"):
            cur.execute(
                """
                DELETE FROM movie_product_identifiers i
                USING movies m
                WHERE m.id=i.movie_id AND m.deleted_at IS NOT NULL
                  AND i.identifier_type IN ('ean', 'upc', 'isbn')
                  AND i.identifier_value = ANY(%s)
                """,
                (codes,),
            )


def upsert_import_movie(
    conn,
    plugin_id: str,
    item: dict[str, Any],
    *,
    actor: dict[str, Any] | None = None,
    exclude_ids: Any = None,
    notes: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
) -> tuple[UUID, bool]:
    """Write one import row as a film.

    `provenance`: a caller that writes more onto the film after this (specs,
    cast) passes a dict, gets the film's state from before the row under
    `before`, and records what the run filled itself when it is done. Without
    it this function records what it wrote.

    `exclude_ids`: films other rows of this import wrote; see
    `import_movie_existing_id`. `notes` receives what the caller must report:
    `sameRecordAsEarlierRow` when the row's own address is a film an earlier
    row wrote (two rows with one id), `barcodeLeftOut` when its barcode is on
    such a film and so cannot be written a second time, and the two outcomes
    of `import_id_match_verdict` that a person should see.
    """
    from next_app import clamp_disc_count

    title = clean_text(item.get("title"))
    if not title:
        raise RuntimeError("Import item is missing title")
    edition, edition_shortened = shorten_edition(clean_text(item.get("edition")))
    external_id = clean_text(item.get("externalId") or item.get("external_id"))
    raw_release_date = item.get("releaseDate") or item.get("release_date")
    year = clean_text(item.get("year")) or import_year(raw_release_date)
    release_date = import_release_date(raw_release_date)
    seed = f"{plugin_id}:{external_id or title}:{year}:{clean_text(item.get('barcode'))}"
    proposed_public_id = source_public_id(f"import-{plugin_id}", external_id or seed, fallback=seed)
    owner_id = actor_or_instance_owner_id(conn, actor)
    excluded = set(exclude_ids or ())
    existing_id = import_movie_existing_id(
        conn, item, public_id=proposed_public_id, owner_id=owner_id, exclude_ids=excluded, notes=notes
    )
    if existing_id and existing_id in excluded and notes is not None:
        notes["sameRecordAsEarlierRow"] = True
    row_barcode = clean_text(item.get("barcode"))
    if row_barcode and excluded:
        # `movies.barcode` is unique. A film of this import holds the code, the
        # row is another disc, so the row is written without it and reported.
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM movies WHERE barcode=%s AND deleted_at IS NULL", (row_barcode,))
            holder = cur.fetchone()
        if holder and holder["id"] in excluded and holder["id"] != existing_id:
            item = {**item, "barcode": ""}
            if notes is not None:
                notes["barcodeLeftOut"] = row_barcode
    if existing_id:
        with conn.cursor() as cur:
            cur.execute("SELECT owner_id FROM movies WHERE id=%s", (existing_id,))
            row = cur.fetchone()
        if row and import_belongs_to_other(row.get("owner_id"), owner_id):
            raise ImportForeignRecord("movie", existing_id)
        movie_id = existing_id
    else:
        movie_id, existing_id = import_new_movie_id(conn, seed, owner_id)
    # What the film said before this row wrote anything; a new film said nothing.
    provenance_before = (
        next_import_provenance.snapshot(conn, movie_id)
        if existing_id and next_import_provenance.available(conn)
        else {}
    )
    public_id = proposed_public_id if external_id else source_public_id(f"import-{plugin_id}", str(movie_id), fallback=str(movie_id))
    if not existing_id:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM movies WHERE public_id=%s AND id<>%s", (public_id, movie_id))
            if cur.fetchone():
                public_id = f"{public_id}-{movie_id.hex[:8]}"
        release_deleted_codes(conn, item)
    metadata = import_movie_metadata(item, plugin_id)
    confirmed_fields = import_review_confirmed_fields(item)
    protected_metadata_keys = [
        key
        for key in IMPORT_METADATA_FILM_KEYS
        if key not in {IMPORT_REVIEW_METADATA_FIELDS[field] for field in confirmed_fields if field in IMPORT_REVIEW_METADATA_FIELDS}
    ]
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO movies (
                id,
                public_id,
                barcode,
                title,
                sort_title,
                original_title,
                year,
                release_date,
                format,
                edition,
                country,
                language,
                runtime_minutes,
                overview,
                rating,
                disc_count,
                metadata,
                owner_id,
                created_at,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
            -- An import FILLS a field, it does not OVERWRITE one: the
            -- assignments below read existing-first, so a value already on the
            -- film survives and only a blank one is filled from the file. The
            -- exception is a field a human confirmed in the review queue, which
            -- reads EXCLUDED-first -- see import_movie_conflict_assignments().
            --
            -- The old clause was EXCLUDED-first for every column, which let a
            -- file rewrite curated data. That is how a Blu-ray.com row retitled
            -- a film to "Bohemian Rhapsody 4K" and dated Back to the Future to
            -- 2012, the year of the disc: both fields were already correct. It
            -- is also what made a bad import unrepairable, because the rollback
            -- only deletes films the import CREATED -- an overwritten field on
            -- a film that merely got updated has nothing left to restore from.
            ON CONFLICT (id) DO UPDATE SET
                {import_movie_conflict_assignments(confirmed_fields)},
                -- Same rule inside the metadata blob: existing keys win
                -- (right-hand side of ||), missing ones are filled. The second
                -- term puts the provenance keys back on top, because those
                -- describe *this* import rather than the film -- which import
                -- last touched a row is only true if it is allowed to change.
                metadata=(EXCLUDED.metadata || COALESCE(movies.metadata, '{{}}'::jsonb))
                    || (EXCLUDED.metadata - %s::text[]),
                updated_at=now()
            """,
            (
                movie_id,
                public_id,
                clean_text(item.get("barcode")) or None,
                title,
                clean_text(item.get("sortTitle") or item.get("sort_title") or title),
                clean_text(item.get("originalTitle") or item.get("original_title")) or None,
                year or None,
                release_date,
                clean_text(item.get("format")) or None,
                edition or None,
                clean_text(item.get("country")) or None,
                clean_text(item.get("language")) or None,
                item.get("runtimeMinutes") or item.get("runtime_minutes") or None,
                clean_text(item.get("overview") or item.get("plot")) or None,
                clean_text(item.get("rating")) or None,
                clamp_disc_count(item.get("discCount") or item.get("disc_count")),
                Jsonb(json_ready(metadata)),
                # Set on insert only; a re-import never changes the owner (#1002).
                owner_id,
                protected_metadata_keys,
            ),
        )
        if table_exists(conn, "movie_identifiers"):
            for provider, identifier in {
                "tmdb": clean_text(item.get("tmdbId") or item.get("tmdb_id")),
                "imdb": clean_text(item.get("imdbId") or item.get("imdb_id")),
            }.items():
                if not identifier:
                    continue
                cur.execute(
                    """
                    INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)
                    VALUES (%s, %s, 'movie_id', %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (movie_id, provider, identifier),
                )
    # The product codes the row carried beside the resolving barcode: the EAN a
    # European pressing lists next to its UPC, an Amazon ASIN, a catalogue
    # number. `movies.barcode` holds one value and a scan must resolve to one
    # film, so without this the others are read and dropped.
    #
    # Added, never replaced. The file describes the pressing as one source saw
    # it and knows nothing of the codes this film already carries from a scan or
    # an earlier import; replacing the set would delete them. Same rule as every
    # other import field.
    add_movie_identifiers(conn, movie_id, import_product_identifiers(item))
    if edition_shortened and notes is not None:
        # An import fills and does not overwrite: only report the cut when the
        # film now actually holds the shortened text.
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM movies WHERE id=%s AND edition=%s", (movie_id, edition))
            if cur.fetchone():
                notes["editionShortened"] = True
    if provenance is None:
        next_import_provenance.record(conn, movie_id, plugin_id, provenance_before)
    else:
        provenance["before"] = provenance_before
    return movie_id, existing_id is None


def import_box_set_member_item(parent_item: dict[str, Any], proposal: dict[str, Any], member: dict[str, Any], index: int) -> dict[str, Any]:
    parent_format = clean_text(parent_item.get("format") or proposal.get("format"))
    title = clean_text(member.get("title") or member.get("name") or member.get("originalTitle") or member.get("original_title"))
    parent_release_ref = clean_text(proposal.get("barcode")) or clean_text(parent_item.get("barcode")) or parent_format or "box-set"
    member_format = clean_text(member.get("format"))
    if parent_format and (not member_format or not physical_media_formats_compatible(member_format, parent_format)):
        member_format = parent_format
    item = {
        "title": title,
        "originalTitle": clean_text(member.get("originalTitle") or member.get("original_title") or title),
        "year": clean_text(member.get("year") or member.get("releaseYear") or member.get("release_year")),
        "releaseDate": clean_text(member.get("releaseDate") or member.get("release_date")),
        "format": member_format,
        "barcode": clean_text(member.get("barcode")),
        "tmdbId": clean_text(member.get("tmdbId") or member.get("tmdb_id")),
        "imdbId": clean_text(member.get("imdbId") or member.get("imdb_id")),
        "overview": clean_text(member.get("overview") or member.get("plot")),
        "posterUrl": clean_text(member.get("posterUrl") or member.get("poster_url") or member.get("poster")),
        "backdropUrl": clean_text(member.get("backdropUrl") or member.get("backdrop_url") or member.get("backdrop")),
        "sourceProvider": clean_text(member.get("source") or member.get("provider") or proposal.get("provider")),
        "sourceUrl": clean_text(member.get("sourceUrl") or member.get("source_url")),
        "sourceFile": parent_item.get("sourceFile"),
        "externalId": clean_text(
            member.get("externalId")
            or member.get("external_id")
            or member.get("sourceRef")
            or member.get("source_ref")
            or f"{parent_release_ref}:member:{index}:{title}"
        ),
    }
    return {key: value for key, value in item.items() if value not in (None, "", [], {})}


def import_actor_can_view(conn, actor: dict[str, Any] | None, movie_id: Any) -> bool:
    try:  # pragma: no cover - package import for tests and local tooling
        from .next_app import actor_can_view_movie
    except ImportError:  # pragma: no cover - supports direct module execution
        from next_app import actor_can_view_movie
    return bool(actor) and actor_can_view_movie(conn, actor, movie_id)


def reviewed_box_set_detection(item: dict[str, Any]) -> dict[str, Any] | None:
    """A box set whose films came with the row (approved in review, or listed by the file)."""
    if not import_item_is_box_set_container(item):
        return None
    proposal = item.get("boxSetProposal") if isinstance(item.get("boxSetProposal"), dict) else {}
    members = [
        member if isinstance(member, dict) else {"title": member}
        for member in item.get("boxSetMembers") or []
    ]
    members = import_box_set_member_list({"members": members}) or import_box_set_member_list(proposal)
    if not members:
        return None
    title = next(
        (spec["title"] for spec in import_item_container_specs(item) if spec["containerType"] == "box_set"),
        clean_text(proposal.get("title") or item.get("title")),
    )
    return {
        "reviewed": True,
        "barcode": clean_text(item.get("barcode") or proposal.get("barcode")),
        "proposal": {**proposal, "title": title, "members": members},
    }


def persist_import_box_set_item(
    conn,
    *,
    plugin_id: str,
    source_hash: str,
    source_path: str,
    source_kind: str,
    item: dict[str, Any],
    detection: dict[str, Any],
    index: int,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    proposal = detection.get("proposal") if isinstance(detection.get("proposal"), dict) else {}
    barcode = clean_text(detection.get("barcode") or item.get("barcode") or proposal.get("barcode"))
    title = clean_text(proposal.get("title") or proposal.get("name") or item.get("title"))
    media_format = clean_text(proposal.get("format") or item.get("format"))
    if not title:
        raise RuntimeError("Detected box-set is missing a title")
    members = import_box_set_member_list(proposal)
    if len(members) < (1 if detection.get("reviewed") else 2):
        raise RuntimeError("Detected box-set does not contain enough members")
    evidence = import_box_set_evidence(proposal)
    container_id, was_container_created = upsert_import_container(
        conn,
        plugin_id=plugin_id,
        source_hash=source_hash,
        container_type="box_set",
        title=title,
        source_path=source_path,
        source_kind=source_kind,
        barcode=barcode,
        metadata_extra={
            "format": media_format,
            "box_set_evidence": evidence,
            "boxSetEvidence": evidence,
            "member_source": clean_text(proposal.get("memberSource") or proposal.get("member_source") or proposal.get("source")),
            "member_confidence": clean_text(proposal.get("memberConfidence") or proposal.get("member_confidence")),
            "member_count": len(members),
            "import_detected_box_set": True,
        },
        actor=actor,
    )
    imported_members: list[dict[str, Any]] = []
    movie_ids: list[str] = []
    created = 0
    updated = 0
    links = 0
    skipped_foreign: list[str] = []
    for member_index, member in enumerate(members[:50], start=1):
        member_item = import_box_set_member_item(item, proposal, member, member_index)
        if not clean_text(member_item.get("title")):
            continue
        try:
            movie_id, was_created = upsert_import_movie(conn, plugin_id, member_item, actor=actor)
        except ImportForeignRecord as foreign:
            skipped_foreign.append(clean_text(member_item.get("title")))
            # Placing somebody's film in one's own set changes nothing on the
            # film, but only a film the importer can see may be placed.
            if import_actor_can_view(conn, actor, foreign.record_id) and link_import_movie_to_container(
                conn,
                container_id=container_id,
                container_type="box_set",
                movie_id=foreign.record_id,
                sort_order=member_index,
            ):
                links += 1
            continue
        if link_import_movie_to_container(
            conn,
            container_id=container_id,
            container_type="box_set",
            movie_id=movie_id,
            sort_order=member_index,
        ):
            links += 1
        movie_ids.append(str(movie_id))
        created += 1 if was_created else 0
        updated += 0 if was_created else 1
        imported_members.append(
            {
                "index": member_index,
                "id": str(movie_id),
                "title": clean_text(member_item.get("title")),
                "year": clean_text(member_item.get("year")),
                "barcode": clean_text(member_item.get("barcode")),
                "action": "created" if was_created else "updated",
            }
        )
    return {
        "containerId": str(container_id),
        "containerTitle": title,
        "containerCreated": was_container_created,
        "memberMovieIds": movie_ids,
        "members": imported_members,
        "created": created,
        "updated": updated,
        "links": links,
        "memberCount": len(imported_members),
        "skippedOtherOwner": skipped_foreign,
        "barcode": barcode,
        "format": media_format,
        "provider": clean_text(proposal.get("provider") or proposal.get("source")),
        "evidence": evidence,
    }


def queue_import_metadata_refresh_jobs(
    conn,
    movie_ids: list[str],
    *,
    actor: dict[str, Any] | None,
    plugin_id: str,
    source_kind: str,
) -> list[str]:
    if not movie_ids or not background_jobs_ready(conn):
        return []
    requested_by = actor if isinstance(actor, dict) else {}
    queued_ids: list[str] = []
    with conn.cursor() as cur:
        for movie_id in dict.fromkeys(str(value) for value in movie_ids if value):
            cur.execute(
                """
                INSERT INTO background_jobs (job_type, payload)
                VALUES (%s, %s)
                RETURNING id
                """,
                (
                    METADATA_REFRESH_JOB_TYPE,
                    Jsonb(
                        json_ready(
                            {
                                "movieId": movie_id,
                                "dryRun": False,
                                "requestedBy": requested_by,
                                "source": "import",
                                "importPluginId": plugin_id,
                                "sourceKind": source_kind,
                            }
                        )
                    ),
                ),
            )
            row = cur.fetchone()
            if row and row.get("id"):
                queued_ids.append(str(row["id"]))
    return queued_ids


#: Reasons a row of the file is not a title of its own after the import, and
#: how the report words each.
IMPORT_ROW_REPORT_NOT_IMPORTED = {
    "duplicate": "in the file more than once",
    "no_title": "without a title",
    "wishlist": "on the wishlist",
    "not_in_collection": "marked as not in the collection",
    "same_id_as_earlier_row": "with the id of an earlier row",
}
IMPORT_ROW_REPORT_LIMIT = 2000


def import_checkpoint(conn, job_id: Any) -> dict[str, list[str]]:
    """What an earlier, interrupted run of this import job already created."""
    movies: list[str] = []
    containers: list[str] = []
    if job_id:
        with conn.cursor() as cur:
            # Where a job interrupted before `import_job_records` existed kept it.
            cur.execute("SELECT result FROM background_jobs WHERE id=%s", (job_id,))
            row = cur.fetchone() or {}
            legacy = (row.get("result") or {}).get("importCheckpoint") or {}
            movies.extend(legacy.get("movies") or [])
            containers.extend(legacy.get("containers") or [])
            if table_exists(conn, "import_job_records"):
                cur.execute("SELECT record_type, record_id FROM import_job_records WHERE job_id=%s", (job_id,))
                for record in cur.fetchall():
                    (movies if record["record_type"] == "movie" else containers).append(str(record["record_id"]))
    return {"movies": list(dict.fromkeys(movies)), "containers": list(dict.fromkeys(containers))}


def save_import_checkpoint(conn, job_id: Any, movies: list[str], containers: set[UUID]) -> None:
    """Add the records a row created to the job's checkpoint.

    Only what is new is passed and written: one insert per created record, so
    the cost of a row does not grow with the rows before it.
    """
    if not job_id:
        return
    records = [("movie", str(value)) for value in movies] + [("container", str(value)) for value in containers]
    if not records:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO import_job_records (job_id, record_type, record_id)
            VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            [(job_id, record_type, record_id) for record_type, record_id in records],
        )


def begin_import_row(conn) -> None:
    """Open the row's transaction.

    The ``transaction()`` around the writes is then a savepoint, so the row is
    committed together with its checkpoint and never without it.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT 1")


def persist_collection_import(
    plugin_id: str, result: dict[str, Any], actor: dict[str, Any] | None, *, job_id: Any = None
) -> dict[str, Any]:
    if result.get("status") not in {"completed", "ok"}:
        return {"skipped": True, "reason": result.get("error") or result.get("status") or "import did not complete"}
    items = result.get("items") or []
    if not isinstance(items, list):
        return {"skipped": True, "reason": "import_source result did not contain items"}
    total_items = len(items)
    with connect() as conn:
        if not table_exists(conn, "movies"):
            return {"skipped": True, "reason": "movies table is not initialized"}
        source_hash = clean_text(result.get("sourceDatabaseHash")) or hashlib.sha256(
            f"{plugin_id}:{result.get('sourcePath')}".encode("utf-8")
        ).hexdigest()
        source_path = clean_text(result.get("sourcePath"))
        source_kind = clean_text(result.get("sourceKind") or plugin_id)
        container_cache: dict[tuple[str, str, str], UUID] = {}
        container_titles: dict[tuple[str, str, str], str] = {}
        container_created: set[UUID] = set()
        container_links = 0
        box_sets_imported = 0
        box_sets_created = 0
        empty_box_sets_created = 0
        # Box sets this file asked for without listing their films.
        memberless_box_sets: dict[UUID, dict[str, str]] = {}
        box_sets_updated = 0
        imported = 0
        created = 0
        updated = 0
        linked = 0
        errors = []
        box_set_detection_errors = []
        detected_box_sets: list[dict[str, Any]] = []
        imported_movies: list[dict[str, Any]] = []
        imported_movie_ids: list[str] = []
        created_movie_ids: list[str] = []
        # Read once for the whole run rather than per row: an import is
        # thousands of rows and the definitions cannot change mid-transaction.
        custom_field_defs = custom_field_definition_rows(conn)
        skipped_other_owner: list[dict[str, Any]] = []
        # Films the rows of this run wrote. A later row never matches one of
        # them: two rows of one file are two discs (normalization, section 15).
        written_by_this_run: set[UUID] = set()
        # Rows that did not become a film of their own, or lost a value, with
        # the reason. Starts with what the plugin left out while reading.
        row_report: list[dict[str, Any]] = [
            entry for entry in (result.get("rowReport") or []) if isinstance(entry, dict)
        ]
        custom_values_filled = 0
        custom_value_skips: dict[str, int] = {}
        # What the file says about the owner's copies, and the fields the owner
        # defined in the app the file came from (next_import_copy_data).
        copy_data_user_id = actor_or_instance_owner_id(conn, actor)
        copy_data_counts: dict[str, int] = {}
        custom_field_mapping, custom_field_counts = next_import_copy_data.ensure_import_custom_fields(
            conn, result.get("customFieldDefinitions"), actor
        )
        if custom_field_counts.get("created") or custom_field_counts.get("optionsAdded"):
            custom_field_defs = custom_field_definition_rows(conn)
        # Every row is committed on its own, so an interrupted run keeps what it
        # wrote. A rerun finds those rows again; the checkpoint remembers which
        # of them this import created, for the report and for undoing it.
        checkpoint = import_checkpoint(conn, job_id)
        resumed_movies = set(checkpoint["movies"])
        resumed_containers = set(checkpoint["containers"])
        # What the checkpoint already holds, so a row adds only what is new.
        created_movie_id_set: set[str] = set()
        checkpointed_movies = set(resumed_movies)
        checkpointed_containers = {UUID(value) for value in resumed_containers}
        conn.commit()
        for index, item in enumerate(items[:IMPORT_ROW_LIMIT], start=1):
            if not isinstance(item, dict):
                continue
            row_first_movie = len(imported_movie_ids)
            row_first_created = len(created_movie_ids)
            try:
                box_set_detection = reviewed_box_set_detection(item) or detect_import_item_box_set(
                    conn, item, actor
                )
                if box_set_detection and box_set_detection.get("error"):
                    box_set_detection_errors.append(
                        {
                            "index": index,
                            "title": clean_text(item.get("title")),
                            "barcode": clean_text(item.get("barcode")),
                            "error": box_set_detection.get("error"),
                        }
                    )
                if box_set_detection and isinstance(box_set_detection.get("proposal"), dict):
                    begin_import_row(conn)
                    with conn.transaction():
                        box_set_result = persist_import_box_set_item(
                            conn,
                            plugin_id=plugin_id,
                            source_hash=source_hash,
                            source_path=source_path,
                            source_kind=source_kind,
                            item=item,
                            detection=box_set_detection,
                            index=index,
                            actor=actor,
                        )
                    skipped_other_owner.extend(
                        {"index": index, "title": title}
                        for title in box_set_result.get("skippedOtherOwner") or []
                    )
                    imported += 1
                    created += int(box_set_result.get("created") or 0)
                    updated += int(box_set_result.get("updated") or 0)
                    container_links += int(box_set_result.get("links") or 0)
                    container_id = UUID(str(box_set_result["containerId"]))
                    container_key = import_container_release_key(
                        "box_set",
                        clean_text(box_set_result.get("containerTitle")),
                        barcode=box_set_result.get("barcode"),
                        media_format=box_set_result.get("format"),
                    )
                    container_cache[container_key] = container_id
                    container_titles[container_key] = clean_text(box_set_result.get("containerTitle"))
                    if box_set_result.get("containerCreated"):
                        container_created.add(container_id)
                    member_ids = [str(value) for value in box_set_result.get("memberMovieIds") or [] if value]
                    imported_movie_ids.extend(member_ids)
                    created_movie_ids.extend(
                        str(member.get("id"))
                        for member in box_set_result.get("members") or []
                        if member.get("action") == "created" and member.get("id")
                    )
                    detected_box_sets.append(
                        {
                            "index": index,
                            "id": box_set_result.get("containerId"),
                            "title": box_set_result.get("containerTitle"),
                            "barcode": box_set_result.get("barcode"),
                            "provider": box_set_result.get("provider"),
                            "memberCount": box_set_result.get("memberCount"),
                            "created": box_set_result.get("containerCreated"),
                        }
                    )
                    imported_movies.append(
                        {
                            "index": index,
                            "id": box_set_result.get("containerId"),
                            "title": box_set_result.get("containerTitle"),
                            "barcode": box_set_result.get("barcode"),
                            "action": "box_set_created" if box_set_result.get("containerCreated") else "box_set_updated",
                            "memberCount": box_set_result.get("memberCount"),
                            "members": (box_set_result.get("members") or [])[:20],
                            "reviewAction": clean_text(item.get("importReviewAction")),
                        }
                    )
                    continue
                local_container_cache: dict[tuple[str, str, str], UUID] = {}
                local_container_titles: dict[tuple[str, str, str], str] = {}
                local_container_created: set[UUID] = set()
                local_container_links = 0
                if import_item_is_box_set_container(item):
                    with conn.transaction():
                        if table_exists(conn, "containers"):
                            for spec in import_item_container_specs(item):
                                if spec["containerType"] != "box_set":
                                    continue
                                key = import_container_release_key(
                                    spec["containerType"],
                                    spec["title"],
                                    barcode=spec.get("barcode") or item.get("barcode"),
                                    media_format=spec.get("format") or item.get("format"),
                                )
                                spec_container_id = container_cache.get(key) or local_container_cache.get(key)
                                if not spec_container_id:
                                    local_container_titles[key] = spec["title"]
                                    proposal = spec.get("boxSetProposal") if isinstance(spec.get("boxSetProposal"), dict) else {}
                                    spec_container_id, was_container_created = upsert_import_container(
                                        conn,
                                        plugin_id=plugin_id,
                                        source_hash=source_hash,
                                        container_type=spec["containerType"],
                                        title=spec["title"],
                                        source_path=source_path,
                                        source_kind=source_kind,
                                        barcode=clean_text(spec.get("barcode") or item.get("barcode")),
                                        metadata_extra={
                                            "format": clean_text(spec.get("format") or item.get("format")),
                                            "import_item_type": "box_set",
                                            "box_set_proposal": proposal,
                                            "member_count": spec.get("memberCount") or len(item.get("boxSetMembers") or []),
                                            "members_are_explicit": spec.get("membersAreExplicit") or bool(item.get("boxSetMembers")),
                                        },
                                        actor=actor,
                                    )
                                    local_container_cache[key] = spec_container_id
                                    if was_container_created:
                                        local_container_created.add(spec_container_id)
                                if not item.get("boxSetMembers"):
                                    memberless_box_sets[spec_container_id] = {
                                        "id": str(spec_container_id),
                                        "title": spec["title"],
                                        "barcode": clean_text(spec.get("barcode") or item.get("barcode")) or "",
                                    }
                    imported += 1
                    box_sets_imported += 1
                    if local_container_created:
                        box_sets_created += 1
                        created += 1
                        if not item.get("boxSetMembers"):
                            empty_box_sets_created += 1
                    else:
                        box_sets_updated += 1
                        updated += 1
                    container_cache.update(local_container_cache)
                    container_titles.update(local_container_titles)
                    container_created.update(local_container_created)
                    imported_movies.append(
                        {
                            "index": index,
                            "id": str(next(iter(local_container_cache.values()), "")),
                            "title": clean_text(item.get("title")),
                            "year": clean_text(item.get("year")),
                            "barcode": clean_text(item.get("barcode")),
                            "action": "container_created" if local_container_created else "container_updated",
                            "reviewAction": clean_text(item.get("importReviewAction")),
                            "itemType": "box_set",
                        }
                    )
                    continue
                begin_import_row(conn)
                with conn.transaction():
                    row_notes: dict[str, Any] = {}
                    row_provenance: dict[str, Any] = {}
                    movie_id, was_created = upsert_import_movie(
                        conn, plugin_id, item, actor=actor, exclude_ids=written_by_this_run, notes=row_notes,
                        provenance=row_provenance,
                    )
                    # Fill-only, and never fatal: see fill_movie_custom_values.
                    # A column mapped to a field that has since been archived,
                    # or a cell the field's type refuses, is counted and
                    # reported rather than ending the run for every other row.
                    filled, skip_reasons = fill_movie_custom_values(
                        conn,
                        movie_id,
                        next_import_copy_data.remap_import_custom_values(
                            item.get("customFields") or item.get("custom_fields"), custom_field_mapping
                        ),
                        fields=custom_field_defs,
                    )
                    custom_values_filled += filled
                    for reason in skip_reasons:
                        custom_value_skips[reason] = custom_value_skips.get(reason, 0) + 1
                    # In a savepoint of its own: a value the database refuses
                    # costs that value, not the film.
                    try:
                        with conn.transaction():
                            row_copy_counts = next_import_copy_data.fill_import_copy_data(
                                conn, movie_id, item, user_id=copy_data_user_id, was_created=was_created
                            )
                    except Exception:
                        row_copy_counts = {"failed": 1}
                    for name, count in row_copy_counts.items():
                        if count:
                            copy_data_counts[name] = copy_data_counts.get(name, 0) + int(count)
                    # The cast and crew the file lists, as changes beside the
                    # film's list and marked as the file's.
                    credits_added = next_import_copy_data.fill_import_credits(
                        conn, movie_id, item.get("credits"), plugin_id=plugin_id, user_id=copy_data_user_id
                    )
                    if credits_added:
                        copy_data_counts["credits"] = copy_data_counts.get("credits", 0) + credits_added
                        try:
                            with conn.transaction():
                                next_movie_credits.emit_movie_credits_change(conn, movie_id, only_if_changed=True)
                        except Exception:
                            # The lines are stored; the apps get them with the next change.
                            pass
                    # Last, so that it sees everything the row wrote.
                    next_import_provenance.record(conn, movie_id, plugin_id, row_provenance.get("before"))
                    if table_exists(conn, "containers"):
                        for spec in import_item_container_specs(item):
                            key = import_container_release_key(
                                spec["containerType"],
                                spec["title"],
                                barcode=spec.get("barcode"),
                                media_format=spec.get("format"),
                            )
                            spec_container_id = container_cache.get(key) or local_container_cache.get(key)
                            if not spec_container_id:
                                try:
                                    spec_container_id, was_container_created = upsert_import_container(
                                        conn,
                                        plugin_id=plugin_id,
                                        source_hash=source_hash,
                                        container_type=spec["containerType"],
                                        title=spec["title"],
                                        source_path=source_path,
                                        source_kind=source_kind,
                                        barcode=clean_text(spec.get("barcode")),
                                        metadata_extra={
                                            "format": clean_text(spec.get("format")),
                                            "member_count": spec.get("memberCount"),
                                            "members_are_explicit": spec.get("membersAreExplicit"),
                                        },
                                        actor=actor,
                                    )
                                except ImportForeignRecord:
                                    # The film is the importer's; only the set is not.
                                    continue
                                local_container_titles[key] = spec["title"]
                                local_container_cache[key] = spec_container_id
                                if was_container_created:
                                    local_container_created.add(spec_container_id)
                            if link_import_movie_to_container(
                                conn,
                                container_id=spec_container_id,
                                container_type=spec["containerType"],
                                movie_id=movie_id,
                                sort_order=index,
                            ):
                                local_container_links += 1
                written_by_this_run.add(movie_id)
                for reason, note in (
                    ("same_id_as_earlier_row", row_notes.get("sameRecordAsEarlierRow")),
                    ("shared_barcode", row_notes.get("barcodeLeftOut")),
                    ("id_title_differs", row_notes.get("idMatchTitleDiffers")),
                    ("id_other_film", row_notes.get("idHeldByOtherFilm")),
                    ("edition_shortened", row_notes.get("editionShortened")),
                ):
                    if note:
                        row_report.append(
                            {
                                "reason": reason,
                                "row": item.get("sourceRow") or index,
                                "title": clean_text(item.get("title")),
                                "id": str(movie_id),
                                **({"otherTitle": note} if reason.startswith("id_") else {}),
                            }
                        )
                imported += 1
                created += 1 if was_created else 0
                updated += 0 if was_created else 1
                if was_created:
                    created_movie_ids.append(str(movie_id))
                imported_movie_ids.append(str(movie_id))
                container_links += local_container_links
                container_cache.update(local_container_cache)
                container_titles.update(local_container_titles)
                container_created.update(local_container_created)
                imported_movies.append(
                    {
                        "index": index,
                        "id": str(movie_id),
                        "title": clean_text(item.get("title")),
                        "year": clean_text(item.get("year")),
                        "barcode": clean_text(item.get("barcode")),
                        "action": "created" if was_created else "updated",
                        "reviewAction": clean_text(item.get("importReviewAction")),
                    }
                )
            except ImportForeignRecord:
                skipped_other_owner.append({"index": index, "title": clean_text(item.get("title"))})
            except Exception as exc:
                errors.append({"index": index, "title": item.get("title"), "error": str(exc)})
            finally:
                for container_id in list(container_cache.values()):
                    if str(container_id) in resumed_containers:
                        container_created.add(container_id)
                # Only this row's films: looking at every earlier row again made
                # an import slower with the square of its length.
                created_movie_id_set.update(created_movie_ids[row_first_created:])
                for movie_id in imported_movie_ids[row_first_movie:]:
                    if movie_id in resumed_movies and movie_id not in created_movie_id_set:
                        created_movie_ids.append(movie_id)
                        created_movie_id_set.add(movie_id)
                status = getattr(getattr(conn, "info", None), "transaction_status", None)
                if getattr(status, "name", "") == "INERROR":
                    conn.rollback()
                new_movies = [
                    movie_id
                    for movie_id in dict.fromkeys(created_movie_ids[row_first_created:])
                    if movie_id not in checkpointed_movies
                ]
                new_containers = container_created - checkpointed_containers
                save_import_checkpoint(conn, job_id, new_movies, new_containers)
                checkpointed_movies.update(new_movies)
                checkpointed_containers.update(new_containers)
                conn.commit()
        wishlist_counts = next_import_copy_data.import_wishlist_items(
            conn, result.get("wishlistItems"), user_id=copy_data_user_id, plugin_id=plugin_id
        )
        conn.commit()
        metadata_job_ids = queue_import_metadata_refresh_jobs(
            conn,
            imported_movie_ids,
            actor=actor,
            plugin_id=plugin_id,
            source_kind=source_kind,
        )
        # Asked after every row is in, so a set that another row or an
        # earlier import already filled is not reported as empty.
        empty_box_sets = import_box_sets_without_films(conn, memberless_box_sets)

    review = result.get("review") if isinstance(result.get("review"), dict) else {}
    warnings = result.get("warnings") if isinstance(result.get("warnings"), list) else []
    if box_set_detection_errors:
        warnings = [
            *warnings,
            {
                "code": "box_set_detection_lookup_failed",
                "message": "Some import rows could not be checked for box-set metadata and were imported with the regular movie flow.",
                "items": box_set_detection_errors[:20],
            },
        ]
    if skipped_other_owner:
        warnings = [
            *warnings,
            {
                "code": "import_other_owner_skipped",
                "message": f"{len(skipped_other_owner)} title(s) already belong to another user and were left unchanged.",
                "items": skipped_other_owner[:20],
            },
        ]
    row_report_counts: dict[str, int] = {}
    for entry in row_report:
        reason = clean_text(entry.get("reason")) or "other"
        row_report_counts[reason] = row_report_counts.get(reason, 0) + 1
    # The plugin's counts are complete where its list is capped.
    plugin_counts = result.get("counts") if isinstance(result.get("counts"), dict) else {}
    for reason, key in (
        ("duplicate", "duplicateRows"),
        ("no_title", "rowsWithoutTitle"),
        ("wishlist", "wishlist"),
        ("not_in_collection", "notInCollection"),
    ):
        if plugin_counts.get(key):
            row_report_counts[reason] = max(row_report_counts.get(reason, 0), int(plugin_counts.get(key) or 0))
    left_out = sum(row_report_counts.get(reason, 0) for reason in IMPORT_ROW_REPORT_NOT_IMPORTED)
    if left_out:
        warnings = [
            *warnings,
            {
                "code": "import_rows_left_out",
                "message": (
                    f"{left_out} row(s) of the file did not become a title of their own: "
                    + ", ".join(
                        f"{row_report_counts[reason]} {label}"
                        for reason, label in IMPORT_ROW_REPORT_NOT_IMPORTED.items()
                        if row_report_counts.get(reason)
                    )
                    + ". The report lists each row."
                ),
                "items": [entry for entry in row_report if entry.get("reason") in IMPORT_ROW_REPORT_NOT_IMPORTED][:20],
            },
        ]
    if row_report_counts.get("shared_barcode"):
        warnings = [
            *warnings,
            {
                "code": "import_shared_barcode",
                "message": (
                    f"{row_report_counts['shared_barcode']} title(s) share a barcode with another row of the file "
                    "and were imported without it; a barcode can only belong to one title."
                ),
                "items": [entry for entry in row_report if entry.get("reason") == "shared_barcode"][:20],
            },
        ]
    id_checks = row_report_counts.get("id_title_differs", 0) + row_report_counts.get("id_other_film", 0)
    if id_checks:
        warnings = [
            *warnings,
            {
                "code": "import_id_match_check",
                "message": (
                    f"{id_checks} row(s) carry the id of a title an earlier import made, under another title. "
                    f"{row_report_counts.get('id_title_differs', 0)} were taken as that title renamed, "
                    f"{row_report_counts.get('id_other_film', 0)} as another title. The report lists each row."
                ),
                "items": [
                    entry for entry in row_report if entry.get("reason") in ("id_title_differs", "id_other_film")
                ][:20],
            },
        ]
    if row_report_counts.get("edition_shortened"):
        warnings = [
            *warnings,
            {
                "code": "import_edition_shortened",
                "message": (
                    f"{row_report_counts['edition_shortened']} title(s) had an edition longer than "
                    f"{EDITION_MAX_LENGTH} characters; it was shortened."
                ),
                "items": [entry for entry in row_report if entry.get("reason") == "edition_shortened"][:20],
            },
        ]
    rows_not_imported = max(total_items - IMPORT_ROW_LIMIT, 0)
    if rows_not_imported:
        warnings = [
            *warnings,
            {
                "code": "import_row_limit",
                "message": (
                    f"Only the first {IMPORT_ROW_LIMIT} of {total_items} rows were imported. "
                    f"{rows_not_imported} rows were not imported; split the file and import the rest."
                ),
            },
        ]
    summary = {
        "sourceKind": result.get("sourceKind"),
        "sourcePath": result.get("sourcePath"),
        "items": total_items,
        "rowsNotImported": rows_not_imported,
        # Every row that did not become a title of its own or lost a value,
        # by reason and by row, so nothing an import leaves out is silent.
        "rowReportCounts": row_report_counts,
        "rowReport": row_report[:IMPORT_ROW_REPORT_LIMIT],
        "skippedOtherOwner": len(skipped_other_owner),
        "imported": imported,
        "created": created,
        "updated": updated,
        "linkedToCollection": linked,
        "linkedToContainers": container_links,
        "boxSetsImported": box_sets_imported,
        "boxSetsCreated": box_sets_created,
        "emptyBoxSetsCreated": empty_box_sets_created,
        "emptyBoxSetCount": len(empty_box_sets),
        "emptyBoxSets": empty_box_sets[:100],
        "boxSetsUpdated": box_sets_updated,
        "containersCreated": len(container_created),
        "containersTouched": len(container_cache),
        "collectionId": None,
        "collectionCreated": False,
        "metadataRefreshQueued": len(metadata_job_ids),
        "metadataJobIds": metadata_job_ids[:200],
        "boxSetsDetected": len(detected_box_sets),
        "detectedBoxSets": detected_box_sets[:50],
        "rollbackMovieIds": created_movie_ids,
        # Reported even when zero, because a mapped column that filled nothing
        # and a column nobody mapped look identical from the outside otherwise.
        "customFieldValuesFilled": custom_values_filled,
        # What the file said about the owner's copies, by kind, and the wishes
        # it held. Zero is reported too: silence would read as "not looked at".
        "copyData": {
            name: int(copy_data_counts.get(name) or 0)
            for name in ("purchase", "notes", "technical", "tags", "watched", "rating", "credits", "failed")
        },
        "wishlist": wishlist_counts,
        "customFieldsCreated": int(custom_field_counts.get("created") or 0),
        "customFieldsMatched": int(custom_field_counts.get("matched") or 0),
        "customFieldsNotAllowed": int(custom_field_counts.get("notAllowed") or 0),
        "customFieldValuesSkipped": [
            {"reason": reason, "rows": count}
            for reason, count in sorted(custom_value_skips.items(), key=lambda pair: -pair[1])
        ][:20],
        "movies": imported_movies[:200],
        "review": review,
        "warnings": warnings,
        "containers": [
            {
                "containerType": key[0],
                "title": container_titles.get(key, key[1]),
                "id": str(value),
                "created": value in container_created,
            }
            for key, value in container_cache.items()
        ][:50],
        "errors": errors[:20],
    }
    if total_items and imported == 0 and errors:
        first_error = errors[0]
        summary["failed"] = True
        summary["error"] = (
            f"Import source returned {total_items} item(s), but none could be written. "
            f"First error at row {first_error.get('index')}: {first_error.get('error')}"
        )
    elif total_items and imported == 0:
        skipped = review.get("skipped") if isinstance(review.get("skipped"), list) else []
        summary["warnings"] = [
            *warnings,
            {
                "code": "import_no_items_written",
                "message": "Import source returned items, but no rows were written. Check review decisions and skipped rows.",
                "reviewSkipped": len(skipped),
            },
        ]
    return summary


def match_digital_movie(
    conn,
    *,
    tmdb_id: str = "",
    imdb_id: str = "",
    title: str = "",
    year: str = "",
    viewer: dict[str, Any] | None = None,
):
    """Find the film for an external title.

    The library sync matches the whole library. A personal list belongs to one
    user, so it passes that user as `viewer` and matches their library view.
    """
    view_sql, view_params = "m.deleted_at IS NULL", []
    if viewer is not None:
        try:  # pragma: no cover - package import for tests and local tooling
            from .next_app import visible_movie_where_sql
        except ImportError:  # pragma: no cover - supports direct module execution
            from next_app import visible_movie_where_sql
        view_sql, view_params = visible_movie_where_sql(conn, viewer, "m")
    with conn.cursor() as cur:
        for provider, identifier in (("tmdb", tmdb_id), ("imdb", imdb_id)):
            if not identifier:
                continue
            cur.execute(
                f"""
                SELECT mi.movie_id
                FROM movie_identifiers mi
                JOIN movies m ON m.id=mi.movie_id
                WHERE mi.provider_id=%s
                  AND mi.identifier_type='movie_id'
                  AND mi.identifier=%s
                  AND m.media_type='MOVIE' AND {view_sql}
                LIMIT 1
                """,
                (provider, str(identifier), *view_params),
            )
            row = cur.fetchone()
            if row:
                return row["movie_id"]
        if title and year:
            cur.execute(
                f"""
                SELECT m.id
                FROM movies m
                WHERE lower(m.title)=lower(%s)
                  AND m.year=%s
                  AND m.media_type='MOVIE' AND {view_sql}
                ORDER BY m.updated_at DESC
                LIMIT 1
                """,
                (title, str(year), *view_params),
            )
            row = cur.fetchone()
            if row:
                return row["id"]
    return None


def parsed_plugin_datetime(value: Any) -> str | None:
    text = clean_text(value)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except ValueError:
        return clean_text(value)


def personal_list_items(result: dict[str, Any], key: str) -> list[dict[str, Any]]:
    lists = result.get("personalLists") or result.get("personal_lists") or {}
    if not isinstance(lists, dict):
        lists = {}
    values = lists.get(key) or result.get(key) or []
    return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []


def personal_list_viewer(conn, user_id: str) -> dict[str, Any]:
    """The queued user with their current role and permissions.

    The job payload only names the user, which is not enough to tell what they
    may see.
    """
    try:  # pragma: no cover - package import for tests and local tooling
        from .next_app import next_user_permission_keys, next_user_primary_role
    except ImportError:  # pragma: no cover - supports direct module execution
        from next_app import next_user_permission_keys, next_user_primary_role
    return {
        "id": user_id,
        "role": next_user_primary_role(conn, user_id),
        "permissions": sorted(next_user_permission_keys(conn, user_id)),
    }


def personal_list_match_movie(conn, item: dict[str, Any], *, viewer: dict[str, Any]):
    return match_digital_movie(
        conn,
        viewer=viewer,
        tmdb_id=clean_text(item.get("tmdbId") or item.get("tmdb_id")),
        imdb_id=clean_text(item.get("imdbId") or item.get("imdb_id")),
        title=clean_text(item.get("title")),
        year=clean_text(item.get("year")),
    )


def personal_list_movie_snapshot(conn, movie_id: UUID | str | None, item: dict[str, Any] | None = None, *, plugin_id: str = "") -> dict[str, Any]:
    item = item or {}
    snapshot: dict[str, Any] = {
        "source": plugin_id,
        "title": item.get("title"),
        "movie_title": item.get("title"),
        "year": item.get("year"),
        "movie_year": item.get("year"),
        "format": item.get("format") or item.get("mediaFormat") or item.get("media_format"),
        "movie_format": item.get("format") or item.get("mediaFormat") or item.get("media_format"),
        "poster_url": item.get("posterUrl") or item.get("poster_url") or item.get("poster"),
        "poster": item.get("posterUrl") or item.get("poster_url") or item.get("poster"),
        "watchedAt": item.get("watchedAt") or item.get("lastWatchedAt"),
        "addedAt": item.get("addedAt") or item.get("listedAt"),
        "plays": item.get("plays"),
        "traktId": item.get("traktId") or item.get("trakt_id"),
        "tmdbId": item.get("tmdbId") or item.get("tmdb_id"),
        "imdbId": item.get("imdbId") or item.get("imdb_id"),
        "sourceUrl": item.get("sourceUrl") or item.get("source_url"),
        "metadata": item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
    }
    if movie_id and table_exists(conn, "movies"):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    public_id,
                    barcode,
                    title,
                    sort_title,
                    original_title,
                    year,
                    format,
                    edition,
                    edition_type,
                    metadata
                FROM movies
                WHERE id=%s
                LIMIT 1
                """,
                (movie_id,),
            )
            movie = cur.fetchone() or {}
        metadata = movie.get("metadata") if isinstance(movie.get("metadata"), dict) else {}
        poster_url = (
            metadata.get("poster_url")
            or metadata.get("posterUrl")
            or metadata.get("poster")
            or snapshot.get("poster_url")
        )
        backdrop_url = metadata.get("backdrop_url") or metadata.get("backdropUrl") or metadata.get("backdrop")
        snapshot.update(
            {
                "movie_id": str(movie.get("id") or movie_id),
                "public_id": movie.get("public_id"),
                "barcode": movie.get("barcode"),
                "title": movie.get("title") or snapshot.get("title"),
                "movie_title": movie.get("title") or snapshot.get("movie_title"),
                "sort_title": movie.get("sort_title"),
                "original_title": movie.get("original_title"),
                "year": movie.get("year") or snapshot.get("year"),
                "movie_year": movie.get("year") or snapshot.get("movie_year"),
                "format": movie.get("format") or snapshot.get("format"),
                "movie_format": movie.get("format") or snapshot.get("movie_format"),
                "edition": movie.get("edition"),
                "edition_type": movie.get("edition_type"),
                "poster_url": poster_url,
                "poster": poster_url,
                "backdrop_url": backdrop_url,
            }
        )
        if table_exists(conn, "movie_identifiers"):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT provider_id, identifier_type, identifier
                    FROM movie_identifiers
                    WHERE movie_id=%s
                    """,
                    (movie_id,),
                )
                snapshot["identifiers"] = cur.fetchall()
        if table_exists(conn, "digital_media_items") and table_exists(conn, "digital_media_sources"):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT dms.plugin_id, dms.name AS source_name, dms.source_type
                    FROM digital_media_disc_links links
                    JOIN digital_media_items dmi ON dmi.id=links.item_id
                    JOIN digital_media_sources dms ON dms.id=dmi.source_id
                    WHERE links.movie_id=%s
                    GROUP BY dms.plugin_id, dms.name, dms.source_type
                    ORDER BY dms.name
                    """,
                    (movie_id,),
                )
                snapshot["digital_sources"] = cur.fetchall()
    return json_ready({key: value for key, value in snapshot.items() if value not in (None, "", [], {})})


def personal_list_watch_recorded(
    conn, user_id: str, movie_id: Any, watched_at: str, item: dict[str, Any]
) -> bool:
    """Whether this viewing is already in the user's history.

    The same viewing can be stored against another copy of the film than the
    one matched now, so the user's own stored snapshot counts as well.
    """
    title = clean_text(item.get("title"))
    year = clean_text(item.get("year"))
    same_film = ["movie_id=%s"]
    params: list[Any] = [movie_id]
    if title and year:
        same_film.append("(lower(snapshot->>'title')=lower(%s) AND snapshot->>'year'=%s)")
        params.extend((title, year))
    for provider in ("tmdb", "imdb"):
        identifier = clean_text(item.get(f"{provider}Id") or item.get(f"{provider}_id"))
        if not identifier:
            continue
        stored = {"provider_id": provider, "identifier_type": "movie_id", "identifier": identifier}
        same_film.append(f"snapshot->>'{provider}Id'=%s OR snapshot->'identifiers' @> %s")
        params.extend((identifier, Jsonb([stored])))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT 1
            FROM watch_history
            WHERE user_id=%s
              AND episode_id IS NULL
              AND watched_at BETWEEN (%s::timestamptz - interval '2 minutes')
                               AND (%s::timestamptz + interval '2 minutes')
              AND ({' OR '.join(same_film)})
            LIMIT 1
            """,
            (user_id, watched_at, watched_at, *params),
        )
        return cur.fetchone() is not None


def persist_personal_list_sync(
    plugin_id: str,
    result: dict[str, Any],
    queued_actor: dict[str, Any] | None,
) -> dict[str, Any]:
    actor_id = clean_text((queued_actor or {}).get("id"))
    if not actor_id:
        return {"skipped": True, "reason": "personal list sync requires a queued user"}
    watchlist = personal_list_items(result, "watchlist")
    watched = personal_list_items(result, "watched")
    summary = {
        "pluginId": plugin_id,
        "watchlist": {"items": len(watchlist), "matched": 0, "upserted": 0, "unmatched": []},
        "watched": {"items": len(watched), "matched": 0, "created": 0, "existing": 0, "unmatched": []},
    }
    with connect() as conn:
        if not table_exists(conn, "watchlist_items") or not table_exists(conn, "watch_history"):
            return {"skipped": True, "reason": "personal list tables are not initialized"}
        viewer = personal_list_viewer(conn, actor_id)

        with conn.transaction():
            with conn.cursor() as cur:
                for item in watchlist:
                    movie_id = personal_list_match_movie(conn, item, viewer=viewer)
                    if not movie_id:
                        summary["watchlist"]["unmatched"].append(
                            {
                                "title": clean_text(item.get("title")),
                                "year": clean_text(item.get("year")),
                                "tmdbId": clean_text(item.get("tmdbId") or item.get("tmdb_id")),
                                "imdbId": clean_text(item.get("imdbId") or item.get("imdb_id")),
                            }
                        )
                        continue
                    summary["watchlist"]["matched"] += 1
                    added_at = parsed_plugin_datetime(item.get("addedAt") or item.get("listedAt")) or datetime.utcnow().isoformat()
                    snapshot = personal_list_movie_snapshot(conn, movie_id, item, plugin_id=plugin_id)
                    cur.execute(
                        """
                        SELECT id
                        FROM watchlist_items
                        WHERE user_id=%s AND movie_id=%s
                        LIMIT 1
                        """,
                        (actor_id, movie_id),
                    )
                    existing = cur.fetchone()
                    if existing:
                        cur.execute(
                            """
                            UPDATE watchlist_items
                            SET added_at=%s, snapshot=%s
                            WHERE id=%s
                            """,
                            (added_at, Jsonb(snapshot), existing.get("id")),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO watchlist_items (user_id, movie_id, added_at, snapshot)
                            VALUES (%s, %s, %s, %s)
                            """,
                            (actor_id, movie_id, added_at, Jsonb(snapshot)),
                        )
                    summary["watchlist"]["upserted"] += 1

                for item in watched:
                    movie_id = personal_list_match_movie(conn, item, viewer=viewer)
                    watched_at = parsed_plugin_datetime(item.get("watchedAt") or item.get("lastWatchedAt"))
                    if not movie_id or not watched_at:
                        summary["watched"]["unmatched"].append(
                            {
                                "title": clean_text(item.get("title")),
                                "year": clean_text(item.get("year")),
                                "tmdbId": clean_text(item.get("tmdbId") or item.get("tmdb_id")),
                                "imdbId": clean_text(item.get("imdbId") or item.get("imdb_id")),
                                "reason": "not_matched" if not movie_id else "missing_watched_at",
                            }
                        )
                        continue
                    summary["watched"]["matched"] += 1
                    if personal_list_watch_recorded(conn, actor_id, movie_id, watched_at, item):
                        summary["watched"]["existing"] += 1
                        continue
                    snapshot = personal_list_movie_snapshot(conn, movie_id, item, plugin_id=plugin_id)
                    cur.execute(
                        """
                        INSERT INTO watch_history (user_id, movie_id, watched_at, snapshot)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (
                            actor_id,
                            movie_id,
                            watched_at,
                            Jsonb(snapshot),
                        ),
                    )
                    summary["watched"]["created"] += 1
    return summary


def _digital_episode_number(value: Any) -> int | None:
    # Plex sends XML attributes, Jellyfin JSON numbers. Never turn a missing
    # season into zero: zero is the actual season for specials.
    text = str(value)
    if re.fullmatch(r"[0-9]{1,10}", text) and int(text) <= 2147483647:
        return int(text)
    return None


def _digital_season_ids(plugin_id: str, shows: dict[str, UUID], episodes: list[dict[str, Any]]) -> set[str]:
    # A server ID cannot be both an episode and a season, or name two different
    # seasons. Check the entire source before streaming the first row to COPY.
    parents: dict[str, tuple[str, int]] = {}
    excluded = set(shows)
    for episode in episodes:
        if not isinstance(episode, dict):
            raise ValueError("Invalid digital episode.")
        excluded.add(clean_text(episode.get("externalId")) or "")
        parent = episode.get("seasonExternalId")
        if not isinstance(parent, str) or not parent.strip():
            continue
        parent = parent.strip()
        if plugin_id == "plex" and not re.fullmatch(r"[1-9][0-9]*", parent):
            continue
        show = clean_text(episode.get("seriesExternalId"))
        number = _digital_episode_number(episode.get("seasonNumber"))
        if not show or show not in shows or number is None:
            continue
        if parents.setdefault(parent, (show, number)) != (show, number):
            excluded.add(parent)
    return parents.keys() - excluded


def _persist_digital_episodes(cur, plugin_id: str, shows: dict[str, UUID], episodes: list[dict[str, Any]]) -> None:
    season_ids = _digital_season_ids(plugin_id, shows, episodes)
    with cur.copy(
        "COPY digital_media_episodes (show_item_id, external_id, season_number, "
        "episode_number, episode_number_end, playback_url, season_external_id) FROM STDIN"
    ) as copy:
        for episode in episodes:
            show_id = shows.get(clean_text(episode.get("seriesExternalId")) or "")
            external_id = clean_text(episode.get("externalId"))
            url = clean_text(episode.get("playbackUrl"))
            if not show_id or not external_id or external_id in shows or not url:
                continue
            season = _digital_episode_number(episode.get("seasonNumber"))
            first = _digital_episode_number(episode.get("episodeNumber"))
            end = episode.get("episodeNumberEnd")
            last = first if end is None else _digital_episode_number(end)
            if season is None or first is None or last is None or last < first:
                continue
            raw_parent = episode.get("seasonExternalId")
            parent = raw_parent.strip() if isinstance(raw_parent, str) else None
            copy.write_row((show_id, external_id, season, first, last, url, parent if parent in season_ids else None))


def persist_digital_sync(plugin_id: str, result: dict[str, Any]) -> dict[str, Any]:
    strict = plugin_id in ("jellyfin", "plex")
    if strict and (result.get("status") != "completed" or not isinstance(result.get("items"), list)):
        raise RuntimeError(f"{plugin_id} library sync did not complete; keeping the previous library.")
    source = result.get("source") or {}
    items = result.get("items") or []
    if not isinstance(items, list):
        items = []
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.digital_media_sources') AS table_name")
            ready = cur.fetchone()
        if not ready or not ready.get("table_name"):
            return {"skipped": True, "reason": "digital media tables are not initialized"}

        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO digital_media_sources (
                        plugin_id,
                        name,
                        source_type,
                        base_url,
                        machine_id,
                        enabled,
                        last_synced_at,
                        item_count,
                        last_status,
                        last_error,
                        metadata,
                        updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, true, now(), %s, %s, NULL, %s, now())
                    ON CONFLICT (plugin_id) DO UPDATE SET
                        name=EXCLUDED.name,
                        source_type=EXCLUDED.source_type,
                        base_url=EXCLUDED.base_url,
                        machine_id=EXCLUDED.machine_id,
                        enabled=true,
                        last_synced_at=now(),
                        item_count=EXCLUDED.item_count,
                        last_status=EXCLUDED.last_status,
                        last_error=NULL,
                        metadata=EXCLUDED.metadata,
                        updated_at=now()
                    RETURNING id
                    """,
                    (
                        plugin_id,
                        str(source.get("name") or plugin_id),
                        str(source.get("type") or result.get("connector") or plugin_id),
                        source.get("baseUrl"),
                        source.get("machineId"),
                        len(items),
                        str(result.get("status") or "completed"),
                        Jsonb(json_ready({"libraries": result.get("libraries") or []})),
                    ),
                )
                source_id = cur.fetchone()["id"]
                cur.execute("DELETE FROM digital_media_items WHERE source_id=%s", (source_id,))

                shows = {}
                for item in items:
                    if not isinstance(item, dict):
                        if strict:
                            raise ValueError(f"Invalid {plugin_id} library item.")
                        continue
                    external_id = clean_text(item.get("externalId") or item.get("external_id"))
                    title = clean_text(item.get("title"))
                    if not external_id or not title:
                        if strict:
                            raise ValueError(f"{plugin_id} library item lacks an ID or title.")
                        continue
                    media_type = clean_text(item.get("mediaType") or item.get("media_type"))
                    if not media_type and strict:
                        raise ValueError(f"{plugin_id} library item lacks a media type.")
                    media_type = (media_type or "movie").lower()
                    if media_type not in ("movie", "show"):
                        raise ValueError(f"Unsupported digital media type: {media_type}")
                    imdb_id = clean_text(item.get("imdbId") or item.get("imdb_id"))
                    year = clean_text(item.get("year"))
                    movie_id = tmdb_id = tmdb_tv_id = None
                    if media_type == "show":
                        tmdb_tv_id = normalize_series_identifier(
                            SERIES_IDENTIFIER_TYPE, item.get("tmdbTvId") or item.get("tmdb_tv_id")
                        )
                        if tmdb_tv_id and not re.fullmatch(r"[1-9][0-9]*", tmdb_tv_id):
                            tmdb_tv_id = None
                    else:
                        tmdb_id = clean_text(item.get("tmdbId") or item.get("tmdb_id"))
                        movie_id = match_digital_movie(
                            conn, tmdb_id=tmdb_id, imdb_id=imdb_id, title=title, year=year
                        )
                    cur.execute(
                        """
                        INSERT INTO digital_media_items (
                            source_id,
                            external_id,
                            media_type,
                            title,
                            year,
                            tmdb_id,
                            tmdb_tv_id,
                            imdb_id,
                            playback_url,
                            matched_movie_id,
                            metadata,
                            synced_at,
                            updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
                        ON CONFLICT (source_id, external_id) DO UPDATE SET
                            media_type=EXCLUDED.media_type,
                            title=EXCLUDED.title,
                            year=EXCLUDED.year,
                            tmdb_id=EXCLUDED.tmdb_id,
                            tmdb_tv_id=EXCLUDED.tmdb_tv_id,
                            imdb_id=EXCLUDED.imdb_id,
                            playback_url=EXCLUDED.playback_url,
                            matched_movie_id=EXCLUDED.matched_movie_id,
                            metadata=EXCLUDED.metadata,
                            synced_at=now(),
                            updated_at=now()
                        RETURNING id
                        """,
                        (
                            source_id,
                            external_id,
                            media_type,
                            title,
                            year or None,
                            tmdb_id or None,
                            tmdb_tv_id,
                            imdb_id or None,
                            clean_text(item.get("playbackUrl") or item.get("playback_url")) or None,
                            movie_id,
                            Jsonb(json_ready(item.get("metadata") or {})),
                        ),
                    )
                    if media_type == "show":
                        shows[external_id] = cur.fetchone()["id"]
                if strict and shows:
                    episodes = result.get("episodes")
                    if not isinstance(episodes, list):
                        raise ValueError(f"{plugin_id} library lacks an episode snapshot.")
                    if episodes:
                        _persist_digital_episodes(cur, plugin_id, shows, episodes)
                cur.execute(
                    """
                    SELECT count(*) AS matched
                    FROM digital_media_items d
                    JOIN digital_media_matches dm ON dm.item_id=d.id
                    WHERE d.source_id=%s
                    """,
                    (source_id,),
                )
                matched = cur.fetchone()["matched"]
    return {"sourceId": source_id, "items": len(items), "matched": matched}


def process_sqlite_import(payload: dict[str, Any], worker_id: str) -> dict[str, Any]:
    sqlite_db = Path(str(payload.get("sqliteDb") or "/data/discvault.db")).expanduser()
    data_dir = Path(str(payload.get("dataDir") or sqlite_db.parent or "/data")).expanduser()
    if not sqlite_db.exists() or not sqlite_db.is_file():
        raise RuntimeError(f"Legacy SQLite database not found: {sqlite_db}")
    if not data_dir.exists() or not data_dir.is_dir():
        raise RuntimeError(f"Legacy data directory not found: {data_dir}")
    include_security = bool_value(payload.get("includeSecurity"), default=True)
    include_personal = bool_value(payload.get("includePersonal"), default=False)
    if include_personal and not include_security:
        raise RuntimeError("includePersonal requires includeSecurity")
    import_media_references = bool_value(payload.get("importMediaReferences"), default=True)
    expected_hash = clean_text(payload.get("sourceDatabaseHash"))

    importer = NextImporter(
        sqlite_db,
        data_dir,
        include_security=include_security,
        include_personal=include_personal,
        import_media=import_media_references,
        owner_username=clean_text(payload.get("ownerUsername")),
    )
    try:
        dry_run = importer.dry_run()
        actual_hash = clean_text(dry_run.get("source_database_sha256"))
        if expected_hash and actual_hash and expected_hash != actual_hash:
            raise RuntimeError("Legacy SQLite database changed after readiness check; restart migration readiness.")
        summary = importer.run()
    except NextImportError as exc:
        raise RuntimeError(str(exc)) from exc
    finally:
        importer.sqlite.close()

    return {
        "workerId": worker_id,
        "handled": True,
        "jobType": "migration.import_sqlite",
        "phase": "completed",
        "mediaMigrationMode": "reference_existing_files",
        "source": {
            "sqliteDb": str(sqlite_db),
            "dataDir": str(data_dir),
            "sourceDatabaseHash": expected_hash,
        },
        "options": {
            "includeSecurity": include_security,
            "includePersonal": include_personal,
            "importMediaReferences": import_media_references,
        },
        "dryRun": dry_run,
        "summary": summary,
    }


def run_once(worker_id: str, *, quiet_idle: bool = False) -> int:
    with connect() as conn:
        if not background_jobs_ready(conn):
            print(
                json.dumps(
                    {
                        "status": "waiting",
                        "reason": "database schema is not initialized",
                        "missing": "background_jobs",
                    }
                )
            )
            return 2
        pending = pending_migrations(conn)
        if pending:
            print(
                json.dumps(
                    {
                        "status": "waiting",
                        "reason": "database migrations are not complete",
                        "pending": pending,
                    }
                )
            )
            return 2
        recover_orphaned_jobs(conn)
        job = claim_job(conn, worker_id)
        if not job:
            if not quiet_idle:
                print("No pending jobs.")
            return 0
        try:
            result = process_job(job, worker_id)
            complete_job(conn, job["id"], result)
            print(
                json.dumps(
                    {
                        "status": "completed",
                        "jobId": str(job["id"]),
                        "result": json_ready(result),
                    }
                )
            )
            return 0
        except JobRetry as retry:
            # Not a failure yet: the handler knows this attempt can be repeated
            # and said when. Recorded as such so the queue does not look idle
            # while work is deliberately waiting.
            reschedule_job(
                conn,
                job["id"],
                delay_seconds=retry.delay_seconds,
                error=retry.reason,
                result={**retry.result, "workerId": worker_id},
            )
            print(
                json.dumps(
                    {
                        "status": "rescheduled",
                        "jobId": str(job["id"]),
                        "retryInSeconds": retry.delay_seconds,
                        "reason": retry.reason,
                    }
                )
            )
            return 0
        except Exception as exc:
            failure_result = getattr(exc, "result", None)
            try:
                fail_job(conn, job["id"], str(exc), failure_result if isinstance(failure_result, dict) else {"workerId": worker_id})
            except Exception as fail_exc:
                # If the job failed *because* the database connection died (e.g. a
                # Postgres restart), this `conn` is almost certainly dead too -- don't
                # let a failed "record the failure" step become a second, unhandled
                # exception that crashes the whole worker process (see work_loop()).
                print(
                    json.dumps(
                        {
                            "status": "failed",
                            "jobId": str(job["id"]),
                            "error": str(exc),
                            "failJobError": str(fail_exc),
                        }
                    )
                )
                return 1
            print(json.dumps({"status": "failed", "jobId": str(job["id"]), "error": str(exc)}))
            return 1


def _maybe_enqueue_price_sweep(worker_id: str) -> None:
    """Auto-enqueue a price-alert sweep job if none is pending/running.

    The interval is controlled by the ``DISCVAULT_PRICE_SWEEP_INTERVAL_HOURS``
    environment variable (default: 6 hours).
    """
    try:
        interval_hours = float(os.environ.get("DISCVAULT_PRICE_SWEEP_INTERVAL_HOURS", "6"))
    except ValueError:
        interval_hours = 6.0
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM background_jobs
                    WHERE job_type = %s
                      AND status IN ('pending', 'running')
                    LIMIT 1
                    """,
                    (PRICE_ALERT_JOB_TYPE,),
                )
                if cur.fetchone():
                    return
                cur.execute(
                    """
                    SELECT 1 FROM background_jobs
                    WHERE job_type = %s
                      AND created_at >= now() - (%s * interval '1 hour')
                    LIMIT 1
                    """,
                    (PRICE_ALERT_JOB_TYPE, interval_hours),
                )
                if cur.fetchone():
                    return
                cur.execute(
                    """
                    INSERT INTO background_jobs (job_type, payload)
                    VALUES (%s, %s)
                    """,
                    (PRICE_ALERT_JOB_TYPE, Jsonb(json_ready({"source": "scheduler", "workerId": worker_id}))),
                )
    except Exception:  # noqa: BLE001 - never crash the poll loop
        pass


def _maybe_enqueue_artwork_trash_purge(worker_id: str) -> None:
    """Queue the artwork-trash purge at most once per interval.

    It ran on every `GET /api/next/health` before -- every ten seconds, per
    container, from a liveness probe. Retention is measured in days, so hourly
    is as timely as this needs to be, and it costs one job row instead of 8,640.
    """

    interval_hours = purge_interval_hours()
    try:
        with connect() as conn:
            if not table_exists(conn, "background_jobs"):
                return
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM background_jobs
                    WHERE job_type = %s
                      AND status IN ('pending', 'running')
                    LIMIT 1
                    """,
                    (ARTWORK_TRASH_PURGE_JOB_TYPE,),
                )
                if cur.fetchone():
                    return
                cur.execute(
                    """
                    SELECT 1 FROM background_jobs
                    WHERE job_type = %s
                      AND created_at >= now() - (%s * interval '1 hour')
                    LIMIT 1
                    """,
                    (ARTWORK_TRASH_PURGE_JOB_TYPE, interval_hours),
                )
                if cur.fetchone():
                    return
                cur.execute(
                    """
                    INSERT INTO background_jobs (job_type, payload)
                    VALUES (%s, %s)
                    """,
                    (
                        ARTWORK_TRASH_PURGE_JOB_TYPE,
                        Jsonb(json_ready({"source": "scheduler", "workerId": worker_id})),
                    ),
                )
    except Exception:  # noqa: BLE001 - never crash the poll loop
        pass


def _maybe_enqueue_movievault_v2_sync(worker_id: str) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    to_regclass('public.plugins') AS plugins,
                    to_regclass('public.plugin_settings') AS plugin_settings,
                    to_regclass('public.background_jobs') AS background_jobs,
                    to_regclass('public.movievault_v2_sync_state') AS sync_state
                """
            )
            tables = cur.fetchone()
            if not tables or not all(tables.values()):
                return
            cur.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                (MOVIEVAULT_V2_SCHEDULER_LOCK_KEY,),
            )
            lock_row = cur.fetchone()
            if not bool(lock_row and lock_row.get("acquired")):
                return
            cur.execute(
                """
                SELECT ps.settings, state.last_success_at, state.last_attempt_at
                FROM plugins AS plugin
                LEFT JOIN plugin_settings AS ps ON ps.plugin_id = plugin.id
                LEFT JOIN movievault_v2_sync_state AS state
                    ON state.plugin_id = plugin.id
                WHERE plugin.id = %s
                  AND plugin.installed = true
                  AND plugin.enabled = true
                """,
                (MOVIEVAULT_V2_PLUGIN_ID,),
            )
            row = cur.fetchone()
            if not row:
                return
            # Readiness is decided by the plugin being installed and enabled,
            # nothing more. The origin is enforced by enforced_origin() and is
            # stripped from the settings schema, so it is absent from
            # plugin_settings on every install and says nothing about whether a
            # sync can run; a plugin that has never had its config saved has no
            # plugin_settings row at all, which is why the join is a LEFT JOIN.
            settings = row.get("settings")
            if not isinstance(settings, dict):
                settings = {}
            interval_hours = _movievault_v2_sync_interval(settings)
            attempts = [
                value
                for value in (row.get("last_success_at"), row.get("last_attempt_at"))
                if isinstance(value, datetime)
            ]
            if attempts:
                latest_attempt = max(attempts)
                age_seconds = (
                    datetime.now(timezone.utc) - latest_attempt.astimezone(timezone.utc)
                ).total_seconds()
                if age_seconds < interval_hours * 3600:
                    return
            cur.execute(
                """
                SELECT 1
                FROM background_jobs
                WHERE job_type = 'plugin.execute'
                  AND status IN ('pending', 'running')
                  AND payload ->> 'pluginId' = %s
                  AND payload ->> 'entrypoint' = 'sync_index'
                LIMIT 1
                """,
                (MOVIEVAULT_V2_PLUGIN_ID,),
            )
            if cur.fetchone():
                return
            cur.execute(
                """
                INSERT INTO background_jobs (job_type, payload)
                VALUES ('plugin.execute', %s)
                """,
                (
                    Jsonb(
                        {
                            "pluginId": MOVIEVAULT_V2_PLUGIN_ID,
                            "entrypoint": "sync_index",
                            "payload": {},
                            "source": "scheduler",
                            "workerId": worker_id,
                        }
                    ),
                ),
            )


def _movievault_v2_sync_interval(settings: dict[str, Any]) -> int:
    value = settings.get("syncIntervalHours")
    if value is None or value == "" or isinstance(value, bool):
        return 6
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 6
    return min(max(parsed, 1), 168)


def _maybe_report_installation_count() -> None:
    """Let the anonymous installation count run when a check is due.

    One clock comparison on almost every poll. A check that is due reads its
    state from ``app_settings`` and sends on a thread of its own
    (``next_installation_count.schedule_check``), so an unreachable
    ``api.discvault.eu`` never delays a job, and no outcome of a report shows up
    as a job or as an error anywhere.
    """
    try:
        schedule_installation_count_check(connect)
    except Exception:  # noqa: BLE001 - never crash the poll loop
        pass


FILM_GROUPING_INTERVAL_SECONDS = 60.0
_film_grouping_due = 0.0


def _application_module():
    try:
        from . import next_app
    except ImportError:  # pragma: no cover - supports python next_worker.py
        import next_app
    return next_app


def _maybe_run_film_grouping() -> None:
    """Edition Vaults for new discs, and the TMDB series of films, once a minute.

    Not a background job: both are a sweep over whatever is outstanding, so a
    queue would only hold copies of the same question.
    """
    global _film_grouping_due
    if time.monotonic() < _film_grouping_due:
        return
    _film_grouping_due = time.monotonic() + FILM_GROUPING_INTERVAL_SECONDS
    try:
        with connect() as conn:
            if table_exists(conn, "tmdb_film_series"):
                run_film_grouping_pass(conn, _application_module)
    except Exception as exc:  # noqa: BLE001 - never crash the poll loop
        print(json.dumps({"status": "error", "source": "film_grouping", "error": str(exc)}))


def work_loop(worker_id: str, poll_interval: float) -> int:
    while not STOP:
        _maybe_enqueue_price_sweep(worker_id)
        _maybe_enqueue_artwork_trash_purge(worker_id)
        _maybe_enqueue_remote_artwork_sweep(worker_id)
        try:
            with connect() as conn:
                enqueue_due_scheduled_jobs(conn, worker_id)
        except Exception as exc:  # noqa: BLE001 - never crash the poll loop
            print(json.dumps({"status": "error", "source": "scheduled_jobs_scheduler", "error": str(exc)}))
        try:
            _maybe_enqueue_movievault_v2_sync(worker_id)
        except Exception as exc:  # noqa: BLE001 - never crash the poll loop
            print(json.dumps({"status": "error", "source": "movievault_v2_sync_scheduler", "error": str(exc)}))
        _maybe_report_installation_count()
        _maybe_run_film_grouping()
        try:
            next_movie_credits.run_worker_pass(connect)
        except Exception as exc:  # noqa: BLE001 - never crash the poll loop
            print(json.dumps({"status": "error", "source": "movie_credits", "error": str(exc)}))
        try:
            next_shared_barcodes.run_worker_pass(connect)
        except Exception as exc:  # noqa: BLE001 - never crash the poll loop
            print(json.dumps({"status": "error", "source": "shared_barcodes", "error": str(exc)}))
        try:
            run_once(worker_id, quiet_idle=True)
        except Exception as exc:  # noqa: BLE001 - a single bad iteration (e.g. the
            # database connection dying mid-job) must not take the whole worker
            # process down; the next poll gets a fresh connection and tries again.
            print(json.dumps({"status": "error", "source": "run_once", "error": str(exc)}))
        if STOP:
            break
        time.sleep(poll_interval)
    return 0


def request_stop(_signum, _frame) -> None:
    global STOP
    STOP = True


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DiscVault Next background worker.")
    parser.add_argument("command", choices=("run-once", "work"))
    parser.add_argument(
        "--worker-id",
        default=os.environ.get("DISCVAULT_WORKER_ID") or "next-worker",
        help="Stable worker label used in job results.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("DISCVAULT_WORKER_POLL_INTERVAL", "2")),
        help="Seconds to wait between polling attempts in work mode.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    validate_runtime_secrets()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    if args.command == "run-once":
        return run_once(args.worker_id)
    # `work` is the container entry point and only depends on postgres having
    # *started*, so it may be the first thing knocking while the database is
    # still coming up. `run-once` is invoked by hand against a stack that is
    # already up, so it fails fast instead — the same split the `tools`-profile
    # compose services use.
    wait_for_database(connect_fn=connect).close()
    # next-api may still be applying migrations. Nothing in the loop may run
    # against a half-upgraded schema, least of all claiming a job.
    if not wait_for_migrations(connect):
        return 0
    return work_loop(args.worker_id, args.poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())

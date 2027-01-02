from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.services import rules as rules_service
from fwrouter_api.services.apply_orchestrator_constants import JOB_TYPE_APPLY_MUTATION, LOCK_APPLY
from fwrouter_api.services.rules_state_files import get_manual_rules_texts
from fwrouter_api.services.rules_state_store import (
    _json_dumps,
    _json_loads,
    _upsert_rules_state_record,
    get_rules_state,
)


def list_rules_metadata() -> list[dict[str, Any]]:
    with rules_service.db_session() as connection:
        rows = connection.execute(
            """
            SELECT
                ruleset_id,
                ruleset_type,
                version_name,
                source_url,
                active_path,
                downloaded_at,
                activated_at,
                status,
                last_success_at,
                last_failed_at,
                last_error_code,
                last_error_message,
                last_job_id,
                metadata_json
            FROM rules_metadata
            ORDER BY ruleset_type, ruleset_id
            """
        ).fetchall()

    return [
        {
            "ruleset_id": row["ruleset_id"],
            "ruleset_type": row["ruleset_type"],
            "version_name": row["version_name"],
            "source_url": row["source_url"],
            "active_path": row["active_path"],
            "downloaded_at": row["downloaded_at"],
            "activated_at": row["activated_at"],
            "status": row["status"],
            "last_success_at": row["last_success_at"],
            "last_failed_at": row["last_failed_at"],
            "last_error_code": row["last_error_code"],
            "last_error_message": row["last_error_message"],
            "last_job_id": row["last_job_id"],
            "metadata_json": _json_loads(row["metadata_json"]),
        }
        for row in rows
    ]

def _metadata_session(connection: Any | None):
    return nullcontext(connection) if connection is not None else rules_service.db_session()


def _metadata_paths(connection: Any | None) -> dict[str, Any]:
    if connection is None:
        return get_manual_rules_texts()
    # The full-update transaction already pins the published paths.
    # Do not open a second session or reload the large active files.
    state = get_rules_state(connection)
    return {**state, "active_path": state["manual_active_path"]}


def _upsert_ruleset_metadata(
    *,
    ruleset_type: str,
    active_path: str,
    status: str,
    job_id: str,
    metadata: dict[str, Any],
    version_name: str | None = None,
    source_urls: list[str] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    connection: Any | None = None,
) -> None:
    now = rules_service._utc_now_iso()
    source_url = ",".join(source_urls or [])
    with _metadata_session(connection) as connection:
        connection.execute(
            """
            INSERT INTO rules_metadata (
                ruleset_id,
                ruleset_type,
                version_name,
                source_url,
                active_path,
                downloaded_at,
                activated_at,
                status,
                last_success_at,
                last_failed_at,
                last_error_code,
                last_error_message,
                last_job_id,
                metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ruleset_id) DO UPDATE SET
                ruleset_type = excluded.ruleset_type,
                version_name = excluded.version_name,
                source_url = excluded.source_url,
                active_path = excluded.active_path,
                downloaded_at = excluded.downloaded_at,
                activated_at = excluded.activated_at,
                status = excluded.status,
                last_success_at = excluded.last_success_at,
                last_failed_at = excluded.last_failed_at,
                last_error_code = excluded.last_error_code,
                last_error_message = excluded.last_error_message,
                last_job_id = excluded.last_job_id,
                metadata_json = excluded.metadata_json
            """,
            (
                ruleset_type,
                ruleset_type,
                version_name,
                source_url,
                active_path,
                now,
                now if status in {"active", "success"} else None,
                status,
                now if status in {"active", "success"} else None,
                now if status == "failed" else None,
                error_code,
                error_message,
                job_id,
                _json_dumps(metadata),
            ),
        )


def update_rules_metadata_records(
    *,
    job_id: str,
    effective_artifact: dict[str, Any],
    big_direct_version: str | None = None,
    big_vpn_version: str | None = None,
    source_urls: dict[str, list[str]] | None = None,
    fetch_summary: dict[str, Any] | None = None,
    status: str = "active",
    error_code: str | None = None,
    error_message: str | None = None,
    connection: Any | None = None,
) -> None:
    paths = _metadata_paths(connection)
    counts = effective_artifact.get("source_counts", {})
    effective_counts = effective_artifact.get("effective_counts", {})
    urls = source_urls or {}

    rows = [
        (rules_service.RULESET_MANUAL, str(paths["active_path"]), None, {"count": counts.get(rules_service.RULESET_MANUAL, 0)}),
        (rules_service.RULESET_STATIC_DIRECT, str(paths["static_direct_path"]), None, {"count": counts.get(rules_service.RULESET_STATIC_DIRECT, 0)}),
        (
            rules_service.RULESET_BIG_DIRECT,
            str(paths["big_direct_path"]),
            big_direct_version,
            {"count": counts.get(rules_service.RULESET_BIG_DIRECT, 0), "fetch_summary": (fetch_summary or {}).get(rules_service.RULESET_BIG_DIRECT, {})},
        ),
        (
            rules_service.RULESET_BIG_VPN,
            str(paths["big_vpn_path"]),
            big_vpn_version,
            {
                "count": counts.get(rules_service.RULESET_BIG_VPN, 0),
                "fetch_summary": (fetch_summary or {}).get(rules_service.RULESET_BIG_VPN, {}),
                "rules_pipeline_version": rules_service.RULES_PIPELINE_VERSION,
            },
        ),
        (
            rules_service.RULESET_EFFECTIVE,
            str(paths["effective_json_path"]),
            None,
            {"source_counts": counts, "effective_counts": effective_counts, "selective_default": effective_artifact.get("selective_default"), "fetch_summary": fetch_summary or {}},
        ),
    ]

    for ruleset_type, active_path, version_name, metadata in rows:
        _upsert_ruleset_metadata(
            ruleset_type=ruleset_type,
            active_path=active_path,
            status=status,
            job_id=job_id,
            metadata=metadata,
            version_name=version_name,
            source_urls=urls.get(ruleset_type, []),
            error_code=error_code,
            error_message=error_message,
            connection=connection,
        )


def mark_rules_metadata_update_failed(
    *,
    job_id: str,
    code: str,
    message: str,
    connection: Any | None = None,
) -> None:
    """Record a failed update without replacing last known active metadata."""
    now = rules_service._utc_now_iso()
    paths = _metadata_paths(connection)
    rows = [
        (rules_service.RULESET_MANUAL, str(paths["active_path"]), ""),
        (rules_service.RULESET_STATIC_DIRECT, str(paths["static_direct_path"]), ""),
        (
            rules_service.RULESET_BIG_DIRECT,
            str(paths["big_direct_path"]),
            ",".join(rules_service._configured_rules_sources().get(rules_service.RULESET_BIG_DIRECT, [])),
        ),
        (
            rules_service.RULESET_BIG_VPN,
            str(paths["big_vpn_path"]),
            ",".join(rules_service._configured_rules_sources().get(rules_service.RULESET_BIG_VPN, [])),
        ),
        (rules_service.RULESET_EFFECTIVE, str(paths["effective_json_path"]), ""),
    ]

    with _metadata_session(connection) as connection:
        for ruleset_type, active_path, source_url in rows:
            existing = connection.execute(
                "SELECT status FROM rules_metadata WHERE ruleset_id = ?",
                (ruleset_type,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO rules_metadata (
                        ruleset_id,
                        ruleset_type,
                        source_url,
                        active_path,
                        downloaded_at,
                        activated_at,
                        status,
                        last_failed_at,
                        last_error_code,
                        last_error_message,
                        last_job_id,
                        metadata_json
                    )
                    VALUES (?, ?, ?, ?, ?, NULL, 'failed', ?, ?, ?, ?, ?)
                    """,
                    (
                        ruleset_type,
                        ruleset_type,
                        source_url,
                        active_path,
                        now,
                        now,
                        code,
                        message,
                        job_id,
                        _json_dumps({"count": 0}),
                    ),
                )
                continue

            preserved_status = str(existing["status"] or "")
            next_status = "failed" if preserved_status in {"", "not_configured", "running"} else preserved_status
            connection.execute(
                """
                UPDATE rules_metadata
                SET
                    source_url = CASE WHEN ? != '' THEN ? ELSE source_url END,
                    active_path = ?,
                    status = ?,
                    last_failed_at = ?,
                    last_error_code = ?,
                    last_error_message = ?,
                    last_job_id = ?
                WHERE ruleset_id = ?
                """,
                (
                    source_url,
                    source_url,
                    active_path,
                    next_status,
                    now,
                    code,
                    message,
                    job_id,
                    ruleset_type,
                ),
            )


class StaleRulesUpdate(RuntimeError):
    """The full-update worker no longer owns this shared publication."""


def _terminal_rules_job(connection: Any, job_id: str | None, job_type: str) -> bool:
    row = connection.execute(
        """
        SELECT lock_key FROM jobs WHERE job_id = ? AND job_type = ?
          AND status IN ('success', 'failed', 'cancelled')
          AND datetime(started_at) = started_at AND datetime(finished_at) = finished_at
        """,
        (job_id, job_type),
    ).fetchone()
    # last_apply_job_id may also describe a completed selective-default change.
    return row is not None and (
        row["lock_key"] == rules_service.LOCK_RULES_APPLY
        or (job_type == JOB_TYPE_APPLY_MUTATION and row["lock_key"] == LOCK_APPLY)
    )


def require_full_update_owner(
    connection: Any, job_id: str, *, stage: str, starting: bool = False,
    expected_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read the job and its projection in the same guarded transaction."""
    active = connection.execute(
        """
        SELECT 1 FROM jobs WHERE job_id = ? AND job_type = ?
          AND status = 'running' AND lock_key = ?
          AND datetime(started_at) = started_at AND finished_at IS NULL
        """,
        (job_id, rules_service.JOB_TYPE_RULES_FULL_UPDATE, rules_service.LOCK_RULES_APPLY),
    ).fetchone()
    state = get_rules_state(connection)
    if active is None or (expected_state is not None and state != expected_state):
        raise StaleRulesUpdate(stage)
    if not starting:
        if state["status"] != "running" or state["last_update_job_id"] != job_id:
            raise StaleRulesUpdate(stage)
        return state

    previous = state["last_update_job_id"]
    if previous == job_id or state["status"] == "applying":
        raise StaleRulesUpdate(stage)
    if state["status"] == "running":
        # A headless refresh must not depend on GET repairing a stale projection.
        # Both ids can survive earlier operations. Never guess an unknown owner
        # or assume a terminal job's worker has stopped: every subsequent effect
        # takes this same guard and revalidates its own job and saved owner.
        if not _terminal_rules_job(connection, previous, rules_service.JOB_TYPE_RULES_FULL_UPDATE):
            raise StaleRulesUpdate(stage)
        manual = state["last_apply_job_id"]
        if manual is not None and not _terminal_rules_job(connection, manual, JOB_TYPE_APPLY_MUTATION):
            raise StaleRulesUpdate(stage)
    return state


@contextmanager
def owned_full_update_write(
    job_id: str, *, stage: str, starting: bool = False, expected_state: dict[str, Any] | None = None,
) -> Iterator[tuple[Any, dict[str, Any]]]:
    # Guard before SQLite. Cleanup and settlement serialize with these DB writes.
    with xray_writer_guard(), rules_service.db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        state = require_full_update_owner(
            connection, job_id, stage=stage, starting=starting, expected_state=expected_state,
        )
        yield connection, state


def mark_rules_job_running(*, job_id: str, update_type: str) -> dict[str, Any]:
    if update_type == "full_update":
        with owned_full_update_write(job_id, stage="start", starting=True) as (connection, state):
            return _upsert_rules_state_record(
                {**state, "status": "running", "last_update_job_id": job_id,
                 "error_code": None, "error_message": None},
                connection=connection,
            )

    state = get_rules_state()
    return _upsert_rules_state_record(
        {
            **state,
            "status": "running",
            "last_apply_job_id": job_id if update_type == "manual_apply" else state["last_apply_job_id"],
            "error_code": None,
            "error_message": None,
        }
    )


def _repair_stale_running_rules_state(state: dict[str, Any]) -> dict[str, Any]:
    if state.get("status") != "running":
        return state

    from fwrouter_api.services import jobs as jobs_service

    # Keep the existing housekeeping probe outside the writer/SQLite section.
    # Its negative answer is not authority to overwrite a later start or Save.
    lock = rules_service.LOCK_RULES_APPLY
    if jobs_service.find_active_lock_conflict(lock) is not None:
        return get_rules_state()

    with xray_writer_guard(), rules_service.db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_rules_state(connection)
        if current != state:
            return current
        if jobs_service._find_active_lock_conflict(connection, jobs_service._lock_tokens(lock)) is not None:
            return current

        # No dedicated revision column: compare the full projection above, then
        # pin both ids and updated_at. Even a malformed active lock is not proof
        # that the saved owner or a newly queued full update has gone away.
        connection.execute(
            """
            UPDATE rules_state SET status = 'failed', last_failed_at = ?,
                error_code = 'RULES_JOB_STALE', error_message = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1 AND status = 'running' AND last_update_job_id IS ?
              AND last_apply_job_id IS ? AND updated_at IS ?
              AND NOT EXISTS (
                SELECT 1 FROM jobs WHERE status IN ('queued', 'running')
                  AND (job_type = ? OR job_id IN (rules_state.last_update_job_id, rules_state.last_apply_job_id))
              )
            """,
            (
                rules_service._utc_now_iso(), "Rules state was running, but no active rules job exists.",
                state["last_update_job_id"], state["last_apply_job_id"], state["updated_at"],
                rules_service.JOB_TYPE_RULES_FULL_UPDATE,
            ),
        )
        return get_rules_state(connection)


def mark_rules_job_failed(
    *,
    job_id: str,
    code: str,
    message: str,
    update_type: str,
    effective_artifact: dict[str, Any] | None = None,
    source_urls: dict[str, list[str]] | None = None,
    fetch_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = rules_service._utc_now_iso()
    if update_type == "manual_apply":
        # A delayed failure must not replace a newer apply owner's state.
        # Bind the terminal projection to the job that established `running`.
        with rules_service.db_session() as connection:
            cursor = connection.execute(
                """
                UPDATE rules_state
                SET status = 'failed', last_failed_at = ?, error_code = ?,
                    error_message = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = 1 AND status = 'running' AND last_apply_job_id = ?
                """,
                (now, code, message, job_id),
            )
            if cursor.rowcount != 1:
                return get_rules_state(connection)
        mark_rules_metadata_update_failed(job_id=job_id, code=code, message=message)
        return get_rules_state()

    with owned_full_update_write(job_id, stage="failure") as (connection, state):
        updated = _upsert_rules_state_record(
            {**state, "status": "failed", "last_failed_at": now, "error_code": code, "error_message": message},
            connection=connection,
        )
        mark_rules_metadata_update_failed(job_id=job_id, code=code, message=message, connection=connection)
        return updated


def mark_owned_rules_version_noop_success(*, job_id: str) -> dict[str, Any] | None:
    """Publish only the fast version-noop result of the current full-update owner."""
    now = rules_service._utc_now_iso()
    with rules_service.db_session() as connection:
        cursor = connection.execute(
            """
            UPDATE rules_state
            SET status = 'success', last_success_at = ?, error_code = NULL,
                error_message = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1 AND status = 'running' AND last_update_job_id = ?
              AND EXISTS (
                  SELECT 1 FROM jobs
                  WHERE job_id = rules_state.last_update_job_id
                    AND job_type = ? AND status = 'running' AND lock_key = ?
              )
            """,
            (now, job_id, rules_service.JOB_TYPE_RULES_FULL_UPDATE, rules_service.LOCK_RULES_APPLY),
        )
        return get_rules_state(connection) if cursor.rowcount == 1 else None


def _safe_rules_source_audit(fetch_summary: dict[str, Any] | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if not isinstance(fetch_summary, dict):
        return result
    for ruleset, summary in fetch_summary.items():
        if not isinstance(summary, dict):
            continue
        fetches = summary.get("fetches")
        if not isinstance(fetches, list):
            fetches = []
        adapter_ids = sorted({
            str(item.get("adapter_id")).strip()
            for item in fetches
            if isinstance(item, dict) and str(item.get("adapter_id") or "").strip()
        })
        source_kinds = sorted({
            str(item.get("source_kind")).strip()
            for item in fetches
            if isinstance(item, dict) and str(item.get("source_kind") or "").strip()
        })
        schemes = sorted({
            str(item.get("source_scheme")).strip()
            for item in fetches
            if isinstance(item, dict) and str(item.get("source_scheme") or "").strip()
        })
        result[str(ruleset)] = {
            "fetch_count": len(fetches),
            "adapter_ids": adapter_ids,
            "source_kinds": source_kinds,
            "source_schemes": schemes,
            "version_name": str(summary.get("version_name") or "")[:256] or None,
        }
    return result


def mark_rules_job_success(
    *,
    job_id: str,
    update_type: str,
    audit_change: dict[str, Any] | None = None,
    source_audit: dict[str, Any] | None = None,
    connection: Any | None = None,
) -> dict[str, Any]:
    now = rules_service._utc_now_iso()
    with _metadata_session(connection) as connection:
        state = get_rules_state(connection)
        updated = _upsert_rules_state_record(
            {
                **state,
                "status": "success",
                "last_apply_job_id": job_id if update_type == "manual_apply" else state["last_apply_job_id"],
                "last_update_job_id": job_id if update_type == "full_update" else state["last_update_job_id"],
                "last_success_at": now,
                "error_code": None,
                "error_message": None,
            },
            connection=connection,
        )
        if audit_change and bool(audit_change.get("changed")):
            from fwrouter_api.services.event_contract import current_event_context
            from fwrouter_api.services.events import create_event_context, write_audit_event

            entity_id = "manual-active"
            request_id = current_event_context().get("request_id")
            write_audit_event(
                actor=str(audit_change.get("requested_by") or "api"),
                actor_attribution="caller_supplied",
                source="rules_admin_api",
                action="manual_rules_set_activated",
                event_code="rules.manual_set_activated",
                legacy_event_type="rules.manual_set_activated",
                entity_type="rules",
                entity_id=entity_id,
                previous_value=audit_change.get("previous_value"),
                new_value=audit_change.get("new_value"),
                context=create_event_context(
                    request_id=request_id,
                    job_id=job_id,
                    apply_id=str(audit_change.get("apply_id") or "") or None,
                    entity_id=entity_id,
                ),
                details={"entity_type": "rules", "outcome": "intent_committed"},
                connection=connection,
            )
        if update_type == "full_update" and source_audit:
            from fwrouter_api.services.event_contract import current_event_context
            from fwrouter_api.services.events import create_event_context, write_audit_event

            entity_id = "external-rules"
            request_id = current_event_context().get("request_id")
            write_audit_event(
                actor="rules_job",
                actor_attribution="system",
                source="rules_job",
                action="external_rules_sources_applied",
                event_code="rules.external_sources_applied",
                legacy_event_type="rules.external_sources_applied",
                entity_type="rules",
                entity_id=entity_id,
                context=create_event_context(
                    request_id=request_id,
                    job_id=job_id,
                    entity_id=entity_id,
                ),
                details={
                    "entity_type": "rules",
                    "outcome": "applied",
                    "sources": _safe_rules_source_audit(source_audit),
                },
                connection=connection,
            )
    return updated

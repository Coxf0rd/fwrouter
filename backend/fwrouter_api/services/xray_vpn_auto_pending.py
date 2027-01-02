from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

from fwrouter_api.adapters.managed_components import managed_component_available
from fwrouter_api.db.connection import db_session


XRAY_VPN_AUTO_PENDING_KEY = "xray.vpn_auto_pending"
XRAY_VPN_AUTO_RECONCILE_JOB = "xray_vpn_auto_reconcile"
XRAY_VPN_AUTO_RECONCILE_LOCK = "xray-vpn-auto-reconcile"
XRAY_VPN_AUTO_DEBOUNCE_SECONDS = 180
XRAY_VPN_AUTO_RETRY_SECONDS = 60


def _now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    current = _now(value)
    timespec = "microseconds" if current.microsecond else "seconds"
    return current.isoformat(timespec=timespec).replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _now(parsed)


def _load_row(connection: Any) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT value_json FROM settings WHERE key = ?",
        (XRAY_VPN_AUTO_PENDING_KEY,),
    ).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _save(connection: Any, value: dict[str, Any]) -> None:
    connection.execute(
        """
        INSERT INTO settings (key, value_json, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (XRAY_VPN_AUTO_PENDING_KEY, json.dumps(value, ensure_ascii=False, sort_keys=True)),
    )


def _save_if_revision(connection: Any, value: dict[str, Any], revision: int) -> bool:
    cursor = connection.execute(
        """
        UPDATE settings
        SET value_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE key = ?
          AND json_type(value_json, '$.revision') = 'integer'
          AND json_extract(value_json, '$.revision') = ?
          AND json_type(value_json, '$.pending') = 'true'
        """,
        (
            json.dumps(value, ensure_ascii=False, sort_keys=True),
            XRAY_VPN_AUTO_PENDING_KEY,
            int(revision),
        ),
    )
    return cursor.rowcount == 1


def mark_xray_vpn_auto_pending(
    connection: Any,
    *,
    trigger: str,
    now: datetime | None = None,
    immediate: bool = False,
    workflow: dict[str, Any] | None = None,
    supersede_fixed_workflow: bool = False,
) -> dict[str, Any]:
    """Record a trailing-debounce revision in the caller's intent transaction."""

    current = _now(now)
    if not bool(getattr(connection, "in_transaction", False)):
        connection.execute("BEGIN IMMEDIATE")
    previous = _load_row(connection) or {}
    existing_workflow = previous.get("workflow") if isinstance(previous, dict) else None
    if (
        previous.get("pending") is True
        and isinstance(existing_workflow, dict)
        and existing_workflow.get("kind") == "global_fixed_server"
        and not supersede_fixed_workflow
    ):
        # A generic Xray debounce is not allowed to erase the more specific
        # fixed-owner workflow or its revision. Its caller may dispatch this
        # existing revision, which routes through that owner.
        return dict(previous)
    revision = max(0, int(previous.get("revision") or 0)) + 1
    value = {
        "revision": revision,
        "pending": True,
        "status": "pending",
        "due_at": _timestamp(current + timedelta(seconds=0 if immediate else XRAY_VPN_AUTO_DEBOUNCE_SECONDS)),
        "trigger": str(trigger or "manual_preferences")[:64],
        "updated_at": _timestamp(current),
        "attempt_count": 0,
        "last_attempt_at": None,
        "last_error_code": None,
        "next_retry_at": None,
        "applied_revision": int(previous.get("applied_revision") or 0),
    }
    if workflow is not None:
        value["workflow"] = dict(workflow)
    _save(connection, value)
    return value


def get_xray_vpn_auto_pending_state() -> dict[str, Any]:
    with db_session() as connection:
        value = _load_row(connection)
    if not isinstance(value, dict):
        return {
            "revision": 0,
            "pending": False,
            "status": "idle",
            "due_at": None,
            "trigger": None,
            "last_attempt_at": None,
            "last_error_code": None,
            "next_retry_at": None,
            "applied_revision": 0,
        }
    public_workflow = None
    raw_workflow = value.get("workflow")
    if isinstance(raw_workflow, dict):
        # The durable fixed-generation handoff contains private checkpoint
        # paths and hashes. API/status projections expose only the existing
        # workflow contract, never internal recovery artifact references.
        public_workflow = {
            key: item for key, item in raw_workflow.items()
            if key not in {"mihomo_generation_reservation", "mihomo_generation_receipt"}
        }
    return {
        key: value.get(key)
        for key in (
            "revision",
            "pending",
            "status",
            "due_at",
            "trigger",
            "updated_at",
            "last_attempt_at",
            "last_error_code",
            "next_retry_at",
            "applied_revision",
        )
    } | {
        "attempt_count": int(value.get("attempt_count") or 0),
        "workflow": public_workflow,
    }


def _pending_fixed_owner(state: dict[str, Any] | None) -> bool:
    workflow = state.get("workflow") if state else None
    return bool(
        state and state.get("pending") and isinstance(workflow, dict)
        and workflow.get("kind") == "global_fixed_server"
    )


def _invalid_fixed_revision() -> dict[str, Any]:
    return {"ok": False, "status": "blocked", "pending": True,
            "error_code": "GLOBAL_FIXED_SERVER_REVISION_INVALID"}


def pending_fixed_workflow_state() -> dict[str, Any] | None:
    """Keep corrupted owners visible without granting them a usable revision."""
    with db_session() as connection:
        state = _load_row(connection)
    if not state or not _pending_fixed_owner(state):
        return None
    revision = state.get("revision")
    return {**state["workflow"], "pending_revision": revision if type(revision) is int else None}


def _owns_pending_revision(state: dict[str, Any] | None, revision: int) -> bool:
    return bool(
        state and state.get("pending") is True
        and type(revision) is int and type(state.get("revision")) is int
        and state["revision"] == revision
    )


def _complete_revision_in_connection(connection: Any, revision: int) -> bool:
    state = _load_row(connection)
    if not state or not _owns_pending_revision(state, revision):
        return False
    state.update({
        "pending": False,
        "status": "applied",
        "due_at": None,
        "next_retry_at": None,
        "last_error_code": None,
        "applied_revision": int(revision),
        "updated_at": _timestamp(_now()),
    })
    state.pop("workflow", None)
    return _save_if_revision(connection, state, int(revision))


def _admission_fixed_workflow_pending(connection: Any | None = None) -> bool:
    """Fail closed at generation admission while a unified fixed workflow is pending."""
    if connection is not None:
        return _pending_fixed_owner(_load_row(connection))
    return pending_fixed_workflow_state() is not None


def _assert_xray_generation_authorized(fixed_workflow_revision: int | None = None) -> bool:
    """Prevent ordinary Xray generation from bypassing pending fixed phases."""
    workflow = pending_fixed_workflow_state()
    if workflow is None:
        return fixed_workflow_revision is None
    return (
        type(fixed_workflow_revision) is int
        and fixed_workflow_revision == workflow["pending_revision"]
        and str(workflow.get("phase") or "") in {"core_verified", "xray_verified"}
    )


def pending_is_due(state: dict[str, Any], *, now: datetime | None = None, bypass: bool = False) -> bool:
    if not bool(state.get("pending")):
        return False
    current = _now(now)
    retry = _parse_timestamp(state.get("next_retry_at"))
    if str(state.get("status") or "") == "failed" and retry is not None and current < retry:
        return False
    if bypass:
        return True
    if str(state.get("status") or "") == "deferred":
        return True
    due = _parse_timestamp(state.get("due_at"))
    return due is not None and current >= max(due, retry or due)


def _fixed_workflow_snapshot_matches(
    saved: Any, expected: dict[str, Any], revision: int,
) -> bool:
    """Compare the exact persisted workflow without the synthetic outer revision."""
    snapshot = dict(expected)
    expected_revision = snapshot.pop("pending_revision", None)
    # JSON distinguishes true, 1 and 1.0, unlike Python container equality.
    return bool(
        type(revision) is int and type(expected_revision) is int and expected_revision == revision
        and isinstance(saved, dict) and json.dumps(saved, sort_keys=True) == json.dumps(snapshot, sort_keys=True)
    )


def _begin_attempt(
    revision: int, *, now: datetime | None = None,
    expected_workflow: dict[str, Any] | None = None, bypass: bool = False,
) -> dict[str, Any] | None:
    current = _now(now)
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        state = _load_row(connection)
        if not state or not _owns_pending_revision(state, revision):
            return None
        if expected_workflow is not None:
            if (
                not _pending_fixed_owner(state)
                or not _fixed_workflow_snapshot_matches(state.get("workflow"), expected_workflow, revision)
                or not pending_is_due(state, now=current, bypass=bypass)
            ):
                return None
        elif _pending_fixed_owner(state):
            return None
        state.update(
            {
                "status": "running",
                "attempt_count": int(state.get("attempt_count") or 0) + 1,
                "last_attempt_at": _timestamp(current),
                "next_retry_at": None,
                "updated_at": _timestamp(current),
            }
        )
        if not _save_if_revision(connection, state, revision):
            return None
        return state


def _finish_revision(
    revision: int,
    *,
    ok: bool,
    error_code: str | None = None,
    now: datetime | None = None,
) -> bool:
    current = _now(now)
    with db_session() as connection:
        # Generic success must allow a newer intent to win before the SQL
        # revision CAS. Only a failure can update an in-flight fixed workflow.
        if not ok:
            connection.execute("BEGIN IMMEDIATE")
        state = _load_row(connection)
        if not state or not _owns_pending_revision(state, revision):
            return False
        if ok and _pending_fixed_owner(state):
            return False
        state["updated_at"] = _timestamp(current)
        if ok:
            state.update(
                {
                    "pending": False,
                    "status": "applied",
                    "due_at": None,
                    "next_retry_at": None,
                    "last_error_code": None,
                    "applied_revision": revision,
                }
            )
        else:
            state.update(
                {
                    "pending": True,
                    "status": "failed",
                    "due_at": _timestamp(current),
                    "last_error_code": str(error_code or "XRAY_VPN_AUTO_RECONCILE_FAILED")[:96],
                    "next_retry_at": _timestamp(current + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS)),
                }
            )
        return _save_if_revision(connection, state, revision)


def _defer_revision(revision: int, *, now: datetime | None = None) -> bool:
    current = _now(now)
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        state = _load_row(connection)
        if not state or not _owns_pending_revision(state, revision):
            return False
        if state.get("status") == "deferred" and state.get("due_at") is None and state.get("next_retry_at") is None:
            return True
        state.update(
            {
                "status": "deferred",
                "due_at": None,
                "next_retry_at": None,
                "updated_at": _timestamp(current),
            }
        )
        return _save_if_revision(connection, state, revision)


def managed_generation_owners_enabled(connection: Any) -> bool:
    """Read both runtime owners from one SQLite snapshot."""
    if not managed_component_available("xray") or not managed_component_available("vpn"):
        return False
    return connection.execute(
        "SELECT count(*) FROM modules WHERE module_name IN ('xray', 'vpn') "
        "AND lifecycle_mode = 'managed' AND desired_state = 'enabled'"
    ).fetchone()[0] == 2


def _inventory_and_runtime_authoritative() -> bool:
    from fwrouter_api.services.subscription import get_subscription_state

    with db_session() as connection:
        if not managed_generation_owners_enabled(connection):
            return False
    state = get_subscription_state() or {}
    return state.get("status") == "success" and bool(state.get("last_success_at"))


def _confirmed_applied_config_drift() -> bool:
    """Only compare readable active config with the last successful applied snapshot."""

    from fwrouter_api.adapters.xray_common import xray_writer_guard

    if not managed_component_available("xray") or not managed_component_available("vpn"):
        return False
    with xray_writer_guard():
        # A missing row can have recoverable evidence. An explicit handoff
        # or disable must never trigger inspection of the former runtime.
        with db_session() as connection:
            if connection.execute(
                "SELECT 1 FROM modules WHERE module_name IN ('xray', 'vpn') "
                "AND (lifecycle_mode != 'managed' OR desired_state != 'enabled') LIMIT 1"
            ).fetchone():
                return False
        return _confirmed_applied_config_drift_under_guard()


def _confirmed_applied_config_drift_under_guard() -> bool:

    from fwrouter_api.services.xray_materialize import (
        _load_active_config_payload,
        _verify_active_config_bindings,
        _verify_active_config_client_modes,
    )
    from fwrouter_api.services.xray_runtime_state import _load_xray_bindings_state

    applied = _load_xray_bindings_state()
    if (
        applied.get("error_code")
        or not applied.get("generated_at")
        or type(applied.get("applied_count")) is not int
        or type(applied.get("bindings_count")) is not int
        or not isinstance(applied.get("bindings"), list)
        or not isinstance(applied.get("client_modes"), list)
        or applied["applied_count"] != len(applied["bindings"])
        or applied["bindings_count"] != len(applied["bindings"])
        or any(not isinstance(item, dict) for key in ("bindings", "client_modes") for item in applied[key])
    ):
        return False
    active, load_error = _load_active_config_payload()
    if active is None or load_error is not None:
        return False

    bindings = _verify_active_config_bindings(applied["bindings"])
    modes = _verify_active_config_client_modes(applied["client_modes"])
    explicit_binding_mismatch = any(
        bindings.get(key)
        for key in ("missing_clients", "missing_outbounds", "invalid_handoffs", "missing_rules", "wrong_api_rules")
    )
    explicit_mode_mismatch = any(
        modes.get(key)
        for key in ("missing_clients", "missing_outbounds", "missing_rules", "misordered_rules")
    )
    return bool(explicit_binding_mismatch or explicit_mode_mismatch)


def clear_pending_revision_after_success(revision: int | None) -> bool:
    """Clear a bypassed/manual revision only after its full convergence path succeeds."""

    if type(revision) is not int or revision < 1:
        return False
    return _finish_revision(revision, ok=True)


def _verified_promotion_counts(promotion: object) -> bool:
    return isinstance(promotion, dict) and all(
        type(promotion.get(key)) is int and promotion[key] >= 0
        for key in ("profiles_count", "nodes_count")
    )


def _has_completed_staged_xray_publication(result: dict[str, Any]) -> bool:
    """Accept only the staged finalizer's receipt for already completed native work."""

    if result.get("ok") is not True or result.get("status") != "success":
        return False
    receipt = result.get("staged_publication_receipt")
    generation_apply = result.get("generation_apply")
    promotion = result.get("public_profile_promote")
    if not isinstance(receipt, dict) or type(receipt.get("schema")) is not int or receipt.get("schema") != 1:
        return False
    if receipt.get("staged_native_publication_complete") is not True:
        return False
    if not isinstance(generation_apply, dict) or type(generation_apply.get("public_snapshots_changed")) is not bool:
        return False
    final_mihomo = generation_apply.get("final_mihomo")
    if not isinstance(final_mihomo, dict) or final_mihomo.get("ok") is not True:
        return False
    return _verified_promotion_counts(promotion)


def _finalize_xray_vpn_auto(*, requested_by: str) -> dict[str, Any]:
    from fwrouter_api.services.mihomo_config import reconcile_mihomo_runtime
    from fwrouter_api.services.subscription_profiles import (
        list_desired_subscription_xray_clients,
        promote_runtime_verified_subscription_nodes,
    )
    from fwrouter_api.services.xray_subscription_service import reconcile_xray_vpn_auto_subscription

    reconciled = reconcile_xray_vpn_auto_subscription(requested_by=requested_by)
    if not isinstance(reconciled, dict) or reconciled.get("ok") is not True:
        return {"ok": False, "stage": "xray_reconcile", "result": reconciled}
    if reconciled.get("status") == "skipped":
        return {"ok": True, "status": "skipped", "result": reconciled}
    if reconciled.get("status") != "success":
        return {"ok": False, "stage": "xray_reconcile", "result": reconciled}

    if _has_completed_staged_xray_publication(reconciled):
        # The staged owner already verified and published this generation.
        final_mihomo = reconciled["generation_apply"]["final_mihomo"]
        promoted = reconciled["public_profile_promote"]
    else:
        final_mihomo = reconcile_mihomo_runtime()
        if not isinstance(final_mihomo, dict) or final_mihomo.get("ok") is not True:
            return {"ok": False, "stage": "final_mihomo", "result": final_mihomo}
        promoted = promote_runtime_verified_subscription_nodes(list_desired_subscription_xray_clients())
        if not _verified_promotion_counts(promoted):
            return {"ok": False, "stage": "public_profile_promote",
                    "error_code": "XRAY_PROFILE_PUBLICATION_UNVERIFIED"}
    return {
        "ok": True,
        "status": "success",
        "result": reconciled,
        "final_mihomo": final_mihomo,
        "public_profile_promote": promoted,
    }


def run_xray_vpn_auto_reconcile(
    *,
    requested_by: str,
    bypass: bool = False,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Run pending Xray reconcile under the shared writer guard and CAS completion."""

    from fwrouter_api.adapters.xray_common import xray_writer_guard

    fixed_workflow = pending_fixed_workflow_state()
    if fixed_workflow is not None:
        state = get_xray_vpn_auto_pending_state()
        revision = fixed_workflow["pending_revision"]
        if revision is None:
            return _invalid_fixed_revision()
        if type(state.get("revision")) is not int or state.get("revision") != revision:
            return {"ok": True, "status": "superseded", "pending": bool(state.get("pending")),
                    "revision": state.get("revision")}
        if expected_revision is not None and int(expected_revision) != revision:
            return {"ok": True, "status": "superseded", "pending": True, "revision": revision}
        if not pending_is_due(state, bypass=bypass or str(state.get("status") or "") == "deferred"):
            return {"ok": True, "status": "pending", "pending": True, "revision": revision}
        owner_job_id = str(fixed_workflow.get("owner_job_id") or "")
        if owner_job_id:
            from fwrouter_api.services.jobs import get_job_without_cleanup
            owner_job = get_job_without_cleanup(owner_job_id)
            if owner_job and str(owner_job.get("status") or "") in {"queued", "running"}:
                return {
                    "ok": True,
                    "status": "fixed_owner_running",
                    "pending": True,
                    "revision": revision,
                }
        attempt = _begin_attempt(revision, expected_workflow=fixed_workflow, bypass=bypass)
        if attempt is None:
            current = get_xray_vpn_auto_pending_state()
            still_pending = _owns_pending_revision(current, revision)
            return {
                "ok": True, "status": "pending" if still_pending else "superseded",
                "pending": bool(current.get("pending")), "revision": current.get("revision"),
            }
        from fwrouter_api.services.server_global_selection import resume_global_fixed_server_workflow
        try:
            result = resume_global_fixed_server_workflow(
                fixed_workflow,
                requested_by=str(fixed_workflow.get("requested_by") or requested_by),
            )
        except Exception as exc:
            result = {
                "ok": False,
                "stage": "fixed_workflow_resume",
                "error_code": "GLOBAL_FIXED_SERVER_RETRY_EXCEPTION",
                "error_message": f"Fixed workflow retry raised {type(exc).__name__}.",
            }
        current = get_xray_vpn_auto_pending_state()
        if result.get("ok") is not True and current.get("pending") and int(current.get("revision") or 0) == revision:
            _finish_revision(
                revision,
                ok=False,
                error_code=str(result.get("error_code") or result.get("stage") or "GLOBAL_FIXED_SERVER_RETRY_FAILED"),
            )
            current = get_xray_vpn_auto_pending_state()
        return {
            **result,
            "revision": revision,
            "pending": bool(current.get("pending")),
            "superseded": int(current.get("revision") or 0) != revision,
        }

    with xray_writer_guard():
        state = get_xray_vpn_auto_pending_state()
        if not bool(state.get("pending")):
            return {"ok": True, "status": "idle", "pending": False}
        if _pending_fixed_owner(state) and type(state.get("revision")) is not int:
            return _invalid_fixed_revision()
        revision = int(state.get("revision") or 0)
        workflow = state.get("workflow")
        if isinstance(workflow, dict) and workflow.get("kind") == "global_fixed_server":
            # The initial owner check can race a fixed-intent reservation while
            # this generic worker waits for the writer. Recheck after acquiring
            # the guard and leave attempt state to the fixed dispatcher.
            return {
                "ok": True,
                "status": "fixed_owner_pending",
                "pending": True,
                "revision": revision,
            }
        same_revision = expected_revision is None or int(expected_revision) == revision
        effective_bypass = bool(bypass and same_revision)
        if str(state.get("status") or "") == "deferred":
            effective_bypass = True
        elif bypass and not same_revision:
            # A queued bypass belongs to the revision that created it. Only a
            # newly confirmed mismatch against last-applied state can bypass a
            # newer revision's quiet deadline.
            effective_bypass = _confirmed_applied_config_drift()
        if not pending_is_due(state, bypass=effective_bypass):
            return {"ok": True, "status": "pending", "pending": True, "revision": state.get("revision")}

        if not _inventory_and_runtime_authoritative():
            deferred = _defer_revision(int(state.get("revision") or 0))
            return {"ok": True, "status": "deferred", "pending": deferred, "reason": "runtime_or_inventory_unavailable"}

        if _begin_attempt(revision) is None:
            return {"ok": True, "status": "superseded", "pending": True}
        try:
            result = _finalize_xray_vpn_auto(requested_by=requested_by)
        except Exception:  # durable marker remains for bounded retry
            result = {
                "ok": False,
                "stage": "exception",
                "error_code": "XRAY_VPN_AUTO_RECONCILE_EXCEPTION",
                "error_message": "Xray convergence could not be verified.",
            }
        if result.get("ok") is True and result.get("status") == "skipped":
            _defer_revision(revision)
            current = get_xray_vpn_auto_pending_state()
            return {
                **result,
                "revision": revision,
                "cleared": False,
                "pending": bool(current.get("pending")),
                "superseded": int(current.get("revision") or 0) != revision,
            }
        if result.get("ok") is True and result.get("status") == "success":
            cleared = _finish_revision(revision, ok=True)
            current = get_xray_vpn_auto_pending_state()
            return {
                **result,
                "revision": revision,
                "cleared": cleared,
                "pending": bool(current.get("pending")),
                "superseded": int(current.get("revision") or 0) != revision,
            }
        error_code = str(result.get("error_code") or result.get("stage") or "XRAY_VPN_AUTO_RECONCILE_FAILED")
        _finish_revision(revision, ok=False, error_code=error_code)
        current = get_xray_vpn_auto_pending_state()
        return {
            **result,
            "revision": revision,
            "pending": bool(current.get("pending")),
            "superseded": int(current.get("revision") or 0) != revision,
        }


def submit_xray_vpn_auto_reconcile(
    *,
    requested_by: str,
    bypass: bool = False,
    expected_revision: int | None = None,
    run_now: bool = False,
) -> dict[str, Any]:
    from fwrouter_api.jobs.manager import get_default_job_manager
    from fwrouter_api.jobs.extended_handlers import register_extended_handlers
    from fwrouter_api.services.jobs import JobLockConflictError

    manager = get_default_job_manager()
    register_extended_handlers(manager)
    try:
        job = manager.create(
            XRAY_VPN_AUTO_RECONCILE_JOB,
            lock_key=XRAY_VPN_AUTO_RECONCILE_LOCK,
            requested_by=requested_by,
            input_data={
                "bypass": bool(bypass),
                "expected_revision": expected_revision,
            },
        )
    except JobLockConflictError as exc:
        return {"ok": True, "status": "already_running", "job": exc.active_job}
    if run_now:
        job = manager.start_job_and_wait(job["job_id"]) or job
    else:
        job = manager.start_job(job["job_id"]) or job
    return {"ok": True, "status": "dispatched", "job": job}


def request_xray_vpn_auto_apply_now(*, requested_by: str) -> dict[str, Any]:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    with xray_writer_guard(timeout_seconds=5.0), db_session() as connection:
        current = _load_row(connection) or {}
        workflow = current.get("workflow") if isinstance(current, dict) else None
        if (
            current.get("pending") is True
            and isinstance(workflow, dict)
            and workflow.get("kind") == "global_fixed_server"
        ):
            # Reuse the existing durable owner revision; never replace it with
            # a generic inventory job that could resume the wrong workflow.
            if type(current.get("revision")) is not int:
                return _invalid_fixed_revision()
            state = current
        else:
            state = mark_xray_vpn_auto_pending(
                connection,
                trigger="explicit_apply_now",
                immediate=True,
            )
    return submit_xray_vpn_auto_reconcile(
        requested_by=requested_by,
        bypass=True,
        expected_revision=int(state["revision"]),
    )


def dispatch_due_xray_vpn_auto_reconcile(*, now: datetime | None = None) -> dict[str, Any]:
    state = get_xray_vpn_auto_pending_state()
    if not bool(state.get("pending")):
        return {"ok": True, "status": "not_pending", "pending": False}
    fixed_owner = _pending_fixed_owner(state)
    if fixed_owner and type(state.get("revision")) is not int:
        return _invalid_fixed_revision()
    # Fixed recovery owns its own native checks. Optional Xray may have
    # neither a managed runtime nor authoritative subscription inventory.
    recovery_bypass = not fixed_owner and (
        _confirmed_applied_config_drift() or state.get("status") == "deferred"
    )
    if not pending_is_due(state, now=now, bypass=recovery_bypass):
        return {"ok": True, "status": "not_due", "pending": bool(state.get("pending")), "revision": state.get("revision")}
    if not fixed_owner and not _inventory_and_runtime_authoritative():
        revision = int(state.get("revision") or 0)
        _defer_revision(revision)
        return {"ok": True, "status": "deferred", "pending": True, "revision": revision}
    return submit_xray_vpn_auto_reconcile(
        requested_by="runtime_convergence_scheduler",
        bypass=recovery_bypass,
        expected_revision=int(state.get("revision") or 0),
    )

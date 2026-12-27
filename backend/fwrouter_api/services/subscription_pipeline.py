from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from time import perf_counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fwrouter_api.services.provider_managed import _ProviderAppliedReceipt

from fwrouter_api.adapters.managed_components import managed_component_available
from fwrouter_api.services.logs import write_operational_log, write_technical_log
from fwrouter_api.services.mihomo_config import (
    MIHOMO_CANDIDATE_CONFIG_PATH,
    reconcile_mihomo_runtime,
    write_mihomo_candidate_config,
)
from fwrouter_api.services.mihomo_config_status import _summarize_candidate
from fwrouter_api.services.mihomo_reconcile_fingerprint import (
    _file_hash,
    current_mihomo_input_fingerprint,
    mihomo_input_unchanged,
)
from fwrouter_api.services.selector import get_vpn_auto_state, select_vpn_auto_server
from fwrouter_api.services.servers import get_routing_global_state
from fwrouter_api.services.subscription import (
    _bind_refresh_owner,
    _fixed_receipt,
    _read_subscription_native_generation,
    _refresh_owner_matches,
    _refresh_refs,
    _subscription_inventory_checkpoint_write_gate,
    _subscription_inventory_generation_gate,
    _source_id,
    _subscription_sources,
    refresh_all_subscriptions as refresh_all_subscription_inventory,
    refresh_subscription as refresh_one_subscription_inventory,
    redact_subscription_public_value,
    safe_subscription_source_labels,
    SubscriptionInventoryGenerationBlocked,
    _claim_subscription_inventory_admission,
    _promote_subscription_inventory_generation,
)


MIHOMO_IMAGE = "metacubex/mihomo:v1.19.31"
_DOCKER_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def resolve_mihomo_validator_image_id() -> str | None:
    """Resolve the locally installed validator image to an immutable ID.

    This is deliberately local-only: never pull an image as part of a
    subscription generation. Callers may use the ID to memoize validation
    only for the lifetime of one operation.
    """
    if not managed_component_available("vpn"):
        return None
    from fwrouter_api.adapters.mihomo_http import inspect_validator_image

    try:
        result = inspect_validator_image(MIHOMO_IMAGE)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None
    image_id = (result.stdout or "").strip()
    if result.returncode != 0 or not _DOCKER_IMAGE_ID_RE.fullmatch(image_id):
        return None
    return image_id

_GENERATION_RECOVERY_REASONS = frozenset({
    "ambiguous_prior_prepare", "ambiguous_prior_reload", "api_listener_unsafe",
    "auto_target_unverified", "bindings_artifact_mismatch", "committed_projection_mismatch",
    "config_identity_mismatch", "handoff_listener_unready", "loaded_identity_mismatch",
    "mounted_config_mismatch", "native_candidate_invalid", "preapply_revalidation_failed",
    "preterminal_revalidation_failed", "recovery_attempt_mismatch",
    "recovery_attempt_phase_unknown", "recovery_backup_mismatch", "recovery_backup_missing",
    "runtime_projection_readback_failed", "runtime_revalidation_failed",
    "terminal_revalidation_failed", "xray_reload_failed", "inventory_generation_not_bound",
})


def _safe_generation_recovery_reason(profile_result: dict[str, Any]) -> str | None:
    details = profile_result.get("details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if not isinstance(reason, str) or len(reason) > 100:
        return None
    if reason in _GENERATION_RECOVERY_REASONS:
        return reason
    if re.fullmatch(r"XRAY_[A-Z0-9_]{1,94}", reason):
        return reason
    # The recovery helper's fallback is type(exc).__name__, never exception text.
    if re.fullmatch(r"[A-Z][A-Za-z0-9]{0,63}(?:Error|Exception)", reason):
        return reason
    return None


def _safe_checkpoint_recovery_diagnostic(result: dict[str, Any]) -> dict[str, Any]:
    details = result.get("details") if isinstance(result.get("details"), dict) else {}
    reason = _safe_generation_recovery_reason({"details": details})
    recovery_code = result.get("error_code")
    if not isinstance(recovery_code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,95}", recovery_code):
        recovery_code = "XRAY_GENERATION_RECOVERY_FAILED"
    recovery_stage = result.get("stage")
    if not isinstance(recovery_stage, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", recovery_stage):
        recovery_stage = "generation_recovery"
    recovered = details.get("recovered")
    if not isinstance(recovered, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", recovered):
        recovered = None
    diagnostic: dict[str, Any] = {
        "error_code": recovery_code,
        "stage": recovery_stage,
        "last_good_retained": result.get("last_good_retained") is True,
    }
    if reason:
        diagnostic["reason"] = reason
    if recovered:
        diagnostic["recovered"] = recovered
    return diagnostic


def _validate_generated_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    return validate_mihomo_candidate_config()


def _write_generated_candidate() -> dict[str, Any]:
    return write_mihomo_candidate_config(include_internal_config=True)


def _public_prepared_result(prepared: dict[str, Any]) -> dict[str, Any]:
    public = dict(prepared)
    metadata = public.get("prepared_candidate_metadata")
    if isinstance(metadata, dict):
        public["prepared_candidate_metadata"] = {
            key: value for key, value in metadata.items() if not str(key).startswith("_")
        }
    candidate = public.get("candidate")
    if isinstance(candidate, dict):
        candidate_public = dict(candidate)
        for key in ("config", "_candidate_config", "rules", "handoff_assignments"):
            candidate_public.pop(key, None)
        public["candidate"] = candidate_public
    return public


def _vpn_auto_refresh_diagnostic(
    selector: dict[str, Any], state: dict[str, Any], *, expected_revision: int | None,
) -> dict[str, Any]:
    selected = str(selector.get("selected_server_id") or "")
    ids = [str(value) for value in state.get("auto_selectable_candidate_ids") or []]
    targets = dict(zip(ids, (str(value) for value in state.get("auto_selectable_candidate_target_names") or [])))
    runtime = state.get("selector_runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    expected = targets.get(selected) or selected
    actual = str(runtime.get("vpn_auto_now") or "")
    health = state.get("active_auto_health_state")
    health = health if health in ("healthy", "unhealthy", "unknown") else "unknown"
    checks = {
        "selector_ok": bool(selector.get("ok")),
        "eligible": bool(selected and selected in ids),
        "active_id_matches": bool(selected and state.get("active_auto_server_id") == selected),
        "active_valid": bool(state.get("active_auto_server_valid")),
        "readback_matches": bool(actual and actual == expected),
    }

    def fingerprint(value: str) -> str | None:
        return hashlib.sha256(value.encode()).hexdigest()[:16] if value else None

    applied_revision = selector.get("selection_revision")
    observed_revision = state.get("selection_revision")
    incarnation = state.get("runtime_incarnation")
    return {
        "failed_predicates": [name for name, passed in checks.items() if not passed],
        "target_in_runtime": bool(state.get("active_auto_target_valid")),
        "health": health,
        "expected_target_fingerprint": fingerprint(expected),
        "actual_target_fingerprint": fingerprint(actual),
        "expected_revision": expected_revision if type(expected_revision) is int else None,
        "selection_revision": applied_revision if type(applied_revision) is int else None,
        "observed_revision": observed_revision if type(observed_revision) is int else None,
        "runtime_instance_fingerprint": fingerprint(incarnation) if isinstance(incarnation, str) else None,
    }


def _vpn_auto_health_pending(
    state: dict[str, Any], *, operation_id: str | None = None, expected_revision: int | None = None,
) -> dict[str, Any] | None:
    diagnostic = _vpn_auto_refresh_diagnostic(
        {"ok": True, "selected_server_id": state.get("active_auto_server_id"), "selection_revision": expected_revision},
        state, expected_revision=expected_revision,
    )
    if (
        not diagnostic["target_in_runtime"]
        or diagnostic["health"] not in {"unknown", "unhealthy"}
        or diagnostic["failed_predicates"] != ["active_valid"]
    ):
        return None
    return {
        "ok": False,
        "triggered": False,
        "status": "pending_auto_health",
        "error_code": "VPN_AUTO_HEALTH_UNCONFIRMED",
        "error_message": "The current VPN Auto target matches runtime readback. Automatic health acceptance is pending.",
        "operation_id": operation_id,
        "selection_revision": expected_revision,
        "selection_diagnostic": diagnostic,
    }


def _maybe_select_vpn_auto_after_refresh(
    *, operation_id: str | None = None, expected_selection_revision: int | None = None,
) -> dict[str, Any]:
    from fwrouter_api.services.provider_managed import provider_selection_request
    requested_logical = provider_selection_request()
    if requested_logical:
        selector = select_vpn_auto_server(apply=True, check_on_demand=True, exclude_active=False,
            post_check=True, origin="subscription", reason="subscription_refresh_auto_select",
            candidate_server_id=requested_logical, operation_id=operation_id,
            expected_selection_revision=expected_selection_revision)
        verified = bool(selector.get("ok") and selector.get("selection_outcome") in {"selected", "noop"})
        module_deferred = selector.get("error_code") in {
            "SELECTOR_MODULE_DISABLED", "SELECTOR_MODULE_STATE_UNAVAILABLE",
        } and selector.get("selection_outcome") == "deferred"
        return {"ok": verified, "triggered": not module_deferred,
                "status": "selection_deferred" if module_deferred else ("provider_target_verified" if verified else "provider_target_unconfirmed"),
                "selector": selector, "operation_id": operation_id,
                "selection_revision": selector.get("selection_revision", expected_selection_revision),
                **({"error_code": selector["error_code"], "error_message": selector.get("error_message")}
                   if module_deferred else {})}
    routing = get_routing_global_state() or {}
    mode = str(routing.get("server_mode") or "auto").strip().lower()
    if mode == "fixed":
        fixed_id = str(routing.get("desired_fixed_server_id") or routing.get("applied_fixed_server_id") or "").strip()
        if not fixed_id:
            return {"ok": True, "triggered": False, "status": "skipped_no_fixed_target"}
        from fwrouter_api.services.logical_topology import get_logical_runtime_name
        state = get_vpn_auto_state(read_only=True)
        expected = get_logical_runtime_name(fixed_id)
        selectors = state.get("selector_runtime") if isinstance(state.get("selector_runtime"), dict) else {}
        effective = str(selectors.get("vpn_global_now") or "").strip()
        verified = bool(fixed_id and expected and effective and expected == effective)
        return {
            "ok": verified,
            "triggered": False,
            "status": "verified_fixed_target" if verified else "unconfirmed_fixed_target",
            "error_code": None if verified else "SUBSCRIPTION_FIXED_TARGET_READBACK_UNCONFIRMED",
            "error_message": None if verified else "The saved fixed logical server does not match the effective runtime target.",
            "logical_server_id": fixed_id or None,
            "expected_effective_target": expected,
            "effective_target": effective or None,
            "state": state,
        }
    if mode != "auto":
        return {
            "ok": True,
            "triggered": False,
            "status": "skipped_not_auto_mode",
            "state": get_vpn_auto_state(),
        }

    state = get_vpn_auto_state()
    if int(state.get("auto_selectable_candidates_count") or 0) <= 0:
        if not str(state.get("active_auto_server_id") or "").strip():
            return {"ok": True, "triggered": False, "status": "skipped_no_active_selection", "state": state}
        return {
            "ok": False,
            "triggered": False,
            "status": "pending_no_auto_selectable_candidates",
            "error_code": "VPN_AUTO_NO_ELIGIBLE_ALTERNATIVE",
            "error_message": "The selected VPN-auto server is unavailable and no eligible alternative can be applied.",
            "state": state,
        }

    if bool(state.get("active_auto_server_valid")):
        logical_id = str(state.get("active_auto_server_id") or "").strip()
        candidate_targets = dict(zip(
            [str(value) for value in state.get("auto_selectable_candidate_ids") or []],
            [str(value) for value in state.get("auto_selectable_candidate_target_names") or []],
        ))
        selectors = state.get("selector_runtime") if isinstance(state.get("selector_runtime"), dict) else {}
        effective = str(selectors.get("vpn_auto_now") or "").strip()
        expected = candidate_targets.get(logical_id) or logical_id
        verified = bool(logical_id and effective and effective == expected)
        return {
            "ok": verified,
            "triggered": False,
            "status": "skipped_existing_valid_active" if verified else "unconfirmed_existing_active",
            "error_code": None if verified else "VPN_AUTO_READBACK_UNCONFIRMED",
            "error_message": None if verified else "Current logical and effective VPN-auto selection do not match after runtime reconciliation.",
            "logical_server_id": logical_id or None,
            "expected_effective_target": expected or None,
            "effective_target": effective or None,
            "state": state,
        }

    pending = _vpn_auto_health_pending(
        state, operation_id=operation_id, expected_revision=expected_selection_revision,
    )
    if pending is not None:
        return pending

    selector = select_vpn_auto_server(
        apply=True,
        check_on_demand=True,
        exclude_active=bool(state.get("active_auto_server_id")),
        reason="subscription_refresh_auto_select",
        post_check=True,
        origin="subscription",
        operation_id=operation_id,
        expected_selection_revision=expected_selection_revision,
    )
    state_after = get_vpn_auto_state()
    diagnostic = _vpn_auto_refresh_diagnostic(selector, state_after, expected_revision=expected_selection_revision)
    module_deferred = selector.get("error_code") in {
        "SELECTOR_MODULE_DISABLED", "SELECTOR_MODULE_STATE_UNAVAILABLE",
    } and selector.get("selection_outcome") == "deferred"
    ready = not module_deferred and not diagnostic["failed_predicates"]
    return {
        "ok": ready,
        "triggered": not module_deferred,
        "status": "selection_deferred" if module_deferred else ("auto_selected" if ready else "pending_auto_select"),
        "error_code": selector["error_code"] if module_deferred else (None if ready else "VPN_AUTO_SELECTED_TARGET_NOT_APPLIED"),
        "error_message": selector.get("error_message") if module_deferred else (None if ready else "VPN Auto selection did not pass eligibility, readback and health verification."),
        "selector": selector,
        "operation_id": operation_id,
        "selection_revision": selector.get("selection_revision", expected_selection_revision),
        "selection_diagnostic": diagnostic,
    }


def _subscription_transition_preflight() -> dict[str, Any]:
    """Reject a refresh that would strand the persisted current target."""
    from fwrouter_api.db.connection import db_session
    with db_session() as connection:
        row = connection.execute(
            "SELECT server_mode, desired_fixed_server_id, applied_fixed_server_id, active_auto_server_id FROM routing_global_state WHERE id = 1"
        ).fetchone()
        active_ids = {
            str(item[0])
            for item in connection.execute("SELECT server_id FROM servers WHERE inventory_state = 'active'").fetchall()
        }
    routing = dict(row) if row is not None else {}
    mode = str(routing.get("server_mode") or "auto").lower()
    if mode == "fixed":
        selected = str(routing.get("desired_fixed_server_id") or routing.get("applied_fixed_server_id") or "").strip()
        if selected and selected not in active_ids:
            return {"ok": False, "stage": "preflight", "error": {"code": "SUBSCRIPTION_FIXED_TARGET_ORPHANED", "message": "The saved fixed server is no longer present in subscription inventory. The last verified runtime remains active."}}
        return {"ok": True, "mode": "fixed", "selected_server_id": selected or None}
    active_auto = str(routing.get("active_auto_server_id") or "").strip()
    if not active_auto:
        return {"ok": True, "mode": "auto", "selected_server_id": None}
    state = get_vpn_auto_state(read_only=True)
    if active_auto in active_ids and bool(state.get("active_auto_server_valid")):
        return {"ok": True, "mode": "auto", "selected_server_id": active_auto}
    from fwrouter_api.services.provider_managed import provider_selection_request

    if active_auto in active_ids and not provider_selection_request():
        pending = _vpn_auto_health_pending(state, expected_revision=state.get("selection_revision"))
        if pending is not None:
            return {
                **pending,
                "stage": "preflight",
                "last_good_retained": True,
                "error": {"code": pending["error_code"], "message": pending["error_message"]},
            }
    alternatives = [
        str(value) for value in state.get("auto_selectable_candidate_ids") or []
        if str(value) and str(value) != active_auto
    ]
    if not alternatives:
        # A manual provider switch may repair the currently selected logical
        # root when policy still owns that target but its native health has
        # failed.  The provider service marks only a PATCH+GET-confirmed,
        # revision-fenced handoff; every candidate/native proof below remains
        # mandatory.  Ordinary refreshes and automatic switches still fail
        # closed here.
        if (
            active_auto in active_ids
            and state.get("active_auto_target_valid") is True
            and state.get("active_auto_server_valid") is False
        ):
            from fwrouter_api.db.connection import db_session
            from fwrouter_api.services.provider_managed import (
                allows_explicit_unhealthy_selected_root_recovery,
            )

            with db_session() as connection:
                if allows_explicit_unhealthy_selected_root_recovery(connection, active_auto):
                    return {
                        "ok": True,
                        "mode": "auto",
                        "selected_server_id": active_auto,
                        "provider_selected_root_recovery": True,
                    }
        return {"ok": False, "stage": "preflight", "error": {"code": "VPN_AUTO_NO_ELIGIBLE_ALTERNATIVE", "message": "The selected VPN-auto server is unavailable and no eligible alternative can be applied. The last verified runtime remains active."}}
    return {"ok": True, "mode": "auto", "selected_server_id": active_auto, "alternative_count": len(alternatives)}


def _source_outcomes(refresh: dict[str, Any], *, outcome: str | None = None) -> list[dict[str, Any]]:
    state = refresh.get("state") if isinstance(refresh.get("state"), dict) else {}
    metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    labels = safe_subscription_source_labels(metadata)
    sources = _subscription_sources(metadata)
    batch = refresh.get("batch") if isinstance(refresh.get("batch"), dict) else {}
    batch_items = batch.get("items") if isinstance(batch.get("items"), list) else []
    by_ref: dict[str, dict[str, Any]] = {}
    for item in batch_items:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        ref = _source_id(str(item["url"]))
        error = item.get("error") if isinstance(item.get("error"), dict) else {}
        succeeded = bool(item.get("ok"))
        by_ref[ref] = {
            "outcome": "success" if succeeded else "failed",
            "error_code": str(error.get("code") or "") or None,
            "error_message": None if succeeded else str(redact_subscription_public_value(error.get("message") or "Source refresh failed.")),
        }
    result = []
    for source in sources:
        url = str(source.get("url") or "")
        ref = _source_id(url)
        source_result = by_ref.get(ref)
        if source_result is None:
            source_result = {"outcome": "skipped", "error_code": None, "error_message": None}
        retained = bool(source.get("used_last_good")) or source_result["outcome"] == "skipped"
        result.append({
            "source_ref": ref,
            "display_label": labels.get(ref, ""),
            **source_result,
            "retained": retained,
        })
    return result


def _subscription_intent_saved(refresh: dict[str, Any]) -> bool:
    state = refresh.get("state") if isinstance(refresh.get("state"), dict) else {}
    metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    sources = _subscription_sources(metadata)
    batch = refresh.get("batch") if isinstance(refresh.get("batch"), dict) else {}
    target = str(batch.get("targeted_source_ref") or "").strip()
    refs = {_source_id(str(source.get("url") or "")) for source in sources if source.get("url")}
    if target:
        return target in refs
    return bool(sources)


def _subscription_data_completed(refresh: dict[str, Any]) -> bool:
    return refresh.get("ok") is True and refresh.get("stage") == "inventory_synced"


def _write_subscription_terminal_event(result: dict[str, Any]) -> None:
    outcome = str(result.get("outcome") or ("success" if result.get("ok") else "failed"))
    event_type = {
        "partial": "subscription_refresh_partial",
        "failed": "subscription_refresh_failed",
        "unconfirmed": "subscription_refresh_unconfirmed",
        "no_op": "subscription_refresh_skipped",
        "success": "subscription_refresh_applied",
    }.get(outcome, "subscription_refresh_failed")
    message = {
        "partial": "Subscription refresh completed partially. See source and runtime outcomes.",
        "failed": "Subscription refresh failed before a verified runtime transition.",
        "unconfirmed": "Subscription refresh runtime outcome could not be verified.",
        "no_op": "Subscription refresh was verified with no runtime changes.",
        "success": "Subscription refresh completed after runtime verification.",
    }[outcome]
    write_operational_log(
        event_type=event_type,
        level="warning" if outcome == "partial" else "error" if outcome in {"failed", "unconfirmed"} else "info",
        message=message,
        details={
            "operation": "subscription_refresh",
            "outcome": outcome,
            "completion": result.get("completion") or ("SUCCESS" if result.get("ok") else "FAILED"),
            "inventory_synced": bool(result.get("inventory_synced")),
            "runtime_verified": bool(result.get("runtime_verified")),
            "intent_saved": bool(result.get("intent_saved")),
            "last_good_retained": bool(result.get("last_good_retained")),
            "stage": result.get("stage"),
            "error_code": (result.get("error") or {}).get("code") if isinstance(result.get("error"), dict) else None,
            "error_message": redact_subscription_public_value((result.get("error") or {}).get("message")) if isinstance(result.get("error"), dict) else None,
            "generation_recovery_reason": result.get("generation_recovery_reason"),
            "source_outcomes": result.get("source_outcomes") or [],
            "selection_diagnostic": result.get("selection_diagnostic"),
            "reconcile_pending": bool(result.get("reconcile_pending")),
            "recovery_pending": bool(result.get("recovery_pending")),
        },
    )


def _failed_before_apply(prepared: dict[str, Any]) -> dict[str, Any]:
    refresh = prepared.get("refresh") if isinstance(prepared.get("refresh"), dict) else {}
    inventory_synced = _subscription_data_completed(refresh)
    result = {
        **prepared,
        "ok": False,
        "outcome": "failed",
        "completion": "PARTIAL/DEGRADED" if inventory_synced else "FAILED",
        "inventory_synced": inventory_synced,
        "runtime_outcome": "not_applied",
        "runtime_verified": False,
        "intent_saved": _subscription_intent_saved(refresh),
        "last_good_retained": bool(prepared.get("last_good_retained")),
        "source_outcomes": _source_outcomes(refresh),
    }
    _write_subscription_terminal_event(result)
    return result


def validate_mihomo_candidate_config(
    candidate_path: str | None = None,
    *,
    image_reference: str | None = None,
) -> dict[str, Any]:
    """Validate current Mihomo candidate config with Mihomo docker image."""
    resolved_candidate_path = str(candidate_path or MIHOMO_CANDIDATE_CONFIG_PATH)

    if not managed_component_available("vpn"):
        return {
            "ok": False, "returncode": 1, "stdout_tail": "",
            "stderr_tail": "Mihomo adapter is absent.",
            "error_code": "MIHOMO_ADAPTER_UNAVAILABLE",
        }
    from fwrouter_api.adapters.mihomo_http import validate_candidate_in_container

    try:
        validation = validate_candidate_in_container(resolved_candidate_path, image_reference or MIHOMO_IMAGE)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return {
            "ok": False,
            "returncode": 1,
            "stdout_tail": "",
            "stderr_tail": "Mihomo validator failed to run.",
            "error_code": "MIHOMO_NATIVE_VALIDATOR_UNAVAILABLE",
        }

    return {
        "ok": validation.returncode == 0,
        "returncode": validation.returncode,
        "stdout_tail": validation.stdout[-1000:],
        "stderr_tail": validation.stderr[-1000:],
    }


def prepare_subscription_refresh(*, source_ref: str | None = None) -> dict[str, Any]:
    """Run staged subscription refresh without applying runtime changes.

    Pipeline:
    1. refresh provider subscription;
    2. sync server inventory into SQLite;
    3. generate Mihomo candidate config;
    4. validate candidate config;
    5. do not promote active config;
    6. do not restart Mihomo container.
    """

    started_at = perf_counter()
    from fwrouter_api.services.xray_subscription_service import (
        recover_xray_generation_checkpoint_before_inventory_refresh,
    )
    recovery = recover_xray_generation_checkpoint_before_inventory_refresh()
    if not recovery.get("ok"):
        recovery_diagnostic = _safe_checkpoint_recovery_diagnostic(recovery)
        return {
            "ok": False,
            "stage": "generation_recovery",
            "error_code": recovery_diagnostic["error_code"],
            "generation_recovery_reason": recovery_diagnostic.get("reason"),
            "generation_recovery": recovery_diagnostic,
            "recovery_pending": recovery.get("status") == "pending",
            "last_good_retained": True,
            "promoted": False,
            "container_restarted": False,
            "timings_ms": {"inventory_refresh": 0.0, "prepare_total": round((perf_counter() - started_at) * 1000, 2)},
        }
    refresh_started_at = perf_counter()
    try:
        refresh_result = (
            refresh_one_subscription_inventory(source_ref)
            if source_ref is not None
            else refresh_all_subscription_inventory()
        )
    except SubscriptionInventoryGenerationBlocked as exc:
        blocked = exc.result
        recovery_diagnostic = _safe_checkpoint_recovery_diagnostic(blocked)
        return {
            "ok": False,
            "stage": "generation_recovery",
            "error_code": recovery_diagnostic["error_code"],
            "generation_recovery_reason": recovery_diagnostic.get("reason"),
            "generation_recovery": recovery_diagnostic,
            "last_good_retained": True,
            "promoted": False,
            "container_restarted": False,
            "timings_ms": {"inventory_refresh": round((perf_counter() - refresh_started_at) * 1000, 2),
                           "prepare_total": round((perf_counter() - started_at) * 1000, 2)},
        }
    inventory_refresh_ms = round((perf_counter() - refresh_started_at) * 1000, 2)

    if not refresh_result["ok"]:
        return {
            "ok": False,
            "stage": refresh_result.get("stage"),
            "refresh": refresh_result,
            "candidate": None,
            "config_validation": None,
            "promoted": False,
            "container_restarted": False,
            "error": refresh_result.get("error"),
            "timings_ms": {
                "inventory_refresh": inventory_refresh_ms,
                "prepare_total": round((perf_counter() - started_at) * 1000, 2),
            },
        }

    input_fingerprint = current_mihomo_input_fingerprint()
    if mihomo_input_unchanged(input_fingerprint):
        return {
            "ok": True,
            "stage": "already_current",
            "refresh": refresh_result,
            "candidate": {"skipped": True, "reason": "input_fingerprint_unchanged"},
            "config_validation": {"ok": True, "skipped": True, "reason": "input_fingerprint_unchanged"},
            "prepared_candidate_metadata": None,
            "promoted": False,
            "container_restarted": False,
            "error": None,
            "timings_ms": {
                "inventory_refresh": inventory_refresh_ms,
                "prepare_total": round((perf_counter() - started_at) * 1000, 2),
            },
        }

    candidate_started_at = perf_counter()
    candidate_internal = _write_generated_candidate()
    config_validation = _validate_generated_candidate(candidate_internal)
    candidate = _summarize_candidate(candidate_internal)
    candidate_prepare_ms = round((perf_counter() - candidate_started_at) * 1000, 2)

    if not config_validation["ok"]:
        return {
            "ok": False,
            "stage": "config_validation",
            "refresh": refresh_result,
            "candidate": candidate,
            "config_validation": config_validation,
            "prepared_candidate_metadata": None,
            "promoted": False,
            "container_restarted": False,
            "error": {
                "code": "MIHOMO_CONFIG_VALIDATION_FAILED",
                "message": "Generated Mihomo candidate config failed validation.",
            },
            "timings_ms": {
                "inventory_refresh": inventory_refresh_ms,
                "candidate_prepare_validation": candidate_prepare_ms,
                "prepare_total": round((perf_counter() - started_at) * 1000, 2),
            },
        }

    return {
        "ok": True,
        "stage": "candidate_validated",
        "refresh": refresh_result,
        "candidate": candidate,
        "config_validation": config_validation,
        "prepared_candidate_metadata": {
            "input_fingerprint_hash": input_fingerprint.get("hash"),
            "input_fingerprint_version": input_fingerprint.get("version"),
            "candidate_file_hash": _file_hash(candidate.get("candidate_path") or MIHOMO_CANDIDATE_CONFIG_PATH),
            "docker_validation_ok": bool(config_validation.get("ok")),
            "_candidate_config": candidate_internal.get("_candidate_config"),
        },
        "promoted": False,
        "container_restarted": False,
        "error": None,
        "timings_ms": {
            "inventory_refresh": inventory_refresh_ms,
            "candidate_prepare_validation": candidate_prepare_ms,
            "prepare_total": round((perf_counter() - started_at) * 1000, 2),
        },
    }


def _apply_prepared_subscription_refresh_under_xray_guard(
    prepared: dict[str, Any], *, inventory_admission: Any = None,
) -> dict[str, Any]:
    """Reconcile Mihomo runtime after a prepared subscription inventory refresh."""

    started_at = perf_counter()
    public_prepared = _public_prepared_result(prepared)
    from fwrouter_api.services.xray_runtime_state import _module_state
    xray_module = _module_state("xray") or {}
    staged_xray_first = (
        str(xray_module.get("desired_state") or "") == "enabled"
        and str(xray_module.get("lifecycle_mode") or "") == "managed"
    )
    refresh = prepared.get("refresh") or {}
    inventory_synced = _subscription_data_completed(refresh)
    fixed = getattr(inventory_admission, "fixed", None)
    if getattr(inventory_admission, "refresh_refs", None) is not None and (
        (fixed and not staged_xray_first) or not _subscription_inventory_generation_gate(inventory_admission).get("ok")
    ):
        if fixed:
            return _fixed_unverified({**public_prepared, "inventory_synced": inventory_synced}, "preflight")
        code = "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"
        failed = {
            **public_prepared,
            "ok": False,
            "stage": "preflight",
            "outcome": "partial" if inventory_synced else "failed",
            "completion": "PARTIAL/DEGRADED" if inventory_synced else "FAILED",
            "inventory_synced": inventory_synced,
            "runtime_outcome": "not_applied",
            "runtime_verified": False,
            "intent_saved": _subscription_intent_saved(refresh),
            "source_outcomes": _source_outcomes(refresh),
            "reconcile_pending": False,
            "recovery_pending": False,
            "promoted": False,
            "container_restarted": False,
            "applied": False,
            "error_code": code,
            "error": {"code": code, "message": "Inventory generation could not be verified before runtime apply."},
        }
        _write_subscription_terminal_event(failed)
        return failed
    transition_preflight = _subscription_transition_preflight()
    if not transition_preflight.get("ok"):
        failed = {
            **public_prepared,
            "ok": False,
            "stage": "preflight",
            "outcome": "partial" if inventory_synced else "failed",
            "completion": "PARTIAL/DEGRADED" if inventory_synced else "FAILED",
            "inventory_synced": inventory_synced,
            "runtime_outcome": "not_applied",
            "runtime_verified": False,
            "intent_saved": bool(prepared.get("refresh", {}).get("state")),
            "last_good_retained": bool(transition_preflight.get("last_good_retained")),
            "selection_diagnostic": transition_preflight.get("selection_diagnostic"),
            "reconcile_pending": transition_preflight.get("status") == "pending_auto_health",
            "source_outcomes": _source_outcomes(prepared.get("refresh") or {}),
            "promoted": False,
            "container_restarted": False,
            "applied": False,
            "error": transition_preflight.get("error"),
        }
        if fixed:
            return _fixed_unverified(failed, "preflight")
        _write_subscription_terminal_event(failed)
        return failed
    xray_vpn_auto_reconcile: dict[str, Any] | None = None
    xray_profile_reconcile: dict[str, Any] | None = None
    xray_reconcile_ms: float | None = None
    nonstaged_selection: dict[str, Any] = {}
    selection_before: dict[str, Any] | None = None
    selection_after: dict[str, Any] | None = None

    scope_lost = False

    def select_if_current(**kwargs: Any) -> dict[str, Any]:
        nonlocal scope_lost
        # Probes run outside the writer. Recheck before any selector or TTL side effect.
        if scope_lost or (getattr(inventory_admission, "refresh_refs", None) is not None
                and not _subscription_inventory_generation_gate(inventory_admission).get("ok")):
            scope_lost = True
            return {"ok": False, "triggered": False, "error_code": "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"}
        return _maybe_select_vpn_auto_after_refresh(**kwargs)

    def verify_nonstaged_selection(*, operation_id: str, expected_selection_revision: int) -> dict[str, Any]:
        nonlocal nonstaged_selection, selection_before, selection_after
        from fwrouter_api.services.xray_subscription_service import _capture_generation_auto_selection
        selection_before = _capture_generation_auto_selection()
        try:
            nonstaged_selection = select_if_current(
                operation_id=operation_id, expected_selection_revision=expected_selection_revision,
            )
        finally:
            selection_after = _capture_generation_auto_selection()
        if isinstance(nonstaged_selection, dict):
            nonstaged_selection.setdefault("operation_id", operation_id)
            nonstaged_selection.setdefault("selection_revision", expected_selection_revision)
        if nonstaged_selection.get("ok", True):
            from fwrouter_api.services.provider_managed import verify_provider_handoff_for_apply
            verification = verify_provider_handoff_for_apply(prepared, operation_id=operation_id)
            if not verification.get("ok"):
                nonstaged_selection = {
                    **verification,
                    # Preserve the explicit owned Core commit even when the
                    # later provider-material verification fails.
                    "operation_id": nonstaged_selection.get("operation_id", operation_id),
                    "selection_revision": nonstaged_selection.get("selection_revision", expected_selection_revision),
                }
        return nonstaged_selection

    def restore_nonstaged_selection() -> bool:
        if not selection_before or not selection_after:
            return False
        from fwrouter_api.services.xray_subscription_service import _restore_generation_auto_selection
        return _restore_generation_auto_selection(
            before=selection_before, after=selection_after,
            operation_id=str(nonstaged_selection.get("operation_id") or "") or None,
        )

    if staged_xray_first:
        xray_started_at = perf_counter()
        prepublication_selection: dict[str, Any] = {}

        def verify_selection_before_publication(*, operation_id: str, expected_selection_revision: int) -> dict[str, Any]:
            nonlocal prepublication_selection
            if fixed:
                from fwrouter_api.services.xray_generation_observation import verify_generation_selection
                if (not isinstance(operation_id, str) or not operation_id.strip() or fixed.observed
                        or type(expected_selection_revision) is not int
                        or expected_selection_revision != fixed.selection_revision
                        or not _subscription_inventory_generation_gate(inventory_admission).get("ok")):
                    return {"ok": False, "error_code": "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"}
                verified = verify_generation_selection({"routing": dict(fixed.routing)})
                prepublication_selection = {
                    **verified, "triggered": False, "operation_id": operation_id,
                    "selection_revision": expected_selection_revision,
                    "status": "verified_fixed_target" if verified.get("ok") else "unconfirmed_fixed_target",
                }
            else:
                prepublication_selection = select_if_current(
                    operation_id=operation_id, expected_selection_revision=expected_selection_revision,
                )
                if isinstance(prepublication_selection, dict):
                    prepublication_selection.setdefault("operation_id", operation_id)
                    prepublication_selection.setdefault("selection_revision", expected_selection_revision)
            if prepublication_selection.get("ok", True):
                from fwrouter_api.services.provider_managed import verify_provider_handoff_for_apply
                verification = verify_provider_handoff_for_apply(prepared, operation_id=operation_id)
                if not verification.get("ok"):
                    prepublication_selection = {
                        **verification,
                        "operation_id": prepublication_selection.get("operation_id", operation_id),
                        "selection_revision": prepublication_selection.get("selection_revision", expected_selection_revision),
                    }
            if fixed and prepublication_selection.get("ok") is True:
                fixed.observed["selection"] = json.dumps(prepublication_selection, sort_keys=True)
            return prepublication_selection

        xray_vpn_auto_reconcile, xray_profile_reconcile = (
            _reconcile_xray_after_authoritative_inventory_refresh(
                prepared,
                verification_callback=verify_selection_before_publication,
                inventory_admission=inventory_admission,
            )
        )
        xray_reconcile_ms = round((perf_counter() - xray_started_at) * 1000, 2)
        if not bool(xray_vpn_auto_reconcile.get("ok", True)) or not bool(xray_profile_reconcile.get("ok", True)):
            generation_recovery_reason = _safe_generation_recovery_reason(xray_profile_reconcile)
            recovery_result = xray_profile_reconcile.get("generation_recovery")
            reconcile = {
                "ok": False,
                "stage": "xray_generation",
                "error_code": xray_profile_reconcile.get("error_code") or xray_vpn_auto_reconcile.get("error_code"),
                "error_message": xray_profile_reconcile.get("error_message") or xray_vpn_auto_reconcile.get("error_message"),
                "generation_recovery_reason": generation_recovery_reason,
                "recovery_pending": (
                    xray_profile_reconcile.get("status") == "pending"
                    or (isinstance(recovery_result, dict) and not recovery_result.get("ok"))
                ),
                "selection_diagnostic": (prepublication_selection or {}).get("selection_diagnostic"),
            }
        else:
            # The staged generation has already applied and read back the exact
            # validated candidates. Do not open a second uncheckpointed apply.
            reconcile = {
                "ok": True,
                "reconcile_action": "staged_generation_verified",
                "reconcile_reason": "xray_generation_committed",
                "promoted": {"promoted": False, "error_code": None},
                "container": {"action": "none", "ok": True},
            }
    else:
        reconcile = None
    initial_reconcile_started_at = perf_counter()
    if reconcile is None:
        prepared_metadata = prepared.get("prepared_candidate_metadata")
        reconcile = (
            reconcile_mihomo_runtime(prepared_candidate_metadata=prepared_metadata, verification_callback=verify_nonstaged_selection, _inventory_admission=inventory_admission)
            if prepared_metadata
            else reconcile_mihomo_runtime(verification_callback=verify_nonstaged_selection, _inventory_admission=inventory_admission)
        )
    initial_reconcile_ms = round((perf_counter() - initial_reconcile_started_at) * 1000, 2)
    mihomo_recovery_checkpoint = reconcile.pop("_recovery_checkpoint", None)
    promoted = bool((reconcile.get("promoted") or {}).get("promoted"))
    container_action = str((reconcile.get("container") or {}).get("action") or "none")
    container_restarted = container_action not in {"", "none"}
    reconcile_reason = str(reconcile.get("reconcile_reason") or "")
    reconcile_action = str(reconcile.get("reconcile_action") or "none")

    if reconcile.get("ok"):
        selector_started_at = perf_counter()
        if fixed and not prepublication_selection.get("ok"):
            return _fixed_unverified({**public_prepared, "inventory_synced": inventory_synced}, "selection_verification")
        auto_select = (
            prepublication_selection
            if staged_xray_first and prepublication_selection
            else nonstaged_selection
            if nonstaged_selection
            else select_if_current()
        )
        if scope_lost:
            return _fixed_unverified(
                {**public_prepared, "inventory_synced": inventory_synced}, "selection_verification",
                reconcile_pending=False, recovery_pending=False,
            )
        selector_ms = round((perf_counter() - selector_started_at) * 1000, 2)
        if xray_vpn_auto_reconcile is None or xray_profile_reconcile is None:
            xray_started_at = perf_counter()
            xray_vpn_auto_reconcile, xray_profile_reconcile = (
                _reconcile_xray_after_authoritative_inventory_refresh(
                    prepared, inventory_admission=inventory_admission,
                )
            )
            xray_reconcile_ms = round((perf_counter() - xray_started_at) * 1000, 2)
        xray_ok = bool(xray_vpn_auto_reconcile.get("ok", True)) and bool(
            xray_profile_reconcile.get("ok", True)
        )
        final_reconcile: dict[str, Any] | None = None
        public_profile_promote: dict[str, Any] | None = None
        if xray_ok and not staged_xray_first and str(xray_profile_reconcile.get("status") or "") == "success":
            # The first Mihomo pass intentionally retains last-good Xray
            # handoffs. Once Xray has converged, regenerate from its applied
            # binding state to remove obsolete listeners before publishing the
            # new public profile.
            final_reconcile_started_at = perf_counter()
            final_reconcile = reconcile_mihomo_runtime(_inventory_admission=inventory_admission)
            final_reconcile_ms = round((perf_counter() - final_reconcile_started_at) * 1000, 2)
            xray_ok = bool(final_reconcile.get("ok"))
            if xray_ok:
                from fwrouter_api.services.subscription_profiles import (
                    list_desired_subscription_xray_clients,
                    promote_runtime_verified_subscription_nodes,
                )

                public_profile_promote = promote_runtime_verified_subscription_nodes(
                    list_desired_subscription_xray_clients()
                )
        else:
            final_reconcile_ms = None
        generation_apply = xray_profile_reconcile.get("generation_apply") if isinstance(xray_profile_reconcile.get("generation_apply"), dict) else {}
        generation_changed = any(
            str((generation_apply.get(key) or {}).get("stage") or "") == "applied"
            for key in ("transition_mihomo", "xray", "final_mihomo")
        ) or bool(generation_apply.get("public_snapshots_changed"))
        if staged_xray_first and public_profile_promote is None:
            public_profile_promote = xray_profile_reconcile.get("public_profile_promote")
        if staged_xray_first:
            promoted = promoted or generation_changed
            generation_mihomo_restarted = any(
                str(
                    ((generation_apply.get(key) or {}).get("container") or {}).get("action")
                    or "none"
                )
                not in {"", "none"}
                for key in ("transition_mihomo", "final_mihomo")
            )
            container_restarted = container_restarted or generation_mihomo_restarted
        timings_ms = {
            "initial_runtime_reconcile": initial_reconcile_ms,
            "selector": selector_ms,
            "xray_reconcile_materialization": xray_reconcile_ms,
            "final_mihomo_reconcile": final_reconcile_ms,
            "apply_total": round((perf_counter() - started_at) * 1000, 2),
        }
        selector_result = auto_select.get("selector") if isinstance(auto_select.get("selector"), dict) else {}
        auto_transition = selector_result.get("auto_transition") if isinstance(selector_result.get("auto_transition"), dict) else {}
        effective_route = selector_result.get("effective_route") if isinstance(selector_result.get("effective_route"), dict) else {}
        selection_changed = bool(
            auto_transition.get("changed")
            or effective_route.get("changed")
            or selector_result.get("changed")
        )
        runtime_changed = promoted or container_restarted or generation_changed or selection_changed
        runtime_verified = bool(auto_select.get("ok", True) and xray_ok)
        result = {
            **public_prepared,
            "ok": runtime_verified,
            "stage": (
                "verify"
                if not runtime_verified
                else "applied" if runtime_changed else "already_current"
            ),
            "outcome": (
                "unconfirmed" if not runtime_verified
                else "partial" if int(((prepared.get("refresh") or {}).get("batch") or {}).get("errors") or 0) > 0
                else "no_op" if not runtime_changed
                else "success"
            ),
            "runtime_verified": runtime_verified,
            "intent_saved": _subscription_intent_saved(prepared.get("refresh") or {}),
            "last_good_retained": (
                any(item.get("retained") for item in _source_outcomes(prepared.get("refresh") or {}))
                or (not runtime_changed and runtime_verified)
            ),
            "source_outcomes": _source_outcomes(prepared.get("refresh") or {}),
            "reconcile": reconcile,
            "promoted": promoted,
            "container_restarted": container_restarted,
            "applied": runtime_changed and runtime_verified,
            "update_available": runtime_changed,
            "reconcile_action": reconcile_action,
            "reconcile_reason": reconcile_reason,
            "auto_select": auto_select,
            "xray_vpn_auto_reconcile": xray_vpn_auto_reconcile,
            "xray_profile_reconcile": xray_profile_reconcile,
            "final_mihomo_reconcile": final_reconcile,
            "public_profile_promote": public_profile_promote,
            "timings_ms": {**(prepared.get("timings_ms") or {}), **timings_ms},
            "error": (
                None
                if runtime_verified
                else {
                    "code": (
                        (auto_select.get("error_code") or "VPN_AUTO_AUTOSELECT_FAILED")
                        if not auto_select.get("ok", True)
                        else (
                            (final_reconcile or {}).get("promoted", {}).get("error_code")
                            or (final_reconcile or {}).get("container", {}).get("error_code")
                            or xray_vpn_auto_reconcile.get("error_code")
                            or xray_profile_reconcile.get("error_code")
                        )
                        or "XRAY_SUBSCRIPTION_PROFILE_RECONCILE_FAILED"
                    ),
                    "message": (
                        (auto_select.get("error_message") or "Subscription refresh completed, but VPN Auto could not verify the active target.")
                        if not auto_select.get("ok", True)
                        else (
                            (final_reconcile or {}).get("promoted", {}).get("error_message")
                            or (final_reconcile or {}).get("container", {}).get("error_message")
                            or xray_vpn_auto_reconcile.get("error_message")
                            or xray_profile_reconcile.get("error_message")
                            or "Subscription refresh completed, but Xray public profile runtime did not converge."
                        )
                    ),
                }
            ),
        }
        if result.get("runtime_verified") and not fixed:
            from fwrouter_api.services.provider_managed import record_provider_applied
            record_provider_applied(prepared)
        result["inventory_synced"] = inventory_synced
        result["selection_diagnostic"] = auto_select.get("selection_diagnostic")
        if inventory_synced and not result["runtime_verified"]:
            result["outcome"] = "partial"
            result["reconcile_pending"] = True
        result["runtime_outcome"] = "verified" if result["runtime_verified"] else "unverified"
        if result["ok"] and result["outcome"] != "partial":
            result["completion"] = "SUCCESS"
        elif result["inventory_synced"]:
            result["completion"] = "PARTIAL/DEGRADED"
        else:
            result["completion"] = "FAILED"
        if not fixed:
            _write_applied_refresh_event(result)
        return result

    auto_generation_lost = scope_lost and not fixed
    error_code = "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED" if auto_generation_lost else str(
        reconcile.get("error_code")
        or ((reconcile.get("verification_callback_result") or {}).get("error_code") if isinstance(reconcile.get("verification_callback_result"), dict) else None)
        or (reconcile.get("promoted") or {}).get("error_code")
        or (reconcile.get("container") or {}).get("error_code")
        or "SUBSCRIPTION_RUNTIME_RECONCILE_FAILED"
    )
    error_message = "Inventory generation could not be confirmed during verification." if auto_generation_lost else str(
        reconcile.get("error_message")
        or ((reconcile.get("verification_callback_result") or {}).get("error_message") if isinstance(reconcile.get("verification_callback_result"), dict) else None)
        or (reconcile.get("promoted") or {}).get("error_message")
        or (reconcile.get("container") or {}).get("error_message")
        or "Subscription refresh failed while applying Mihomo runtime changes."
    )
    generation_recovery_reason = reconcile.get("generation_recovery_reason")
    late_recovery = None
    if not staged_xray_first:
        generation_recovery = reconcile.get("generation_recovery")
        if isinstance(generation_recovery, dict):
            late_recovery = dict(generation_recovery)
        elif mihomo_recovery_checkpoint:
            from fwrouter_api.services.mihomo_reconcile import restore_mihomo_reconcile_checkpoint
            late_recovery = restore_mihomo_reconcile_checkpoint(
                mihomo_recovery_checkpoint,
                expected_revision=mihomo_recovery_checkpoint.get("expected_selection_revision"),
                operation_id=mihomo_recovery_checkpoint.get("operation_id"),
            )
        if selection_before and selection_after and not scope_lost:
            selection_restored = restore_nonstaged_selection()
            from fwrouter_api.services.xray_subscription_service import _verify_generation_selection_readback
            selection_readback = _verify_generation_selection_readback(selection_before) if selection_restored else {"ok": False}
            if late_recovery is None:
                late_recovery = {"ok": bool(selection_restored and selection_readback.get("ok")), "runtime_unchanged": True}
            else:
                late_recovery["ok"] = bool(late_recovery.get("ok") and selection_restored and selection_readback.get("ok"))
            late_recovery["selection_restored"] = selection_restored
            late_recovery["selection_readback"] = selection_readback
    selection_diagnostic = reconcile.get("selection_diagnostic") or nonstaged_selection.get("selection_diagnostic")
    callback_result = reconcile.get("verification_callback_result")
    recovery_unconfirmed = late_recovery is not None and not late_recovery.get("ok")
    callback_unconfirmed = (
        isinstance(callback_result, dict) and not callback_result.get("ok")
        and not reconcile.get("last_good_retained")
    )
    result = {
        **public_prepared,
        "ok": False,
        "inventory_synced": inventory_synced,
        "completion": "PARTIAL/DEGRADED" if inventory_synced else "FAILED",
        "runtime_outcome": "unverified",
        "recovery_pending": bool(reconcile.get("recovery_pending")) or recovery_unconfirmed,
        "reconcile_pending": inventory_synced and not auto_generation_lost,
        "selection_diagnostic": selection_diagnostic,
        "outcome": (
            "partial" if inventory_synced else "unconfirmed"
            if recovery_unconfirmed or callback_unconfirmed else "failed"
        ),
        "runtime_verified": False,
        "intent_saved": _subscription_intent_saved(prepared.get("refresh") or {}),
        "last_good_retained": bool(late_recovery.get("ok")) if late_recovery is not None else bool(reconcile.get("last_good_retained")) or bool((xray_profile_reconcile or {}).get("last_good_retained")),
        "source_outcomes": _source_outcomes(prepared.get("refresh") or {}),
        "stage": "xray_generation" if reconcile.get("stage") == "xray_generation" else "apply_runtime",
        "reconcile": reconcile,
        "promoted": promoted,
        "container_restarted": container_restarted,
        "applied": False,
        "update_available": True,
        "reconcile_action": reconcile_action,
        "reconcile_reason": reconcile_reason,
        "generation_recovery_reason": generation_recovery_reason,
        "error": {
            "code": error_code,
            "message": error_message,
            "generation_recovery_reason": generation_recovery_reason,
        },
        "timings_ms": {
            **(prepared.get("timings_ms") or {}),
            "initial_runtime_reconcile": initial_reconcile_ms,
            "apply_total": round((perf_counter() - started_at) * 1000, 2),
        },
    }
    _write_subscription_terminal_event(result)
    write_technical_log(
        component="subscription",
        event_type="subscription_refresh_apply_failed",
        level="warning",
        message="Subscription refresh failed while reconciling Mihomo runtime.",
        details={
            "stage": result["stage"],
            "error": result["error"],
            "reconcile_action": reconcile_action,
            "reconcile_reason": reconcile_reason,
            "timings_ms": result.get("timings_ms"),
        },
    )
    return result


def _fixed_unverified(
    result: dict[str, Any], stage: str, *, reconcile_pending: bool = True, recovery_pending: bool = True,
) -> dict[str, Any]:
    code = "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED"
    status = "pending" if reconcile_pending or recovery_pending else "failed"
    result.update(ok=False, status=status, stage=stage, outcome="partial", completion="PARTIAL/DEGRADED",
                  applied=False, runtime_verified=False, runtime_outcome="unverified",
                  reconcile_pending=reconcile_pending, recovery_pending=recovery_pending, last_good_retained=False,
                  error_code=code, error={"code": code, "message": "Fixed publication could not be verified."})
    _write_subscription_terminal_event(result)
    write_technical_log(component="subscription", event_type="subscription_refresh_partial", level="warning",
                        message=result["error"]["message"], details={"stage": stage, "error_code": code})
    return result


def _confirm_fixed_publication(
    prepared: dict[str, Any], result: dict[str, Any], admission: Any,
    *, provider_receipts: tuple[_ProviderAppliedReceipt, ...] = (),
) -> bool:
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.bootstrap import _has_completed_staged_xray_publication
    from fwrouter_api.services.provider_managed import ProviderError, record_provider_applied, record_verified_provider_material

    profile = result.get("xray_profile_reconcile") or {}
    observed = admission.fixed.observed
    promotion = profile.get("inventory_generation_promotion")
    if (not _has_completed_staged_xray_publication(profile)
            or (result.get("xray_vpn_auto_reconcile") or {}).get("status") != "success"
            or not observed.get("selection")
            or observed["selection"] != json.dumps(profile.get("pre_publication_verification"), sort_keys=True)
            or not isinstance(promotion, dict) or json.dumps(promotion, sort_keys=True) != observed.get("promotion")
            or promotion.get("ok") is not True or promotion.get("digest") != admission.digest
            or promotion.get("revision") != admission.revision):
        return False
    try:
        with xray_writer_guard(timeout_seconds=5.0):
            if json.dumps(_fixed_receipt(admission.fixed), sort_keys=True) != observed.get("receipt"):
                return False
            gate = _subscription_inventory_checkpoint_write_gate()
            with db_session() as connection:
                marker = _read_subscription_native_generation(connection)
                if (gate.get("ok") is not True or gate.get("status") != "clear"
                        or marker["status"] != "verified" or json.dumps(marker, sort_keys=True) != observed.get("marker")
                        or _refresh_refs(prepared) != admission.refresh_refs
                        or not _refresh_owner_matches(connection, admission)):
                    return False
            record_provider_applied(prepared)
            record_verified_provider_material(provider_receipts, promotion)
    except (OSError, ProviderError, RuntimeError, ValueError, sqlite3.Error):
        return False
    result["inventory_generation_promotion"] = promotion
    return True


def _write_applied_refresh_event(result: dict[str, Any]) -> None:
    event_type = ("subscription_refresh_partial" if result["outcome"] == "partial" else "subscription_refresh_applied" if result["applied"] else "subscription_refresh_skipped")
    message = (
        "Subscription refresh completed with provider errors; retained last-good source inventory was applied and runtime verified."
        if result["outcome"] == "partial"
        else "Subscription refresh downloaded new data and reconciled Mihomo runtime."
        if result["applied"]
        else "Subscription refresh completed with no runtime changes after verification."
    )
    _write_subscription_terminal_event(result)
    write_technical_log(
        component="subscription",
        event_type=event_type,
        level="warning" if result["outcome"] == "partial" else "info" if result["ok"] else "error",
        message=message,
        details={
            "stage": result["stage"],
            "applied": result["applied"],
            "reconcile_action": result["reconcile_action"],
            "reconcile_reason": result["reconcile_reason"],
            "error": result.get("error"),
            "timings_ms": result.get("timings_ms"),
        },
    )


def apply_prepared_subscription_refresh(prepared: dict[str, Any]) -> dict[str, Any]:
    """Apply a prepared inventory without holding the writer guard during probes."""

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.xray_vpn_auto_pending import (
        _has_completed_staged_xray_publication,
        _pending_fixed_owner,
        _verified_promotion_counts,
        clear_pending_revision_after_success,
        get_xray_vpn_auto_pending_state,
    )

    try:
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        with xray_writer_guard(timeout_seconds=5.0):
            # Inventory sync advances the marker revision even when a provider
            # refresh returns the same canonical digest. Allow the normal
            # promotion owner to re-publish that exact verified revision and
            # attach fresh native proof when available; unlike explicit
            # proof-only admission, this remains an optional evidence capture.
            inventory_admission = _claim_subscription_inventory_admission(
                allow_verified_publication=True,
            )
            inventory_admission = _bind_refresh_owner(inventory_admission, prepared)
    except SubscriptionInventoryGenerationBlocked as exc:
        blocked = {
            **_public_prepared_result(prepared),
            "ok": False,
            "status": "pending",
            "stage": "inventory_generation_admission",
            "completion": "PARTIAL/DEGRADED" if _subscription_data_completed(prepared.get("refresh") or {}) else "FAILED",
            "inventory_synced": _subscription_data_completed(prepared.get("refresh") or {}),
            "runtime_outcome": "not_applied",
            "runtime_verified": False,
            "recovery_pending": True,
            "error_code": "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED",
            "error": {"code": "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED",
                      "message": str(exc.result.get("reason") or "Verified inventory generation is unavailable.")},
            "last_good_retained": True,
            "inventory_generation": exc.result,
        }
        if str(exc.result.get("reason")).startswith("fixed_"):
            return _fixed_unverified(blocked, "inventory_generation_admission")
        _write_subscription_terminal_event(blocked)
        return blocked
    pending = get_xray_vpn_auto_pending_state()
    revision = (
        pending.get("revision")
        if pending.get("pending") and not _pending_fixed_owner(pending)
        and type(pending.get("revision")) is int and pending["revision"] > 0 else None
    )
    from fwrouter_api.services.provider_managed import collect_provider_applied_receipts, record_verified_provider_material

    with collect_provider_applied_receipts(inventory_admission) as provider_receipts:
        result = _apply_prepared_subscription_refresh_under_xray_guard(
            prepared, inventory_admission=inventory_admission,
        )
    xray_profile_result = result.get("xray_profile_reconcile")
    xray_skipped_safely = bool(
        isinstance(xray_profile_result, dict)
        and xray_profile_result.get("status") == "skipped"
        and xray_profile_result.get("reason") == "xray_module_disabled"
    )
    xray_profile_proven = bool(
        isinstance(xray_profile_result, dict) and xray_profile_result.get("ok")
    )
    publication_complete = bool(
        result.get("ok")
        and result.get("runtime_verified")
        and isinstance(result.get("xray_vpn_auto_reconcile"), dict)
        and (xray_profile_proven or xray_skipped_safely)
        and (result.get("public_profile_promote") is None
             or isinstance(result.get("public_profile_promote"), dict))
    )
    if getattr(inventory_admission, "fixed", None):
        if result.get("ok"):  # Failed staged work has already emitted its terminal outcome.
            if not publication_complete or not _confirm_fixed_publication(
                prepared, result, inventory_admission, provider_receipts=tuple(provider_receipts),
            ):
                return _fixed_unverified(result, "inventory_generation_promotion")
            _write_applied_refresh_event(result)
        return result
    if publication_complete and inventory_admission is not None:
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        with xray_writer_guard(timeout_seconds=5.0):
            promotion = _promote_subscription_inventory_generation(inventory_admission)
            if promotion.get("ok") is True:
                record_verified_provider_material(tuple(provider_receipts), promotion)
        result["inventory_generation_promotion"] = promotion
        if not promotion.get("ok"):
            result.update({
                "ok": False,
                "status": "pending",
                "stage": "inventory_generation_promotion",
                "completion": "PARTIAL/DEGRADED",
                "recovery_pending": True,
                "error_code": "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED",
                "last_good_retained": True,
            })
            publication_complete = False
    auto = result.get("xray_vpn_auto_reconcile")
    final_mihomo = result.get("final_mihomo_reconcile")
    promoted = result.get("public_profile_promote")
    pending_lane_complete = bool(
        revision is not None and publication_complete
        and result.get("ok") is True and result.get("runtime_verified") is True
        and isinstance(auto, dict) and auto.get("ok") is True and auto.get("status") == "success"
        and isinstance(xray_profile_result, dict) and xray_profile_result.get("ok") is True
        and xray_profile_result.get("status") == "success" and _verified_promotion_counts(promoted)
        and (
            (isinstance(final_mihomo, dict) and final_mihomo.get("ok") is True)
            or (final_mihomo is None and _has_completed_staged_xray_publication(xray_profile_result)
                and promoted == xray_profile_result["public_profile_promote"])
        )
    )
    if pending_lane_complete:
        with xray_writer_guard(timeout_seconds=5.0):
            result["pending_revision_cleared"] = clear_pending_revision_after_success(revision)
    return result


def _reconcile_xray_subscription_profiles_after_refresh(
    *,
    promote_public_profile: bool = True,
    verification_callback: Any = None,
    inventory_admission: Any = None,
) -> dict[str, Any]:
    """Keep public VLESS profile identities converged after server inventory changes."""

    try:
        from fwrouter_api.services.xray_runtime_state import _module_state
        from fwrouter_api.services.xray_subscription_service import (
            reconcile_xray_subscription_profile_nodes,
        )

        module = _module_state("xray") or {}
        if str(module.get("desired_state") or "") != "enabled":
            return {
                "ok": True,
                "status": "skipped",
                "reason": "xray_module_disabled",
                "nodes_count": 0,
            }
        return reconcile_xray_subscription_profile_nodes(
            requested_by="subscription-refresh",
            promote_public_profile=promote_public_profile,
            verification_callback=verification_callback,
            _inventory_admission=inventory_admission,
        )
    except Exception as exc:  # pragma: no cover - defensive runtime path
        return {
            "ok": False,
            "status": "failed",
            "stage": "xray_profile_reconcile",
            "error_code": "XRAY_SUBSCRIPTION_PROFILE_RECONCILE_EXCEPTION",
            "error_message": str(exc),
        }


def _reconcile_xray_after_authoritative_inventory_refresh(
    prepared: dict[str, Any],
    *,
    verification_callback: Any = None,
    inventory_admission: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reconcile generated vpn-auto identities only after a successful refresh.

    The first-pass inventory refresh can be partial: failed providers retain
    their last-good inventory. The refresh result's ``ok`` flag means at least
    one provider completed successfully, while all-provider failures return
    false and must never drive generated-client pruning.
    """

    refresh = prepared.get("refresh") if isinstance(prepared.get("refresh"), dict) else {}
    if prepared.get("ok") is not True or refresh.get("ok") is not True:
        if getattr(inventory_admission, "fixed", None):
            failed = {"ok": False, "status": "pending", "error_code": "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"}
            return failed, failed
        skipped = {
            "ok": True,
            "status": "skipped",
            "reason": "inventory_refresh_not_authoritative",
            "created_count": 0,
            "deleted_count": 0,
        }
        return skipped, _reconcile_xray_subscription_profiles_after_refresh(
            promote_public_profile=True,
            inventory_admission=inventory_admission,
        )

    try:
        from fwrouter_api.services.xray_runtime_state import _module_state
        from fwrouter_api.services.xray_subscription_service import (
            reconcile_xray_vpn_auto_subscription,
        )

        module = _module_state("xray") or {}
        if (
            str(module.get("desired_state") or "") != "enabled"
            or str(module.get("lifecycle_mode") or "") != "managed"
        ):
            if getattr(inventory_admission, "fixed", None):
                failed = {"ok": False, "status": "pending", "error_code": "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"}
                return failed, failed
            skipped = {
                "ok": True,
                "status": "skipped",
                "reason": "managed_xray_runtime_unavailable",
                "created_count": 0,
                "deleted_count": 0,
            }
            return skipped, _reconcile_xray_subscription_profiles_after_refresh(
                promote_public_profile=True,
                inventory_admission=inventory_admission,
            )

        auto_reconcile = reconcile_xray_vpn_auto_subscription(
            requested_by="subscription-refresh",
            verification_callback=verification_callback,
            _inventory_admission=inventory_admission,
        )
        profile_reconcile = auto_reconcile.get("profile_reconcile")
        if not isinstance(profile_reconcile, dict):
            profile_reconcile = {
                "ok": bool(auto_reconcile.get("ok")),
                "status": str(auto_reconcile.get("status") or "failed"),
                "error_code": auto_reconcile.get("error_code"),
                "error_message": auto_reconcile.get("error_message"),
                "nodes_count": int(auto_reconcile.get("nodes_count") or 0),
            }
        auto_summary = {
            "ok": auto_reconcile.get("ok") is True,
            "status": str(auto_reconcile.get("status") or "unknown"),
            "created_count": int(auto_reconcile.get("created_count") or 0),
            "deleted_count": int(auto_reconcile.get("deleted_count") or 0),
            "nodes_count": int(auto_reconcile.get("nodes_count") or 0),
            "error_code": auto_reconcile.get("error_code"),
            "stage": auto_reconcile.get("stage"),
        }
        return auto_summary, profile_reconcile
    except Exception as exc:  # pragma: no cover - defensive runtime path
        failed = {
            "ok": False,
            "status": "failed",
            "stage": "vpn_auto_reconcile",
            "error_code": "XRAY_VPN_AUTO_RECONCILE_EXCEPTION",
            "error_message": str(exc),
        }
        return failed, failed


def apply_subscription_import_result(refresh_result: dict[str, Any]) -> dict[str, Any]:
    """Generate, validate and apply Mihomo runtime after an already synced import."""

    if not refresh_result.get("ok"):
        return _failed_before_apply({
            "ok": False,
            "stage": refresh_result.get("stage"),
            "refresh": refresh_result,
            "candidate": None,
            "config_validation": None,
            "promoted": False,
            "container_restarted": False,
            "error": refresh_result.get("error"),
        })

    candidate_internal = _write_generated_candidate()
    config_validation = _validate_generated_candidate(candidate_internal)
    candidate = _summarize_candidate(candidate_internal)
    import_fingerprint = current_mihomo_input_fingerprint()
    prepared_metadata = {
        "input_fingerprint_hash": import_fingerprint.get("hash"),
        "input_fingerprint_version": import_fingerprint.get("version"),
        "candidate_file_hash": _file_hash(candidate.get("candidate_path") or MIHOMO_CANDIDATE_CONFIG_PATH),
        "docker_validation_ok": bool(config_validation.get("ok")),
        "_candidate_config": candidate_internal.get("_candidate_config"),
    }

    if not config_validation["ok"]:
        return _failed_before_apply({
            "ok": False,
            "stage": "config_validation",
            "refresh": refresh_result,
            "candidate": candidate,
            "config_validation": config_validation,
            "promoted": False,
            "container_restarted": False,
            "error": {
                "code": "MIHOMO_CONFIG_VALIDATION_FAILED",
                "message": "Generated Mihomo candidate config failed validation.",
            },
        })

    return apply_prepared_subscription_refresh({
        "ok": True,
        "stage": "candidate_validated",
        "refresh": refresh_result,
        "candidate": candidate,
        "config_validation": config_validation,
        "prepared_candidate_metadata": prepared_metadata,
        "promoted": False,
        "container_restarted": False,
        "error": None,
    })


def refresh_all_subscriptions() -> dict[str, Any]:
    """Canonical full refresh: fetch all saved sources and reconcile once."""
    return apply_subscription_refresh()


def refresh_subscription(source_ref: str) -> dict[str, Any]:
    """Canonical targeted refresh, serialized and applied through the same pipeline."""
    return apply_subscription_refresh(source_ref=source_ref)


def apply_subscription_refresh(*, source_ref: str | None = None) -> dict[str, Any]:
    """Refresh subscription inventory and reconcile Mihomo runtime if changed.

    Pipeline:
    1. refresh provider subscription;
    2. sync server inventory into SQLite;
    3. generate Mihomo candidate config;
    4. validate candidate config;
    5. compare candidate with active config;
    6. promote/restart Mihomo only when candidate differs from active config.
    """

    prepared = (
        prepare_subscription_refresh(source_ref=source_ref)
        if source_ref is not None
        else prepare_subscription_refresh()
    )
    if not prepared.get("ok"):
        return _failed_before_apply(prepared)

    return apply_prepared_subscription_refresh(prepared)

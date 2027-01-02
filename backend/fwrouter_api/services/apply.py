from __future__ import annotations

import subprocess as subprocess
import time
from dataclasses import replace
from typing import Any

from fwrouter_api.adapters.dataplane import (
    DEFAULT_DATAPLANE_ADAPTER,
    DataplaneOperation,
    DataplanePlan,
    DataplaneResult as DataplaneResult,
)
from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.db.connection import db_session as db_session
from fwrouter_api.services.dataplane_status import get_dataplane_capability as get_dataplane_capability
from fwrouter_api.services.dataplane_status import build_bypass_runtime_enforcement
from fwrouter_api.services.dataplane_global import (
    ENFORCEMENT_LEVEL_GLOBAL_SELECTIVE_ENFORCED,
    MISSING_OWNED_TABLE,
    build_applied_runtime_enforcement,
    build_global_preflight,
)
from fwrouter_api.services.dataplane_nft import promote_last_good
from fwrouter_api.services.dataplane_nft_constants import REQUIRED_CHAINS, owned_table_ready
from fwrouter_api.services.dataplane_live import (
    live_mode_matches_intent,
    probe_live_global_mode,
)
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache
from fwrouter_api.services.artifacts import (
    atomic_write_json,
    write_job_json_artifact,
)
from fwrouter_api.services.dnsmasq import inspect_dnsmasq_selective_status, reconcile_dnsmasq_rules
from fwrouter_api.services.jobs import (
    touch_job_running,
    update_job_running_result as update_job_running_result,
)
from fwrouter_api.services.runtime_prewarm import prime_runtime_read_models_async as prime_runtime_read_models_async
from fwrouter_api.services.rules_compile import _normalize_rule_value, _protected_rules
from fwrouter_api.services.routing_manifest import (
    build_dataplane_manifest,
    build_dataplane_manifest_from_state,
    write_dataplane_manifest,
)
from fwrouter_api.services.server_layout import SERVER_LAYOUT_CONTRACT_VERSION
from fwrouter_api.services.apply_context import (
    ApplyPhaseTracker,
    memory_snapshot as _memory_snapshot,
    require_job_running as _require_job_running,
)
from fwrouter_api.services.apply_hot_swap import (
    _apply_global_mode_hot_swap,
    _fast_subject_apply_context,
    _global_mode_hot_swap_context,
    _subject_mode_hot_swap_context,
    _verify_fast_subject_apply,
)
from fwrouter_api.services.apply_manifest import (
    _manifest_requests_core_bypass,
    _materialize_manifest,
    _render_failure_result,
    _runtime_mode_from_manifest,
)
from fwrouter_api.services.apply_plan import (
    ApplyJobAbortedError,
    ApplyMode,
    ApplyPhaseTimeoutError,
    _ensure_job_context,
    _result_manifest_path,
    build_apply_plan,
)
from fwrouter_api.services.apply_results import (
    build_apply_result,
    persist_apply_result,
    write_apply_result_log,
)


@xray_writer_guarded
def _core_intent_fence_failure(
    *, job_id: str, reason: str, mode: ApplyMode, code: str, message: str,
) -> dict[str, Any]:
    operation = (
        DataplaneOperation.APPLY.value
        if mode == ApplyMode.APPLY else DataplaneOperation.CHECK.value
    )
    return {
        "ok": False,
        "apply_id": None,
        "job_id": job_id,
        "mode": mode.value,
        "reason": reason,
        "stage": "fence",
        "dataplane": {
            "ok": False,
            "operation": operation,
            "message": message,
            "error_code": code,
            "error_message": message,
            "details": {"stage": "core_intent_fence"},
        },
    }


def _core_only_selective_rule_count(artifact: object) -> int | None:
    # Validate the compiled policy itself: preflight's direct counter excludes
    # protected service domains, whereas this snapshot must retain them.
    if not isinstance(artifact, dict) or (
        artifact.get("selective_default") != "direct" or artifact.get("default_action") != "DIRECT"
    ):
        return None
    rules = artifact.get("rules")
    counts = artifact.get("effective_counts")
    if not isinstance(rules, list) or not rules or not isinstance(counts, dict):
        return None
    required = {(rule["kind"], rule["value"]) for rule in _protected_rules()}
    expected_counts = {"total": len(rules), "direct": len(rules), "vpn": 0, "protected": len(required)}
    if any(type(counts.get(key)) is not int or counts[key] != value for key, value in expected_counts.items()):
        return None

    seen: set[tuple[str, str]] = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("action") != "DIRECT":
            return None
        kind, value = rule.get("kind"), rule.get("value")
        if not isinstance(kind, str) or not isinstance(value, str) or (kind, value) in seen:
            return None
        key = (kind, value)
        if key in required:
            # Includes the compiler's exact single-label protected localhost.
            if rule.get("protected") is not True or rule.get("source") != "protected":
                return None
        else:
            if rule.get("protected") or rule.get("source") == "protected":
                return None
            if _normalize_rule_value(value) != (kind, value, None):
                return None
        seen.add(key)
    return len(rules) if required <= seen else None


def _core_only_selective_preflight_ready(preflight: object, *, rule_count: int | None) -> bool:
    return (
        isinstance(preflight, dict) and preflight.get("can_enforce_global_selective") is True
        and _core_only_selective_policy_matches(preflight, rule_count=rule_count)
    )


def _core_only_selective_policy_matches(preflight: dict[str, Any], *, rule_count: int | None) -> bool:
    if rule_count is None:
        return False
    rules = preflight.get("selective_rules")
    return (
        preflight.get("effective_rules_present") is True
        and isinstance(rules, dict)
        and rules.get("selective_default") == "direct"
        and type(rules.get("rules_count")) is int
        and rules["rules_count"] == rule_count
        and rules.get("requires_vpn_runtime") is False
    )


def _core_only_candidate_ready(
    *, manifest: dict[str, Any], details: dict[str, Any], preflight: dict[str, Any], rule_count: int | None,
) -> bool:
    inputs = manifest.get("input") or {}
    if inputs.get("restore_missing_core_table") is not True:
        return owned_table_ready(details) and _core_only_selective_preflight_ready(preflight, rule_count=rule_count)

    # Only the guarded startup owner can set this flag after matching the
    # last applied policy. The candidate must still pass every other check.
    chains = details.get("required_chains")
    if (inputs.get("repair_owned_table") is not True
            or manifest["routing_global_state"].get("applied_mode") != "selective"
            or details.get("restore_missing_core_table") is not True
            or details.get("table_exists") is not False
            or not isinstance(chains, dict) or set(chains) != set(REQUIRED_CHAINS)
            or not all(value is False for value in chains.values())
            or preflight.get("can_enforce_global_selective") is not False
            or (preflight.get("missing_by_mode") or {}).get("selective") != [MISSING_OWNED_TABLE]):
        return False
    from fwrouter_api.services.dataplane_live import _probe_live_global_mode_uncached
    from fwrouter_api.services.native_proof import owned_nft_table_absent

    return (
        _core_only_selective_policy_matches(preflight, rule_count=rule_count)
        and owned_nft_table_absent(_probe_live_global_mode_uncached())
    )


@xray_writer_guarded
def run_apply_pipeline(
    *,
    job_id: str,
    reason: str,
    mode: ApplyMode = ApplyMode.DRY_RUN,
    input_data: dict[str, Any] | None = None,
    manifest_state: dict[str, Any] | None = None,
    prebuilt_manifest: dict[str, Any] | None = None,
    core_intent_revision: int | None = None,
) -> dict[str, Any]:
    """Run Wave 2 dataplane pipeline for the FWRouter-owned nftables table only."""
    from fwrouter_api.services.core_intent import read_core_intent_revision

    try:
        with db_session() as connection:
            current_core_revision = read_core_intent_revision(connection)
    except ValueError:
        return _core_intent_fence_failure(
            job_id=job_id, reason=reason, mode=mode,
            code="CORE_INTENT_REVISION_INVALID",
            message="Core intent revision is unavailable; apply was not started.",
        )
    if core_intent_revision is not None and core_intent_revision != current_core_revision:
        return _core_intent_fence_failure(
            job_id=job_id, reason=reason, mode=mode,
            code="CORE_INTENT_STALE",
            message="Core intent changed before apply; runtime mutation was not started.",
        )
    core_intent_revision = current_core_revision
    _ensure_job_context(job_id)
    if prebuilt_manifest is not None:
        from fwrouter_api.services.provider_recovery import emergency_override
        if emergency_override():
            # Rebuild through the canonical state builder so cached profiles cannot erase an override.
            prebuilt_manifest = None

    plan = build_apply_plan(
        job_id=job_id,
        reason=reason,
        mode=mode,
        input_data=input_data,
    )
    phase_tracker = ApplyPhaseTracker(job_id=job_id, apply_id=str(plan["apply_id"]))

    write_job_json_artifact(job_id, "input.json", plan["input"])
    write_job_json_artifact(job_id, "plan.json", plan)
    phase_tracker.begin("render_candidate", reason=reason, mode=mode.value)
    render_started_at = time.monotonic()
    render_memory_before = _memory_snapshot()
    try:
        manifest = (
            _materialize_manifest(
                prebuilt_manifest=prebuilt_manifest,
                plan_id=plan["apply_id"],
                reason=reason,
                input_data=plan["input"],
            )
            if prebuilt_manifest is not None
            else (
                build_dataplane_manifest_from_state(
                    plan_id=plan["apply_id"],
                    reason=reason,
                    routing=manifest_state["routing_global_state"],
                    subjects=manifest_state["subjects"],
                    input_data=plan["input"],
                    extra=manifest_state.get("extra"),
                )
                if manifest_state is not None
                else build_dataplane_manifest(
                    plan_id=plan["apply_id"],
                    reason=reason,
                    input_data=plan["input"],
                )
            )
        )
        manifest_paths = write_dataplane_manifest(
            job_id=job_id,
            plan_id=plan["apply_id"],
            manifest=manifest,
        )
        fast_subject_apply = _fast_subject_apply_context(
            input_data=plan["input"],
            manifest=manifest,
        )
        phase_tracker.finish(
            candidate_manifest_path=manifest_paths["candidate_manifest_path"],
            versioned_manifest_path=manifest_paths["versioned_manifest_path"],
            memory_before=render_memory_before,
            memory_after=_memory_snapshot(),
            render_duration_seconds=round(time.monotonic() - render_started_at, 3),
            subjects_count=manifest["summary"].get("subjects_count"),
            path_counts=manifest["summary"].get("path_counts"),
            extra_keys=manifest["summary"].get("extra_keys"),
            precompiled_profile=prebuilt_manifest is not None,
        )
    except ApplyPhaseTimeoutError as exc:
        result = _render_failure_result(
            plan=plan,
            stage="render_candidate",
            error_code="APPLY_RENDER_CANDIDATE_TIMEOUT",
            error_message=str(exc),
            manifest_state=manifest_state,
            memory_snapshot=_memory_snapshot(),
        )
        write_job_json_artifact(job_id, "dataplane/result.json", result)
        atomic_write_json(_result_manifest_path(), result)
        raise
    except Exception as exc:
        result = _render_failure_result(
            plan=plan,
            stage="render_candidate",
            error_code=str(getattr(exc, "error_code", "APPLY_RENDER_CANDIDATE_FAILED")),
            error_message=str(exc),
            manifest_state=manifest_state,
            memory_snapshot=_memory_snapshot(),
        )
        write_job_json_artifact(job_id, "dataplane/result.json", result)
        atomic_write_json(_result_manifest_path(), result)
        raise

    dataplane_plan = DataplanePlan(
        plan_id=plan["apply_id"],
        operation=DataplaneOperation.CHECK,
        manifest_path=manifest_paths["candidate_manifest_path"],
        generated_path=manifest_paths["candidate_nft_path"],
        rollback_path=manifest_paths["snapshot_before_nft_path"],
        artifact_paths=manifest_paths,
        contract_version=SERVER_LAYOUT_CONTRACT_VERSION,
        metadata={"job_id": job_id, "reason": reason},
    )
    phase_tracker.begin("check")
    check_result = DEFAULT_DATAPLANE_ADAPTER.check(dataplane_plan)
    phase_tracker.finish(
        ok=check_result.ok,
        error_code=check_result.error_code,
        stage=check_result.details.get("stage") or check_result.details.get("error_stage"),
    )
    manifest_rules = (manifest.get("extra") or {}).get("rules_effective")
    effective_rules_artifact = manifest_rules if isinstance(manifest_rules, dict) else None
    preflight = build_global_preflight(
        routing=manifest.get("routing_global_state") if isinstance(manifest.get("routing_global_state"), dict) else None,
        check_details=check_result.details,
        effective_rules_artifact=effective_rules_artifact,
        require_runtime_verify=False,
    )
    rollback_result = None
    stage = "check"
    operation_result = check_result
    result_runtime_enforcement = dict(manifest["runtime_enforcement"])
    bypass_requested = _manifest_requests_core_bypass(manifest)
    global_mode_hot_swap = _global_mode_hot_swap_context(
        input_data=plan["input"],
        manifest=manifest,
        check_details=check_result.details,
        preflight=preflight,
        candidate_path=manifest_paths["candidate_nft_path"],
    )
    subject_mode_hot_swap = _subject_mode_hot_swap_context(
        fast_subject_apply=fast_subject_apply,
        manifest=manifest,
        check_details=check_result.details,
        preflight=preflight,
        candidate_path=manifest_paths["candidate_nft_path"],
    )
    classify_hot_swap = global_mode_hot_swap or subject_mode_hot_swap
    if bypass_requested:
        result_runtime_enforcement = build_bypass_runtime_enforcement(preflight=preflight)

    core_only_selective = reason == "set_global_mode" and plan["input"].get("core_only_selective") is True
    core_only_rule_count = (
        _core_only_selective_rule_count(effective_rules_artifact) if core_only_selective else None
    )
    if mode == ApplyMode.APPLY and check_result.ok and core_only_selective and (
        bypass_requested
        or _runtime_mode_from_manifest(manifest) != "selective"
        or (manifest.get("routing_global_state") or {}).get("selective_default") != "direct"
        or (manifest.get("summary") or {}).get("requires_vpn_policy_routing") is not False
        or not _core_only_candidate_ready(
            manifest=manifest, details=check_result.details, preflight=preflight, rule_count=core_only_rule_count,
        )
    ):
        stage = "preflight"
        message = "Core-only Selective requires a verified DIRECT-only rules snapshot without VPN demand."
        operation_result = replace(
            check_result, ok=False, message=message,
            error_code="CORE_ONLY_SELECTIVE_NOT_READY", error_message=message,
        )

    if mode == ApplyMode.APPLY and operation_result.ok:
        _require_job_running(job_id, phase="before_apply_nft")
        apply_plan = replace(dataplane_plan, operation=DataplaneOperation.APPLY)
        apply_phase_name = (
            "apply_global_mode_hot_swap"
            if global_mode_hot_swap is not None
            else "apply_subject_mode_hot_swap"
            if subject_mode_hot_swap is not None
            else "apply_nft"
        )
        phase_tracker.begin(apply_phase_name)
        apply_result = (
            _apply_global_mode_hot_swap(
                context=classify_hot_swap,
                plan=apply_plan,
                check_details=check_result.details,
            )
            if classify_hot_swap is not None
            else DEFAULT_DATAPLANE_ADAPTER.apply(apply_plan)
        )
        phase_tracker.finish(
            ok=apply_result.ok,
            error_code=apply_result.error_code,
            stage=apply_result.details.get("stage") or apply_result.details.get("error_stage"),
        )
        operation_result = apply_result
        stage = str(apply_result.details.get("stage") or apply_result.details.get("error_stage") or "apply")

        # The full-table helper checks these fences before its first mutation.
        # Replaying a stale snapshot here would overwrite a concurrent change.
        refused_before_write = classify_hot_swap is None and (
            (apply_result.details.get("stage") == "snapshot"
             and apply_result.error_code == "NFT_RESTORE_PRECONDITION_CHANGED"
             and plan["input"].get("restore_missing_core_table") is True)
            or (apply_result.details.get("stage") == "apply"
                and apply_result.error_code in {"NFT_SNAPSHOT_STALE", "IP_ROUTING_SNAPSHOT_STALE"})
        )
        if not apply_result.ok and not refused_before_write:
            phase_tracker.begin("rollback")
            rollback = DEFAULT_DATAPLANE_ADAPTER.rollback(apply_plan)
            rollback_result = {
                "ok": rollback.ok,
                "operation": rollback.operation.value,
                "message": rollback.message,
                "error_code": rollback.error_code,
                "error_message": rollback.error_message,
                "details": rollback.details,
            }
            phase_tracker.finish(
                ok=rollback.ok,
                error_code=rollback.error_code,
                stage=rollback.details.get("stage") or rollback.details.get("error_stage"),
            )
        elif apply_result.ok:
            stage = "verify"
            dnsmasq_reconcile = None
            selective_rules = (
                preflight.get("selective_rules")
                if isinstance(preflight.get("selective_rules"), dict)
                else {}
            )
            if (
                classify_hot_swap is None
                and str(selective_rules.get("path_kind") or "") == "domain_aware"
            ):
                phase_tracker.begin("reconcile_dnsmasq")
                dnsmasq_reconcile = reconcile_dnsmasq_rules(
                    force_restart_reason="nft_table_recreated",
                )
                phase_tracker.finish(
                    ok=bool(dnsmasq_reconcile.get("ok")),
                    error_code=dnsmasq_reconcile.get("error_code"),
                    router_dns_ipv4=dnsmasq_reconcile.get("router_dns_ipv4"),
                )
                if not dnsmasq_reconcile.get("ok"):
                    phase_tracker.begin("rollback")
                    rollback = DEFAULT_DATAPLANE_ADAPTER.rollback(apply_plan)
                    rollback_result = {
                        "ok": rollback.ok,
                        "operation": rollback.operation.value,
                        "message": rollback.message,
                        "error_code": rollback.error_code,
                        "error_message": rollback.error_message,
                        "details": rollback.details,
                    }
                    phase_tracker.finish(
                        ok=rollback.ok,
                        error_code=rollback.error_code,
                        stage=rollback.details.get("stage") or rollback.details.get("error_stage"),
                    )
                    operation_result = type(apply_result)(
                        ok=False,
                        operation=apply_result.operation,
                        message="Dnsmasq selective contract reconcile failed after nft apply.",
                        details={
                            **apply_result.details,
                            "dnsmasq_reconcile": dnsmasq_reconcile,
                        },
                        error_code=str(dnsmasq_reconcile.get("error_code") or "DNSMASQ_RECONCILE_FAILED"),
                        error_message=str(dnsmasq_reconcile.get("message") or "Dnsmasq reconcile failed."),
                    )
            elif (
                subject_mode_hot_swap is not None
                and str(subject_mode_hot_swap.get("target_mode") or "") == "selective"
                and str(selective_rules.get("path_kind") or "") == "domain_aware"
            ):
                phase_tracker.begin("inspect_dnsmasq")
                selective_status = inspect_dnsmasq_selective_status()
                phase_tracker.finish(
                    ok=bool(selective_status.get("ok")),
                    error_code=None if selective_status.get("ok") else "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE",
                )
                if not selective_status.get("ok"):
                    phase_tracker.begin("reconcile_dnsmasq")
                    dnsmasq_reconcile = reconcile_dnsmasq_rules()
                    phase_tracker.finish(
                        ok=bool(dnsmasq_reconcile.get("ok")),
                        error_code=dnsmasq_reconcile.get("error_code"),
                        router_dns_ipv4=dnsmasq_reconcile.get("router_dns_ipv4"),
                    )
                    if not dnsmasq_reconcile.get("ok"):
                        operation_result = type(apply_result)(
                            ok=False,
                            operation=apply_result.operation,
                            message="Dnsmasq selective contract reconcile failed after subject hot-swap.",
                            details={
                                **apply_result.details,
                                "dnsmasq_reconcile": dnsmasq_reconcile,
                            },
                            error_code=str(dnsmasq_reconcile.get("error_code") or "DNSMASQ_RECONCILE_FAILED"),
                            error_message=str(dnsmasq_reconcile.get("message") or "Dnsmasq reconcile failed."),
                        )

            if operation_result.ok:
                phase_tracker.begin("verify_runtime")
                apply_mode = _runtime_mode_from_manifest(manifest)
                expected_selective_default = str(
                    (manifest.get("routing_global_state") or {}).get("selective_default")
                    or "direct"
                ).lower()
                fast_subject_verify = None
                if fast_subject_apply is not None:
                    fast_subject_verify = _verify_fast_subject_apply(fast_subject_apply)
                    live_mode_probe = {**fast_subject_verify, "fast_subject_apply": True}
                    live_mode_ok = live_mode_matches_intent(
                        expected_mode=apply_mode,
                        expected_selective_default=expected_selective_default,
                        probe=live_mode_probe,
                    )
                    apply_result.details["fast_subject_verify"] = fast_subject_verify
                else:
                    clear_live_probe_cache()
                    live_mode_probe = probe_live_global_mode()
                    live_mode_ok = bypass_requested or live_mode_matches_intent(
                        expected_mode=apply_mode,
                        expected_selective_default=expected_selective_default,
                        probe=live_mode_probe,
                    )
                    live_mode_probe_retries: list[dict[str, Any]] = []
                    if not live_mode_ok and not bypass_requested:
                        for attempt in range(1, 4):
                            time.sleep(0.25 * attempt)
                            clear_live_probe_cache()
                            retry_probe = probe_live_global_mode()
                            retry_ok = live_mode_matches_intent(
                                expected_mode=apply_mode,
                                expected_selective_default=expected_selective_default,
                                probe=retry_probe,
                            )
                            live_mode_probe_retries.append(
                                {
                                    "attempt": attempt,
                                    "ok": retry_ok,
                                    "mode": retry_probe.get("mode"),
                                    "selective_default": retry_probe.get("selective_default"),
                                    "error_code": retry_probe.get("error_code"),
                                    "error_message": retry_probe.get("error_message"),
                                }
                            )
                            if retry_ok:
                                live_mode_probe = retry_probe
                                live_mode_ok = True
                                break
                    if live_mode_probe_retries:
                        apply_result.details["live_mode_probe_retries"] = live_mode_probe_retries
                if live_mode_ok and "restore_scoped_rules" in plan["input"]:
                    from fwrouter_api.services.dataplane_live import scoped_manifest_matches

                    required = plan["input"]["restore_scoped_rules"]
                    chain = live_mode_probe.get("raw_chain")
                    if (bypass_requested or not owned_table_ready(apply_result.details)
                            or not isinstance(chain, str) or not isinstance(required, dict) or not required
                            or not scoped_manifest_matches(
                                chain, manifest["subjects"], required, expected_selective_default,
                            )):
                        live_mode_ok = False
                        fast_subject_verify = {
                            "ok": False, "error_code": "SCOPED_RECOVERY_VERIFY_FAILED",
                            "error_message": "Not all persisted scoped rules were restored.",
                        }
                apply_result.details["live_mode_probe"] = live_mode_probe
                if dnsmasq_reconcile is not None:
                    apply_result.details["dnsmasq_reconcile"] = dnsmasq_reconcile
                apply_result.details["active_mode_matches_intent"] = live_mode_ok
                applied_preflight = build_global_preflight(
                    routing=manifest.get("routing_global_state") if isinstance(manifest.get("routing_global_state"), dict) else None,
                    check_details=apply_result.details,
                    effective_rules_artifact=effective_rules_artifact,
                    require_runtime_verify=apply_mode == "vpn",
                )
                if bypass_requested:
                    result_runtime_enforcement = build_bypass_runtime_enforcement(
                        preflight=applied_preflight,
                    )
                else:
                    result_runtime_enforcement = build_applied_runtime_enforcement(
                        routing=manifest.get("routing_global_state") if isinstance(manifest.get("routing_global_state"), dict) else None,
                        preflight=applied_preflight,
                        live_mode_probe=live_mode_probe,
                        mode_override=apply_mode,
                    )
                if (
                    not bypass_requested
                    and apply_mode == "vpn"
                    and not result_runtime_enforcement["traffic_enforcement_guaranteed"]
                    and bool(apply_result.details.get("vpn_external_path_verified"))
                    and bool(apply_result.details.get("vpn_contract_ready"))
                    and bool(preflight.get("can_prepare_global_vpn"))
                ):
                    applied_preflight = build_global_preflight(
                        routing=manifest.get("routing_global_state")
                        if isinstance(manifest.get("routing_global_state"), dict)
                        else None,
                        check_details=apply_result.details,
                    )
                    result_runtime_enforcement = build_applied_runtime_enforcement(
                        routing=manifest.get("routing_global_state") if isinstance(manifest.get("routing_global_state"), dict) else None,
                        preflight=applied_preflight,
                        live_mode_probe=live_mode_probe,
                        mode_override=apply_mode,
                    )
                phase_tracker.finish(
                    ok=live_mode_ok,
                    traffic_enforcement_guaranteed=result_runtime_enforcement["traffic_enforcement_guaranteed"],
                    enforcement_level=result_runtime_enforcement["enforcement_level"],
                    live_global_mode=live_mode_probe.get("mode"),
                    active_mode_matches_intent=live_mode_ok,
                )
                if not live_mode_ok:
                    phase_tracker.begin("rollback")
                    rollback = DEFAULT_DATAPLANE_ADAPTER.rollback(apply_plan)
                    rollback_result = {
                        "ok": rollback.ok,
                        "operation": rollback.operation.value,
                        "message": rollback.message,
                        "error_code": rollback.error_code,
                        "error_message": rollback.error_message,
                        "details": rollback.details,
                    }
                    phase_tracker.finish(
                        ok=rollback.ok,
                        error_code=rollback.error_code,
                        stage=rollback.details.get("stage") or rollback.details.get("error_stage"),
                    )
                    operation_result = type(apply_result)(
                        ok=False,
                        operation=apply_result.operation,
                        message=(
                            str(fast_subject_verify.get("error_message"))
                            if isinstance(fast_subject_verify, dict) and fast_subject_verify.get("error_message")
                            else (
                                f"Active dataplane mode mismatch after apply: expected {apply_mode}, "
                                f"got {live_mode_probe.get('mode') or 'unknown'}."
                            )
                        ),
                        details={
                            **apply_result.details,
                            "failed_runtime_enforcement": result_runtime_enforcement,
                        },
                        error_code=(
                            str(fast_subject_verify.get("error_code"))
                            if isinstance(fast_subject_verify, dict) and fast_subject_verify.get("error_code")
                            else "ACTIVE_DATAPLANE_MODE_MISMATCH"
                        ),
                        error_message=(
                            str(fast_subject_verify.get("error_message"))
                            if isinstance(fast_subject_verify, dict) and fast_subject_verify.get("error_message")
                            else f"Active nftables classify chain does not match requested mode {apply_mode}."
                        ),
                    )
                elif (
                    not bypass_requested
                    and apply_mode == "vpn"
                    and not result_runtime_enforcement["traffic_enforcement_guaranteed"]
                ) or (
                    core_only_selective
                    and (
                        not owned_table_ready(apply_result.details)
                        or (plan["input"].get("restore_missing_core_table") is True
                            and apply_result.details.get("previous_table_state") != "missing")
                        or not _core_only_selective_preflight_ready(applied_preflight, rule_count=core_only_rule_count)
                        or result_runtime_enforcement.get("enforcement_level") != ENFORCEMENT_LEVEL_GLOBAL_SELECTIVE_ENFORCED
                        or result_runtime_enforcement.get("traffic_enforcement_guaranteed") is not True
                    )
                ):
                    phase_tracker.begin("rollback")
                    rollback = DEFAULT_DATAPLANE_ADAPTER.rollback(apply_plan)
                    rollback_result = {
                        "ok": rollback.ok,
                        "operation": rollback.operation.value,
                        "message": rollback.message,
                        "error_code": rollback.error_code,
                        "error_message": rollback.error_message,
                        "details": rollback.details,
                    }
                    phase_tracker.finish(
                        ok=rollback.ok,
                        error_code=rollback.error_code,
                        stage=rollback.details.get("stage") or rollback.details.get("error_stage"),
                    )
                    operation_result = type(apply_result)(
                        ok=False,
                        operation=apply_result.operation,
                        message=(
                            "Core-only Selective apply did not produce verified enforcement."
                            if core_only_selective else "Global VPN apply did not produce verified VPN enforcement."
                        ),
                        details={
                            **apply_result.details,
                            "vpn_external_path_verified": False,
                            "failed_runtime_enforcement": result_runtime_enforcement,
                        },
                        error_code=("CORE_ONLY_SELECTIVE_VERIFY_FAILED" if core_only_selective else "GLOBAL_VPN_VERIFY_FAILED"),
                        error_message=(
                            "Core-only Selective requires verified live Selective enforcement."
                            if core_only_selective else "Global VPN apply finished without verified VPN path."
                        ),
                    )
                else:
                    _require_job_running(job_id, phase="promote_manifest")
                    phase_tracker.begin("promote_manifest")
                    applied_manifest = dict(manifest)
                    routing = manifest.get("routing_global_state")
                    if isinstance(routing, dict) and not bypass_requested and fast_subject_apply is None:
                        # The candidate describes intent before applying, including the
                        # previous applied mode. Publish the verified mode only in the
                        # applied artifact consumed by the native proof owner.
                        applied_manifest["routing_global_state"] = {
                            **routing, "applied_mode": apply_mode,
                        }
                    applied_manifest["runtime_enforcement"] = result_runtime_enforcement
                    applied_manifest["global_preflight"] = applied_preflight
                    promote_last_good(
                        manifest=applied_manifest,
                        artifact_paths=manifest_paths,
                        core_intent_revision=core_intent_revision,
                    )
                    phase_tracker.finish(
                        applied_manifest_path=manifest_paths["applied_manifest_path"],
                        current_manifest_path=manifest_paths["current_manifest_path"],
                    )
    elif mode == ApplyMode.DRY_RUN:
        stage = str(check_result.details.get("stage") or check_result.details.get("error_stage") or "check")

    if mode == ApplyMode.APPLY and operation_result.ok:
        try:
            _require_job_running(job_id, phase="finalize")
            touch_job_running(job_id)
        except ApplyJobAbortedError as exc:
            if "apply_plan" in locals():
                phase_tracker.begin("rollback")
                rollback = DEFAULT_DATAPLANE_ADAPTER.rollback(apply_plan)
                rollback_result = {
                    "ok": rollback.ok,
                    "operation": rollback.operation.value,
                    "message": rollback.message,
                    "error_code": rollback.error_code,
                    "error_message": rollback.error_message,
                    "details": rollback.details,
                }
                phase_tracker.finish(
                    ok=rollback.ok,
                    error_code=rollback.error_code,
                    stage=rollback.details.get("stage") or rollback.details.get("error_stage"),
                )
            operation_result = type(operation_result)(
                ok=False,
                operation=operation_result.operation,
                message=str(exc),
                details={**operation_result.details, "aborted_phase": "finalize"},
                error_code="APPLY_JOB_ABORTED",
                error_message=str(exc),
            )
            stage = "finalize"

    result = build_apply_result(
        plan=plan,
        mode=mode,
        reason=reason,
        manifest=manifest,
        manifest_paths=manifest_paths,
        result_runtime_enforcement=result_runtime_enforcement,
        stage=stage,
        preflight=preflight,
        operation_result=operation_result,
        rollback_result=rollback_result,
    )
    persist_apply_result(
        job_id=job_id,
        result_manifest_path=_result_manifest_path(),
        result=result,
        plan=plan,
        mode=mode,
        reason=reason,
        manifest=manifest,
        manifest_paths=manifest_paths,
        result_runtime_enforcement=result_runtime_enforcement,
        rollback_result=rollback_result,
        core_intent_revision=core_intent_revision,
    )
    write_apply_result_log(
        result=result,
        mode=mode,
        reason=reason,
        plan=plan,
        manifest=manifest,
        stage=stage,
    )

    return result

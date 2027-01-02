from __future__ import annotations

import sqlite3
from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.apply import _core_only_selective_preflight_ready, _core_only_selective_rule_count

from fwrouter_api.services.apply_orchestrator_handler_common import (
    _reconcile_vpn_runtime_for_apply,
    _server_mode_requires_mihomo_reconcile,
    _selective_default_artifact_drift_is_ignorable_for_global_direct,
)

from fwrouter_api.services.apply_orchestrator_commits import (
    _commit_global_mode as _commit_global_mode,
    _commit_global_server_mode as _commit_global_server_mode,
    _commit_repaired_global_runtime as _commit_repaired_global_runtime,
    _commit_selective_default as _commit_selective_default,
)
from fwrouter_api.services.apply_orchestrator_constants import (
    INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME as INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
    INTENT_SET_GLOBAL_MODE as INTENT_SET_GLOBAL_MODE,
    INTENT_SET_GLOBAL_SERVER_MODE as INTENT_SET_GLOBAL_SERVER_MODE,
    INTENT_SET_SELECTIVE_DEFAULT as INTENT_SET_SELECTIVE_DEFAULT,
)
from fwrouter_api.services.apply_orchestrator_drift import (
    _applied_manifest_routing_drift as _applied_manifest_routing_drift,
    _current_routing_drift as _current_routing_drift,
    _log_artifact_drift as _log_artifact_drift,
    _log_routing_drift as _log_routing_drift,
)
from fwrouter_api.services.apply_orchestrator_pipeline import (
    _run_pipeline_for_manifest as _run_pipeline_for_manifest,
    _run_pipeline_for_state as _run_pipeline_for_state,
)
from fwrouter_api.services.apply_orchestrator_results import (
    _build_failure_result as _build_failure_result,
    _build_success_result as _build_success_result,
)
from fwrouter_api.services.apply_orchestrator_state import (
    _load_server_override_map as _load_server_override_map,
    _load_subjects_with_overrides as _load_subjects_with_overrides,
    _load_user_override_map as _load_user_override_map,
    _persist_global_error as _persist_global_error,
    _subject_follows_global as _subject_follows_global,
    _sync_subject_server_override_statuses as _sync_subject_server_override_statuses,
)
from fwrouter_api.services.dataplane_global import (
    build_global_preflight,
    read_effective_rules_artifact as read_effective_rules_artifact,
    validate_global_mode_request as validate_global_mode_request,
)
from fwrouter_api.services.global_mode_profiles import (
    load_precompiled_global_mode_profile as load_precompiled_global_mode_profile,
    materialize_precompiled_manifest as materialize_precompiled_manifest,
)
from fwrouter_api.services.jobs import (
    touch_job_running as touch_job_running,
)
from fwrouter_api.services.mihomo_config_status import (
    mihomo_runtime_satisfies_routing as mihomo_runtime_satisfies_routing,
)
from fwrouter_api.services.mihomo_reconcile import (
    reconcile_mihomo_selective_default_fast as reconcile_mihomo_selective_default_fast,
)
from fwrouter_api.services.rules import (
    effective_rules_with_selective_default as effective_rules_with_selective_default,
    sync_active_selective_default as sync_active_selective_default,
)
from fwrouter_api.services.native_proof import read_owned_core_apply_history
from fwrouter_api.services.runtime_adapters import vpn_runtime_owner_absent
from fwrouter_api.services.subject_policy import (
    get_routing_snapshot as get_routing_snapshot,
    resolve_effective_capture_mode,
)




# Match rules_compile.build_effective_rules_artifact, not a runtime/pinned
# override shape. Unknown top-level fields may change what the renderer applies.
_CORE_ONLY_REAPPLY_ARTIFACT_KEYS = frozenset({
    "generated_at", "selective_default", "priority_order", "default_action", "rules",
    "manual_rules", "manual_rules_count", "source_counts", "effective_counts", "runtime_enforcement",
})
_CORE_ONLY_REAPPLY_POLICY_FIELDS = ("selective_default", "default_action", "rules")


def _core_only_selective_reapply_source(
    *, routing: dict[str, Any], core_revision: int, drift: dict[str, Any], startup_repair: bool = False,
) -> dict[str, Any] | None:
    # Prove the previous owner, not that the drifted runtime is still correct.
    live = drift.get("live_probe")
    if drift.get("detected") is not True or not isinstance(live, dict) or not vpn_runtime_owner_absent():
        return None
    if (live.get("ok") is not True or live.get("table_exists") is not True
            or live.get("mode") not in {"direct", "selective"}):
        from fwrouter_api.services.native_proof import owned_nft_table_absent

        if not startup_repair or not owned_nft_table_absent(live):
            return None
    try:
        with db_session() as connection:
            rows = connection.execute(
                "SELECT subject_id, subject_type, implementation_kind, desired_mode, applied_mode, "
                "apply_state, is_active FROM subjects WHERE is_deleted = 0",
            ).fetchall()
        # The existing apply path loads up to 1000 non-deleted subjects.
        if len(rows) > 1000:
            return None
        overrides = _load_user_override_map()
        for row in rows:
            subject = dict(row)
            if subject["apply_state"] != "clean":
                return None
            for key in ("desired_mode", "applied_mode"):
                mode = subject[key]
                if key == "applied_mode" and not mode and not subject["is_active"]:
                    continue
                if mode not in {"direct", "disabled", "global", "selective"}:
                    return None
                effective_mode, _ = resolve_effective_capture_mode(
                    {**subject, "desired_mode": mode},
                    routing,
                    user_override=overrides.get(subject["subject_id"]) if key == "desired_mode" else None,
                )
                if effective_mode not in {"direct", "disabled", "selective"}:
                    return None
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    history = read_owned_core_apply_history(routing=routing, core_revision=core_revision)
    if history is None:
        return None
    old_input, old_summary, old_extra = (history.get(key) for key in ("input", "summary", "extra"))
    if (
        not isinstance(old_input, dict) or old_input.get("core_only_selective") is not True
        or not isinstance(old_summary, dict) or old_summary.get("requires_vpn_policy_routing") is not False
        or old_summary.get("core_bypass_enabled") is not False
        or not isinstance(old_extra, dict) or not isinstance(old_extra.get("rules_effective"), dict)
    ):
        return None
    old_rules = old_extra["rules_effective"]
    old_count = _core_only_selective_rule_count(old_rules)
    if not _core_only_selective_preflight_ready(history.get("global_preflight"), rule_count=old_count):
        return None
    return old_rules


@xray_writer_guarded
def _execute_set_global_mode(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in {"direct", "selective", "vpn"}:
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="GLOBAL_MODE_INVALID",
            message="Global mode must be one of: direct, selective, vpn.",
        )

    restricted_repair = payload.get("require_core_only_reapply") is True
    startup = "startup_routing_digest" in payload or requested_by in {
        "startup-direct-recovery", "startup-intended-recovery",
    }
    # A persisted fixed workflow owns the selection/Core sequence until its
    # final proof CAS. Only its exact internal same-mode Core apply may cross
    # this boundary; generic API/startup applies must leave it untouched.
    with db_session() as connection:
        from fwrouter_api.services.xray_vpn_auto_pending import _load_row

        pending = _load_row(connection)
        workflow = pending.get("workflow") if isinstance(pending, dict) else None
        if (
            isinstance(pending, dict) and pending.get("pending") is True
            and isinstance(workflow, dict) and workflow.get("kind") == "global_fixed_server"
        ):
            expected_snapshot = payload.get("expected_core_snapshot")
            desired = connection.execute(
                "SELECT desired_mode FROM routing_global_state WHERE id=1",
            ).fetchone()
            owns_fixed_core_stage = not restricted_repair and bool(desired is not None) and bool(
                workflow.get("phase") == "mihomo_verified"
                and mode == str(desired["desired_mode"] or "")
                and type(payload.get("expected_selection_revision")) is int
                and payload.get("expected_selection_revision") == workflow.get("selection_revision")
                and type(payload.get("expected_core_revision")) is int
                and payload.get("expected_core_revision") == workflow.get("core_revision")
                and isinstance(expected_snapshot, list)
                and expected_snapshot == workflow.get("core_snapshot")
            )
            if not owns_fixed_core_stage:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE,
                    job_id=str(job["job_id"]),
                    requested_by=requested_by,
                    stage="fixed_workflow_fence",
                    code="FIXED_WORKFLOW_PENDING",
                    message="The fixed-server workflow owns routing until its verified completion.",
                )

    core_revision: int | None = None
    core_enable_pending = False
    bypass_enabled = False
    core_module_snapshot: tuple[str, str, str] | None = None
    core_runtime_context: dict[str, str] | None = None
    expected_selection_revision = payload.get("expected_selection_revision")
    expected_core_revision = payload.get("expected_core_revision")
    expected_core_snapshot = payload.get("expected_core_snapshot")
    if expected_selection_revision is not None and type(expected_selection_revision) is not int:
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
            requested_by=requested_by, stage="fence", code="SELECTION_REVISION_INVALID",
            message="Expected selection revision is invalid; Core apply was not started.",
        )
    if expected_core_snapshot is not None and (
        not isinstance(expected_core_snapshot, list)
        or len(expected_core_snapshot) != 3
        or not all(isinstance(value, str) for value in expected_core_snapshot)
    ):
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
            requested_by=requested_by, stage="fence", code="CORE_SNAPSHOT_INVALID",
            message="Expected Core snapshot is invalid; Core apply was not started.",
        )
    with db_session() as connection:
        core = connection.execute(
            "SELECT desired_state, lifecycle_mode, apply_state FROM modules WHERE module_name='core'",
        ).fetchone()
        if core is not None:
            from fwrouter_api.services.core_intent import read_core_intent_revision
            core_module_snapshot = (
                str(core["desired_state"]), str(core["lifecycle_mode"]), str(core["apply_state"]),
            )
            try:
                core_revision = read_core_intent_revision(connection)
            except ValueError:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="CORE_INTENT_REVISION_INVALID",
                    message="Core intent revision is unavailable; apply was not started.",
                )
            if expected_core_revision is not None and (
                type(expected_core_revision) is not int or core_revision != expected_core_revision
            ):
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="CORE_INTENT_STALE",
                    message="Core intent changed before the fixed workflow apply began.",
                )
            if expected_core_snapshot is not None and list(core_module_snapshot) != expected_core_snapshot:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="CORE_INTENT_STALE",
                    message="Core state changed before the fixed workflow apply began.",
                )
            bypass = connection.execute(
                "SELECT value_json FROM settings WHERE key='core.bypass'",
            ).fetchone()
            if bypass is not None:
                import json
                try:
                    decoded = json.loads(str(bypass["value_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    decoded = None
                if not isinstance(decoded, dict) or type(decoded.get("enabled", False)) is not bool:
                    return _build_failure_result(
                        intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                        requested_by=requested_by, stage="fence", code="CORE_BYPASS_STATE_INVALID",
                        message="Core bypass state is unavailable; apply was not started.",
                    )
                bypass_enabled = bool(decoded.get("enabled"))
            core_enable_pending = bool(
                core["desired_state"] == "enabled" and core["lifecycle_mode"] == "managed"
                and core["apply_state"] != "clean"
            )
            if bypass_enabled and core_enable_pending:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="CORE_BYPASS_ACTIVE",
                    message="Core bypass is active; Core enable apply was not started.",
                )
        if expected_selection_revision is not None:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
            try:
                current_selection_revision = read_selection_revision(connection)
            except ValueError:
                current_selection_revision = None
            if current_selection_revision != expected_selection_revision:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="SELECTION_INTENT_STALE",
                    message="Selection intent changed before the fixed workflow Core apply began.",
                )

    if restricted_repair:
        from fwrouter_api.services.provider_recovery import emergency_override

        if (
            mode != "selective" or core_module_snapshot != ("enabled", "managed", "clean")
            or type(expected_core_revision) is not int or type(expected_selection_revision) is not int
            or bypass_enabled or emergency_override()
        ):
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]), requested_by=requested_by,
                stage="fence", code="CORE_ONLY_RECOVERY_UNPROVEN",
                message="Core ownership is not proven for selective startup recovery.",
            )

    if core_enable_pending:
        from fwrouter_api.services.core_intent import read_core_runtime_context
        core_runtime_context = read_core_runtime_context()
        if core_runtime_context is None:
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                requested_by=requested_by, stage="fence", code="CORE_RUNTIME_CONTEXT_UNAVAILABLE",
                message="Core runtime context cannot be fenced; Core remains pending.",
            )

    if startup:
        from fwrouter_api.services.apply_orchestrator_state import startup_routing_digest
        from fwrouter_api.services.server_state import get_routing_global_state

        routing = get_routing_global_state(expire_ttl=False)
        if (routing is None or core_revision is None or type(expected_selection_revision) is not int
                or type(expected_core_revision) is not int or expected_core_snapshot is None
                or payload.get("startup_routing_digest") != startup_routing_digest(routing)
                or routing["desired_mode"] != mode or routing["applied_mode"] not in (None, mode)
                or routing["apply_state"] not in {"clean", "failed"}):
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]), requested_by=requested_by,
                stage="fence", code="ROUTING_INTENT_STALE",
                message="Startup recovery cannot replace pending or superseded routing intent.",
            )
    else:
        routing = get_routing_snapshot()
    if restricted_repair:
        from fwrouter_api.services.live_probe_cache import clear_live_probe_cache_matching

        if routing.get("desired_mode") != mode or routing.get("applied_mode") != mode:
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]), requested_by=requested_by,
                stage="fence", code="ROUTING_INTENT_STALE",
                message="Routing changed before selective startup recovery.",
            )
        clear_live_probe_cache_matching(lambda key: key in {
            "dataplane_live.global_mode", "dataplane_global.applied_manifest",
            "dataplane_global.effective_rules_artifact",
        })
    recheck_policy = payload.get("check_policy_readiness") is True
    if recheck_policy:
        from fwrouter_api.services.live_probe_cache import clear_live_probe_cache_matching
        from fwrouter_api.services.provider_recovery import emergency_override

        if routing.get("desired_mode") != mode or emergency_override():
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                requested_by=requested_by, stage="fence", code="ROUTING_INTENT_STALE",
                message="Routing intent changed before the policy recheck; apply was not started.",
            )
        # The queued job carries only a reason to recheck, never authority to
        # apply or a readiness verdict from before acquiring the writer guard.
        clear_live_probe_cache_matching(
            lambda key: key in {"dataplane_global.applied_manifest", "dataplane_global.effective_rules_artifact"}
            or key.startswith("dataplane_global.mihomo_health.")
        )
        drift = _current_routing_drift(routing=routing, check_policy_readiness=True)
        policy = drift["policy_readiness_drift"]
        if policy.get("detected") is True and not isinstance(policy.get("current_ready"), bool):
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                requested_by=requested_by, stage="preflight", code="SELECTIVE_ENFORCEMENT_NOT_READY",
                message="Selective VPN policy readiness is unavailable; apply was not started.",
            )
    else:
        drift = _current_routing_drift(routing=routing)
    artifact_drift = _applied_manifest_routing_drift(routing=routing)
    if (
        str(routing.get("applied_mode")) == mode
        and str(routing.get("apply_state")) == "clean"
        and not drift["detected"]
        and not artifact_drift["detected"]
        and not core_enable_pending
    ):
        return _build_success_result(
            intent=INTENT_SET_GLOBAL_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            apply_result={"ok": True, "message": "Global mode is already correct."},
            details={"routing": routing, "runtime_state_unchanged": True},
            runtime_state_unchanged=True,
        )
    if drift["detected"]:
        _log_routing_drift(
            intent=INTENT_SET_GLOBAL_MODE,
            requested_by=requested_by,
            drift=drift,
        )
    if artifact_drift["detected"]:
        _log_artifact_drift(
            intent=INTENT_SET_GLOBAL_MODE,
            requested_by=requested_by,
            drift=artifact_drift,
        )

    future_routing = dict(routing)
    future_routing["desired_mode"] = mode
    future_routing["apply_state"] = "applying"
    future_routing["error_code"] = None
    future_routing["error_message"] = None

    # The settled DIRECT owner check also rejects unknown/scoped VPN demand,
    # configured adapters and residual state. This is not a recovery shortcut.
    core_only_rules = None
    reapply_source = None
    if (
        mode == "selective" and core_revision is not None
        and future_routing.get("selective_default") == "direct" and routing.get("server_mode") == "auto"
    ):
        if (
            routing.get("desired_mode") == routing.get("applied_mode") == "selective"
            and routing.get("apply_state") == "clean"
            and core_module_snapshot == ("enabled", "managed", "clean") and not bypass_enabled
        ):
            reapply_source = _core_only_selective_reapply_source(
                routing=routing, core_revision=core_revision, drift=drift, startup_repair=restricted_repair,
            )
        if reapply_source is not None or not _server_mode_requires_mihomo_reconcile(routing):
            core_only_rules = read_effective_rules_artifact(fresh=True)
    core_only_rule_count = _core_only_selective_rule_count(core_only_rules)
    if reapply_source is not None and (
        core_only_rule_count is None
        or core_only_rules.keys() != _CORE_ONLY_REAPPLY_ARTIFACT_KEYS
        or reapply_source.keys() != _CORE_ONLY_REAPPLY_ARTIFACT_KEYS
        or any(core_only_rules[field] != reapply_source[field] for field in _CORE_ONLY_REAPPLY_POLICY_FIELDS)
    ):
        # Repair reuses the owned compiler policy, not an overridden protection snapshot.
        core_only_rule_count = None
    # A startup hint may only narrow authority. Recheck history, live drift
    # and the freshly compiled policy here under the writer guard. Never turn
    # a failed recovery into a mode transition or managed runtime reconcile.
    if restricted_repair and (reapply_source is None or core_only_rule_count is None):
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]), requested_by=requested_by,
            stage="preflight", code="CORE_ONLY_RECOVERY_UNPROVEN",
            message="The previous selective policy could not be verified for startup recovery.",
        )
    if core_only_rule_count is None:
        mode_validation = validate_global_mode_request(mode, routing=future_routing)
    else:
        mode_validation = validate_global_mode_request(
            mode,
            routing=future_routing,
            preflight=build_global_preflight(routing=future_routing, effective_rules_artifact=core_only_rules),
        )
    if not mode_validation["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(mode_validation["stage"]),
            code=str(mode_validation["code"]),
            message=str(mode_validation["message"]),
        )
        if not startup:
            _persist_global_error(code=result["code"], message=result["message"])
        return result

    touch_job_running(str(job["job_id"]))

    core_only_selective = _core_only_selective_preflight_ready(
        mode_validation.get("preflight"), rule_count=core_only_rule_count,
    )

    if restricted_repair and not core_only_selective:
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]), requested_by=requested_by,
            stage="preflight", code="CORE_ONLY_RECOVERY_UNPROVEN",
            message="Selective startup recovery requires a verified Core-only preflight.",
        )
    if mode == "direct" or core_only_selective:
        mihomo_reconcile: dict[str, Any] = {
            "ok": True,
            "skipped": True,
            "reason": (
                "core_only_selective_without_vpn_demand"
                if core_only_selective else "global_direct_does_not_change_mihomo_config"
            ),
        }
    else:
        # A same-mode Core enable applies authority, not a new fixed selection.
        # Its native proof must retain the settled persisted selection snapshot;
        # the future apply-state is only a planning projection. Real changes
        # still use future routing and the normal generation owner.
        readiness_routing = (
            routing
            if str(routing.get("server_mode") or "auto") == "fixed"
            and routing.get("desired_mode") == routing.get("applied_mode") == mode
            and routing.get("apply_state") == "clean"
            else future_routing
        )
        mihomo_reconcile = mihomo_runtime_satisfies_routing(readiness_routing)
        if mihomo_reconcile.get("ok"):
            mihomo_reconcile = {
                **mihomo_reconcile,
                "skipped": True,
                "reconcile_action": "none",
                "reconcile_reason": "active_runtime_already_matches_routing",
            }
        else:
            mihomo_reconcile = _reconcile_vpn_runtime_for_apply(
                routing=future_routing,
                job_id=str(job["job_id"]),
            )
        if not mihomo_reconcile["ok"]:
            result = _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage=str(mihomo_reconcile.get("stage") or "mihomo_reconcile"),
                code="MIHOMO_RECONCILE_FAILED",
                message="Failed to reconcile Mihomo runtime before global mode apply.",
                details={"mihomo_reconcile": mihomo_reconcile},
            )
            if not startup:
                _persist_global_error(code=result["code"], message=result["message"])
            return result

    # Precompiled profiles can retain a previous policy decision in global_preflight.
    precompiled_profile = (
        None if recheck_policy or core_only_selective else load_precompiled_global_mode_profile(mode, routing=routing)
    )
    affected_subjects: list[str]
    subjects: list[dict[str, Any]]
    if precompiled_profile is not None:
        affected_subjects = [
            str(subject_id)
            for subject_id in (precompiled_profile.get("affected_subject_ids") or [])
            if str(subject_id).strip()
        ]
        subjects = list(precompiled_profile.get("subject_runtime_statuses") or [])
        apply_result = _run_pipeline_for_manifest(
            job_id=str(job["job_id"]),
            reason=INTENT_SET_GLOBAL_MODE,
            input_data={"intent": INTENT_SET_GLOBAL_MODE, "mode": mode,
                        "repair_owned_table": bool((drift.get("live_artifact_consistency") or {}).get("detected"))},
            manifest=materialize_precompiled_manifest(
                precompiled_profile,
                plan_id="unused",
                reason=INTENT_SET_GLOBAL_MODE,
                input_data={"intent": INTENT_SET_GLOBAL_MODE, "mode": mode,
                        "repair_owned_table": bool((drift.get("live_artifact_consistency") or {}).get("detected"))},
            ),
            core_intent_revision=core_revision,
        )
    else:
        user_overrides = _load_user_override_map()
        server_overrides = _load_server_override_map()
        subjects = _load_subjects_with_overrides(
            routing=future_routing,
            user_overrides=user_overrides,
            server_overrides=server_overrides,
        )

        affected_subjects = [
            str(subject["subject_id"])
            for subject in subjects
            if _subject_follows_global(subject)
            and str(subject["desired_mode"]) == "global"
            and subject["effective_state"]["mode_source"] == "global"
        ]

        input_data = {"intent": INTENT_SET_GLOBAL_MODE, "mode": mode,
                      "repair_owned_table": bool((drift.get("live_artifact_consistency") or {}).get("detected"))}
        extra = {"affected_subject_ids": affected_subjects}
        if core_only_selective:
            input_data["core_only_selective"] = True
            if reapply_source is not None:
                # Classify-only hot swaps cannot restore the entire owned policy.
                input_data["repair_owned_table"] = True
                if restricted_repair and drift["live_probe"].get("table_exists") is False:
                    input_data["restore_missing_core_table"] = True
            extra["rules_effective"] = core_only_rules
        apply_result = _run_pipeline_for_state(
            job_id=str(job["job_id"]),
            reason=INTENT_SET_GLOBAL_MODE,
            input_data=input_data,
            routing=future_routing,
            subjects=subjects,
            extra=extra,
            core_intent_revision=core_revision,
        )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "GLOBAL_MODE_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result, "affected_subject_ids": affected_subjects},
        )
        if not startup:
            _persist_global_error(code=result["code"], message=result["message"])
        return result

    touch_job_running(str(job["job_id"]))
    if core_revision is not None:
        from fwrouter_api.services.core_intent import assert_core_intent_snapshot_current
        with db_session() as connection:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
            try:
                still_owned = assert_core_intent_snapshot_current(connection, core_revision, core_module_snapshot) and (
                    expected_selection_revision is None
                    or read_selection_revision(connection) == expected_selection_revision
                )
            except ValueError:
                still_owned = False
            if not still_owned:
                return _build_failure_result(
                    intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                    requested_by=requested_by, stage="fence", code="CORE_INTENT_STALE",
                    message="Core intent changed during apply; routing was not committed.",
                    apply_id=apply_result.get("apply_id"),
                )
    try:
        committed = _commit_global_mode(
            mode=mode,
            requested_by=requested_by,
            job_id=str(job["job_id"]),
            apply_id=apply_result.get("apply_id"),
            expected_core_revision=core_revision,
            expected_apply_id=str(apply_result.get("apply_id") or ""),
            expected_core_snapshot=core_module_snapshot,
            expected_selection_revision=expected_selection_revision,
            expected_recovery_routing=routing if restricted_repair or startup else None,
        )
    except (RuntimeError, ValueError) as exc:
        code = str(exc) if str(exc) in {"SELECTION_INTENT_STALE", "ROUTING_INTENT_STALE"} else "CORE_INTENT_STALE"
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
            requested_by=requested_by, stage="fence", code=code,
            message="Routing intent changed before routing commit.",
            apply_id=apply_result.get("apply_id"),
        )
    if core_enable_pending and core_revision is not None:
        from fwrouter_api.services.core_intent import settle_core_enable_after_proof
        from fwrouter_api.services.core_native_proof import collect_core_native_proof
        proof = collect_core_native_proof()
        if not settle_core_enable_after_proof(
            expected_revision=core_revision,
            apply_id=str(apply_result.get("apply_id") or ""), proof=proof,
            expected_runtime_context=core_runtime_context or {},
        ):
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id=str(job["job_id"]),
                requested_by=requested_by, stage="native_proof", code="CORE_NATIVE_PROOF_UNVERIFIED",
                message="Fresh Core native proof did not match the current owned apply; Core remains pending.",
                apply_id=apply_result.get("apply_id"), details={"proof_reason": proof.get("reason")},
            )
    _sync_subject_server_override_statuses(subjects)
    return _build_success_result(
        intent=INTENT_SET_GLOBAL_MODE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"routing": committed, "affected_subject_ids": affected_subjects},
    )


@xray_writer_guarded
def _execute_set_global_server_mode(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    server_mode = str(payload.get("server_mode") or "").strip().lower()
    if server_mode not in {"auto", "fixed"}:
        return _build_failure_result(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SERVER_MODE_INVALID",
            message="Server mode must be one of: auto, fixed.",
        )

    routing = get_routing_snapshot()
    drift = _current_routing_drift(routing=routing)
    artifact_drift = _applied_manifest_routing_drift(routing=routing)
    if str(routing.get("server_mode")) == server_mode and not drift["detected"] and not artifact_drift["detected"]:
        return _build_success_result(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            apply_result={"ok": True, "message": "Server mode is already correct."},
            details={"routing": routing, "runtime_state_unchanged": True},
            runtime_state_unchanged=True,
        )
    if drift["detected"]:
        _log_routing_drift(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            requested_by=requested_by,
            drift=drift,
        )
    if artifact_drift["detected"]:
        _log_artifact_drift(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            requested_by=requested_by,
            drift=artifact_drift,
        )

    future_routing = dict(routing)
    future_routing["server_mode"] = server_mode
    future_routing["apply_state"] = "applying"
    future_routing["error_code"] = None
    future_routing["error_message"] = None

    current_mode = get_routing_snapshot().get("applied_mode") or get_routing_snapshot().get("desired_mode") or "direct"
    mode_validation = validate_global_mode_request(current_mode, routing=future_routing)
    if not mode_validation["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(mode_validation["stage"]),
            code=str(mode_validation["code"]),
            message=str(mode_validation["message"]),
        )
        _persist_global_error(code=result["code"], message=result["message"])
        return result

    touch_job_running(str(job["job_id"]))

    mihomo_reconcile = None
    if _server_mode_requires_mihomo_reconcile(routing):
        mihomo_reconcile = _reconcile_vpn_runtime_for_apply(
            routing=future_routing,
            job_id=str(job["job_id"]),
        )
    if mihomo_reconcile is not None and not mihomo_reconcile["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(mihomo_reconcile.get("stage") or "mihomo_reconcile"),
            code="MIHOMO_RECONCILE_FAILED",
            message="Failed to reconcile Mihomo runtime before server mode apply.",
            details={"mihomo_reconcile": mihomo_reconcile},
        )
        _persist_global_error(code=result["code"], message=result["message"])
        return result

    user_overrides = _load_user_override_map()
    server_overrides = _load_server_override_map()
    subjects = _load_subjects_with_overrides(
        routing=future_routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
    )

    affected_subjects = [
        str(subject["subject_id"])
        for subject in subjects
        if _subject_follows_global(subject)
        and str(subject["desired_mode"]) == "global"
        and subject["effective_state"]["mode_source"] == "global"
    ]

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_SET_GLOBAL_SERVER_MODE,
        input_data={"intent": INTENT_SET_GLOBAL_SERVER_MODE, "server_mode": server_mode},
        routing=future_routing,
        subjects=subjects,
        extra={"affected_subject_ids": affected_subjects},
    )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_GLOBAL_SERVER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "SERVER_MODE_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result, "affected_subject_ids": affected_subjects},
        )
        _persist_global_error(code=result["code"], message=result["message"])
        return result

    touch_job_running(str(job["job_id"]))
    committed = _commit_global_server_mode(
        server_mode=server_mode,
        requested_by=requested_by,
        job_id=str(job["job_id"]),
        apply_id=apply_result.get("apply_id"),
    )
    _sync_subject_server_override_statuses(subjects)
    return _build_success_result(
        intent=INTENT_SET_GLOBAL_SERVER_MODE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"routing": committed, "affected_subject_ids": affected_subjects},
    )


def _execute_set_selective_default(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    selective_default = str(payload.get("selective_default") or "").strip().lower()
    if selective_default not in {"direct", "vpn"}:
        return _build_failure_result(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SELECTIVE_DEFAULT_INVALID",
            message="Selective default must be one of: direct, vpn.",
        )

    routing = get_routing_snapshot()
    drift = _current_routing_drift(routing=routing)
    artifact_drift = _applied_manifest_routing_drift(routing=routing)
    if str(routing.get("selective_default")) == selective_default and not drift["detected"] and not artifact_drift["detected"]:
        return _build_success_result(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            apply_result={"ok": True, "message": "Selective default is already correct."},
            details={"routing": routing, "runtime_state_unchanged": True},
            runtime_state_unchanged=True,
        )
    if drift["detected"]:
        _log_routing_drift(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            requested_by=requested_by,
            drift=drift,
        )
    selective_default_artifact_drift_ignorable = (
        _selective_default_artifact_drift_is_ignorable_for_global_direct(
            routing=routing,
            artifact_drift=artifact_drift,
        )
    )
    if artifact_drift["detected"] and not selective_default_artifact_drift_ignorable:
        _log_artifact_drift(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            requested_by=requested_by,
            drift=artifact_drift,
        )

    if (
        str(routing.get("applied_mode") or routing.get("desired_mode") or "").strip().lower() == "direct"
        and not drift["detected"]
        and selective_default_artifact_drift_ignorable
    ):
        committed = _commit_selective_default(
            selective_default=selective_default,
            requested_by=requested_by,
            job_id=str(job["job_id"]),
        )
        rules_state = sync_active_selective_default(
            selective_default=selective_default,
            job_id=str(job["job_id"]),
        )
        return _build_success_result(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="commit",
            apply_result={"ok": True, "message": "Selective default saved; global direct runtime unchanged."},
            details={"routing": committed, "rules_state": rules_state, "runtime_state_unchanged": True},
            runtime_state_unchanged=True,
        )

    future_routing = dict(routing)
    future_routing["selective_default"] = selective_default
    future_routing["apply_state"] = "applying"
    effective_rules = effective_rules_with_selective_default(
        read_effective_rules_artifact(),
        selective_default=selective_default,
    )

    touch_job_running(str(job["job_id"]))
    mihomo_reconcile = mihomo_runtime_satisfies_routing(future_routing)
    if mihomo_reconcile.get("ok"):
        mihomo_reconcile = {
            **mihomo_reconcile,
            "skipped": True,
            "reconcile_action": "none",
            "reconcile_reason": "active_runtime_already_matches_routing",
        }
    else:
        mihomo_reconcile = reconcile_mihomo_selective_default_fast(
            routing=future_routing,
            job_id=str(job["job_id"]),
        )
        if mihomo_reconcile.get("fallback_required") is True:
            mihomo_reconcile = _reconcile_vpn_runtime_for_apply(
                routing=future_routing,
                job_id=str(job["job_id"]),
            )
    if not mihomo_reconcile["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(mihomo_reconcile.get("stage") or "mihomo_reconcile"),
            code="MIHOMO_RECONCILE_FAILED",
            message="Failed to reconcile Mihomo runtime before selective default apply.",
        )
        _persist_global_error(code=result["code"], message=result["message"])
        return result

    user_overrides = _load_user_override_map()
    server_overrides = _load_server_override_map()
    subjects = _load_subjects_with_overrides(
        routing=future_routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
    )

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_SET_SELECTIVE_DEFAULT,
        input_data={"intent": INTENT_SET_SELECTIVE_DEFAULT, "selective_default": selective_default},
        routing=future_routing,
        subjects=subjects,
        extra={"rules_effective": effective_rules},
    )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_SELECTIVE_DEFAULT,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "SELECTIVE_DEFAULT_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result},
        )
        _persist_global_error(code=result["code"], message=result["message"])
        return result

    touch_job_running(str(job["job_id"]))
    committed = _commit_selective_default(
        selective_default=selective_default,
        requested_by=requested_by,
        job_id=str(job["job_id"]),
        apply_id=apply_result.get("apply_id"),
    )
    rules_state = sync_active_selective_default(
        selective_default=selective_default,
        job_id=str(job["job_id"]),
        effective_artifact=effective_rules,
    )
    _sync_subject_server_override_statuses(subjects)
    return _build_success_result(
        intent=INTENT_SET_SELECTIVE_DEFAULT,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"routing": committed, "rules_state": rules_state},
    )


def _execute_repair_global_direct_runtime(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    del payload
    requested_by = str(job.get("requested_by") or "api")
    routing = get_routing_snapshot()

    subjects = _load_subjects_with_overrides(
        routing=routing,
        user_overrides=_load_user_override_map(),
        server_overrides=_load_server_override_map(),
    )

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
        input_data={"intent": INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME},
        routing=routing,
        subjects=subjects,
    )

    if not apply_result["ok"]:
        return _build_failure_result(
            intent=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "REPAIR_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result},
        )

    committed = _commit_repaired_global_runtime(expected_routing=routing)
    if committed is None:
        return _build_failure_result(
            intent=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME, job_id=str(job["job_id"]), requested_by=requested_by,
            stage="fence", code="ROUTING_INTENT_STALE", message="Routing changed during direct repair.",
            apply_id=apply_result.get("apply_id"),
        )
    _sync_subject_server_override_statuses(subjects)
    return _build_success_result(
        intent=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"routing": committed},
    )

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.jobs import cleanup_stale_running_jobs
from fwrouter_api.services.dataplane_live import live_mode_matches_intent, probe_live_global_mode
from fwrouter_api.services.dataplane_live import applied_nft_markers_match_live
from fwrouter_api.services.logs import write_technical_log
from fwrouter_api.services.system_subjects import ensure_builtin_system_subjects

STARTUP_VPN_DATAPLANE_READY_TIMEOUT_SECONDS = 30.0
STARTUP_VPN_DATAPLANE_READY_POLL_SECONDS = 0.5


def get_bootstrap_directories() -> list[Path]:
    """Return backend-owned directories that are safe to create at startup."""

    paths = get_settings().paths

    return [
        paths.state_dir,
        paths.rules_dir,
        paths.generated_dir,
        paths.generated_dir / "dataplane",
        paths.generated_dir / "mihomo",
        paths.state_dir / "backups",
        paths.jobs_dir,
        paths.cache_dir,
        paths.runtime_state_dir,
        paths.log_dir,
        paths.operational_log_dir,
        paths.technical_log_dir,
        paths.run_dir,
    ]


def ensure_bootstrap_directories() -> list[str]:
    """Create backend-owned state/log/runtime directories.

    This intentionally does not create or modify /etc/fwrouter live config
    directories. Live config layout is handled later by explicit apply/bootstrap
    jobs with confirmation.
    """

    created_or_existing: list[str] = []

    for directory in get_bootstrap_directories():
        directory.mkdir(parents=True, exist_ok=True)
        if directory == get_settings().paths.state_dir:
            directory.chmod(0o700)
        elif directory == get_settings().paths.state_dir / "backups":
            directory.chmod(0o700)
            for private_file in directory.iterdir():
                if private_file.is_file():
                    private_file.chmod(0o600)
        created_or_existing.append(str(directory))

    return created_or_existing


def _selector_apply_changed(result: dict[str, Any] | None) -> bool:
    if not isinstance(result, dict) or result.get("skipped"):
        return False
    details = result.get("details") if isinstance(result.get("details"), dict) else {}
    before = details.get("selector_before")
    after = details.get("selector_after")
    if before is None and after is None:
        before = details.get("active_before")
        after = details.get("active_after")
    requested = details.get("requested_server_id")
    if before is None and after is None:
        changed = result.get("changed")
        if isinstance(changed, bool):
            return changed
        return bool(result.get("ok")) and not result.get("skipped")
    return before != after and (requested is None or after == requested)


def _mihomo_selector_restore_changed(result: dict[str, Any]) -> bool:
    return any(
        _selector_apply_changed(result.get(key) if isinstance(result.get(key), dict) else None)
        for key in ("vpn_auto_restore", "vpn_global_restore")
    )


def _startup_recovery_dedupe_key(result: dict[str, Any]) -> str:
    return json.dumps(
        {
            "server_mode": result.get("server_mode"),
            "active_auto_server_id": result.get("active_auto_server_id"),
            "requested_vpn_global_target": result.get("requested_vpn_global_target"),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def normalize_subject_taxonomy() -> dict[str, Any]:
    """Normalize legacy subject types to current canonical taxonomy."""

    with db_session() as connection:
        legacy_rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT subject_id, subject_type, stable_key, display_name
                FROM subjects
                WHERE subject_type IN ('tailscale', 'tailscale_node')
                ORDER BY created_at, subject_id
                """
            ).fetchall()
        ]

        normalized_count = 0
        if legacy_rows:
            normalized_count = connection.execute(
                """
                UPDATE subjects
                SET
                    subject_type = 'external_network_client',
                    subject_role = 'external_network_source',
                    implementation_kind = CASE
                        WHEN implementation_kind IS NULL
                          OR implementation_kind = ''
                          OR implementation_kind IN ('unknown', 'tailscale', 'tailscale_node')
                        THEN 'tailscale'
                        ELSE implementation_kind
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE subject_type IN ('tailscale', 'tailscale_node')
                """
            ).rowcount

    result = {
        "legacy_tailscale_subjects_count": len(legacy_rows),
        "normalized_external_network_client_count": normalized_count,
        "subjects": legacy_rows,
    }

    if normalized_count > 0:
        write_technical_log(
            component="bootstrap",
            event_type="subject_taxonomy_normalized",
            message="Legacy external network subjects were normalized to external_network_client.",
            details=result,
        )

    return result


def _read_startup_dataplane_payload() -> dict[str, Any] | None:
    settings = get_settings()
    applied_manifest_path = settings.paths.generated_dir / "dataplane" / "applied-manifest.json"
    applied_nft_path = settings.paths.generated_dir / "dataplane" / "applied.nft"
    last_good_nft_path = settings.paths.state_dir / "last-good" / "dataplane" / "last-good.nft"

    if not applied_manifest_path.exists():
        return None

    extra_args: list[str] = []
    if last_good_nft_path.exists():
        extra_args.append(str(last_good_nft_path))
    extra_args.append(str(applied_manifest_path))

    try:
        script_result = DEFAULT_SCRIPT_RUNNER.run("dataplane_check", extra_args=extra_args)
    except ScriptRunnerError:
        return None

    try:
        payload = json.loads(script_result.stdout or "{}")
    except json.JSONDecodeError:
        return None

    if not isinstance(payload, dict):
        return None
    payload["artifact_consistency"] = applied_nft_markers_match_live(applied_nft_path)
    return payload


def _live_dataplane_missing(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return True
    if not bool(payload.get("table_exists")):
        return True
    required_chains = payload.get("required_chains")
    if not isinstance(required_chains, dict):
        return True
    if not all(bool(required_chains.get(chain)) for chain in required_chains):
        return True
    artifact_consistency = payload.get("artifact_consistency")
    return isinstance(artifact_consistency, dict) and not bool(artifact_consistency.get("ok", True))


def _read_persisted_global_routing_intent() -> dict[str, Any]:
    """Return persisted global routing intent from SQLite state.

    This is the startup source of truth for what the user intended to keep
    across reboot. It is distinct from the current live Linux/Mihomo state.
    """

    from fwrouter_api.services.servers import ensure_routing_global_state

    routing = ensure_routing_global_state()
    intended_mode = str(
        routing.get("applied_mode") or routing.get("desired_mode") or "direct"
    ).strip().lower()
    selective_default = str(routing.get("selective_default") or "direct").strip().lower()

    return {
        "routing": routing,
        "intended_mode": intended_mode,
        "selective_default": selective_default,
    }


def _startup_live_recovery_mode_for_persisted_intent(intended_mode: str) -> str:
    return intended_mode if intended_mode in {"selective", "vpn"} else "direct"


def _runtime_state_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _startup_vpn_dataplane_ready_once() -> dict[str, Any]:
    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_CAPABILITY_TRANSPARENT_PROXY,
        RUNTIME_ROLE_VPN_DATAPLANE,
        active_runtime_adapter_selection,
        runtime_adapter_operations,
    )

    result: dict[str, Any] = {
        "ready": False,
        "adapter": None,
        "runtime_state": None,
        "message": None,
    }
    try:
        adapter, registration = active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    except Exception:
        result["reason"] = "adapter_lookup_failed"
        return result

    result["adapter"] = adapter
    if not bool(adapter.get("ready")):
        result["reason"] = "adapter_not_ready"
        return result

    result["reason"] = "adapter_health_probe_unavailable"
    capabilities = adapter.get("capabilities")
    if registration is None or not isinstance(capabilities, list) or any(
        not isinstance(capability, str) for capability in capabilities
    ):
        return result
    declares_health = RUNTIME_CAPABILITY_HEALTH in capabilities
    external_transparent = (
        adapter.get("lifecycle_mode") == "external" and RUNTIME_CAPABILITY_TRANSPARENT_PROXY in capabilities
    )
    if not declares_health and not external_transparent:
        return result
    try:
        operations = runtime_adapter_operations(adapter, registration=registration)
    except Exception:
        result["reason"] = "adapter_operations_lookup_failed"
        return result

    if not declares_health:
        if operations is None:
            result["ready"] = True
            result["reason"] = "adapter_ready_without_health_probe"
        return result

    try:
        health_probe = getattr(operations, "health", None)
        if not callable(health_probe):
            return result
        health = health_probe()
        runtime_state = _runtime_state_value(getattr(health, "runtime_state", None))
        message = getattr(health, "message", None)
        details = getattr(health, "details", None)
    except Exception:
        result["reason"] = "adapter_health_probe_failed"
        return result

    result["runtime_state"] = runtime_state
    result["message"] = message
    result["details"] = details
    result["ready"] = runtime_state == "running"
    result["reason"] = "adapter_runtime_running" if result["ready"] else "adapter_runtime_not_running"
    return result


def _wait_for_startup_vpn_dataplane_ready(
    *,
    mode: str,
    timeout_seconds: float = STARTUP_VPN_DATAPLANE_READY_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {"selective", "vpn"}:
        return {"ready": True, "skipped": True, "reason": "mode_does_not_require_vpn_dataplane"}

    deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
    attempts = 0
    last_probe: dict[str, Any] = {}
    while True:
        attempts += 1
        last_probe = _startup_vpn_dataplane_ready_once()
        if bool(last_probe.get("ready")):
            return {
                "ready": True,
                "attempts": attempts,
                "probe": last_probe,
                "reason": "vpn_dataplane_ready",
            }
        if time.monotonic() >= deadline:
            return {
                "ready": False,
                "attempts": attempts,
                "probe": last_probe,
                "reason": "vpn_dataplane_not_ready_before_timeout",
            }
        time.sleep(STARTUP_VPN_DATAPLANE_READY_POLL_SECONDS)


def recover_startup_live_routing_from_persisted_mode() -> dict[str, Any]:
    """Restore live routing from persisted intent when boot lost dataplane state.

    nftables state and policy routing do not survive reboot. Startup must
    restore only the minimum live routing contour needed to match persisted
    global intent again. This is startup recovery, not a full project-wide
    apply/reconcile pipeline.

    What this does:
    - checks whether the live dataplane is missing after reboot
    - reads persisted global routing intent from SQLite
    - restores a direct/selective/vpn live contour from that persisted intent

    What this does not do:
    - it does not rewrite persisted routing intent
    - it does not perform broad system bootstrap or config regeneration
    - it does not claim that all startup reconciliation is complete
    """

    from fwrouter_api.services.apply_orchestrator import apply_global_mode_immediately

    persisted_intent = _read_persisted_global_routing_intent()
    payload = _read_startup_dataplane_payload()
    recovery_required = _live_dataplane_missing(payload)
    intended_mode = str(persisted_intent["intended_mode"])
    recovery_mode = _startup_live_recovery_mode_for_persisted_intent(intended_mode)
    recovery_requested_by = (
        "startup-intended-recovery"
        if recovery_mode != "direct"
        else "startup-direct-recovery"
    )

    result = {
        "recovery_required": recovery_required,
        "persisted_intent": persisted_intent,
        "intended_mode": intended_mode,
        "recovery_mode": recovery_mode,
        "dataplane_payload": payload,
        "recovered": False,
    }

    if not recovery_required:
        return result

    readiness = _wait_for_startup_vpn_dataplane_ready(mode=recovery_mode)
    result["vpn_dataplane_readiness"] = readiness
    if not bool(readiness.get("ready")):
        result["recovery_skipped"] = True
        result["recovery_skip_reason"] = "startup_vpn_dataplane_not_ready"
        write_technical_log(
            component="bootstrap",
            event_type="startup_live_routing_recovery_deferred",
            level="warning",
            message="Startup deferred live routing recovery until VPN dataplane is ready.",
            details=result,
            dedupe_key=json.dumps(
                {
                    "recovery_mode": recovery_mode,
                    "requested_by": recovery_requested_by,
                    "reason": result["recovery_skip_reason"],
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            cooldown_seconds=300,
        )
        return result

    recovery = apply_global_mode_immediately(
        recovery_mode,
        requested_by=recovery_requested_by,
    )
    result["recovery"] = recovery
    result["recovered"] = bool(recovery.get("ok"))

    if result["recovered"]:
        write_technical_log(
            component="bootstrap",
            event_type="startup_live_routing_recovered",
            message="Startup restored a live routing contour because dataplane was absent after boot.",
            details=result,
            dedupe_key=json.dumps(
                {
                    "recovery_mode": recovery_mode,
                    "requested_by": recovery_requested_by,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            cooldown_seconds=300,
        )
    else:
        write_technical_log(
            component="bootstrap",
            event_type="startup_live_routing_recovery_failed",
            level="warning",
            message="Startup could not restore live routing contour after boot.",
            details=result,
            dedupe_key=json.dumps(
                {
                    "recovery_mode": recovery_mode,
                    "requested_by": recovery_requested_by,
                    "error_code": recovery.get("error_code"),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            cooldown_seconds=300,
        )
    return result


def recover_startup_routing_to_direct() -> dict[str, Any]:
    """Compatibility alias for startup live recovery from persisted mode."""

    return recover_startup_live_routing_from_persisted_mode()


def recover_startup_mihomo_selector() -> dict[str, Any]:
    """Restore the intended Mihomo vpn-global selector after backend restart.

    The Mihomo container can outlive the backend process, so its selector state
    may drift from SQLite routing_global_state. Keep this startup action limited
    to selector restore only; it must not change nftables/routing on the host.
    """

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.modules import get_module_state
    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_APPLY_SELECTOR,
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_CAPABILITY_LIST_SERVERS,
        runtime_capabilities,
    )
    from fwrouter_api.services.selector import _active_selector_runtime, restore_mihomo_selector_state

    try:
        # Keep the ownership decision and startup restore under the same writer
        # fence used by Core/Xray operations. The selector restore's own guard
        # is reentrant, so its existing revision and runtime checks still apply.
        with xray_writer_guard(timeout_seconds=30.0):
            runtime_adapter, runtime_operations = _active_selector_runtime()
            adapter_id = str(runtime_adapter.get("adapter_id") or "").strip().lower()
            capabilities = runtime_capabilities(runtime_adapter)
            selector_capabilities = {
                RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_LIST_SERVERS, RUNTIME_CAPABILITY_APPLY_SELECTOR,
            }
            if adapter_id == "mihomo":
                vpn_module = get_module_state("vpn")
                allowed = bool(
                    vpn_module
                    and vpn_module.get("desired_state") == "enabled"
                    and vpn_module.get("lifecycle_mode") == "managed"
                    and runtime_adapter.get("ready")
                    and runtime_adapter.get("lifecycle_mode") == "managed"
                    and runtime_operations is not None
                    and selector_capabilities.issubset(capabilities)
                )
                skip_reason = "vpn_module_not_enabled_managed"
            else:
                allowed = bool(
                    adapter_id
                    and adapter_id != "none"
                    and runtime_adapter.get("ready")
                    and runtime_adapter.get("lifecycle_mode") in {"managed", "external"}
                    and runtime_operations is not None
                    and selector_capabilities.issubset(capabilities)
                )
                skip_reason = "vpn_selector_adapter_unavailable"

            if not allowed:
                return {
                    "ok": True,
                    "status": "skipped",
                    "skipped": True,
                    "skip_reason": skip_reason,
                    "runtime_adapter_id": adapter_id or None,
                    "restored": False,
                    "changed": False,
                }

            result = restore_mihomo_selector_state(requested_by="startup_restore")
    except Exception as exc:  # pragma: no cover - startup fallback path
        result = {
            "restored": False,
            "error": str(exc),
        }
        write_technical_log(
            component="bootstrap",
            event_type="startup_mihomo_selector_restore_failed",
            message="Failed to restore Mihomo selector state during backend startup.",
            details=result,
        )
        return result

    result["restored"] = bool(result.get("ok"))
    result["changed"] = _mihomo_selector_restore_changed(result)

    if result["changed"]:
        write_technical_log(
            component="bootstrap",
            event_type="startup_mihomo_selector_restored",
            message="Backend startup restored the intended Mihomo vpn-global selector.",
            details=result,
            dedupe_key=_startup_recovery_dedupe_key(result),
            cooldown_seconds=300,
        )
    return result


def recover_startup_intended_routing() -> dict[str, Any]:
    """Re-apply persisted non-direct intent when live dataplane drifted on startup.

    This step runs after minimal startup live recovery. It is intentionally
    narrower than a full backend reconcile and exists to bring live mode back
    in sync with persisted intent when boot/restart left Mihomo/nft state stale.
    When drift is confirmed, this step may call the apply orchestrator to
    converge live state back to the persisted non-direct mode.
    """

    from fwrouter_api.services.apply_orchestrator import apply_global_mode_immediately
    persisted_intent = _read_persisted_global_routing_intent()
    intended_mode = str(persisted_intent["intended_mode"])
    selective_default = str(persisted_intent["selective_default"])
    live_probe = probe_live_global_mode()
    mode_matches = live_mode_matches_intent(
        expected_mode=intended_mode,
        expected_selective_default=selective_default,
        probe=live_probe,
    )

    result = {
        "persisted_intent": persisted_intent,
        "intended_mode": intended_mode,
        "selective_default": selective_default,
        "live_probe": live_probe,
        "mode_matches": mode_matches,
        "reapply_required": intended_mode != "direct" and not mode_matches,
        "reapplied": False,
    }

    if not result["reapply_required"]:
        if mode_matches and str(persisted_intent["routing"].get("apply_state") or "") != "clean":
            from fwrouter_api.services.apply_orchestrator import _commit_repaired_global_runtime

            result["runtime_state_repaired"] = True
            result["runtime_state_repair"] = _commit_repaired_global_runtime()
        return result

    if intended_mode in {"selective", "vpn"}:
        readiness = _wait_for_startup_vpn_dataplane_ready(mode=intended_mode)
        result["vpn_dataplane_readiness"] = readiness
        if not bool(readiness.get("ready")):
            result["reapply_required"] = False
            result["reapply_skipped"] = True
            result["reapply_skip_reason"] = "startup_vpn_dataplane_not_ready"
            return result

    recovery = apply_global_mode_immediately(intended_mode, requested_by="startup-intended-recovery")
    result["recovery"] = recovery
    result["reapplied"] = bool(recovery.get("ok"))

    write_technical_log(
        component="bootstrap",
        event_type=(
            "startup_intended_routing_reapplied"
            if result["reapplied"]
            else "startup_intended_routing_failed"
        ),
        level="info" if result["reapplied"] else "warning",
        message=(
            "Backend startup re-applied intended routing mode because live dataplane drifted."
            if result["reapplied"]
            else "Backend startup could not re-apply intended routing mode because live dataplane drifted."
        ),
        details=result,
    )
    return result


def _read_persisted_scoped_routing_subjects() -> list[dict[str, Any]]:
    """Return active LAN/Tailscale subjects whose scoped mode must be in nft."""

    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT subject_id, subject_type, desired_mode, applied_mode, apply_state
            FROM subjects
            WHERE is_active = 1
              AND is_deleted = 0
              AND (
                  subject_type = 'lan'
                  OR subject_type IN ('tailscale', 'tailscale_node')
                  OR (
                      subject_type = 'external_network_client'
                      AND subject_role = 'external_network_source'
                      AND implementation_kind = 'tailscale'
                      -- Reapplying a scoped admin mode clears user overrides.
                      -- Leave conflicting persisted intent for its policy owner.
                      AND NOT EXISTS (
                          SELECT 1 FROM subject_user_overrides AS overrides
                          WHERE overrides.subject_id = subjects.subject_id
                      )
                  )
              )
              AND desired_mode IN ('direct', 'selective', 'vpn')
            ORDER BY updated_at DESC, subject_id
            """
        ).fetchall()

    return [dict(row) for row in rows]


def _read_live_classify_chain() -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["nft", "list", "chain", "inet", "fwrouter_v2", "fwrouter_classify"],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "raw_chain": "",
            "error_code": "NFT_NOT_AVAILABLE",
            "error_message": str(exc),
        }
    except subprocess.CalledProcessError as exc:
        return {
            "ok": False,
            "raw_chain": exc.stdout or "",
            "error_code": "NFT_CHAIN_READ_FAILED",
            "error_message": (exc.stderr or exc.stdout or str(exc)).strip(),
        }

    return {"ok": True, "raw_chain": completed.stdout, "error_code": None, "error_message": None}


def recover_startup_scoped_subject_routing() -> dict[str, Any]:
    """Re-materialize persisted scoped client rules after backend restart.

    Global live mode can legitimately be `direct` while selected LAN/Tailscale
    clients are scoped `selective`/`vpn`. Startup drift checks that only inspect
    the global fallback therefore miss a broken live dataplane where SQLite says
    the subject is applied but `fwrouter_classify` lacks the scoped rules.
    """

    subjects = _read_persisted_scoped_routing_subjects()
    classify = _read_live_classify_chain()
    raw_chain = str(classify.get("raw_chain") or "")
    missing_subjects = [
        subject
        for subject in subjects
        if str(subject.get("subject_id") or "") not in raw_chain
    ]
    result = {
        "persisted_scoped_subjects_count": len(subjects),
        "missing_scoped_subjects_count": len(missing_subjects),
        "missing_subject_ids": [str(subject.get("subject_id")) for subject in missing_subjects],
        "classify_probe_ok": bool(classify.get("ok")),
        "classify_error_code": classify.get("error_code"),
        "reapply_required": bool(subjects and (not classify.get("ok") or missing_subjects)),
        "reapplied": False,
    }

    if not result["reapply_required"]:
        return result

    target = missing_subjects[0] if missing_subjects else subjects[0]
    subject_id = str(target.get("subject_id") or "")
    mode = str(target.get("desired_mode") or target.get("applied_mode") or "").strip().lower()
    if not subject_id or mode not in {"direct", "selective", "vpn"}:
        result["reapply_skipped"] = True
        result["reapply_skip_reason"] = "invalid_scoped_subject_recovery_target"
        return result

    from fwrouter_api.services.apply_orchestrator import set_subject_admin_mode

    recovery = set_subject_admin_mode(
        subject_id,
        mode,
        requested_by="startup-scoped-subject-recovery",
    )
    result["recovery"] = recovery
    result["reapplied"] = bool(recovery.get("ok"))
    if result["reapplied"]:
        persisted_intent = _read_persisted_global_routing_intent()
        intended_mode = str(persisted_intent["intended_mode"])
        selective_default = str(persisted_intent["selective_default"])
        live_probe = probe_live_global_mode()
        global_runtime_repaired = live_mode_matches_intent(
            expected_mode=intended_mode,
            expected_selective_default=selective_default,
            probe=live_probe,
        )
        result["global_runtime_repair"] = {
            "persisted_intent": persisted_intent,
            "live_probe": live_probe,
            "repaired": global_runtime_repaired,
            "committed": False,
        }
        if global_runtime_repaired:
            from fwrouter_api.services.apply_orchestrator import _commit_repaired_global_runtime

            result["global_runtime_repair"]["routing"] = _commit_repaired_global_runtime()
            result["global_runtime_repair"]["committed"] = True

    write_technical_log(
        component="bootstrap",
        event_type=(
            "startup_scoped_subject_routing_reapplied"
            if result["reapplied"]
            else "startup_scoped_subject_routing_failed"
        ),
        level="info" if result["reapplied"] else "warning",
        message=(
            "Backend startup re-applied scoped subject routing because live nft rules were missing."
            if result["reapplied"]
            else "Backend startup could not re-apply scoped subject routing because live nft rules were missing."
        ),
        details=result,
    )
    return result


def _startup_recovery_skipped_result() -> dict[str, Any]:
    return {"skipped": True, "reason": "startup_recovery_disabled"}


def _run_startup_live_recovery_steps(*, enabled: bool) -> dict[str, Any]:
    """Run only bounded startup live-recovery steps controlled by the env flag.

    `FWROUTER_STARTUP_RECOVERY_ENABLED` is intentionally limited to a small
    recovery scope:
    - restore live routing from persisted mode when reboot lost dataplane state
    - restore the Mihomo selector from persisted state

    It is not a generic "fix everything at startup" switch.
    """

    if not enabled:
        skipped = _startup_recovery_skipped_result()
        return {
            "scope": "bounded_startup_live_recovery",
            "live_routing": skipped,
            "selector": skipped,
        }

    return {
        "scope": "bounded_startup_live_recovery",
        "live_routing": recover_startup_live_routing_from_persisted_mode(),
        "selector": recover_startup_mihomo_selector(),
    }


def _run_startup_apply_reconcile_steps(*, enabled: bool) -> dict[str, Any]:
    """Run startup steps that may do apply/reconcile work.

    These are intentionally separate from safe bootstrap and from bounded
    live-recovery steps because they may perform stronger convergence actions:
    - re-apply persisted non-direct routing intent via apply orchestrator
    - reconcile dnsmasq runtime state

    The recovery flag gates these apply/reconcile actions, including dnsmasq.
    Safe bootstrap foundation work remains independent of this flag.
    """

    intended_routing = (
        recover_startup_intended_routing()
        if enabled
        else _startup_recovery_skipped_result()
    )
    scoped_subject_routing = (
        recover_startup_scoped_subject_routing()
        if enabled
        else _startup_recovery_skipped_result()
    )
    xray_subscription_profiles = (
        recover_startup_xray_subscription_profiles()
        if enabled
        else _startup_recovery_skipped_result()
    )
    dnsmasq_reconcile = (
        _run_startup_dnsmasq_reconcile_step()
        if enabled
        else _startup_recovery_skipped_result()
    )

    return {
        "scope": "startup_apply_reconcile",
        "intended_routing": intended_routing,
        "scoped_subject_routing": scoped_subject_routing,
        "xray_subscription_profiles": xray_subscription_profiles,
        "dnsmasq_reconcile": dnsmasq_reconcile,
    }


def _has_completed_staged_xray_publication(result: dict[str, Any]) -> bool:
    """Accept only the staged finalizer's receipt for already completed native work."""

    if not result.get("ok") or str(result.get("status") or "") != "success":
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
    if not isinstance(promotion, dict):
        return False
    return all(
        type(promotion.get(key)) is int and promotion[key] >= 0
        for key in ("profiles_count", "nodes_count")
    )


def _recover_startup_xray_subscription_profiles_under_guard() -> dict[str, Any]:
    """Converge persisted Xray clients after backend restart.

    Generated vpn-auto identities are pruned only when SQLite records a
    successful inventory refresh. An all-provider failure preserves the last
    good server rows but changes subscription state to failed; in that case
    startup still runs the existing public-profile reconcile without pruning
    vpn-auto identities.
    """

    try:
        from fwrouter_api.services.subscription import get_subscription_state
        from fwrouter_api.services.xray_runtime_state import _module_state
        from fwrouter_api.services.xray_subscription_service import (
            reconcile_xray_subscription_profile_nodes,
            reconcile_xray_vpn_auto_subscription,
        )

        module = _module_state("xray")
        if module is None:
            from fwrouter_api.services.xray_subscription_service import (
                subscription_inventory_checkpoint_write_gate,
            )

            checkpoint_gate = subscription_inventory_checkpoint_write_gate()
            if not checkpoint_gate.get("ok"):
                write_technical_log(
                    component="bootstrap",
                    event_type="startup_xray_subscription_profiles_failed",
                    level="warning",
                    message="Backend startup could not verify the Xray generation checkpoint.",
                    details=checkpoint_gate,
                )
                return checkpoint_gate
            return {"ok": True, "status": "skipped", "reason": "xray_module_unregistered"}

        subscription_state = get_subscription_state()
        inventory_authoritative = (
            str(subscription_state.get("status") or "") == "success"
            and bool(subscription_state.get("last_success_at"))
        )
        managed_xray_enabled = (
            str(module.get("desired_state") or "") == "enabled"
            and str(module.get("lifecycle_mode") or "") == "managed"
        )
        if inventory_authoritative and managed_xray_enabled:
            result = reconcile_xray_vpn_auto_subscription(
                requested_by="startup-xray-vpn-auto-reconcile"
            )
            result["inventory_authority"] = "persisted_success"
            if result.get("ok") and str(result.get("status") or "") == "success":
                if _has_completed_staged_xray_publication(result):
                    result["final_mihomo_reconcile"] = {
                        "ok": True,
                        "skipped": True,
                        "reason": "staged_publication_native_proof_complete",
                    }
                else:
                    from fwrouter_api.services.mihomo_config import reconcile_mihomo_runtime
                    from fwrouter_api.services.subscription_profiles import (
                        list_desired_subscription_xray_clients,
                        promote_runtime_verified_subscription_nodes,
                    )

                    final_mihomo = reconcile_mihomo_runtime() or {}
                    result["final_mihomo_reconcile"] = {
                        "ok": bool(final_mihomo.get("ok")),
                        "reconcile_action": final_mihomo.get("reconcile_action"),
                        "reconcile_reason": final_mihomo.get("reconcile_reason"),
                    }
                    if not final_mihomo.get("ok"):
                        result.update(
                            {
                                "ok": False,
                                "status": "failed",
                                "stage": "final_mihomo_reconcile",
                                "error_code": "STARTUP_XRAY_VPN_AUTO_FINAL_MIHOMO_FAILED",
                                "error_message": "Final Mihomo reconcile failed after Xray vpn-auto convergence.",
                            }
                        )
                    else:
                        promoted = promote_runtime_verified_subscription_nodes(
                            list_desired_subscription_xray_clients()
                        )
                        result["public_profile_promote"] = {
                            "profiles_count": int(promoted.get("profiles_count") or 0),
                            "nodes_count": int(promoted.get("nodes_count") or 0),
                        }
        else:
            result = reconcile_xray_subscription_profile_nodes(
                requested_by="startup-xray-profile-reconcile"
            )
            result["vpn_auto_reconcile"] = {
                "ok": True,
                "status": "skipped",
                "reason": (
                    "inventory_not_authoritative"
                    if not inventory_authoritative
                    else "managed_xray_runtime_unavailable"
                ),
            }
    except Exception as exc:  # pragma: no cover - defensive startup path
        result = {
            "ok": False,
            "status": "failed",
            "error_code": "STARTUP_XRAY_PROFILE_RECONCILE_FAILED",
            "error_message": str(exc),
        }
        write_technical_log(
            component="bootstrap",
            event_type="startup_xray_subscription_profiles_failed",
            level="warning",
            message="Backend startup failed to reconcile Xray subscription profile clients.",
            details=result,
        )
        return result

    if not result.get("ok"):
        write_technical_log(
            component="bootstrap",
            event_type="startup_xray_subscription_profiles_failed",
            level="warning",
            message="Backend startup could not converge Xray subscription profile clients.",
            details=result,
        )
    elif str(result.get("status") or "") != "skipped":
        write_technical_log(
            component="bootstrap",
            event_type="startup_xray_subscription_profiles_reconciled",
            message="Backend startup reconciled Xray subscription profile clients.",
            details={
                "status": result.get("status"),
                "nodes_count": result.get("nodes_count"),
                "created_count": result.get("created_count"),
                "deleted_count": result.get("deleted_count"),
                "recreated_count": result.get("recreated_count"),
            },
            dedupe_key="startup_xray_subscription_profiles_reconciled",
            cooldown_seconds=300,
        )
    return result


def recover_startup_xray_subscription_profiles() -> dict[str, Any]:
    """Run startup recovery immediately and consume only its claimed pending revision."""

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.xray_vpn_auto_pending import (
        _pending_fixed_owner,
        clear_pending_revision_after_success,
        get_xray_vpn_auto_pending_state,
    )

    with xray_writer_guard():
        pending = get_xray_vpn_auto_pending_state()
        if _pending_fixed_owner(pending):
            # Leave retry and completion to the fixed owner, but still surface
            # any outstanding Xray checkpoint before reporting deferral.
            from fwrouter_api.services.xray_subscription_service import (
                subscription_inventory_checkpoint_write_gate,
            )

            checkpoint = subscription_inventory_checkpoint_write_gate()
            if not checkpoint.get("ok"):
                return checkpoint
            return {"ok": False, "status": "pending", "reason": "fixed_owner_pending",
                    "pending": True, "last_good_retained": True}
        revision = int(pending.get("revision") or 0) if pending.get("pending") else None
        result = _recover_startup_xray_subscription_profiles_under_guard()
        auto_result = result.get("vpn_auto_reconcile") if isinstance(result.get("vpn_auto_reconcile"), dict) else result
        full_success = bool(
            revision is not None
            and result.get("ok")
            and result.get("inventory_authority") == "persisted_success"
            and auto_result.get("status") == "success"
            and (result.get("final_mihomo_reconcile") or {}).get("ok")
            and isinstance(result.get("public_profile_promote"), dict)
        )
        if full_success:
            result["pending_revision_cleared"] = clear_pending_revision_after_success(revision)
        return result


def _run_startup_dnsmasq_reconcile_step() -> dict[str, Any]:
    """Run the standalone dnsmasq startup reconcile step.

    This remains a separate startup action so code makes it explicit that
    dnsmasq reconcile is not the same thing as persisted-mode recovery and is
    not part of the always-safe bootstrap foundation.
    """

    try:
        from fwrouter_api.services.dnsmasq import reconcile_dnsmasq_rules

        return reconcile_dnsmasq_rules()
    except Exception as exc:  # pragma: no cover - defensive startup path
        result = {
            "ok": False,
            "error_code": "STARTUP_DNSMASQ_RECONCILE_FAILED",
            "message": str(exc),
        }
        write_technical_log(
            component="bootstrap",
            event_type="startup_dnsmasq_reconcile_failed",
            message="Backend startup failed to reconcile dnsmasq rules.",
            details=result,
        )
        return result


def bootstrap_backend() -> dict[str, Any]:
    """Initialize safe backend foundation.

    Always-safe bootstrap:
    - prepare backend-owned directories
    - initialize SQLite schema
    - clean stale jobs
    - normalize basic persistent subject state

    Separate startup phases, both gated by `FWROUTER_STARTUP_RECOVERY_ENABLED`:
    - bounded live recovery
    - persisted-intent apply/reconcile, including dnsmasq reconciliation
    """

    directories = ensure_bootstrap_directories()
    schema_state = initialize_database()
    # A structurally current database can still contain corrupt pages or
    # foreign-key violations.  The explicit initializer performs those
    # read-only checks; do not let bootstrap's ordinary writers, cleanup, or
    # native recovery touch persistent state after that admission fails.
    stale_jobs = 0
    if schema_state["ok"]:
        stale_jobs = cleanup_stale_running_jobs(stale_after_seconds=0)
        subject_taxonomy = normalize_subject_taxonomy()
        builtin_system_subjects = ensure_builtin_system_subjects()
        settings = get_settings()
        startup_recovery_enabled = bool(settings.startup_recovery_enabled)
        startup_live_recovery_steps = _run_startup_live_recovery_steps(
            enabled=startup_recovery_enabled
        )
        startup_apply_reconcile_steps = _run_startup_apply_reconcile_steps(
            enabled=startup_recovery_enabled
        )
    else:
        subject_taxonomy = {
            "legacy_tailscale_subjects_count": 0,
            "normalized_external_network_client_count": 0,
            "subjects": [],
            "skipped": True,
            "reason": "database_schema_mismatch",
        }
        builtin_system_subjects = []
        startup_recovery_enabled = bool(get_settings().startup_recovery_enabled)
        skipped = {"skipped": True, "reason": "database_schema_unavailable"}
        startup_live_recovery_steps = {
            "scope": "bounded_startup_live_recovery",
            "live_routing": skipped,
            "selector": skipped,
        }
        startup_apply_reconcile_steps = {
            "scope": "startup_apply_reconcile",
            "intended_routing": skipped,
            "scoped_subject_routing": skipped,
            "xray_subscription_profiles": skipped,
            "dnsmasq_reconcile": skipped,
        }

    return {
        "directories": directories,
        "database_initialized": bool(schema_state["ok"]),
        "database_schema": schema_state,
        "stale_jobs_cleaned": stale_jobs,
        "startup_foundation": {
            "scope": "safe_startup_foundation",
            "directories": directories,
            "database_initialized": bool(schema_state["ok"]),
            "database_schema": schema_state,
            "stale_jobs_cleaned": stale_jobs,
        },
        "subject_taxonomy": subject_taxonomy,
        "builtin_system_subjects": {
            "normalized_subject_ids": builtin_system_subjects,
            "normalized_count": len(builtin_system_subjects),
        },
        "startup_recovery_enabled": startup_recovery_enabled,
        "startup_recovery_scope": startup_live_recovery_steps["scope"],
        "startup_apply_reconcile_scope": startup_apply_reconcile_steps["scope"],
        "startup_live_recovery": startup_live_recovery_steps,
        "startup_apply_reconcile": startup_apply_reconcile_steps,
        "startup_recovery": startup_live_recovery_steps["live_routing"],
        "startup_live_routing_recovery": startup_live_recovery_steps["live_routing"],
        "startup_selector_recovery": startup_live_recovery_steps["selector"],
        "startup_intended_routing_recovery": startup_apply_reconcile_steps["intended_routing"],
        "startup_scoped_subject_routing_recovery": startup_apply_reconcile_steps["scoped_subject_routing"],
        "startup_xray_subscription_profiles": startup_apply_reconcile_steps["xray_subscription_profiles"],
        "startup_dnsmasq_reconcile": startup_apply_reconcile_steps["dnsmasq_reconcile"],
    }

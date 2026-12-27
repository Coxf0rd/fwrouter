from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.managed_components import managed_component_available
from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.jobs import cleanup_stale_running_jobs
from fwrouter_api.services.dataplane_live import live_mode_matches_intent, probe_live_global_mode
from fwrouter_api.services.dataplane_live import applied_nft_markers_match_live
from fwrouter_api.services.logs import write_technical_log
from fwrouter_api.services.subject_taxonomy import LEGACY_TAILSCALE_SUBJECT_TYPES, LEGACY_XRAY_SUBJECT_TYPES
from fwrouter_api.services.system_subjects import ensure_builtin_system_subjects
from fwrouter_api.services.xray_vpn_auto_pending import (
    _has_completed_staged_xray_publication,
    _verified_promotion_counts,
)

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
        *([paths.generated_dir / "mihomo"] if managed_component_available("vpn") else []),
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
        return result.get("ok") is True and not result.get("skipped")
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

    aliases = LEGACY_TAILSCALE_SUBJECT_TYPES
    placeholders = ", ".join("?" for _ in aliases)
    with db_session() as connection:
        # Fence candidate selection and updates against concurrent intent writers.
        connection.execute("BEGIN IMMEDIATE")
        legacy_rows = [
            dict(row)
            for row in connection.execute(
                f"""
                SELECT subject_id, subject_type, stable_key, display_name
                FROM subjects
                WHERE subject_type IN ({placeholders})
                ORDER BY created_at, subject_id
                """,
                aliases,
            ).fetchall()
        ]
        normalized_count = 0
        conflicting_tailscale_count = 0
        for row in legacy_rows:
            changed = connection.execute(
                f"""
                UPDATE subjects AS legacy
                SET subject_type = 'external_network_client',
                    subject_role = 'external_network_source',
                    implementation_kind = 'tailscale',
                    updated_at = CURRENT_TIMESTAMP
                WHERE subject_id = ?
                  AND subject_type IN ({placeholders})
                  AND (implementation_kind IS NULL OR implementation_kind IN ('', 'unknown', {placeholders}))
                  AND subject_role IN ('unknown', 'external_network_source')
                  AND NOT EXISTS (
                      SELECT 1 FROM subjects AS other
                      WHERE other.stable_key = legacy.stable_key
                        AND other.is_deleted = 0 AND legacy.is_deleted = 0
                        AND other.subject_id != legacy.subject_id
                        AND other.subject_type IN ('external_network_client', {placeholders})
                  )
                """,
                (row["subject_id"], *aliases, *aliases, *aliases),
            ).rowcount
            normalized_count += changed
            if not changed:
                conflicting_tailscale_count += 1

        xray_placeholders = ", ".join("?" for _ in LEGACY_XRAY_SUBJECT_TYPES)
        # Preserve rows with conflicting ownership or a canonical stable-key
        # collision for explicit reconciliation. Never merge identities or intent.
        xray_candidates = connection.execute(
            f"""
            SELECT subject_id, subject_type, stable_key, display_name
            FROM subjects AS legacy
            WHERE subject_type IN ({xray_placeholders})
              AND (implementation_kind IS NULL OR implementation_kind IN ('', 'unknown', 'xray'))
              AND subject_role IN ('unknown', 'vless_client')
            ORDER BY created_at, subject_id
            """,
            LEGACY_XRAY_SUBJECT_TYPES,
        ).fetchall()
        normalized_xray_count = 0
        for row in xray_candidates:
            normalized_xray_count += connection.execute(
                """
                UPDATE subjects AS legacy
                SET subject_type = 'explicit_external_client',
                    subject_role = 'vless_client',
                    implementation_kind = 'xray',
                    updated_at = CURRENT_TIMESTAMP
                WHERE subject_id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM subjects AS canonical
                      WHERE canonical.subject_type = 'explicit_external_client'
                        AND canonical.stable_key = legacy.stable_key
                        AND canonical.is_deleted = 0 AND legacy.is_deleted = 0
                        AND canonical.subject_id != legacy.subject_id
                  )
                """,
                (row["subject_id"],),
            ).rowcount

    result = {
        "legacy_xray_subjects_count": len(xray_candidates),
        "normalized_explicit_external_client_count": normalized_xray_count,
        "conflicting_xray_subjects_count": len(xray_candidates) - normalized_xray_count,
        "conflicting_tailscale_subjects_count": conflicting_tailscale_count,
        "legacy_tailscale_subjects_count": len(legacy_rows),
        "normalized_external_network_client_count": normalized_count,
        "subjects": legacy_rows,
    }

    if normalized_count > 0 or normalized_xray_count > 0 or conflicting_tailscale_count or result["conflicting_xray_subjects_count"]:
        write_technical_log(
            component="bootstrap",
            event_type="subject_taxonomy_normalized",
            message="Legacy subject taxonomy normalization completed.",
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

    # The helper always consumes the manifest as its second argument.
    extra_args = [str(last_good_nft_path) if last_good_nft_path.exists() else "", str(applied_manifest_path)]

    try:
        script_result = DEFAULT_SCRIPT_RUNNER.run("dataplane_check", extra_args=extra_args)
    except (ScriptRunnerError, OSError, UnicodeError):
        return None
    if script_result.ok is not True:
        return None

    from fwrouter_api.services.artifacts import decode_artifact_json

    try:
        payload = decode_artifact_json(script_result.stdout or "{}")
    except ValueError:
        return None

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    payload["artifact_consistency"] = applied_nft_markers_match_live(applied_nft_path)
    return payload


def _live_dataplane_missing(payload: dict[str, Any] | None) -> bool:
    from fwrouter_api.services.dataplane_nft_constants import owned_table_ready

    return not owned_table_ready(payload)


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
    if not isinstance(adapter, dict) or adapter.get("ready") is not True:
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
        if last_probe.get("ready") is True:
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


def _startup_apply_readiness(
    *, mode: str, routing: dict[str, Any], live: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Schedule an owned selective repair only via the fenced apply job."""
    from fwrouter_api.services.runtime_adapters import vpn_runtime_owner_absent

    if mode != "selective" or not vpn_runtime_owner_absent():
        return _wait_for_startup_vpn_dataplane_ready(mode=mode), {}

    # No adapter can become ready by polling. Unknown live state is not
    # authority to rebuild a missing table or switch to DIRECT.
    deferred = {"ready": False, "skipped": True, "reason": "core_only_selective_recovery_unproven"}
    if not (
        routing.get("desired_mode") == routing.get("applied_mode") == "selective"
        and routing.get("selective_default") == "direct" and routing.get("server_mode") == "auto"
        and routing.get("apply_state") == "clean"
    ):
        return deferred, {}
    probe = live if live is not None else probe_live_global_mode()
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.native_proof import owned_nft_table_absent, read_owned_core_apply_history
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    observed = (probe.get("ok") is True and probe.get("table_exists") is True
                and probe.get("mode") in {"direct", "selective"})
    if not observed and not owned_nft_table_absent(probe):
        return deferred, {}
    try:
        with db_session() as connection:
            revision = read_core_intent_revision(connection)
            selection = read_selection_revision(connection)
        history = read_owned_core_apply_history(routing=routing, core_revision=revision)
    except (OSError, sqlite3.Error, ValueError):
        return deferred, {}
    previous = history.get("input") if history else None
    if not isinstance(previous, dict) or previous.get("core_only_selective") is not True:
        # A missing module row alone is not proof of a Core-only installation.
        if managed_component_available("vpn"):
            return _wait_for_startup_vpn_dataplane_ready(mode=mode), {}
        return deferred, {}
    return {"ready": True, "skipped": True, "reason": "core_only_selective_recheck"}, {
        "expected_core_revision": revision,
        "expected_selection_revision": selection,
        "expected_core_snapshot": ["enabled", "managed", "clean"],
        "require_core_only_reapply": True,
    }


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

    readiness, fences = _startup_apply_readiness(mode=recovery_mode, routing=persisted_intent["routing"])
    result["vpn_dataplane_readiness"] = readiness
    if readiness.get("ready") is not True:
        result["recovery_skipped"] = True
        result["recovery_skip_reason"] = (
            readiness["reason"] if readiness.get("skipped") else "startup_vpn_dataplane_not_ready"
        )
        write_technical_log(
            component="bootstrap",
            event_type="startup_live_routing_recovery_deferred",
            level="warning",
            message="Startup deferred live routing recovery because readiness was not proven.",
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
        startup_routing=persisted_intent["routing"],
        **fences,
    )
    result["recovery"] = recovery
    result["recovered"] = recovery.get("ok") is True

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
                    and runtime_adapter.get("ready") is True
                    and runtime_adapter.get("lifecycle_mode") == "managed"
                    and runtime_operations is not None
                    and selector_capabilities.issubset(capabilities)
                )
                skip_reason = "vpn_module_not_enabled_managed"
            else:
                allowed = bool(
                    adapter_id
                    and adapter_id != "none"
                    and runtime_adapter.get("ready") is True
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
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise ValueError("Invalid selector response")
    except Exception:
        result = {
            "ok": False, "changed": False, "restored": False,
            "error": "Selector recovery could not be verified.",
        }
        write_technical_log(
            component="bootstrap",
            event_type="startup_mihomo_selector_restore_failed",
            message="Failed to restore Mihomo selector state during backend startup.",
            details=result,
        )
        return result

    result["restored"] = result["ok"] and not result.get("skipped")
    result["changed"] = result["restored"] and _mihomo_selector_restore_changed(result)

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
        if mode_matches and persisted_intent["routing"].get("apply_state") != "clean":
            from fwrouter_api.services.apply_orchestrator_commits import repair_failed_startup_routing

            repaired = repair_failed_startup_routing(persisted_intent["routing"])
            result["runtime_state_repaired"] = repaired is not None
            result["runtime_state_repair"] = repaired
        return result

    fences = {}
    if intended_mode in {"selective", "vpn"}:
        readiness, fences = _startup_apply_readiness(
            mode=intended_mode, routing=persisted_intent["routing"], live=live_probe,
        )
        result["vpn_dataplane_readiness"] = readiness
        if readiness.get("ready") is not True:
            result["reapply_required"] = False
            result["reapply_skipped"] = True
            result["reapply_skip_reason"] = (
                readiness["reason"] if readiness.get("skipped") else "startup_vpn_dataplane_not_ready"
            )
            return result

    recovery = apply_global_mode_immediately(
        intended_mode, requested_by="startup-intended-recovery", startup_routing=persisted_intent["routing"], **fences,
    )
    result["recovery"] = recovery
    result["reapplied"] = recovery.get("ok") is True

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
    from fwrouter_api.services.apply_orchestrator_state import read_scoped_recovery_subjects

    return read_scoped_recovery_subjects()


def _read_live_classify_chain() -> dict[str, Any]:
    from fwrouter_api.services.dataplane_live import _probe_live_global_mode_uncached

    return _probe_live_global_mode_uncached()


def recover_startup_scoped_subject_routing() -> dict[str, Any]:
    """Re-materialize persisted scoped client rules after backend restart.

    Global live mode can legitimately be `direct` while selected LAN/Tailscale
    clients are scoped `selective`/`vpn`. Startup drift checks that only inspect
    the global fallback therefore miss a broken live dataplane where SQLite says
    the subject is applied but `fwrouter_classify` lacks the scoped rules.
    """

    subjects = _read_persisted_scoped_routing_subjects()
    classify = _read_live_classify_chain() if subjects else {}
    from fwrouter_api.services.dataplane_live import scoped_rule_identities

    readable = classify.get("ok") is True and isinstance(classify.get("raw_chain"), str)
    selective_default = None
    if readable and any(subject["desired_mode"] == "selective" for subject in subjects):
        with db_session() as connection:
            row = connection.execute("SELECT selective_default FROM routing_global_state WHERE id=1").fetchone()
        selective_default = row[0] if row else None
    present = scoped_rule_identities(
        classify["raw_chain"], selective_default=selective_default,
        matchers={row["subject_id"]: row.get("matcher") for row in subjects},
    ) if readable else set()
    missing_subjects = [
        subject for subject in subjects
        if readable and (subject["subject_id"], subject["desired_mode"]) not in present
    ]
    result = {
        "persisted_scoped_subjects_count": len(subjects),
        "missing_scoped_subjects_count": len(missing_subjects),
        "missing_subject_ids": [str(subject.get("subject_id")) for subject in missing_subjects],
        "classify_probe_ok": readable,
        "classify_error_code": classify.get("error_code"),
        "reapply_required": bool(missing_subjects),
        "reapplied": False,
    }

    if not result["reapply_required"]:
        if subjects and not readable:
            result.update(reapply_skipped=True, reapply_skip_reason="scoped_classify_unverified")
        return result

    target = missing_subjects[0]
    subject_id = str(target.get("subject_id") or "")
    mode = str(target.get("desired_mode") or target.get("applied_mode") or "").strip().lower()
    if not subject_id or mode not in {"direct", "selective", "vpn"}:
        result["reapply_skipped"] = True
        result["reapply_skip_reason"] = "invalid_scoped_subject_recovery_target"
        return result

    from fwrouter_api.services.apply_orchestrator import run_apply_mutation
    from fwrouter_api.services.apply_orchestrator_constants import INTENT_RESTORE_SCOPED_RULES

    recovery = run_apply_mutation(
        intent=INTENT_RESTORE_SCOPED_RULES,
        payload={"subject_id": subject_id, "mode": mode},
        requested_by="startup-scoped-subject-recovery",
    )
    result["recovery"] = recovery
    result["reapplied"] = recovery.get("ok") is True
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
        if global_runtime_repaired and persisted_intent["routing"].get("apply_state") != "clean":
            from fwrouter_api.services.apply_orchestrator_commits import repair_failed_startup_routing

            repaired = repair_failed_startup_routing(persisted_intent["routing"])
            result["global_runtime_repair"].update(
                routing=repaired, repaired=repaired is not None, committed=repaired is not None,
            )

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
        if module is None or not managed_component_available("xray"):
            from fwrouter_api.services.xray_subscription_service import (
                subscription_inventory_checkpoint_write_gate,
            )

            checkpoint_gate = subscription_inventory_checkpoint_write_gate()
            if checkpoint_gate.get("ok") is not True:
                write_technical_log(
                    component="bootstrap",
                    event_type="startup_xray_subscription_profiles_failed",
                    level="warning",
                    message="Backend startup could not verify the Xray generation checkpoint.",
                    details=checkpoint_gate,
                )
                return checkpoint_gate
            if module is not None:
                return {"ok": True, "status": "skipped", "reason": "xray_adapter_unavailable",
                        "last_good_retained": True}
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
            if type(result.get("ok")) is not bool:
                raise ValueError("Invalid Xray completion state")
            if result["ok"] and result.get("status") == "success":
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
                        "ok": final_mihomo.get("ok") is True,
                        "reconcile_action": final_mihomo.get("reconcile_action"),
                        "reconcile_reason": final_mihomo.get("reconcile_reason"),
                    }
                    if final_mihomo.get("ok") is not True:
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
                        if not _verified_promotion_counts(promoted):
                            raise ValueError("Invalid Xray promotion receipt")
                        result["public_profile_promote"] = {
                            key: promoted[key] for key in ("profiles_count", "nodes_count")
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
    except Exception:
        result = {
            "ok": False,
            "status": "failed",
            "error_code": "STARTUP_XRAY_PROFILE_RECONCILE_FAILED",
            "error_message": "Xray startup reconciliation could not be verified.",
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

    try:
        with xray_writer_guard(timeout_seconds=5.0):
            pending = get_xray_vpn_auto_pending_state()
            if not isinstance(pending, dict) or type(pending.get("pending")) is not bool:
                raise ValueError("Invalid pending Xray state")
            if _pending_fixed_owner(pending):
                # Leave retry and completion to the fixed owner, but still surface
                # any outstanding Xray checkpoint before reporting deferral.
                from fwrouter_api.services.xray_subscription_service import (
                    subscription_inventory_checkpoint_write_gate,
                )

                checkpoint = subscription_inventory_checkpoint_write_gate()
                if checkpoint.get("ok") is not True:
                    return checkpoint
                return {"ok": False, "status": "pending", "reason": "fixed_owner_pending",
                        "pending": True, "last_good_retained": True}
            revision = pending.get("revision") if pending.get("pending") else None
            if pending.get("pending") and (type(revision) is not int or revision < 1):
                raise ValueError("Invalid pending Xray revision")
            result = _recover_startup_xray_subscription_profiles_under_guard()
            auto_result = result.get("vpn_auto_reconcile") if isinstance(result.get("vpn_auto_reconcile"), dict) else result
            full_success = bool(
                revision is not None
                and result.get("ok") is True and result.get("status") == "success"
                and result.get("inventory_authority") == "persisted_success"
                and auto_result.get("ok") is True and auto_result.get("status") == "success"
                and isinstance(result.get("final_mihomo_reconcile"), dict)
                and result["final_mihomo_reconcile"].get("ok") is True
                and _verified_promotion_counts(result.get("public_profile_promote"))
            )
            if full_success:
                result["pending_revision_cleared"] = clear_pending_revision_after_success(revision)
            return result
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
        # Admission or metadata failure cannot prove completion. Preserve the
        # pending owner and allow independent startup work (including DNS).
        return {"ok": False, "status": "pending", "stage": "generation_recovery",
                "error_code": "XRAY_STARTUP_RECOVERY_UNAVAILABLE", "pending": True}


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
            "legacy_xray_subjects_count": 0,
            "normalized_explicit_external_client_count": 0,
            "conflicting_xray_subjects_count": 0,
            "conflicting_tailscale_subjects_count": 0,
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

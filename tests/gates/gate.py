#!/usr/bin/env python3
"""Deterministic, fail-closed FWRouter test gate planner and reporter.

This file deliberately uses only the Python standard library.  Test commands are
executed serially and always receive explicit time and artifact bounds.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import queue
import signal
import shutil
import stat
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
GATES = ROOT / "tests" / "gates"
MANIFEST = GATES / "manifest.json"
REPORT_DIR = ROOT / "knowledge" / "audits" / "test_architecture_cicd_2026-10-04" / "reports"
SCHEMA_VERSION = 2
TOOL_VERSION = "fwrouter-test-gate/3"
ROUTINE_SHARD_GROUPS = (
    "core-state",
    "routing-adapters",
    "services-events",
    "ui-tooling",
    "api-persistence-contracts",
    "ui-provider-contracts",
    "local-integration",
    "installer-startup",
)
ROUTINE_SHARD_DOMAINS = {
    "core-state": {"core", "state", "topology"},
    "routing-adapters": {"routing", "rules", "mihomo", "selector", "protocol", "xray", "subscription", "network"},
    "services-events": {"events", "runtime", "watchdog", "jobs", "maintenance", "homeassistant"},
    "ui-tooling": {"ui", "test-infrastructure"},
    "api-persistence-contracts": {"api-contract", "database"},
    "ui-provider-contracts": {"provider", "ui"},
    "local-integration": {"api-contract", "core", "database", "mihomo", "protocol", "provider", "routing",
                          "runtime", "subscription", "watchdog", "xray", "application-acceptance"},
    "installer-startup": {"installer"},
}


def routine_shard_group_for_row(row: dict[str, Any]) -> str:
    """Assign one visible execution owner without changing the manifest test level."""
    path, domain = row.get("path", ""), row.get("domain")
    if path.startswith("installer/") or domain == "installer":
        return "installer-startup"
    if domain == "ui" and path in UI_PROVIDER_CONTRACT_PATHS:
        return "ui-provider-contracts"
    # Hosted/native suites retain their logical domain owner and are explicitly
    # deferred from routine execution; their profile job owns the actual run.
    if row.get("execution_profile"):
        if domain == "application-acceptance":
            return "local-integration"
        if domain in {"provider", "ui"}:
            return "ui-provider-contracts"
        if domain in {"api-contract", "database"}:
            return "api-persistence-contracts"
        if domain in {"core", "state", "topology"}:
            return "core-state"
        if domain in {"routing", "selector", "xray", "mihomo", "subscription", "protocol", "rules", "network"}:
            return "routing-adapters"
        if domain in {"events", "runtime", "watchdog", "jobs", "maintenance", "homeassistant"}:
            return "services-events"
        if domain == "test-infrastructure":
            return "ui-tooling"
        raise GateError(f"execution profile has no reviewed shard owner: {path}")
    if row.get("primary_level") == "L3":
        return "local-integration"
    if row.get("primary_level") == "L2" and domain in {"api-contract", "database"}:
        return "api-persistence-contracts"
    if row.get("primary_level") == "L2" and domain in {"provider", "ui"}:
        return "ui-provider-contracts"
    if domain in {"core", "state", "topology"}:
        return "core-state"
    if domain in {"routing", "selector", "xray", "mihomo", "subscription", "protocol", "rules", "network"}:
        return "routing-adapters"
    if domain in {"events", "runtime", "watchdog", "jobs", "maintenance", "homeassistant"}:
        return "services-events"
    if domain in {"ui", "test-infrastructure"}:
        return "ui-tooling"
    if domain in {"api-contract", "database"}:
        return "api-persistence-contracts"
    if domain == "provider":
        return "ui-provider-contracts"
    if domain == "application-acceptance":
        return "local-integration"
    raise GateError(f"test file has no reviewed routine shard owner: {path}")
UI_PROVIDER_CONTRACT_PATHS = {
    "ui/tests/admin-provider-members.test.js",
    "ui/tests/settings-provider-controls.test.js",
}
MAX_REPORT_BYTES = 8 * 1024 * 1024
RUFF_VERSION = "0.17.0"
RUFF_CONFIG = ROOT / "ruff.toml"
RUFF_CHANGED_RULES = "F,E9"
RUFF_GLOBAL_RULES = "F,E9"
MAX_RUFF_PATHS = 512
MAX_RUFF_OUTPUT_BYTES = 32768
LEVELS = {f"L{i}" for i in range(8)}
PACKET_EXECUTION_PROFILE = "hosted-kernel-packet"
KERNEL_DATAPLANE_EXECUTION_PROFILE = "hosted-kernel-dataplane"
PROVIDER_COHORT_SUITE = "provider-cohort"
PROVIDER_COHORT_NODEIDS = {
    "tests/application_acceptance/test_browser_locale.py::test_real_chromium_provider_exclusive_control_persists_and_excludes_auto_candidate",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_core_subscription_provider_discovery_exclusive_intent_and_real_mihomo_child",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_provider_failure_applies_emergency_direct_and_failed_reentry_stays_direct",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_handoff_rejects_stale_selection_after_real_selector_wins_probe_race",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_rejects_old_probe_after_real_mihomo_incarnation_change",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_fences_concurrent_public_exclusive_intent_change",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-timeout]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-rate-limited]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-malformed]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_status_controls_real_core_apply_and_native_mihomo_parity[unknown-status-neutral]",
    "tests/application_acceptance/test_xray_generation.py::test_xray_generation_fence_rejects_replaced_native_incarnation",
    "tests/application_acceptance/test_xray_generation.py::test_unverified_subscription_inventory_stays_pending_across_startup_until_native_retry",
}
ROUTINE_PROFILE_CARVEOUTS = {
    ("backend/tests/test_xray.py", "test_legacy_subscription_get_is_read_only"),
    ("backend/tests/test_xray.py", "test_vpn_auto_invalid_stage_keeps_database_and_active_xray_unchanged"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_detects_happ"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_explicit_happ_format_wins"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_explicit_clash_format_wins"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_explicit_raw_vless_format_wins"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_rejects_removed_happ_json_format"),
    ("backend/tests/test_xray.py", "test_public_subscription_route_rejects_removed_happ_full_json_format"),
    ("backend/tests/test_xray.py", "test_public_subscription_request_id_header_policy"),
    ("backend/tests/test_xray.py", "test_public_subscription_middleware_preserves_context_and_propagates_errors"),
}

# Exact, reviewed exclusions.  These policies are mirrored in manifest.json so
# the plan digest binds them, but the source registry remains authoritative:
# a manifest edit cannot authorize a new SKIP.
RETIRED_QEMU_NODEIDS = {
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_checkout_source_mismatch_is_rejected",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_dirty_checkout_is_rejected_even_when_head_sha_matches",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_guest_backing_chain_or_disk_overrun_is_rejected_before_qemu",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_guest_boot_systemd_reboot_and_cleanup_failures_never_pass",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_missing_or_invalid_capability_pin_and_headroom_fail_closed",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_missing_pin_is_structured_admission_incomplete",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_qemu_guest_cleanup_reaps_only_its_owned_process_group",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_qemu_guest_reboot_rechecks_new_boot_and_required_readiness",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_qemu_guest_uuid_debian_identity_and_systemd_probes_are_pinned",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_qga_delimited_sync_frames_command_and_closes_descriptor",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_qga_partial_slow_drip_frame_cannot_extend_absolute_deadline",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_real_command_spec_is_tcg_and_user_network_without_host_passthrough",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_reboot_uses_one_deadline_instead_of_boot_timeout_per_retry",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_successful_controller_flow_is_nonpromotional_and_cleans_up",
    "tests/gates/test_host_qualification.py::HostQualificationTests::test_timeouts_must_be_finite_and_bounded",
}
MANUAL_HOST_NODEID = "tests/gates/test_manual_host_smoke.py::HostSmokeTests::test_manual_live_readonly_host_smoke"
SKIP_POLICY_REGISTRY: dict[str, dict[str, Any]] = {
    nodeid: {"reason_code": "retired_qemu", "owner": "ui-tooling",
             "environment": "retired-qemu-controller", "capabilities": [],
             "manual_phase": "retired", "disposition": "retired; QEMU controller rejected"}
    for nodeid in sorted(RETIRED_QEMU_NODEIDS)
}
SKIP_POLICY_REGISTRY[MANUAL_HOST_NODEID] = {
    "reason_code": "host_environment_unavailable", "owner": "ui-tooling",
    "environment": "deployed-host", "capabilities": ["installed-services", "readonly-live-smoke"],
    "manual_phase": "post-deployment", "disposition": "manual-only; explicit opt-in required",
}
UNIT_FIXTURE_PATHS = (
    "backend/tests/test_apply_pipeline.py",
    "backend/tests/test_bootstrap.py",
    "backend/tests/test_client_lifecycle.py",
    "backend/tests/test_control_plane_transfer.py",
    "backend/tests/test_core_bypass.py",
    "backend/tests/test_custom_servers.py",
    "backend/tests/test_database_admin.py",
    "backend/tests/test_dataplane_global.py",
    "backend/tests/test_mihomo_config_runtime.py",
    "backend/tests/test_mihomo_staged_candidate.py",
    "backend/tests/test_provider_recovery.py",
    "backend/tests/test_rules.py",
    "backend/tests/test_runtime_summary.py",
    "backend/tests/test_scoped_egress.py",
    "backend/tests/test_state_projection_subjects.py",
    "backend/tests/test_state_projection_modules.py",
    "backend/tests/test_state_projection_xray.py",
    "backend/tests/test_state_routes.py",
    "backend/tests/test_system_subjects.py",
    "backend/tests/test_tailscale_module.py",
    "backend/tests/test_xray_debounce.py",
    "backend/tests/test_isolation_bootstrap.py",
    "installer/tests/test_homeassistant_action.py",
    "ui/tests/settings-events.test.js",
)
UNIT_FIXTURE_RESIDUAL_PATHS = (
    "backend/tests/test_core_bypass.py",
    "backend/tests/test_reconcile_watchdog.py",
    "backend/tests/test_routing_global_wave1.py",
    "backend/tests/test_runtime_logs.py",
    "backend/tests/test_selector.py",
    "backend/tests/test_watchdog.py",
)
UNIT_FIXTURE_ACCEPTANCE_TAIL_PATHS = (
    "backend/tests/test_apply_pipeline.py",
    "installer/test-install.sh",
    "tests/gates/test_gate_contract.py",
    "tests/gates/test_acceptance_contract.py",
    "backend/tests/test_live_probe_cache.py",
    "backend/tests/test_runtime_prewarm.py",
    "backend/tests/test_main_startup_scrub.py",
    "backend/tests/test_ui_state.py",
    "backend/tests/test_state_routes.py",
)
UNIT_FIXTURE_COHORTS = {
    "default": UNIT_FIXTURE_PATHS,
    "residual": UNIT_FIXTURE_RESIDUAL_PATHS,
    "acceptance-tail": UNIT_FIXTURE_ACCEPTANCE_TAIL_PATHS,
}
PACKET_EXECUTION_PATH = "tests/application_acceptance/test_packet_dataplane.py"
PACKET_SCALE_EXECUTION_PATH = "tests/application_acceptance/test_runtime_scale.py"
EXECUTION_PROFILES = {"qualified-child-process", "hosted-isolated-compose",
                      KERNEL_DATAPLANE_EXECUTION_PROFILE, PACKET_EXECUTION_PROFILE}
TEST_FILE_GLOBS = (
    "backend/tests/test_*.py",
    "dev-ui/lab/test_*.py",
    "ui/tests/*.test.js",
    "installer/tests/test_*.py",
    "installer/test-install.sh",
    "integrations/homeassistant/tests/test_*.py",
    "tests/application_acceptance/test_*.py",
    "tests/gates/test_*.py",
    "tests/acceptance/test_*.py",
)
RUNNER_CONTRACTS = {
    "pytest": {"identity_adapter": "pytest-nodeid", "environment": "python", "capabilities": ["python", "pytest"]},
    "node": {"identity_adapter": "node-tap", "environment": "node", "capabilities": ["node", "tap"]},
    "shell": {"identity_adapter": "declared-shell-case", "environment": "shell", "capabilities": ["posix-shell"]},
    "qualified-child": {"identity_adapter": "qualified-scenario-nodeid", "environment": "qualified-child", "capabilities": ["isolated-process", "exact-scenario"]},
    "hosted-compose": {"identity_adapter": "qualified-scenario-nodeid", "environment": "hosted-compose", "capabilities": ["compose-isolation", "exact-scenario"]},
    "hosted-kernel": {"identity_adapter": "qualified-scenario-nodeid", "environment": "hosted-kernel", "capabilities": ["kernel-network", "packet-capture", "exact-scenario"]},
}
STDLIB_CONTRACT_PATHS = {
    "tests/gates/test_core_snapshot_recovery_contract.py",
    "tests/gates/test_acceptance_contract.py", "tests/gates/test_gate_contract.py",
    "tests/gates/test_smoke_contract.py", "tests/gates/test_network_fixture_contract.py",
    "tests/gates/test_subscription_identity_contract.py",
    "tests/gates/test_evidence_bundle.py",
    "tests/gates/test_routine_shards.py",
    "tests/gates/test_visibility_report.py",
    "tests/gates/test_l6_ci.py",
    "tests/acceptance/test_dependency_image_contract.py",
    "tests/acceptance/test_consume_dependency_image_contract.py",
}


class GateError(RuntimeError):
    pass


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _staging_gate_evidence(plan: dict[str, Any]) -> dict[str, Any]:
    deferred = sorted(plan.get("deferred_staging_suites", []))
    return {
        "deferred_staging_suites": deferred,
        "staging_gate_status": "NOTRUN_RELEASE_GATE" if deferred else "not_applicable",
    }


def load_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateError(f"cannot read manifest {path}: {exc}") from exc
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise GateError("unsupported or missing manifest schema_version")
    if not isinstance(manifest.get("version"), str) or not manifest["version"]:
        raise GateError("manifest version must be a nonempty string")
    if manifest.get("runner_contracts") != RUNNER_CONTRACTS:
        raise GateError("manifest runner_contracts differ from the closed supported registry")
    if manifest.get("candidate_exclusions") != []:
        raise GateError("manifest candidate_exclusions differ from the reviewed empty exclusion register")
    if manifest.get("node_skip_policies") != [
            {"nodeid": nodeid, **policy} for nodeid, policy in sorted(SKIP_POLICY_REGISTRY.items())]:
        raise GateError("manifest node_skip_policies differ from the closed reviewed registry")
    rows = manifest.get("test_files")
    if not isinstance(rows, list) or not rows:
        raise GateError("manifest test_files must be a nonempty list")
    seen: set[str] = set()
    seen_ids: set[str] = set()
    for row in rows:
        required = {
            "path", "id", "domain", "primary_level", "fixture_owner",
            "runtime_dependencies", "isolation", "network", "destructive",
            "slow", "timeout_seconds", "max_output_bytes", "max_artifact_bytes", "runner",
        }
        if not isinstance(row, dict) or not required <= row.keys():
            raise GateError(f"manifest row lacks required fields: {row!r}")
        path = row["path"]
        if not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts:
            raise GateError(f"invalid repository-relative test path: {path!r}")
        if path in seen:
            raise GateError(f"duplicate test path: {path}")
        seen.add(path)
        suite_id = row["id"]
        if not isinstance(suite_id, str) or not suite_id or suite_id in seen_ids:
            raise GateError(f"missing or duplicate suite ID: {suite_id!r}")
        seen_ids.add(suite_id)
        profile = row.get("execution_profile")
        if profile is not None and profile not in EXECUTION_PROFILES:
            raise GateError(f"{path}: unknown execution_profile")
        runner_name = row["runner"]
        contract = RUNNER_CONTRACTS.get(runner_name)
        if contract is None:
            raise GateError(f"{path}: unknown runner contract {runner_name!r}")
        if row.get("required_capabilities", contract["capabilities"]) != contract["capabilities"]:
            raise GateError(f"{path}: runner capabilities cannot weaken the closed contract")
        if row["primary_level"] not in LEVELS:
            raise GateError(f"{path}: invalid primary_level")
        if row["primary_level"] in {"L0", "L5", "L6"}:
            raise GateError(f"{path}: L0/L5/L6 are policies, not primary test levels")
        if not row["domain"] or not row["fixture_owner"] or not isinstance(row["runtime_dependencies"], list):
            raise GateError(f"{path}: domain, fixture_owner and runtime_dependencies are required")
        for field in ("timeout_seconds", "max_output_bytes", "max_artifact_bytes"):
            if not isinstance(row[field], int) or row[field] <= 0:
                raise GateError(f"{path}: {field} must be a positive integer")
        if row["slow"] not in (True, False, "unknown"):
            raise GateError(f"{path}: slow must be true, false or unknown")
        if not isinstance(row["destructive"], bool):
            raise GateError(f"{path}: destructive must be boolean")
        if profile == KERNEL_DATAPLANE_EXECUTION_PROFILE:
            raise GateError(f"{path}: hosted-kernel-dataplane is reserved for exact provider-cohort node bindings")
        if profile == PACKET_EXECUTION_PROFILE and (
            path not in {PACKET_EXECUTION_PATH, PACKET_SCALE_EXECUTION_PATH}
            or row.get("id") != ("application-packet-dataplane" if path == PACKET_EXECUTION_PATH
                                  else "application-runtime-scale")
            or row.get("domain") != "application-acceptance"
            or row.get("primary_level") != "L3"
            or row.get("native") is not True
            or row.get("opt_in") is not True
        ):
            raise GateError(f"{path}: hosted-kernel-packet is reserved for the exact opt-in L3 packet suite")
        if row.get("native") is True and profile not in EXECUTION_PROFILES:
            raise GateError(f"{path}: native suites require an explicit qualified execution profile")
        suffix = Path(path).suffix.lower()
        if profile:
            expected_runner = {
                "qualified-child-process": "qualified-child",
                "hosted-isolated-compose": "hosted-compose",
                PACKET_EXECUTION_PROFILE: "hosted-kernel",
                KERNEL_DATAPLANE_EXECUTION_PROFILE: "hosted-kernel",
            }[profile]
            if runner_name != expected_runner or suffix != ".py":
                raise GateError(f"{path}: execution profile requires its exact qualified Python runner")
        else:
            compatible_extensions = {
                "pytest": {".py"}, "node": {".js", ".cjs", ".mjs"}, "shell": {".sh"},
            }
            if runner_name not in compatible_extensions or suffix not in compatible_extensions[runner_name]:
                raise GateError(f"{path}: runner contract is incompatible with the declared test extension")
    rows_by_path = {row["path"]: row for row in rows}
    for nodeid, policy in SKIP_POLICY_REGISTRY.items():
        target = rows_by_path.get(nodeid.split("::", 1)[0])
        if (target is None or target.get("runner") != "pytest"
                or target.get("execution_group") != policy["owner"]
                or target.get("native") is not False or target.get("execution_profile") is not None
                or target.get("primary_level") == "L7" or target.get("destructive") is not False
                or target.get("opt_in") is not False):
            raise GateError(f"node skip policy is detached from a safe routine pytest suite: {nodeid}")
    node_profiles = manifest.get("node_execution_profiles", [])
    if not isinstance(node_profiles, list):
        raise GateError("node_execution_profiles must be a list")
    node_profile_ids: set[str] = set()
    for row in node_profiles:
        nodeid = row.get("nodeid") if isinstance(row, dict) else None
        if (not isinstance(nodeid, str) or nodeid in node_profile_ids
                or row.get("suite") != PROVIDER_COHORT_SUITE
                or row.get("execution_profile") != KERNEL_DATAPLANE_EXECUTION_PROFILE
                or not nodeid.startswith("tests/application_acceptance/") or "::" not in nodeid):
            raise GateError("node execution profiles are reserved for exact hosted provider-cohort nodes")
        node_profile_ids.add(nodeid)
    if node_profile_ids != PROVIDER_COHORT_NODEIDS:
        raise GateError("manifest must bind the exact 12 provider-cohort nodes to hosted-kernel-dataplane")
    overrides = manifest.get("node_overrides", [])
    if not isinstance(overrides, list):
        raise GateError("node_overrides must be a list")
    override_ids: set[tuple[str, str]] = set()
    routine_profile_carveouts: set[tuple[str, str]] = set()
    for row in overrides:
        key = (row.get("path", ""), row.get("node", ""))
        if key in override_ids or key[0] not in seen or not key[1]:
            raise GateError(f"invalid or duplicate node override: {row!r}")
        override_ids.add(key)
        if row.get("primary_level") not in LEVELS - {"L0", "L5", "L6"}:
            raise GateError(f"node override must have one primary level: {row!r}")
        if "execution_profile" in row:
            # Presence is meaningful: an explicit null is the narrowly reviewed
            # routine carve-out; omitting the key inherits the file profile.
            routine_profile_carveouts.add(key)
            base = next(item for item in manifest["test_files"] if item["path"] == key[0])
            if row["execution_profile"] is not None or base.get("execution_profile") not in EXECUTION_PROFILES:
                raise GateError(f"routine node overrides may only carve exact nodes out of a profiled file: {row!r}")
    override_nodeids = {f"{path}::{node}" for path, node in override_ids}
    if override_nodeids & node_profile_ids:
        raise GateError("duplicate test-node ownership across node profiles and overrides")
    if routine_profile_carveouts != ROUTINE_PROFILE_CARVEOUTS:
        raise GateError("manifest must preserve the exact reviewed routine Xray node carve-outs")
    rules = manifest.get("path_rules")
    if not isinstance(rules, list) or not rules:
        raise GateError("path_rules must be a nonempty deterministic mapping")
    for rule in rules:
        if not isinstance(rule.get("glob"), str) or not rule.get("domains"):
            raise GateError(f"invalid path rule: {rule!r}")
        for native_path in rule.get("required_native", []):
            native = next((row for row in rows if row["path"] == native_path), None)
            if native is None or native.get("native") is not True or native.get("opt_in") is not True:
                raise GateError(f"required_native must name a declared opt-in native suite: {native_path}")
            if native["primary_level"] == "L7" or native.get("destructive"):
                raise GateError(f"required_native cannot force an L7/destructive staging suite: {native_path}")
    graph = manifest.get("domain_dependencies")
    if not isinstance(graph, dict):
        raise GateError("domain_dependencies must be a domain-to-list mapping")
    known_domains = {row["domain"] for row in rows} | {
        domain for rule in rules for domain in rule["domains"]
    }
    if set(graph) != known_domains:
        raise GateError("domain_dependencies keys must exactly match declared domains")
    for domain, dependencies in graph.items():
        if (not isinstance(dependencies, list)
                or any(not isinstance(item, str) or item not in known_domains for item in dependencies)
                or len(dependencies) != len(set(dependencies))):
            raise GateError(f"{domain}: dependencies must be unique declared domains")
    policies = manifest.get("policies", {})
    for policy in ("default", "L5", "L6", "L7"):
        if not isinstance(policies.get(policy), dict):
            raise GateError(f"missing {policy} policy")
    for level in policies["default"].get("required_levels", []):
        if level not in {"L0", "L1", "L2", "L3", "L4"}:
            raise GateError(f"invalid default required level: {level}")
    for item in policies["L5"].get("anchors", []):
        if item not in seen:
            raise GateError(f"unknown L5 anchor: {item}")
        anchor = next(row for row in rows if row["path"] == item)
        if anchor["primary_level"] == "L7" or anchor.get("destructive"):
            raise GateError(f"L5 anchor cannot force an L7/destructive staging suite: {item}")


def validate_authorized_node_skips(manifest: dict[str, Any], node_status: dict[str, str],
                                   authorized_skip_reasons: Any, *,
                                   required_paths: set[str] | None = None) -> None:
    """Validate exact reviewed SKIPs at execution and replay boundaries."""
    policies = {nodeid: policy for nodeid, policy in SKIP_POLICY_REGISTRY.items()}
    if manifest.get("node_skip_policies") != [
            {"nodeid": nodeid, **policy} for nodeid, policy in sorted(policies.items())]:
        raise GateError("manifest node skip policies differ from the closed registry")
    rows = {row["path"]: row for row in manifest["test_files"]}
    for nodeid in policies:
        row = rows.get(nodeid.split("::", 1)[0])
        if (row is None or row.get("runner") != "pytest" or row.get("execution_group") != policies[nodeid]["owner"]
                or row.get("native") is not False
                or row.get("execution_profile") is not None or row.get("primary_level") == "L7"
                or row.get("destructive") is True or row.get("opt_in") is not False):
            raise GateError(f"reviewed skip policy is detached from a safe routine pytest suite: {nodeid}")
    required_paths = required_paths or set()
    required_nodes = {nodeid for nodeid in policies if nodeid.split("::", 1)[0] in required_paths}
    missing = sorted(required_nodes - set(node_status))
    if missing:
        raise GateError("reviewed policy node missing from collected evidence: " + ", ".join(missing))
    for nodeid, status in node_status.items():
        if status == "skipped" and nodeid not in policies:
            raise GateError(f"unauthorized node SKIP: {nodeid}")
        if nodeid in policies and status != "skipped":
            raise GateError(f"reviewed host/retired node must remain SKIP in qualification evidence: {nodeid}")
    if not isinstance(authorized_skip_reasons, dict):
        raise GateError("authorized_skip_reasons must be a node-to-policy mapping")
    skipped = {nodeid for nodeid, status in node_status.items() if status == "skipped"}
    if set(authorized_skip_reasons) != skipped:
        raise GateError("authorized SKIP reasons do not exactly match skipped node IDs")
    for nodeid in sorted(skipped):
        expected_policy = {**policies[nodeid], "pytest_reason": node_skip_reason(policies[nodeid])}
        if authorized_skip_reasons[nodeid] != expected_policy:
            raise GateError(f"authorized SKIP reason differs from reviewed policy: {nodeid}")


def node_skip_reason(policy: dict[str, Any]) -> str:
    return f"FWROUTER_SKIP_POLICY[{policy['reason_code']}]: {policy['disposition']}"


def policy_complete_node_results(manifest: dict[str, Any], node_status: dict[str, str],
                                 authorized_skip_reasons: Any, *,
                                 required_paths: set[str] | None = None) -> bool:
    validate_authorized_node_skips(manifest, node_status, authorized_skip_reasons,
                                   required_paths=required_paths)
    return bool(node_status) and all(status in {"passed", "skipped"} for status in node_status.values())


def discover_test_files() -> set[str]:
    files: set[str] = set()
    for pattern in TEST_FILE_GLOBS:
        for path in ROOT.glob(pattern):
            if path.is_symlink():
                files.add(path.relative_to(ROOT).as_posix())
            elif path.is_file():
                files.add(path.relative_to(ROOT).as_posix())
    return files


def manifest_paths(manifest: dict[str, Any]) -> set[str]:
    return {row["path"] for row in manifest["test_files"]}


def runner_adapter(row: dict[str, Any], manifest: dict[str, Any]) -> str:
    """Resolve only an explicitly declared adapter from the closed registry."""
    contracts = manifest.get("runner_contracts")
    name = row.get("runner")
    contract = contracts.get(name) if isinstance(contracts, dict) else None
    adapter = contract.get("identity_adapter") if isinstance(contract, dict) else None
    if not isinstance(adapter, str) or adapter not in {
        "pytest-nodeid", "node-tap", "declared-shell-case", "qualified-scenario-nodeid",
    }:
        raise GateError(f"test row has no resolvable runner identity adapter: {row.get('path', '<unknown>')}")
    return adapter


def check_catalog(manifest: dict[str, Any]) -> list[str]:
    expected = discover_test_files()
    catalog = manifest_paths(manifest)
    missing = sorted(expected - catalog)
    stale = sorted(path for path in catalog - expected if not (ROOT / path).is_file())
    errors = [f"unclassified test file: {p}" for p in missing]
    errors.extend(f"catalog path does not exist: {p}" for p in stale)
    for path in sorted(catalog):
        candidate = ROOT / path
        try:
            candidate.resolve(strict=True).relative_to(ROOT.resolve(strict=True))
        except (OSError, ValueError):
            errors.append(f"catalog path escapes repository or is unresolved: {path}")
        if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents
                                         if parent != ROOT and ROOT in parent.parents):
            errors.append(f"catalog test path must not be a symlink: {path}")
    # Scan tracked candidates independently of the supported roots/globs so a
    # newly named test cannot disappear by being placed beside an adapter.
    tracked = subprocess.run(["git", "ls-files", "--cached", "-z"], cwd=ROOT,
                             capture_output=True, check=False)
    if tracked.returncode:
        errors.append("cannot enumerate tracked test candidates")
    else:
        for raw in tracked.stdout.split(b"\0"):
            if not raw:
                continue
            path = raw.decode("utf-8", "strict")
            name = Path(path).name
            node_suffixes = (".js", ".cjs", ".mjs")
            node_test_name = (
                name.startswith(("test-", "test_")) and name.endswith(node_suffixes)
            ) or (name.startswith("test.") and name.endswith(node_suffixes)) or (
                name.endswith(("_test.js", "_test.cjs", "_test.mjs"))
            ) or (name.endswith((".test.js", ".test.cjs", ".test.mjs"))) or (
                name.endswith((".spec.js", ".spec.cjs", ".spec.mjs"))
            )
            shell_test_name = name in {"test.sh"} or name.startswith(("test-", "test_")) and name.endswith(".sh") or name.endswith("_test.sh")
            candidate = (name == "test.py" or name.startswith("test_") and name.endswith(".py")
                         or name.endswith("_test.py") or node_test_name or shell_test_name)
            if candidate and path not in catalog:
                errors.append(f"unassigned tracked test candidate: {path}")
    owners: dict[str, list[str]] = {}
    for row in manifest.get("test_files", []):
        group = row.get("execution_group") if isinstance(row, dict) else None
        if group not in ROUTINE_SHARD_GROUPS:
            errors.append(f"test file has no reviewed execution_group owner: {row.get('path', '<invalid>')}")
            continue
        domain = row.get("domain")
        expected_group = routine_shard_group_for_row(row)
        if group != expected_group:
            errors.append(f"execution_group is not the reviewed owner for level/profile/domain: {row.get('path', '<invalid>')}")
        if domain not in ROUTINE_SHARD_DOMAINS[group]:
            errors.append(f"execution_group is incompatible with test domain: {row.get('path', '<invalid>')}")
        owners.setdefault(group, []).append(row.get("path", "<invalid>"))
    for group in ROUTINE_SHARD_GROUPS:
        if not owners.get(group):
            errors.append(f"routine shard has no explicit manifest owners: {group}")
    return errors


def git(*args: str, required: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=ROOT, text=True, capture_output=True, check=False)
    if required and proc.returncode:
        raise GateError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def changed_paths(base: str) -> list[str]:
    raw = subprocess.run(
        ["git", "diff", "--name-only", "-z", f"{base}...HEAD"],
        cwd=ROOT, capture_output=True, check=False,
    )
    if raw.returncode:
        raise GateError(f"cannot diff base {base!r}; fetch/resolve the immutable base first")
    return sorted({part.decode("utf-8", "strict") for part in raw.stdout.split(b"\0") if part})


def changed_python_paths(base: str, owned: Path, *, root: Path = ROOT) -> list[str]:
    """Return committed and local staged/unstaged tracked Python changes.

    New files must be staged or intent-to-add indexed to be included locally.
    Untracked and ignored files are never walked.
    """
    commands = (
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "-z", f"{base}...HEAD"],
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "-z", "HEAD"],
    )
    names: set[str] = set()
    env = clean_test_environment(owned)
    for argv in commands:
        code, output, truncated = run_process(argv, 15, 65536, cwd=root, env=env)
        if code or truncated or "\ufffd" in output:
            raise GateError("cannot enumerate committed and local tracked change paths for lint")
        names.update(name for name in output.split("\0") if name.endswith(".py"))
    code, deletion_output, truncated = run_process(
        ["git", "diff", "--name-only", "--diff-filter=D", "--no-renames", "-z", "HEAD"],
        15, 65536, cwd=root, env=env,
    )
    if code or truncated or "\ufffd" in deletion_output:
        raise GateError("cannot enumerate local Python deletions for lint")
    deleted = {name for name in deletion_output.split("\0") if name.endswith(".py")}
    validate_python_paths(sorted(names), root=root, require_existing=False)
    validate_python_paths(sorted(deleted), root=root, require_existing=False)
    paths = sorted(names - deleted)
    validate_python_paths(paths, root=root)
    if len(paths) > MAX_RUFF_PATHS:
        raise GateError("changed Python path inventory exceeds its bound")
    return paths


def tracked_maintained_python_paths(owned: Path, *, root: Path = ROOT) -> list[str]:
    """List tracked maintained Python files, excluding historical knowledge audits."""
    code, output, truncated = run_process(
        ["git", "ls-files", "--cached", "-z", "--", "*.py"],
        15, 65536, cwd=root, env=clean_test_environment(owned),
    )
    if code or truncated or "\ufffd" in output:
        raise GateError("cannot enumerate tracked Python paths for global undefined-name checks")
    names = [name for name in output.split("\0") if name and name.endswith(".py")]
    maintained_names = sorted({name for name in names if not name.startswith("knowledge/")})
    validate_python_paths(maintained_names, root=root, require_existing=False, max_paths=None)
    paths = [name for name in maintained_names if (root / name).is_file()]
    return paths


def validate_python_paths(
    paths: list[str], *, root: Path = ROOT, require_existing: bool = True,
    max_paths: int | None = MAX_RUFF_PATHS,
) -> None:
    if max_paths is not None and len(paths) > max_paths:
        raise GateError("Python path inventory exceeds its bound")
    root_resolved = root.resolve()
    for name in paths:
        candidate = root / name
        if ("\ufffd" in name or Path(name).is_absolute() or ".." in Path(name).parts
                or len(name) > 512 or "\0" in name or candidate.is_symlink()
                or (require_existing and not candidate.is_file())):
            raise GateError("Python path inventory contains an invalid, symlinked, or missing path")
        if not candidate.resolve().is_relative_to(root_resolved):
            raise GateError("Python path inventory escapes the repository root")


def dependency_closure(domains: set[str], dependencies: dict[str, list[str]]) -> set[str]:
    """Return all transitively required domains, including the supplied roots.

    A visited set makes reviewed dependency cycles harmless and deterministic;
    output ordering is applied by callers when it is serialized.
    """
    expanded = set(domains)
    pending = list(sorted(domains, reverse=True))
    while pending:
        domain = pending.pop()
        for dependency in sorted(dependencies.get(domain, []), reverse=True):
            if dependency not in expanded:
                expanded.add(dependency)
                pending.append(dependency)
    return expanded


def required_execution_profiles(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({row["execution_profile"] for row in rows if row.get("execution_profile")})


def diff_check(base_commit: str, head_commit: str = "HEAD", cwd: Path = ROOT) -> subprocess.CompletedProcess[bytes]:
    """Check whitespace in an explicit committed three-dot range."""
    return subprocess.run(
        ["git", "diff", "--check", f"{base_commit}...{head_commit}"],
        cwd=cwd, capture_output=True, timeout=20, check=False,
    )


def domain_for_path(path: str, manifest: dict[str, Any]) -> tuple[set[str], list[dict[str, Any]]]:
    matched = [rule for rule in manifest["path_rules"] if fnmatch.fnmatchcase(path, rule["glob"])]
    if not matched:
        raise GateError(f"changed path has no domain rule: {path}")
    generic = {"backend/fwrouter_api/**", "backend/fwrouter_api/adapters/**", "**/*.yml", "**/*.yaml", "**/*.md"}
    specific = [rule for rule in matched if rule["glob"] not in generic]
    if specific:
        matched = specific
    else:
        matched = [rule for rule in matched if rule["glob"] not in {"**/*.yml", "**/*.yaml", "**/*.md"}]
    if not matched:
        raise GateError(f"changed path has only an unclassified generic rule: {path}")
    domains = {domain for rule in matched for domain in rule["domains"]}
    return domains, matched


def make_plan(base: str, manifest: dict[str, Any], paths: list[str] | None = None, include_native: bool = False) -> dict[str, Any]:
    files = paths if paths is not None else changed_paths(base)
    if not files:
        raise GateError("empty change set cannot produce an eligibility plan")
    rows = {row["path"]: row for row in manifest["test_files"]}
    selected: set[str] = set()
    optional: set[str] = set()
    deferred_staging: set[str] = set()
    domains: set[str] = set()
    required_native: set[str] = set()
    matches: list[dict[str, Any]] = []

    def add_candidate(path: str, row: dict[str, Any]) -> None:
        if row["primary_level"] == "L7" or row.get("destructive"):
            optional.add(path)
            deferred_staging.add(path)
        elif include_native or not row.get("opt_in"):
            selected.add(path)
        else:
            optional.add(path)

    for path in files:
        resolved_domains, matched = domain_for_path(path, manifest)
        domains.update(resolved_domains)
        for rule in matched:
            required_native.update(rule.get("required_native", []))
        if path in rows:
            domains.add(rows[path]["domain"])
            add_candidate(path, rows[path])
        matches.extend({"path": path, "rule": rule["glob"], "domains": sorted(rule["domains"])} for rule in matched)
    for path, row in rows.items():
        if row["domain"] in domains:
            add_candidate(path, row)
    dependencies = manifest.get("domain_dependencies", {})
    expanded = dependency_closure(domains, dependencies)
    for path, row in rows.items():
        if row["domain"] in expanded:
            add_candidate(path, row)
    for path in required_native:
        if path not in rows:
            raise GateError(f"path rule requires an unknown native suite: {path}")
        if rows[path]["primary_level"] == "L7" or rows[path].get("destructive"):
            raise GateError(f"required_native cannot force an L7/destructive staging suite: {path}")
        selected.add(path)
        optional.discard(path)
    required_levels = set(manifest["policies"]["default"]["required_levels"])
    required_levels.add("L0")
    for path in selected:
        required_levels.add(rows[path]["primary_level"])
    # L5 is an explicit aggregation reason over stable anchors; it does not
    # promote or duplicate those tests into a second primary level.
    shared_reasons = sorted(set(domains) & set(manifest["policies"]["L5"].get("shared_domains", [])))
    l5_anchors = sorted(manifest["policies"]["L5"]["anchors"]) if shared_reasons else []
    selected.update(l5_anchors)
    optional.difference_update(selected)
    required_levels.update(rows[path]["primary_level"] for path in l5_anchors)
    plan = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source_commit": git("rev-parse", "HEAD"),
        "base_commit": git("rev-parse", f"{base}^{{commit}}"),
        "manifest_version": manifest["version"],
        "manifest_digest": canonical_digest(manifest),
        "changed_paths": sorted(files),
        "path_matches": sorted(matches, key=lambda item: (item["path"], item["rule"])),
        "domains": sorted(domains),
        "dependency_domains": sorted(expanded - domains),
        "selected_files": sorted(selected),
        "optional_suites": sorted(optional),
        "deferred_staging_suites": sorted(deferred_staging),
        "required_native_suites": sorted(required_native),
        "required_execution_profiles": required_execution_profiles([rows[path] for path in selected]),
        "include_native": include_native,
        "required_levels": sorted(required_levels),
        "regression_policy": {"level": "L5", "reasons": shared_reasons, "anchors": l5_anchors},
        "full_suite_required": False,
        "mandatory_suite_required": False,
        "staging_required": False,
    }
    plan["plan_digest"] = canonical_digest(plan)
    return plan


def make_mandatory_suite_plan(
    base: str, manifest: dict[str, Any], paths: list[str] | None = None,
) -> dict[str, Any]:
    """Plan every existing safe L1-L4 suite plus the current L5 anchors."""

    files = paths if paths is not None else changed_paths(base)
    if not files:
        raise GateError("empty change set cannot produce a mandatory acceptance plan")
    rows = manifest["test_files"]
    unsupported = [
        row["path"] for row in rows
        if row["primary_level"] != "L7" and not row.get("destructive")
        and row["primary_level"] not in {"L1", "L2", "L3", "L4"}
    ]
    if unsupported:
        raise GateError("mandatory acceptance encountered an unsupported safe primary level")

    plan = make_plan(base, manifest, files, include_native=True)
    safe_rows = [
        row for row in rows
        if row["primary_level"] in {"L1", "L2", "L3", "L4"} and not row.get("destructive")
    ]
    staging_paths = sorted(
        row["path"] for row in rows
        if row["primary_level"] == "L7" or row.get("destructive")
    )
    domains = sorted({row["domain"] for row in rows})
    anchors = sorted(manifest["policies"]["L5"]["anchors"])
    if not set(anchors) <= {row["path"] for row in safe_rows}:
        raise GateError("mandatory acceptance L5 anchors must be safe manifest suites")
    dependencies = manifest.get("domain_dependencies", {})
    expanded_domains = dependency_closure(set(domains), dependencies)

    plan.update({
        "domains": domains,
        "dependency_domains": sorted(expanded_domains - set(domains)),
        "selected_files": sorted({row["path"] for row in safe_rows}),
        "optional_suites": staging_paths,
        "deferred_staging_suites": staging_paths,
        "required_native_suites": sorted(row["path"] for row in safe_rows if row.get("native")),
        "required_execution_profiles": required_execution_profiles(safe_rows),
        "include_native": True,
        "required_levels": sorted({"L0", *(row["primary_level"] for row in safe_rows)}),
        "regression_policy": {
            "level": "L5",
            "reasons": sorted(set(domains) & set(manifest["policies"]["L5"].get("shared_domains", []))),
            "anchors": anchors,
        },
        "full_suite_required": False,
        "mandatory_suite_required": True,
        "staging_required": False,
    })
    plan["plan_digest"] = canonical_digest({key: value for key, value in plan.items() if key != "plan_digest"})
    return plan


def make_quick_push_plan(base: str, manifest: dict[str, Any], paths: list[str] | None = None) -> dict[str, Any]:
    """Build the quick L1 lane, deferring profile-bound suites to affected CI."""
    plan = make_plan(base, manifest, paths, include_native=False)
    rows = {row["path"]: row for row in manifest["test_files"]}
    plan["quick_deferred_profile_suites"] = sorted(
        path for path in plan["selected_files"]
        if rows[path]["primary_level"] == "L1" and rows[path].get("execution_profile")
    )
    plan["selected_files"] = sorted(
        path for path in plan["selected_files"]
        if rows[path]["primary_level"] == "L1" and not rows[path].get("execution_profile")
    )
    plan["optional_suites"] = sorted(
        path for path in plan["optional_suites"] if rows[path]["primary_level"] == "L1"
    )
    plan["deferred_staging_suites"] = []
    plan["required_native_suites"] = []
    plan["required_execution_profiles"] = required_execution_profiles(
        [rows[path] for path in plan["selected_files"]]
    )
    plan["required_levels"] = ["L0", "L1"] if plan["selected_files"] else ["L0"]
    plan["regression_policy"] = {"level": "L5", "reasons": [], "anchors": []}
    plan["quick_push"] = True
    plan["plan_digest"] = canonical_digest({key: value for key, value in plan.items() if key != "plan_digest"})
    return plan


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if len(payload.encode("utf-8")) > MAX_REPORT_BYTES:
        raise GateError(f"evidence artifact exceeds {MAX_REPORT_BYTES} byte cap")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def ensure_plan(plan: dict[str, Any], manifest: dict[str, Any], allow_l6: bool = False,
                allow_manual_subset: bool = False) -> None:
    provided = dict(plan)
    digest = provided.pop("plan_digest", None)
    if not digest or digest != canonical_digest(provided):
        raise GateError("change plan digest is invalid")
    if not plan.get("changed_paths"):
        raise GateError("empty change plan cannot grant test or deploy eligibility")
    if plan.get("manifest_digest") != canonical_digest(manifest):
        raise GateError("plan was generated from a different manifest revision")
    if plan.get("manifest_version") != manifest["version"]:
        raise GateError("plan manifest version mismatch")
    if plan.get("source_commit") != git("rev-parse", "HEAD"):
        raise GateError("source commit changed after plan generation")
    allowed = {"L0", "L1", "L2", "L3", "L4", "L6"} if allow_l6 else {"L0", "L1", "L2", "L3", "L4"}
    if not set(plan.get("required_levels", [])) <= allowed:
        raise GateError("plan requests a forbidden level")
    if plan.get("mandatory_suite_required"):
        if (plan.get("mandatory_suite_required") is not True
                or plan.get("full_suite_required") is not False
                or plan.get("include_native") is not True
                or allow_l6 or allow_manual_subset
                or plan.get("quick_push") or plan.get("manual_subset")):
            raise GateError("mandatory acceptance must be an include-native L0-L5 plan, separate from L6/L7")
        actual_paths = changed_paths(plan["base_commit"])
        if sorted(actual_paths) != sorted(plan["changed_paths"]):
            raise GateError("mandatory acceptance paths do not match the actual immutable base..HEAD diff")
        expected = make_mandatory_suite_plan(plan["base_commit"], manifest, actual_paths)
        expected_selection = {key: value for key, value in expected.items()
                              if key not in {"created_utc", "plan_digest"}}
        provided_selection = {key: value for key, value in plan.items()
                              if key not in {"created_utc", "plan_digest"}}
        if expected_selection != provided_selection:
            raise GateError("mandatory acceptance plan is not the deterministic complete safe-suite selection")
    elif plan.get("full_suite_required"):
        l6_paths = {row["path"] for row in manifest["test_files"]
                    if row["primary_level"] != "L7" and not row.get("destructive")}
        deferred_staging = sorted(row["path"] for row in manifest["test_files"]
                                  if row["primary_level"] == "L7" or row.get("destructive"))
        if not allow_l6 or plan.get("manual_gate") != "L6" or set(plan.get("selected_files", [])) != l6_paths:
            raise GateError("L6 requires a verified manual/nightly/release full-suite plan")
        if plan.get("deferred_staging_suites") != deferred_staging:
            raise GateError("L6 plan must record L7/destructive suites as separately deferred staging")
        if plan.get("optional_suites") != deferred_staging:
            raise GateError("L6 plan optional suites must match its deferred staging list")
        expected_levels = {"L0", *(row["primary_level"] for row in manifest["test_files"]
                                   if row["primary_level"] != "L7" and not row.get("destructive"))}
        if set(plan.get("required_levels", [])) != expected_levels or plan.get("changed_paths") != ["manual-policy:L6"]:
            raise GateError("L6 plan does not request exactly the declared full-suite levels")
    elif plan.get("quick_push"):
        if allow_l6 or allow_manual_subset or plan.get("include_native"):
            raise GateError("quick push plans cannot be combined with manual/native suite modes")
        actual_paths = changed_paths(plan["base_commit"])
        if sorted(actual_paths) != sorted(plan["changed_paths"]):
            raise GateError("quick push plan paths do not match the actual immutable base..HEAD diff")
        expected = make_quick_push_plan(plan["base_commit"], manifest, actual_paths)
        fields = ("source_commit", "base_commit", "changed_paths", "path_matches", "domains",
                  "dependency_domains", "selected_files", "optional_suites", "deferred_staging_suites", "required_native_suites",
                  "required_execution_profiles", "required_levels", "regression_policy", "quick_push",
                  "quick_deferred_profile_suites")
        if any(expected.get(field) != plan.get(field) for field in fields):
            raise GateError("quick push plan is not the deterministic affected L1 selection")
    elif plan.get("manual_subset"):
        if not allow_manual_subset or plan.get("manual_gate") != "subset":
            raise GateError("manual subset requires explicit --manual-subset and is not a promotion plan")
        selector = plan.get("subset_selector", {})
        level = selector.get("level")
        domain = selector.get("domain")
        if level not in {None, "L1", "L2", "L3", "L4"} or (not level and not domain):
            raise GateError("manual subset selector must name a domain or one primary level L1-L4")
        if domain is not None and domain not in {row["domain"] for row in manifest["test_files"]}:
            raise GateError("manual subset domain is not present in the manifest")
        selected_rows = [row for row in manifest["test_files"]
                         if (domain is None or row["domain"] == domain)
                         and (level is None or row["primary_level"] == level)
                         and (plan.get("include_native") or not row.get("opt_in"))]
        if set(plan["selected_files"]) != {row["path"] for row in selected_rows}:
            raise GateError("manual subset selection does not match its manifest selector")
        if plan.get("deferred_staging_suites") != []:
            raise GateError("manual subset cannot carry staging deferrals")
        if set(plan["required_levels"]) != {"L0", *(row["primary_level"] for row in selected_rows)}:
            raise GateError("manual subset levels do not match selected primary levels")
        if plan.get("changed_paths") != [f"manual-subset:{domain or '*'}:{level or '*'}"]:
            raise GateError("manual subset selector evidence is invalid")
        if any(row["primary_level"] == "L7" or row.get("destructive") for row in selected_rows):
            raise GateError("L7/destructive tests cannot be selected by the manual subset runner")
    elif allow_l6:
        raise GateError("--manual-full-suite requires an L6 plan")
    if plan.get("staging_required"):
        raise GateError("staging plans require a separate disposable-stage runner")
    if not set(plan["selected_files"]) <= manifest_paths(manifest):
        raise GateError("plan references a test file absent from the current manifest")
    if (not plan.get("full_suite_required") and not plan.get("mandatory_suite_required")
            and not plan.get("manual_subset") and not plan.get("quick_push")):
        actual_paths = changed_paths(plan["base_commit"])
        if sorted(actual_paths) != sorted(plan["changed_paths"]):
            raise GateError("change plan paths do not match the actual immutable base..HEAD diff")
        expected = make_plan(plan["base_commit"], manifest, actual_paths, include_native=plan.get("include_native", False))
        for field in ("path_matches", "domains", "dependency_domains", "selected_files", "optional_suites", "deferred_staging_suites", "required_native_suites", "required_execution_profiles", "include_native", "required_levels", "regression_policy", "mandatory_suite_required"):
            if expected[field] != plan.get(field):
                raise GateError(f"change plan {field} is not the deterministic manifest result")
    expected_profiles = required_execution_profiles(
        [row for row in manifest["test_files"] if row["path"] in set(plan["selected_files"])]
    )
    if plan.get("required_execution_profiles") != expected_profiles:
        raise GateError("plan execution profiles do not match selected manifest suites")


def run_process(argv: list[str], timeout: int, output_limit: int, cwd: Path = ROOT, env: dict[str, str] | None = None) -> tuple[int, str, bool]:
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=8)
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(
        argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=(os.name != "nt"), creationflags=creationflags, env=env,
    )
    assert proc.stdout is not None

    def reader() -> None:
        try:
            while True:
                block = proc.stdout.read(8192)
                if not block:
                    break
                chunks.put(block)
        finally:
            chunks.put(None)

    thread = threading.Thread(target=reader, name="fwrouter-gate-output", daemon=True)
    thread.start()
    output = bytearray()
    output_tail = bytearray()
    seen = 0
    exceeded = False
    stop_code: int | None = None
    deadline = time.monotonic() + timeout
    output_eof = False
    finished = False
    force_attempts = 0
    while not finished:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Enforce the grace periods even while output is still arriving.
            if stop_code is None:
                stop_code = 124
                _terminate_process_group(proc)
                deadline = time.monotonic() + 5
            else:
                _terminate_process_group(proc, force=True)
                force_attempts += 1
                if force_attempts >= 2:
                    if proc.stdout:
                        proc.stdout.close()
                    break
                deadline = time.monotonic() + 2
        try:
            block = chunks.get(timeout=0.05 if remaining > 0 else 0.2)
        except queue.Empty:
            # A timeout can race the reader publishing its final bytes.
            # Only the FIFO sentinel guarantees that all output was consumed.
            finished = output_eof and proc.poll() is not None
            continue
        if block is None:
            output_eof = True
            finished = proc.poll() is not None
            continue
        seen += len(block)
        tail_limit = output_limit
        output_tail.extend(block)
        if len(output_tail) > tail_limit:
            del output_tail[:-tail_limit]
        if len(output) < output_limit:
            output.extend(block[: output_limit - len(output)])
        if seen > output_limit and not exceeded:
            exceeded = True
            if stop_code is None:
                stop_code = 125
                _terminate_process_group(proc)
                deadline = time.monotonic() + 5
    try:
        returncode = proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc, force=True)
        returncode = proc.wait(timeout=1)
    thread.join(timeout=1)
    try:
        proc.stdout.close()
    except OSError:
        pass
    code = stop_code if stop_code is not None else returncode
    if exceeded:
        marker = b"\n...[bounded output omitted]...\n"
        if output_limit <= len(marker):
            retained = marker[:output_limit]
        else:
            payload_limit = output_limit - len(marker)
            prefix_limit = payload_limit // 2
            tail_limit = payload_limit - prefix_limit
            retained = output[:prefix_limit] + marker + output_tail[-tail_limit:]
    else:
        retained = output
    return code, retained.decode("utf-8", "replace"), exceeded


def redact_failure_output(value: str) -> str:
    """Keep useful bounded failure context without persisting common secrets."""
    value = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*", r"\1[REDACTED]", value)
    value = re.sub(
        r"(?i)((?:authorization|password|passwd|token|secret|api[_-]?key|client[_-]?secret)\s*[:=]\s*[\"']?)[^\s,;\"']+",
        r"\1[REDACTED]", value,
    )
    value = re.sub(r"(://[^:/\s@]+:)[^@/\s]+@", r"\1[REDACTED]@", value)
    return value[-8192:]


def _terminate_process_group(proc: subprocess.Popen[bytes], force: bool = False) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=3, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass


def load_baseline(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateError(f"cannot read baseline policy: {exc}") from exc
    if data.get("schema_version") != 1:
        raise GateError("baseline evidence requires schema_version 1")
    baseline_commit = data.get("baseline_commit") or data.get("historical_baseline_commit") or data.get("source_baseline_commit")
    if not baseline_commit:
        raise GateError("baseline evidence requires an explicit baseline commit")
    if "failures" not in data:
        nodes = data.get("nodes", [])
        ui = data.get("ui_historical_baseline")
        if isinstance(ui, dict) and ui.get("node_suite_id"):
            # Preserve the historical Node TAP suite ID as evidence, while
            # map it to its repository-relative manifest path for selection.
            nodes = [*nodes, {**ui, "nodeid": "ui/" + ui["node_suite_id"]}]
        failures = []
        for node in nodes:
            if not isinstance(node, dict) or not node.get("nodeid"):
                raise GateError("baseline nodes require exact nodeid")
            status = "approved_exception" if data.get("approved_baseline_exception") is True and node.get("approved") is True else "unverified"
            failures.append({
                "nodeid": node["nodeid"], "status": status,
                "owner": node.get("owner"), "remediation": node.get("remediation"),
                "evidence": node.get("evidence"), "expires_on": node.get("expires_on"),
            })
        data = {**data, "baseline_commit": baseline_commit, "failures": failures}
    if not isinstance(data.get("failures"), list):
        raise GateError("baseline failures must be an exact list")
    ids: set[str] = set()
    for row in data["failures"]:
        nodeid = row.get("nodeid")
        if not nodeid or nodeid in ids:
            raise GateError("baseline node IDs must be unique and exact")
        ids.add(nodeid)
        if row.get("status") not in {"unverified", "fixed", "approved_exception", "retired"}:
            raise GateError(f"baseline status is invalid for {nodeid}")
        if row["status"] == "approved_exception":
            expiry = row.get("expires_on")
            if not row.get("owner") or not row.get("remediation") or not row.get("evidence") or not expiry:
                raise GateError(f"baseline exception lacks owner/remediation/evidence/expiry: {nodeid}")
            if date.fromisoformat(expiry) < date.today():
                raise GateError(f"baseline exception expired: {nodeid}")
    return data


def classify(plan: dict[str, Any], execution: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    statuses = execution.get("node_status", {})
    if not isinstance(statuses, dict):
        raise GateError("execution node_status must be a mapping of exact IDs to statuses")
    invalid = sorted({status for status in statuses.values() if status not in {"passed", "failed", "skipped"}})
    if invalid:
        raise GateError(f"execution contains unknown node statuses: {invalid}")
    baseline_rows = {canonical_node_id(row["nodeid"]): row for row in baseline["failures"]}
    selected_paths = set(plan["selected_files"])
    baseline_selected = {
        node: row for node, row in baseline_rows.items()
        if canonical_test_path(node.split("::", 1)[0]) in selected_paths
    }
    novel: list[str] = []
    existing: list[str] = []
    fixed: list[str] = []
    unresolved: list[str] = []
    pending: list[str] = []
    retired: list[str] = []
    for node, status in statuses.items():
        if status == "failed":
            record = baseline_rows.get(node)
            if record is None:
                novel.append(node)
            elif record["status"] == "approved_exception":
                existing.append(node)
            else:
                unresolved.append(node)
        elif status == "passed" and node in baseline_rows:
            fixed.append(node)
        elif status == "skipped" and node in baseline_rows:
            pending.append(node)
    retire_map = baseline.get("retirements", {})
    for node in baseline_selected:
        if node not in statuses:
            record = retire_map.get(node)
            if isinstance(record, dict) and record.get("reviewed") is True and record.get("evidence"):
                retired.append(node)
            else:
                pending.append(node)
    # A baseline failure outside this plan is pending, never fixed/disappeared.
    unselected = sorted(set(baseline_rows) - set(baseline_selected))
    result = {
        "schema_version": 1,
        "source_commit": plan["source_commit"],
        "baseline_commit": baseline["baseline_commit"],
        "plan_digest": plan["plan_digest"],
        "selected_files": sorted(selected_paths),
        "executed_node_count": len(statuses),
        "novel_failures": sorted(novel),
        "baseline_failures_unapproved": sorted(unresolved),
        "approved_baseline_failures": sorted(existing),
        "baseline_failures_passed_in_this_run": sorted(fixed),
        "baseline_failures_skipped_or_uncollected": sorted(set(pending)),
        "baseline_failures_retired_with_evidence": sorted(retired),
        "baseline_failures_unselected_pending": unselected,
        "eligible": not novel and not unresolved and not pending,
    }
    return result


def promote(plan: dict[str, Any], manifest: dict[str, Any], reports: list[dict[str, Any]]) -> dict[str, Any]:
    if plan.get("manual_subset"):
        raise GateError("manual subset evidence cannot establish deploy eligibility")
    if plan.get("quick_push"):
        raise GateError("fast push evidence cannot establish reviewed deploy eligibility")
    ensure_plan(plan, manifest)
    if git("status", "--porcelain", "--untracked-files=all"):
        raise GateError("promotion eligibility requires a clean immutable source checkout")
    required = set(plan["required_levels"])
    covered: set[str] = set()
    for report in reports:
        recorded_digest = report.get("report_digest")
        unsigned = dict(report)
        unsigned.pop("report_digest", None)
        if not recorded_digest or recorded_digest != canonical_digest(unsigned):
            raise GateError("evidence report digest is missing or invalid")
        if report.get("source_commit") != plan["source_commit"] or report.get("plan_digest") != plan["plan_digest"]:
            raise GateError("evidence report does not match immutable source commit and plan")
        if report.get("manifest_version") != manifest["version"]:
            raise GateError("evidence report manifest version does not match")
        if report.get("manifest_digest") != canonical_digest(manifest):
            raise GateError("evidence report manifest digest does not match")
        if report.get("host_qualification_status") != "NOT_VERIFIED":
            raise GateError("CI evidence must state host qualification is NOT_VERIFIED")
        validate_authorized_node_skips(
            manifest, report.get("node_status"), report.get("authorized_skip_reasons"),
            required_paths=set(plan["selected_files"]),
        )
        if report.get("tool_version") != TOOL_VERSION:
            raise GateError("evidence report test-gate tool version does not match")
        if report.get("eligible") is not True:
            raise GateError("one or more required evidence reports are blocked")
        levels = set(report.get("completed_levels", []))
        if not levels or "L0" not in levels or report.get("l0", {}).get("status") != "passed":
            raise GateError("evidence report lacks nonempty L0 and test-level evidence")
        if not report.get("executions"):
            raise GateError("evidence report has no executed suites")
        if any(row.get("status") != "passed" for row in report["executions"]):
            raise GateError("evidence report contains a non-passing suite")
        if report.get("classification", {}).get("eligible") is not True:
            raise GateError("evidence report lacks passing exact-ID baseline classification")
        classification = report["classification"]
        if (classification.get("source_commit") != plan["source_commit"]
                or classification.get("plan_digest") != plan["plan_digest"]
                or set(classification.get("selected_files", [])) != set(plan["selected_files"])):
            raise GateError("baseline classification does not match the immutable plan")
        if report.get("l0", {}).get("status") != "passed":
            raise GateError("evidence report lacks a passing L0 record")
        expected_files = set(plan["selected_files"])
        actual_files = {row.get("path") for row in report.get("executions", []) if row.get("path") != "@L0"}
        if actual_files != expected_files:
            missing = sorted(expected_files - actual_files)
            extra = sorted(actual_files - expected_files)
            raise GateError(f"evidence suite coverage mismatch; missing={missing}, extra={extra}")
        expected_rows = {row["path"]: row for row in manifest["test_files"]}
        suite_rows = [row for row in report["executions"] if row.get("path") != "@L0"]
        if len(suite_rows) != len(expected_files):
            raise GateError("evidence report contains duplicate suite executions")
        projected_nodes: dict[str, str] = {}
        projected_skip_reasons: dict[str, dict[str, Any]] = {}
        for row in suite_rows:
            expected_row = expected_rows[row["path"]]
            if row.get("suite") != expected_row["id"] or row.get("primary_level") != expected_row["primary_level"]:
                raise GateError("evidence suite ID or primary level disagrees with manifest")
            node_status = row.get("node_status", {})
            skip_reasons = row.get("authorized_skip_reasons", {})
            if not isinstance(node_status, dict) or not isinstance(skip_reasons, dict):
                raise GateError("evidence suite node status or SKIP reason mapping is malformed")
            if set(projected_nodes) & set(node_status):
                raise GateError("evidence suite executions duplicate exact node IDs")
            projected_nodes.update(node_status)
            projected_skip_reasons.update(skip_reasons)
        if (projected_nodes != report.get("node_status")
                or projected_skip_reasons != report.get("authorized_skip_reasons")):
            raise GateError("evidence top-level node results differ from per-suite execution receipts")
        valid_statuses = {"passed"}
        if any(row.get("status") not in valid_statuses for row in report["executions"]):
            raise GateError("evidence report contains an unknown, skipped or blocked status")
        expected_levels = {"L0", *(next(row["primary_level"] for row in manifest["test_files"] if row["path"] == path) for path in expected_files)}
        execution_levels = {row.get("primary_level") for row in report["executions"] if row.get("path") != "@L0"}
        if levels != expected_levels or not expected_levels <= execution_levels | {"L0"}:
            raise GateError("evidence completed levels do not match selected suite primary levels")
        covered.update(levels)
    missing = sorted(required - covered)
    return {
        "schema_version": 1,
        "source_commit": plan["source_commit"],
        "plan_digest": plan["plan_digest"],
        "required_levels": sorted(required),
        "completed_levels": sorted(covered),
        "missing_levels": missing,
        **_staging_gate_evidence(plan),
        "eligible_for_reviewed_deploy": bool(required) and not missing,
        "deploy_performed": False,
    }


def command_validate(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    errors = check_catalog(manifest)
    if errors:
        for error in errors:
            print(f"FAIL: {error}", file=sys.stderr)
        return 2
    print(f"PASS: manifest {manifest['version']} covers {len(manifest['test_files'])} test files")
    return 0


def command_lint_changed(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[0-9a-f]{40}", args.base):
        raise GateError("base must be a full lowercase commit hash")
    with tempfile.TemporaryDirectory(prefix="fwrouter-l0-lint-") as temp:
        owned = Path(temp)
        changed = changed_python_paths(args.base, owned)
        problems = check_tracked_python_undefined_names(owned)
        problems.extend(check_changed_python_rules(changed, owned))
        problems.extend(verify_ruff_static_behavior(owned))
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    print(
        f"Ruff {RUFF_VERSION} passed global {RUFF_GLOBAL_RULES}, changed {RUFF_CHANGED_RULES}, "
        f"and static-analysis canaries for {len(changed)} changed Python files"
    )
    return 0


def command_plan(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    catalog_errors = check_catalog(manifest)
    if catalog_errors:
        raise GateError("manifest/catalog mismatch: " + "; ".join(catalog_errors))
    if getattr(args, "mandatory_all", False):
        if not args.include_native:
            raise GateError("mandatory acceptance requires --include-native")
        if getattr(args, "quick_push", False):
            raise GateError("mandatory acceptance cannot be combined with --quick-push")
        plan = make_mandatory_suite_plan(args.base, manifest, args.paths or None)
    elif getattr(args, "quick_push", False):
        if args.include_native:
            raise GateError("quick push plan cannot include native opt-in suites")
        plan = make_quick_push_plan(args.base, manifest, args.paths or None)
    else:
        plan = make_plan(args.base, manifest, args.paths or None, include_native=args.include_native)
    if args.output:
        atomic_json(Path(args.output), plan)
    print_json(plan)
    return 0


def command_subset_plan(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    errors = check_catalog(manifest)
    if errors:
        raise GateError("manifest/catalog mismatch: " + "; ".join(errors))
    if not args.domain and not args.level:
        raise GateError("specify --domain and/or --level for a manual subset")
    domains = {row["domain"] for row in manifest["test_files"]}
    if args.domain and args.domain not in domains:
        raise GateError("unknown domain")
    selected_rows = [row for row in manifest["test_files"]
                     if (not args.domain or row["domain"] == args.domain)
                     and (not args.level or row["primary_level"] == args.level)
                     and (args.include_native or not row.get("opt_in"))]
    if not selected_rows:
        raise GateError("manual subset selected no test files")
    selected_files = sorted(row["path"] for row in selected_rows)
    plan = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source_commit": git("rev-parse", "HEAD"),
        "base_commit": git("rev-parse", "HEAD"),
        "manifest_version": manifest["version"],
        "manifest_digest": canonical_digest(manifest),
        "changed_paths": [f"manual-subset:{args.domain or '*'}:{args.level or '*'}"],
        "domains": [args.domain] if args.domain else [],
        "selected_files": selected_files,
        "optional_suites": [],
        "deferred_staging_suites": [],
        "required_native_suites": [row["path"] for row in selected_rows if row.get("native")],
        "required_execution_profiles": required_execution_profiles(selected_rows),
        "include_native": args.include_native,
        "required_levels": sorted({"L0", *(row["primary_level"] for row in selected_rows)}),
        "regression_policy": {"level": "manual-subset", "anchors": []},
        "full_suite_required": False,
        "mandatory_suite_required": False,
        "manual_subset": True,
        "manual_gate": "subset",
        "subset_selector": {"domain": args.domain, "level": args.level},
        "deploy_eligibility": False,
    }
    plan["plan_digest"] = canonical_digest(plan)
    if args.output:
        atomic_json(Path(args.output), plan)
    print_json(plan)
    return 0


def command_dry_run(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    if args.level == "L7":
        result = {
            "requested_level": "L7",
            "mode": "dry-run",
            "selected_tests": [],
            "actual_staging_execution": False,
            "result": "BLOCKED_NO_DISPOSABLE_STAGING_ATTESTATION",
        }
        print_json(result)
        return 0
    if args.level == "L6" and not args.manual:
        raise GateError("L6 requires explicit --manual; it is not part of default/affected gates")
    if args.level == "L6":
        selected = [row["path"] for row in manifest["test_files"]]
    elif args.level == "L5":
        selected = list(manifest["policies"]["L5"]["anchors"])
    else:
        selected = [row["path"] for row in manifest["test_files"] if row["primary_level"] == args.level]
    print_json({"requested_level": args.level, "selected_files": sorted(selected), "executed": False})
    return 0


def command_subset_plan_entry(args: argparse.Namespace) -> int:
    return command_subset_plan(args)


def command_classify(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    ensure_plan(plan, manifest, allow_manual_subset=bool(plan.get("manual_subset")))
    execution = json.loads(Path(args.execution).read_text(encoding="utf-8"))
    baseline = load_baseline(Path(args.baseline))
    result = classify(plan, execution, baseline)
    if args.output:
        atomic_json(Path(args.output), result)
    print_json(result)
    return 0 if result["eligible"] else 1


def command_promote(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    reports = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.reports]
    result = promote(plan, manifest, reports)
    if args.output:
        atomic_json(Path(args.output), result)
    print_json(result)
    return 0 if result["eligible_for_reviewed_deploy"] else 1


def command_smoke(args: argparse.Namespace) -> int:
    import importlib.util
    smoke_path = GATES / "smoke.py"
    spec = importlib.util.spec_from_file_location("fwrouter_gate_smoke", smoke_path)
    if spec is None or spec.loader is None:
        raise GateError("isolated smoke helper is unavailable")
    smoke_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke_module)
    run_smoke = smoke_module.run_smoke
    validators = None
    if args.validators_json:
        validators = json.loads(Path(args.validators_json).read_text(encoding="utf-8"))
        if not isinstance(validators, list):
            raise GateError("--validators-json must contain a JSON list")
    failed_units = None
    if args.failed_units_allowlist_json:
        failed_units = json.loads(Path(args.failed_units_allowlist_json).read_text(encoding="utf-8"))
        if not isinstance(failed_units, list):
            raise GateError("--failed-units-allowlist-json must contain a JSON list")
    report = run_smoke(
        args.profile, reason=args.reason, opt_in=args.opt_in,
        db_path=args.db_path, api_base_url=args.api_base_url,
        validators=validators, failed_units_allowlist=failed_units,
        require_native=(args.complete_native or args.profile == "live-readonly"),
    )
    print_json(report)
    return 0 if report.get("status") == "passed" else 1


def command_full_suite_plan(args: argparse.Namespace) -> int:
    if not args.manual:
        raise GateError("L6 requires explicit --manual")
    manifest = load_manifest(Path(args.manifest))
    errors = check_catalog(manifest)
    if errors:
        raise GateError("manifest/catalog mismatch: " + "; ".join(errors))
    selected = sorted(row["path"] for row in manifest["test_files"]
                      if row["primary_level"] != "L7" and not row.get("destructive"))
    deferred_staging = sorted(row["path"] for row in manifest["test_files"]
                              if row["primary_level"] == "L7" or row.get("destructive"))
    levels = sorted({"L0", *(row["primary_level"] for row in manifest["test_files"]
                            if row["primary_level"] != "L7" and not row.get("destructive"))})
    plan = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source_commit": git("rev-parse", "HEAD"),
        "base_commit": git("rev-parse", "HEAD"),
        "manifest_version": manifest["version"],
        "manifest_digest": canonical_digest(manifest),
        "changed_paths": ["manual-policy:L6"],
        "path_matches": [],
        "domains": sorted({row["domain"] for row in manifest["test_files"]}),
        "dependency_domains": [],
        "selected_files": selected,
        "optional_suites": deferred_staging,
        "deferred_staging_suites": deferred_staging,
        "required_native_suites": [],
        "required_execution_profiles": required_execution_profiles(
            [row for row in manifest["test_files"] if row["path"] in set(selected)]
        ),
        "include_native": args.include_native,
        "required_levels": levels,
        "regression_policy": {"level": "L6", "reasons": ["manual/nightly/release"], "anchors": []},
        "full_suite_required": True,
        "mandatory_suite_required": False,
        "manual_gate": "L6",
        "staging_required": False,
    }
    plan["plan_digest"] = canonical_digest(plan)
    if args.output:
        atomic_json(Path(args.output), plan)
    print_json(plan)
    return 0


def canonical_test_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    if (normalized.startswith("tests/") and not normalized.startswith("tests/gates/")
            and not normalized.startswith("tests/application_acceptance/")):
        normalized = "backend/" + normalized
    if normalized.startswith("ui/tests/") or normalized.startswith("installer/") or normalized.startswith("integrations/"):
        return normalized
    return normalized


def canonical_node_id(nodeid: str) -> str:
    path, sep, tail = nodeid.partition("::")
    return canonical_test_path(path) + (sep + tail if sep else "")


def clean_test_environment(owned: Path) -> dict[str, str]:
    (owned / ".fwrouter-test-run-owned").write_text("gate-runner\n", encoding="utf-8")
    (owned / "home").mkdir(exist_ok=True)
    (owned / "tmp").mkdir(exist_ok=True)
    source_path = os.environ.get("PATH", os.defpath)
    env = {
        "PATH": source_path, "HOME": str(owned / "home"), "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "TZ": "UTC",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.name == "nt":
        env.update({"SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "TEMP": str(owned / "tmp"), "TMP": str(owned / "tmp"), "USERPROFILE": str(owned / "home")})
    else:
        env.update({"TMPDIR": str(owned / "tmp")})
    state = owned / "state"
    for name, value in {
        "FWROUTER_ENVIRONMENT": "test", "FWROUTER_STATE_DIR": str(state),
        "FWROUTER_STARTUP_RECOVERY_ENABLED": "false", "FWROUTER_WATCHDOG_SCHEDULER_ENABLED": "false",
        "FWROUTER_MAINTENANCE_SCHEDULER_ENABLED": "false", "FWROUTER_MEMBER_PROBE_SCHEDULER_ENABLED": "false",
        "FWROUTER_ACTIVE_OBSERVATION_SCHEDULER_ENABLED": "false", "FWROUTER_SUBJECT_INVENTORY_SCHEDULER_ENABLED": "false",
        "FWROUTER_EXTERNAL_COLLECTOR_SCHEDULER_ENABLED": "false", "FWROUTER_RUNTIME_CONVERGENCE_SCHEDULER_ENABLED": "false",
        # The coordinator owns and removes this shared root only after all
        # sequential suites finish. Do not let an individual pytest child
        # invoke conftest's one-suite cleanup on the shared parent.
        "FWROUTER_TEST_PROFILE": "routine",
    }.items():
        env[name] = value
    return env


def create_suite_root(owned: Path, suite_id: str) -> tuple[Path, Path]:
    """Create a private, parent-cleaned coordinator root for one pytest suite."""
    safe_id = hashlib.sha256(suite_id.encode("utf-8")).hexdigest()[:16]
    root = owned / "suites" / safe_id
    root.mkdir(parents=True, mode=0o700)
    (root / ".fwrouter-gate-test-root-owned").write_text(
        "FWROUTER_GATE_TEST_ROOT_V1\n", encoding="utf-8"
    )
    reports = root / "reports"
    reports.mkdir(mode=0o700)
    temporary = root / "tmp"
    temporary.mkdir(mode=0o700)
    return root, reports


def _installer_timeout_progress(reports: Path, timeout: int) -> str:
    """Untrusted optional sidecar. Never read child output or infer node outcomes."""
    unavailable = "progress unavailable"
    try:
        directory = os.open(reports, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("installer.progress", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 512):
                return unavailable
            data = os.read(fd, 513)
        finally:
            os.close(fd)
        if len(data) != info.st_size:
            return unavailable
        fields = data.decode("ascii").split(" ")
        phase, name, digest = fields[:3]
        if any(not field.isdecimal() for field in fields[3:11] + fields[12:]):
            return unavailable
        ordinal, total, completed, remaining, setup, call, teardown, peak = map(int, fields[3:11])
        peak_phase, peak_node = fields[11:]
        peak_node = int(peak_node)
    except (OSError, ValueError):
        return unavailable
    totals = {"setup": setup, "call": call, "teardown": teardown}
    if (sum(totals.values()) + remaining > timeout * 1000 or ordinal > total or total > 10000
            or peak_node > ordinal or (peak == 0 and (peak_phase != "-" or peak_node or any(totals.values())))
            or (peak > 0 and (not peak_node or peak > totals.get(peak_phase, -1)))):
        return unavailable
    if phase == "collection":
        if name != "-" or digest != "-" or total or completed or peak:
            return unavailable
    elif (phase not in (*totals, "between") or ordinal != completed + int(phase != "between") or not ordinal
          or not re.fullmatch(r"test_[a-zA-Z0-9_]{1,180}", name) or not re.fullmatch(r"[a-f0-9]{12}", digest)):
        return unavailable
    return (f"node={ordinal}/{total} name={name} id_sha256={digest} completed={completed} "
            f"phase={phase} phase_ms={remaining} setup_ms={setup} call_ms={call} teardown_ms={teardown} "
            f"longest={peak_node}:{peak_phase}:{peak}ms")


def environment_evidence(env: dict[str, str]) -> dict[str, str]:
    """Record tool versions without inheriting credentials or retaining output."""
    try:
        import importlib.metadata
        pytest_version = importlib.metadata.version("pytest")
    except importlib.metadata.PackageNotFoundError:
        pytest_version = "unavailable"
    node = shutil.which("node", path=env.get("PATH", os.defpath))
    node_version = "unavailable"
    if node:
        try:
            probe = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=3, check=False, env=env)
            if probe.returncode == 0 and re.fullmatch(r"v\d+\.\d+\.\d+\s*", probe.stdout):
                node_version = probe.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"python": sys.version.split()[0], "pytest": pytest_version, "node": node_version}


def node_report_from_plugin(path: Path, max_bytes: int) -> dict[str, Any]:
    if not path.is_file():
        return {"node_status": {}, "authorized_skip_reasons": {}}
    if path.stat().st_size > max_bytes:
        raise GateError("pytest exact-node report exceeded its artifact bound")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GateError("pytest exact-node report is invalid") from exc
    statuses = payload.get("node_status") if payload.get("schema_version") == 2 else None
    collected = payload.get("collected_nodeids")
    executions = payload.get("node_executions")
    authorized_skips = payload.get("authorized_skip_reasons")
    if (not isinstance(statuses, dict)
            or any(value not in {"passed", "failed", "skipped"} for value in statuses.values())
            or not isinstance(collected, list)
            or any(not isinstance(nodeid, str) for nodeid in collected)
            or len(collected) != len(set(collected))
            or not isinstance(executions, dict)
            or not isinstance(authorized_skips, dict)
            or set(executions) != set(collected)
            or set(statuses) != set(collected)):
        raise GateError("pytest exact-node report has unknown schema or status")
    for nodeid in collected:
        row = executions[nodeid]
        if (not isinstance(row, dict) or row.get("start_count") != 1
                or row.get("terminal_report_count") != 1
                or row.get("status") != statuses[nodeid]
                or (statuses[nodeid] == "passed" and row.get("call_report_count") != 1)
                or (statuses[nodeid] != "passed" and row.get("call_report_count") not in {0, 1})):
            raise GateError("pytest exact-node report contains missing or repeated test execution")
        if statuses[nodeid] == "skipped":
            evidence = authorized_skips.get(nodeid)
            if not isinstance(evidence, dict) or row.get("skip_reason") != evidence.get("pytest_reason"):
                raise GateError("pytest exact-node report skip text differs from its reviewed policy")
    validate_authorized_node_skips(load_manifest(), statuses, authorized_skips)
    result = {"node_status": statuses, "authorized_skip_reasons": authorized_skips}
    node = "backend/tests/test_database_backup.py::test_schema27_wal_jobs_snapshot_visibility"
    if statuses.get(node) == "passed":
        sample = executions[node].get("sqlite_wal_v1")
        if (isinstance(sample, list) and len(sample) == 8
                and all(type(value) is int and 0 <= value < 2**31 for value in sample)):
            result["sqlite_wal_v1"] = sample
    return result


def _attach_sqlite_wal_sample(execution: dict[str, Any], result: dict[str, Any]) -> None:
    """Optional numeric observation, never qualification evidence or a timing gate."""
    if execution["path"] != "backend/tests/test_database_backup.py" or execution["status"] != "passed":
        return
    sample = result.get("sqlite_wal_v1")
    if sample is None:
        return
    page, before, after, median, maximum, scans, searches, sorts = sample
    if (not 512 <= page <= 65536 or page & (page - 1) or median > maximum
            or not 1 <= scans + searches <= 64 or sorts > 64
            or any(size <= 32 or (size - 32) % (page + 24) for size in (before, after))):
        return
    execution["sqlite_wal_v1"] = {
        "page_bytes": page, "wal_before_bytes": before, "wal_after_bytes": after,
        "list_jobs_median_us": median, "list_jobs_max_us": maximum,
        "plan_scans": scans, "plan_searches": searches, "plan_temp_sorts": sorts,
    }


def node_status_from_plugin(path: Path, max_bytes: int) -> dict[str, str]:
    """Compatibility accessor for callers that need statuses only."""
    return node_report_from_plugin(path, max_bytes)["node_status"]


def read_junit_case_names(path: Path, max_bytes: int) -> list[str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
        raise GateError("unit fixture JUnit report is missing, unsafe, or oversized")
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise GateError("unit fixture JUnit report is malformed") from exc
    cases = list(root.iter("testcase"))
    if not cases:
        raise GateError("unit fixture JUnit report contains no test cases")
    return [case.get("name", "") for case in cases]


def validate_junit_report(path: Path, max_bytes: int, expected_count: int,
                          expected_nodeids: set[str] | None = None) -> list[str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
        raise GateError("unit fixture JUnit report is missing, unsafe, or oversized")
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise GateError("unit fixture JUnit report is malformed") from exc
    cases = list(root.iter("testcase"))
    if len(cases) != expected_count or not cases:
        raise GateError("unit fixture JUnit case count does not match exact node status report")
    bad = [case for case in cases if any(case.find(tag) is not None for tag in ("failure", "error", "skipped"))]
    if bad:
        raise GateError("unit fixture JUnit report contains failed or skipped cases")
    if expected_nodeids is not None:
        expected_pairs: dict[tuple[str, str], str] = {}
        for nodeid in expected_nodeids:
            parts = nodeid.split("::")
            path, tail = parts[0], parts[-1]
            if path.startswith("backend/"):
                junit_module = path.removeprefix("backend/").removesuffix(".py").replace("/", ".")
            else:
                junit_module = path.removesuffix(".py").replace("/", ".")
            class_parts = parts[1:-1]
            classname = ".".join([junit_module, *class_parts]) if class_parts else junit_module
            for candidate in {classname, path, path.removesuffix(".py")}:
                pair = (candidate, tail)
                if pair in expected_pairs and expected_pairs[pair] != nodeid:
                    raise GateError("JUnit node identity mapping is ambiguous")
                expected_pairs[pair] = nodeid
        mapped: list[str] = []
        for case in cases:
            pair = (case.get("classname", ""), case.get("name", ""))
            nodeid = expected_pairs.get(pair)
            if nodeid is None:
                raise GateError("JUnit case identity does not match an exact pytest node ID")
            mapped.append(nodeid)
        if len(mapped) != len(set(mapped)) or set(mapped) != expected_nodeids:
            raise GateError("JUnit node IDs are missing, duplicated, or unexpected")
        return mapped
    return [case.get("name", "") for case in cases]


def write_installer_smoke_junit(path: Path, test_path: str, exit_code: int,
                                output_truncated: bool) -> dict[str, str]:
    """Publish one exact shell-smoke case without treating truncation as success."""
    passed = exit_code == 0 and not output_truncated
    root = ET.Element("testsuite", {
        "tests": "1", "failures": "0" if passed else "1", "errors": "0", "skipped": "0",
    })
    case = ET.SubElement(root, "testcase", {
        "classname": test_path.replace("/", "."), "name": "installer-staged-deploy-smoke",
    })
    if not passed:
        ET.SubElement(case, "failure", {
            "message": "installer smoke command failed or exceeded output bound",
        })
    payload = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    path.write_bytes(payload)
    return {f"{test_path}::installer-staged-deploy-smoke": "passed" if passed else "failed"}


def sanitize_junit_artifact(raw: bytes, max_bytes: int) -> bytes:
    """Redact public JUnit diagnostics while preserving test case identities."""
    if not raw or len(raw) > max_bytes:
        raise GateError("unit fixture JUnit report is empty or oversized")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise GateError("unit fixture JUnit report is malformed") from exc
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        is_case = tag == "testcase"
        for key, value in list(element.attrib.items()):
            if is_case and key in {"classname", "name"}:
                continue
            element.attrib[key] = "[REDACTED]" if tag == "property" else redact_failure_output(value)
        if element.text:
            element.text = "[REDACTED]" if tag == "property" else redact_failure_output(element.text)
        if element.tail:
            element.tail = redact_failure_output(element.tail)
    sanitized = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if len(sanitized) > max_bytes:
        raise GateError("sanitized unit fixture JUnit report exceeded its artifact bound")
    return sanitized


def routine_node_override_names(manifest: dict[str, Any], path: str) -> list[str]:
    # Only explicit null overrides clear a file profile. Missing keys inherit it.
    return sorted(
        row["node"] for row in manifest.get("node_overrides", [])
        if row.get("path") == path and "execution_profile" in row
        and row.get("execution_profile") is None
    )


def node_tap_results(output: str, test_path: str, *, require_observed: bool = False
                     ) -> tuple[dict[str, str], str]:
    """Return actual TAP cases and aggregate file status separately."""
    statuses: dict[str, str] = {}
    all_nodes: list[str] = []
    top_level_numbers: list[int] = []
    top_level_plans: list[int] = []
    wrapper_status: str | None = None
    stack: list[tuple[int, str]] = []
    for line in output.splitlines():
        indent = len(line) - len(line.lstrip(" "))
        text = line.strip()
        plan = re.fullmatch(r"1\.\.(\d+)", text) if indent == 0 else None
        if plan:
            top_level_plans.append(int(plan.group(1)))
            continue
        subtest = re.match(r"#\s+Subtest:\s+(.+)$", text)
        if subtest:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            name = subtest.group(1)
            if not (indent == 0 and name in {test_path, Path(test_path).name}):
                stack.append((indent, name))
            continue
        match = re.match(r"(ok|not ok)\s+(\d+)\s+-\s+(.+?)(?:\s+#\s+(SKIP|TODO).*)?$", text)
        if not match:
            continue
        outcome, ordinal_text, name, directive = match.groups()
        ordinal = int(ordinal_text)
        closes_subtest = bool(stack and stack[-1][0] == indent and stack[-1][1] == name)
        while stack and stack[-1][0] >= indent and not closes_subtest:
            stack.pop()
        if indent == 0 and name in {test_path, Path(test_path).name}:
            node = test_path
        else:
            parts = [entry[1] for entry in stack] if closes_subtest else [entry[1] for entry in stack] + [name]
            node = test_path + "::" + " > ".join(parts)
        status = "failed" if outcome == "not ok" else ("skipped" if directive == "SKIP" else "passed")
        if indent == 0:
            top_level_numbers.append(ordinal)
        if node == test_path:
            wrapper_status = status
        else:
            all_nodes.append(node)
            if node in statuses:
                raise GateError("Node TAP output contains duplicate test case IDs")
            statuses[node] = status
        if closes_subtest:
            stack.pop()
        elif node != test_path:
            stack.append((indent, name))
    if require_observed and (len(top_level_plans) != 1
                             or top_level_plans[0] != len(top_level_numbers)
                             or sorted(top_level_numbers) != list(range(1, len(top_level_numbers) + 1))):
        raise GateError("Node TAP plan is missing, duplicated, or inconsistent with observed cases")
    if not statuses and wrapper_status is None and require_observed:
        raise GateError("Node TAP output contains no observed test cases")
    if not statuses and wrapper_status is None and "not ok" in output:
        statuses[f"{test_path}::unparsed-tap-failure"] = "failed"
    elif not statuses and wrapper_status is not None:
        # The wrapper is the only observed case when no nested cases exist.
        statuses[test_path] = wrapper_status
    elif not statuses and not require_observed:
        statuses[f"{test_path}::node-test-file"] = "passed"
    aggregate = "failed" if (wrapper_status == "failed"
                             or any(value == "failed" for value in statuses.values())) else (
        "skipped" if statuses and all(value == "skipped" for value in statuses.values()) else "passed"
    )
    return statuses, aggregate


def node_status_from_tap(output: str, test_path: str, *, include_file_status: bool = True,
                         require_observed: bool = False) -> dict[str, str]:
    # Routine classification retains the file-level aggregate used by existing
    # baselines. Strict cohort accounting consumes node_tap_results directly.
    statuses, aggregate = node_tap_results(output, test_path, require_observed=require_observed)
    if include_file_status:
        statuses[test_path] = aggregate
    return statuses


def ruff_executable(owned: Path) -> tuple[str | None, str | None]:
    ruff = shutil.which("ruff", path=os.environ.get("PATH", os.defpath))
    if ruff is None:
        return None, "pinned Ruff executable is required for static Python checks"
    env = clean_test_environment(owned)
    version_code, version_output, version_truncated = run_process(
        [ruff, "--version"], 10, 4096, cwd=ROOT, env=env,
    )
    if version_code or version_truncated or version_output.strip() != f"ruff {RUFF_VERSION}":
        return None, f"Ruff executable version does not match hash-locked {RUFF_VERSION}"
    return ruff, None


def check_ruff_paths(paths: list[str], owned: Path, *, rules: str, label: str) -> list[str]:
    if not paths:
        return []
    try:
        validate_python_paths(paths)
    except GateError as exc:
        return [str(exc)]
    ruff, error = ruff_executable(owned)
    if error:
        return [error]
    assert ruff is not None
    code, output, truncated = run_process(
        [ruff, "check", "--config", str(RUFF_CONFIG), "--select", rules,
         "--target-version", "py311", "--ignore-noqa", "--output-format", "concise",
         "--no-cache", "--", *paths],
        30, MAX_RUFF_OUTPUT_BYTES, cwd=ROOT, env=clean_test_environment(owned),
    )
    if code == 124:
        return [f"Ruff {label} check exceeded the 30 second timeout"]
    if truncated:
        return [f"Ruff {label} diagnostics exceeded the {MAX_RUFF_OUTPUT_BYTES} byte output bound"]
    if code:
        detail = output.strip()[:2048]
        return [f"Ruff {label} check failed" + (f": {detail}" if detail else "")]
    return []


def check_ruff_paths_batched(paths: list[str], owned: Path, *, rules: str, label: str) -> list[str]:
    """Lint a global inventory in bounded invocations under one aggregate budget."""
    if not paths:
        return []
    try:
        validate_python_paths(paths, max_paths=None)
    except GateError as exc:
        return [str(exc)]
    ruff, error = ruff_executable(owned)
    if error:
        return [error]
    assert ruff is not None

    started = time.monotonic()
    deadline = started + 30
    output_used = 0
    diagnostics: list[str] = []
    env = clean_test_environment(owned)
    for offset in range(0, len(paths), MAX_RUFF_PATHS):
        remaining_seconds = math.floor(deadline - time.monotonic())
        if remaining_seconds < 1:
            return [f"Ruff {label} checks exceeded the aggregate 30 second timeout"]
        remaining_output = MAX_RUFF_OUTPUT_BYTES - output_used
        if remaining_output <= 0:
            return [f"Ruff {label} diagnostics exceeded the {MAX_RUFF_OUTPUT_BYTES} byte aggregate output bound"]
        batch = paths[offset:offset + MAX_RUFF_PATHS]
        code, output, truncated = run_process(
            [ruff, "check", "--config", str(RUFF_CONFIG), "--select", rules,
             "--target-version", "py311", "--ignore-noqa", "--output-format", "concise",
             "--no-cache", "--", *batch],
            remaining_seconds, remaining_output, cwd=ROOT, env=env,
        )
        output_used += len(output.encode("utf-8"))
        if code == 124:
            return [f"Ruff {label} checks exceeded the aggregate 30 second timeout"]
        if truncated or output_used > MAX_RUFF_OUTPUT_BYTES:
            return [f"Ruff {label} diagnostics exceeded the {MAX_RUFF_OUTPUT_BYTES} byte aggregate output bound"]
        if code not in (0, 1):
            detail = output.strip()[:2048]
            return [f"Ruff {label} check failed" + (f": {detail}" if detail else "")]
        if code == 1:
            diagnostics.append(output)
    if diagnostics:
        detail = "\n".join(diagnostics).strip()[:2048]
        return [f"Ruff {label} check failed" + (f": {detail}" if detail else "")]
    return []


def check_tracked_python_undefined_names(owned: Path) -> list[str]:
    try:
        paths = tracked_maintained_python_paths(owned)
    except GateError as exc:
        return [str(exc)]
    if len(paths) <= MAX_RUFF_PATHS:
        return check_ruff_paths(paths, owned, rules=RUFF_GLOBAL_RULES, label=RUFF_GLOBAL_RULES)
    return check_ruff_paths_batched(paths, owned, rules=RUFF_GLOBAL_RULES, label=RUFF_GLOBAL_RULES)


def check_changed_python_rules(changed: list[str], owned: Path) -> list[str]:
    try:
        python_paths = sorted({name for name in changed if name.endswith(".py") and (ROOT / name).is_file()})
        validate_python_paths(python_paths)
    except GateError as exc:
        return [str(exc)]
    return check_ruff_paths(python_paths, owned, rules=RUFF_CHANGED_RULES, label=RUFF_CHANGED_RULES)


def verify_ruff_static_behavior(owned: Path) -> list[str]:
    with tempfile.TemporaryDirectory(prefix=".fwrouter-ruff-proof-", dir=ROOT) as temp:
        root = Path(temp)
        fixtures = {
            "valid.py": "value = 42\nprint(value)\n",
            "undefined.py": "print(missing_symbol)  # noqa: F821\n",
            "unused_import.py": "import json  # noqa: F401\n",
            "unused_local.py": "def unused_value():\n    value = 42  # noqa: F841\n",
            "missing_export.py": '__all__ = ["missing_symbol"]\n',
            "unbound_local.py": "value = 1\ndef unbound():\n    value += 1\n",
            "syntax_error.py": "def incomplete(:\n    pass\n",
        }
        for name, source in fixtures.items():
            (root / name).write_text(source, encoding="utf-8")
        valid_name = (root / "valid.py").relative_to(ROOT).as_posix()
        changed_errors = check_changed_python_rules([valid_name], owned)
        if changed_errors:
            return ["Ruff valid static fixture failed: " + " ".join(changed_errors)[:512]]
        for filename, expected in (
            ("undefined.py", "F821"),
            ("unused_import.py", "F401"),
            ("unused_local.py", "F841"),
            ("syntax_error.py", "invalid-syntax"),
        ):
            problems = check_changed_python_rules(
                [(root / filename).relative_to(ROOT).as_posix()], owned,
            )
            if not problems or expected not in " ".join(problems):
                return [f"Ruff changed-file canary failed to reject {expected}"]
        global_names = [
            (root / filename).relative_to(ROOT).as_posix()
            for filename in ("valid.py", "undefined.py", "missing_export.py", "unbound_local.py")
        ]
        global_errors = check_ruff_paths(
            global_names, owned, rules=RUFF_GLOBAL_RULES, label=RUFF_GLOBAL_RULES,
        )
        global_detail = " ".join(global_errors)
        for expected in ("F821", "F822", "F823"):
            if expected not in global_detail:
                return [f"Ruff global-name canary failed to reject {expected}"]
    return []


def run_l0(changed: list[str], owned: Path, base_commit: str) -> tuple[bool, list[str]]:
    problems: list[str] = []
    diff = diff_check(base_commit, cwd=ROOT)
    if diff.returncode:
        problems.append("git diff --check failed")
    try:
        lint_changed = changed_python_paths(base_commit, owned)
    except GateError as exc:
        problems.append(str(exc))
        lint_changed = sorted({name for name in changed if name.endswith(".py")})
    for relative in changed:
        path = ROOT / relative
        if not path.is_file():
            continue
        try:
            if relative.endswith(".py"):
                import ast
                ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            elif relative.endswith(".sh"):
                code, _, truncated = run_process(["sh", "-n", relative], 15, 32768, env=clean_test_environment(owned))
                if code or truncated:
                    problems.append(f"shell syntax failed: {relative}")
            elif relative.endswith(".js"):
                node = shutil.which("node", path=os.environ.get("PATH", os.defpath))
                if node is None:
                    problems.append(f"Node.js is required for L0 syntax check: {relative}")
                else:
                    code, _, truncated = run_process([node, "--check", relative], 15, 32768, env=clean_test_environment(owned))
                    if code or truncated:
                        problems.append(f"JavaScript syntax failed: {relative}")
            elif relative.endswith(".json"):
                json.loads(path.read_text(encoding="utf-8"))
            elif relative.endswith((".yml", ".yaml")):
                try:
                    source = path.read_text(encoding="utf-8")
                    parse_l0_yaml(relative, source)
                except ImportError:
                    problems.append(f"PyYAML is required for changed YAML L0 validation: {relative}")
        except Exception as exc:
            problems.append(f"L0 parse failed for {relative}: {type(exc).__name__}")
    problems.extend(check_tracked_python_undefined_names(owned))
    problems.extend(check_changed_python_rules(lint_changed, owned))
    problems.extend(verify_ruff_static_behavior(owned))
    return not problems, problems


def parse_l0_yaml(relative: str, source: str) -> Any:
    """Parse YAML safely, allowing Compose's data-only !override on its fixtures."""
    import yaml

    parts = Path(relative).parts
    compose_fixture = (
        len(parts) == 3 and parts[:2] == ("tests", "acceptance")
        and parts[2].startswith("compose") and parts[2].endswith((".yaml", ".yml"))
    )
    if not compose_fixture:
        return yaml.safe_load(source)

    class ComposeSafeLoader(yaml.SafeLoader):
        pass

    def construct_override(loader: Any, node: Any) -> Any:
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node, deep=True)
        raise yaml.constructor.ConstructorError(
            None, None, "Compose !override must tag a mapping or sequence", node.start_mark,
        )

    ComposeSafeLoader.add_constructor("!override", construct_override)
    loader = ComposeSafeLoader(source)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def command_validate_unit_fixtures(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    rows = {row["path"]: row for row in manifest["test_files"]}
    cohort_paths = UNIT_FIXTURE_COHORTS[args.cohort]
    if set(cohort_paths) - rows.keys():
        raise GateError("fixed unit fixture cohort contains paths absent from the validated manifest")
    cohort = [rows[path] for path in cohort_paths]
    if any(row.get("native") or row.get("execution_profile") for row in cohort):
        raise GateError("unit fixture cohort cannot contain native or qualified-profile suites")
    missing = [path for path in cohort_paths if not (ROOT / path).is_file()]
    if missing:
        raise GateError("fixed unit fixture files are missing: " + ", ".join(missing))

    owned = Path(tempfile.mkdtemp(prefix="fwrouter-unit-fixtures-", dir="/tmp"))
    env = clean_test_environment(owned)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "backend/tests"), str(ROOT / "backend")])
    artifact_root = Path(args.artifact_dir) if args.artifact_dir else None
    if artifact_root is not None:
        artifact_root.mkdir(parents=True, exist_ok=True)
    executions: list[dict[str, Any]] = []
    failed = False
    try:
        rev_code, revision, rev_truncated = run_process(
            ["git", "rev-parse", "HEAD"], 10, 256, cwd=ROOT, env=env)
        if rev_code or rev_truncated or not re.fullmatch(r"[0-9a-f]{40}\s*", revision):
            raise GateError("cannot identify source revision for unit fixture evidence")
        for row in cohort:
            path = row["path"]
            suite_root, reports_root = create_suite_root(owned, "unit-fixture-" + path)
            report_id = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
            node_report_path = reports_root / f"{report_id}.nodes.json"
            junit_path = reports_root / f"{report_id}.junit.xml"
            suite_env = dict(env)
            suite_env["FWROUTER_PYTEST_COORDINATOR_ROOT"] = str(suite_root.resolve())
            suite_env["FWROUTER_GATE_NODE_REPORT"] = str(node_report_path)
            suite_env["TMPDIR"] = str(suite_root / "tmp")
            installer_node_status: dict[str, str] | None = None
            if path == "installer/test-install.sh":
                argv = ["sh", path]
                cwd = ROOT
            elif path.startswith("ui/"):
                argv = [
                    "node", "--test", "--test-reporter=tap", "--test-reporter-destination=stdout",
                    "--test-reporter=junit", f"--test-reporter-destination={junit_path}", path,
                ]
                cwd = ROOT
            elif (path.startswith("backend/") or path.startswith("integrations/")
                  or path.startswith("installer/tests/") or path in STDLIB_CONTRACT_PATHS):
                rel = path.removeprefix("backend/")
                argv = [sys.executable, "-m", "pytest", "-p", "gate_plugin", "-p", "no:cacheprovider",
                        "--basetemp", str(suite_root / "pytest-tmp"), f"--junitxml={junit_path}", rel]
                cwd = ROOT / "backend" if path.startswith("backend/") else ROOT
            else:
                raise GateError(f"unit fixture cohort has no reviewed runner adapter: {path}")
            code, output, truncated = run_process(
                argv, row["timeout_seconds"], row["max_output_bytes"], cwd=cwd, env=suite_env)
            if path == "installer/test-install.sh":
                installer_node_status = write_installer_smoke_junit(
                    junit_path, path, code, truncated)
            artifact_id = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
            junit_bytes = b""
            junit_error = None
            if not junit_path.is_symlink() and junit_path.is_file():
                if junit_path.stat().st_size <= row["max_artifact_bytes"]:
                    candidate_bytes = junit_path.read_bytes()
                    if len(candidate_bytes) <= row["max_artifact_bytes"]:
                        try:
                            junit_bytes = sanitize_junit_artifact(
                                candidate_bytes, row["max_artifact_bytes"])
                        except GateError as exc:
                            junit_error = str(exc)
                    else:
                        junit_error = "unit fixture JUnit report exceeded its artifact bound"
                else:
                    junit_error = "unit fixture JUnit report exceeded its artifact bound"
            else:
                junit_error = "unit fixture JUnit report is missing or unsafe"
            if junit_bytes:
                if junit_path.is_symlink():
                    junit_bytes = b""
                    junit_error = "unit fixture JUnit report became unsafe"
                else:
                    junit_path.write_bytes(junit_bytes)
                    if artifact_root is not None:
                        (artifact_root / f"{artifact_id}.junit.xml").write_bytes(junit_bytes)
            if artifact_root is not None:
                log_bytes = redact_failure_output(output).encode("utf-8")
                (artifact_root / f"{artifact_id}.log").write_bytes(log_bytes)
            observed: dict[str, str] = {}
            authorized_skip_reasons: dict[str, dict[str, Any]] = {}
            tap_file_status: str | None = None
            validation_error = None
            junit_case_names: list[str] = []
            if junit_bytes:
                try:
                    junit_case_names = read_junit_case_names(
                        junit_path, row["max_artifact_bytes"])
                except GateError as exc:
                    junit_error = str(exc)
            try:
                if path.startswith("ui/"):
                    observed, tap_file_status = node_tap_results(output, path, require_observed=True)
                elif path == "installer/test-install.sh":
                    observed = installer_node_status or {}
                else:
                    plugin_result = node_report_from_plugin(node_report_path, row["max_artifact_bytes"])
                    observed = plugin_result["node_status"]
                    authorized_skip_reasons = plugin_result["authorized_skip_reasons"]
                    validate_authorized_node_skips(manifest, observed, authorized_skip_reasons,
                                                   required_paths={path})
            except GateError as exc:
                observed = {}
                validation_error = str(exc)
            if validation_error is None:
                if junit_error:
                    validation_error = junit_error
                else:
                    try:
                        validate_junit_report(
                            junit_path, row["max_artifact_bytes"], len(observed),
                            None if path.startswith("ui/") else set(observed))
                    except GateError as exc:
                        validation_error = str(exc)
            junit_digest = hashlib.sha256(junit_bytes).hexdigest() if junit_bytes else None
            complete = (validation_error is None
                        and policy_complete_node_results(manifest, observed, authorized_skip_reasons,
                                                         required_paths={path})
                        and tap_file_status in (None, "passed"))
            status = "passed" if code == 0 and not truncated and complete else "failed"
            failed |= status != "passed"
            executions.append({
                "path": path, "status": status, "exit_code": code,
                "node_count": len(observed), "node_status": observed,
                "authorized_skip_reasons": authorized_skip_reasons,
                **({"file_status": tap_file_status} if path.startswith("ui/") else {}),
                "junit_case_count": len(junit_case_names),
                "junit_case_names": junit_case_names,
                "junit_report_bytes": len(junit_bytes),
                "junit_report_sha256": junit_digest,
                "junit_digest_scope": "published_sanitized_junit_xml",
                "junit_identity_validation": (
                    "exact_tap_ids_by_count" if path.startswith("ui/") else
                    "exact_installer_smoke_nodeid" if path == "installer/test-install.sh" else
                    "exact_pytest_nodeids"),
                "output_limit_exceeded": truncated,
                "captured_output_redacted": redact_failure_output(output) if status != "passed" else "",
                "validation_error": validation_error,
            })
        report = {
            "schema_version": 1, "kind": "fwrouter-unit-fixture-validation/v1",
            "source_commit": revision.strip(), "manifest_version": manifest["version"],
            "cohort": args.cohort, "paths": list(cohort_paths), "executions": executions,
            "junit_identity_limitations": [
                "Node's built-in JUnit reporter has no stable node IDs; its case count/status is cross-checked against exact TAP IDs."
            ],
            "status": "failed" if failed else "passed",
        }
        report["report_digest"] = canonical_digest(report)
        payload = json.dumps(report, sort_keys=True, indent=2) + "\n"
        if len(payload.encode("utf-8")) > MAX_REPORT_BYTES:
            raise GateError("unit fixture evidence report exceeded its size bound")
        if args.output:
            Path(args.output).write_text(payload, encoding="utf-8")
        if artifact_root is not None:
            (artifact_root / "unit-fixtures-report.json").write_text(payload, encoding="utf-8")
        print(payload, end="")
        return 1 if failed else 0
    finally:
        shutil.rmtree(owned, ignore_errors=True)


def _routine_shard_report(plan: dict[str, Any], manifest: dict[str, Any], shard_group: str,
                          selected: list[dict[str, Any]], executions: list[dict[str, Any]],
                          node_status: dict[str, str], blocked: list[str], *,
                          l0_owned: bool, l0_ok: bool, l0_elapsed: float,
                          l0_problems: list[str]) -> dict[str, Any]:
    expected = [{"suite": row["id"], "path": row["path"],
                 "primary_level": row["primary_level"], "domain": row["domain"],
                 "execution_group": shard_group,
                 "execution_profile": row.get("execution_profile")}
                for row in selected]
    expected_paths = [row["path"] for row in expected]
    observed_paths = [row.get("path") for row in executions]
    execution_ids = [row.get("suite") for row in executions]
    collected_nodes = [node for row in executions for node in row.get("collected_node_ids", [])]
    executed_nodes = [node for row in executions for node in row.get("executed_node_ids", [])]
    authorized_skip_reasons = {
        node: reason for row in executions
        for node, reason in row.get("authorized_skip_reasons", {}).items()
    }
    # Python contract files now run under pytest and emit exact unittest method
    # IDs.  Only retain a bare path as a marker when an adapter genuinely emits
    # that synthetic file-level ID; never hide observed method-level coverage.
    file_markers = sorted(path for path in node_status
                          if path in STDLIB_CONTRACT_PATHS and "::" not in path)
    result = {
        "schema": "fwrouter-routine-shard/v1",
        "source_commit": plan["source_commit"],
        "plan_digest": plan["plan_digest"],
        "manifest_version": manifest["version"],
        "manifest_digest": plan["manifest_digest"],
        "shard_group": shard_group,
        "expected_suites": expected,
        "expected_suite_ids": [row["suite"] for row in expected],
        "collected_suite_ids": execution_ids,
        "executed_suite_ids": [row.get("suite") for row in executions
                                if row.get("status") == "passed"],
        "expected_paths": expected_paths,
        "collected_paths": observed_paths,
        "executed_paths": [row.get("path") for row in executions
                            if row.get("status") == "passed"],
        "executions": executions,
        "node_status": node_status,
        "authorized_skip_reasons": authorized_skip_reasons,
        "host_qualification_status": "NOT_VERIFIED",
        "expected_node_ids": collected_nodes,
        "collected_node_ids": collected_nodes,
        "executed_node_ids": executed_nodes,
        "node_status_count": len(node_status),
        "unique_node_status_count": len(set(node_status)),
        "file_marker_paths": file_markers,
        "file_marker_semantics": "one suite-file marker, not individual test-method IDs",
        "selected_levels": sorted({row["primary_level"] for row in expected}),
        "selected_domains": sorted({row["domain"] for row in expected}),
        "duration_seconds": round(sum(float(row.get("elapsed_seconds", 0.0)) for row in executions)
                                   + (l0_elapsed if l0_owned else 0.0), 3),
        "l0": {"owned": l0_owned,
               "status": ("passed" if l0_ok else "failed") if l0_owned else "not_owned",
               "elapsed_seconds": l0_elapsed if l0_owned else 0.0,
               "checks": ["git diff --check", "changed-source syntax"] if l0_owned else [],
               "problems": l0_problems if l0_owned else []},
        "blocked_reasons": blocked,
        "status": "passed" if not blocked and l0_ok else "failed",
        "qualification_scope": "shard-only; full eligibility requires strict aggregate",
    }
    result["shard_digest"] = canonical_digest(result)
    return result


def cleanup_owned_temp(root: Path, *, max_entries: int = 128) -> dict[str, Any]:
    """Remove one exact private test root, making only its owned dirs removable."""
    root = Path(root)
    uid = os.geteuid()
    entries: list[dict[str, Any]] = []
    directories: list[tuple[str, int, int, int]] = []
    errors: list[str] = []
    node_count = 0
    truncated = False
    parent_fd = root_fd = None
    root_identity = None
    restored = 0
    cleanup_error = None
    safe = True
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def residual(*, path_still_present: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "residual", "root_name": root.name,
            "entries": entries[:max_entries], "truncated": truncated,
            "readonly_directories_restored": restored,
        }
        if errors:
            result["diagnostic_errors"] = sorted(set(errors))[:8]
        if cleanup_error:
            result["cleanup_error"] = cleanup_error
        if not path_still_present:
            result["path_absent_but_original_identity_unproven"] = True
        return result

    try:
        if not root.is_absolute() or root.name in {"", ".", ".."}:
            errors.append("unsafe_root_path")
            return residual()
        parent_fd = os.open(root.parent, flags)
        try:
            root_lstat = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            errors.append("root_identity_unavailable_" + type(exc).__name__)
            return residual(path_still_present=False)
        if not stat.S_ISDIR(root_lstat.st_mode) or root_lstat.st_uid != uid:
            errors.append("unsafe_root_type_or_owner")
            return residual()
        root_fd = os.open(root.name, flags, dir_fd=parent_fd)
        root_identity = os.fstat(root_fd)
        if (not stat.S_ISDIR(root_identity.st_mode) or root_identity.st_uid != uid
                or root_identity.st_dev != root_lstat.st_dev
                or root_identity.st_ino != root_lstat.st_ino):
            errors.append("root_identity_changed_during_open")
            return residual()
        root_device = root_identity.st_dev
        stack: list[tuple[int, str]] = [(os.dup(root_fd), ".")]
        while stack:
            directory_fd, relative = stack.pop()
            try:
                directory_info = os.fstat(directory_fd)
                node_count += 1
                if node_count > 20000:
                    errors.append("inventory_limit_exceeded")
                    safe = False
                    break
                directories.append((relative, directory_info.st_dev,
                                    directory_info.st_ino, directory_info.st_mode))
                if len(entries) < max_entries:
                    entries.append({"path": relative[:256], "kind": "directory",
                                    "mode": stat.S_IMODE(directory_info.st_mode),
                                    "uid": directory_info.st_uid})
                else:
                    truncated = True
                if (directory_info.st_uid != uid or directory_info.st_dev != root_device
                        or not stat.S_ISDIR(directory_info.st_mode)):
                    errors.append("foreign_owner_or_filesystem")
                    safe = False
                    break
                with os.scandir(directory_fd) as children:
                    names = sorted((child.name for child in children), reverse=True)
                for name in names:
                    child_info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    node_count += 1
                    if node_count > 20000:
                        errors.append("inventory_limit_exceeded")
                        safe = False
                        break
                    if stat.S_ISLNK(child_info.st_mode):
                        kind = "symlink"
                    elif stat.S_ISDIR(child_info.st_mode):
                        kind = "directory"
                    elif stat.S_ISREG(child_info.st_mode):
                        kind = "file"
                    elif stat.S_ISFIFO(child_info.st_mode):
                        kind = "fifo"
                    elif stat.S_ISSOCK(child_info.st_mode):
                        kind = "socket"
                    else:
                        kind = "other"
                    child_relative = name if relative == "." else f"{relative}/{name}"
                    if len(entries) < max_entries:
                        entries.append({"path": child_relative[:256], "kind": kind,
                                        "mode": stat.S_IMODE(child_info.st_mode),
                                        "uid": child_info.st_uid})
                    else:
                        truncated = True
                    if child_info.st_uid != uid or child_info.st_dev != root_device:
                        errors.append("foreign_owner_or_filesystem")
                        safe = False
                        break
                    if kind == "directory":
                        child_fd = os.open(name, flags, dir_fd=directory_fd)
                        opened = os.fstat(child_fd)
                        if (opened.st_dev != child_info.st_dev or opened.st_ino != child_info.st_ino
                                or opened.st_uid != uid or not stat.S_ISDIR(opened.st_mode)):
                            os.close(child_fd)
                            errors.append("owned_directory_changed_during_inventory")
                            safe = False
                            break
                        stack.append((child_fd, child_relative))
                    elif kind not in {"symlink", "file", "fifo", "socket"}:
                        errors.append("special_file_in_owned_temp_root")
                        safe = False
                        break
                if not safe:
                    break
            except OSError as exc:
                errors.append(type(exc).__name__)
                safe = False
                break
            finally:
                os.close(directory_fd)
        if not safe:
            for pending_fd, _ in stack:
                try:
                    os.close(pending_fd)
                except OSError:
                    pass
        if safe:
            for relative, device, inode, original_mode in reversed(directories):
                descriptor = os.dup(root_fd)
                try:
                    if relative != ".":
                        for component in relative.split("/"):
                            next_descriptor = os.open(component, flags, dir_fd=descriptor)
                            os.close(descriptor)
                            descriptor = next_descriptor
                    current = os.fstat(descriptor)
                    if (not stat.S_ISDIR(current.st_mode) or current.st_uid != uid
                            or current.st_dev != device or current.st_ino != inode):
                        errors.append("owned_directory_changed_before_cleanup")
                        safe = False
                        break
                    if (original_mode & stat.S_IRWXU) != stat.S_IRWXU:
                        os.fchmod(descriptor, original_mode | stat.S_IRWXU)
                        restored += 1
                except OSError as exc:
                    errors.append(type(exc).__name__)
                    safe = False
                    break
                finally:
                    os.close(descriptor)
        if safe:
            try:
                current_path = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
                if (not stat.S_ISDIR(current_path.st_mode)
                        or current_path.st_uid != uid
                        or current_path.st_dev != root_identity.st_dev
                        or current_path.st_ino != root_identity.st_ino):
                    errors.append("root_path_identity_changed_before_cleanup")
                    safe = False
            except OSError as exc:
                errors.append("root_identity_unavailable_before_cleanup_" + type(exc).__name__)
                safe = False
        if safe:
            if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
                errors.append("descriptor_safe_rmtree_unavailable")
                safe = False
            else:
                try:
                    shutil.rmtree(root.name, dir_fd=parent_fd)
                except OSError as exc:
                    cleanup_error = type(exc).__name__
        try:
            remaining_path = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
            path_absent = False
        except FileNotFoundError:
            path_absent = True
            remaining_path = None
        original_after = os.fstat(root_fd)
        original_unlinked = original_after.st_nlink == 0
        if path_absent and original_unlinked:
            return {"status": "removed", "root_name": root.name, "entries": [],
                    "truncated": False, "readonly_directories_restored": restored}
        if path_absent and not original_unlinked:
            errors.append("original_root_still_linked_after_path_disappeared")
        elif remaining_path is not None and (remaining_path.st_dev != root_identity.st_dev
                                              or remaining_path.st_ino != root_identity.st_ino):
            errors.append("root_path_identity_changed_during_cleanup")
    except OSError as exc:
        errors.append(type(exc).__name__)
    finally:
        if root_fd is not None:
            os.close(root_fd)
        if parent_fd is not None:
            os.close(parent_fd)
    return residual(path_still_present=root.exists() or root.is_symlink())


def command_run(args: argparse.Namespace) -> int:
    manifest = load_manifest(Path(args.manifest))
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    ensure_plan(plan, manifest, allow_l6=args.manual_full_suite,
                allow_manual_subset=args.manual_subset)
    if args.include_native != bool(plan.get("include_native")):
        raise GateError("--include-native must match the immutable plan selection")
    owned = Path(tempfile.mkdtemp(
        prefix=f"fwrouter-gate-{plan['source_commit'][:8]}-", dir="/tmp"
    ))
    env = clean_test_environment(owned)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "backend/tests"), str(ROOT / "backend")])
    selected = [row for row in manifest["test_files"] if row["path"] in set(plan["selected_files"]) and row["primary_level"] in set(plan["required_levels"]) - {"L0"}]
    shard_group = getattr(args, "shard_group", None)
    if shard_group is not None:
        if shard_group not in ROUTINE_SHARD_GROUPS:
            raise GateError("unknown routine shard group")
        selected = sorted((row for row in selected if row.get("execution_group") == shard_group),
                          key=lambda row: row["path"])
    hosted_profiles = EXECUTION_PROFILES
    deferred_paths = {
        row["path"] for row in selected
        if getattr(args, "defer_hosted", False) and row.get("execution_profile") in hosted_profiles
    }
    blocked: list[str] = []
    node_status: dict[str, str] = {}
    executions: list[dict[str, Any]] = []
    failure_locations: list[str] = []
    failure_diagnostics: list[dict[str, Any]] = []
    installer_progress = None
    try:
        l0_owned = shard_group is None or shard_group == ROUTINE_SHARD_GROUPS[0]
        if l0_owned:
            l0_started = time.monotonic()
            l0_ok, l0_problems = run_l0(plan["changed_paths"], owned, plan["base_commit"])
            l0_elapsed = round(time.monotonic() - l0_started, 3)
        else:
            l0_ok, l0_problems, l0_elapsed = True, [], 0.0
        # Required native suites never become green through a pytest skip.
        for row in selected:
            if row["path"] in deferred_paths:
                continue
            if row.get("execution_profile") in EXECUTION_PROFILES:
                profile = row["execution_profile"]
                message = ("hosted isolated Compose launcher is not available in the routine gate"
                           if profile == "hosted-isolated-compose" else
                           "exact hosted-kernel-packet launcher is not available in the routine gate"
                           if profile == PACKET_EXECUTION_PROFILE else
                           "requires a qualified child-process profile; none is available in the routine gate")
                blocked.append(f"{row['path']}: {message}")
                if row.get("native") and not args.include_native and (
                    row["path"] in plan.get("required_native_suites", [])
                    or plan.get("full_suite_required") or plan.get("mandatory_suite_required")
                ):
                    blocked.append(f"{row['path']}: required native suite needs explicit --include-native planning")
                continue
            if not row.get("native"):
                continue
            if not args.include_native:
                if (row["path"] in plan.get("required_native_suites", [])
                        or plan.get("full_suite_required") or plan.get("mandatory_suite_required")):
                    blocked.append(f"{row['path']}: required native suite needs explicit --include-native planning")
            elif row["path"].endswith("test_protocol_native_validation.py"):
                binary = args.mihomo_binary
                if not binary or not Path(binary).is_file():
                    blocked.append(f"{row['path']}: pinned Mihomo binary missing; provide --mihomo-binary")
                else:
                    check = subprocess.run([binary, "-v"], capture_output=True, text=True, timeout=10, check=False, env=env)
                    if check.returncode or not check.stdout.startswith("Mihomo Meta v1.19.31 "):
                        blocked.append(f"{row['path']}: pinned Mihomo v1.19.31 verification failed")
                    else:
                        env["FWROUTER_TEST_MIHOMO_BINARY"] = str(Path(binary).resolve())
            elif row["path"].endswith("test_xray_native_readback.py"):
                image = args.xray_image
                if not image or not image.startswith("sha256:"):
                    blocked.append(f"{row['path']}: immutable local Xray image ID missing; provide --xray-image sha256:…")
                elif shutil.which("docker", path=env["PATH"]) is None:
                    blocked.append(f"{row['path']}: Docker is not present for local isolated Xray readback")
                else:
                    check = subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=10, check=False, env=env)
                    if check.returncode:
                        blocked.append(f"{row['path']}: immutable Xray image is not already present")
                    else:
                        env["FWROUTER_XRAY_TEST_IMAGE"] = image
        for row in selected:
            path = row["path"]
            adapter = runner_adapter(row, manifest)
            if path in deferred_paths:
                local_node_names = routine_node_override_names(manifest, path)
                local_node_status: dict[str, str] = {}
                local_node_problem: str | None = None
                if local_node_names:
                    suite_root, reports_root = create_suite_root(owned, row["id"] + "-routine-nodes")
                    report_id = hashlib.sha256((row["id"] + "-routine-nodes").encode("utf-8")).hexdigest()[:16]
                    node_report_path = reports_root / f"{report_id}.nodes.json"
                    suite_env = dict(env)
                    suite_env["FWROUTER_PYTEST_COORDINATOR_ROOT"] = str(suite_root.resolve())
                    suite_env["FWROUTER_GATE_NODE_REPORT"] = str(node_report_path)
                    suite_env["TMPDIR"] = str(suite_root / "tmp")
                    rel = path.removeprefix("backend/")
                    argv = [sys.executable, "-m", "pytest", "-p", "gate_plugin", "-p", "no:cacheprovider",
                            "--basetemp", str(suite_root / "pytest-tmp"),
                            *(f"{rel}::{name}" for name in local_node_names)]
                    code, output, truncated = run_process(argv, row["timeout_seconds"], row["max_output_bytes"],
                                                          cwd=ROOT / "backend", env=suite_env)
                    local_node_status = node_status_from_plugin(node_report_path, row["max_artifact_bytes"])
                    expected_local = {f"{path}::{name}" for name in local_node_names}
                    if (code != 0 or truncated or set(local_node_status) != expected_local
                            or any(status != "passed" for status in local_node_status.values())):
                        local_node_problem = "exact routine node carve-out failed or was incomplete"
                        blocked.append(f"{path}: {local_node_problem}")
                        if len(failure_diagnostics) < 64:
                            failure_diagnostics.append({
                                "path": path, "suite": row["id"] + "-routine-nodes", "exit_code": code,
                                "output_limit_exceeded": truncated,
                                "failed_or_skipped_node_ids": sorted(
                                    node for node, status in local_node_status.items() if status != "passed"),
                                "captured_output_redacted": redact_failure_output(output),
                            })
                    node_status.update(local_node_status)
                executions.append({
                    "suite": row["id"], "path": path,
                    "primary_level": row["primary_level"],
                    "domain": row["domain"], "execution_group": row.get("execution_group"),
                    "status": "deferred_remote_hosted",
                    "elapsed_seconds": 0.0,
                    "fixture_identity": row["fixture_identity"],
                    "fixture_identity_sha256": hashlib.sha256(row["fixture_identity"].encode()).hexdigest(),
                    "fixture_owner": row["fixture_owner"],
                    "execution_profile": row["execution_profile"],
                    "collected_node_ids": sorted(local_node_status),
                    "executed_node_ids": sorted(local_node_status),
                    "node_status": local_node_status,
                    **({"routine_node_status": local_node_status,
                        "routine_node_problem": local_node_problem} if local_node_names else {}),
                })
                continue
            if row.get("execution_profile") in EXECUTION_PROFILES:
                executions.append({"suite": row["id"], "path": path,
                                   "primary_level": row["primary_level"],
                                   "domain": row["domain"], "execution_group": row.get("execution_group"),
                                   "status": "blocked_missing_execution_profile",
                                   "elapsed_seconds": 0.0,
                                   "fixture_identity": row["fixture_identity"],
                                   "fixture_identity_sha256": hashlib.sha256(row["fixture_identity"].encode()).hexdigest(),
                                   "fixture_owner": row["fixture_owner"]})
                continue
            if row.get("native") and any(path in reason for reason in blocked):
                executions.append({"suite": row["id"], "path": path, "primary_level": row["primary_level"],
                                   "domain": row["domain"], "execution_group": row.get("execution_group"),
                                   "execution_profile": row.get("execution_profile"),
                                   "status": "blocked_missing_required_dependency", "elapsed_seconds": 0.0,
                                   "fixture_identity": row["fixture_identity"],
                                   "fixture_identity_sha256": hashlib.sha256(row["fixture_identity"].encode()).hexdigest(),
                                   "fixture_owner": row["fixture_owner"]})
                continue
            suite_env = dict(env)
            node_report_path: Path | None = None
            if adapter == "pytest-nodeid":
                rel = path.removeprefix("backend/")
                suite_root, reports_root = create_suite_root(owned, row["id"])
                report_id = hashlib.sha256(row["id"].encode("utf-8")).hexdigest()[:16]
                node_report_path = reports_root / f"{report_id}.nodes.json"
                suite_env["FWROUTER_PYTEST_COORDINATOR_ROOT"] = str(suite_root.resolve())
                suite_env["FWROUTER_GATE_NODE_REPORT"] = str(node_report_path)
                suite_env["TMPDIR"] = str(suite_root / "tmp")
                argv = [sys.executable, "-m", "pytest", "-p", "gate_plugin", "-p", "no:cacheprovider", "--basetemp", str(suite_root / "pytest-tmp"), rel]
                if plan.get("manual_subset"):
                    argv.extend(["-m", f"level(value='{plan['subset_selector']['level']}')"])
                cwd = ROOT / "backend" if path.startswith("backend/") else ROOT
                # Both integration and installer pytest files need backend modules.
                if cwd == ROOT:
                    suite_env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "backend/tests"), str(ROOT / "backend")])
            elif adapter == "node-tap":
                suite_root, _reports_root = create_suite_root(owned, row["id"])
                suite_env["TMPDIR"] = str(suite_root / "tmp")
                argv = ["node", "--test", "--test-reporter=tap", path]
                cwd = ROOT
            elif adapter == "declared-shell-case":
                argv = ["sh", path]
                cwd = ROOT
            else:
                blocked.append(f"{path}: no reviewed runner adapter")
                executions.append({"suite": row["id"], "path": path, "primary_level": row["primary_level"],
                                   "domain": row["domain"], "execution_group": row.get("execution_group"),
                                   "execution_profile": row.get("execution_profile"),
                                   "status": "blocked_no_runner"})
                continue
            max_output = row["max_output_bytes"]
            suite_started = time.monotonic()
            trace_installer = (shard_group == "installer-startup" and adapter == "pytest-nodeid"
                               and path == "installer/tests/test_local_deployment.py")
            if trace_installer:
                deadline_ms = int((suite_started + row["timeout_seconds"]) * 1000)
                suite_env["FWROUTER_GATE_INSTALLER_DEADLINE_MS"] = str(deadline_ms)
            code, output, truncated = run_process(argv, row["timeout_seconds"], max_output, cwd=cwd, env=suite_env)
            suite_elapsed = round(time.monotonic() - suite_started, 3)
            if trace_installer and code == 124:
                installer_progress = _installer_timeout_progress(reports_root, row["timeout_seconds"])
            node_report_size = (
                node_report_path.stat().st_size
                if node_report_path is not None and node_report_path.exists() else 0
            )
            artifact_exceeded = node_report_size > row["max_artifact_bytes"]
            if adapter == "pytest-nodeid":
                assert node_report_path is not None
                plugin_result = ({} if artifact_exceeded else
                                 node_report_from_plugin(node_report_path, row["max_artifact_bytes"]))
                observed = plugin_result.get("node_status", {})
                authorized_skip_reasons = plugin_result.get("authorized_skip_reasons", {})
                if not artifact_exceeded:
                    validate_authorized_node_skips(manifest, observed, authorized_skip_reasons,
                                                   required_paths={path})
            elif adapter == "node-tap":
                observed = node_status_from_tap(output, path, require_observed=True)
                authorized_skip_reasons = {}
            else:
                observed = {f"{path}::{row['id']}": "passed" if code == 0 else "failed"}
                authorized_skip_reasons = {}
            node_status.update(observed)
            complete_nodes = False
            try:
                complete_nodes = policy_complete_node_results(
                    manifest, observed, authorized_skip_reasons, required_paths={path})
            except GateError as exc:
                blocked.append(f"{path}: {exc}")
            status = "passed" if code == 0 and not truncated and not artifact_exceeded and complete_nodes else "failed"
            executions.append({"suite": row["id"], "path": path, "primary_level": row["primary_level"],
                               "domain": row["domain"], "execution_group": row.get("execution_group"),
                               "execution_profile": row.get("execution_profile"), "status": status,
                               "exit_code": code, "elapsed_seconds": suite_elapsed,
                               "output_bytes_captured": len(output.encode()), "output_limit_exceeded": truncated,
                               "node_report_bytes": node_report_size, "report_limit_exceeded": artifact_exceeded,
                               "node_count": len(observed), "collected_node_ids": sorted(observed),
                               "executed_node_ids": sorted(observed), "node_status": observed,
                               "authorized_skip_reasons": authorized_skip_reasons,
                               "fixture_identity": row["fixture_identity"],
                               "fixture_identity_sha256": hashlib.sha256(row["fixture_identity"].encode()).hexdigest(),
                               "fixture_owner": row["fixture_owner"], "command": argv})
            if adapter == "pytest-nodeid":
                _attach_sqlite_wal_sample(executions[-1], plugin_result)
            if status != "passed":
                # Keep locations from the entire captured output, even when a large
                # assertion diff pushes the failing frame out of the log tail.
                if shard_group and adapter in {"node-tap", "pytest-nodeid"} and len(failure_locations) < 16:
                    pattern = re.escape(Path(path).name) + r":([0-9]{1,7})(?::[0-9]+)?(?=[:)\s])"
                    lines = list(dict.fromkeys(re.findall(pattern, output)))[:24]
                    if lines:
                        failure_locations.append(f"{path} lines {', '.join(lines)}")
                blocked.append(f"{path}: command or test result failed/was incomplete")
                if len(failure_diagnostics) < 64:
                    failure_diagnostics.append({
                        "path": path,
                        "suite": row["id"],
                        "exit_code": code,
                        "output_limit_exceeded": truncated,
                        "node_report_limit_exceeded": artifact_exceeded,
                        "failed_or_skipped_node_ids": sorted(
                            node for node, node_result in observed.items()
                            if node_result != "passed"
                        )[:256],
                        "captured_output_redacted": redact_failure_output(output),
                    })
        completed_levels = sorted({row["primary_level"] for row in selected if any(entry["path"] == row["path"] and entry["status"] == "passed" for entry in executions)})
        if l0_ok:
            completed_levels.insert(0, "L0")
        else:
            blocked.extend(l0_problems)
        if shard_group is not None:
            report = _routine_shard_report(
                plan, manifest, shard_group, selected, executions, node_status, blocked,
                l0_owned=l0_owned, l0_ok=l0_ok, l0_elapsed=l0_elapsed,
                l0_problems=l0_problems,
            )
            if args.output:
                atomic_json(Path(args.output), report)
            print_json(report)
            if failure_locations:
                sys.stdout.flush()
                for location in failure_locations:
                    print("Failure location:", location, file=sys.stderr)
            if installer_progress is not None:
                try:
                    sys.stdout.flush()
                    print("Installer timeout:", installer_progress, file=sys.stderr, flush=True)
                except OSError:
                    pass  # This is not part of the shard report.
            return 0 if report["status"] == "passed" else 1
        result = {
            "schema_version": 1,
            "evidence_scope": (
                "manual_subset" if plan.get("manual_subset") else
                "L6_full_suite" if plan.get("full_suite_required") else
                "mandatory_all_safe_suites" if plan.get("mandatory_suite_required") else
                "affected_change"
            ),
            "deploy_eligibility": False if plan.get("manual_subset") else None,
            "source_commit": plan["source_commit"],
            "baseline_commit": None,
            "manifest_version": manifest["version"],
            "manifest_digest": plan["manifest_digest"],
            "tool_version": TOOL_VERSION,
            "required_execution_profiles": plan["required_execution_profiles"],
            "quick_deferred_profile_suites": plan.get("quick_deferred_profile_suites", []),
            "deferred_remote_suites": sorted(deferred_paths),
            **_staging_gate_evidence(plan),
            "execution_complete": not deferred_paths,
            "host_qualification_status": "NOT_VERIFIED",
            "available_execution_profiles": [],
            "environment": environment_evidence(env),
            "plan_digest": plan["plan_digest"],
            "completed_levels": completed_levels,
            "l0": {"status": "passed" if l0_ok else "failed", "elapsed_seconds": l0_elapsed, "checks": ["git diff --check", "changed-source syntax"], "problems": l0_problems},
            "executions": [{"suite": "L0-static", "path": "@L0", "status": "passed" if l0_ok else "failed", "primary_level": "L0", "elapsed_seconds": l0_elapsed}, *executions],
            "node_status": node_status,
            "authorized_skip_reasons": {
                node: reason for entry in executions
                for node, reason in entry.get("authorized_skip_reasons", {}).items()
            },
            "blocked_reasons": blocked,
            "failure_diagnostics": failure_diagnostics,
            "eligible": False,
            "raw_output_retained": False,
            "redacted_failure_output_retained": bool(failure_diagnostics),
            "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }
        try:
            baseline_path = Path(args.baseline) if args.baseline else ROOT / manifest["baseline_policy_file"]
            baseline = load_baseline(baseline_path)
            result["baseline_commit"] = baseline["baseline_commit"]
            classification = classify(plan, result, baseline)
            result["classification"] = classification
            result["eligible"] = (
                not blocked
                and classification["eligible"]
                and set(plan["required_levels"]) <= set(completed_levels)
            )
        except (GateError, OSError, ValueError, KeyError) as exc:
            result["blocked_reasons"].append(f"baseline classification unavailable: {type(exc).__name__}")
        result["report_digest"] = canonical_digest(result)
        if args.output:
            atomic_json(Path(args.output), result)
        print_json(result)
        # A deferred unit leg may finish successfully so a workflow aggregator
        # can collect the independent hosted receipt.  It can never establish
        # eligibility: the report contains non-passing deferred suite rows and
        # promote() rejects them.  Any actual test/profile failure stays red.
        if result["eligible"]:
            return 0
        if getattr(args, "defer_hosted", False) and deferred_paths and not blocked:
            by_path = {entry.get("path"): entry for entry in executions}
            executed_paths = set(by_path) - deferred_paths
            execution_complete = (
                l0_ok
                and executed_paths == set(plan["selected_files"]) - deferred_paths
                and all(by_path[path].get("status") == "passed" for path in executed_paths)
            )
            classification = result.get("classification")
            if not isinstance(classification, dict):
                classification = {}
            deferred_ids = {
                node for node in classification.get("baseline_failures_skipped_or_uncollected", [])
                if canonical_test_path(node.split("::", 1)[0]) in deferred_paths
            }
            classification_ok_except_deferred = (
                isinstance(classification, dict)
                and classification.get("source_commit") == plan.get("source_commit")
                and classification.get("plan_digest") == plan.get("plan_digest")
                and set(classification.get("selected_files", [])) == set(plan.get("selected_files", []))
                and not classification.get("novel_failures")
                and not classification.get("baseline_failures_unapproved")
                and set(classification.get("baseline_failures_skipped_or_uncollected", [])) == deferred_ids
            )
            if (execution_complete and classification_ok_except_deferred
                    and not result.get("blocked_reasons")):
                return 0
        return 1
    finally:
        cleanup = cleanup_owned_temp(owned)
        if shard_group is not None and args.output:
            report_path = Path(args.output)
            if report_path.is_file() and not report_path.is_symlink():
                try:
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                    if isinstance(report, dict):
                        report["owned_temp_cleanup"] = cleanup
                        report.pop("shard_digest", None)
                        report["shard_digest"] = canonical_digest(report)
                        atomic_json(report_path, report)
                except (OSError, ValueError, GateError):
                    # The worker will fail closed if the cleanup receipt cannot
                    # be written or validated; do not mask the test command result.
                    pass


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate")
    validate.add_argument("--manifest", default=str(MANIFEST))
    validate.set_defaults(func=command_validate)
    unit_fixtures = sub.add_parser("validate-unit-fixtures")
    unit_fixtures.add_argument("--manifest", default=str(MANIFEST))
    unit_fixtures.add_argument("--output")
    unit_fixtures.add_argument("--artifact-dir")
    unit_fixtures.add_argument("--cohort", choices=tuple(UNIT_FIXTURE_COHORTS), default="default")
    unit_fixtures.set_defaults(func=command_validate_unit_fixtures)
    lint_changed = sub.add_parser("lint-changed")
    lint_changed.add_argument("--base", required=True)
    lint_changed.set_defaults(func=command_lint_changed)
    plan = sub.add_parser("plan")
    plan.add_argument("--base", required=True)
    plan.add_argument("--paths", nargs="*")
    plan.add_argument("--include-native", action="store_true")
    plan.add_argument("--mandatory-all", action="store_true",
                      help="select every safe L1-L4 suite and current L5 anchors; never includes L7")
    plan.add_argument("--quick-push", action="store_true",
                      help="affected-domain fast lane: run only selected L1 suites plus L0")
    plan.add_argument("--output")
    plan.add_argument("--manifest", default=str(MANIFEST))
    plan.set_defaults(func=command_plan)
    subset = sub.add_parser("subset-plan")
    subset.add_argument("--domain")
    subset.add_argument("--level", choices=["L1", "L2", "L3", "L4"])
    subset.add_argument("--include-native", action="store_true")
    subset.add_argument("--output")
    subset.add_argument("--manifest", default=str(MANIFEST))
    subset.set_defaults(func=command_subset_plan_entry)
    dry = sub.add_parser("dry-run")
    dry.add_argument("--level", choices=sorted(LEVELS), required=True)
    dry.add_argument("--manual", action="store_true")
    dry.add_argument("--manifest", default=str(MANIFEST))
    dry.set_defaults(func=command_dry_run)
    classify_parser = sub.add_parser("classify")
    classify_parser.add_argument("--plan", required=True)
    classify_parser.add_argument("--execution", required=True)
    classify_parser.add_argument("--baseline", required=True)
    classify_parser.add_argument("--manifest", default=str(MANIFEST))
    classify_parser.add_argument("--output")
    classify_parser.set_defaults(func=command_classify)
    promote_parser = sub.add_parser("promotion-check")
    promote_parser.add_argument("--plan", required=True)
    promote_parser.add_argument("--report", dest="reports", action="append", default=[])
    promote_parser.add_argument("--manifest", default=str(MANIFEST))
    promote_parser.add_argument("--output")
    promote_parser.set_defaults(func=command_promote)
    smoke = sub.add_parser("smoke")
    smoke.add_argument("--profile", choices=["isolated", "live-readonly"], required=True)
    smoke.add_argument("--reason")
    smoke.add_argument("--opt-in", action="store_true")
    smoke.add_argument("--api-base-url")
    smoke.add_argument("--db-path")
    smoke.add_argument("--validators-json")
    smoke.add_argument("--failed-units-allowlist-json")
    smoke.add_argument("--complete-native", action="store_true")
    smoke.set_defaults(func=command_smoke)
    run = sub.add_parser("run")
    run.add_argument("--plan", required=True)
    run.add_argument("--manifest", default=str(MANIFEST))
    run.add_argument("--baseline")
    run.add_argument("--output")
    run.add_argument("--manual-full-suite", action="store_true")
    run.add_argument("--manual-subset", action="store_true")
    run.add_argument("--include-native", action="store_true")
    run.add_argument("--defer-hosted", action="store_true",
                     help="defer qualified profiles to a separate hosted executor; report remains ineligible")
    run.add_argument("--shard-group", choices=ROUTINE_SHARD_GROUPS,
                     help="run exactly one manifest-owned routine CI shard; never grants aggregate eligibility")
    run.add_argument("--mihomo-binary")
    run.add_argument("--xray-image")
    run.set_defaults(func=command_run)
    full = sub.add_parser("full-suite-plan")
    full.add_argument("--manual", action="store_true")
    full.add_argument("--manifest", default=str(MANIFEST))
    full.add_argument("--output")
    full.add_argument("--include-native", action="store_true")
    full.set_defaults(func=command_full_suite_plan)
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        return args.func(args)
    except (GateError, OSError, ValueError, KeyError) as exc:
        print(f"gate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

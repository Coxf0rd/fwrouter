from __future__ import annotations

import json
import tempfile
import threading
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest

from fwrouter_api.services.dataplane_nft_constants import REQUIRED_CHAINS
from fwrouter_api.adapters.dataplane import DataplaneOperation, DataplanePlan, NftOwnedTableAdapter
from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
from fwrouter_api.adapters.scripts import ScriptResult
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.services import apply as apply_service
from fwrouter_api.services import apply_orchestrator as orchestrator
from fwrouter_api.services import dataplane_global as dataplane_global_service
from fwrouter_api.services import dataplane_status as dataplane_status_service
from fwrouter_api.services import dnsmasq as dnsmasq_service
from fwrouter_api.services import modules as modules_service
from fwrouter_api.services import native_proof as native_proof_service
from fwrouter_api.services.apply import ApplyMode, run_apply_pipeline
from fwrouter_api.services.dataplane_nft import promote_last_good, render_owned_table_candidate
from fwrouter_api.services.jobs import create_job
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache
from fwrouter_api.services.routing_manifest import build_dataplane_manifest_from_state
from fwrouter_api.services.runtime_convergence import _reset_runtime_convergence_state_for_tests
from fwrouter_api.services.server_layout import SERVER_LAYOUT_CONTRACT_VERSION


FORBIDDEN_SCRIPT_PATTERNS = (
    "flush ruleset",
    "iptables-restore",
    " restart",
)


def _configure_env(monkeypatch, tmp_path: Path) -> None:
    get_default_job_manager().wait_for_idle()
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    clear_live_probe_cache()
    _reset_runtime_convergence_state_for_tests()


def _create_apply_job() -> dict[str, object]:
    return create_job(
        "apply_pipeline_test",
        lock_key="apply-pipeline-test",
        requested_by="pytest",
        input_data={"source": "pytest"},
    )


def _chain_block(candidate: str, chain_name: str) -> str:
    marker = f"    chain {chain_name} {{"
    start = candidate.index(marker)
    end = candidate.index("\n    }", start)
    return candidate[start:end + len("\n    }")]


def _set_block(candidate: str, set_name: str) -> str:
    marker = f"    set {set_name} {{"
    start = candidate.index(marker)
    end = candidate.index("\n    }", start)
    return candidate[start:end + len("\n    }")]


def test_apply_pipeline_persists_running_phase_result(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    observed_results: list[dict[str, object] | None] = []

    monkeypatch.setattr(
        "fwrouter_api.services.apply.build_dataplane_manifest",
        lambda **kwargs: {
            "contract_version": "v1",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "owned_table": "inet fwrouter_v2",
            "required_chains": [],
            "runtime_enforcement": {
                "dataplane_capability": "nft_owned_table",
                "enforcement_level": "owned_table_ready",
                "traffic_enforcement_guaranteed": False,
                "supported_modes": {"direct": True},
                "missing_runtime_requirements": [],
            },
            "routing_global_state": {"desired_mode": "direct", "applied_mode": "direct"},
            "summary": {"subjects_count": 0, "path_counts": {}, "extra_keys": []},
            "scoped_egress": {},
            "extra": {},
            "global_preflight": {"missing": [], "profile": {"profile": "test"}},
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.apply.write_dataplane_manifest",
        lambda **kwargs: {
            "candidate_manifest_path": str(tmp_path / "candidate-manifest.json"),
            "versioned_manifest_path": str(tmp_path / "versioned-manifest.json"),
            "candidate_nft_path": str(tmp_path / "candidate.nft"),
            "snapshot_before_nft_path": str(tmp_path / "snapshot-before.nft"),
            "applied_manifest_path": str(tmp_path / "applied-manifest.json"),
            "current_manifest_path": str(tmp_path / "current-manifest.json"),
        },
    )

    class _FakeCheckResult:
        ok = True
        operation = type("Operation", (), {"value": "check"})()
        message = "check ok"
        error_code = None
        error_message = None
        details = {"stage": "check"}

    class _FakeAdapter:
        def check(self, plan):  # noqa: ANN001
            return _FakeCheckResult()

    monkeypatch.setattr("fwrouter_api.services.apply.DEFAULT_DATAPLANE_ADAPTER", _FakeAdapter())
    monkeypatch.setattr(
        "fwrouter_api.services.apply.update_job_running_result",
        lambda job_id, result=None: observed_results.append(result) or {"job_id": job_id, "result": result},
    )

    job = _create_apply_job()
    result = run_apply_pipeline(job_id=str(job["job_id"]), reason="pytest", mode=ApplyMode.DRY_RUN)
    assert result["ok"] is True
    assert observed_results
    assert observed_results[0]["job_status"] == "running"
    assert observed_results[0]["apply"]["events"][0]["phase"] == "render_candidate"


def test_apply_pipeline_writes_render_failure_artifact(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()

    def _boom(**kwargs):  # noqa: ANN001
        raise RuntimeError("render exploded")

    monkeypatch.setattr("fwrouter_api.services.apply.build_dataplane_manifest", _boom)

    with pytest.raises(RuntimeError, match="render exploded"):
        run_apply_pipeline(job_id=str(job["job_id"]), reason="pytest", mode=ApplyMode.DRY_RUN)

    result_path = get_settings().paths.generated_dir / "dataplane" / "last-result.json"
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["stage"] == "render_candidate"
    assert payload["dataplane"]["error_code"] == "APPLY_RENDER_CANDIDATE_FAILED"


def test_manual_rules_render_exception_fails_job_and_bound_rules_state(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    """A real renderer exception terminalizes its apply job and rules owner before rethrow."""
    from fwrouter_api.jobs.manager import JobManager
    from fwrouter_api.services.native_proof import core_native_proof_path
    from fwrouter_api.services.rules import validate_manual_rules
    from fwrouter_api.services.rules_state_files import get_manual_rules_texts
    from fwrouter_api.services.rules_state_metadata import get_rules_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    paths = get_manual_rules_texts()
    active_path = paths["active_path"]
    active_path.parent.mkdir(parents=True, exist_ok=True)
    active_path.write_text("DIRECT prior.example\n", encoding="utf-8")
    paths["draft_path"].write_text("DIRECT candidate.example\n", encoding="utf-8")
    pin = get_manual_rules_texts()["draft_version"]
    last_good_path = paths["last_good_paths"]["last_good_manual_active_path"]
    last_good_path.parent.mkdir(parents=True, exist_ok=True)
    last_good_path.write_text("DIRECT prior.example\n", encoding="utf-8")
    prior_bytes = active_path.read_bytes()
    last_good_bytes = last_good_path.read_bytes()
    receipt_path = core_native_proof_path()
    receipt_before = receipt_path.read_bytes() if receipt_path.exists() else None

    subject = {
        "subject_id": "docker:render-failure:source",
        "subject_type": "docker",
        "display_name": "Render failure fixture",
        "desired_mode": "direct",
        "applied_mode": "direct",
        "runtime_state": "running",
        "is_active": True,
        "detail": {
            "ip_address": "172.25.0.2",
            "source": {
                "NetworkMode": "bridge",
                "IPv4InventoryComplete": False,
                "IPv4Addresses": ["172.25.0.2", "172.26.0.2"],
                "IPv6InventoryComplete": True,
                "IPv6Addresses": [],
            },
        },
    }
    monkeypatch.setattr(orchestrator, "prepare_manual_rules_candidate", lambda **_kwargs: {
        "manual_validation": validate_manual_rules("DIRECT candidate.example\n"),
        "effective_artifact": {"rules": []},
    })
    monkeypatch.setattr(orchestrator, "get_routing_snapshot", lambda: {
        "desired_mode": "vpn", "applied_mode": "vpn", "selective_default": "direct",
        "server_mode": "fixed", "desired_fixed_server_id": "fixture-server",
        "applied_fixed_server_id": "fixture-server",
    })
    monkeypatch.setattr(orchestrator, "_load_subjects_with_overrides", lambda **_kwargs: [subject])
    monkeypatch.setattr(orchestrator, "_load_user_override_map", lambda: {})
    monkeypatch.setattr(orchestrator, "_load_server_override_map", lambda: {})
    adapter_calls = []
    monkeypatch.setattr(apply_service.DEFAULT_DATAPLANE_ADAPTER, "apply", lambda plan: adapter_calls.append(plan))

    manager = JobManager()
    manager.register_handler(orchestrator.JOB_TYPE_APPLY_MUTATION, orchestrator.execute_apply_mutation)
    job = manager.create(
        orchestrator.JOB_TYPE_APPLY_MUTATION,
        lock_key=orchestrator.LOCK_RULES_APPLY,
        requested_by="pytest:rules-render-failure",
        input_data={"intent": orchestrator.INTENT_APPLY_MANUAL_RULES, "payload": {"draft_version": pin}},
    )
    terminal = manager.run_job(str(job["job_id"]))

    assert terminal["status"] == "failed"
    assert terminal["error_code"] == "JOB_HANDLER_FAILED"
    rules_state = get_rules_state()
    assert rules_state["status"] == "failed"
    assert rules_state["last_apply_job_id"] == job["job_id"]
    assert rules_state["error_code"] == "DOCKER_VPN_POLICY_CONFLICT"
    assert active_path.read_bytes() == prior_bytes
    assert last_good_path.read_bytes() == last_good_bytes
    assert adapter_calls == []
    assert (receipt_path.read_bytes() if receipt_path.exists() else None) == receipt_before


def test_manual_rules_failure_cas_does_not_overwrite_newer_apply(monkeypatch, tmp_path: Path) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.services.rules_state_metadata import (
        get_rules_state, mark_rules_job_failed, mark_rules_job_running,
    )
    from fwrouter_api.services.jobs import create_job

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    older = create_job("apply_mutation", requested_by="pytest")
    newer = create_job("apply_mutation", requested_by="pytest")
    mark_rules_job_running(job_id=older["job_id"], update_type="manual_apply")
    mark_rules_job_running(job_id=newer["job_id"], update_type="manual_apply")
    state = mark_rules_job_failed(
        job_id=older["job_id"], code="OLD_FAILURE", message="stale exception",
        update_type="manual_apply",
    )
    assert state["status"] == "running"
    assert state["last_apply_job_id"] == newer["job_id"]
    assert state["error_code"] is None
    assert get_rules_state()["last_apply_job_id"] == newer["job_id"]


def test_apply_pipeline_accepts_prebuilt_manifest(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dnsmasq_service, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(modules_service, "MANAGED_INSTALL_MARKERS", {})
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()

    prebuilt_manifest = {
        "contract_version": "v1",
        "generated_at": "stale",
        "owned_table": "inet fwrouter_v2",
        "required_chains": [],
        "runtime_enforcement": {
            "dataplane_capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "supported_modes": {"direct": True},
            "missing_runtime_requirements": [],
        },
        "routing_global_state": {"desired_mode": "direct", "applied_mode": "direct"},
        "summary": {"subjects_count": 0, "path_counts": {}, "extra_keys": []},
        "scoped_egress": {},
        "extra": {},
        "global_preflight": {"missing": [], "profile": {"profile": "test"}},
    }
    captured: dict[str, object] = {}

    def _write_manifest(**kwargs):  # noqa: ANN001
        captured["manifest"] = kwargs["manifest"]
        return {
            "candidate_manifest_path": str(tmp_path / "candidate-manifest.json"),
            "versioned_manifest_path": str(tmp_path / "versioned-manifest.json"),
            "candidate_nft_path": str(tmp_path / "candidate.nft"),
            "snapshot_before_nft_path": str(tmp_path / "snapshot-before.nft"),
            "applied_manifest_path": str(tmp_path / "applied-manifest.json"),
            "current_manifest_path": str(tmp_path / "current-manifest.json"),
        }

    monkeypatch.setattr("fwrouter_api.services.apply.write_dataplane_manifest", _write_manifest)

    class _FakeCheckResult:
        ok = True
        operation = type("Operation", (), {"value": "check"})()
        message = "check ok"
        error_code = None
        error_message = None
        details = {"stage": "check"}

    class _FakeAdapter:
        def check(self, plan: DataplanePlan):
            captured["plan_contract_version"] = plan.contract_version
            return _FakeCheckResult()

    monkeypatch.setattr("fwrouter_api.services.apply.DEFAULT_DATAPLANE_ADAPTER", _FakeAdapter())

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="pytest-prebuilt",
        mode=ApplyMode.DRY_RUN,
        prebuilt_manifest=prebuilt_manifest,
    )

    assert result["ok"] is True
    manifest = captured["manifest"]
    assert manifest["reason"] == "pytest-prebuilt"
    assert manifest["input"] == {}
    assert manifest["generated_at"] != "stale"
    assert manifest["contract_version"] == result["manifest"]["contract_version"] == "v1"
    assert captured["plan_contract_version"] == SERVER_LAYOUT_CONTRACT_VERSION


class _ReadyMihomoAdapter:
    def __init__(self, *, vpn_policy_installed: bool = True) -> None:
        self._vpn_policy_installed = vpn_policy_installed

    def health(self) -> MihomoHealth:
        return MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            message="mihomo ready",
            details={
                "adapter": "fake",
                "vpn_udp_policy": {"policy_installed": self._vpn_policy_installed},
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {
                            "ready": True,
                            "isolated_from_explicit_proxy": True,
                            "redir_port": 5202,
                            "tproxy_port": 5203,
                            "transparent_tcp_listener_present": True,
                            "transparent_udp_listener_present": True,
                            "transparent_tcp_ready": True,
                            "transparent_udp_ready": True,
                        },
                        "domain_selective": {
                            "ready": True,
                            "uses_transparent_contour": True,
                            "explicit_proxy_preserved": True,
                        },
                    },
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 5,
                    "vpn_global_has_vpn_auto": True,
                    "vpn_global_now": "vpn-auto",
                    "vpn_auto_now": "some-server",
                },
                "transparent_runtime": {
                    "transparent_tcp_session_materialized": True,
                    "transparent_udp_session_materialized": True,
                },
            },
        )


class _FakeRunner:
    def __init__(self, responses: dict[str, list[ScriptResult]]) -> None:
        self.responses = {script_id: list(items) for script_id, items in responses.items()}
        self.calls: list[tuple[str, list[str]]] = []

    def run(self, script_id: str, *, extra_args: list[str] | None = None, timeout_seconds: int | None = None):  # noqa: ANN001
        del timeout_seconds
        args = list(extra_args or [])
        self.calls.append((script_id, args))
        queue = self.responses.get(script_id, [])
        if not queue:
            raise AssertionError(f"Unexpected script call: {script_id} {args}")
        return queue.pop(0)


def _script_result(
    script_id: str,
    *,
    returncode: int = 0,
    stdout_payload: dict[str, object] | None = None,
    stderr: str = "",
) -> ScriptResult:
    return ScriptResult(
        script_id=script_id,
        argv=(script_id,),
        returncode=returncode,
        stdout=json.dumps(stdout_payload or {}, ensure_ascii=False),
        stderr=stderr,
    )


def _success_check_result(*, table_exists: bool = False) -> ScriptResult:
    return _script_result(
        "dataplane_check",
        stdout_payload={
            "ok": True,
            "operation": "check",
            "stage": "check",
            "adapter": "nft-owned-table",
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "owned_table": "inet fwrouter_v2",
            "table_exists": table_exists,
            "required_chains": {
                "prerouting": table_exists,
                "input": table_exists,
                "output": table_exists,
                "forward": table_exists,
                "postrouting": table_exists,
                "fwrouter_classify": table_exists,
                "fwrouter_direct": table_exists,
                "fwrouter_vpn": table_exists,
                "fwrouter_vpn_full": table_exists,
            },
            "message": "check ok",
        },
    )


def _success_apply_result(previous_state: str = "missing") -> ScriptResult:
    return _script_result(
        "dataplane_apply",
        stdout_payload={
            "ok": True,
            "operation": "apply",
            "stage": "verify",
            "adapter": "nft-owned-table",
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "owned_table": "inet fwrouter_v2",
            "previous_table_state": previous_state,
            "table_exists": True,
            "required_chains": {
                "prerouting": True,
                "input": True,
                "output": True,
                "forward": True,
                "postrouting": True,
                "fwrouter_classify": True,
                "fwrouter_direct": True,
                "fwrouter_vpn": True,
                "fwrouter_vpn_full": True,
            },
            "message": "apply ok",
        },
    )


def _success_vpn_apply_result(previous_state: str = "missing") -> ScriptResult:
    return _script_result(
        "dataplane_apply",
        stdout_payload={
            "ok": True,
            "operation": "apply",
            "stage": "verify",
            "adapter": "nft-owned-table",
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "owned_table": "inet fwrouter_v2",
            "routing_mode": "vpn",
            "previous_table_state": previous_state,
            "table_exists": True,
            "required_chains": {
                "prerouting": True,
                "input": True,
                "output": True,
                "forward": True,
                "postrouting": True,
                "fwrouter_classify": True,
                "fwrouter_direct": True,
                "fwrouter_vpn": True,
                "fwrouter_vpn_full": True,
            },
            "vpn_contract_ready": True,
            "vpn_external_path_verified": True,
            "vpn_tproxy_port": 5203,
            "transparent_path": {
                "vpn_mark_packets": 12,
                "vpn_mark_tcp_packets": 12,
                "vpn_mark_udp_packets": 0,
                "redirect_handoff_tcp_packets": 12,
                "tproxy_handoff_udp_packets": 0,
                "tproxy_handoff_packets": 12,
                "transparent_flow_observed": True,
                "transparent_tcp_flow_observed": True,
                "transparent_udp_flow_observed": False,
            },
            "message": "vpn apply ok",
        },
    )


def _unverified_vpn_apply_result(previous_state: str = "missing", *, tproxy_port: int = 5202) -> ScriptResult:
    return _script_result(
        "dataplane_apply",
        stdout_payload={
            "ok": True,
            "operation": "apply",
            "stage": "verify",
            "adapter": "nft-owned-table",
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "owned_table": "inet fwrouter_v2",
            "routing_mode": "vpn",
            "previous_table_state": previous_state,
            "table_exists": True,
            "required_chains": {
                "prerouting": True,
                "input": True,
                "output": True,
                "forward": True,
                "postrouting": True,
                "fwrouter_classify": True,
                "fwrouter_direct": True,
                "fwrouter_vpn": True,
                "fwrouter_vpn_full": True,
            },
            "vpn_contract_ready": True,
            "vpn_external_path_verified": False,
            "vpn_tproxy_port": tproxy_port,
            "message": "vpn apply unverified",
        },
    )


def _failed_apply_result(stage: str = "apply") -> ScriptResult:
    return _script_result(
        "dataplane_apply",
        returncode=1,
        stdout_payload={
            "ok": False,
            "operation": "apply",
            "stage": stage,
            "adapter": "nft-owned-table",
            "error_code": "NFT_APPLY_FAILED",
            "error_message": "forced apply failure",
            "message": "forced apply failure",
        },
        stderr="forced apply failure",
    )


def _success_rollback_result(previous_state: str = "present") -> ScriptResult:
    return _script_result(
        "dataplane_rollback",
        stdout_payload={
            "ok": True,
            "operation": "rollback",
            "stage": "rollback",
            "adapter": "nft-owned-table",
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "owned_table": "inet fwrouter_v2",
            "previous_table_state": previous_state,
            "message": "rollback ok",
        },
    )


def _failed_rollback_result() -> ScriptResult:
    return _script_result(
        "dataplane_rollback",
        returncode=1,
        stdout_payload={
            "ok": False,
            "operation": "rollback",
            "stage": "rollback",
            "adapter": "nft-owned-table",
            "error_code": "NFT_ROLLBACK_RESTORE_FAILED",
            "error_message": "forced rollback failure",
            "message": "forced rollback failure",
        },
        stderr="forced rollback failure",
    )


def _enable_vpn_module() -> None:
    with db_session() as connection:
        result = connection.execute(
            "UPDATE modules SET desired_state = 'enabled' WHERE module_name = 'vpn'"
        )
        assert result.rowcount == 1, "initialize_database must seed exactly one VPN module row"


def _configure_optional_vpn_for_apply() -> None:
    from fwrouter_api.adapters.managed_components import MIHOMO_AVAILABLE

    if MIHOMO_AVAILABLE:
        _enable_vpn_module()
    else:
        with db_session() as connection:
            assert connection.execute("SELECT 1 FROM modules WHERE module_name='vpn'").fetchone() is None


def _live_mode_probe(mode: str, *, selective_default: str | None = None) -> dict[str, object]:
    return {
        "ok": True,
        "table_exists": True,
        "mode": mode,
        "selective_default": selective_default,
        "error_code": None,
        "error_message": None,
        "raw_chain": f"mock live mode: {mode}",
    }


def _candidate_nft_diagnostic(result: dict[str, object]) -> tuple[str, dict[str, object]]:
    """Return a bounded, fixed-field receipt for candidate route failures."""
    manifest_paths = result.get("manifest")
    manifest_paths = manifest_paths if isinstance(manifest_paths, dict) else {}
    paths = manifest_paths.get("paths")
    paths = paths if isinstance(paths, dict) else {}
    candidate_text = Path(str(paths["candidate_nft_path"])).read_text(encoding="utf-8")
    candidate_manifest = json.loads(
        Path(str(paths["candidate_manifest_path"])).read_text(encoding="utf-8")
    )
    candidate_preflight = candidate_manifest.get("global_preflight")
    candidate_preflight = candidate_preflight if isinstance(candidate_preflight, dict) else {}
    selective_rules = candidate_preflight.get("selective_rules")
    selective_rules = selective_rules if isinstance(selective_rules, dict) else {}
    health = candidate_preflight.get("mihomo")
    health = health if isinstance(health, dict) else {}
    health_details = health.get("details")
    health_details = health_details if isinstance(health_details, dict) else {}
    health_config = health_details.get("config")
    health_config = health_config if isinstance(health_config, dict) else {}
    health_contours = health_config.get("fwrouter_contours")
    health_contours = health_contours if isinstance(health_contours, dict) else {}
    transparent = health_contours.get("transparent_vpn")
    transparent = transparent if isinstance(transparent, dict) else {}
    explicit_proxy = health_contours.get("explicit_proxy")
    explicit_proxy = explicit_proxy if isinstance(explicit_proxy, dict) else {}
    domain_selective = health_contours.get("domain_selective")
    domain_selective = domain_selective if isinstance(domain_selective, dict) else {}
    vpn_udp_policy = health_details.get("vpn_udp_policy")
    vpn_udp_policy = vpn_udp_policy if isinstance(vpn_udp_policy, dict) else {}
    vpn_contour = candidate_preflight.get("vpn_contour")
    vpn_contour = vpn_contour if isinstance(vpn_contour, dict) else {}
    selectors = health_details.get("selectors")
    selectors = selectors if isinstance(selectors, dict) else {}
    profile = candidate_manifest.get("dataplane_profile")
    profile = profile if isinstance(profile, dict) else {}
    profile_mihomo = profile.get("mihomo")
    profile_mihomo = profile_mihomo if isinstance(profile_mihomo, dict) else {}
    profile_contours = profile_mihomo.get("contours")
    profile_contours = profile_contours if isinstance(profile_contours, dict) else {}
    summary = candidate_manifest.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    diagnostic: dict[str, object] = {
        "summary": {
            key: summary.get(key)
            for key in ("global_mode", "selective_default", "requires_vpn_policy_routing")
        },
        "preflight": {
            key: candidate_preflight.get(key)
            for key in (
                "selective_vpn_ready",
                "selective_vpn_policy_ready",
                "selective_degraded",
                "selective_degraded_missing",
                "vpn_policy_installed",
                "vpn_prepare_missing",
                "vpn_egress_ready",
                "vpn_egress_target_present",
                "vpn_external_path_verified",
            )
        },
        "selective_rules": {
            key: selective_rules.get(key)
            for key in ("path_kind", "requires_vpn_runtime", "domain_rules_count", "vpn_rules_count")
        },
        "selective_missing": candidate_preflight.get("missing_by_mode", {}).get("selective")
        if isinstance(candidate_preflight.get("missing_by_mode"), dict)
        else None,
        "vpn_contour": {
            "adapter": vpn_contour.get("adapter"),
            "tproxy_port": vpn_contour.get("tproxy_port"),
            "redir_port": vpn_contour.get("redir_port"),
            "contract_present": bool(vpn_contour),
        },
        "mihomo": {
            "adapter": health_details.get("adapter"),
            "runtime_state": health.get("runtime_state"),
            "redir_port": health_config.get("redir_port"),
            "tproxy_port": health_config.get("tproxy_port"),
            "tun_enabled": health_config.get("tun_enabled"),
            "policy_installed": vpn_udp_policy.get("policy_installed"),
            "explicit_proxy_preserved": explicit_proxy.get("preserved"),
            "domain_selective_ready": domain_selective.get("ready"),
            "domain_uses_transparent": domain_selective.get("uses_transparent_contour"),
            "domain_explicit_proxy_preserved": domain_selective.get("explicit_proxy_preserved"),
            "transparent_isolated": transparent.get("isolated_from_explicit_proxy"),
            "transparent_ready": transparent.get("ready"),
            "transparent_tcp_ready": transparent.get("transparent_tcp_ready"),
            "transparent_udp_ready": transparent.get("transparent_udp_ready"),
            "profile_selective_path_kind": profile_contours.get("selective_path_kind"),
            "vpn_global_exists": selectors.get("vpn_global_exists"),
            "vpn_global_has_vpn_auto": selectors.get("vpn_global_has_vpn_auto"),
            "vpn_global_now_is_auto": selectors.get("vpn_global_now") == "vpn-auto",
            "vpn_auto_target_present": bool(selectors.get("vpn_auto_now")),
        },
    }
    diagnostic["classify_lines"] = [
        line.strip()
        for line in candidate_text.splitlines()
        if line.strip().startswith(("ip daddr @vpn_ipv4 ", "ip daddr @direct_ipv4 "))
        or 'comment "selective default direct"' in line
        or 'comment "selective degraded default direct"' in line
    ][:8]
    diagnostic["vpn_mark_lines"] = [
        line.strip()
        for line in candidate_text.splitlines()
        if 'comment "fwrouter vpn mark tcp:' in line
        or 'comment "fwrouter vpn mark udp:' in line
        or 'comment "vpn path placeholder' in line
    ][:4]
    return candidate_text, diagnostic


def _unit_ready_dnsmasq_selective_status() -> dict[str, object]:
    """Complete test-owned readback for the domain-selective readiness contract."""
    interface = "pytest-lan0"
    address = "192.168.0.1"
    return {
        "ok": True,
        "router_dns_ipv4": [address],
        "router_dns_interfaces": [interface],
        "rules_conf_path": "pytest-owned/rules.conf",
        "rules_conf_exists": True,
        "dhcp_dns_conf_path": "pytest-owned/dhcp-dns.conf",
        "dhcp_dns_conf_exists": True,
        "ipv6_lan_conf_path": "pytest-owned/ipv6-lan.conf",
        "ipv6_lan_conf_exists": True,
        "local_hosts_conf_path": "pytest-owned/local-hosts.conf",
        "local_hosts_conf_exists": True,
        "forced_dns_configured": True,
        "ipv6_filter_configured": True,
        "dns_capture_status": {
            "ok": True,
            "interfaces": [interface],
            "bindings": [{"ifname": interface, "address": address}],
            "rules_present": [
                {"ifname": interface, "address": address, "udp": True, "tcp": True}
            ],
            "missing": [],
        },
        "nftset_probe_status": {
            "ok": True,
            "status": "ok",
            "restart_recommended": False,
            "probe_count": 2,
            "probes": [
                {"action": "DIRECT", "domain": "example.org", "ok": True},
                {"action": "VPN", "domain": "example.com", "ok": True},
            ],
            "missing": [],
        },
        "missing": [],
    }


def test_enable_vpn_module_persists_desired_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    with db_session() as connection:
        row = connection.execute(
            "SELECT module_name, desired_state FROM modules WHERE module_name = 'vpn'"
        ).fetchone()
    assert row is not None
    assert row["module_name"] == "vpn"
    assert row["desired_state"] == "enabled"


def test_dataplane_scripts_are_safe_owned_table_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monorepo_root = Path(__file__).resolve().parents[2]
    script_root = monorepo_root / "host/libexec/fwrouter"
    scripts = [
        script_root / "dataplane-check.sh",
        script_root / "dataplane-apply.sh",
        script_root / "dataplane-rollback.sh",
    ]
    common_script = script_root / "dataplane-common.sh"

    for script_path in scripts:
        content = script_path.read_text(encoding="utf-8")
        assert "fwrouter_v2" in content
        for forbidden in FORBIDDEN_SCRIPT_PATTERNS:
            assert forbidden not in content

    apply_content = scripts[1].read_text(encoding="utf-8")
    rollback_content = scripts[2].read_text(encoding="utf-8")
    check_content = scripts[0].read_text(encoding="utf-8")
    common_content = common_script.read_text(encoding="utf-8")

    assert 'printf \'delete table inet fwrouter_v2\\n\' > "$CHECK_INPUT"' in check_content
    assert 'nft -c -f "$CHECK_INPUT"' in check_content
    assert '"$SNAPSHOT_HELPER" capture' in apply_content
    assert '"$SNAPSHOT_HELPER" apply-candidate' in apply_content
    assert '"$SNAPSHOT_HELPER" rollback' in rollback_content
    assert "nft delete table inet fwrouter_v2" not in apply_content + rollback_content
    assert "fwrouter_classify" in check_content
    assert "fwrouter_classify" in apply_content
    assert "fwrouter redirect handoff tcp:" in check_content
    assert "fwrouter tproxy handoff udp:" in check_content
    assert ". /usr/local/libexec/fwrouter/dataplane-common.sh" in check_content
    assert ". /usr/local/libexec/fwrouter/dataplane-common.sh" in apply_content
    assert "fwmark 0x0*" in common_content
    assert "summary.requires_vpn_policy_routing" in common_content
    assert 'resolve_vpn_policy_required "$CANDIDATE_PATH"' in apply_content
    assert 'resolve_vpn_policy_required "$CANDIDATE_PATH"' in check_content
    assert 'resolve_vpn_policy_required "$SNAPSHOT_PATH"' not in rollback_content


def test_apply_pipeline_writes_candidate_artifacts(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner({"dataplane_check": [_success_check_result()]})
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="test",
        mode=ApplyMode.DRY_RUN,
        input_data={"source": "pytest"},
    )

    assert result["ok"] is True
    assert result["stage"] == "check"
    assert result["dataplane_capability"] == "nft_owned_table"
    assert result["enforcement_level"] == "owned_table_ready"
    assert result["traffic_enforcement_guaranteed"] is False
    assert result["supported_modes"]["direct"] is True
    assert isinstance(result["supported_modes"]["selective"], bool)
    assert isinstance(result["supported_modes"]["vpn"], bool)
    manifest_paths = result["manifest"]["paths"]
    assert Path(manifest_paths["candidate_nft_path"]).exists()
    assert Path(manifest_paths["candidate_manifest_path"]).exists()
    assert Path(manifest_paths["job_candidate_nft_path"]).exists()
    assert Path(manifest_paths["job_candidate_manifest_path"]).exists()
    assert Path(manifest_paths["job_check_stdout_path"]).exists()
    assert result["manifest"]["owned_table"] == "inet fwrouter_v2"
    assert result["manifest"]["required_chains"] == [
        "prerouting",
        "input",
        "output",
        "forward",
        "postrouting",
        "fwrouter_classify",
        "fwrouter_direct",
        "fwrouter_vpn",
        "fwrouter_vpn_full",
    ]

    candidate_manifest = json.loads(Path(manifest_paths["candidate_manifest_path"]).read_text(encoding="utf-8"))
    assert candidate_manifest["plan_id"] == result["apply_id"]
    assert candidate_manifest["runtime_enforcement"]["dataplane_capability"] == "nft_owned_table"
    assert candidate_manifest["runtime_enforcement"]["enforcement_level"] == "owned_table_ready"
    assert candidate_manifest["runtime_enforcement"]["traffic_enforcement_guaranteed"] is False
    assert candidate_manifest["owned_table"] == "inet fwrouter_v2"
    assert candidate_manifest["generated_at"]

    candidate_nft = Path(manifest_paths["candidate_nft_path"]).read_text(encoding="utf-8")
    assert "table inet fwrouter_v2" in candidate_nft
    assert "set protected_ipv4" in candidate_nft
    assert "set secure_dns_bypass_ipv4" in candidate_nft
    assert "chain fwrouter_classify" in candidate_nft
    assert "chain fwrouter_direct" in candidate_nft
    assert "chain fwrouter_vpn" in candidate_nft

    with db_session() as connection:
        apply_row = connection.execute(
            "SELECT job_id, status FROM apply_versions WHERE apply_id = ?",
            (result["apply_id"],),
        ).fetchone()

    assert apply_row is not None
    assert apply_row["job_id"] == job["job_id"]
    assert apply_row["status"] == "generated"
    assert fake_runner.calls == [
        ("dataplane_check", [manifest_paths["candidate_nft_path"], manifest_paths["candidate_manifest_path"]])
    ]


def _seed_matching_applied_table(monkeypatch):
    """Model the existing table outside the chain owned by a hot swap."""
    write_manifest = apply_service.write_dataplane_manifest

    def write_with_baseline(*args, **kwargs):
        paths = write_manifest(*args, **kwargs)
        candidate = Path(paths["candidate_nft_path"]).read_text()
        header = "\n    chain fwrouter_classify {\n"
        before, _, rest = candidate.partition(header)
        _, end, after = rest.partition("\n    }\n")
        assert end
        Path(paths["applied_nft_path"]).write_text(before + header + "        return" + end + after)
        return paths

    monkeypatch.setattr(apply_service, "write_dataplane_manifest", write_with_baseline)


def _capture_classify_hot_swap(monkeypatch, tmp_path):
    _seed_matching_applied_table(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    observed_nft_payloads: list[str] = []

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(argv, *, check=False, capture_output=True, text=True, timeout=None):  # noqa: ANN001
        if argv[:4] == ["ip", "-json", "address", "show"]:
            completed = _Completed()
            completed.stdout = "[]"
            return completed
        if argv == ["nft", "list", "chain", "inet", "fwrouter_v2", "fwrouter_classify"]:
            completed = _Completed()
            completed.stdout = observed_nft_payloads[-1] if observed_nft_payloads else ""
            return completed
        assert argv[:2] == ["nft", "-f"]
        observed_nft_payloads.append(Path(argv[2]).read_text(encoding="utf-8"))
        assert check is False
        assert capture_output is True
        assert text is True
        return _Completed()

    monkeypatch.setattr(apply_service.subprocess, "run", _fake_run)
    return observed_nft_payloads


def test_apply_pipeline_hot_swaps_global_mode_classify_chain(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _configure_optional_vpn_for_apply()
    job = _create_apply_job()
    check_payload = json.loads(_success_check_result(table_exists=True).stdout)
    check_payload["vpn_contract_ready"] = True
    check_payload["vpn_external_path_verified"] = True
    fake_runner = _FakeRunner(
        {"dataplane_check": [_script_result("dataplane_check", stdout_payload=check_payload)]}
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: {
            "ok": True,
            "mode": "selective",
            "selective_default": "direct",
            "error_code": None,
            "error_message": None,
        },
    )
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda: (_ for _ in ()).throw(AssertionError("dnsmasq reconcile must be skipped for classify hot-swap")),
    )
    observed_nft_payloads = _capture_classify_hot_swap(monkeypatch, tmp_path)

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="set_global_mode",
        mode=ApplyMode.APPLY,
        input_data={"intent": "set_global_mode", "mode": "selective"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
                "server_mode": "auto",
                "desired_fixed_server_id": None,
                "applied_fixed_server_id": None,
                "active_auto_server_id": None,
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [
                        {"action": "DIRECT", "kind": "domain", "value": "example.org"},
                        {"action": "VPN", "kind": "domain", "value": "example.com"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is True
    assert result["dataplane"]["details"]["hot_swap"] is True
    assert result["dataplane"]["details"]["hot_swap_scope"] == "fwrouter_classify"
    assert observed_nft_payloads
    assert "flush chain inet fwrouter_v2 fwrouter_classify" in observed_nft_payloads[0]
    assert 'comment "selective direct IPv4"' in observed_nft_payloads[0]
    assert fake_runner.calls == [
        ("dataplane_check", [
            result["manifest"]["paths"]["candidate_nft_path"],
            result["manifest"]["paths"]["candidate_manifest_path"],
        ])
    ]


def test_apply_pipeline_requires_existing_job_for_fk(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with pytest.raises(ValueError, match="existing jobs row"):
        run_apply_pipeline(
            job_id="missing-job",
            reason="fk-check",
            mode=ApplyMode.DRY_RUN,
            input_data={"source": "pytest"},
        )

    with db_session() as connection:
        count = connection.execute("SELECT COUNT(*) FROM apply_versions").fetchone()[0]

    assert count == 0


def test_render_owned_table_candidate_classifies_mesh_exit_node_payload(
    mesh_ingress,
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "rules": [],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert 'iifname "mesh0" accept comment "immunity: mesh ingress"' not in candidate
    assert 'oifname "mesh0" accept comment "immunity: mesh egress"' in candidate


def test_render_owned_table_candidate_uses_auto_merge_for_interval_sets(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "rules": [
                    {"action": "VPN", "kind": "cidr", "value": "157.240.205.174/32"},
                    {"action": "VPN", "kind": "cidr", "value": "157.240.205.0/24"},
                    {"action": "DIRECT", "kind": "cidr", "value": "188.40.167.82/32"},
                    {"action": "DIRECT", "kind": "cidr", "value": "188.40.167.0/24"},
                ],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert "set vpn_ipv4 {" in candidate
    assert "set direct_ipv4 {" in candidate
    assert "set dns_vpn_ipv4 {" in candidate
    assert "set dns_direct_ipv4 {" in candidate
    dns_direct_block = _set_block(candidate, "dns_direct_ipv4")
    dns_vpn_block = _set_block(candidate, "dns_vpn_ipv4")
    assert "flags timeout;" in dns_direct_block
    assert "flags timeout;" in dns_vpn_block
    assert "auto-merge;" not in dns_direct_block
    assert "auto-merge;" not in dns_vpn_block
    assert "timeout 3600s;" in candidate
    assert 'ip daddr @dns_vpn_ipv4 goto fwrouter_vpn comment "selective dns vpn IPv4"' in candidate
    assert 'ip daddr @dns_direct_ipv4 goto fwrouter_direct comment "selective dns direct IPv4"' in candidate
    assert candidate.count("auto-merge;") >= 2


def test_render_owned_table_candidate_includes_cloudflare_secure_dns_bypass_endpoints(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "rules": [],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert "172.64.41.3" in candidate
    assert "172.64.41.4" in candidate
    assert "162.159.61.3" in candidate
    assert "162.159.61.4" in candidate


def test_render_owned_table_candidate_ignores_rules_effective_summary(
    monkeypatch,
    isolated_host_observations,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_nft.read_effective_rules_artifact",
        lambda: {
            "selective_default": "direct",
            "rules": [
                {"action": "VPN", "kind": "cidr", "value": "203.0.113.0/24"},
            ],
        },
    )
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective_summary": {
                "selective_default": "direct",
                "effective_counts": {"cidr": 1},
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert "203.0.113.0/24" in candidate


def test_render_owned_table_candidate_is_pure_without_runtime_discovery(monkeypatch) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "selective_default": "direct",
                "rules": [],
                "direct_ipv4": ["198.51.100.7"],
                "direct_ipv6": [],
                "vpn_ipv4": ["203.0.113.8"],
                "vpn_ipv6": [],
                "protected_ipv4": ["10.0.0.0/8"],
                "protected_ipv6": ["fc00::/7"],
            },
            "infrastructure_ipv4": ["172.18.0.0/16"],
            "secure_dns_bypass_ipv4": ["1.1.1.1"],
        },
    }

    def _unexpected(*args, **kwargs):  # noqa: ANN001
        raise AssertionError("render_owned_table_candidate must not perform runtime discovery")

    monkeypatch.setattr("socket.getaddrinfo", _unexpected)
    monkeypatch.setattr("subprocess.run", _unexpected)

    candidate = render_owned_table_candidate(manifest)

    assert "172.18.0.0/16" in candidate
    assert "1.1.1.1" in candidate


def test_render_owned_table_candidate_allows_lan_dns_capture_before_scoped_vpn() -> None:
    manifest = {
        "summary": {
            "global_mode": "direct",
            "selective_default": "direct",
            "requires_vpn_policy_routing": True,
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "dnsmasq_selective_status": {
                "router_dns_interfaces": ["enp2s0"],
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [
            {
                "subject_id": "lan:pixel",
                "subject_type": "lan",
                "display_name": "Pixel",
                "desired_mode": "vpn",
                "applied_mode": "vpn",
                "runtime_state": "active",
                "is_active": True,
                "dataplane_path": "vpn",
                "selected_server_id": "vpn-global",
                "selected_server_source": "vpn_auto",
                "scoped_runtime": {
                    "matcher": {
                        "family": "ipv4",
                        "nft_expr": "ip saddr",
                        "value": "192.168.0.71",
                    }
                },
            }
        ],
        "extra": {
            "rules_effective": {
                "selective_default": "direct",
                "rules": [],
                "direct_ipv4": [],
                "direct_ipv6": [],
                "vpn_ipv4": [],
                "vpn_ipv6": [],
                "protected_ipv4": ["192.168.0.0/16"],
                "protected_ipv6": ["fc00::/7"],
            },
        },
    }

    candidate = render_owned_table_candidate(manifest)

    dns_capture = 'iifname "enp2s0" meta l4proto { tcp, udp } th dport 53 accept comment "allow LAN DNS capture before VPN classify enp2s0"'
    vpn_override = 'ip saddr 192.168.0.71 goto fwrouter_vpn_full comment "scoped vpn override: lan:pixel"'
    assert dns_capture in candidate
    assert vpn_override in candidate
    assert candidate.index(dns_capture) < candidate.index(vpn_override)


def test_render_owned_table_candidate_uses_port_only_tproxy_target(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
            "requires_vpn_policy_routing": True,
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "selective_default": "direct",
                "rules": [],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert "redirect to :5202" in candidate
    assert "tproxy to :5203" in candidate


def test_render_owned_table_candidate_uses_split_redir_and_udp_tproxy_contract(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
            "requires_vpn_policy_routing": True,
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {
            "rules_effective": {
                "selective_default": "direct",
                "rules": [],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert "redirect to :5202" in candidate
    assert "tproxy to :5203" in candidate


def test_render_owned_table_candidate_fail_closes_selective_vpn_default_until_policy_ready(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "vpn",
            "requires_vpn_policy_routing": True,
        },
        "global_preflight": {
            "vpn_policy_required": True,
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_rules": {"requires_vpn_runtime": True},
            "selective_vpn_ready": False,
            "selective_vpn_policy_ready": False,
            "selective_degraded": True,
            "profile": {"mihomo": {"contours": {"selective_path_kind": "ip_only"}}},
        },
        "subjects": [{
            "subject_id": "lan:policy-ready-check",
            "subject_type": "lan",
            "is_active": True,
            "dataplane_path": "selective",
            "scoped_runtime": {"matcher": {
                "nft_expr": "ip saddr", "value": "192.0.2.71", "family": "ipv4",
            }},
        }],
        "extra": {"rules_effective": {
            "selective_default": "vpn",
            "rules": [
                {"action": "DIRECT", "kind": "cidr", "value": "192.0.2.0/24"},
                {"action": "VPN", "kind": "cidr", "value": "198.51.100.0/24"},
            ],
        }},
    }

    blocked = render_owned_table_candidate(manifest)
    blocked_classify = _chain_block(blocked, "fwrouter_classify")
    assert 'ip daddr @direct_ipv4 goto fwrouter_direct comment "selective direct IPv4"' in blocked_classify
    assert 'ip daddr @vpn_ipv4 drop comment "selective degraded block VPN IPv4"' in blocked_classify
    assert 'drop comment "selective default vpn"' in blocked_classify
    assert 'selective degraded default vpn blocked' in blocked_classify
    assert 'scoped selective degraded default vpn blocked: lan:policy-ready-check' in blocked_classify
    assert 'goto fwrouter_direct comment "selective degraded default direct"' not in blocked_classify

    prepared = {
        **manifest,
        "global_preflight": {
            **manifest["global_preflight"],
            "selective_vpn_policy_ready": True,
        },
    }
    prepared_text = render_owned_table_candidate(prepared)
    prepared_classify = _chain_block(prepared_text, "fwrouter_classify")
    assert 'ip daddr @vpn_ipv4 goto fwrouter_vpn comment "selective vpn IPv4"' in prepared_classify
    assert 'goto fwrouter_vpn_full comment "selective default vpn"' in prepared_classify
    assert 'ip saddr 192.0.2.71 goto fwrouter_vpn comment "scoped selective default vpn: lan:policy-ready-check"' in prepared_classify

    direct_default = {
        **manifest,
        "summary": {**manifest["summary"], "selective_default": "direct"},
        "global_preflight": {
            **manifest["global_preflight"],
            "selective_vpn_policy_ready": False,
        },
        "extra": {"rules_effective": {
            **manifest["extra"]["rules_effective"],
            "selective_default": "direct",
        }},
    }
    direct_text = render_owned_table_candidate(direct_default)
    direct_classify = _chain_block(direct_text, "fwrouter_classify")
    assert 'ip daddr @direct_ipv4 goto fwrouter_direct comment "selective direct IPv4"' in direct_classify
    assert 'ip daddr @vpn_ipv4 drop comment "selective degraded block VPN IPv4"' in direct_classify
    assert 'goto fwrouter_direct comment "selective degraded default direct"' in direct_classify
    assert 'ip saddr 192.0.2.71 ip daddr @direct_ipv4 goto fwrouter_direct comment "scoped selective direct IPv4: lan:policy-ready-check"' in direct_classify
    assert 'ip saddr 192.0.2.71 goto fwrouter_direct comment "scoped selective degraded default direct: lan:policy-ready-check"' in direct_classify


def test_render_owned_table_candidate_keeps_decision_logic_in_classify_chain(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [
            {
                "subject_id": "sub-1",
                "subject_type": "docker",
                "display_name": "docker-1",
                "is_active": True,
                "dataplane_path": "selective",
                "scoped_runtime": {
                    "matcher": {
                        "nft_expr": "ip saddr",
                        "value": "10.10.10.10",
                        "family": "ipv4",
                    }
                },
            }
        ],
        "extra": {
            "rules_effective": {
                "rules": [
                    {"action": "DIRECT", "kind": "cidr", "value": "198.51.100.0/24"},
                    {"action": "VPN", "kind": "cidr", "value": "203.0.113.0/24"},
                ],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)
    classify_chain = _chain_block(candidate, "fwrouter_classify")

    assert 'scoped selective direct IPv4: sub-1' in classify_chain
    assert 'scoped selective vpn IPv4: sub-1' in classify_chain
    assert 'selective default direct' in classify_chain
    assert 'meta mark set 0x00000100' not in classify_chain
    assert 'tproxy to :5202' not in classify_chain


def test_render_owned_table_candidate_marks_vpn_policy_required_for_scoped_selective_in_direct_mode(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "direct",
            "selective_default": "direct",
            "requires_vpn_policy_routing": True,
        },
        "global_preflight": {
            "vpn_policy_required": True,
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_vpn_policy_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": True,
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [
            {
                "subject_id": "lan-71",
                "subject_type": "lan",
                "display_name": "Pixel",
                "is_active": True,
                "dataplane_path": "selective",
                "scoped_runtime": {
                    "matcher": {
                        "nft_expr": "ip saddr",
                        "value": "192.168.0.71",
                        "family": "ipv4",
                    }
                },
            }
        ],
        "extra": {
            "rules_effective": {
                "rules": [
                    {"action": "VPN", "kind": "cidr", "value": "157.240.205.0/24"},
                ],
            }
        },
    }

    candidate = render_owned_table_candidate(manifest)

    assert 'scoped selective vpn IPv4: lan-71' in candidate
    assert 'fwrouter vpn policy contract required v1' in candidate


def test_render_owned_table_candidate_blocks_disabled_host_network_docker_listener(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {"global_mode": "direct", "selective_default": "direct"},
        "global_preflight": {
            "vpn_contour": {},
            "selective_vpn_ready": False,
            "selective_degraded": False,
            "profile": {"mihomo": {"contours": {}}},
        },
        "subjects": [
            {
                "subject_id": "docker:compose:automation-hub",
                "subject_type": "docker",
                "display_name": "automation-hub",
                "desired_mode": "disabled",
                "effective_mode": "disabled",
                "is_active": True,
                "dataplane_path": "blocked",
                "network_listeners": [
                    {"proto": "tcp", "address": "0.0.0.0", "port": 8123, "source": "listener"}
                ],
                "scoped_runtime": {"matcher": None},
            }
        ],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    input_chain = _chain_block(candidate, "input")

    assert 'iifname "lo" meta l4proto tcp tcp dport 8123 accept' in input_chain
    assert 'iifname != "lo" meta l4proto tcp tcp dport 8123 reject comment "disabled service listener: docker:compose:automation-hub"' in input_chain


def test_render_owned_table_candidate_blocks_disabled_bridge_docker_in_both_directions(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {"global_mode": "direct", "selective_default": "direct"},
        "global_preflight": {
            "vpn_contour": {},
            "selective_vpn_ready": False,
            "selective_degraded": False,
            "profile": {"mihomo": {"contours": {}}},
        },
        "subjects": [
            {
                "subject_id": "docker:app:web",
                "subject_type": "docker",
                "display_name": "web",
                "desired_mode": "disabled",
                "effective_mode": "disabled",
                "is_active": True,
                "dataplane_path": "blocked",
                "scoped_runtime": {
                    "matcher": {
                        "nft_expr": "ip saddr",
                        "value": "172.23.0.8",
                        "family": "ipv4",
                    }
                },
            }
        ],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    forward_chain = _chain_block(candidate, "forward")
    output_chain = _chain_block(candidate, "output")

    assert 'ip saddr 172.23.0.8 reject with icmpx type admin-prohibited comment "disabled subject tx block: docker:app:web"' in forward_chain
    assert 'ip daddr 172.23.0.8 reject with icmpx type admin-prohibited comment "disabled subject rx block: docker:app:web"' in forward_chain
    assert 'ip daddr 172.23.0.8 reject with icmpx type admin-prohibited comment "disabled subject host-to-target block: docker:app:web"' in output_chain


def test_render_owned_table_candidate_blocks_disabled_non_root_process_egress_only(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {"global_mode": "direct", "selective_default": "direct"},
        "global_preflight": {
            "vpn_contour": {},
            "selective_vpn_ready": False,
            "selective_degraded": False,
            "profile": {"mihomo": {"contours": {}}},
        },
        "subjects": [
            {
                "subject_id": "docker:app:nonroot",
                "subject_type": "docker",
                "display_name": "nonroot",
                "desired_mode": "disabled",
                "effective_mode": "disabled",
                "is_active": True,
                "dataplane_path": "blocked",
                "process_uids": [0, 65532],
                "scoped_runtime": {"matcher": None},
            }
        ],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    output_chain = _chain_block(candidate, "output")

    assert 'meta skuid 65532 reject with icmpx type admin-prohibited comment "disabled subject process egress block: docker:app:nonroot"' in output_chain
    assert "meta skuid 0" not in output_chain


def test_build_dataplane_manifest_carries_network_listeners_for_disabled_subject(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {"profile": "test"},
            "vpn_contour": {},
            "selective_vpn_ready": False,
            "selective_degraded": False,
            "selective_rules": {"requires_vpn_runtime": False},
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-disabled-listener",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": None,
        },
        subjects=[
            {
                "subject_id": "docker:compose:automation-hub",
                "subject_type": "docker",
                "display_name": "automation-hub",
                "desired_mode": "disabled",
                "applied_mode": "disabled",
                "runtime_state": "running",
                "is_active": True,
                "detail": {
                    "source": {
                        "NetworkMode": "host",
                        "ProcessUids": [0, 1000],
                        "Listeners": [
                            {"proto": "tcp", "address": "0.0.0.0", "port": 8123}
                        ],
                    }
                },
            }
        ],
        extra={"rules_effective": {"rules": []}},
    )

    assert manifest["subjects"][0]["network_listeners"] == [
        {"proto": "tcp", "port": 8123, "address": "0.0.0.0", "source": "listener"}
    ]
    assert manifest["subjects"][0]["process_uids"] == [0, 1000]


def test_build_dataplane_manifest_requires_vpn_policy_routing_for_scoped_selective_in_direct_mode(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {
                "profile": "test",
                "vpn_routing_contract": {
                    "tproxy_port": 5202,
                    "fwmark_hex": "0x00000100",
                    "routing_table_id": 100,
                },
            },
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "routing_table_id": 100,
            },
            "selective_vpn_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": True,
                "selective_default": "direct",
            },
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-1",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": None,
        },
        subjects=[
            {
                "subject_id": "lan:71",
                "subject_type": "lan",
                "display_name": "Pixel 9",
                "desired_mode": "selective",
                "applied_mode": "selective",
                "runtime_state": "running",
                "is_active": True,
                "effective_state": {
                    "effective_mode": "selective",
                    "mode_source": "admin",
                    "dataplane_path": "selective",
                    "selected_server_id": None,
                    "selected_server_source": "global_auto",
                    "runtime_enforcement": {},
                    "scoped_runtime": {
                        "state": "applied",
                        "eligible": True,
                        "applied": True,
                        "matcher": {
                            "nft_expr": "ip saddr",
                            "value": "192.168.0.71",
                            "family": "ipv4",
                        },
                    },
                },
            }
        ],
        extra={"rules_effective": {"rules": [{"action": "VPN", "kind": "domain", "value": "instagram.com"}]}},
    )

    assert manifest["summary"]["requires_vpn_policy_routing"] is True
    assert manifest["global_preflight"]["vpn_policy_required"] is True
    assert manifest["vpn_contour"]["required"] is True


def test_build_dataplane_manifest_recomputes_subject_effective_state_from_planned_runtime(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {
                "profile": "test",
                "vpn_routing_contract": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "fwmark_hex": "0x00000100",
                    "routing_table_id": 100,
                },
            },
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "routing_table_id": 100,
            },
            "selective_vpn_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": True,
                "selective_default": "direct",
                "path_kind": "domain_aware",
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy.build_scoped_subject_runtime",
        lambda subject, **kwargs: {
            "state": "applied",
            "eligible": True,
            "applied": True,
            "reason": "subject_selective_runtime_materialized",
            "required_capability": None,
            "matcher": {"nft_expr": "ip saddr", "value": "192.168.0.71", "family": "ipv4"},
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-recompute",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": None,
        },
        subjects=[
            {
                "subject_id": "lan:71",
                "subject_type": "lan",
                "display_name": "Pixel 9",
                "desired_mode": "selective",
                "applied_mode": "selective",
                "runtime_state": "active",
                "is_active": True,
                "effective_state": {
                    "effective_mode": "selective",
                    "mode_source": "admin_locked",
                    "dataplane_path": "direct",
                    "selected_server_id": None,
                    "selected_server_source": "direct",
                    "runtime_enforcement": {
                        "supported_modes": {"direct": True, "selective": False, "vpn": True},
                    },
                    "scoped_runtime": {
                        "state": None,
                        "eligible": False,
                        "applied": False,
                    },
                },
            }
        ],
        extra={"rules_effective": {"rules": [{"action": "VPN", "kind": "domain", "value": "instagram.com"}]}},
    )

    subject_entry = manifest["subjects"][0]
    assert subject_entry["effective_mode"] == "selective"
    assert subject_entry["dataplane_path"] == "selective"
    assert subject_entry["enforcement"]["supported_modes"]["selective"] is True


def test_build_dataplane_manifest_preserves_planned_user_override_for_subject_mode(
    monkeypatch,
    isolated_host_observations,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {
                "profile": "test",
                "vpn_routing_contract": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "fwmark_hex": "0x00000100",
                    "routing_table_id": 100,
                },
            },
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "routing_table_id": 100,
            },
            "selective_vpn_ready": False,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": False,
                "selective_default": "direct",
            },
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-user-override",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": "server-1",
        },
        subjects=[
            {
                "subject_id": "lan:user-override",
                "subject_type": "lan",
                "display_name": "Phone",
                "desired_mode": "global",
                "applied_mode": "global",
                "runtime_state": "active",
                "is_active": True,
                "detail": {
                    "ip_address": "192.168.10.44",
                },
                "effective_state": {
                    "effective_mode": "vpn",
                    "mode_source": "user_override",
                    "dataplane_path": "vpn",
                    "selected_server_id": "server-1",
                    "selected_server_source": "vpn_auto",
                    "runtime_enforcement": {},
                    "scoped_runtime": {},
                    "user_override": {
                        "subject_id": "lan:user-override",
                        "override_mode": "vpn",
                    },
                    "server_override": None,
                },
            }
        ],
        extra={"rules_effective": {"rules": []}},
    )

    subject_entry = manifest["subjects"][0]
    assert subject_entry["effective_mode"] == "vpn"
    assert subject_entry["mode_source"] == "user_override"
    assert subject_entry["dataplane_path"] == "vpn"
    assert subject_entry["scoped_runtime"]["status"] == "applied"

    candidate = render_owned_table_candidate(manifest)
    assert (
        'ip saddr 192.168.10.44 goto fwrouter_vpn_full comment "scoped vpn override: lan:user-override"'
        in candidate
    )
    assert "scoped direct override: lan:user-override" not in candidate


def test_build_dataplane_manifest_does_not_require_vpn_policy_routing_for_pure_direct(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {
                "profile": "test",
                "vpn_routing_contract": {
                    "tproxy_port": 5202,
                    "fwmark_hex": "0x00000100",
                    "routing_table_id": 100,
                },
            },
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "routing_table_id": 100,
            },
            "selective_vpn_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": False,
                "selective_default": "direct",
            },
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-2",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": None,
        },
        subjects=[
            {
                "subject_id": "lan:72",
                "subject_type": "lan",
                "display_name": "Direct host",
                "desired_mode": "direct",
                "applied_mode": "direct",
                "runtime_state": "running",
                "is_active": True,
                "effective_state": {
                    "effective_mode": "direct",
                    "mode_source": "admin",
                    "dataplane_path": "direct",
                    "selected_server_id": None,
                    "selected_server_source": "direct",
                    "runtime_enforcement": {},
                    "scoped_runtime": {},
                },
            }
        ],
        extra={"rules_effective": {"rules": []}},
    )

    assert manifest["summary"]["requires_vpn_policy_routing"] is False
    assert manifest["global_preflight"]["vpn_policy_required"] is False
    assert manifest["vpn_contour"] is None


def test_build_dataplane_manifest_ignores_vless_forced_vpn_for_transparent_policy_requirement(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        lambda **kwargs: {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "missing": [],
            "profile": {
                "profile": "test",
                "vpn_routing_contract": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "fwmark_hex": "0x00000100",
                    "routing_table_id": 100,
                },
            },
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "routing_table_id": 100,
            },
            "selective_vpn_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": False,
                "selective_default": "direct",
            },
        },
    )

    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-xray-only",
        reason="pytest",
        routing={
            "desired_mode": "direct",
            "applied_mode": "direct",
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "active_auto_server_id": None,
        },
        subjects=[
            {
                "subject_id": "xray:test-client",
                "subject_type": "explicit_external_client",
                "implementation_kind": "xray",
                "display_name": "Subscription client",
                "desired_mode": "enabled",
                "applied_mode": None,
                "runtime_state": "active",
                "is_active": True,
            }
        ],
        extra={"rules_effective": {"rules": []}},
    )

    client, = manifest["subjects"]
    assert client["effective_mode"] == "forced_vpn"
    assert client["dataplane_path"] == "vpn"
    assert manifest["summary"]["requires_vpn_policy_routing"] is False
    assert manifest["global_preflight"]["vpn_policy_required"] is False
    assert manifest["vpn_contour"] is None


def test_render_owned_table_candidate_does_not_infer_transparent_vpn_requirement_from_vless_forced_vpn_only(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "direct",
            "selective_default": "direct",
            "requires_vpn_policy_routing": False,
        },
        "global_preflight": {
            "vpn_policy_required": False,
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "selective_vpn_ready": True,
            "selective_degraded": False,
            "selective_rules": {
                "requires_vpn_runtime": False,
                "selective_default": "direct",
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [
            {
                "subject_id": "xray:test-client",
                "subject_type": "explicit_external_client",
                "implementation_kind": "xray",
                "is_active": True,
                "dataplane_path": "vpn",
                "effective_state": {
                    "effective_mode": "forced_vpn",
                    "dataplane_path": "vpn",
                },
                "scoped_runtime": {},
            }
        ],
    }

    candidate = render_owned_table_candidate(manifest)

    assert "fwrouter vpn policy contract required v1" not in candidate
    assert "cnt_xray_test_client" not in candidate


def test_render_owned_table_candidate_keeps_direct_and_vpn_terminal_chains_separate(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "vpn",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "dnsmasq_selective_status": {
                "router_dns_interfaces": ["enp2s0"],
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "ip_only",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    direct_chain = _chain_block(candidate, "fwrouter_direct")
    vpn_chain = _chain_block(candidate, "fwrouter_vpn")

    assert 'meta mark set 0x00000100' not in direct_chain
    assert 'tproxy to :5202' not in direct_chain
    assert 'global direct path' in direct_chain
    assert 'meta mark set 0x00000100' in vpn_chain
    assert 'skip mihomo outbound recapture' in vpn_chain


def test_render_counts_every_scoped_address_in_both_directions(isolated_host_observations):
    from fwrouter_api.services.dataplane_nft_sets import _traffic_counter_suffix

    addresses = ["172.18.0.2", "172.20.0.2"]
    manifest = {
        "summary": {"global_mode": "selective"},
        "global_preflight": {},
        "subjects": [{
            "subject_id": "lan:v6", "subject_type": "lan", "is_active": True, "dataplane_path": "direct",
            "scoped_runtime": {"matcher": {
                "family": "ipv6", "nft_expr": "ip6 saddr", "value": "2001:db8::2",
            }},
        }, {
            "subject_id": "docker:dual", "subject_type": "docker", "is_active": True, "dataplane_path": "direct",
            "observed_docker_source": {
                "available": True, "valid": True, "primary_ipv4": addresses[0],
                "ipv4_addresses": addresses, "ipv4_inventory_complete": True,
                "ipv6_inventory_status": "complete_no_global_ipv6", "host_network": False,
            },
            "scoped_runtime": {"matcher": {
                "family": "ipv4", "nft_expr": "ip saddr", "value": addresses[0], "values": addresses,
            }},
        }],
        "extra": {"rules_effective": {"rules": []}},
    }
    candidate = render_owned_table_candidate(manifest)
    for chain, field, suffix in (("fwrouter_direct", "saddr", "direct_tx"), ("forward", "daddr", "direct_rx"),
                                 ("fwrouter_vpn", "saddr", "vpn_tx"), ("fwrouter_vpn_full", "saddr", "vpn_tx"),
                                 ("output", "daddr", "vpn_rx")):
        block = _chain_block(candidate, chain)
        slug = _traffic_counter_suffix("docker:dual")
        assert f'ip {field} {{ 172.18.0.2, 172.20.0.2 }} counter name "cnt_{slug}_{suffix}"' in block
        assert f'ip6 {field} 2001:db8::2 counter name "cnt_lan_v6_{suffix}"' in block


def test_render_owned_table_candidate_counts_vpn_rx_only_for_proxy_marked_output(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "direct",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "redir_port": 5202,
                "tproxy_port": 5203,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [
            {
                "subject_id": "lan:aa-bb",
                "subject_type": "lan",
                "is_active": True,
                "dataplane_path": "direct",
                "scoped_runtime": {
                    "matcher": {
                        "family": "ipv4",
                        "nft_expr": "ip saddr",
                        "value": "192.168.0.10",
                    }
                },
            }
        ],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    output_chain = _chain_block(candidate, "output")
    forward_chain = _chain_block(candidate, "forward")

    assert 'ip daddr 192.168.0.10 counter name "cnt_lan_aa_bb_direct_rx"' in forward_chain
    assert 'meta mark 0x00000200 ip daddr 192.168.0.10 counter name "cnt_lan_aa_bb_vpn_rx"' in output_chain
    assert 'meta mark != 0x00000200 meta l4proto tcp tcp sport { 5202, 5204 } ip daddr 192.168.0.10 counter name "cnt_lan_aa_bb_vpn_rx"' in output_chain
    assert 'meta mark != 0x00000200 meta l4proto udp udp sport { 5203, 5205 } ip daddr 192.168.0.10 counter name "cnt_lan_aa_bb_vpn_rx"' in output_chain
    assert '\n        ip daddr 192.168.0.10 counter name "cnt_lan_aa_bb_vpn_rx"' not in output_chain


def test_render_owned_table_candidate_places_immunity_before_classify_capture(
    isolated_host_observations,
) -> None:
    manifest = {
        "summary": {
            "global_mode": "selective",
            "selective_default": "direct",
        },
        "global_preflight": {
            "vpn_contour": {
                "tproxy_port": 5202,
                "fwmark_hex": "0x00000100",
                "proxy_bypass_mark_hex": "0x00000200",
            },
            "dnsmasq_selective_status": {
                "router_dns_interfaces": ["enp2s0"],
            },
            "profile": {
                "mihomo": {
                    "contours": {
                        "selective_path_kind": "domain_aware",
                    }
                }
            },
        },
        "subjects": [],
        "extra": {"rules_effective": {"rules": []}},
    }

    candidate = render_owned_table_candidate(manifest)
    prerouting_chain = _chain_block(candidate, "prerouting")

    assert prerouting_chain.index('socket transparent 1 accept comment "immunity: established tproxy sessions"') < prerouting_chain.index('jump fwrouter_classify comment "FWRouter global classify"')
    assert prerouting_chain.index('ip saddr @infrastructure_ipv4 accept comment "immunity: infrastructure outbound"') < prerouting_chain.index('jump fwrouter_classify comment "FWRouter global classify"')
    assert prerouting_chain.index('block IPv6 from LAN ingress enp2s0') < prerouting_chain.index('jump fwrouter_classify comment "FWRouter global classify"')
    assert prerouting_chain.index('reject secure DNS bypass TCP from LAN') < prerouting_chain.index('jump fwrouter_classify comment "FWRouter global classify"')


def test_promote_last_good_syncs_current_and_applied_nft_artifacts(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.nft"
    current_path = tmp_path / "current.nft"
    applied_path = tmp_path / "applied.nft"
    last_good_path = tmp_path / "last-good.nft"
    current_manifest_path = tmp_path / "current-manifest.json"
    applied_manifest_path = tmp_path / "applied-manifest.json"
    last_good_manifest_path = tmp_path / "last-good-manifest.json"

    candidate_text = "table inet fwrouter_v2 {}\n"
    candidate_path.write_text(candidate_text, encoding="utf-8")

    manifest = {
        "routing_global_state": {"desired_mode": "selective", "applied_mode": "selective"},
        "summary": {"global_mode": "selective"},
    }
    promote_last_good(
        manifest=manifest,
        artifact_paths={
            "candidate_nft_path": str(candidate_path),
            "current_nft_path": str(current_path),
            "applied_nft_path": str(applied_path),
            "last_good_nft_path": str(last_good_path),
            "current_manifest_path": str(current_manifest_path),
            "applied_manifest_path": str(applied_manifest_path),
            "last_good_manifest_path": str(last_good_manifest_path),
        },
    )

    assert current_path.read_text(encoding="utf-8") == candidate_text
    assert applied_path.read_text(encoding="utf-8") == candidate_text
    assert last_good_path.read_text(encoding="utf-8") == candidate_text
    assert json.loads(current_manifest_path.read_text(encoding="utf-8"))["summary"]["global_mode"] == "selective"
    assert json.loads(applied_manifest_path.read_text(encoding="utf-8"))["summary"]["global_mode"] == "selective"


def test_apply_pipeline_apply_mode_records_owned_table_success(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    from copy import deepcopy

    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dnsmasq_service, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(modules_service, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(native_proof_service, "write_core_native_apply_receipt", lambda **_: False)
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_apply_result("missing")],
        }
    )
    plans: list[DataplanePlan] = []
    plan_inputs = []

    class _RecordingDataplaneAdapter(NftOwnedTableAdapter):
        def check(self, plan: DataplanePlan):
            plans.append(plan)
            plan_inputs.append(deepcopy((plan.artifact_paths, plan.metadata)))
            return super().check(plan)

        def apply(self, plan: DataplanePlan):
            plans.append(plan)
            plan_inputs.append(deepcopy((plan.artifact_paths, plan.metadata)))
            return super().apply(plan)

    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        _RecordingDataplaneAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("direct"))

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-attempt",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "direct", "applied_mode": "selective",
                "selective_default": "direct", "server_mode": "auto",
            },
            "subjects": [],
        },
    )

    assert result["ok"] is True
    assert result["job_id"] == job["job_id"]
    assert result["dataplane_capability"] == "global_policy_v1"
    assert result["enforcement_level"] == "global_direct_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["rollback"] is None
    assert result["stage"] == "verify"

    checked_plan, applied_plan = plans
    assert checked_plan is not applied_plan
    assert checked_plan.operation is DataplaneOperation.CHECK
    assert applied_plan.operation is DataplaneOperation.APPLY
    checked_inputs, applied_inputs = plan_inputs
    assert checked_inputs == applied_inputs
    for dataclass_field in fields(DataplanePlan):
        if dataclass_field.name != "operation":
            assert getattr(checked_plan, dataclass_field.name) == getattr(applied_plan, dataclass_field.name)
    assert checked_plan.artifact_paths is applied_plan.artifact_paths
    assert checked_plan.metadata is applied_plan.metadata
    assert checked_plan.contract_version == applied_plan.contract_version == SERVER_LAYOUT_CONTRACT_VERSION
    assert DataplanePlan("default", DataplaneOperation.CHECK).contract_version == SERVER_LAYOUT_CONTRACT_VERSION

    manifest_paths = result["manifest"]["paths"]
    assert Path(manifest_paths["last_good_nft_path"]).exists()
    assert Path(manifest_paths["last_good_manifest_path"]).exists()
    applied = json.loads(Path(manifest_paths["applied_manifest_path"]).read_text())
    candidate = json.loads(Path(manifest_paths["candidate_manifest_path"]).read_text())
    assert applied["routing_global_state"]["applied_mode"] == "direct"
    assert candidate["routing_global_state"]["applied_mode"] == "selective"
    assert result["manifest"]["contract_version"] == SERVER_LAYOUT_CONTRACT_VERSION
    assert candidate["contract_version"] == applied["contract_version"] == SERVER_LAYOUT_CONTRACT_VERSION
    assert Path(manifest_paths["current_manifest_path"]).exists()
    assert Path(manifest_paths["snapshot_candidate_nft_path"]).exists()
    assert Path(manifest_paths["snapshot_manifest_path"]).exists()
    assert Path(manifest_paths["job_apply_stdout_path"]).exists()

    assert fake_runner.calls == [
        ("dataplane_check", [manifest_paths["candidate_nft_path"], manifest_paths["candidate_manifest_path"]]),
        (
            "dataplane_apply",
            [
                manifest_paths["candidate_nft_path"],
                manifest_paths["candidate_manifest_path"],
                manifest_paths["snapshot_before_nft_path"],
                manifest_paths["snapshot_state_path"],
            ],
        ),
    ]

    with db_session() as connection:
        row = connection.execute(
            "SELECT job_id, status, summary_json, core_intent_revision "
            "FROM apply_versions WHERE apply_id = ?",
            (result["apply_id"],),
        ).fetchone()
        from fwrouter_api.services.core_intent import read_core_intent_revision
        current_revision = read_core_intent_revision(connection)

    assert row is not None
    assert row["job_id"] == job["job_id"]
    assert row["status"] == "applied"
    assert row["core_intent_revision"] == current_revision
    assert "inet fwrouter_v2" in str(row["summary_json"])
    assert "global_policy_v1" in str(row["summary_json"])
    assert json.loads(Path(manifest_paths["current_manifest_path"]).read_text(encoding="utf-8"))["plan_id"] == result["apply_id"]


def test_apply_pipeline_rejects_stale_explicit_core_revision_before_native_mutation(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()
    with db_session() as connection:
        from fwrouter_api.services.core_intent import read_core_intent_revision
        current_revision = read_core_intent_revision(connection)

    native_calls: list[str] = []

    class _ForbiddenAdapter:
        def check(self, plan):  # noqa: ANN001
            native_calls.append("check")
            raise AssertionError("stale intent reached native check")

        def apply(self, plan):  # noqa: ANN001
            native_calls.append("apply")
            raise AssertionError("stale intent reached native apply")

    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", _ForbiddenAdapter())
    result = run_apply_pipeline(
        job_id=str(job["job_id"]), reason="stale-core-revision", mode=ApplyMode.APPLY,
        input_data={"source": "pytest"}, core_intent_revision=current_revision + 1,
    )

    assert result["ok"] is False
    assert result["stage"] == "fence"
    assert result["dataplane"]["error_code"] == "CORE_INTENT_STALE"
    assert native_calls == []


def test_core_intent_writer_waits_until_native_apply_window_finishes(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner({
        "dataplane_check": [_success_check_result(table_exists=False)],
        "dataplane_apply": [_success_apply_result("missing")],
    })
    native_started = threading.Event()
    release_native = threading.Event()
    writer_finished = threading.Event()
    thread_errors: list[BaseException] = []
    original_run = fake_runner.run

    def blocking_run(script_id: str, **kwargs):  # noqa: ANN003
        if script_id == "dataplane_apply":
            native_started.set()
            assert release_native.wait(timeout=5), "test did not release native apply"
        return original_run(script_id, **kwargs)

    monkeypatch.setattr(fake_runner, "run", blocking_run)
    monkeypatch.setattr(
        apply_service, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("direct"))

    apply_results: list[dict[str, Any]] = []

    def run_apply() -> None:
        try:
            apply_results.append(run_apply_pipeline(
                job_id=str(job["job_id"]), reason="writer-exclusion", mode=ApplyMode.APPLY,
                input_data={"source": "pytest"},
            ))
        except BaseException as exc:  # surfaced in the owning test thread
            thread_errors.append(exc)

    def change_core_intent() -> None:
        try:
            from fwrouter_api.services.modules import set_module_desired_state
            set_module_desired_state("core", "disabled", requested_by="pytest-race", run_now=False)
        except BaseException as exc:  # surfaced in the owning test thread
            thread_errors.append(exc)
        finally:
            writer_finished.set()

    apply_thread = threading.Thread(target=run_apply)
    apply_thread.start()
    assert native_started.wait(timeout=5), "apply did not reach its native window"
    writer_thread = threading.Thread(target=change_core_intent)
    writer_thread.start()
    assert not writer_finished.wait(timeout=0.1), "Core intent writer crossed active native apply"
    release_native.set()
    apply_thread.join(timeout=10)
    writer_thread.join(timeout=10)

    assert not apply_thread.is_alive() and not writer_thread.is_alive()
    assert not thread_errors, thread_errors
    assert len(apply_results) == 1 and apply_results[0]["ok"] is True
    assert writer_finished.is_set()
    with db_session() as connection:
        receipt = connection.execute(
            "SELECT core_intent_revision FROM apply_versions WHERE apply_id=?",
            (apply_results[0]["apply_id"],),
        ).fetchone()
        from fwrouter_api.services.core_intent import read_core_intent_revision
        current_revision = read_core_intent_revision(connection)
    assert receipt is not None and receipt["core_intent_revision"] < current_revision


def test_apply_pipeline_skips_global_profile_prewarm_for_selective_default(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_apply_result("missing")],
        }
    )
    prewarm_calls: list[bool] = []
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("selective", selective_default="vpn"))
    monkeypatch.setattr(
        apply_service,
        "prime_runtime_read_models_async",
        lambda *, include_global_profiles=True: prewarm_calls.append(include_global_profiles) or True,
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="set_selective_default",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "vpn",
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "vpn",
                    "rules": [],
                },
            },
        },
    )

    assert result["ok"] is True
    assert prewarm_calls == [False]


def test_apply_pipeline_retries_transient_live_mode_probe_before_rollback(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    probes = iter(
        [
            _live_mode_probe("unknown"),
            _live_mode_probe("direct"),
        ]
    )
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: next(probes))
    monkeypatch.setattr(apply_service.time, "sleep", lambda _seconds: None)

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-transient-live-probe",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
    )

    assert result["ok"] is True
    assert result["rollback"] is None
    assert result["dataplane"]["details"]["active_mode_matches_intent"] is True
    assert result["dataplane"]["details"]["live_mode_probe_retries"] == [
        {
            "attempt": 1,
            "ok": True,
            "mode": "direct",
            "selective_default": None,
            "error_code": None,
            "error_message": None,
        }
    ]
    assert [call[0] for call in fake_runner.calls] == ["dataplane_check", "dataplane_apply"]


def test_apply_pipeline_apply_failure_invokes_owned_table_rollback(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=True)],
            "dataplane_apply": [_failed_apply_result("apply")],
            "dataplane_rollback": [_success_rollback_result("present")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = apply_service.run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-failure-needs-rollback",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
    )

    manifest_paths = result["manifest"]["paths"]
    assert result["ok"] is False
    assert result["stage"] == "apply"
    assert result["rollback"] is not None
    assert result["rollback"]["ok"] is True
    assert result["dataplane"]["error_code"] == "NFT_APPLY_FAILED"
    assert result["enforcement_level"] == "owned_table_ready"
    assert result["preflight"]["can_enforce_global_direct"] is True
    assert fake_runner.calls == [
        ("dataplane_check", [manifest_paths["candidate_nft_path"], manifest_paths["candidate_manifest_path"]]),
        (
            "dataplane_apply",
            [
                manifest_paths["candidate_nft_path"],
                manifest_paths["candidate_manifest_path"],
                manifest_paths["snapshot_before_nft_path"],
                manifest_paths["snapshot_state_path"],
            ],
        ),
        (
            "dataplane_rollback",
            [
                manifest_paths["snapshot_before_nft_path"],
                manifest_paths["snapshot_state_path"],
                manifest_paths["candidate_manifest_path"],
            ],
        ),
    ]

    with db_session() as connection:
        row = connection.execute(
            "SELECT status FROM apply_versions WHERE apply_id = ?",
            (result["apply_id"],),
        ).fetchone()

    assert row is not None
    assert row["status"] == "rolled_back"
    assert not Path(manifest_paths["applied_manifest_path"]).exists()
    assert not Path(manifest_paths["current_manifest_path"]).exists()


def test_apply_pipeline_failed_selective_apply_does_not_promote_current_or_applied(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=True)],
            "dataplane_apply": [_failed_apply_result("apply")],
            "dataplane_rollback": [_success_rollback_result("present")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="failed-selective-no-promote",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    manifest_paths = result["manifest"]["paths"]
    assert result["ok"] is False
    assert not Path(manifest_paths["applied_manifest_path"]).exists()
    assert not Path(manifest_paths["current_manifest_path"]).exists()


def test_apply_pipeline_apply_mode_records_verified_global_vpn_success(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("vpn"))

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-vpn",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "vpn",
                "applied_mode": "vpn",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is True
    assert result["dataplane_capability"] == "global_policy_v1"
    assert result["enforcement_level"] == "global_vpn_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["preflight"]["can_enforce_global_vpn"] is True
    assert result["preflight"]["vpn_external_path_verified"] is False
    applied_manifest = json.loads(
        Path(result["manifest"]["paths"]["applied_manifest_path"]).read_text(encoding="utf-8")
    )
    assert applied_manifest["runtime_enforcement"]["enforcement_level"] == "global_vpn_enforced"
    assert applied_manifest["global_preflight"]["vpn_external_path_verified"] is True
    candidate_text = Path(result["manifest"]["paths"]["candidate_nft_path"]).read_text(encoding="utf-8")
    assert 'goto fwrouter_direct comment "host output stays direct in global vpn mode"' in candidate_text
    assert 'goto fwrouter_vpn_mark comment "fwrouter global vpn output mark v1"' not in candidate_text


def test_apply_pipeline_global_vpn_verify_uses_requested_mode_while_applied_mode_is_stale(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("present")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("vpn"))

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-vpn-with-stale-applied-mode",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "vpn",
                "applied_mode": "selective",
                "apply_state": "applying",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is True
    assert result["enforcement_level"] == "global_vpn_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["dataplane"]["details"]["live_mode_probe"]["mode"] == "vpn"
    assert result["dataplane"]["details"]["active_mode_matches_intent"] is True


def test_apply_pipeline_apply_mode_records_selective_ip_only_success(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: _live_mode_probe("selective", selective_default="direct"),
    )
    monkeypatch.setattr(
        apply_service,
        "inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda: {
            "ok": True,
            "router_dns_ipv4": ["192.168.0.1"],
            "message": "dnsmasq ready",
        },
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-selective-ip-only",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [
                        {"action": "DIRECT", "kind": "ipv4_cidr", "value": "1.1.1.0/24"},
                        {"action": "VPN", "kind": "ipv4_cidr", "value": "8.8.8.0/24"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is True
    assert result["enforcement_level"] == "global_selective_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["supported_modes"]["selective"] is True

    candidate_text, candidate_diagnostic = _candidate_nft_diagnostic(result)
    assert candidate_diagnostic["mihomo"]["adapter"] == "fake"
    assert candidate_diagnostic["mihomo"]["runtime_state"] == "running"
    assert "selective direct IPv4" in candidate_text
    assert "8.8.8.0/24" in candidate_text
    assert 'ip daddr @vpn_ipv4 goto fwrouter_vpn comment "selective vpn IPv4"' in candidate_text, (
        "selective IP-only VPN rule was not rendered; "
        f"candidate_state={candidate_diagnostic!r}"
    )
    assert 'ip daddr @vpn_ipv4 drop comment "selective degraded block VPN IPv4"' not in candidate_text
    assert 'selective degraded default direct' in candidate_text
    assert candidate_text.index(
        'ip daddr @direct_ipv4 goto fwrouter_direct comment "selective direct IPv4"'
    ) < candidate_text.index('goto fwrouter_direct comment "selective degraded default direct"')
    assert 'chain prerouting {' in candidate_text
    assert 'reject secure DNS bypass TCP from LAN' in candidate_text
    assert 'reject secure DNS bypass UDP from LAN' in candidate_text
    assert 'fwrouter vpn mark tcp:5202' in candidate_text
    assert 'fwrouter vpn mark udp:5203' in candidate_text
    assert 'meta l4proto tcp meta mark set 0x00000101' in candidate_text
    assert 'meta mark 0x00000101 meta l4proto tcp' in candidate_text
    assert 'fwrouter redirect handoff tcp:5202' in candidate_text
    assert 'fwrouter tproxy handoff udp:5203' in candidate_text
    assert 'tproxy handoff tcp:5203' not in candidate_text
    assert 'tproxy handoff udp:5203' in candidate_text
    assert 'chain fwrouter_vpn {' in candidate_text
    assert 'force transparent web clients off QUIC onto TCP' in candidate_text
    assert 'meta l4proto udp meta mark set 0x00000100' in candidate_text
    assert 'goto fwrouter_direct comment "host output stays direct in selective mode"' in candidate_text
    assert 'goto fwrouter_vpn_mark comment "selective default vpn"' not in candidate_text
    assert 'goto fwrouter_vpn_mark comment "selective domain-aware transparent default"' not in candidate_text


@pytest.mark.parametrize("case", [
    "verified", "unverified", "mixed", "missing", "malformed", "missing-protection",
    "repair-verified", "repair-unverified", "swap-verified", "swap-unverified", "missing-table",
    "boot-ok", "boot-race", "boot-old-host", "boot-snapshot-race", "boot-bad-post", "boot-dns",
    "boot-table-stale", "boot-routing-stale", "boot-late-failure",
])
def test_core_only_selective_promotes_only_verified_direct_policy(
    monkeypatch, tmp_path: Path, isolated_host_observations, case: str,
) -> None:
    from fwrouter_api.services.rules_compile import build_effective_rules_artifact, validate_manual_rules

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    # Exercise both publication paths. Without extractable classify rules,
    # an initial transition falls back to the full-table adapter.
    if case in {"verified", "unverified"}:
        monkeypatch.setattr("fwrouter_api.services.apply_hot_swap._extract_classify_rules", lambda _: [])
    cold = case.startswith("boot-")
    reapply = case.startswith("repair-") or cold
    swap = case.startswith("swap-")
    payloads = _capture_classify_hot_swap(monkeypatch, tmp_path) if swap else []
    check = _success_check_result(table_exists=case != "missing-table" and not cold)
    apply = _success_apply_result("missing" if cold else "present")
    if cold:
        from fwrouter_api.services import dataplane_live, native_proof

        if case != "boot-old-host":
            check = _script_result("dataplane_check", stdout_payload={
                **json.loads(check.stdout), "restore_missing_core_table": True,
            })
        missing = {"ok": False, "mode": "unknown", "table_exists": False, "error_code": "NFT_CHAIN_READ_FAILED"}
        monkeypatch.setattr(dataplane_live, "_probe_live_global_mode_uncached", lambda: missing)
        monkeypatch.setattr(native_proof, "owned_nft_table_absent", lambda probe: probe == missing and case != "boot-race")
        failures = {
            "boot-snapshot-race": ("snapshot", "NFT_RESTORE_PRECONDITION_CHANGED"),
            "boot-table-stale": ("apply", "NFT_SNAPSHOT_STALE"),
            "boot-routing-stale": ("apply", "IP_ROUTING_SNAPSHOT_STALE"),
            "boot-late-failure": ("verify", "NFT_SNAPSHOT_STALE"),
        }
        if case in failures:
            stage, error = failures[case]
            apply = _script_result("dataplane_apply", returncode=1, stdout_payload={
                "ok": False, "stage": stage, "error_code": error,
            })
        if case == "boot-bad-post":
            apply = _script_result("dataplane_apply", stdout_payload={
                **json.loads(apply.stdout), "required_chains": {"fwrouter_classify": True},
            })
        if case == "boot-dns":
            monkeypatch.setattr("fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status", lambda: {"ok": False})
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [check],
            "dataplane_apply": [apply],
            "dataplane_rollback": [_success_rollback_result("missing" if cold else "present")],
        }
    )
    monkeypatch.setattr(
        apply_service, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "_mihomo_health", lambda: MihomoHealth(
        MihomoRuntimeState.NOT_CONFIGURED,
    ))
    monkeypatch.setattr(
        apply_service, "probe_live_global_mode",
        lambda: _live_mode_probe("selective", selective_default="direct"),
    )
    if case in {"unverified", "repair-unverified", "swap-unverified"}:
        real_enforcement = apply_service.build_applied_runtime_enforcement

        def unverified(**kwargs):
            return {**real_enforcement(**kwargs), "traffic_enforcement_guaranteed": False}

        monkeypatch.setattr(apply_service, "build_applied_runtime_enforcement", unverified)
    rules_text = "DIRECT cold.example" if case == "boot-dns" else "DIRECT 192.0.2.0/24"
    if case == "mixed":
        rules_text += "\nVPN 198.51.100.0/24"
    artifact = build_effective_rules_artifact(
        manual_validation=validate_manual_rules(rules_text),
        selective_default="direct",
        runtime_enforcement={"enforcement_level": "unknown"},
    )
    rules = artifact["rules"]
    assert any(rule.get("protected") is True and rule["value"] == "localhost" for rule in rules)
    monkeypatch.setattr(dataplane_global_service, "read_effective_rules_artifact", lambda **kwargs: None)
    if case == "malformed":
        next(rule for rule in rules if rule["source"] == "manual")["value"] = "not-a-cidr"
    elif case == "missing-protection":
        rules[:] = [rule for rule in rules if rule["value"] != "localhost"]
        for key in ("total", "direct", "protected"):
            artifact["effective_counts"][key] -= 1
    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="set_global_mode",
        mode=ApplyMode.APPLY,
        input_data={
            "intent": "set_global_mode", "mode": "selective", "core_only_selective": True,
            "repair_owned_table": reapply, "restore_missing_core_table": cold,
        },
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective", "applied_mode": "selective" if reapply else "direct",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {} if case == "missing" else {"rules_effective": artifact},
        },
    )

    calls = [name for name, _ in fake_runner.calls]
    applied = Path(result["manifest"]["paths"]["applied_manifest_path"])
    if swap:
        assert len(payloads) == 1 and "flush chain inet fwrouter_v2 fwrouter_classify" in payloads[0]
        assert result["dataplane"]["details"]["hot_swap_verify"]["ok"] is True
    publication = ["dataplane_check"] if swap else ["dataplane_check", "dataplane_apply"]
    if case in {"verified", "repair-verified", "swap-verified", "boot-ok"}:
        assert result["ok"] and result["traffic_enforcement_guaranteed"]
        assert result["enforcement_level"] == "global_selective_enforced"
        assert applied.exists()
        assert calls == publication
    else:
        assert not result["ok"] and not applied.exists()
        if cold and case in failures:
            assert result["dataplane"]["error_code"] == failures[case][1]
            assert calls == publication + (["dataplane_rollback"] if case == "boot-late-failure" else [])
        elif case in {"mixed", "missing", "malformed", "missing-protection", "missing-table",
                      "boot-race", "boot-old-host", "boot-dns"}:
            assert result["dataplane"]["error_code"] == "CORE_ONLY_SELECTIVE_NOT_READY"
            assert calls == ["dataplane_check"]
        else:
            assert result["dataplane"]["error_code"] == "CORE_ONLY_SELECTIVE_VERIFY_FAILED"
            assert calls == publication + ["dataplane_rollback"]


def test_apply_pipeline_apply_mode_records_selective_domain_aware_success(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: _live_mode_probe("selective", selective_default="direct"),
    )
    monkeypatch.setattr(
        apply_service,
        "inspect_dnsmasq_selective_status",
        _unit_ready_dnsmasq_selective_status,
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dnsmasq_selective_status",
        _unit_ready_dnsmasq_selective_status,
    )
    original_build_global_preflight = apply_service.build_global_preflight
    monkeypatch.setattr(
        apply_service,
        "build_global_preflight",
        lambda **kwargs: original_build_global_preflight(
            **{k: v for k, v in kwargs.items() if k != "effective_rules_artifact"},
            effective_rules_artifact={
                "selective_default": "direct",
                "rules": [
                    {"action": "DIRECT", "kind": "domain", "value": "example.org"},
                    {"action": "VPN", "kind": "domain", "value": "example.com"},
                ],
            },
        ),
    )
    cache_clears: list[str] = []
    monkeypatch.setattr(
        apply_service,
        "clear_live_probe_cache",
        lambda: cache_clears.append("cleared"),
    )
    reconcile_force_reasons: list[str | None] = []

    def _fake_reconcile_dnsmasq_rules(*, force_restart_reason: str | None = None) -> dict[str, object]:
        reconcile_force_reasons.append(force_restart_reason)
        return {
            "ok": True,
            "router_dns_ipv4": ["192.168.0.1"],
            "message": "dnsmasq ready",
            "restart_required": bool(force_restart_reason),
            "restart_reason": force_restart_reason,
        }

    monkeypatch.setattr(apply_service, "reconcile_dnsmasq_rules", _fake_reconcile_dnsmasq_rules)

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-selective-domain-aware",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [
                        {"action": "DIRECT", "kind": "domain", "value": "example.org"},
                        {"action": "VPN", "kind": "domain", "value": "example.com"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is True
    assert cache_clears == ["cleared"]
    assert reconcile_force_reasons == ["nft_table_recreated"]
    assert result["enforcement_level"] == "global_selective_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["supported_modes"]["selective"] is True
    assert result["dataplane"]["details"]["dnsmasq_reconcile"]["ok"] is True
    assert result["dataplane"]["details"]["dnsmasq_reconcile"]["restart_reason"] == "nft_table_recreated"

    candidate_text, candidate_diagnostic = _candidate_nft_diagnostic(result)
    assert candidate_diagnostic["mihomo"]["adapter"] == "fake"
    assert candidate_diagnostic["mihomo"]["runtime_state"] == "running"
    assert 'set secure_dns_bypass_ipv4' in candidate_text
    assert 'reject secure DNS bypass TCP from LAN' in candidate_text
    assert 'reject secure DNS bypass UDP from LAN' in candidate_text
    assert 'fwrouter vpn mark tcp:5202' in candidate_text, (
        "domain-aware VPN candidate omitted its transparent TCP mark; "
        f"candidate_state={candidate_diagnostic!r}"
    )
    assert 'fwrouter vpn mark udp:5203' in candidate_text
    assert 'meta l4proto tcp meta mark set 0x00000101' in candidate_text
    assert 'meta mark 0x00000101 meta l4proto tcp' in candidate_text
    assert 'fwrouter redirect handoff tcp:5202' in candidate_text
    assert 'fwrouter tproxy handoff udp:5203' in candidate_text
    assert 'tproxy handoff tcp:5203' not in candidate_text
    assert 'tproxy handoff udp:5203' in candidate_text
    assert 'force transparent web clients off QUIC onto TCP' in candidate_text
    assert 'goto fwrouter_direct comment "host output stays direct in selective mode"' in candidate_text
    assert 'selective domain-aware via mihomo' not in candidate_text


def test_apply_pipeline_subject_only_fast_apply_reconciles_dnsmasq_but_skips_global_probe(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _configure_optional_vpn_for_apply()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: (_ for _ in ()).throw(AssertionError("global live probe must be skipped for fast subject apply")),
    )
    reconcile_calls: list[str | None] = []
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda **kwargs: (
            reconcile_calls.append(kwargs.get("force_restart_reason")),
            {
                "ok": True,
                "restart_required": True,
                "restart_reason": kwargs.get("force_restart_reason"),
            },
        )[1],
    )
    monkeypatch.setattr(
        apply_service,
        "_verify_fast_subject_apply",
        lambda context: {
            "ok": True,
            "mode": "direct",
            "error_code": None,
            "error_message": None,
            "subject_id": context["subject_id"],
            "target_mode": context["target_mode"],
            "raw_chain": "",
        },
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="subject-fast-apply",
        mode=ApplyMode.APPLY,
        input_data={
            "intent": "set_subject_admin_mode",
            "subject_id": "lan:test-fast",
            "mode": "selective",
            "fast_subject_apply": {
                "enabled": True,
                "subject_id": "lan:test-fast",
                "subject_type": "lan",
                "target_mode": "selective",
            },
        },
        manifest_state={
            "routing_global_state": {
                "desired_mode": "direct",
                "applied_mode": "direct",
                "selective_default": "direct",
                "server_mode": "auto",
                "desired_fixed_server_id": None,
                "applied_fixed_server_id": None,
                "active_auto_server_id": None,
            },
            "subjects": [
                {
                    "subject_id": "lan:test-fast",
                    "subject_type": "lan",
                    "display_name": "Fast LAN",
                    "desired_mode": "selective",
                    "applied_mode": "selective",
                    "runtime_state": "active",
                    "is_active": True,
                    "detail": {
                        "ip_address": "192.168.10.44",
                    },
                    "effective_state": {
                        "effective_mode": "selective",
                        "mode_source": "admin_locked",
                        "dataplane_path": "selective",
                        "selected_server_id": None,
                        "selected_server_source": "direct",
                        "runtime_enforcement": {},
                        "scoped_runtime": {},
                    },
                }
            ],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [
                        {"action": "DIRECT", "kind": "domain", "value": "example.org"},
                        {"action": "VPN", "kind": "domain", "value": "example.com"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is True
    assert reconcile_calls == ["nft_table_recreated"]
    assert result["dataplane"]["details"]["dnsmasq_reconcile"]["ok"] is True
    assert result["dataplane"]["details"]["dnsmasq_reconcile"]["restart_reason"] == "nft_table_recreated"
    assert result["dataplane"]["details"]["live_mode_probe"]["fast_subject_apply"] is True
    assert result["dataplane"]["details"]["fast_subject_verify"]["ok"] is True


@pytest.mark.parametrize("global_drift", [False, True])
def test_apply_pipeline_subject_only_fast_apply_hot_swaps_classify_chain(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
    global_drift,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _seed_matching_applied_table(monkeypatch)
    initialize_database()
    _configure_optional_vpn_for_apply()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=True)],
            "dataplane_rollback": [_success_rollback_result("present")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda: (_ for _ in ()).throw(AssertionError("dnsmasq reconcile must be skipped for direct subject hot-swap")),
    )
    observed_nft_payloads: list[str] = []
    reads = 0

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(argv, *, check=False, capture_output=True, text=True, timeout=None):  # noqa: ANN001
        if argv[:4] == ["ip", "-json", "address", "show"]:
            completed = _Completed()
            completed.stdout = "[]"
            return completed
        if argv == ["nft", "list", "chain", "inet", "fwrouter_v2", "fwrouter_classify"]:
            completed = _Completed()
            nonlocal reads
            reads += 1
            completed.stdout = observed_nft_payloads[-1] if observed_nft_payloads else ""
            completed.stdout = completed.stdout.replace("add rule inet fwrouter_v2 fwrouter_classify ", "")
            if global_drift and reads > 1:
                completed.stdout = completed.stdout.replace(
                    'goto fwrouter_direct comment "global direct v1"',
                    'goto fwrouter_vpn_full comment "global vpn v1"',
                )
            return completed
        assert argv[:2] == ["nft", "-f"]
        observed_nft_payloads.append(Path(argv[2]).read_text(encoding="utf-8"))
        return _Completed()

    monkeypatch.setattr(apply_service.subprocess, "run", _fake_run)

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="subject-fast-apply",
        mode=ApplyMode.APPLY,
        input_data={
            "intent": "set_subject_admin_mode",
            "subject_id": "lan:test-fast",
            "mode": "direct",
            "fast_subject_apply": {
                "enabled": True,
                "subject_id": "lan:test-fast",
                "subject_type": "lan",
                "target_mode": "direct",
            },
        },
        manifest_state={
            "routing_global_state": {
                "desired_mode": "direct",
                "applied_mode": "direct",
                "selective_default": "direct",
                "server_mode": "auto",
                "desired_fixed_server_id": None,
                "applied_fixed_server_id": None,
                "active_auto_server_id": None,
            },
            "subjects": [
                {
                    "subject_id": "lan:test-fast",
                    "subject_type": "lan",
                    "display_name": "Fast LAN",
                    "desired_mode": "direct",
                    "applied_mode": "direct",
                    "runtime_state": "active",
                    "is_active": True,
                    "detail": {
                        "ip_address": "192.168.10.44",
                    },
                    "effective_state": {
                        "effective_mode": "direct",
                        "mode_source": "admin_locked",
                        "dataplane_path": "direct",
                        "selected_server_id": None,
                        "selected_server_source": "direct",
                        "runtime_enforcement": {},
                        "scoped_runtime": {
                            "status": "applied",
                            "eligible": True,
                            "applied": True,
                            "matcher": {
                                "family": "ipv4",
                                "nft_expr": "ip saddr",
                                "value": "192.168.10.44",
                            },
                        },
                    },
                }
            ],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [],
                }
            },
        },
    )

    if global_drift:
        assert not result["ok"]
        assert result["dataplane"]["details"]["live_mode_probe"]["mode"] == "vpn"
        assert result["rollback"]["ok"] is True
        return
    assert result["ok"] is True
    assert result["dataplane"]["details"]["hot_swap"] is True
    assert result["dataplane"]["details"]["hot_swap_kind"] == "subject_mode"
    assert result["dataplane"]["details"]["hot_swap_scope"] == "fwrouter_classify"
    assert observed_nft_payloads
    assert "flush chain inet fwrouter_v2 fwrouter_classify" in observed_nft_payloads[0]
    assert 'comment "scoped direct override: lan:test-fast"' in observed_nft_payloads[0]
    assert fake_runner.calls == [
        ("dataplane_check", [
            result["manifest"]["paths"]["candidate_nft_path"],
            result["manifest"]["paths"]["candidate_manifest_path"],
        ])
    ]


def test_apply_pipeline_rolls_back_when_dnsmasq_selective_contract_reconcile_fails(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
            "dataplane_rollback": [_success_rollback_result("applied")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    original_build_global_preflight = apply_service.build_global_preflight
    monkeypatch.setattr(
        apply_service,
        "build_global_preflight",
        lambda **kwargs: original_build_global_preflight(
            **{k: v for k, v in kwargs.items() if k != "effective_rules_artifact"},
            effective_rules_artifact={
                "selective_default": "direct",
                "rules": [
                    {"action": "VPN", "kind": "domain", "value": "example.com"},
                ],
            },
        ),
    )
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda **_: {
            "ok": False,
            "error_code": "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE",
            "message": "router DNS contract incomplete",
        },
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-selective-domain-aware-dnsmasq-fail",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "direct",
                    "rules": [
                        {"action": "VPN", "kind": "domain", "value": "example.com"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is False
    assert result["dataplane"]["error_code"] == "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"
    assert result["rollback"]["ok"] is True
    assert result["dataplane"]["details"]["dnsmasq_reconcile"]["ok"] is False


def test_apply_pipeline_selective_degraded_blocks_vpn_sets_and_fails_closed_for_vpn_default(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(
        dataplane_global_service,
        "DEFAULT_MIHOMO_ADAPTER",
        type(
            "_DegradedMihomoAdapter",
            (),
            {
                "health": lambda self: MihomoHealth(
                    runtime_state=MihomoRuntimeState.DEGRADED,
                    message="controller unavailable",
                    details={
                        "adapter": "fake",
                        "config": {
                            "redir_port": 5202,
                            "tproxy_port": 5203,
                            "tun_enabled": True,
                            "fwrouter_contours": {
                                "explicit_proxy": {"preserved": True},
                                "transparent_vpn": {
                                    "ready": False,
                                    "isolated_from_explicit_proxy": True,
                                    "redir_port": 5202,
                                    "tproxy_port": 5203,
                                    "transparent_tcp_listener_present": True,
                                    "transparent_udp_listener_present": True,
                                    "transparent_tcp_ready": False,
                                    "transparent_udp_ready": True,
                                },
                                "domain_selective": {
                                    "path_kind": "domain_aware",
                                    "ready": True,
                                    "uses_transparent_contour": True,
                                    "explicit_proxy_preserved": True,
                                },
                            },
                        },
                        "selectors": {
                            "vpn_global_exists": True,
                            "vpn_global_targets_count": 1,
                            "vpn_global_has_vpn_auto": True,
                            "vpn_global_now": "vpn-auto",
                            "vpn_auto_now": "DIRECT",
                        },
                        "transparent_runtime": {
                            "transparent_tcp_session_materialized": False,
                            "transparent_udp_session_materialized": False,
                        },
                    },
                )
            },
        )(),
    )
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: _live_mode_probe("selective", selective_default="vpn"),
    )
    monkeypatch.setattr(
        apply_service,
        "inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    monkeypatch.setattr(
        apply_service,
        "reconcile_dnsmasq_rules",
        lambda **_: {
            "ok": True,
            "router_dns_ipv4": ["192.168.0.1"],
            "message": "dnsmasq ready",
        },
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-selective-degraded",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "vpn",
            },
            "subjects": [],
            "extra": {
                "rules_effective": {
                    "selective_default": "vpn",
                    "rules": [
                        {"action": "VPN", "kind": "domain", "value": "example.com"},
                    ],
                }
            },
        },
    )

    assert result["ok"] is True
    assert result["enforcement_level"] == "global_selective_enforced"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["missing_runtime_requirements"]

    candidate_text = Path(result["manifest"]["paths"]["candidate_nft_path"]).read_text(encoding="utf-8")
    assert 'selective degraded block VPN IPv4' in candidate_text
    assert 'selective degraded default vpn blocked' in candidate_text
    assert 'drop comment "selective default vpn"' in candidate_text
    assert 'goto fwrouter_direct comment "selective degraded default direct"' not in candidate_text
    assert result["dataplane"]["details"]["active_mode_matches_intent"] is True


def test_apply_pipeline_fwrouter_subject_vpn_override_is_ignored_for_host_output(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: _live_mode_probe("direct"),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-fwrouter-host-vpn",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "direct",
                "applied_mode": "direct",
                "selective_default": "direct",
            },
                "subjects": [
                    {
                        "subject_id": "fwrouter:global",
                        "subject_type": "fwrouter",
                        "display_name": "FWRouter global traffic",
                        "desired_mode": "vpn",
                        "applied_mode": "vpn",
                        "runtime_state": "running",
                        "is_active": True,
                        "effective_state": {
                            "effective_mode": "vpn",
                            "mode_source": "admin_override",
                            "dataplane_path": "vpn",
                            "selected_server_id": None,
                            "selected_server_source": "global",
                            "runtime_enforcement": {},
                            "scoped_runtime": {},
                        },
                    }
                ],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is True
    candidate_text = Path(result["manifest"]["paths"]["candidate_nft_path"]).read_text(encoding="utf-8")
    protected_bypass = 'ip daddr @protected_ipv4 goto fwrouter_direct comment "host output to protected IPv4 always direct"'
    local_bypass = 'fib daddr type local goto fwrouter_direct comment "host output to local destination always direct"'
    management_bypass = 'meta l4proto tcp tcp sport { 22 } goto fwrouter_direct comment "management tcp output direct"'
    assert local_bypass in candidate_text
    assert protected_bypass in candidate_text
    assert management_bypass in candidate_text
    assert 'comment "fwrouter subject vpn override"' not in candidate_text
    assert 'goto fwrouter_direct comment "host output stays direct in global direct mode"' in candidate_text


def test_apply_pipeline_rollback_handles_missing_previous_table(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_failed_apply_result("verify")],
            "dataplane_rollback": [_success_rollback_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="missing-previous-table",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
    )

    assert result["ok"] is False
    assert result["stage"] == "verify"
    assert result["rollback"] is not None
    assert result["rollback"]["details"]["previous_table_state"] == "missing"


def test_apply_pipeline_vpn_verify_failure_rolls_back_and_keeps_state_unchanged(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_unverified_vpn_apply_result("missing")],
            "dataplane_rollback": [_success_rollback_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(
        dataplane_global_service,
        "DEFAULT_MIHOMO_ADAPTER",
        _ReadyMihomoAdapter(vpn_policy_installed=False),
    )
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("vpn"))

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-vpn-unverified",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "vpn",
                "applied_mode": "vpn",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is False
    assert result["stage"] == "verify"
    assert result["dataplane"]["error_code"] == "GLOBAL_VPN_VERIFY_FAILED"
    assert "vpn_udp_fail_closed_policy_unconfirmed" in result["missing_runtime_requirements"]
    assert result["rollback"] is not None
    assert result["rollback"]["ok"] is True
    assert sum(script_id == "dataplane_apply" for script_id, _args in fake_runner.calls) == 1
    assert sum(script_id == "dataplane_rollback" for script_id, _args in fake_runner.calls) == 1
    assert sum(script_id == "dataplane_check" for script_id, _args in fake_runner.calls) == 1
    assert not Path(result["manifest"]["paths"]["applied_manifest_path"]).exists()
    assert not Path(result["manifest"]["paths"]["current_manifest_path"]).exists()


def test_apply_pipeline_unverified_vpn_egress_remains_fail_closed(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_unverified_vpn_apply_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("vpn"))

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-vpn-policy-ready-egress-unverified",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "vpn",
                "applied_mode": "vpn",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is True
    assert result["enforcement_level"] == "global_vpn_fail_closed"
    assert result["traffic_enforcement_guaranteed"] is True
    applied_manifest = json.loads(
        Path(result["manifest"]["paths"]["applied_manifest_path"]).read_text(encoding="utf-8")
    )
    preflight = applied_manifest["global_preflight"]
    assert preflight["can_enforce_global_vpn"] is True
    assert preflight["vpn_policy_installed"] is True
    assert preflight["vpn_external_path_verified"] is False
    assert preflight["vpn_egress_ready"] is False
    assert preflight["vpn_egress_target_present"] is True
    assert applied_manifest["runtime_enforcement"]["enforcement_level"] == "global_vpn_fail_closed"
    assert sum(script_id == "dataplane_apply" for script_id, _args in fake_runner.calls) == 1
    assert sum(script_id == "dataplane_rollback" for script_id, _args in fake_runner.calls) == 0
    assert sum(script_id == "dataplane_check" for script_id, _args in fake_runner.calls) == 1


def test_global_vpn_apply_keeps_external_explicit_owner_independent(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    from fwrouter_api.services import external_connections_registry as registry
    from fwrouter_api.services import external_vpn, runtime_adapters, vpn_runtime_control

    ports = {"redir_port": 16080, "tproxy_port": 16081, "full_vpn_redir_port": 16082, "full_vpn_tproxy_port": 16083}
    vpn_id, explicit_id, system_id = "edge-vpn-link", "edge-explicit-link", "shared-edge"
    tcp_probes: list[int] = []

    def synthetic_tcp_probe(port: int) -> bool:
        tcp_probes.append(port)
        assert port == ports["redir_port"]
        return True

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("The synthetic role-isolation scenario must not call a live runtime")

    monkeypatch.setattr(modules_service, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dataplane_status_service, "probe_live_global_mode", unexpected_io)
    monkeypatch.setattr(dataplane_global_service, "_mihomo_health", lambda: MihomoHealth(
        runtime_state=MihomoRuntimeState.STOPPED,
    ))
    monkeypatch.setattr(dnsmasq_service, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(apply_service, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(apply_service, "reconcile_dnsmasq_rules", unexpected_io)
    monkeypatch.setattr(apply_service, "prime_runtime_read_models_async", lambda **_: False)
    monkeypatch.setattr(native_proof_service, "write_core_native_apply_receipt", lambda **_: False)
    monkeypatch.setattr(external_vpn, "_tcp_port_ready", synthetic_tcp_probe)
    monkeypatch.setattr(external_vpn, "urlopen", unexpected_io)
    monkeypatch.setattr(vpn_runtime_control, "urlopen", unexpected_io)
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: _live_mode_probe("vpn"))

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    vpn = registry.upsert_external_connection_record({
        "connection_id": vpn_id, "system_id": system_id, "label": "Synthetic transparent runtime",
        "connection_type": "external_vpn_module", "replacement_target": "mihomo", "enabled": True,
        "endpoints": {
            "tcp_redir_port": ports["redir_port"],
            "udp_tproxy_port": ports["tproxy_port"],
            "full_tcp_redir_port": ports["full_vpn_redir_port"],
            "full_udp_tproxy_port": ports["full_vpn_tproxy_port"],
        },
    })
    registry.upsert_external_connection_record({
        "connection_id": explicit_id, "system_id": system_id, "label": "Synthetic explicit runtime",
        "connection_type": "external_vpn_module", "replacement_target": "xray", "enabled": True,
        "endpoints": {"controller_url": "https://explicit.invalid/controller"},
    })
    explicit_row = registry.get_external_connection(explicit_id)
    explicit = runtime_adapters.active_explicit_client_runtime_adapter()
    assert explicit_row is not None and explicit_row["enabled"] is True
    assert vpn["system_id"] == explicit_row["system_id"] == system_id
    assert explicit["role"] == runtime_adapters.RUNTIME_ROLE_EXPLICIT_CLIENT
    assert explicit["adapter_id"] == "external_explicit_client_runtime"
    assert explicit["source"]["connection_id"] == explicit_id and explicit["source"]["system_id"] == system_id
    assert explicit["ready"] is True and explicit["lifecycle_mode"] == "external" and explicit["contour"] is None

    no_tproxy = _script_result("dataplane_check", returncode=1, stdout_payload={
        "ok": False, "operation": "check", "stage": "check", "adapter": "nft-owned-table",
        "error_code": "NFT_VPN_TPROXY_PORT_MISSING", "message": "VPN contour requires manifest tproxy_port.",
    })
    fake_runner = _FakeRunner({
        "dataplane_check": [_success_check_result(table_exists=False), no_tproxy],
        "dataplane_apply": [_unverified_vpn_apply_result(tproxy_port=ports["tproxy_port"])],
    })
    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=fake_runner))
    manifest_state = {
        "routing_global_state": {
            "desired_mode": "vpn", "applied_mode": "vpn", "selective_default": "direct", "server_mode": "auto",
        },
        "subjects": [],
        "extra": {"rules_effective": {"rules": []}},
    }
    first_job = _create_apply_job()
    result = run_apply_pipeline(
        job_id=str(first_job["job_id"]), reason="synthetic-role-apply", mode=ApplyMode.APPLY,
        input_data={"source": "pytest"}, manifest_state=manifest_state,
    )
    assert result["ok"] is True and result["stage"] == "verify" and result["rollback"] is None
    assert result["dataplane"]["details"]["vpn_tproxy_port"] == ports["tproxy_port"]
    assert result["enforcement_level"] == "global_vpn_fail_closed"
    paths = result["manifest"]["paths"]
    promoted = [
        Path(paths[key]) for key in (
            "current_manifest_path", "current_nft_path", "applied_manifest_path", "applied_nft_path",
            "last_good_manifest_path", "last_good_nft_path",
        )
    ]
    assert all(path.is_relative_to(tmp_path) for path in promoted)
    before_dry_run = {path: path.read_bytes() for path in promoted}
    applied = json.loads(before_dry_run[Path(paths["applied_manifest_path"])])
    preflight = applied["global_preflight"]
    vpn_source = preflight["vpn_adapter"]["source"]
    assert preflight["vpn_adapter"]["adapter"] == "external_vpn_module"
    assert vpn_source["connection_id"] == vpn_id and vpn_source["system_id"] == system_id
    for contour in (applied["vpn_contour"], preflight["vpn_contour"]):
        assert contour["source"] == vpn_source
        assert {key: contour[key] for key in ports} == ports
    assert applied["vpn_contour"]["required"] is True
    assert preflight["vpn_policy_installed"] is True and preflight["vpn_egress_target_present"] is True
    assert preflight["vpn_external_path_verified"] is False and preflight["vpn_egress_ready"] is False
    assert applied["runtime_enforcement"]["enforcement_level"] == "global_vpn_fail_closed"
    assert registry.get_external_connection(explicit_id) == explicit_row
    assert runtime_adapters.active_explicit_client_runtime_adapter() == explicit
    assert tcp_probes and set(tcp_probes) == {ports["redir_port"]}
    probes_before_disable = list(tcp_probes)

    disabled = registry.upsert_external_connection_record({**vpn, "enabled": False})
    assert disabled["enabled"] is False
    assert [row["connection_id"] for row in registry.list_external_connections(enabled_only=True)] == [explicit_id]
    second_job = create_job("apply_pipeline_test", lock_key="apply-pipeline-role-dry-run", requested_by="pytest")
    dry = run_apply_pipeline(
        job_id=str(second_job["job_id"]), reason="synthetic-role-dry-run", mode=ApplyMode.DRY_RUN,
        input_data={"source": "pytest"}, manifest_state=manifest_state,
    )
    assert dry["apply_id"] != result["apply_id"]
    assert dry["ok"] is False and dry["stage"] == "check" and dry["rollback"] is None
    assert dry["dataplane"]["operation"] == "check"
    assert dry["dataplane"]["error_code"] == "NFT_VPN_TPROXY_PORT_MISSING"
    dry_paths = dry["manifest"]["paths"]
    candidate_path = Path(dry_paths["candidate_manifest_path"])
    assert candidate_path.is_relative_to(tmp_path)
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    dry_preflight = candidate["global_preflight"]
    assert candidate["summary"]["global_mode"] == "vpn"
    assert candidate["vpn_contour"] == {"required": True}
    assert dry_preflight["vpn_contour"] == {}
    assert dry_preflight["vpn_adapter"] == {"adapter": "mihomo", "source": {"kind": "managed", "module": "mihomo"}}
    assert candidate["dataplane_profile"]["vpn_routing_contract"] is None
    assert dry_preflight["vpn_egress_target_present"] is False and dry_preflight["vpn_egress_ready"] is False
    assert dry_preflight["vpn_external_path_verified"] is False
    candidate_nft_path = Path(dry_paths["candidate_nft_path"])
    assert candidate_nft_path.is_relative_to(tmp_path)
    candidate_nft = candidate_nft_path.read_text(encoding="utf-8")
    assert all(f" to :{port} " not in candidate_nft for port in ports.values())
    assert tcp_probes == probes_before_disable
    assert registry.get_external_connection(explicit_id) == explicit_row
    assert runtime_adapters.active_explicit_client_runtime_adapter() == explicit
    assert {path: path.read_bytes() for path in promoted} == before_dry_run
    assert [script_id for script_id, _ in fake_runner.calls] == [
        "dataplane_check", "dataplane_apply", "dataplane_check",
    ]
    with db_session() as connection:
        statuses = dict(connection.execute(
            "SELECT apply_id, status FROM apply_versions WHERE apply_id IN (?, ?)",
            (result["apply_id"], dry["apply_id"]),
        ).fetchall())
    assert statuses == {result["apply_id"]: "applied", dry["apply_id"]: "generated"}


def test_apply_pipeline_detects_live_mode_mismatch_and_rolls_back(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [_success_vpn_apply_result("missing")],
            "dataplane_rollback": [_success_rollback_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: _live_mode_probe("direct"),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="apply-global-vpn-live-mismatch",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
        manifest_state={
            "routing_global_state": {
                "desired_mode": "vpn",
                "applied_mode": "vpn",
                "selective_default": "direct",
            },
            "subjects": [],
            "extra": {"rules_effective": {"rules": []}},
        },
    )

    assert result["ok"] is False
    assert result["stage"] == "verify"
    assert result["dataplane"]["error_code"] == "ACTIVE_DATAPLANE_MODE_MISMATCH"
    assert result["rollback"] is not None
    assert result["rollback"]["ok"] is True
    assert sum(script_id == "dataplane_apply" for script_id, _args in fake_runner.calls) == 1
    assert sum(script_id == "dataplane_rollback" for script_id, _args in fake_runner.calls) == 1
    assert sum(script_id == "dataplane_check" for script_id, _args in fake_runner.calls) == 1
    assert not Path(result["manifest"]["paths"]["applied_manifest_path"]).exists()
    assert not Path(result["manifest"]["paths"]["current_manifest_path"]).exists()


@pytest.mark.parametrize("partial_bytes", [True, False])
def test_apply_pipeline_timeout_returns_failed_without_promotion(
    monkeypatch,
    partial_bytes,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _configure_optional_vpn_for_apply()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=False)],
            "dataplane_apply": [
                ScriptResult(
                    script_id="dataplane_apply",
                    argv=("dataplane_apply",),
                    returncode=124,
                    stdout=b'{"ok":true}' if partial_bytes else "",
                    stderr=b"private partial output" if partial_bytes else "Command timed out after 20 seconds.",
                    duration_seconds=20.0,
                )
            ],
            "dataplane_rollback": [_success_rollback_result("missing")],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="timed-out-apply",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
    )

    assert result["ok"] is False
    assert result["dataplane"]["error_code"] == "DATAPLANE_APPLY_TIMEOUT"
    assert "private partial output" not in json.dumps(result)
    assert result["rollback"]["ok"] is True
    assert not Path(result["manifest"]["paths"]["applied_manifest_path"]).exists()


def test_apply_pipeline_reports_rollback_failure_without_broad_reset(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner(
        {
            "dataplane_check": [_success_check_result(table_exists=True)],
            "dataplane_apply": [_failed_apply_result("apply")],
            "dataplane_rollback": [_failed_rollback_result()],
        }
    )
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="rollback-failure",
        mode=ApplyMode.APPLY,
        input_data={"source": "pytest"},
    )

    assert result["ok"] is False
    assert result["rollback"] is not None
    assert result["rollback"]["ok"] is False
    assert result["rollback"]["error_code"] == "NFT_ROLLBACK_RESTORE_FAILED"

    with db_session() as connection:
        row = connection.execute(
            "SELECT status FROM apply_versions WHERE apply_id = ?",
            (result["apply_id"],),
        ).fetchone()

    assert row is not None
    assert row["status"] == "failed"


def test_apply_pipeline_result_exposes_owned_table_enforcement(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_vpn_module()
    job = _create_apply_job()
    fake_runner = _FakeRunner({"dataplane_check": [_success_check_result()]})
    monkeypatch.setattr(
        apply_service,
        "DEFAULT_DATAPLANE_ADAPTER",
        NftOwnedTableAdapter(runner=fake_runner),
    )

    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="capability-contract",
        mode=ApplyMode.DRY_RUN,
        input_data={"source": "pytest"},
    )

    assert result["enforcement_level"] == "owned_table_ready"
    assert result["dataplane_capability"] == "nft_owned_table"
    assert result["traffic_enforcement_guaranteed"] is False


def test_global_mode_hot_swap_rejects_owned_table_repair_before_chain_optimization(tmp_path):
    from fwrouter_api.services.apply_hot_swap import _global_mode_hot_swap_context

    candidate = tmp_path / "candidate.nft"
    table = ('table inet fwrouter_v2 {\n    chain fwrouter_classify {\n'
             '        goto fwrouter_direct comment "global direct v1"\n    }\n'
             '    chain output {\n        return\n    }\n}\n')
    candidate.write_text(table)
    applied = tmp_path / "applied.nft"
    arguments = dict(manifest={"routing_global_state": {"desired_mode": "direct"}},
                     check_details={"table_exists": True, "required_chains": dict.fromkeys(REQUIRED_CHAINS, True)},
                     preflight={"can_enforce_global_direct": True}, candidate_path=str(candidate))
    assert _global_mode_hot_swap_context(input_data={"intent": "set_global_mode"}, **arguments) is None
    applied.write_text(table.replace("        return", "        drop"))
    assert _global_mode_hot_swap_context(input_data={"intent": "set_global_mode"}, **arguments) is None
    applied.write_text(table.replace("goto fwrouter_direct", "goto fwrouter_vpn_full"))
    assert _global_mode_hot_swap_context(input_data={"intent": "set_global_mode"}, **arguments) is not None
    assert _global_mode_hot_swap_context(
        input_data={"intent": "set_global_mode", "repair_owned_table": True}, **arguments,
    ) is None


@pytest.mark.parametrize("case", ["match", "prefix", "wrong-address", "no-source", "missing-subject"])
def test_split_scoped_recovery_rolls_back_incomplete_policy(monkeypatch, tmp_path, isolated_host_observations, case):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(native_proof_service, "write_core_native_apply_receipt", lambda **_: False)
    runner = _FakeRunner({
        "dataplane_check": [_success_check_result(table_exists=True)],
        "dataplane_apply": [_success_apply_result("present")],
        "dataplane_rollback": [_success_rollback_result("present")],
    })
    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=runner))
    match = case == "match"
    ident = "lan:xx" if case == "prefix" else "lan:x"
    source = {"wrong-address": "ip saddr 192.0.2.11 ", "no-source": ""}.get(case, "ip saddr 192.0.2.10 ")
    subject = {
        "subject_id": "lan:x", "subject_type": "lan", "display_name": "LAN", "desired_mode": "direct",
        "applied_mode": "direct", "runtime_state": "active", "is_active": True, "detail": {"ip_address": "192.0.2.10"},
        "effective_state": {
            "effective_mode": "direct", "mode_source": "admin_locked", "dataplane_path": "direct",
            "selected_server_id": None, "selected_server_source": "direct", "runtime_enforcement": {},
            "scoped_runtime": {"status": "applied", "eligible": True, "applied": True, "matcher": {
                "family": "ipv4", "nft_expr": "ip saddr", "value": "192.0.2.10",
            }},
        },
    }
    monkeypatch.setattr(apply_service, "probe_live_global_mode", lambda: {
        **_live_mode_probe("direct"), "raw_chain": f'{source}goto fwrouter_direct comment "scoped direct override: {ident}"',
    })
    result = run_apply_pipeline(
        job_id=str(job["job_id"]), reason="restore_scoped_rules", mode=ApplyMode.APPLY,
        input_data={"restore_scoped_rules": {"lan:x": "direct"}},
        manifest_state={"routing_global_state": {
            "desired_mode": "direct", "applied_mode": "direct", "selective_default": "direct", "server_mode": "auto",
        }, "subjects": [] if case == "missing-subject" else [subject]},
    )
    assert result["ok"] is match
    if not match:
        assert result["dataplane"]["error_code"] == "SCOPED_RECOVERY_VERIFY_FAILED"
        assert result["rollback"]["ok"] is True
    else:
        assert result["rollback"] is None


@pytest.mark.parametrize("failure", ["disk", "timeout", "decode"])
def test_split_dataplane_diagnostics_cannot_interrupt_rollback(monkeypatch, tmp_path, isolated_host_observations, failure):
    from fwrouter_api.adapters import dataplane

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = _create_apply_job()
    monkeypatch.setattr(dataplane_status_service, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(dataplane, "build_runtime_enforcement_state",
                        lambda: (_ for _ in ()).throw(RuntimeError("optional observation unavailable")))

    class Runner(_FakeRunner):
        def run(self, script_id, **kwargs):
            if script_id == "dataplane_apply" and failure == "decode":
                self.calls.append((script_id, []))
                raise UnicodeError("private diagnostic")
            return super().run(script_id, **kwargs)

    runner = Runner({
        "dataplane_check": [_success_check_result(table_exists=True)],
        "dataplane_apply": [_success_apply_result("present") if failure != "timeout" else
                            ScriptResult("dataplane_apply", (), 124, b"partial", b"private diagnostic")],
        "dataplane_rollback": [_success_rollback_result("present")],
    })

    def record(_job_id, name, text):
        if not name.startswith("dataplane/check"):
            raise OSError("private diagnostic")

    monkeypatch.setattr(dataplane, "write_job_text_artifact", record)
    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=runner))
    result = run_apply_pipeline(
        job_id=str(job["job_id"]), reason="diagnostics", mode=ApplyMode.APPLY, input_data={"source": "pytest"},
    )
    assert result["ok"] is False
    assert result["dataplane"]["error_code"] == {
        "disk": "DATAPLANE_DIAGNOSTICS_UNAVAILABLE", "timeout": "DATAPLANE_APPLY_TIMEOUT",
        "decode": "NFT_NOT_AVAILABLE",
    }[failure]
    assert [name for name, _ in runner.calls] == ["dataplane_check", "dataplane_apply", "dataplane_rollback"]
    assert result["rollback"]["ok"] is True
    assert result["rollback"]["details"]["diagnostics_unavailable"] is True
    assert "private diagnostic" not in json.dumps(result)
    assert not Path(result["manifest"]["paths"]["applied_manifest_path"]).exists()


def test_split_fast_subject_uses_own_terminal_and_actual_global_mode(monkeypatch):
    from fwrouter_api.services import apply_hot_swap

    context = {"subject_id": "lan:x", "target_mode": "direct"}
    chain = 'goto fwrouter_direct comment "global direct v1"'
    monkeypatch.setattr(apply_hot_swap, "_probe_live_global_mode_uncached", lambda: {
        "ok": True, "raw_chain": chain, "mode": "direct", "selective_default": None,
    })
    verify = apply_hot_swap._verify_fast_subject_apply
    assert verify(context)["ok"]
    chain += '\ngoto fwrouter_vpn_full comment "scoped vpn override: lan:xx"'
    assert verify(context)["ok"]
    assert not verify({**context, "target_mode": "vpn"})["ok"]
    terminal = '\ndrop comment "scoped selective degraded default vpn blocked: lan:x"'
    chain += terminal
    assert not verify(context)["ok"]
    context.update(target_mode="selective", selective_default="vpn")
    branches = (
        'goto fwrouter_direct comment "scoped selective direct IPv4: lan:x"\n'
        'goto fwrouter_direct comment "scoped selective dns direct IPv4: lan:x"\n'
        'drop comment "scoped selective degraded block VPN IPv4: lan:x"'
    )
    chain = branches + terminal
    assert not verify(context)["ok"]
    chain = branches + '\ndrop comment "scoped selective degraded block DNS VPN IPv4: lan:x"' + terminal
    assert verify(context)["ok"]
    assert not verify({**context, "selective_default": "direct"})["ok"]
    chain = chain.replace("blocked: lan:x", "blocked: lan:xx")
    assert not verify(context)["ok"]


@pytest.mark.parametrize("failure", ["wrong-action", "timeout"])
def test_split_hot_swap_cannot_confirm_wrong_verdict_or_timed_out_write(monkeypatch, tmp_path, failure):
    from fwrouter_api.services import apply_hot_swap

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    rule = 'goto fwrouter_direct comment "global direct v1"'

    def run(argv, **kwargs):
        assert kwargs["timeout"] > 0
        if argv[1] == "-f" and failure == "timeout":
            raise apply_hot_swap.subprocess.TimeoutExpired(argv, 10, output=b"partial")
        return apply_hot_swap.subprocess.CompletedProcess(argv, 0, rule.replace("direct comment", "vpn_full comment"), "")

    monkeypatch.setattr(apply_hot_swap.subprocess, "run", run)
    result = apply_hot_swap._apply_global_mode_hot_swap(context={"rules": [rule]}, plan=None, check_details={})
    assert not result.ok
    assert result.details["stage"] == ("apply" if failure == "timeout" else "verify")
    assert not list(tmp_path.glob("fwrouter-global-hot-swap-*.nft"))

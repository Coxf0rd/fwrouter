import hashlib
import json
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from fwrouter_api.services import apply_orchestrator as orchestrator
from fwrouter_api.services import apply_orchestrator_dispatch as dispatch
from fwrouter_api.services import apply_orchestrator_public as public_api
from fwrouter_api.services import apply_orchestrator_server_handlers as server_handlers
from fwrouter_api.services import rules, rules_state
from fwrouter_api.services.apply_orchestrator import _commit_manual_rules_apply
from fwrouter_api.services.apply_orchestrator_rules_handlers import _execute_apply_manual_rules
from fwrouter_api.services import apply_orchestrator_rules_handlers as rules_handlers
from fwrouter_api.services.rules import validate_manual_rules


def test_apply_orchestrator_preserves_explicit_facade_exports():
    expected_private_runtime_attrs = {
        "INTENT_APPLY_MANUAL_RULES",
        "INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE",
        "INTENT_CLEAR_SUBJECT_USER_MODE",
        "INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME",
        "INTENT_SET_GLOBAL_MODE",
        "INTENT_SET_GLOBAL_SERVER_MODE",
        "INTENT_SET_SELECTIVE_DEFAULT",
        "INTENT_SET_SUBJECT_ADMIN_MODE",
        "INTENT_SET_SUBJECT_SERVER_OVERRIDE",
        "INTENT_SET_SUBJECT_USER_MODE",
        "JOB_TYPE_APPLY_MUTATION",
        "LOCK_APPLY",
        "LOCK_RULES",
        "LOCK_RULES_APPLY",
        "GLOBAL_ROUTING_DRIFT_CODE",
        "GLOBAL_ARTIFACT_DRIFT_CODE",
        "LIVE_DATAPLANE_ARTIFACT_DRIFT_CODE",
        "DEFAULT_MIHOMO_ADAPTER",
        "_build_failure_result",
        "_current_routing_drift",
        "_run_pipeline_for_state",
        "external_vpn_mihomo_reconcile_skip",
        "get_default_job_manager",
        "reconcile_mihomo_runtime",
        "write_operational_log",
        "write_technical_log",
    }
    expected_public_star_exports = {
        "ADMIN_MODES_BY_SUBJECT_TYPE", "Any", "ApplyMode", "ApplyOrchestrator",
        "DEFAULT_MIHOMO_ADAPTER", "GLOBAL_ARTIFACT_DRIFT_CODE", "GLOBAL_ROUTING_DRIFT_CODE",
        "INTENT_APPLY_MANUAL_RULES", "INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE",
        "INTENT_CLEAR_SUBJECT_USER_MODE", "INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME",
        "INTENT_SET_GLOBAL_MODE", "INTENT_SET_GLOBAL_SERVER_MODE", "INTENT_SET_SELECTIVE_DEFAULT",
        "INTENT_SET_SUBJECT_ADMIN_MODE", "INTENT_SET_SUBJECT_SERVER_OVERRIDE",
        "INTENT_SET_SUBJECT_USER_MODE", "JOB_TYPE_APPLY_MUTATION", "JobLockConflictError",
        "LIVE_DATAPLANE_ARTIFACT_DRIFT_CODE", "LOCK_APPLY", "LOCK_RULES", "LOCK_RULES_APPLY",
        "SERVER_OVERRIDE_SUBJECT_TYPES", "USER_MODES", "USER_OVERRIDE_TTL_DAYS",
        "VIRTUAL_XRAY_VPN_AUTO_SERVER_ID", "applied_nft_markers_match_live",
        "apply_global_mode_immediately", "apply_manual_rules", "build_runtime_enforcement_state",
        "clear_subject_server_override", "clear_subject_user_mode", "effective_rules_with_selective_default",
        "enrich_subject_with_effective_state", "ensure_routing_global_state", "execute_apply_mutation",
        "explicit_external_client_allows_virtual_vpn_auto", "explicit_external_client_runtime_binding",
        "external_vpn_mihomo_reconcile_skip", "finalize_manual_rules_apply", "get_core_bypass_state",
        "get_dataplane_capability", "get_default_job_manager", "get_job", "get_manual_rules_texts",
        "get_routing_global_state", "get_routing_snapshot", "get_server", "get_subject",
        "get_subject_server_override", "get_subject_with_effective_state",
        "is_explicit_external_client_subject_type", "list_subjects", "load_precompiled_global_mode_profile",
        "mark_rules_job_failed", "mark_rules_job_running",
        "materialize_explicit_external_client_runtime_bindings", "materialize_precompiled_manifest",
        "materialize_xray_runtime_bindings", "mihomo_runtime_satisfies_routing",
        "prepare_manual_rules_candidate", "probe_live_global_mode", "read_applied_manifest",
        "read_effective_rules_artifact", "reconcile_current_routing_if_drift", "reconcile_mihomo_runtime",
        "reconcile_mihomo_selective_default_fast", "repair_global_direct_runtime",
        "repair_global_direct_runtime_sync", "run_apply_mutation", "run_apply_pipeline", "set_global_mode",
        "set_selective_default", "set_subject_admin_mode", "set_subject_mode",
        "set_subject_server_override", "set_subject_user_mode", "subject_follows_global_mode",
        "subject_selector_name", "submit_apply_mutation", "sync_active_selective_default", "touch_job_running",
        "update_subject_server_override_apply_status", "validate_global_mode_request", "validate_manual_rules",
        "write_operational_log", "write_technical_log",
    }

    namespace: dict[str, object] = {}
    exec("from fwrouter_api.services.apply_orchestrator import *", namespace)

    assert set(orchestrator.__all__) == expected_public_star_exports
    assert set(namespace) - {"__builtins__"} == expected_public_star_exports
    assert all(hasattr(orchestrator, name) for name in expected_private_runtime_attrs)
    assert orchestrator.ApplyOrchestrator is public_api.ApplyOrchestrator
    assert orchestrator.set_global_mode is public_api.set_global_mode


def test_apply_implementation_has_no_reverse_facade_imports():
    services = Path(__file__).parents[1] / "fwrouter_api" / "services"
    modules = sorted(services.glob("apply_orchestrator*.py"))

    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (
                    node.module == "fwrouter_api.services"
                    and any(alias.name == "apply_orchestrator" for alias in node.names)
                ), path.name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "_facade_attr", path.name
                if path.name != "apply_orchestrator.py":
                    assert node.func.id != "attribute_alias_view", path.name
            if path.name != "apply_orchestrator.py":
                if isinstance(node, ast.Name):
                    assert node.id != "orchestrator", path.name
                if isinstance(node, ast.ImportFrom):
                    assert node.module != "fwrouter_api.services.module_attribute_aliases", path.name


def test_legacy_facade_patch_reaches_dispatch_and_restores(monkeypatch):
    original_builder = dispatch._build_failure_result
    original_logger = dispatch._log_mutation_result
    logged = []

    def patched_builder(**kwargs):
        return {
            **kwargs,
            "ok": False,
            "code": "PATCHED_DISPATCH",
            "message": "patched through the compatibility facade",
        }

    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "_build_failure_result", patched_builder)
        patch.setattr(orchestrator, "_log_mutation_result", logged.append)
        result = dispatch.execute_apply_mutation(
            {"job_id": "job-1", "requested_by": "test", "input": {"intent": "unsupported"}}
        )

        assert result["mutation"]["code"] == "PATCHED_DISPATCH"
        assert logged == [result["mutation"]]

    assert dispatch._build_failure_result is original_builder
    assert dispatch._log_mutation_result is original_logger


def test_subject_server_override_reconciles_missing_selector(monkeypatch):
    subject_id = "subject-1"
    server_id = "server-1"
    subject = {"subject_id": subject_id, "subject_type": "lan_client", "desired_mode": "vpn"}
    switches = iter((
        {"ok": False, "error_code": "MIHOMO_SELECTOR_NOT_FOUND"},
        {"ok": True},
    ))
    reconciles: list[tuple[dict[str, object], str]] = []

    monkeypatch.setattr(orchestrator, "get_subject_server_override", lambda _subject_id: None)
    monkeypatch.setattr(orchestrator, "get_subject", lambda _subject_id: subject)
    monkeypatch.setattr(orchestrator, "_validate_subject_server_override_request", lambda *_args: None)
    monkeypatch.setattr(orchestrator, "set_subject_server_override", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(orchestrator, "get_routing_snapshot", lambda: {"desired_mode": "vpn"})
    monkeypatch.setattr(server_handlers, "_subject_needs_mihomo_selector_from_committed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(server_handlers, "_switch_subject_mihomo_selector", lambda *_args: next(switches))
    monkeypatch.setattr(orchestrator, "external_vpn_mihomo_reconcile_skip", lambda: None)

    def reconcile(*, routing: dict[str, object], job_id: str) -> dict[str, object]:
        reconciles.append((routing, job_id))
        return {"ok": True, "reconcile_id": "reconcile-1"}

    monkeypatch.setattr(orchestrator, "reconcile_mihomo_runtime", reconcile)
    monkeypatch.setattr(orchestrator, "update_subject_server_override_apply_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(orchestrator, "get_subject_with_effective_state", lambda _subject_id: subject)
    monkeypatch.setattr(orchestrator, "_build_success_result", lambda **kwargs: {"ok": True, **kwargs})

    result = server_handlers._execute_set_subject_server_override(
        {"job_id": "job-1", "requested_by": "test"},
        {"subject_id": subject_id, "server_id": server_id, "actor_scope": "admin"},
    )

    assert result["ok"] is True
    assert reconciles == [({"desired_mode": "vpn"}, "job-1")]
    assert result["details"]["mihomo_reconcile"]["reconcile_id"] == "reconcile-1"


def test_commit_manual_rules_apply_passes_manual_active_text(monkeypatch):
    captured: dict[str, object] = {}

    def fake_finalize_manual_rules_apply(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.finalize_manual_rules_apply",
        fake_finalize_manual_rules_apply,
    )

    result = _commit_manual_rules_apply(
        job_id="job-1",
        draft_text="VPN .facebook.com\n",
        effective_artifact={"rules": []},
        runtime_enforcement={"enforcement_level": "global_selective_enforced"},
    )

    assert result == {"ok": True}
    assert captured == {
        "job_id": "job-1",
        "manual_active_text": "VPN .facebook.com\n",
        "effective_artifact": {"rules": []},
        "runtime_enforcement": {"enforcement_level": "global_selective_enforced"},
        "audit_change": None,
    }


@pytest.fixture
def pinned_manual_draft(monkeypatch, tmp_path, request):
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import initialize_database

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    files = rules.get_manual_rules_texts()
    files["draft_path"].parent.mkdir(parents=True, exist_ok=True)
    draft = getattr(request, "param", "VPN new.example\n")
    if draft is not None:
        files["draft_path"].write_text(draft, encoding="utf-8")
    files["active_path"].write_text("DIRECT old.example\n", encoding="utf-8")
    return {"draft_version": rules.get_manual_rules_texts()["draft_version"]}, draft or ""


@pytest.mark.parametrize("pinned_manual_draft", ["VPN new.example\n", "", None], indirect=True)
def test_manual_rules_apply_audit_counts_prior_rules(monkeypatch, pinned_manual_draft):
    payload, expected = pinned_manual_draft
    previous_active_text = "DIRECT old.example\n"
    captured: dict[str, object] = {}

    monkeypatch.setattr(orchestrator, "mark_rules_job_running", lambda **_kwargs: None)
    monkeypatch.setattr("fwrouter_api.services.rules_compile.build_runtime_enforcement_state", lambda: {})
    monkeypatch.setattr(rules, "write_rules_candidate", lambda **_kwargs: {})
    # The worker reads once via the orchestrator; the compiler must consume that same snapshot.
    monkeypatch.setattr(rules, "get_manual_rules_texts", lambda: pytest.fail("second candidate read"))
    monkeypatch.setattr(orchestrator, "get_routing_snapshot", lambda: {})
    monkeypatch.setattr(orchestrator, "_load_subjects_with_overrides", lambda **_kwargs: [])
    monkeypatch.setattr(orchestrator, "_load_user_override_map", lambda: {})
    monkeypatch.setattr(orchestrator, "_load_server_override_map", lambda: {})
    monkeypatch.setattr(orchestrator, "_run_pipeline_for_state", lambda **_kwargs: {
        "ok": True,
        "dataplane_capability": "nft_owned_table",
        "enforcement_level": "owned_table_ready",
        "traffic_enforcement_guaranteed": True,
        "supported_modes": {"direct": True, "vpn": True},
        "missing_runtime_requirements": [],
        "apply_id": "apply-1",
    })

    def capture_commit(**kwargs):
        captured.update(kwargs)
        return {"state": "active", "active_text": kwargs["draft_text"]}

    monkeypatch.setattr(orchestrator, "_commit_manual_rules_apply", capture_commit)
    monkeypatch.setattr(orchestrator, "_sync_subject_server_override_statuses", lambda _subjects: None)
    monkeypatch.setattr(orchestrator, "_build_success_result", lambda **kwargs: {
        "ok": True,
        "details": kwargs["details"],
    })

    result = _execute_apply_manual_rules(
        {"job_id": "job-1", "requested_by": "pytest:manual-apply"},
        payload,
    )

    assert result["ok"] is True
    assert captured["draft_text"] == expected
    assert orchestrator.validate_manual_rules(previous_active_text)["valid"] is True
    audit = captured["audit_change"]
    assert audit["requested_by"] == "pytest:manual-apply"
    assert audit["previous_value"] == {
        "sha256": hashlib.sha256(previous_active_text.encode("utf-8")).hexdigest(),
        "rule_count": 1,
    }
    assert audit["new_value"]["rule_count"] == (1 if expected else 0)


def test_manual_rules_persistence_failure_does_not_mask_original_exception(monkeypatch, pinned_manual_draft):
    monkeypatch.setattr(orchestrator, "mark_rules_job_running", lambda **_kwargs: None)
    monkeypatch.setattr(rules_handlers, "_execute_apply_manual_rules_running",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("renderer root cause")))
    monkeypatch.setattr(orchestrator, "_persist_rules_error",
                        lambda **_kwargs: (_ for _ in ()).throw(OSError("projection unavailable")))
    with pytest.raises(RuntimeError, match="renderer root cause"):
        _execute_apply_manual_rules({"job_id": "job-failed", "requested_by": "pytest"}, pinned_manual_draft[0])


def test_mark_rules_job_success_forwards_audit_change_without_mutating_it(monkeypatch):
    captured: list[dict[str, object]] = []
    audit_change = {
        "changed": True,
        "requested_by": "pytest:manual-apply",
        "previous_value": {"sha256": "prior-hash", "rule_count": 1},
        "new_value": {"sha256": "next-hash", "rule_count": 1},
    }

    def fake_mark_rules_job_success(**kwargs):
        captured.append(kwargs)
        return {"status": "success"}

    monkeypatch.setattr(rules_state, "mark_rules_job_success", fake_mark_rules_job_success)
    assert rules.mark_rules_job_success(
        job_id="job-1", update_type="manual_apply", audit_change=audit_change,
    ) == {"status": "success"}
    assert rules.mark_rules_job_success(job_id="job-2", update_type="manual_apply") == {
        "status": "success",
    }
    assert captured == [
        {"job_id": "job-1", "update_type": "manual_apply", "audit_change": audit_change},
        {"job_id": "job-2", "update_type": "manual_apply", "audit_change": None},
    ]
    assert captured[0]["audit_change"] is audit_change


def test_generic_server_mode_holds_shared_owner_across_native_and_commit(monkeypatch):
    """Generic mode apply must not interleave the fixed owner between native effect and commit."""
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET desired_mode='direct', applied_mode='direct',
               apply_state='clean', server_mode='auto' WHERE id=1"""
        )
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('vpn', 'enabled', 'managed', 'running', 'clean')
               ON CONFLICT(module_name) DO UPDATE SET desired_state='enabled', lifecycle_mode='managed'"""
        )
    phases = []

    def owned_phase(name, value):
        assert xray_writer_guard_is_held(), name
        phases.append(name)
        return value

    monkeypatch.setattr(orchestrator, "_current_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(orchestrator, "_applied_manifest_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(orchestrator, "validate_global_mode_request", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(orchestrator, "touch_job_running", lambda *args: None)
    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply",
                        lambda **kwargs: owned_phase("generation", {"ok": True}))
    monkeypatch.setattr(orchestrator, "_load_user_override_map", lambda: {})
    monkeypatch.setattr(orchestrator, "_load_server_override_map", lambda: {})
    monkeypatch.setattr(orchestrator, "_load_subjects_with_overrides", lambda **kwargs: [])
    monkeypatch.setattr(orchestrator, "_run_pipeline_for_state",
                        lambda **kwargs: owned_phase("native_effect", {"ok": True, "apply_id": None}))
    real_commit = orchestrator._commit_global_server_mode

    def commit(**kwargs):
        owned_phase("commit", None)
        return real_commit(**kwargs)

    monkeypatch.setattr(orchestrator, "_commit_global_server_mode", commit)
    monkeypatch.setattr(orchestrator, "_build_success_result", lambda **kwargs: {"ok": True, **kwargs})
    result = handlers._execute_set_global_server_mode(
        {"job_id": "synthetic-generic-fixed", "requested_by": "pytest"}, {"server_mode": "fixed"},
    )
    assert result["ok"] is True
    assert phases == ["generation", "native_effect", "commit"]
    assert xray_writer_guard_is_held() is False
    with db_session() as connection:
        row = connection.execute("SELECT server_mode FROM routing_global_state WHERE id=1").fetchone()
    assert row["server_mode"] == "fixed"


def test_core_only_direct_server_mode_skips_mihomo_reconcile_and_keeps_core_apply(monkeypatch):
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET desired_mode='direct', applied_mode='direct',
               apply_state='clean', server_mode='auto' WHERE id=1"""
        )
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM subjects")
        connection.execute("DELETE FROM servers")

    phases: list[str] = []
    monkeypatch.setattr(handlers, "get_routing_snapshot", lambda: {
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
        "server_mode": "auto", "desired_fixed_server_id": None,
        "applied_fixed_server_id": None, "active_auto_server_id": None,
    })
    monkeypatch.setattr(handlers, "_current_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(handlers, "_applied_manifest_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(handlers, "validate_global_mode_request", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(handlers, "touch_job_running", lambda *args: None)

    def forbidden_reconcile(**kwargs):
        raise AssertionError("a clean Core-only DIRECT operation must not require Mihomo")

    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply", forbidden_reconcile)
    monkeypatch.setattr(handlers, "_load_user_override_map", lambda: {})
    monkeypatch.setattr(handlers, "_load_server_override_map", lambda: {})
    monkeypatch.setattr(handlers, "_load_subjects_with_overrides", lambda **kwargs: [])

    def apply(**kwargs):
        assert xray_writer_guard_is_held()
        phases.append("core_apply")
        return {"ok": True, "apply_id": "core-apply", "dataplane": {}}

    monkeypatch.setattr(handlers, "_run_pipeline_for_state", apply)
    monkeypatch.setattr(handlers, "_commit_global_server_mode", lambda **kwargs: phases.append("commit") or {"server_mode": "fixed"})
    monkeypatch.setattr(handlers, "_sync_subject_server_override_statuses", lambda subjects: None)
    monkeypatch.setattr(handlers, "_build_success_result", lambda **kwargs: {"ok": True, **kwargs})

    result = handlers._execute_set_global_server_mode(
        {"job_id": "synthetic-core-only-fixed", "requested_by": "pytest"},
        {"server_mode": "fixed"},
    )

    assert result["ok"] is True
    assert phases == ["core_apply", "commit"]


def _seed_clean_direct_server_mode_intent() -> None:
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET desired_mode='direct', applied_mode='direct',
               apply_state='clean', server_mode='auto' WHERE id=1"""
        )
        connection.execute("DELETE FROM modules WHERE module_name='vpn'")
        connection.execute("DELETE FROM modules WHERE module_name='xray'")
        connection.execute("DELETE FROM subjects")
        connection.execute("DELETE FROM servers")


@pytest.mark.parametrize(
    ("rule", "default", "requires_vpn", "path_kind", "dns_ready"),
    [
        pytest.param("DIRECT 192.0.2.0/24", "direct", False, "ip_only", False, id="direct-only"),
        pytest.param("VPN 198.51.100.0/24", "direct", True, "ip_only", False, id="vpn-cidr"),
        pytest.param("DIRECT 192.0.2.0/24", "vpn", True, "ip_only", False, id="vpn-default"),
        pytest.param("DIRECT scoped.example", "direct", False, "domain_aware", False, id="domain-without-dns"),
        pytest.param("DIRECT scoped.example", "direct", False, "domain_aware", True, id="direct-domain-with-dns"),
        pytest.param("VPN scoped.example", "direct", True, "domain_aware", True, id="vpn-domain-with-dns"),
    ],
)
def test_core_only_selective_preflight_does_not_authorize_mode_commit(
    monkeypatch, tmp_path, isolated_host_observations, rule, default, requires_vpn, path_kind, dns_ready,
):
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services import apply_orchestrator_results as results
    from fwrouter_api.services import dataplane_global, dnsmasq, external_vpn, mihomo_config_status
    from fwrouter_api.services.action_contract import build_job_action_response
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET selective_default=? WHERE id=1", (default,))
        selection = read_selection_fence(connection)

    validated = validate_manual_rules(rule)
    assert validated["valid"] is True
    artifact = {"selective_default": default, "rules": validated["rules"]}
    monkeypatch.setattr("fwrouter_api.services.modules.MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(dataplane_global, "read_effective_rules_artifact", lambda: artifact)
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": dns_ready})
    monkeypatch.setattr(mihomo_config_status, "_resolved_base_config_path", lambda: str(tmp_path / "config.yaml"))
    monkeypatch.setattr(mihomo_config_status, "_resolved_candidate_config_path", lambda: str(tmp_path / "next.yaml"))
    for name in ("_current_routing_drift", "_applied_manifest_routing_drift"):
        monkeypatch.setattr(handlers, name, lambda **kwargs: {"detected": False})
    monkeypatch.setattr(handlers, "touch_job_running", lambda job_id: None)
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
    })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")

    validations = []
    reconciles = []
    reconcile = handlers._reconcile_vpn_runtime_for_apply

    def observe_validation(mode, *, routing):
        assert xray_writer_guard_is_held()
        assert mode == routing["desired_mode"] == "selective"
        assert routing["selective_default"] == default
        validation = dataplane_global.validate_global_mode_request(mode, routing=routing)
        validations.append(validation)
        return validation

    def observe_reconcile(**kwargs):
        assert xray_writer_guard_is_held()
        outcome = reconcile(**kwargs)
        reconciles.append(outcome["error_code"])
        return outcome

    def forbidden(*args, **kwargs):
        pytest.fail("Core-only refusal must not probe external VPN, apply or commit")

    monkeypatch.setattr(handlers, "validate_global_mode_request", observe_validation)
    # Here Core-only absence is unconfirmed; even matching rules cannot bypass reconciliation.
    monkeypatch.setattr(handlers, "_server_mode_requires_mihomo_reconcile", lambda routing: True)
    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply", observe_reconcile)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", forbidden)
    for name in ("_run_pipeline_for_state", "_run_pipeline_for_manifest", "_commit_global_mode"):
        monkeypatch.setattr(handlers, name, forbidden)

    result = handlers._execute_set_global_mode(
        {"job_id": "core-only-selective", "requested_by": "pytest"}, {"mode": "selective"},
    )

    (validation,) = validations
    preflight = validation["preflight"]
    assert preflight["selective_rules"]["rules_count"] == 1
    assert preflight["selective_rules"]["path_kind"] == path_kind
    assert preflight["selective_rules"]["domain_rules_count"] == (1 if path_kind == "domain_aware" else 0)
    assert preflight["selective_rules"]["selective_default"] == default
    assert preflight["selective_rules"]["requires_vpn_runtime"] is requires_vpn
    assert preflight["dnsmasq_selective_status"]["ok"] is dns_ready
    assert preflight["mihomo"]["runtime_state"] == MihomoRuntimeState.NOT_CONFIGURED.value
    assert preflight["selective_degraded"] is requires_vpn
    assert preflight["selective_vpn_ready"] is (not requires_vpn)
    assert preflight["selective_vpn_policy_ready"] is False
    assert preflight["vpn_egress_ready"] is False
    if path_kind == "domain_aware" and not dns_ready:
        assert validation["ok"] is False
        assert validation["missing"] == [dataplane_global.MISSING_DNSMASQ_DOMAIN_SELECTIVE]
        assert preflight["missing_by_mode"]["selective"] == validation["missing"]
        assert reconciles == []
        assert (result["stage"], result["code"]) == ("preflight", "SELECTIVE_ENFORCEMENT_NOT_READY")
        message = "Selective routing is blocked because dnsmasq readiness for domain rules is unconfirmed."
        assert validation["message"] == result["message"] == message
        response = build_job_action_response(
            {"status": "failed", "result": {"mutation": result}}, result_key="routing_mutation",
        )
        assert response.ok is False
        assert response.error == {"code": result["code"], "message": message}
        assert response.data["routing_mutation"]["message"] == message
    else:
        assert validation["ok"] is True
        assert preflight["missing_by_mode"]["selective"] == []
        assert reconciles == ["MODULE_NOT_FOUND"]
        assert (result["stage"], result["code"]) == ("lifecycle", "MIHOMO_RECONCILE_FAILED")

    assert result["ok"] is False
    assert result["apply_id"] is None
    assert result["runtime_state_unchanged"] is True
    assert not xray_writer_guard_is_held()
    routing = handlers.get_routing_snapshot()
    assert routing["desired_mode"] == routing["applied_mode"] == "direct"
    assert routing["apply_state"] == "failed"
    assert routing["error_code"] == result["code"]
    assert routing["error_message"] == result["message"]
    with db_session() as connection:
        assert read_selection_fence(connection) == selection


def test_core_only_direct_selective_initial_transition_uses_exact_rules(monkeypatch, isolated_host_observations):
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.services import apply_orchestrator_handler_common, apply_orchestrator_results as results
    from fwrouter_api.services import dataplane_global, dnsmasq
    from fwrouter_api.services.rules_compile import build_effective_rules_artifact

    _seed_clean_direct_server_mode_intent()
    artifact = build_effective_rules_artifact(
        manual_validation=validate_manual_rules("DIRECT 192.0.2.0/24"),
        selective_default="direct",
        runtime_enforcement={"enforcement_level": "unknown"},
    )
    assert any(rule.get("protected") is True and rule["value"] == "localhost" for rule in artifact["rules"])
    raw_summary = dataplane_global._selective_rules_summary(artifact)
    assert raw_summary["direct_rules_count"] < raw_summary["rules_count"]

    def forbidden(*args, **kwargs):
        pytest.fail("Confirmed Core-only Selective must not reconcile VPN or reuse a precompiled profile")

    def fresh_rules(*, fresh):
        assert fresh is True
        return artifact

    def apply_candidate(**kwargs):
        assert kwargs["routing"]["desired_mode"] == "selective"
        assert kwargs["input_data"]["core_only_selective"] is True
        assert kwargs["extra"]["rules_effective"] is artifact
        return {"ok": True, "apply_id": "verified-core-apply"}

    def commit(**kwargs):
        assert kwargs["mode"] == "selective"
        assert kwargs["expected_apply_id"] == "verified-core-apply"
        return {"desired_mode": "selective", "applied_mode": "selective"}

    monkeypatch.setattr(apply_orchestrator_handler_common, "vpn_runtime_not_configured", lambda routing: True)
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    # Subject enrichment reads the previous live state independently of the
    # fresh candidate. Keep that read isolated from the rules artifact store.
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator_state.build_runtime_enforcement_state",
        lambda: {"enforcement_level": "unknown", "traffic_enforcement_guaranteed": False},
    )
    monkeypatch.setattr(dataplane_global, "read_effective_rules_artifact", forbidden)
    monkeypatch.setattr(handlers, "read_effective_rules_artifact", fresh_rules)
    for name in ("_current_routing_drift", "_applied_manifest_routing_drift"):
        monkeypatch.setattr(handlers, name, lambda **kwargs: {"detected": False})
    for name in ("_reconcile_vpn_runtime_for_apply", "mihomo_runtime_satisfies_routing",
                 "load_precompiled_global_mode_profile", "_run_pipeline_for_manifest"):
        monkeypatch.setattr(handlers, name, forbidden)
    monkeypatch.setattr(handlers, "touch_job_running", lambda job_id: None)
    monkeypatch.setattr(handlers, "_run_pipeline_for_state", apply_candidate)
    monkeypatch.setattr(handlers, "_commit_global_mode", commit)
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "global_selective_enforced", "traffic_enforcement_guaranteed": True,
    })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "nft_owned_table")
    response = handlers._execute_set_global_mode(
        {"job_id": "core-only-direct-selective", "requested_by": "pytest"}, {"mode": "selective"},
    )
    assert response["ok"] and response["stage"] == "commit"
    assert response["routing"]["applied_mode"] == "selective"


@pytest.mark.parametrize("case", [
    "owned", "missing-receipt", "wrong-revision", "wrong-plan", "changed-last-good",
    "vpn-rules", "new-policy", "unknown-live", "vpn-subject", "runtime-owner", "dns-unverified",
    "candidate-protection", "history-protection", "unknown-key",
])
def test_core_only_selective_reapply_requires_owned_unchanged_policy(
    monkeypatch, tmp_path, isolated_host_observations, case,
):
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services import apply_orchestrator_results as results
    from fwrouter_api.services import dataplane_global, dataplane_nft_artifacts, dnsmasq, native_proof
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.rules_compile import build_effective_rules_artifact
    from fwrouter_api.services.runtime_adapters import vpn_policy_requires_runtime

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET desired_mode='selective', applied_mode='selective'")
        connection.execute(
            "UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', apply_state='clean' "
            "WHERE module_name='core'"
        )
        revision = read_core_intent_revision(connection)
        connection.execute(
            "INSERT INTO apply_versions (apply_id, manifest_path, status, summary_json, core_intent_revision) "
            "VALUES ('owned-apply', 'synthetic', 'applied', ?, ?)",
            (json.dumps({"mode": "apply", "enforcement_level": "global_selective_enforced"}), revision),
        )
        if case == "vpn-subject":
            connection.execute(
                "INSERT INTO subjects (subject_id, subject_type, stable_key, desired_mode, applied_mode, is_active) "
                "VALUES ('synthetic-vpn', 'lan', 'synthetic-vpn', 'vpn', 'vpn', 1)"
            )
    assert vpn_policy_requires_runtime() is True  # legacy generic classification is unchanged
    routing = handlers.get_routing_snapshot()
    direct_rule = "DIRECT only.example" if case == "dns-unverified" else "DIRECT 192.0.2.0/24"
    old = build_effective_rules_artifact(
        manual_validation=validate_manual_rules(direct_rule),
        selective_default="direct",
        runtime_enforcement={"enforcement_level": "unknown"},
    )
    new_rules = {
        "vpn-rules": direct_rule + "\nVPN 198.51.100.0/24",
        "new-policy": "DIRECT 203.0.113.0/24",
    }.get(case, direct_rule)
    candidate = build_effective_rules_artifact(
        manual_validation=validate_manual_rules(new_rules),
        selective_default="direct",
        runtime_enforcement={"enforcement_level": "unknown"},
    )
    candidate["generated_at"] = "new-timestamp"  # policy equality ignores generation metadata
    if case in {"candidate-protection", "history-protection", "unknown-key"}:
        assert candidate["rules"] == old["rules"]
        if case == "candidate-protection":
            candidate["protected_ipv4"] = []
        elif case == "history-protection":
            old["protected_ipv6"] = []
        else:
            candidate["unrecognized_metadata"] = None
    manifest = {
        "plan_id": "owned-apply", "routing_global_state": routing,
        "input": {"core_only_selective": True},
        "summary": {"requires_vpn_policy_routing": False, "core_bypass_enabled": False},
        "extra": {"rules_effective": old},
        "global_preflight": {
            "effective_rules_present": True, "can_enforce_global_selective": True,
            "selective_rules": {
                "rules_count": len(old["rules"]), "selective_default": "direct", "requires_vpn_runtime": False,
            },
        },
    }
    files = {
        "applied_manifest_path": tmp_path / "applied-manifest.json",
        "last_good_manifest_path": tmp_path / "last-good-manifest.json",
        "applied_nft_path": tmp_path / "applied.nft",
        "last_good_nft_path": tmp_path / "last-good.nft",
    }
    raw_manifest, raw_nft = json.dumps(manifest).encode(), b"synthetic policy bytes"
    for key, path in files.items():
        path.write_bytes(raw_manifest if key.endswith("manifest_path") else raw_nft)
    if case == "changed-last-good":
        files["last_good_nft_path"].write_bytes(b"different policy bytes")
    receipt = {
        "schema": 1, "apply_id": "other-apply" if case == "wrong-plan" else "owned-apply",
        "core_intent_revision": revision + 1 if case == "wrong-revision" else revision,
        "candidate_nft_sha256": hashlib.sha256(raw_nft).hexdigest(),
        "applied_manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
        "native_semantics_sha256": "a" * 64, "native_ip_semantics_sha256": "b" * 64,
        "normalization": "nft-table-v1-counter-values-and-dns-timeout-elements-only",
    }
    receipt_path = tmp_path / "receipt.json"
    if case != "missing-receipt":
        receipt_path.write_text(json.dumps(receipt))

    def unexpected(*args, **kwargs):
        pytest.fail("The history gate must not read native state or use a precompiled profile")

    expect_missing = False

    def repair(**kwargs):
        assert case == "owned" and xray_writer_guard_is_held()
        assert kwargs["routing"]["applied_mode"] == "selective"
        assert kwargs["core_intent_revision"] == revision
        assert kwargs["input_data"]["core_only_selective"] is True
        assert kwargs["input_data"]["repair_owned_table"] is True
        assert kwargs["input_data"].get("restore_missing_core_table", False) is expect_missing
        assert kwargs["extra"]["rules_effective"] is candidate
        return {"ok": True, "apply_id": "verified-reapply"}

    def commit(**kwargs):
        assert case == "owned" and kwargs["expected_apply_id"] == "verified-reapply"
        if kwargs["expected_recovery_routing"] is not None:
            assert kwargs["expected_recovery_routing"] == routing
            assert type(kwargs["expected_selection_revision"]) is int
        return routing

    fallback = []

    def unavailable_runtime(**kwargs):
        fallback.append(True)
        return {"ok": False, "stage": "lifecycle", "error_code": "MODULE_NOT_FOUND"}

    monkeypatch.setattr(native_proof, "read_live_nft_semantic_sha256", unexpected)
    monkeypatch.setattr(native_proof, "_core_readback", unexpected)
    monkeypatch.setattr(native_proof, "core_native_proof_path", lambda: receipt_path)
    monkeypatch.setattr(dataplane_nft_artifacts, "get_dataplane_artifact_paths", lambda **_: files)
    monkeypatch.setattr(handlers, "vpn_runtime_owner_absent", lambda: case != "runtime-owner")
    monkeypatch.setattr(handlers, "_current_routing_drift", lambda **_: {
        "detected": True, "live_probe": {"ok": case != "unknown-live", "mode": "direct", "table_exists": True},
    })
    monkeypatch.setattr(handlers, "_applied_manifest_routing_drift", lambda **_: {"detected": False})
    monkeypatch.setattr(handlers, "read_effective_rules_artifact", lambda *, fresh: candidate)
    monkeypatch.setattr(dataplane_global, "read_effective_rules_artifact", lambda: candidate)
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(handlers, "touch_job_running", lambda job_id: None)
    monkeypatch.setattr(handlers, "mihomo_runtime_satisfies_routing", lambda *args, **kwargs: {"ok": False})
    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply", unavailable_runtime)
    monkeypatch.setattr(handlers, "load_precompiled_global_mode_profile", unexpected)
    monkeypatch.setattr(handlers, "_run_pipeline_for_state", repair)
    monkeypatch.setattr(handlers, "_commit_global_mode", commit)
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
    })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")
    # Exercise the actual startup dispatch with the same receipt and policy
    # permutations. The restricted job must never reach the normal fallback.
    from fwrouter_api.services import bootstrap, apply_orchestrator_public, runtime_adapters

    def dispatch(*, intent, payload, requested_by):
        assert payload["require_core_only_reapply"] is True
        assert payload["expected_core_revision"] == revision
        assert payload["expected_core_snapshot"] == ["enabled", "managed", "clean"]
        assert type(payload["expected_selection_revision"]) is int
        return handlers._execute_set_global_mode(
            {"job_id": "startup-recovery", "requested_by": requested_by}, payload,
        )

    if case not in {"runtime-owner", "dns-unverified"}:
        with monkeypatch.context() as patch:
            patch.setattr(runtime_adapters, "vpn_runtime_owner_absent", lambda: True)
            patch.setattr("fwrouter_api.adapters.managed_components.MIHOMO_AVAILABLE", False)
            patch.setattr(bootstrap, "probe_live_global_mode", lambda: {
                "ok": case != "unknown-live", "mode": "direct", "table_exists": True,
            })
            patch.setattr(bootstrap, "_wait_for_startup_vpn_dataplane_ready", unexpected)
            patch.setattr(bootstrap, "write_technical_log", lambda **kwargs: None)
            patch.setattr(apply_orchestrator_public, "run_apply_mutation", dispatch)
            startup = bootstrap.recover_startup_intended_routing()
            assert startup["reapplied"] is (case == "owned")
            if case in {"unknown-live", "missing-receipt", "wrong-revision", "wrong-plan", "changed-last-good"}:
                assert "recovery" not in startup
                assert startup["reapply_skip_reason"] == "core_only_selective_recovery_unproven"
            elif case != "owned":
                assert startup["recovery"]["code"] == "CORE_ONLY_RECOVERY_UNPROVEN"
            assert fallback == []
            if case == "owned":
                # Boot may lose the whole table. A second observation under
                # the writer guard must still prove absence before mutation.
                missing = {"ok": False, "table_exists": False, "mode": "unknown",
                           "error_code": "NFT_CHAIN_READ_FAILED"}
                patch.setattr(bootstrap, "probe_live_global_mode", lambda: missing)
                patch.setattr(bootstrap, "_read_startup_dataplane_payload", lambda: {"table_exists": False})
                patch.setattr(handlers, "_current_routing_drift", lambda **kw: {
                    "detected": True, "live_probe": missing,
                })
                for still_absent in (True, False):
                    calls = []

                    def observe(probe):
                        assert probe == missing
                        calls.append(xray_writer_guard_is_held())
                        return len(calls) == 1 or still_absent

                    patch.setattr(native_proof, "owned_nft_table_absent", observe)
                    expect_missing = True
                    cold = bootstrap.recover_startup_live_routing_from_persisted_mode()
                    expect_missing = False
                    assert calls == [False, True]
                    assert cold["recovered"] is still_absent
                    if not still_absent:
                        assert cold["recovery"]["code"] == "CORE_ONLY_RECOVERY_UNPROVEN"
                    assert fallback == []

    outcome = handlers._execute_set_global_mode(
        {"job_id": "synthetic-selective-reapply", "requested_by": "pytest"}, {"mode": "selective"},
    )
    if case == "owned":
        assert outcome["ok"] and outcome["stage"] == "commit"
        assert fallback == []
    elif case == "dns-unverified":
        assert not outcome["ok"] and outcome["code"] == "SELECTIVE_ENFORCEMENT_NOT_READY"
        assert fallback == []
    else:
        assert not outcome["ok"] and outcome["code"] == "MIHOMO_RECONCILE_FAILED"
        assert fallback == [True]


def test_core_only_selective_required_vpn_refusal_survives_http_job_readback(
    monkeypatch, tmp_path, isolated_host_observations,
):
    from fastapi.testclient import TestClient

    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.main import create_app
    from fwrouter_api.routes import servers
    from fwrouter_api.services import apply_orchestrator_drift as drift
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services import apply_orchestrator_results as results
    from fwrouter_api.services import dataplane_global, dnsmasq, external_vpn, mihomo_config_status
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    def apply_state():
        with db_session() as connection:
            versions = connection.execute("SELECT * FROM apply_versions ORDER BY apply_id").fetchall()
            return read_core_intent_revision(connection), read_selection_fence(connection), versions

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET selective_default='direct' WHERE id=1")
    before = apply_state()
    validated = validate_manual_rules("VPN 198.51.100.0/24")
    assert validated["valid"] is True
    artifact = {"selective_default": "direct", "rules": validated["rules"]}
    monkeypatch.setattr("fwrouter_api.services.modules.MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(dataplane_global, "read_effective_rules_artifact", lambda: artifact)
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(mihomo_config_status, "_resolved_base_config_path", lambda: str(tmp_path / "config.yaml"))
    monkeypatch.setattr(mihomo_config_status, "_resolved_candidate_config_path", lambda: str(tmp_path / "next.yaml"))
    monkeypatch.setattr(drift, "probe_live_global_mode", lambda: {"ok": True, "mode": "direct"})
    monkeypatch.setattr(drift, "_probe_live_artifact_consistency", lambda: {"detected": False})
    for module in (results, servers):
        monkeypatch.setattr(module, "build_runtime_enforcement_state", lambda: {
            "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
        })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")

    calls = []

    def forbid(name):
        def forbidden(*args, **kwargs):
            calls.append(name)
            raise AssertionError(name)
        return forbidden

    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", forbid("external VPN"))
    for name in ("_run_pipeline_for_state", "_run_pipeline_for_manifest", "_commit_global_mode"):
        monkeypatch.setattr(handlers, name, forbid(name))

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.post("/api/v2/routing/global", json={"mode": "selective", "run_now": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False and body["data"]["status"] == "failed"
    mutation = body["data"]["routing_mutation"]
    job_id = body["data"]["job"]["job_id"]
    assert mutation["job_id"] == job_id and mutation["ok"] is False
    assert mutation["stage"] == "lifecycle"
    assert body["error"]["code"] == mutation["code"] == "MIHOMO_RECONCILE_FAILED"
    assert mutation["apply_id"] is None and mutation["runtime_state_unchanged"] is True

    detail = client.get(f"/api/v2/jobs/{job_id}")
    assert detail.status_code == 200
    job = detail.json()
    assert job["ok"] is True and job["data"]["status"] == "failed"
    assert job["data"]["job"]["job_id"] == job_id
    assert job["data"]["job"]["result"]["mutation"] == mutation
    assert calls == []

    readback = client.get("/api/v2/routing/global")
    assert readback.status_code == 200 and readback.json()["ok"] is True
    routing = readback.json()["data"]["routing"]
    assert routing["desired_mode"] == routing["applied_mode"] == routing["selective_default"] == "direct"
    assert routing["apply_state"] == "failed"
    assert routing["error_code"] == mutation["code"]
    assert routing["error_message"] == mutation["message"]
    assert apply_state() == before


def test_core_only_direct_server_mode_commits_through_http_job_readback(
    monkeypatch, tmp_path, isolated_host_observations,
):
    """Explicit DIRECT remains DIRECT. Only the server-mode preference changes."""
    from fastapi.testclient import TestClient
    from test_apply_pipeline import _FakeRunner, _live_mode_probe, _success_apply_result, _success_check_result

    from fwrouter_api.adapters.dataplane import NftOwnedTableAdapter
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.main import create_app
    from fwrouter_api.routes import servers
    from fwrouter_api.services import apply, dataplane_global, dataplane_status, dnsmasq, external_vpn, native_proof
    from fwrouter_api.services import apply_orchestrator_drift as drift
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services import apply_orchestrator_results as results
    from fwrouter_api.services import apply_orchestrator_state as state
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("DELETE FROM external_connections")
        connection.execute("UPDATE routing_global_state SET selective_default='direct' WHERE id=1")
        connection.execute("UPDATE modules SET apply_state='clean' WHERE module_name='core'")
        revision = read_core_intent_revision(connection)
        fence = read_selection_fence(connection)

    forbidden_calls = []

    def forbid(name):
        def forbidden(*args, **kwargs):
            forbidden_calls.append(name)
            raise AssertionError(name)
        return forbidden

    monkeypatch.setattr("fwrouter_api.services.modules.MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr("fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER", SimpleNamespace(
        config_path=tmp_path / "xray" / "config.json", health=forbid("Xray health"),
    ))
    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply", forbid("VPN reconcile"))
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", forbid("external VPN"))
    monkeypatch.setattr(dataplane_global.DEFAULT_MIHOMO_ADAPTER, "health", forbid("Mihomo health"))
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dataplane_status, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(drift, "_probe_live_artifact_consistency", lambda: {"detected": False})
    for module in (state, results, servers):
        monkeypatch.setattr(module, "build_runtime_enforcement_state", lambda: {
            "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
        })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")
    for module in (apply, drift):
        monkeypatch.setattr(module, "probe_live_global_mode", lambda: _live_mode_probe("direct"))
    for module in (apply, dnsmasq):
        monkeypatch.setattr(module, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(apply, "reconcile_dnsmasq_rules", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(apply, "prime_runtime_read_models_async", lambda **kwargs: None)
    monkeypatch.setattr(native_proof, "write_core_native_apply_receipt", lambda **kwargs: None)
    runner = _FakeRunner({
        "dataplane_check": [_success_check_result(table_exists=False)],
        "dataplane_apply": [_success_apply_result("missing")],
    })
    monkeypatch.setattr(apply, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=runner))

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.post("/api/v2/routing/global", json={"server_mode": "fixed", "run_now": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["data"]["status"] == "success"
    mutation = body["data"]["routing_mutation"]
    job_id = body["data"]["job"]["job_id"]
    assert mutation["ok"] is True and mutation["job_id"] == job_id
    assert mutation["intent"] == "set_global_server_mode" and mutation["stage"] == "commit"
    assert mutation["apply_id"] and mutation["runtime_state_unchanged"] is False
    assert mutation["traffic_enforcement_guaranteed"] is False

    detail = client.get(f"/api/v2/jobs/{job_id}")
    assert detail.status_code == 200
    job = detail.json()
    assert job["ok"] is True and job["data"]["status"] == "success"
    assert job["data"]["job"]["job_id"] == job_id
    assert job["data"]["job"]["result"]["mutation"] == mutation
    readback = client.get("/api/v2/routing/global")
    assert readback.status_code == 200 and readback.json()["ok"] is True
    routing = readback.json()["data"]["routing"]
    assert routing["apply_state"] == "clean"
    assert forbidden_calls == []
    assert [name for name, _ in runner.calls] == ["dataplane_check", "dataplane_apply"]

    receipt = get_settings().paths.generated_dir / "dataplane" / "applied-manifest.json"
    manifest = json.loads(receipt.read_text(encoding="utf-8"))
    assert manifest["plan_id"] == mutation["apply_id"]
    assert manifest["summary"]["requires_vpn_policy_routing"] is False
    assert manifest["vpn_contour"] is None
    for snapshot in (routing, mutation["routing"], manifest["routing_global_state"]):
        assert snapshot["desired_mode"] == snapshot["applied_mode"] == snapshot["selective_default"] == "direct"
        assert snapshot["server_mode"] == "fixed"
        assert snapshot["desired_fixed_server_id"] is None and snapshot["applied_fixed_server_id"] is None
        assert snapshot["active_auto_server_id"] is None
    with db_session() as connection:
        assert read_core_intent_revision(connection) == revision
        assert read_selection_fence(connection) == {**fence, "revision": fence["revision"] + 1}
        versions = connection.execute(
            "SELECT apply_id, job_id, status, core_intent_revision FROM apply_versions"
        ).fetchall()
    assert [dict(row) for row in versions] == [{
        "apply_id": mutation["apply_id"], "job_id": job_id, "status": "applied", "core_intent_revision": revision,
    }]


@pytest.mark.parametrize(
    ("kind", "role", "desired", "applied", "prior_state", "requested", "code"),
    [
        ("lan", "lan_client", "disabled", "disabled", "clean", "unknown", "SUBJECT_MODE_INVALID"),
        ("host", "host_runtime", "disabled", "direct", "pending", "selective", "SUBJECT_MODE_INVALID"),
        ("docker", "docker_runtime", "direct", "disabled", "failed", "selective", "SUBJECT_MODE_INVALID"),
        ("fwrouter", "router_core", "direct", "direct", "clean", "vpn", "FWROUTER_DIRECT_ONLY"),
    ],
)
def test_rejected_admin_mode_keeps_subject_state_through_http_job_readback(
    monkeypatch, tmp_path, isolated_host_observations, kind, role, desired, applied, prior_state, requested, code,
):
    _assert_rejected_mode_readback(
        monkeypatch, tmp_path, "admin", kind, role, desired, applied, prior_state, requested, code,
    )


@pytest.mark.parametrize(
    ("kind", "role", "desired", "applied", "prior_state", "requested", "code"),
    [
        ("host", "host_runtime", "direct", "direct", "clean", "vpn", "SUBJECT_MODE_FORBIDDEN"),
        ("docker", "docker_runtime", "disabled", "direct", "pending", "vpn", "SUBJECT_MODE_FORBIDDEN"),
        ("fwrouter", "router_core", "direct", "direct", "clean", "vpn", "SUBJECT_MODE_FORBIDDEN"),
        ("lan", "lan_client", "disabled", "disabled", "clean", "vpn", "SUBJECT_MODE_ADMIN_LOCKED"),
        ("lan", "lan_client", "global", "global", "clean", "disabled", "SUBJECT_MODE_INVALID"),
    ],
)
def test_rejected_user_mode_keeps_subject_state_through_http_job_readback(
    monkeypatch, tmp_path, isolated_host_observations, kind, role, desired, applied, prior_state, requested, code,
):
    _assert_rejected_mode_readback(
        monkeypatch, tmp_path, "user", kind, role, desired, applied, prior_state, requested, code,
    )


def _assert_rejected_mode_readback(
    monkeypatch, tmp_path, scope, kind, role, desired, applied, prior_state, requested, code,
):
    from fastapi.testclient import TestClient

    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.main import create_app
    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services import apply_orchestrator_results as results
    from fwrouter_api.services import apply_orchestrator_subject_handlers as handlers
    from fwrouter_api.services import dataplane_global, dnsmasq

    _seed_clean_direct_server_mode_intent()
    subject_id = f"{kind}:{scope}-rejection"
    with db_session() as connection:
        connection.execute("DELETE FROM external_connections")
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
               stable_key, desired_mode, applied_mode, apply_state, is_active, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '2000-01-01 00:00:00')""",
            (subject_id, kind, role, kind, subject_id, desired, applied, prior_state),
        )
        before = dict(connection.execute("SELECT * FROM subjects WHERE subject_id=?", (subject_id,)).fetchone())

    monkeypatch.setattr("fwrouter_api.services.modules.MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr("fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
                        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"))
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
    })
    calls = []

    def forbidden(**kwargs):
        calls.append("stage or apply")
        raise AssertionError("an invalid mode must fail before staging")

    monkeypatch.setattr(handlers, "_stage_subject_admin_mode", forbidden)
    monkeypatch.setattr(handlers, "_run_pipeline_for_state", forbidden)
    client = TestClient(create_app(enable_startup_tasks=False))
    manager = public_api.get_default_job_manager()
    started = []
    monkeypatch.setattr(manager, "start_job", started.append)
    if kind == "lan":
        assert common._server_mode_requires_mihomo_reconcile(public_api.get_routing_snapshot()) is False

    path = f"/api/v2/subjects/{kind}%3A{scope}-rejection"
    response = client.post(f"{path}/mode", json={
        "mode": requested, "actor_scope": scope, "requested_by": "ui", "run_now": False,
    })
    assert response.status_code == 200 and response.json()["ok"] is True
    job_id = response.json()["data"]["job"]["job_id"]
    assert started == [job_id]
    manager.run_job(job_id)
    detail = client.get(f"/api/v2/jobs/{job_id}")
    assert detail.status_code == 200 and detail.json()["ok"] is True
    job = detail.json()["data"]
    assert job["status"] == "failed" and job["job"]["job_id"] == job_id
    mutation = job["job"]["result"]["mutation"]
    assert mutation["ok"] is False and mutation["stage"] == "validate" and mutation["code"] == code
    assert mutation["apply_id"] is None and mutation["runtime_state_unchanged"] is True
    readback = client.get(path)
    assert readback.status_code == 200 and readback.json()["ok"] is True
    subject = readback.json()["data"]["subject"]
    for key in ("subject_id", "alias", "desired_mode", "applied_mode", "apply_state", "updated_at"):
        assert subject[key] == before[key]
    assert calls == []
    with db_session() as connection:
        assert dict(connection.execute("SELECT * FROM subjects WHERE subject_id=?", (subject_id,)).fetchone()) == before
        assert connection.execute(
            "SELECT 1 FROM subject_user_overrides WHERE subject_id=?", (subject_id,),
        ).fetchone() is None
        assert connection.execute("SELECT 1 FROM apply_versions WHERE job_id=?", (job_id,)).fetchone() is None
    if kind == "lan":
        assert common._server_mode_requires_mihomo_reconcile(public_api.get_routing_snapshot()) is False


def _insert_global_direct_lan_subject(*, applied_mode: str = "global") -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, applied_mode, apply_state, runtime_state,
                is_active, is_deleted
            ) VALUES (
                'lan:core-only', 'lan', 'lan_client', 'lan', 'lan:core-only',
                'Core only', 'global', ?, 'clean', 'active', 1, 0
            )""",
            (applied_mode,),
        )


def test_server_mode_mihomo_gate_ignores_unused_direct_inventory_and_override(monkeypatch, tmp_path):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services.apply_orchestrator_state import _load_user_override_map

    _seed_clean_direct_server_mode_intent()
    _insert_global_direct_lan_subject()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('unused', 'Unused', 'active')"
        )
        connection.execute(
            """INSERT INTO subject_server_overrides (
                subject_id, selected_server_id, selected_until, apply_state, error_code
            ) VALUES ('lan:core-only', 'unused', datetime('now', '+1 day'), 'pending', 'SCOPED_RUNTIME_PENDING_NOT_VPN_PATH')"""
        )
        connection.execute(
            """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by)
               VALUES ('lan:core-only', 'vpn', datetime('now', '-1 day'), 'pytest')"""
        )
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert _load_user_override_map() == {}
    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is False


@pytest.mark.parametrize(
    ("desired_state", "lifecycle_mode"),
    [("enabled", "managed"), ("disabled", "managed"), ("disabled", "external")],
)
def test_server_mode_mihomo_gate_keeps_any_configured_vpn_module(
    monkeypatch, tmp_path, desired_state, lifecycle_mode,
):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('vpn', ?, ?, 'not_configured', 'clean')""",
            (desired_state, lifecycle_mode),
        )
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


@pytest.mark.parametrize(
    ("routing", "subject_mode", "applied_mode", "user_override"),
    [
        ({"desired_mode": "vpn", "applied_mode": "vpn", "apply_state": "clean"}, None, None, None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "pending"}, None, None, None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "vpn", "vpn", None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "global", "global", "vpn"),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "global", "vpn", None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "selective", "direct", None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "global", "selective", None),
        ({"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}, "global", "global", "selective"),
    ],
)
def test_server_mode_mihomo_gate_keeps_uncertain_or_scoped_vpn_intent(
    monkeypatch, tmp_path, routing, subject_mode, applied_mode, user_override,
):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services.runtime_adapters import vpn_policy_requires_runtime

    monkeypatch.setattr("fwrouter_api.services.modules.MANAGED_INSTALL_MARKERS", {})
    _seed_clean_direct_server_mode_intent()
    if subject_mode is not None:
        _insert_global_direct_lan_subject(applied_mode=applied_mode)
        with db_session() as connection:
            if subject_mode != "global":
                connection.execute("UPDATE subjects SET desired_mode=? WHERE subject_id='lan:core-only'", (subject_mode,))
            if user_override is not None:
                connection.execute(
                    """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by)
                       VALUES ('lan:core-only', ?, datetime('now', '+1 day'), 'pytest')""",
                    (user_override,),
                )
        assert vpn_policy_requires_runtime(routing) is True
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile(routing) is True


def test_server_mode_apply_stays_strict_for_pending_direct_subject(monkeypatch, tmp_path):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common

    _seed_clean_direct_server_mode_intent()
    _insert_global_direct_lan_subject(applied_mode="direct")
    with db_session() as connection:
        connection.execute("UPDATE subjects SET apply_state='pending' WHERE subject_id='lan:core-only'")
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


def test_server_mode_mihomo_gate_keeps_pending_fixed_generation_without_files(monkeypatch, tmp_path):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services.xray_vpn_auto_pending import mark_xray_vpn_auto_pending

    _seed_clean_direct_server_mode_intent()
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )
    with db_session() as connection:
        mark_xray_vpn_auto_pending(
            connection,
            trigger="pytest",
            workflow={"kind": "global_fixed_server", "phase": "reserved"},
        )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


def _complete_server_mode_xray_pending_record() -> None:
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.xray_vpn_auto_pending import (
        _complete_revision_in_connection,
        mark_xray_vpn_auto_pending,
    )

    with db_session() as connection:
        state = mark_xray_vpn_auto_pending(connection, trigger="pytest")
        assert _complete_revision_in_connection(connection, state["revision"])


def test_server_mode_gate_ignores_completed_xray_pending_record_without_resources(monkeypatch, tmp_path):
    from fwrouter_api.services import apply_orchestrator_handler_common as common

    _seed_clean_direct_server_mode_intent()
    _complete_server_mode_xray_pending_record()
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is False


def test_server_mode_gate_keeps_completed_xray_record_with_mihomo_artifact(monkeypatch, tmp_path):
    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services import mihomo_config_paths

    _seed_clean_direct_server_mode_intent()
    _complete_server_mode_xray_pending_record()
    generated = tmp_path / "generated" / "mihomo"
    generated.mkdir(parents=True)
    (generated / "config.yaml").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(generated / "config.yaml"))
    monkeypatch.setattr(mihomo_config_paths, "_resolved_candidate_config_path", lambda: str(generated / "config.next.yaml"))
    monkeypatch.setattr(mihomo_config_paths, "_resolved_contours_path", lambda: generated / "contours.json")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_debug_dir", lambda: tmp_path / "debug")
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


def test_server_mode_gate_keeps_completed_xray_record_with_configured_xray_module(monkeypatch, tmp_path):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_handler_common as common

    _seed_clean_direct_server_mode_intent()
    _complete_server_mode_xray_pending_record()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('xray', 'enabled', 'managed', 'running', 'clean')"""
        )
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=tmp_path / "xray" / "config.json"),
    )

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


@pytest.mark.parametrize(
    "artifact",
    [
        "mihomo_base", "mihomo_candidate", "mihomo_contours", "mihomo_last_good",
        "mihomo_debug", "mihomo_symlink", "mihomo_unreadable", "xray_config",
        "xray_checkpoint", "xray_bindings", "xray_handoff",
    ],
)
def test_server_mode_mihomo_gate_keeps_existing_runtime_artifacts(monkeypatch, tmp_path, artifact):
    import json

    from pathlib import Path

    from fwrouter_api.services import apply_orchestrator_handler_common as common
    from fwrouter_api.services import mihomo_config_paths, xray_runtime_state

    _seed_clean_direct_server_mode_intent()
    generated = tmp_path / "generated" / "mihomo"
    state = tmp_path / "state"
    xray_config = tmp_path / "xray" / "config.json"
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(generated / "config.yaml"))
    monkeypatch.setattr(mihomo_config_paths, "_resolved_candidate_config_path", lambda: str(generated / "config.next.yaml"))
    monkeypatch.setattr(mihomo_config_paths, "_resolved_contours_path", lambda: generated / "contours.json")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_last_good_mihomo_dir", lambda: state / "last-good" / "mihomo")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_debug_dir", lambda: state / "debug")
    monkeypatch.setattr(xray_runtime_state, "_xray_bindings_path", lambda: state / "xray" / "fwrouter-bindings.json")
    monkeypatch.setattr(
        "fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(config_path=xray_config),
    )

    if artifact in {"mihomo_base", "mihomo_candidate", "mihomo_contours"}:
        path = {
            "mihomo_base": generated / "config.yaml",
            "mihomo_candidate": generated / "config.next.yaml",
            "mihomo_contours": generated / "contours.json",
        }[artifact]
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
    elif artifact == "mihomo_last_good":
        last_good = state / "last-good" / "mihomo"
        last_good.mkdir(parents=True)
        (last_good / "config.previous.yaml").write_text("{}", encoding="utf-8")
    elif artifact == "mihomo_debug":
        debug_config = state / "debug" / "generation-1" / "mihomo-config.yaml"
        debug_config.parent.mkdir(parents=True)
        debug_config.write_text("{}", encoding="utf-8")
    elif artifact == "mihomo_symlink":
        generated.mkdir(parents=True)
        target = tmp_path / "target.yaml"
        target.write_text("{}", encoding="utf-8")
        (generated / "config.yaml").symlink_to(target)
    elif artifact == "mihomo_unreadable":
        target = generated / "config.yaml"
        original_lstat = Path.lstat

        def lstat(path):
            if path == target:
                raise PermissionError("simulated unavailable artifact")
            return original_lstat(path)

        monkeypatch.setattr(Path, "lstat", lstat)
    elif artifact in {"xray_config", "xray_checkpoint"}:
        path = (
            xray_config
            if artifact == "xray_config"
            else xray_config.parent / ".generation" / "generation-checkpoint.json"
        )
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
    else:
        bindings = {
            "bindings_version": 1,
            "bindings": [],
            "handoff_listeners": [{"port": 10001}] if artifact == "xray_handoff" else [],
            "bindings_count": 0,
            "applied_count": 0,
            "handoff_count": 1 if artifact == "xray_handoff" else 0,
        }
        if artifact == "xray_bindings":
            bindings["bindings"] = [{"subject_id": "xray:retained", "status": "applied"}]
            bindings["bindings_count"] = 1
            bindings["applied_count"] = 1
        binding_path = state / "xray" / "fwrouter-bindings.json"
        binding_path.parent.mkdir(parents=True)
        binding_path.write_text(json.dumps(bindings), encoding="utf-8")

    assert common._server_mode_requires_mihomo_reconcile({
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
    }) is True


def test_server_mode_required_reconcile_failure_stops_core_pipeline_and_commit(monkeypatch):
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers

    _seed_clean_direct_server_mode_intent()
    monkeypatch.setattr(handlers, "get_routing_snapshot", lambda: {
        "desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean",
        "server_mode": "auto", "desired_fixed_server_id": None,
        "applied_fixed_server_id": None, "active_auto_server_id": None,
    })
    monkeypatch.setattr(handlers, "_current_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(handlers, "_applied_manifest_routing_drift", lambda **kwargs: {"detected": False})
    monkeypatch.setattr(handlers, "validate_global_mode_request", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(handlers, "touch_job_running", lambda *args: None)
    monkeypatch.setattr(handlers, "_server_mode_requires_mihomo_reconcile", lambda routing: True)
    monkeypatch.setattr(handlers, "_reconcile_vpn_runtime_for_apply", lambda **kwargs: {
        "ok": False, "stage": "runtime_check", "error_code": "MODULE_NOT_FOUND",
    })
    monkeypatch.setattr(
        handlers,
        "_run_pipeline_for_state",
        lambda **kwargs: pytest.fail("Core pipeline must not proceed after required reconcile failure"),
    )
    monkeypatch.setattr(
        handlers,
        "_commit_global_server_mode",
        lambda **kwargs: pytest.fail("server mode must not commit after required reconcile failure"),
    )
    monkeypatch.setattr(handlers, "_persist_global_error", lambda **kwargs: None)
    monkeypatch.setattr(handlers, "_build_failure_result", lambda **kwargs: {"ok": False, **kwargs})

    result = handlers._execute_set_global_server_mode(
        {"job_id": "synthetic-required-reconcile-failure", "requested_by": "pytest"},
        {"server_mode": "fixed"},
    )

    assert result["ok"] is False
    assert result["code"] == "MIHOMO_RECONCILE_FAILED"
    assert result["details"]["mihomo_reconcile"]["error_code"] == "MODULE_NOT_FOUND"


@pytest.mark.parametrize("routing_state", ["clean", "pending", "failed", "different_mode"])
def test_core_pending_same_mode_reads_settled_fixed_intent_not_apply_projection(monkeypatch, routing_state):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import core_intent
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services.server_state import ensure_routing_global_state, get_routing_global_state
    from fwrouter_api.services.mihomo_config_status import _fixed_intent_is_clean_and_unexpired

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute("INSERT INTO servers(server_id, server_name, provider_name, inventory_state, raw_json) VALUES ('synthetic-fixed','Synthetic Fixed','pytest','active','{}')")
        connection.execute("UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', apply_state='pending' WHERE module_name='core'")
        connection.execute("""UPDATE routing_global_state SET desired_mode='selective', applied_mode='selective',
                           server_mode='fixed', desired_fixed_server_id='synthetic-fixed',
                           applied_fixed_server_id='synthetic-fixed', fixed_server_until=datetime('now','+1 day'),
                           apply_state='clean', error_code=NULL, error_message=NULL WHERE id=1""")
        if routing_state == "different_mode":
            connection.execute("UPDATE routing_global_state SET applied_mode='vpn' WHERE id=1")
        elif routing_state != "clean":
            connection.execute("UPDATE routing_global_state SET apply_state=? WHERE id=1", (routing_state,))
    routing = get_routing_global_state(expire_ttl=False)
    monkeypatch.setattr(core_intent, 'read_core_runtime_context', lambda: {'boot_id': 'test', 'network_namespace_inode': '1'})
    monkeypatch.setattr(orchestrator, 'get_routing_snapshot', lambda: dict(routing))
    monkeypatch.setattr(orchestrator, '_current_routing_drift', lambda **kwargs: {'detected': False})
    monkeypatch.setattr(orchestrator, '_applied_manifest_routing_drift', lambda **kwargs: {'detected': False})
    monkeypatch.setattr(orchestrator, 'validate_global_mode_request', lambda *args, **kwargs: {'ok': True})
    monkeypatch.setattr(orchestrator, 'touch_job_running', lambda *args: None)

    def fresh_native_proof(snapshot):
        if routing_state == "clean":
            assert snapshot['apply_state'] == 'clean'
            assert _fixed_intent_is_clean_and_unexpired(snapshot)
        else:
            assert snapshot['apply_state'] == 'applying'
            assert not _fixed_intent_is_clean_and_unexpired(snapshot)
        raise RuntimeError('SETTLED_FIXED_PROOF_REACHED')

    monkeypatch.setattr(orchestrator, 'mihomo_runtime_satisfies_routing', fresh_native_proof)
    with pytest.raises(RuntimeError, match='SETTLED_FIXED_PROOF_REACHED'):
        handlers._execute_set_global_mode({'job_id': 'synthetic', 'requested_by': 'pytest'}, {'mode': 'selective'})


@pytest.fixture
def selective_convergence(monkeypatch, isolated_host_observations):
    """Real job, renderer and receipt owners; no native observations or application."""
    from test_apply_pipeline import (
        _FakeRunner, _ReadyMihomoAdapter, _enable_vpn_module, _live_mode_probe,
        _success_check_result, _success_vpn_apply_result,
    )
    from test_routing_drift_reapply import _seed_selective_routing

    from fwrouter_api.adapters.dataplane import NftOwnedTableAdapter
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply, dataplane_global, dataplane_status, dnsmasq, native_proof
    from fwrouter_api.services import apply_orchestrator_drift as drift
    from fwrouter_api.services import apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services import apply_orchestrator_results as results

    _seed_selective_routing()
    _enable_vpn_module()
    with db_session() as connection:
        connection.execute("UPDATE modules SET apply_state='clean' WHERE module_name='core'")
    generated = get_settings().paths.generated_dir
    rules = generated / "rules" / "effective-rules.json"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text(json.dumps({
        "selective_default": "direct",
        "rules": [{"action": "VPN", "kind": "ipv4_cidr", "value": "198.51.100.0/24"}],
    }), encoding="utf-8")
    receipt = generated / "dataplane" / "applied-manifest.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)

    def publish(ready):
        receipt.write_text(json.dumps({
            "routing_global_state": public_api.get_routing_snapshot(),
            "global_preflight": {
                "selective_rules": {"requires_vpn_runtime": True},
                "selective_vpn_policy_ready": ready,
            },
        }), encoding="utf-8")

    publish(False)
    adapter = _ReadyMihomoAdapter()
    runner = _FakeRunner({
        "dataplane_check": [_success_check_result(table_exists=False)],
        "dataplane_apply": [_success_vpn_apply_result("missing")],
    })
    monkeypatch.setattr(apply, "DEFAULT_DATAPLANE_ADAPTER", NftOwnedTableAdapter(runner=runner))
    monkeypatch.setattr(dataplane_global, "DEFAULT_MIHOMO_ADAPTER", adapter)
    monkeypatch.setattr(dataplane_status, "_read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(native_proof, "write_core_native_apply_receipt", lambda **kwargs: None)
    monkeypatch.setattr(apply, "prime_runtime_read_models_async", lambda **kwargs: None)
    monkeypatch.setattr(apply, "reconcile_dnsmasq_rules", lambda **kwargs: {"ok": True})
    for module in (apply, dnsmasq):
        monkeypatch.setattr(module, "inspect_dnsmasq_selective_status", lambda: {"ok": True, "missing": []})
    for module in (apply, drift):
        monkeypatch.setattr(module, "probe_live_global_mode", lambda: _live_mode_probe("selective", selective_default="direct"))
    monkeypatch.setattr(drift, "applied_nft_markers_match_live", lambda path: {"ok": True})
    monkeypatch.setattr(handlers, "mihomo_runtime_satisfies_routing", lambda routing: {"ok": True})
    monkeypatch.setattr(handlers, "_load_subjects_with_overrides", lambda **kwargs: [])
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "fixture")
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "fixture", "traffic_enforcement_guaranteed": False,
    })
    profiles = []
    monkeypatch.setattr(handlers, "load_precompiled_global_mode_profile", lambda mode, **kwargs: profiles.append(mode))
    return SimpleNamespace(receipt=receipt, publish=publish, adapter=adapter, runner=runner, profiles=profiles)


@pytest.mark.parametrize(("applied", "current"), [(False, True), (True, False), (None, False)])
def test_policy_drift_rebuilds_selective_once_through_guarded_job(selective_convergence, applied, current):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.jobs import get_job

    state = selective_convergence
    state.publish(applied)
    state.adapter._vpn_policy_installed = current
    result = public_api.reconcile_current_routing_if_drift(requested_by="runtime_convergence_scheduler")
    assert result["ok"] is True and result["action"] == "reapply_global_mode"
    mutation = result["mutation"]
    assert mutation["stage"] == "commit" and mutation["runtime_state_unchanged"] is False
    assert mutation["apply_id"]
    assert get_job(mutation["job_id"])["input"]["payload"]["check_policy_readiness"] is True
    with db_session() as connection:
        row = connection.execute(
            "SELECT apply_id, status FROM apply_versions WHERE job_id=?", (mutation["job_id"],)
        ).fetchone()
        assert row["apply_id"] == mutation["apply_id"] and row["status"] == "applied"

    receipt = json.loads(state.receipt.read_text(encoding="utf-8"))
    assert receipt["plan_id"] == mutation["apply_id"]
    assert receipt["global_preflight"]["selective_vpn_policy_ready"] is current
    rendered = state.receipt.with_name("applied.nft").read_text(encoding="utf-8")
    assert ("ip daddr @vpn_ipv4 goto fwrouter_vpn " in rendered) is current
    assert ("ip daddr @vpn_ipv4 drop " in rendered) is not current

    second = public_api.reconcile_current_routing_if_drift(requested_by="runtime_convergence_scheduler")
    assert second["ok"] is True and second["action"] == "none" and second["drift_detected"] is False
    assert [name for name, _ in state.runner.calls] == ["dataplane_check", "dataplane_apply"]
    assert state.profiles == []


@pytest.mark.parametrize("race", ["health", "receipt", "mode", "emergency", "unknown"])
def test_policy_recheck_never_forces_or_claims_a_repair(monkeypatch, selective_convergence, race):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_drift as drift, provider_recovery

    state = selective_convergence
    manager = public_api.get_default_job_manager()
    start = manager.start_job_and_wait

    def change_before_start(job_id):
        if race == "health":
            state.adapter._vpn_policy_installed = False
        elif race == "receipt":
            state.publish(True)
        elif race == "mode":
            with db_session() as connection:
                connection.execute("UPDATE routing_global_state SET desired_mode='vpn' WHERE id=1")
        elif race == "emergency":
            monkeypatch.setattr(provider_recovery, "emergency_override", lambda: True)
        else:
            monkeypatch.setattr(drift, "build_global_preflight", lambda **kwargs: {
                "selective_rules": {"requires_vpn_runtime": True}, "selective_vpn_policy_ready": "true",
            })
        return start(job_id)

    monkeypatch.setattr(manager, "start_job_and_wait", change_before_start)
    result = public_api.reconcile_current_routing_if_drift(requested_by="runtime_convergence_scheduler")
    mutation = result["mutation"]
    assert result["drift_detected"] is True and result["action"] == "none"
    assert mutation["runtime_state_unchanged"] is True and mutation["apply_id"] is None
    if race in {"health", "receipt"}:
        assert result["ok"] is True and mutation["stage"] == "validate"
        assert "not reapplied" in result["message"]
    else:
        assert result["ok"] is False
        assert result["error_code"] == ("SELECTIVE_ENFORCEMENT_NOT_READY" if race == "unknown" else "ROUTING_INTENT_STALE")
        if race == "mode":
            assert public_api.get_routing_snapshot()["desired_mode"] == "vpn"
    assert state.runner.calls == [] and state.profiles == []


def test_unavailable_policy_does_not_queue_repeated_writes(monkeypatch, selective_convergence):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_drift as drift

    monkeypatch.setattr(drift, "build_global_preflight", lambda **kwargs: {
        "selective_rules": {"requires_vpn_runtime": True}, "vpn_egress_ready": True,
    })
    with db_session() as connection:
        before = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    for _ in range(2):
        result = public_api.reconcile_current_routing_if_drift()
        assert result["ok"] is False and result["action"] == "none"
        assert result["error_code"] == "SELECTIVE_ENFORCEMENT_NOT_READY"
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before
    assert selective_convergence.runner.calls == []


def test_same_mode_without_policy_recheck_preserves_original_noop(selective_convergence):
    from fwrouter_api.services.jobs import get_job

    result = public_api.set_global_mode("selective", requested_by="runtime_convergence_scheduler")
    assert result["ok"] is True and result["stage"] == "validate"
    assert result["runtime_state_unchanged"] is True and result["apply_id"] is None
    assert "check_policy_readiness" not in get_job(result["job_id"])["input"]["payload"]
    non_boolean = public_api.run_apply_mutation(
        intent=public_api.INTENT_SET_GLOBAL_MODE,
        payload={"mode": "selective", "check_policy_readiness": "true"},
    )
    assert non_boolean["ok"] is True and non_boolean["runtime_state_unchanged"] is True
    assert selective_convergence.runner.calls == []


@pytest.mark.parametrize("group_update", [False, True])
def test_future_subject_projection_keeps_inputs_and_matches_overrides_by_id(group_update):
    from fwrouter_api.services.apply_orchestrator_state import _project_future_subjects

    rows = [{"subject_id": key, "desired_mode": "global"} for key in ("b", "c", "a")]
    user = {"c": {"override_mode": "selective"}}
    server = {"a": {"selected_server_id": "server-a"}}
    routing = {"desired_mode": "direct"}
    enforcement = {"enforcement_level": "unknown"}
    bypass = {"enabled": False}

    def enrich(subject, **kwargs):
        assert kwargs["routing"] is routing
        assert kwargs["runtime_enforcement"] is enforcement
        assert kwargs["bypass_state"] is bypass
        subject["user"] = kwargs["user_override"]
        subject["server"] = kwargs["server_override"]
        return subject

    projected = _project_future_subjects(
        current_subjects=rows, enrich=enrich, routing=routing, user_overrides=user,
        server_overrides=server, runtime_enforcement=enforcement, bypass_state=bypass,
        desired_mode_updates={"a": "vpn", "b": "vpn"} if group_update else None,
    )
    target = "vpn" if group_update else "global"
    assert projected == [
        {"subject_id": "b", "desired_mode": target, "user": None, "server": None},
        {"subject_id": "c", "desired_mode": "global", "user": user["c"], "server": None},
        {"subject_id": "a", "desired_mode": target, "user": None, "server": server["a"]},
    ]
    assert rows == [{"subject_id": key, "desired_mode": "global"} for key in ("b", "c", "a")]

@pytest.mark.parametrize("change", ["selection", "invalid-selection", "deleted", "routing", "unchanged"])
def test_split_recovery_rechecks_selection_and_routing_inside_commit(change):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.apply_orchestrator_commits import _commit_global_mode
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.server_state import get_routing_global_state
    from fwrouter_api.services.vpn_auto_selection_state import SELECTION_REVISION_KEY, read_selection_revision

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET desired_mode='selective', applied_mode='selective'")
        connection.execute("UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
                           "apply_state='clean' WHERE module_name='core'")
        revision = read_core_intent_revision(connection)
        selection = read_selection_revision(connection)
        connection.execute(
            "INSERT INTO apply_versions (apply_id, manifest_path, status, summary_json, core_intent_revision) "
            "VALUES ('repair', 'synthetic', 'applied', '{}', ?)", (revision,),
        )
    before = get_routing_global_state()
    with db_session() as connection:
        if change in {"selection", "invalid-selection"}:
            connection.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES (?, ?)",
                               (SELECTION_REVISION_KEY, "true" if change == "invalid-selection" else str(selection + 1)))
        if change == "routing":
            connection.execute("UPDATE routing_global_state SET desired_mode='direct', apply_state='pending'")
        if change == "deleted":
            connection.execute("DELETE FROM routing_global_state")
    current = get_routing_global_state()
    arguments = dict(mode="selective", expected_core_revision=revision, expected_apply_id="repair",
                     expected_core_snapshot=("enabled", "managed", "clean"), expected_selection_revision=selection,
                     expected_recovery_routing=before)
    if change == "unchanged":
        assert _commit_global_mode(**arguments)["apply_state"] == "clean"
    else:
        reason = "SELECTION_INTENT_STALE" if "selection" in change else "ROUTING_INTENT_STALE"
        with pytest.raises(RuntimeError, match=reason):
            _commit_global_mode(**arguments)
        assert get_routing_global_state() == current


@pytest.mark.parametrize("case", ["missing", "race", "failed", "present", "changed-ip", "stale-ip", "unresolved"])
def test_split_scoped_recovery_never_stages_admin_intent(monkeypatch, case):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_subject_handlers as handlers, dataplane_live

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET desired_mode='direct', applied_mode='direct', apply_state='clean'")
        connection.execute("UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
                           "apply_state='clean' WHERE module_name='core'")
        connection.execute("INSERT INTO subjects (subject_id, subject_type, stable_key, desired_mode, applied_mode, "
                           "apply_state, is_active) VALUES ('lan:test7','lan','lan:test7','direct','direct','clean',1)")
        if case != "unresolved":
            connection.execute("INSERT INTO subject_lan (subject_id, ip_address) VALUES ('lan:test7','192.0.2.21')")
        before = dict(connection.execute("SELECT * FROM subjects WHERE subject_id='lan:test7'").fetchone())

    def project(**kwargs):
        if case == "changed-ip":
            with db_session() as connection:
                connection.execute("UPDATE subject_lan SET ip_address='192.0.2.22' WHERE subject_id='lan:test7'")
        if case == "race":
            with db_session() as connection:
                connection.execute(
                    "INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by) "
                    "VALUES ('lan:test7', 'vpn', datetime('now', '+1 day'), 'user')"
                )
        return [before]

    calls = []
    monkeypatch.setattr(handlers, "_project_mode_change", project)
    monkeypatch.setattr(handlers, "_stage_subject_admin_mode", lambda **kw: pytest.fail("staged"))
    monkeypatch.setattr(handlers, "_commit_subject_admin_mode", lambda **kw: pytest.fail("committed"))
    monkeypatch.setattr(handlers, "_run_pipeline_for_state", lambda **kw: calls.append(kw) or {"ok": case != "failed"})
    ip = "192.0.2.22" if case == "stale-ip" else "192.0.2.21"
    rule = f'ip saddr {ip} goto fwrouter_direct comment "scoped direct override: lan:test7"'
    monkeypatch.setattr(dataplane_live, "_probe_live_global_mode_uncached", lambda: {
        "ok": True, "raw_chain": rule if case in {"present", "stale-ip"} else "",
    })
    result = handlers._execute_set_subject_admin_mode(
        {"job_id": "repair", "requested_by": "startup-scoped-subject-recovery"},
        {"subject_id": "lan:test7", "mode": "direct"},
    )
    assert result["ok"] is (case in {"missing", "present", "stale-ip"})
    assert len(calls) == int(case in {"missing", "failed", "stale-ip"})
    if calls:
        assert calls[0]["input_data"]["restore_scoped_rules"] == {"lan:test7": "direct"}
    with db_session() as connection:
        assert dict(connection.execute("SELECT * FROM subjects WHERE subject_id='lan:test7'").fetchone()) == before
        if case == "race":
            assert connection.execute("SELECT override_mode FROM subject_user_overrides "
                                      "WHERE subject_id='lan:test7'").fetchone()[0] == "vpn"


@pytest.mark.parametrize("change", ["pending", "server", "new-error", "deleted", "revision", "selection", "mismatch"])
def test_split_startup_job_cannot_supersede_newer_global_intent(monkeypatch, change):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import apply_orchestrator_public as public, apply_orchestrator_global_handlers as handlers
    from fwrouter_api.services.server_state import get_routing_global_state
    from fwrouter_api.services.vpn_auto_selection_state import SELECTION_REVISION_KEY

    _seed_clean_direct_server_mode_intent()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET applied_mode='direct', desired_mode='direct'")
        if change == "mismatch":
            connection.execute("UPDATE routing_global_state SET desired_mode='selective'")
    routing = get_routing_global_state(expire_ttl=False)
    monkeypatch.setattr(handlers, "_current_routing_drift", lambda **kw: pytest.fail("stale job reached drift"))
    monkeypatch.setattr(handlers, "_run_pipeline_for_state", lambda **kw: pytest.fail("stale job reached apply"))

    def dispatch(*, intent, payload, requested_by):
        assert len(payload["startup_routing_digest"]) == 64
        with db_session() as connection:
            if change == "selection":
                connection.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES (?, ?)",
                                   (SELECTION_REVISION_KEY, str(payload["expected_selection_revision"] + 1)))
            elif change == "revision":
                connection.execute("UPDATE settings SET value_json=? WHERE key='core.intent_revision'",
                                   (str(payload["expected_core_revision"] + 1),))
            elif change == "pending":
                connection.execute("UPDATE routing_global_state SET desired_mode='vpn', apply_state='pending'")
            elif change == "server":
                connection.execute("UPDATE routing_global_state SET server_mode='fixed'")
            elif change == "new-error":
                connection.execute("UPDATE routing_global_state SET error_code='NEW', apply_state='failed'")
            elif change == "deleted":
                connection.execute("DELETE FROM routing_global_state")
        before = get_routing_global_state(expire_ttl=False)
        result = handlers._execute_set_global_mode({"requested_by": requested_by, "job_id": "repair"}, payload)
        assert before == get_routing_global_state(expire_ttl=False)
        return result

    monkeypatch.setattr(public, "run_apply_mutation", dispatch)
    result = public.apply_global_mode_immediately("direct", requested_by="startup-direct-recovery", startup_routing=routing)
    assert not result["ok"] and result["code"] == {
        "selection": "SELECTION_INTENT_STALE", "revision": "CORE_INTENT_STALE",
    }.get(change, "ROUTING_INTENT_STALE")

from __future__ import annotations

from pathlib import Path

import pytest

from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.services.artifacts import atomic_write_json, atomic_write_text
from fwrouter_api.services.dataplane_nft_constants import REQUIRED_CHAINS
from fwrouter_api.services.runtime import get_runtime_summary, get_scoped_egress_runtime_summary
from fwrouter_api.services.system_summary import build_system_summary


def test_runtime_summary_contains_layout_and_modules(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    summary = get_runtime_summary()

    assert summary["backend"]["layout"]["app_root"] == "/opt/fwrouter-api"
    assert summary["backend"]["database"]["ok"] is True
    assert isinstance(summary["modules"], list)
    assert summary["dataplane"]["state"] == "owned_table_missing"
    assert summary["dataplane"]["supported_modes"]["direct"] is True
    assert summary["dataplane"]["supported_modes"]["selective"] is False
    assert isinstance(summary["dataplane"]["supported_modes"]["vpn"], bool)
    assert summary["traffic_accounting"]["retention_months"] == 12


def test_runtime_summary_survives_optional_adapter_failures(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _adapter_failure():
        raise RuntimeError("private adapter diagnostic")

    monkeypatch.setattr("fwrouter_api.services.runtime._cached_mihomo_health", _adapter_failure)
    monkeypatch.setattr("fwrouter_api.services.runtime._cached_xray_health", _adapter_failure)

    summary = get_runtime_summary()

    assert summary["backend"]["database"]["ok"] is True
    assert summary["mihomo"]["runtime_state"] == "unknown"
    assert summary["mihomo"]["details"] == {
        "adapter": "mihomo",
        "error_code": "MIHOMO_HEALTH_PROBE_FAILED",
    }
    assert summary["xray"]["runtime_state"] == "failed"
    assert summary["xray"]["details"] == {
        "adapter": "xray",
        "error_code": "XRAY_HEALTH_PROBE_FAILED",
    }


def test_runtime_summary_contains_bounded_external_probe_failure(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record

    upsert_external_connection_record({
        "connection_id": "mesh-a",
        "system_id": "mesh-a",
        "label": "Mesh A",
        "connection_type": "external_network_source",
        "runtime_type": "mesh",
        "integration_mode": "command_probe",
        "refresh_mode": "manual",
        "collector_config": {"script_id": "mesh_status"},
    })

    def _adapter_failure(*_args, **_kwargs):
        raise RuntimeError("private adapter diagnostic")

    monkeypatch.setattr("fwrouter_api.services.runtime.probe_external_ingress_runtime", _adapter_failure)

    summary = get_runtime_summary()

    assert summary["backend"]["database"]["ok"] is True
    assert summary["external_ingress"]["mesh-a"] == {
        "ok": False,
        "connection_id": "mesh-a",
        "adapter": "external_ingress",
        "provider": "mesh",
        "runtime_state": "degraded",
        "error_code": "EXTERNAL_INGRESS_PROBE_UNAVAILABLE",
        "message": "External ingress status is unavailable.",
        "details": {},
    }


def test_runtime_summary_does_not_probe_external_ingress_without_connection(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    calls: list[tuple[object, ...]] = []

    def _unexpected_probe(*args, **kwargs):
        calls.append((*args, kwargs))
        raise AssertionError("external ingress probe must require a persisted connection")

    monkeypatch.setattr("fwrouter_api.services.runtime.probe_external_ingress_runtime", _unexpected_probe)

    summary = get_runtime_summary()

    assert summary["external_ingress"] == {}
    assert calls == []


def test_runtime_summary_exposes_dataplane_capability(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    summary = get_runtime_summary()

    assert summary["dataplane"]["dataplane_capability"] == "nft_owned_table"
    assert summary["dataplane"]["capability"] == "nft_owned_table"
    assert summary["dataplane"]["enforcement_level"] == "owned_table_missing"
    assert summary["dataplane"]["traffic_enforcement_guaranteed"] is False
    assert "live_owned_table_missing" in summary["dataplane"]["missing_runtime_requirements"]
    assert summary["dataplane"]["drift"]["detected"] is True
    assert summary["dataplane"]["drift"]["code"] == "ACTIVE_DATAPLANE_MODE_MISMATCH"


def test_runtime_summary_includes_scoped_egress_diagnostics(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    summary = get_runtime_summary()

    assert "scoped_egress" in summary["dataplane"]
    assert "scoped_egress_readiness" in summary["dataplane"]
    assert summary["dataplane"]["scoped_egress"]["state"] == "disabled"
    assert summary["dataplane"]["scoped_egress_readiness"]["state"] in {"ready", "blocked"}


def test_system_summary_reports_runtime_status_instead_of_skeleton(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    summary = build_system_summary()

    assert summary["backend"]["status"] in {"ready", "degraded", "active"}
    assert "runtime" in summary["backend"]["message"].lower()


@pytest.mark.parametrize("names", [(), ("mesh",), ("tunnel", "mesh")])
def test_system_summary_uses_external_ingress_taxonomy_names(
    monkeypatch, tmp_path: Path, isolated_host_observations, names: tuple[str, ...],
) -> None:
    from fwrouter_api.adapters.external_services import providers

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    contracts = {
        name: {"provider": name, "subject_type": "external_network_client", "identity_kind": "provider_ip"}
        for name in names
    }
    monkeypatch.setattr(providers, "EXTERNAL_INGRESS_PROVIDERS", contracts)

    taxonomy = build_system_summary()["subject_taxonomy"]

    assert taxonomy["external_ingress_subjects"] == (["external_network_client"] if names else [])
    assert ("external_network_client" in taxonomy["client_subjects"]) == bool(names)
    assert {item["provider"]: item for item in taxonomy["external_ingress_providers"]} == contracts
    assert "managed_external_ingress_subjects" not in taxonomy
    assert "managed_external_ingress_providers" not in taxonomy


def test_runtime_summary_uses_persisted_subscription_state(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    from fwrouter_api.services.subscription import save_subscription_url

    save_subscription_url("https://example.test/subscription")

    summary = get_runtime_summary()

    assert summary["subscription"]["adapter"] == "http"
    assert summary["subscription"]["refresh_available"] is True
    assert summary["subscription"]["status"] == "idle"
    assert summary["subscription"]["state"]["url_saved"] is True
    assert summary["subscription"]["error_code"] is None


def test_runtime_summary_exposes_automation_flags(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_STARTUP_RECOVERY_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_MAINTENANCE_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_SUBJECT_INVENTORY_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_RUNTIME_CONVERGENCE_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_WATCHDOG_SCHEDULER_ENABLED", "false")
    get_settings.cache_clear()
    initialize_database()

    summary = get_runtime_summary()

    assert summary["automation"]["startup_recovery"]["status"] == "disabled_by_config"
    assert summary["automation"]["startup_live_recovery"]["status"] == "disabled_by_config"
    assert summary["automation"]["startup_apply_reconcile"]["status"] == "disabled_by_config"
    assert summary["automation"]["startup_dnsmasq_reconcile"]["enabled"] is False
    assert (
        summary["automation"]["startup_dnsmasq_reconcile"]["status"]
        == "disabled_by_config"
    )
    assert (
        summary["automation"]["startup_dnsmasq_reconcile"]["phase"]
        == "disabled_by_config"
    )
    assert (
        "disabled by config"
        in summary["automation"]["startup_dnsmasq_reconcile"]["message"]
    )
    assert summary["automation"]["maintenance_scheduler"]["status"] == "disabled_by_config"
    assert summary["automation"]["subject_inventory_scheduler"]["status"] == "disabled_by_config"
    assert summary["automation"]["runtime_convergence_scheduler"]["status"] == "disabled_by_config"
    assert summary["automation"]["watchdog_scheduler"]["status"] == "disabled_by_config"


def test_runtime_summary_marks_temporary_direct_safe_bootstrap_when_not_enforced(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_STARTUP_RECOVERY_ENABLED", "true")
    get_settings.cache_clear()
    initialize_database()

    summary = get_runtime_summary()

    assert summary["automation"]["startup_live_recovery"]["phase"] == "startup_live_recovery_pending"
    assert "temporary direct-safe contour" in summary["automation"]["startup_live_recovery"]["message"]
    assert summary["automation"]["startup_apply_reconcile"]["phase"] == "startup_apply_reconcile_available"
    assert summary["automation"]["startup_dnsmasq_reconcile"]["enabled"] is True
    assert summary["automation"]["startup_dnsmasq_reconcile"]["status"] == "enabled"
    assert summary["automation"]["startup_dnsmasq_reconcile"]["phase"] == "startup_dnsmasq_reconcile"
    assert (
        "separate runtime convergence step"
        in summary["automation"]["startup_dnsmasq_reconcile"]["message"]
    )
    assert summary["automation"]["startup_recovery"]["bootstrap_mode"] == "temporary_direct_safe_bootstrap"
    assert summary["automation"]["startup_recovery"]["phase"] == "startup_live_recovery_pending"
    assert "temporary direct-safe contour" in summary["automation"]["startup_recovery"]["message"]


def test_runtime_summary_exposes_routing_drift(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    monkeypatch.setattr(
        "fwrouter_api.services.runtime.build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_direct_only",
            "traffic_enforcement_guaranteed": False,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": ["active_dataplane_mode_mismatch"],
            "profile": {"profile": "global_v1"},
            "active_mode_matches_intent": False,
            "live_global_mode": "direct",
            "live_selective_default": "direct",
        },
    )

    summary = get_runtime_summary()

    assert summary["dataplane"]["drift"]["detected"] is True
    assert summary["dataplane"]["drift"]["code"] == "ACTIVE_DATAPLANE_MODE_MISMATCH"


def test_system_summary_warns_on_active_dataplane_mode_mismatch(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    monkeypatch.setattr(
        "fwrouter_api.services.system_summary.get_scoped_egress_runtime_summary",
        lambda **_: {
            "readiness": {},
            "runtime_enforcement": {
                "dataplane_capability": "global_policy_v1",
                "capability": "global_policy_v1",
                "enforcement_level": "global_direct_only",
                "traffic_enforcement_guaranteed": False,
                "supported_modes": {"direct": True, "selective": True, "vpn": True},
                "missing_runtime_requirements": ["active_dataplane_mode_mismatch"],
                "profile": {"profile": "global_v1"},
                "active_mode_matches_intent": False,
                "live_global_mode": "direct",
                "live_selective_default": "direct",
            },
        },
    )

    summary = build_system_summary()

    warning_codes = {item["code"] for item in summary["warnings"]}
    assert "FWROUTER_ACTIVE_DATAPLANE_MODE_MISMATCH" in warning_codes


def test_scoped_runtime_projection_opt_in_extracts_only_enforcement_contract(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    dataplane = {
        "adapter": "nft-owned-table",
        "check_ok": True,
        "state": "global_selective_enforced",
        "message": "runtime message",
        "details": {"native_payload": "must-not-escape"},
        "drift": {"detected": False},
        "bypass": {"enabled": False, "opaque": "not enforcement"},
        "scoped_egress": {"state": "ready"},
        "scoped_egress_readiness": {"state": "ready"},
        "dataplane_capability": "global_policy_v1",
        "capability": "global_policy_v1",
        "enforcement_level": "global_selective_enforced",
        "traffic_enforcement_guaranteed": True,
        "supported_modes": {"direct": True, "selective": True, "vpn": True},
        "missing_runtime_requirements": [],
        "profile": {"profile": "global_v1"},
        "active_mode_matches_intent": True,
        "live_global_mode": "selective",
        "live_selective_default": "vpn",
        "selective_vpn_ready": True,
        "selective_degraded": False,
    }
    runtime_snapshot = {
        "dataplane": dataplane,
        "core_bypass": {"enabled": False},
        "routing": {"desired_mode": "selective"},
    }
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.get_runtime_summary",
        lambda: runtime_snapshot,
    )

    default_projection = get_scoped_egress_runtime_summary()
    internal_projection = get_scoped_egress_runtime_summary(include_runtime_enforcement=True)

    assert set(default_projection) == {"diagnostics", "readiness", "core_bypass", "routing"}
    assert internal_projection["diagnostics"] == {"state": "ready"}
    assert internal_projection["readiness"] == {"state": "ready"}
    enforcement = internal_projection["runtime_enforcement"]
    assert enforcement["enforcement_level"] == "global_selective_enforced"
    assert enforcement["selective_vpn_ready"] is True
    assert "adapter" not in enforcement
    assert "details" not in enforcement
    assert "bypass" not in enforcement


def test_scoped_runtime_projection_keeps_bypass_only_for_active_bypass(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    bypass = {"enabled": True, "reason": "operator"}
    dataplane = {
        "dataplane_capability": "nft_owned_table",
        "capability": "nft_owned_table",
        "enforcement_level": "bypass_direct_safe",
        "traffic_enforcement_guaranteed": False,
        "supported_modes": {"direct": True, "selective": False, "vpn": False},
        "missing_runtime_requirements": [],
        "profile": {"profile": "bypass"},
        "bypass_active": True,
        "bypass": bypass,
        "state": "summary-only-state",
    }
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.get_runtime_summary",
        lambda: {"dataplane": dataplane, "core_bypass": bypass},
    )

    projected = get_scoped_egress_runtime_summary(include_runtime_enforcement=True)

    assert projected["runtime_enforcement"]["bypass"] == bypass
    assert projected["runtime_enforcement"]["bypass_active"] is True
    assert "state" not in projected["runtime_enforcement"]


def test_runtime_enforcement_projection_preserves_applied_mode_contracts(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services.dataplane_global import build_applied_runtime_enforcement
    from fwrouter_api.services.runtime import _runtime_enforcement_from_summary

    for mode in ("direct", "selective", "vpn"):
        routing = {"desired_mode": mode, "applied_mode": mode, "selective_default": "vpn"}
        preflight = {
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "can_prepare_global_vpn": True,
            "vpn_policy_installed": True,
            "vpn_egress_ready": True,
            "selective_degraded": False,
            "selective_vpn_ready": True,
            "profile": {"profile": "global_v1"},
            "missing": [],
            "missing_by_mode": {},
        }
        enforcement = build_applied_runtime_enforcement(
            routing=routing,
            preflight=preflight,
            live_mode_probe={"ok": True, "mode": mode, "selective_default": "vpn"},
        )
        runtime_snapshot = {
            "core_bypass": {"enabled": False},
            "dataplane": {
                "adapter": "nft-owned-table",
                "state": enforcement["enforcement_level"],
                "details": {"runtime_probe": "summary-only"},
                "drift": {"detected": False},
                "bypass": {"enabled": False},
                "scoped_egress": {},
                "scoped_egress_readiness": {},
                **enforcement,
            },
        }
        assert _runtime_enforcement_from_summary(runtime_snapshot) == enforcement


def test_runtime_enforcement_reports_confirmed_fail_closed_vpn_policy_without_egress(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services.dataplane_global import build_applied_runtime_enforcement

    result = build_applied_runtime_enforcement(
        routing={"desired_mode": "vpn", "applied_mode": "vpn"},
        preflight={
            "can_enforce_global_direct": True,
            "can_enforce_global_selective": True,
            "can_enforce_global_vpn": True,
            "can_prepare_global_vpn": True,
            "vpn_policy_installed": True,
            "vpn_egress_ready": False,
            "vpn_egress_missing": ["mihomo_global_egress_missing"],
            "profile": {"profile": "global_v1"},
            "missing": [],
        },
        live_mode_probe={"ok": True, "mode": "vpn"},
    )
    assert result["enforcement_level"] == "global_vpn_fail_closed"
    assert result["traffic_enforcement_guaranteed"] is True
    assert result["vpn_egress_ready"] is False


def test_system_summary_reuses_runtime_enforcement_projection(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    import fwrouter_api.services.runtime as runtime_service
    calls = []
    original = runtime_service.build_runtime_enforcement_state

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime_service, "build_runtime_enforcement_state", counted)
    monkeypatch.setattr("fwrouter_api.services.system_summary.build_runtime_enforcement_state", counted)

    summary = build_system_summary()

    assert len(calls) == 1
    assert summary["backend"]["runtime_enforcement"] == runtime_service._runtime_enforcement_from_summary(get_runtime_summary())


def test_system_summary_falls_back_when_runtime_enforcement_projection_is_malformed(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    fallback = {
        "dataplane_capability": "global_policy_v1",
        "capability": "global_policy_v1",
        "enforcement_level": "global_direct_only",
        "traffic_enforcement_guaranteed": False,
        "supported_modes": {"direct": True, "selective": False, "vpn": False},
        "missing_runtime_requirements": ["live_owned_table_missing"],
        "profile": {"profile": "global_v1"},
        "active_mode_matches_intent": False,
    }
    calls = []
    malformed_runtime = {
        "core_bypass": {"enabled": False},
        "dataplane": {
            "dataplane_capability": "nft_owned_table",
            "capability": "nft_owned_table",
            "enforcement_level": "bypass_direct_safe",
            "traffic_enforcement_guaranteed": False,
            "supported_modes": {"direct": True, "selective": False, "vpn": False},
            "missing_runtime_requirements": [],
            "profile": {"profile": "bypass"},
            "bypass_active": True,
            "bypass": {"enabled": False},
        },
    }
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.get_runtime_summary",
        lambda: malformed_runtime,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.system_summary.build_runtime_enforcement_state",
        lambda: calls.append(1) or fallback,
    )

    summary = build_system_summary()

    assert summary["backend"]["runtime_enforcement"] == fallback
    assert calls == [1]


def test_runtime_summary_reuses_short_ttl_cache(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    calls: list[int] = []

    def _load() -> dict[str, object]:
        calls.append(1)
        return {"calls": len(calls)}

    monkeypatch.setattr("fwrouter_api.services.runtime._build_runtime_summary", _load)

    first = get_runtime_summary()
    second = get_runtime_summary()

    assert first == {"calls": 1}
    assert second == {"calls": 1}
    assert len(calls) == 1


def test_system_summary_reuses_short_ttl_cache(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    calls: list[int] = []

    def _load(*, schema_summary=None) -> dict[str, object]:
        calls.append(1)
        return {"calls": len(calls), "schema_ok": bool((schema_summary or {}).get("ok", True))}

    monkeypatch.setattr("fwrouter_api.services.system_summary._build_system_summary_uncached", _load)

    first = build_system_summary()
    second = build_system_summary()

    assert first == {"calls": 1, "schema_ok": True}
    assert second == {"calls": 1, "schema_ok": True}
    assert len(calls) == 1


def test_runtime_summary_checks_applied_dataplane_artifacts(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
    unavailable_live_mode_observation,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    settings = get_settings()
    generated_dir = settings.paths.generated_dir / "dataplane"
    last_good_dir = settings.paths.state_dir / "last-good" / "dataplane"

    atomic_write_text(last_good_dir / "last-good.nft", "table inet fwrouter_v2 {}\n")
    atomic_write_json(
        generated_dir / "applied-manifest.json",
        {
            "routing_global_state": {"desired_mode": "direct", "applied_mode": "direct"},
            "global_preflight": {
                "profile": {"profile": "global_v1"},
                "missing": [],
                "can_enforce_global_direct": True,
                "can_enforce_global_selective": False,
                "can_enforce_global_vpn": False,
            },
        },
    )
    from fwrouter_api.services.servers import ensure_routing_global_state
    from fwrouter_api.db.connection import db_session

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime.read_live_dataplane_payload",
        lambda: {
            "ok": True,
            "message": "applied manifest ok",
            "table_exists": True,
            "required_chains": dict.fromkeys(REQUIRED_CHAINS, True),
        },
    )

    summary = get_runtime_summary()

    assert summary["dataplane"]["check_ok"] is True
    assert summary["dataplane"]["message"] == "applied manifest ok"


def test_runtime_summary_recomputes_selective_enforcement_from_applied_rules(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    settings = get_settings()
    generated_dir = settings.paths.generated_dir / "dataplane"
    last_good_dir = settings.paths.state_dir / "last-good" / "dataplane"

    atomic_write_text(last_good_dir / "last-good.nft", "table inet fwrouter_v2 {}\n")
    atomic_write_json(
        generated_dir / "applied-manifest.json",
        {
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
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
    from fwrouter_api.services.servers import ensure_routing_global_state
    from fwrouter_api.db.connection import db_session

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime.read_live_dataplane_payload",
        lambda: {
            "ok": True,
            "message": "applied manifest ok",
            "table_exists": True,
            "required_chains": dict.fromkeys(REQUIRED_CHAINS, True),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_status.probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "selective",
            "selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_selective_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {"profile": "global_v1"},
            "active_mode_matches_intent": True,
            "live_global_mode": "selective",
            "live_selective_default": "direct",
        },
    )

    summary = get_runtime_summary()

    assert summary["dataplane"]["enforcement_level"] == "global_selective_enforced"
    assert summary["dataplane"]["traffic_enforcement_guaranteed"] is True
    assert summary["dataplane"]["drift"]["detected"] is False


def test_runtime_summary_prefers_persisted_routing_over_stale_applied_manifest(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    settings = get_settings()
    generated_dir = settings.paths.generated_dir / "dataplane"
    last_good_dir = settings.paths.state_dir / "last-good" / "dataplane"

    atomic_write_text(last_good_dir / "last-good.nft", "table inet fwrouter_v2 {}\n")
    atomic_write_json(
        generated_dir / "applied-manifest.json",
        {
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "direct",
                "selective_default": "direct",
            },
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

    from fwrouter_api.services.servers import ensure_routing_global_state
    from fwrouter_api.db.connection import db_session

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime.read_live_dataplane_payload",
        lambda: {
            "ok": True,
            "message": "live selective ok",
            "table_exists": True,
            "required_chains": dict.fromkeys(REQUIRED_CHAINS, True),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_status.probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "selective",
            "selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_selective_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {"profile": "global_v1"},
            "active_mode_matches_intent": True,
            "live_global_mode": "selective",
            "live_selective_default": "direct",
        },
    )

    summary = get_runtime_summary()

    assert summary["routing"]["applied_mode"] == "selective"
    assert summary["dataplane"]["enforcement_level"] == "global_selective_enforced"
    assert summary["dataplane"]["drift"]["detected"] is False


def test_runtime_summary_projects_core_and_vpn_modules_from_live_runtime(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    settings = get_settings()
    generated_dir = settings.paths.generated_dir / "dataplane"
    last_good_dir = settings.paths.state_dir / "last-good" / "dataplane"

    atomic_write_text(last_good_dir / "last-good.nft", "table inet fwrouter_v2 {}\n")
    atomic_write_json(
        generated_dir / "applied-manifest.json",
        {
            "routing_global_state": {
                "desired_mode": "selective",
                "applied_mode": "selective",
                "selective_default": "direct",
            },
            "extra": {"rules_effective": {"selective_default": "direct", "rules": []}},
        },
    )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime._cached_mihomo_health",
        lambda: type(
            "_Health",
            (),
            {
                "runtime_state": type("_State", (), {"value": "running"})(),
                "message": "mihomo running",
                "details": {"adapter": "fake", "config": {"redir_port": 5202, "tproxy_port": 5203, "tun_enabled": True}, "selectors": {"vpn_global_exists": True, "vpn_global_targets_count": 1, "vpn_global_has_vpn_auto": True}},
                "active_server_id": "server-1",
            },
        )(),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.read_live_dataplane_payload",
        lambda: {
            "ok": True,
            "message": "live selective ok",
            "table_exists": True,
            "required_chains": dict.fromkeys(REQUIRED_CHAINS, True),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_status.probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "selective",
            "selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime.build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_selective_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {"profile": "global_v1"},
            "active_mode_matches_intent": True,
            "live_global_mode": "selective",
            "live_selective_default": "direct",
        },
    )

    summary = get_runtime_summary()
    modules = {item["module_name"]: item for item in summary["modules"]}

    assert modules["core"]["runtime_state"] == "running"
    assert modules["core"]["state_source"] == "runtime_projection"
    assert modules["vpn"]["runtime_state"] == "running"
    assert modules["vpn"]["state_source"] == "runtime_projection"


def test_runtime_summary_exposes_split_transparent_tcp_udp_status(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    monkeypatch.setattr(
        "fwrouter_api.services.runtime.build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_selective_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {
                "profile": "global_v1",
                "mihomo": {
                    "contours": {
                        "transparent_contour_ready": False,
                        "transparent_tcp_ready": False,
                        "transparent_udp_ready": True,
                    }
                },
            },
            "active_mode_matches_intent": True,
            "live_global_mode": "selective",
            "live_selective_default": "direct",
        },
    )

    summary = get_runtime_summary()

    assert summary["dataplane"]["profile"]["mihomo"]["contours"]["transparent_tcp_ready"] is False
    assert summary["dataplane"]["profile"]["mihomo"]["contours"]["transparent_udp_ready"] is True


def test_core_summary_survives_optional_container_probe_failures(monkeypatch, isolated_host_observations):
    import httpx
    from fwrouter_api.services import runtime

    def no_controller():
        raise httpx.ConnectError("private endpoint")

    def no_docker():
        raise FileNotFoundError("sensitive path")

    monkeypatch.setattr(runtime, "_cached_mihomo_health", no_controller)
    monkeypatch.setattr(runtime, "_cached_xray_health", no_docker)
    summary = runtime._build_runtime_summary()
    assert summary["backend"]["database"]["ok"] is True
    assert summary["dataplane"]["supported_modes"]["direct"] is True
    assert summary["mihomo"]["runtime_state"] == "unknown"
    assert summary["xray"]["runtime_state"] == "failed"
    assert summary["xray"]["traffic_available"] is False
    assert "private endpoint" not in repr(summary) and "sensitive path" not in repr(summary)


def test_split_runtime_summary_preserves_unsettled_state_and_external_owners(monkeypatch):
    from types import SimpleNamespace
    from fwrouter_api.services import runtime

    pending = {"module_name": "core", "lifecycle_mode": "managed", "runtime_state": "running",
               "apply_state": "pending", "status_text": "pending proof"}
    external = {**pending, "module_name": "vpn", "lifecycle_mode": "external", "runtime_state": "not_configured"}
    failed = {**pending, "module_name": "xray", "apply_state": "failed", "error_code": "UNSETTLED"}
    health = SimpleNamespace(runtime_state="running")
    monkeypatch.setattr(runtime, "managed_component_available", lambda key: key != "xray")
    core, vpn, xray = runtime._project_module_runtime(
        [pending, external, failed], runtime_enforcement={"enforcement_level": "global_selective_enforced"},
        bypass={}, mihomo_health=health, xray_health=health,
    )
    assert core["apply_state"] == "pending" and core["status_text"] == "pending proof"
    assert vpn == {**external, "state_source": "database"}
    assert xray["runtime_state"] == "degraded" and xray["apply_state"] == "failed"
    assert xray["error_code"] == "UNSETTLED" and failed["runtime_state"] == "running"


def test_split_runtime_ingress_failure_is_scoped_and_sanitized(mesh_ingress, monkeypatch, isolated_host_observations):
    from fwrouter_api.services import runtime

    def observe(provider, *, connection_id, collector_config):
        if connection_id == "broken":
            raise ValueError("private diagnostic")
        return {"ok": True, "provider": provider, "connection_id": connection_id}

    connections = [
        {"connection_type": "external_network_source", "runtime_type": "mesh", "connection_id": item,
         "integration_mode": "command_probe"}
        for item in ("broken", "working")
    ]
    connections.extend([
        {**connections[0], "connection_id": "push", "integration_mode": "api_push"},
        {**connections[0], "connection_id": "metrics", "runtime_type": "fw_metrics"},
        {**connections[0], "connection_id": "observer", "collector_config": {"dns_events_source": True}},
    ])
    monkeypatch.setattr("fwrouter_api.services.external_connections_registry.list_external_connections",
                        lambda **kwargs: connections)
    monkeypatch.setattr(runtime, "probe_external_ingress_runtime", observe)
    summary = runtime._build_runtime_summary()
    assert summary["backend"]["database"]["ok"] is True
    assert set(summary["external_ingress"]) == {"broken", "working"}
    assert summary["external_ingress"]["broken"]["ok"] is False
    assert summary["external_ingress"]["working"]["ok"] is True
    assert "private diagnostic" not in repr(summary)

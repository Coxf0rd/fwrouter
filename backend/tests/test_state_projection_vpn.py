from __future__ import annotations

from fwrouter_api.services.state_projection import build_vpn_state_projection
from fwrouter_api.services.state_snapshot import StateSnapshot


def test_unconfigured_vpn_projection_does_not_probe_or_fabricate_health(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
    calls = {"health": 0}

    def forbidden_health(_adapter):
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    monkeypatch.setattr("fwrouter_api.services.state_projection._safe_health", forbidden_health)

    vpn = build_vpn_state_projection()["vpn"]

    assert calls["health"] == 0
    assert vpn["observation"]["state"] == "not_configured"
    assert vpn["observation"]["source"] == "configuration"
    assert vpn["observation"]["observed_at"] is None
    assert vpn["reconcile"]["state"] == "not_applicable"
    assert vpn["projection"]["state"] == "unknown"
    assert vpn["projection"]["severity"] == "none"
    assert vpn["intent"]["mode"] is None
    assert vpn["intent"]["source"] == "configuration"
    assert vpn["intent"]["mode"] is None
    assert vpn["intent"]["source"] == "configuration"


def test_module_runtime_context_skips_unconfigured_vpn_probe_but_checks_core(monkeypatch) -> None:
    from fwrouter_api.adapters.mihomo import MihomoRuntimeState
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import state_projection

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")

    calls = {"health": 0, "core": 0}

    def forbidden_health(_adapter):
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    def core_probe(**kwargs):
        calls["core"] += 1
        assert kwargs["mihomo_health"].runtime_state == MihomoRuntimeState.NOT_CONFIGURED
        return {"traffic_enforcement_guaranteed": False, "enforcement_level": "owned_table_missing"}

    monkeypatch.setattr(state_projection, "_safe_health", forbidden_health)
    monkeypatch.setattr(state_projection, "build_runtime_enforcement_state", core_probe)

    context = state_projection._module_runtime_context()

    assert calls == {"health": 0, "core": 1}
    assert context["vpn"]["observed_state"] == "not_configured"
    assert context["vpn"]["source"] == "configuration"
    assert context["vpn"]["observed_at"] is None


def test_vpn_projection_uses_canonical_runtime_identity(monkeypatch) -> None:
    snapshot = StateSnapshot()
    monkeypatch.setattr(snapshot, "module", lambda _name: {"module_name": "vpn", "desired_state": "enabled"})
    monkeypatch.setattr(
        snapshot,
        "routing_global_state",
        lambda: {"desired_mode": "vpn", "server_mode": "auto", "active_auto_server_id": "canonical-server"},
    )
    monkeypatch.setattr(
        snapshot,
        "mihomo_health",
        lambda: {"runtime_state": "running", "active_server_id": "mihomo-selector-target"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._server_id_for_runtime_target",
        lambda target: "canonical-server" if target == "mihomo-selector-target" else target,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._read_server_runtime_summary_readonly",
        lambda server_id: {"server_id": server_id} if server_id else {},
    )

    vpn = build_vpn_state_projection(snapshot=snapshot)["vpn"]

    assert vpn["observation"]["evidence"]["server_health"]["active_matches_selected"] is True
    assert vpn["observation"]["evidence"]["server_health"]["active"] == {"server_id": "canonical-server"}
    assert vpn["effective"]["active_server_id"] == "mihomo-selector-target"

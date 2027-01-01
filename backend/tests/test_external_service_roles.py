from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from _test_support import configure_test_state_dir
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.main import create_app
from fwrouter_api.services import api_client_registry, external_collectors, runtime_adapters, traffic
from fwrouter_api.services.external_connections_registry import get_external_connection
from fwrouter_api.services.presentation_client_list_admission import LOCAL_AUTHORITY
from fwrouter_api.services.ui_display_settings import preview_custom_external_connection
from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError


BASE = "/api/v2/ui/external-connections"


def _draft(kind, **fields):
    return {"connection_id": "sample", "connection_type": kind, "label": "Same name",
            "system_id": "unrelated", "runtime_type": "third-party", **fields}


@pytest.mark.parametrize(("kind", "target", "role", "operations"), [
    ("external_management", "", "management_client", ["management_api"]),
    ("external_network_source", "", "network_source", ["describe_network", "traffic_samples"]),
    ("external_vpn_module", "mihomo", "vpn_dataplane", ["transparent_proxy", "traffic_samples", "adapter_response"]),
    ("external_vpn_module", "xray", "explicit_client_runtime", ["explicit_client_endpoints", "traffic_samples"]),
    ("display_only", "", "display_only", []),
])
def test_preview_and_saved_contract_use_registered_role(monkeypatch, tmp_path, kind, target, role, operations):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(runtime_adapters, "active_runtime_adapter_for_replacement_target", lambda _: None)
    client = TestClient(create_app(enable_startup_tasks=False))
    payload = _draft(kind, replacement_target=target, capabilities={"supports_selector_api": True})
    preview = client.post(f"{BASE}/preview", json=payload).json()["data"]["contract"]
    assert get_external_connection("sample") is None
    assert client.put(f"{BASE}/sample", json=payload).json()["ok"]
    assert client.patch(f"{BASE}/sample", json={"label": "Renamed", "system_id": "new"}).json()["ok"]
    saved = client.get(f"{BASE}/sample/contract").json()["data"]
    assert saved["contract"] == saved["external_connection"]["api_guide"] == preview
    assert preview["connection_id"] == "sample" and preview["contract_version"] == 1
    assert preview["role"] == role and preview["operations"] == operations
    assert preview["delivery"]["initiator"] == ("external_service" if operations else None)
    assert preview["api_access"]["grants_access"] is False
    routes = preview["api_access"]["registry_routes"]
    if kind == "external_management":
        assert preview["api_access"]["local_authority"] == LOCAL_AUTHORITY
        assert preview["api_access"]["adapter_id"] == "api_v2"
        assert {route["path"]: route["scope"] for route in routes} == {
            "/events/secure/recent": "events.read",
            "/ui/settings/client-list": "ui.client-list.write",
        }
        assert {route["scope"] for route in routes} <= api_client_registry.SUPPORTED_SCOPES
        assert "traffic_samples" not in preview["collection"]["accepted_payload"]
    else:
        assert routes == []
    if "traffic_samples" in operations:
        assert preview["traffic_accounting"]["body"]["use_script"] is False
        assert preview["traffic_accounting"]["body"]["collector"] == "external_connection:sample"
    else:
        assert "traffic_accounting" not in preview


def test_unassigned_runtime_cannot_claim_an_implicit_target(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    client = TestClient(create_app(enable_startup_tasks=False))
    payload = _draft("external_vpn_module", endpoints={"tcp_redir_port": "12001"})
    for attributes in ({}, {"replacement_target": " "}, {"replaces": "mihomo"}):
        invalid = {**payload, **attributes}
        assert not client.post(f"{BASE}/preview", json=invalid).json()["ok"]
        assert not client.put(f"{BASE}/sample", json=invalid).json()["ok"]
        assert get_external_connection("sample") is None

    # Previously stored rows without a target can be assigned once, explicitly.
    from fwrouter_api.db.connection import db_session
    with db_session() as connection:
        connection.execute(
            """INSERT INTO external_connections (connection_id, system_id, label, connection_type, value_json)
               VALUES ('sample', 'sample', 'Example', 'external_vpn_module', '{}')"""
        )
    assert client.patch(f"{BASE}/sample", json={"replacement_target": "mihomo"}).json()["ok"]
    assert get_external_connection("sample")["replacement_target"] == "mihomo"
    assert not client.patch(f"{BASE}/sample", json={"replacement_target": "xray"}).json()["ok"]
    assert get_external_connection("sample")["replacement_target"] == "mihomo"


def test_preflight_reports_legacy_target_and_unbound_external_client(monkeypatch, tmp_path):
    from fwrouter_api.db.connection import db_session

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO external_connections
               (connection_id, system_id, label, connection_type, replacement_target, value_json)
               VALUES ('legacy-vpn', 'legacy-vpn', 'Legacy VPN', 'external_vpn_module', 'missing', '{}')"""
        )
        connection.execute(
            """INSERT INTO subjects
               (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name,
                desired_mode, runtime_state, is_active, metadata_json)
               VALUES ('legacy-peer', 'external_network_client', 'external_network_source', 'mesh',
                       'legacy-peer', 'Legacy peer', 'global', 'inactive', 0, '{}')"""
        )
    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.get(f"{BASE}/preflight").json()
    assert response["ok"] is False
    assert response["data"]["ok"] is False
    assert {issue["code"] for issue in response["data"]["issues"]} == {
        "EXTERNAL_VPN_TARGET_INVALID", "EXTERNAL_CLIENT_CONNECTION_INVALID",
    }
    repaired = client.patch(f"{BASE}/legacy-vpn", json={"replacement_target": "mihomo"}).json()
    assert repaired["ok"]
    assert get_external_connection("legacy-vpn")["replacement_target"] == "mihomo"


def test_runtime_role_follows_registered_target_without_resolving_runtime(monkeypatch):
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    runtime_adapters.register_runtime_adapter(runtime_adapters.RuntimeAdapterRegistration(
        role="explicit_client_runtime", adapter_id="custom", replacement_targets=frozenset({"other"}),
        priority=1, capabilities=frozenset(), resolver=lambda: pytest.fail("preview must not probe"),
    ))
    assert runtime_adapters.runtime_replacement_choices() == [
        {"role": "explicit_client_runtime", "target": "other", "default": False},
    ]
    draft = _draft("external_vpn_module", replacement_target="other", runtime_type="mihomo")
    guide = preview_custom_external_connection(draft)["contract"]
    assert guide["role"] == "explicit_client_runtime"
    assert guide["routing_adapter"] is None and "vpn_egress" not in guide["example_config_line"]
    assert guide["adapter_operations"]["manage_clients"] == "external.client"
    with pytest.raises(ExternalConnectionValidationError):
        preview_custom_external_connection({**draft, "replacement_target": "unregistered"})


def test_accounting_contract_has_no_direct_push_or_inventory_requirement():
    config = {"url": "http://127.0.0.1:9393", "accounting_source": True, "apply_traffic": True}
    draft = _draft("external_network_source", collector_config=config,
                   integration_mode="http_poll", refresh_mode="interval")
    unavailable = preview_custom_external_connection(draft)["validation"]
    assert not unavailable["ok"]
    assert "compatible_metrics_endpoint" in unavailable["readiness"]["missing_fields"]
    result = preview_custom_external_connection({**draft, "runtime_type": "standard_http_v1"})
    assert result["validation"]["ok"]
    guide = result["contract"]
    assert "client_source" not in result["validation"]["readiness"]["missing_fields"]
    assert guide["role"] == "traffic_accounting" and guide["operations"] == ["accounting_snapshot"]
    assert guide["delivery"]["initiator"] == "fwrouter" and guide["delivery"]["collector_applies_traffic"]
    assert "body" not in guide["traffic_accounting"]
    with pytest.raises(ExternalConnectionValidationError):
        preview_custom_external_connection({**draft, "connection_type": "external_management"})


def test_display_only_never_runs_collectors(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    client = TestClient(create_app(enable_startup_tasks=False))
    draft = _draft("display_only", integration_mode="command_probe", refresh_mode="interval",
                   collector_config={"script_id": "unused"})
    assert client.put(f"{BASE}/sample", json=draft).json()["ok"]
    monkeypatch.setattr(external_collectors, "_run_command_json", lambda *a, **k: pytest.fail("probe"))
    assert external_collectors._load_interval_external_systems() == []
    result = external_collectors.run_external_connection_collector("sample")
    assert result["error_code"] == "EXTERNAL_COLLECTION_UNSUPPORTED"


@pytest.mark.parametrize(("kind", "target", "metadata", "error"), [
    ("display_only", "", {}, "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED"),
    ("external_management", "", {"role": "vpn_dataplane"}, "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED"),
    ("external_vpn_module", "missing", {}, "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED"),
    ("external_vpn_module", "mihomo", {"connection_id": "other"}, "EXTERNAL_CONNECTION_ID_MISMATCH"),
    ("external_network_source", "", {"watchdog_signal": "dataplane"}, "EXTERNAL_WATCHDOG_SIGNAL_UNSUPPORTED"),
    ("external_network_source", "", {"source": "nftables"}, "EXTERNAL_WATCHDOG_SIGNAL_UNSUPPORTED"),
    ("external_network_source", "", {"watchdog_signal": "external_vpn_module_response"}, "EXTERNAL_WATCHDOG_SIGNAL_UNSUPPORTED"),
    ("external_vpn_module", "xray", {"watchdog_signal": "adapter_response"}, "EXTERNAL_WATCHDOG_SIGNAL_UNSUPPORTED"),
    ("external_vpn_module", "mihomo", {"watchdog_signal": "adapter_response"}, None),
    ("external_vpn_module", "", {}, "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED"),
    ("external_network_source", "", {"role": "vpn_dataplane", "connection_type": "external_vpn_module"}, None),
])
def test_bound_sample_uses_registry_role(monkeypatch, kind, target, metadata, error):
    system = _draft(kind, replacement_target=target)
    monkeypatch.setattr(traffic, "get_external_connection", lambda _: system)
    sample = traffic.TrafficCounterSample("sample:1", "lan:1", "vpn", 15, 2, metadata)
    bound, failure = traffic._bind_external_connection_metadata(sample, collector="external_connection:sample")
    if error:
        assert bound is None and failure["code"] == error
    else:
        assert failure is None
        assert bound.metadata["role"] == preview_custom_external_connection(system)["contract"]["role"]
        assert bound.metadata["connection_type"] == kind


def test_unbound_sample_cannot_assert_external_watchdog_authority():
    sample = traffic.TrafficCounterSample("sample:1", "lan:1", "vpn", 1, 0,
                                          {"watchdog_signal": "external_vpn_module_response"})
    _, failure = traffic._bind_external_connection_metadata(sample, collector="api")
    assert failure["code"] == "EXTERNAL_CONNECTION_ID_REQUIRED"

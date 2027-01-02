from __future__ import annotations

import json

from fwrouter_api.services.external_ingress import (
    external_ingress_clients_from_payload,
    probe_external_ingress_runtime,
)
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache


class _FakeScriptResult:
    def __init__(self, script_id: str, stdout: str, *, returncode: int = 0, stderr: str = "") -> None:
        self.script_id = script_id
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "script_id": self.script_id,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "ok": self.ok,
        }


def test_external_ingress_mapper_uses_registry_contract(mesh_ingress) -> None:
    clients = external_ingress_clients_from_payload(
        "mesh",
        {
            "Peer": {
                "peer-a": {
                    "ID": "peer-a",
                    "HostName": "phone",
                    "Online": True,
                    "Addresses": ["100.64.0.21"],
                    "UsesExitNode": True,
                },
                "peer-b": {
                    "ID": "peer-b",
                    "Online": False,
                    "Addresses": ["100.64.0.22"],
                },
            },
        },
        connection_id="connection-a",
    )

    assert clients == [
        {
            "provider": "mesh",
            "connection_id": "connection-a",
            "provider_node_id": "peer-a",
            "subject_type": "external_network_client",
            "subject_id_prefix": "connection-a:",
            "stable_key": "peer-a",
            "display_name": "phone",
            "ip_address": "100.64.0.21",
            "user_name": None,
            "online": True,
            "routing_hint": True,
            "import_reason": "routing_hint",
            "source_json": {
                "ID": "peer-a",
                "HostName": "phone",
                "Online": True,
                "Addresses": ["100.64.0.21"],
                "UsesExitNode": True,
            },
        }
    ]


def test_external_ingress_include_all_reports_inventory_only_admission(mesh_ingress) -> None:
    peers = [
        {"ID": "routed-offline", "Online": False, "UsesExitNode": True},
        {"ID": "observed-online", "Online": True, "Addresses": ["192.0.2.21"]},
        {"ID": "offline-with-address", "Online": False, "Addresses": ["192.0.2.22"]},
        {"ID": "offline-id-only", "Online": False},
        {"ID": "online-id-only", "Online": True},
    ]

    def readback(*, include_all_peers=False):
        rows = external_ingress_clients_from_payload(
            "mesh", {"Peers": peers}, connection_id="synthetic-ingress",
            include_all_peers=include_all_peers,
        )
        return [
            (row["stable_key"], row["ip_address"], row["online"], row["routing_hint"], row["import_reason"])
            for row in rows
        ]

    default = [
        ("routed-offline", "", False, True, "routing_hint"),
        ("observed-online", "192.0.2.21", True, False, "online_provider_ip"),
    ]
    assert readback() == default
    assert readback(include_all_peers=True) == [
        *default,
        ("offline-with-address", "192.0.2.22", False, False, "include_all_peers"),
        ("offline-id-only", "", False, False, "include_all_peers"),
        ("online-id-only", "", True, False, "include_all_peers"),
    ]


def test_external_ingress_mapper_requires_connection_id(mesh_ingress) -> None:
    clients = external_ingress_clients_from_payload(
        "mesh",
        {
            "Peer": {
                "peer-a": {
                    "ID": "peer-a",
                    "HostName": "phone",
                    "Online": True,
                    "Addresses": ["100.64.0.21"],
                    "UsesExitNode": True,
                },
            },
        },
    )

    assert clients == []


def test_external_ingress_probe_requires_connection_id(mesh_ingress, monkeypatch) -> None:
    clear_live_probe_cache()

    def _fake_run(script_id: str, extra_args=None):
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.external_ingress.DEFAULT_SCRIPT_RUNNER.run", _fake_run)

    result = probe_external_ingress_runtime("mesh")

    assert result["ok"] is False
    assert result["connection_id"] is None
    assert result["runtime_state"] == "not_configured"
    assert result["error_code"] == "EXTERNAL_INGRESS_CONNECTION_REQUIRED"


def test_external_ingress_probe_normalizes_runtime_adapter_failure(mesh_ingress, monkeypatch) -> None:
    clear_live_probe_cache()

    def _runtime_failure(*_args, **_kwargs):
        raise RuntimeError("private adapter diagnostic")

    monkeypatch.setattr(
        "fwrouter_api.services.external_ingress.DEFAULT_SCRIPT_RUNNER.run",
        _runtime_failure,
    )

    result = probe_external_ingress_runtime("mesh", connection_id="connection-a")

    assert result["ok"] is False
    assert result["runtime_state"] == "not_configured"
    assert result["error_code"] == "MESH_SCRIPT_ERROR"
    assert "private adapter diagnostic" not in repr(result)


def test_external_ingress_probe_uses_generic_runtime(mesh_ingress, monkeypatch) -> None:
    clear_live_probe_cache()
    payload = {
        "Self": {
            "HostName": "fwrouter-mesh",
            "Online": True,
            "BackendState": "Running",
            "Addresses": ["100.64.0.12"],
        },
        "Peer": {
            "peer-a": {
                "ID": "peer-a",
                "HostName": "phone",
                "Online": True,
                "Addresses": ["100.64.0.21"],
            }
        },
    }
    monkeypatch.setattr(
        "fwrouter_api.services.external_ingress.DEFAULT_SCRIPT_RUNNER.run",
        lambda script_id, extra_args=None: _FakeScriptResult(script_id, json.dumps(payload)),
    )

    result = probe_external_ingress_runtime("mesh", connection_id="connection-a")

    assert result["adapter"] == "external_ingress"
    assert result["provider"] == "mesh"
    assert result["connection_id"] == "connection-a"
    assert result["script_id"] == "mesh_status"
    assert result["details"]["hostname"] == "fwrouter-mesh"
    assert result["details"]["provider_ips"] == ["100.64.0.12"]


def _generic_provider_contract(provider: str) -> dict[str, object] | None:
    if provider not in {"provider-a", "provider-b"}:
        return None
    return {
        "provider": provider,
        "module_concept": provider,
        "subject_type": "external_network_client",
        "subject_role": "external_network_source",
        "identity_kind": "provider_ip",
        "status_mapping": {
            "peer_collection_fields": ["peers"],
            "peer_identity_fields": ["id"],
            "peer_address_fields": ["ip"],
            "peer_name_fields": ["name"],
            "peer_user_fields": ["user"],
            "peer_routing_hint_fields": ["routed"],
            "peer_online_field": "online",
            "self_field": "self",
            "self_hostname_fields": ["hostname"],
            "self_address_fields": ["ips"],
            "self_online_field": "online",
            "self_state_field": "state",
        },
        "runtime_probe": {
            "script_id": f"{provider}_status",
            "cache_key": f"external_ingress.runtime.{provider}",
        },
    }


def test_external_ingress_mapper_can_scope_subjects_by_connection_id(monkeypatch) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.external_ingress.external_ingress_contract",
        _generic_provider_contract,
    )
    payload = {
        "peers": [
            {
                "id": "node-a",
                "name": "Node A",
                "online": True,
                "ip": "198.18.0.10",
                "routed": True,
            }
        ],
    }

    first = external_ingress_clients_from_payload(
        "provider-a",
        payload,
        connection_id="connection-a",
    )
    second = external_ingress_clients_from_payload(
        "provider-a",
        payload,
        connection_id="connection-b",
    )

    assert first[0]["subject_id_prefix"] == "connection-a:"
    assert second[0]["subject_id_prefix"] == "connection-b:"
    assert first[0]["connection_id"] == "connection-a"
    assert second[0]["connection_id"] == "connection-b"


def test_external_ingress_probe_cache_is_scoped_by_connection_id(monkeypatch) -> None:
    clear_live_probe_cache()
    monkeypatch.setattr(
        "fwrouter_api.services.external_ingress.external_ingress_contract",
        _generic_provider_contract,
    )
    calls: list[list[str]] = []

    def fake_run(script_id, extra_args=None):
        calls.append([script_id, *(extra_args or [])])
        return _FakeScriptResult(
            script_id,
            json.dumps(
                {
                    "self": {
                        "hostname": extra_args[0] if extra_args else "default",
                        "online": True,
                        "state": "running",
                        "ips": ["198.18.0.1"],
                    },
                    "peers": [],
                }
            ),
        )

    monkeypatch.setattr("fwrouter_api.services.external_ingress.DEFAULT_SCRIPT_RUNNER.run", fake_run)

    first = probe_external_ingress_runtime(
        "provider-a",
        connection_id="connection-a",
        collector_config={"extra_args": ["home"]},
    )
    second = probe_external_ingress_runtime(
        "provider-a",
        connection_id="connection-b",
        collector_config={"extra_args": ["lab"]},
    )

    assert first["connection_id"] == "connection-a"
    assert second["connection_id"] == "connection-b"
    assert first["details"]["hostname"] == "home"
    assert second["details"]["hostname"] == "lab"
    assert calls == [["provider-a_status", "home"], ["provider-a_status", "lab"]]


def test_split_observations_cannot_invoke_writer_scripts(mesh_ingress, monkeypatch):
    import pytest
    from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
    from fwrouter_api.services import external_collectors, external_source_observations, traffic

    clear_live_probe_cache()
    monkeypatch.setattr(DEFAULT_SCRIPT_RUNNER, "run", lambda *a, **k: pytest.fail("unexpected host operation"))
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: None)
    for name in ("dataplane_apply", "dataplane_rollback", "nft_apply", "systemctl_status"):
        config = {"script_id": name}
        assert not probe_external_ingress_runtime(
            "mesh", connection_id="connection", collector_config=config,
        )["ok"]
        assert not external_source_observations.read_external_source_observations(
            "mesh", connection_id="connection", collector_config=config,
        )["ok"]
        with pytest.raises(ScriptRunnerError):
            external_collectors._run_command_json(name, extra_args=[], timeout_seconds=1)
        assert not traffic.refresh_traffic_projection(script_id=name)["ok"]


def test_split_ingress_status_requires_verified_online_instance_and_redacts_script(mesh_ingress, monkeypatch):
    clear_live_probe_cache()
    calls = []

    def probe(script_id, extra_args):
        calls.append(extra_args)
        payload = {"Self": {"Online": True}, "Peer": {}, "unrelated": "private diagnostic"}
        if extra_args == ["offline"]:
            payload["Self"]["Online"] = False
        if extra_args == ["partial"]:
            payload["partial"] = True
        if extra_args == ["stopped"]:
            payload["BackendState"] = "Stopped"
            payload["Self"]["BackendState"] = "Running"
        if extra_args == ["ambiguous"]:
            payload["Peers"] = [{"ID": "other", "Online": True}]
        if extra_args == ["failed"]:
            return _FakeScriptResult(script_id, "", returncode=1, stderr="private diagnostic")
        raw = json.dumps(payload) if extra_args != ["duplicate"] else '{"ok":false,"ok":true,' + json.dumps(payload)[1:]
        return _FakeScriptResult(script_id, raw)

    monkeypatch.setattr("fwrouter_api.services.external_ingress.DEFAULT_SCRIPT_RUNNER.run", probe)
    for arg in ("ok", "offline", "partial", "duplicate", "failed", "stopped", "ambiguous", "ok"):
        status = probe_external_ingress_runtime(
            "mesh", connection_id="same", collector_config={"extra_args": [arg]},
        )
        assert status["ok"] is (arg == "ok")
        assert "private diagnostic" not in repr(status)
    assert len(calls) == 7


def test_address_and_hint_evidence_agree_with_inventory_and_route(mesh_ingress, monkeypatch):
    from fwrouter_api.services.external_source_observations import external_source_observations_from_payload
    from fwrouter_api.services.scoped_egress import _matcher_from_subject
    from fwrouter_api.services.subject_inventory import _external_ingress_records

    monkeypatch.setitem(mesh_ingress["status_mapping"], "preferred_address_network", "192.0.2.0/24")
    payload = {"Peer": [
        {"ID": "bad-hint", "Online": False, "UsesExitNode": "false"},
        {"ID": "bad-ip", "Online": True, "Addresses": [{"invalid": True}], "UsesExitNode": True},
        {"ID": "dual", "Online": True, "Addresses": ["2001:db8::1", "192.0.2.2"]},
    ]}
    rows = external_ingress_clients_from_payload("mesh", payload, connection_id="home")
    assert [row["stable_key"] for row in rows] == ["dual"]
    state = external_source_observations_from_payload("mesh", payload, connection_id="home")
    assert state["complete"] is False
    assert state["by_subject_id"]["home:dual"]["ip_address"] == "192.0.2.2"
    record, = _external_ingress_records("mesh", rows)
    subject = {"subject_type": record.subject_type, "implementation_kind": "mesh", "detail": record.detail}
    assert _matcher_from_subject(subject)["matcher"]["value"] == "192.0.2.2"
    subject["detail"] = {"provider_ip": "invalid"}
    assert _matcher_from_subject(subject)["resolved"] is False

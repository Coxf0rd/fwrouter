from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env
from fwrouter_api.db.connection import initialize_database


import json
import sqlite3

import pytest
from pathlib import Path
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.adapters.xray import XrayClient
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
from fwrouter_api.services.subject_inventory import SubjectInventoryRecord, _upsert_subject, sync_subject_inventory
from fwrouter_api.services.system_subject_migration import upgrade_subject_identities
from fwrouter_api.services.subjects import find_subject_by_ip, list_subjects, update_subject_alias




class _FakeScriptResult:
    def __init__(self, script_id: str, stdout: str, *, ok: bool = True, stderr: str = "") -> None:
        self.script_id = script_id
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = 0 if ok else 1
        self.argv = (script_id,)

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def to_dict(self) -> dict[str, object]:
        return {"script_id": self.script_id, "ok": self.ok}


def test_subject_inventory_sync_imports_docker_and_lan(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult(
                "docker_inventory",
                json.dumps(
                    {
                        "ID": "a" * 12,
                        "Inspect": {"Id": "a" * 64},
                        "Image": "ghcr.io/example/app:latest",
                        "Names": "automation-hub",
                        "Labels": {
                            "com.docker.compose.project": "compose",
                            "com.docker.compose.service": "automation-hub",
                        },
                        "State": "running",
                    }
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=True,
        lan_clients=[{"mac_address": "AA:BB:CC:DD:EE:FF", "ip_address": "192.168.0.10", "hostname": "phone"}],
    )

    assert result["synced_counts"]["docker"] == 1
    assert result["synced_counts"]["lan"] >= 1
    docker_subjects = list_subjects(subject_type="docker")
    lan_subjects = list_subjects(subject_type="lan")
    assert len(docker_subjects) == 1
    assert any(subject["display_name"] == "phone" for subject in lan_subjects)
    assert docker_subjects[0]["display_name"] == "automation-hub"


def test_external_subject_identity_cannot_overwrite_another_client_type(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    built_in = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="xray", stable_key="xray:peer-a",
        display_name="Built-in client", desired_mode="enabled", runtime_state="active",
        is_active=True, alias=None, metadata={}, detail={}, implementation_kind="xray",
    )
    external = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="external_network_client", stable_key="xray:peer-a",
        display_name="External peer", desired_mode="global", runtime_state="active",
        is_active=True, alias=None, metadata={"connection_id": "xray"}, detail={},
        implementation_kind="mesh",
    )
    assert _upsert_subject(built_in) is True
    assert _upsert_subject(external) is False
    saved = next(subject for subject in list_subjects() if subject["subject_id"] == "xray:peer-a")
    assert saved["subject_type"] == "xray"
    assert saved["display_name"] == "Built-in client"


def test_subject_inventory_sync_preserves_manual_lan_alias(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        lan_clients=[{"mac_address": "AA:BB:CC:DD:EE:FF", "ip_address": "192.168.0.10", "hostname": "phone"}],
    )
    assert update_subject_alias("lan:aa-bb-cc-dd-ee-ff", "My phone") is not None

    sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        lan_clients=[{"mac_address": "AA:BB:CC:DD:EE:FF", "ip_address": "192.168.0.10", "hostname": "dhcp-phone"}],
    )

    subjects = list_subjects(subject_type="lan")
    subject = next(item for item in subjects if item["subject_id"] == "lan:aa-bb-cc-dd-ee-ff")
    assert subject["display_name"] == "dhcp-phone"
    assert subject["alias"] == "My phone"


def test_only_complete_lease_reads_can_retire_lease_backed_clients(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import subject_inventory

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    leases = tmp_path / "synthetic.leases"
    monkeypatch.setattr(subject_inventory, "Path", lambda _: leases)

    def sync(**kwargs):
        return sync_subject_inventory(requested_by="pytest", discover_docker=False, **kwargs)

    def active_ids():
        return {row["subject_id"] for row in list_subjects(subject_type="lan") if row["is_active"]}

    leases.write_text("0 02:00:00:00:00:01 192.0.2.1 first *\n", encoding="utf-8")
    sync()
    first = "lan:02-00-00-00-00-01"
    second = "lan:02-00-00-00-00-02"
    manual = "lan:02-00-00-00-00-03"
    assert active_ids() == {first}

    leases = tmp_path / "missing.leases"
    unavailable = sync(lan_clients=[{"mac": "02:00:00:00:00:03"}])
    assert unavailable["sources"]["lan"]["complete"] is False
    assert "lan" not in unavailable["stale_counts"]
    assert active_ids() == {first, manual}
    leases.write_bytes(b"\xff")
    assert "lan" not in sync()["stale_counts"]
    assert active_ids() == {first, manual}

    valid_lease = b"0 02:00:00:00:00:02 192.0.2.2 second 01:02:00:00:00:00:02\n"
    for invalid_lease in (
        b"truncated\n",
        b"0 02:00:00:00:00:04 192.0.2.4 incomplete\n",
        b"0 broken-identity 192.0.2.4 bad-identity *\n",
        b"0 02:00:00:00:00:04 999.0.2.4 bad-address *\n",
        b"0 02:00:00:00:00:04 192.0.2.4 bad-client-id not-hex\n",
        b"0 02:00:00:00:00:04 192.0.2.4 bad-encoding-\xff *\n",
        valid_lease.rstrip(b"\n"),
    ):
        leases.write_bytes(valid_lease + invalid_lease)
        partial = sync()
        assert partial["sources"]["lan"]["complete"] is False
        assert "lan" not in partial["stale_counts"]
        assert active_ids() == {first, second, manual}

    leases.write_text("", encoding="utf-8")
    empty = sync(lan_clients=[])
    assert empty["sources"]["lan"]["complete"] is True
    assert empty["stale_counts"]["lan"] == 2
    assert active_ids() == {manual}


def test_find_subject_by_ip_uses_direct_active_detail_lookup(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode,
                runtime_state, is_active, is_deleted, last_seen_at
            ) VALUES
                ('lan:active', 'lan', 'lan:active', 'Active LAN', 'global', 'active', 1, 0, '2026-07-16 10:00:00'),
                ('lan:inactive', 'lan', 'lan:inactive', 'Inactive LAN', 'global', 'inactive', 0, 0, '2026-07-16 11:00:00'),
                ('connection-a:active', 'external_network_client', 'connection-a:active', 'Active external', 'global', 'active', 1, 0, '2026-07-16 12:00:00')
            """
        )
        connection.execute(
            """
            INSERT INTO subject_lan (subject_id, mac_address, ip_address, hostname)
            VALUES
                ('lan:active', 'AA:BB:CC:DD:EE:01', '192.168.0.10', 'active-lan'),
                ('lan:inactive', 'AA:BB:CC:DD:EE:02', '192.168.0.11', 'inactive-lan')
            """
        )
        connection.execute(
            """
            UPDATE subjects
            SET
                subject_role = 'external_network_source',
                implementation_kind = 'provider-a',
                metadata_json = json(?)
            WHERE subject_id = 'connection-a:active'
            """,
            (
                json.dumps(
                    {
                        "provider": "provider-a",
                        "connection_id": "connection-a",
                        "detail": {
                            "node_id": "node-1",
                            "provider_ip": "100.64.0.10",
                            "hostname": "active-external",
                            "user_name": "tester",
                            "online": True,
                        },
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            ),
        )

        connection.executemany(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, stable_key, desired_mode,
                   is_active, is_deleted, metadata_json
               ) VALUES (?, 'external_network_client', 'external_network_source', ?, 'global', 1, 0, ?)""",
            [
                ("malformed", "bad", '{"detail":'),
                ("fallback", "ip", '{"detail":{"ip_address":"192.0.2.7"}}'),
                ("shared", "shared", '{"detail":{"provider_ip":"192.168.0.10"}}'),
            ],
        )

    lan = find_subject_by_ip("192.168.0.10")
    external = find_subject_by_ip("100.64.0.10")

    assert lan is not None
    assert lan["subject_id"] == "lan:active"
    assert lan["detail"]["hostname"] == "active-lan"
    assert find_subject_by_ip("192.168.0.11") is None
    assert external is not None
    assert external["subject_id"] == "connection-a:active"
    assert external["detail"]["hostname"] == "active-external"
    assert find_subject_by_ip("192.0.2.7")["subject_id"] == "fallback"
    assert find_subject_by_ip("192.0.2.8") is None
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, stable_key, desired_mode,
                   is_active, is_deleted, metadata_json
               ) VALUES ('connection-b:active', 'external_network_client', 'external_network_source',
                         'connection-b:active', 'global', 1, 0, ?)""",
            (json.dumps({"connection_id": "connection-b", "detail": {"provider_ip": "100.64.0.10"}}),),
        )
    assert find_subject_by_ip("100.64.0.10") is None


def test_subject_inventory_sync_imports_standalone_inspected_docker(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult(
                "docker_inventory",
                json.dumps(
                    {
                        "ID": "a" * 12,
                        "Inspect": {"Id": "a" * 64},
                        "Image": "ghcr.io/example/app:latest",
                        "Names": "example-gateway",
                        "Labels": {},
                        "State": "running",
                    }
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=True,
    )

    assert result["synced_counts"]["docker"] == 1
    docker_subjects = list_subjects(subject_type="docker")
    assert len(docker_subjects) == 1
    assert docker_subjects[0]["subject_id"] == "docker:example-gateway"
    assert docker_subjects[0]["display_name"] == "example-gateway"


def test_subject_inventory_sync_imports_routed_and_online_mesh_peers(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "mesh",
            "integration_mode": "command_probe",
            "refresh_mode": "manual",
            "collector_config": {"script_id": "mesh_status"},
        }
    )

    mesh_payload = {
        "Peer": {
            "peer-1": {
                "ID": "peer-1",
                "HostName": "routed-node",
                "Addresses": ["100.64.0.2"],
                "Online": True,
                "through_fwrouter": True,
            },
            "peer-2": {
                "ID": "peer-2",
                "HostName": "online-overlay",
                "Addresses": ["100.64.0.3"],
                "Online": True,
            },
            "peer-3": {
                "ID": "peer-3",
                "HostName": "offline-overlay",
                "Addresses": ["100.64.0.4"],
                "Online": False,
            },
        }
    }

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult("docker_inventory", "")
        if script_id == "mesh_status":
            return _FakeScriptResult("mesh_status", json.dumps(mesh_payload))
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=True,
    )

    assert result["synced_counts"]["external_network_client"] == 2
    subjects = list_subjects(subject_type="external_network_client")
    assert {subject["display_name"] for subject in subjects} == {"routed-node", "online-overlay"}
    assert {subject["subject_id"] for subject in subjects} == {
        "connection-a:peer-1",
        "connection-a:peer-2",
    }
    with db_session() as connection:
        metadata = [
            json.loads(row["metadata_json"])
            for row in connection.execute(
                "SELECT metadata_json FROM subjects WHERE subject_type = 'external_network_client'"
            ).fetchall()
        ]
    assert {item["connection_id"] for item in metadata} == {"connection-a"}


def test_external_inventory_binds_each_node_to_its_enabled_connection(mesh_ingress, monkeypatch, tmp_path):
    from fwrouter_api.adapters.external_services import providers
    from fwrouter_api.services import subject_inventory

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setitem(providers.EXTERNAL_INGRESS_PROVIDERS, "tunnel", {
        **mesh_ingress, "provider": "tunnel", "implementation_kind": "overlay",
        "collector_config": {"script_id": "tunnel_status"},
    })
    for key, provider in (("one", "mesh"), ("two", "tunnel")):
        upsert_external_connection_record({
            "connection_id": key, "connection_type": "external_network_source",
            "runtime_type": provider, "integration_mode": "command_probe",
        })
    probes = []

    def probe(script_id, extra_args=None):
        probes.append(script_id)
        return _FakeScriptResult(script_id, '{"Peer": []}')

    monkeypatch.setattr(subject_inventory, "_run_script", probe)
    result = sync_subject_inventory(
        discover_docker=False, discover_external_ingress=True,
        external_ingress_nodes=[
            {"connection_id": key, "node_id": "Shared", "subject_id_prefix": "forged:"}
            for key in ("one", "two", "missing", "metrics")
        ],
    )
    assert set(probes) == {"mesh_status", "tunnel_status"}
    assert result["external_ingress_policy"]["providers"] == ["mesh", "tunnel"]
    assert any(item["error_code"] == "EXTERNAL_INGRESS_CONNECTION_REQUIRED" for item in result["warnings"])
    clients = list_subjects(subject_type="external_network_client")
    assert {row["subject_id"]: row["implementation_kind"] for row in clients} == {
        "one:shared": "mesh", "two:shared": "overlay",
    }
    probes.clear()
    sync_subject_inventory(discover_docker=False, discover_external_ingress=True,
                           discover_external_ingress_providers=["tunnel"])
    assert probes == ["tunnel_status"]


def test_external_ingress_provider_discovery_requires_registered_connection(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["mesh"],
    )

    assert result["synced_counts"]["external_network_client"] == 0
    assert result["external_ingress_policy"]["providers"] == ["mesh"]
    assert result["external_ingress_policy"]["connections"] == []
    assert result["warnings"][0]["error_code"] == "EXTERNAL_INGRESS_CONNECTION_REQUIRED"
    assert list_subjects(subject_type="external_network_client") == []


def test_external_ingress_sync_scopes_subjects_and_stale_state_by_connection(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    for connection_id, extra_arg in (("connection-a", "home"), ("connection-b", "lab")):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": connection_id,
                "label": connection_id,
                "connection_type": "external_network_source",
                "runtime_type": "mesh",
                "integration_mode": "command_probe",
                "refresh_mode": "manual",
                "collector_config": {"script_id": "mesh_status", "extra_args": [extra_arg]},
            }
        )

    payloads = {
        "home": {
            "Peer": {
                "shared-node": {
                    "ID": "shared-node",
                    "HostName": "Home",
                    "Addresses": ["100.64.0.2"],
                    "Online": True,
                }
            }
        },
        "lab": {
            "Peer": {
                "shared-node": {
                    "ID": "shared-node",
                    "HostName": "Lab",
                    "Addresses": ["100.64.0.3"],
                    "Online": True,
                }
            }
        },
    }

    def _fake_run(script_id: str, extra_args=None):
        payload = payloads[extra_args[0]]
        return _FakeScriptResult(script_id, payload if isinstance(payload, str) else json.dumps(payload))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["mesh"],
    )

    assert result["synced_counts"]["external_network_client"] == 2
    assert set(result["external_ingress_policy"]["connections"]) == {"connection-a", "connection-b"}
    subjects = list_subjects(subject_type="external_network_client")
    assert {subject["subject_id"] for subject in subjects} == {
        "connection-a:shared-node",
        "connection-b:shared-node",
    }
    assert {subject["runtime_state"] for subject in subjects} == {"active"}

    def active_sources():
        return {
            row["subject_id"] for row in list_subjects(subject_type="external_network_client")
            if row["is_active"]
        }

    # Structured input is an update, not a snapshot of this or any other connection.
    partial = sync_subject_inventory(
        requested_by="pytest", discover_docker=False,
        external_ingress_nodes=[{"connection_id": "connection-b", "node_id": "extra", "online": True}],
    )
    assert "external_network_client" not in partial["stale_counts"]
    both = {"connection-a:shared-node", "connection-b:shared-node", "connection-b:extra"}
    assert active_sources() == both

    for invalid in (
        "{", {}, {"Peer": None}, {"Peer": [None]}, {"Peer": {}, "complete": False},
        {"Peer": {}, "Self": {"Online": False}}, {"Peer": {}, "BackendState": "NeedsLogin"},
        {"Peer": [], "Peers": [{"ID": "other", "Online": True}]},
    ):
        payloads["lab"] = invalid
        result = sync_subject_inventory(
            requested_by="pytest", discover_docker=False, discover_external_ingress_providers=["mesh"],
        )
        assert active_sources() == both
        assert result["stale_counts"]["external_network_client"] == 0

    def scoped_subjects():
        return {
            row["subject_id"]: (row["display_name"], row["runtime_state"], row["is_active"])
            for row in list_subjects(subject_type="external_network_client")
        }

    previous = scoped_subjects()
    changed = {"ID": "shared-node", "HostName": "Unconfirmed change", "Addresses": ["192.0.2.10"], "Online": True}
    new_unconfirmed = {"ID": "unconfirmed", "Addresses": ["192.0.2.11"], "Online": True}
    for failed in (False, None, 1, "true"):
        payloads["lab"] = {"ok": failed, "Peer": [changed, new_unconfirmed]}
        result = sync_subject_inventory(
            requested_by="pytest", discover_docker=False, discover_external_ingress_providers=["mesh"],
        )
        assert scoped_subjects() == previous
        assert result["stale_counts"]["external_network_client"] == 0
        assert result["sources"]["connection-b"]["peers_imported_count"] == 0
        assert result["sources"]["connection-b"]["complete"] is False

    payloads["lab"] = {
        "Peer": [
            {**changed, "Online": False},  # Ordinary admission filters this first occurrence.
            changed,
            {**new_unconfirmed, "Online": False},
            new_unconfirmed,
            {"ID": "extra", "HostName": "Type mismatch", "Addresses": ["192.0.2.12"], "Online": "false"},
            {"ID": "unconfirmed-text", "Addresses": ["192.0.2.13"], "Online": "false"},
            {"HostName": "Neighbor", "Addresses": ["192.0.2.14"], "Online": True},
        ],
    }
    result = sync_subject_inventory(
        requested_by="pytest", discover_docker=False, discover_external_ingress_providers=["mesh"],
    )
    assert scoped_subjects() == {**previous, "connection-b:192-0-2-14": ("Neighbor", "active", True)}
    assert result["stale_counts"]["external_network_client"] == 0
    assert result["sources"]["connection-b"]["peers_imported_count"] == 1
    assert result["sources"]["connection-b"]["complete"] is False

    payloads["lab"] = {"Peer": [{"ID": "new", "Online": True, "Addresses": ["192.0.2.5"]}], "partial": True}
    payloads["home"] = {"Peer": {}}
    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["mesh"],
    )

    subjects_by_id = {subject["subject_id"]: subject for subject in list_subjects(subject_type="external_network_client")}
    assert result["stale_counts"]["external_network_client"] == 1
    assert subjects_by_id["connection-a:shared-node"]["runtime_state"] == "inactive"
    assert subjects_by_id["connection-b:shared-node"]["runtime_state"] == "active"
    assert result["sources"]["connection-a"]["complete"] is True
    assert result["sources"]["connection-b"]["complete"] is False
    # A partial update must also retain the previously admitted IP-only neighbor.
    assert active_sources() == {
        "connection-b:shared-node", "connection-b:extra", "connection-b:192-0-2-14", "connection-b:new",
    }

    # A connection label does not prove that the corresponding built-in source ran.
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory.enabled_ingress_connections",
        lambda: {"xray": {
            "connection_id": "xray", "runtime_type": "mesh", "integration_mode": "command_probe",
            "collector_config": {"script_id": "mesh_status", "extra_args": ["lab"]},
        }},
    )
    payloads["lab"] = {"Peer": [], "partial": True}
    result = sync_subject_inventory(
        requested_by="pytest", discover_docker=False, discover_external_ingress_providers=["mesh"],
    )
    assert "explicit_external_client" not in result["stale_counts"]
    assert "external_network_client" not in result["stale_counts"]


def test_mesh_inventory_evidence_stays_separate_from_scoped_subject_intent(
    mesh_ingress,
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services.subject_policy import resolve_effective_capture_mode
    from fwrouter_api.services.subject_taxonomy import transparent_ingress_contract_for_subject
    from fwrouter_api.services.subjects import get_subject

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    for connection_id, tag in (("synthetic-a", "scope-a"), ("synthetic-b", "scope-b")):
        upsert_external_connection_record({
            "connection_id": connection_id,
            "connection_type": "external_network_source",
            "runtime_type": "mesh",
            "integration_mode": "command_probe",
            "refresh_mode": "manual",
            "collector_config": {"script_id": "mesh_status", "extra_args": [tag]},
        })

    peer_id = "shared-peer"
    subject_a, subject_b = "synthetic-a:shared-peer", "synthetic-b:shared-peer"
    peers = {
        "scope-a": {"ID": peer_id, "Online": False, "through_fwrouter": True},
        "scope-b": {"ID": peer_id, "Online": True, "Addresses": ["192.0.2.24"]},
    }
    script_calls = []

    def fake_run(script_id, extra_args=None):
        assert script_id == "mesh_status" and extra_args in (["scope-a"], ["scope-b"])
        tag = extra_args[0]
        script_calls.append(tag)
        return _FakeScriptResult(script_id, json.dumps({"Peer": {peer_id: peers[tag]}}))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", fake_run)

    def sync(*, include_all=False):
        result = sync_subject_inventory(
            requested_by="pytest", discover_docker=False, discover_host=False, discover_xray=False,
            discover_external_ingress_providers=["mesh"], include_all_external_ingress_peers=include_all,
        )
        assert result["warnings"] == []
        assert result["external_ingress_policy"]["connections"] == ["synthetic-a", "synthetic-b"]
        assert result["synced_counts"]["external_network_client"] == 2

    def checked_subject(subject_id, *, active, reason):
        subject = get_subject(subject_id)
        assert subject is not None
        assert subject["subject_type"] == "external_network_client"
        contract = transparent_ingress_contract_for_subject(
            subject["subject_type"], subject["implementation_kind"],
        )
        assert contract["provider"] == "mesh"
        assert subject["metadata"]["connection_id"] == subject_id.split(":")[0]
        assert subject["metadata"]["import_reason"] == reason
        assert subject["is_active"] is active
        assert subject["runtime_state"] == ("active" if active else "inactive")
        assert subject["applied_mode"] is None
        return subject

    sync()
    before_a = checked_subject(subject_a, active=False, reason="routing_hint")
    before_b = checked_subject(subject_b, active=True, reason="online_provider_ip")
    assert before_a["desired_mode"] == before_b["desired_mode"] == "global"
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by) "
            "VALUES (?, 'direct', datetime('now', ?), 'pytest')",
            [(subject_a, "+1 hour"), (subject_b, "-1 hour")],
        )
    routing = {"desired_mode": "selective"}
    assert resolve_effective_capture_mode(before_a, routing) == ("direct", "user_override")
    assert resolve_effective_capture_mode(before_b, routing) == ("selective", "global")

    with db_session() as connection:
        connection.execute(
            "UPDATE subjects SET desired_mode = 'vpn', apply_state = 'pending' WHERE subject_id = ?",
            (subject_a,),
        )
        connection.execute(
            "UPDATE subject_user_overrides SET override_until = datetime('now', '+1 hour') WHERE subject_id = ?",
            (subject_b,),
        )
        overrides = [tuple(row) for row in connection.execute("SELECT * FROM subject_user_overrides ORDER BY subject_id")]

    peers["scope-a"] = {"ID": peer_id, "Online": False}
    sync(include_all=True)
    after_a = checked_subject(subject_a, active=False, reason="include_all_peers")
    after_b = checked_subject(subject_b, active=True, reason="online_provider_ip")
    assert after_a["metadata"]["routing_hint"] is False
    assert after_a["desired_mode"] == "vpn" and after_a["apply_state"] == "pending"
    assert after_b["desired_mode"] == "global" and after_b["apply_state"] == before_b["apply_state"]
    assert resolve_effective_capture_mode(after_a, routing) == ("vpn", "admin_locked")
    assert resolve_effective_capture_mode(after_b, routing) == ("direct", "user_override")
    assert script_calls == ["scope-a", "scope-b"] * 2
    with db_session() as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT * FROM subject_user_overrides ORDER BY subject_id"
        )] == overrides


def test_subject_inventory_sync_preserves_existing_desired_mode(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        lan_clients=[{"mac_address": "AA:BB:CC:DD:EE:FF", "ip_address": "192.168.0.10", "hostname": "phone"}],
    )

    subject = next(
        item
        for item in list_subjects(subject_type="lan")
        if item["subject_id"] == "lan:aa-bb-cc-dd-ee-ff"
    )
    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET desired_mode = ?, applied_mode = ?, apply_state = 'clean'
            WHERE subject_id = ?
            """,
            ("selective", "selective", subject["subject_id"]),
        )

    sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        lan_clients=[{"mac_address": "AA:BB:CC:DD:EE:FF", "ip_address": "192.168.0.10", "hostname": "phone"}],
    )

    refreshed = next(
        item
        for item in list_subjects(subject_type="lan")
        if item["subject_id"] == "lan:aa-bb-cc-dd-ee-ff"
    )
    assert refreshed["desired_mode"] == "selective"
    assert refreshed["applied_mode"] == "selective"


def test_subject_inventory_sync_imports_host_services(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "host_services":
            return _FakeScriptResult(
                "host_services",
                json.dumps(
                    [
                        {
                            "systemd_unit": "nginx.service",
                            "process_name": "Nginx Web Server",
                            "runtime_state": "running",
                            "is_active": True,
                        }
                    ]
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=True,
    )

    assert result["synced_counts"]["host"] == 1
    subjects = list_subjects(subject_type="host")
    assert len(subjects) == 1
    assert subjects[0]["display_name"] == "Nginx Web Server"


def test_subject_inventory_sync_maps_ssh_service_to_builtin_subject(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode,
                runtime_state, is_active, is_deleted, inactive_since
            ) VALUES (
                'host:ssh-service', 'host', 'host:ssh-service', 'ssh',
                'direct', 'missing', 0, 0, datetime('now', '-1 hour')
            )
            """
        )
        connection.execute(
            """
            INSERT INTO subject_host (
                subject_id, systemd_unit, process_name
            ) VALUES (
                'host:ssh-service', 'ssh.service', 'ssh'
            )
            """
        )

    with monkeypatch.context() as blocked:
        blocked.setattr("fwrouter_api.services.subscription._subscription_inventory_checkpoint_write_gate",
                        lambda: {"ok": False, "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"})
        assert upgrade_subject_identities()["deferred"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
        assert {row["subject_id"] for row in list_subjects(subject_type="host")} == {"host:ssh-service"}
    assert upgrade_subject_identities()["system"] == 1
    assert upgrade_subject_identities()["system"] == 0

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "host_services":
            return _FakeScriptResult(
                "host_services",
                json.dumps(
                    [
                        {
                            "systemd_unit": "ssh.service",
                            "process_name": "OpenSSH Server",
                            "runtime_state": "running",
                            "is_active": True,
                        }
                    ]
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=True,
    )

    assert result["synced_counts"]["host"] == 1
    subjects = list_subjects(subject_type="host", include_deleted=True)
    subject_ids = {subject["subject_id"] for subject in subjects}
    assert "host:ssh" in subject_ids
    assert "host:ssh-service" not in subject_ids
    ssh = next(subject for subject in subjects if subject["subject_id"] == "host:ssh")
    assert ssh["is_active"] is True
    assert ssh["runtime_state"] == "running"


def test_subject_inventory_sync_does_not_mark_host_missing_when_host_discovery_is_disabled(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "host_services":
            return _FakeScriptResult(
                "host_services",
                json.dumps(
                    [
                        {
                            "systemd_unit": "nginx.service",
                            "process_name": "Nginx Web Server",
                            "runtime_state": "running",
                            "is_active": True,
                        }
                    ]
                ),
            )
        if script_id == "mesh_status":
            return _FakeScriptResult("mesh_status", json.dumps({"Peer": {}}))
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    initial = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=True,
    )
    assert initial["synced_counts"]["host"] == 1
    assert initial["stale_counts"]["host"] == 0

    follow_up = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=False,
        discover_external_ingress=True,
    )

    subjects = list_subjects(subject_type="host")
    assert len(subjects) == 1
    assert subjects[0]["is_active"] is True
    assert subjects[0]["runtime_state"] == "running"
    assert "host" not in follow_up["stale_counts"]


def test_subject_inventory_sync_does_not_mark_docker_missing_when_discovery_fails(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode,
                runtime_state, is_active, is_deleted, last_seen_at
            ) VALUES (
                'docker:project:service', 'docker', 'docker:project:service', 'service',
                'direct', 'running', 1, 0, CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            INSERT INTO subject_docker (
                subject_id, compose_project, compose_service, container_name, image_name
            ) VALUES (
                'docker:project:service',
                'project',
                'service',
                'project-service-1',
                'example:latest'
            )
            """
        )

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult("docker_inventory", "", ok=False, stderr="docker unavailable")
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(requested_by="pytest", discover_docker=True)

    assert result["warnings"][0]["error_code"] == "DOCKER_INVENTORY_FAILED"
    assert "docker" not in result["stale_counts"]
    docker_subject = next(
        subject
        for subject in list_subjects(subject_type="docker")
        if subject["subject_id"] == "docker:project:service"
    )
    assert docker_subject["is_active"] is True
    assert docker_subject["runtime_state"] == "running"


def _seed_active_xray_subject() -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, runtime_state, is_active, is_deleted
            ) VALUES (
                'xray:existing-client', 'explicit_external_client', 'vless_client', 'xray',
                'xray:existing-client', 'Existing client', 'enabled', 'active', 1, 0
            )
            """
        )


def test_subject_inventory_xray_read_failure_does_not_mark_clients_missing(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_active_xray_subject()
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory._discover_lan_records",
        lambda: ([], True),
    )

    def _raise_xray_read_error():
        raise RuntimeError("simulated Xray read failure")

    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory.DEFAULT_XRAY_ADAPTER.list_clients",
        _raise_xray_read_error,
    )

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=False,
        discover_xray=True,
    )

    subject = next(
        item for item in list_subjects(subject_type="explicit_external_client")
        if item["subject_id"] == "xray:existing-client"
    )
    assert any(item["error_code"] == "XRAY_DISCOVERY_ERROR" for item in result["warnings"])
    assert "explicit_external_client" not in result["stale_counts"]
    assert subject["is_active"] is True
    assert subject["runtime_state"] == "active"


def test_subject_inventory_successful_empty_xray_discovery_marks_clients_missing(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_active_xray_subject()
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory._discover_lan_records",
        lambda: ([], True),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory.DEFAULT_XRAY_ADAPTER.list_clients",
        lambda: [],
    )

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_host=False,
        discover_xray=True,
    )

    subject = next(
        item for item in list_subjects(subject_type="explicit_external_client")
        if item["subject_id"] == "xray:existing-client"
    )
    assert result["sources"]["xray"]["clients_count"] == 0
    assert result["stale_counts"]["explicit_external_client"] == 1
    assert subject["is_active"] is False
    assert subject["runtime_state"] == "inactive"


def test_subject_inventory_xray_observations_refresh_only_collection_timestamps(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory._discover_lan_records",
        lambda: ([], True),
    )
    observations = iter((
        "2026-10-19T10:00:01+00:00",
        "2026-10-19T10:00:02+00:00",
    ))
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory._utc_timestamp",
        lambda: next(observations),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subject_inventory.DEFAULT_XRAY_ADAPTER.list_clients",
        lambda: [XrayClient(
            client_id="client-a",
            client_uuid="uuid-a",
            email="client-a@example.test",
            alias="adapter alias",
            enabled=True,
            raw={"fixture": "synthetic"},
        )],
    )

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, alias, desired_mode, applied_mode, apply_state, runtime_state,
                is_active, is_deleted, last_seen_at, metadata_json, updated_at
            ) VALUES (
                'xray:uuid-a', 'explicit_external_client', 'vless_client', 'xray', 'xray:uuid-a',
                'Client A', 'operator alias', 'direct', 'direct', 'clean', 'active',
                1, 0, '2026-10-19 09:00:00',
                json_object('source', 'xray_adapter', 'provider', 'xray',
                            'collected_at', '2026-10-19T10:00:00+00:00'),
                '2000-01-01 00:00:00'
            )
            """
        )

    def subject_row() -> dict[str, Any]:
        with db_session() as connection:
            row = connection.execute(
                "SELECT * FROM subjects WHERE subject_id='xray:uuid-a'",
            ).fetchone()
            assert row is not None
            return dict(row)

    before = subject_row()
    first_result = sync_subject_inventory(
        requested_by="startup-xray-fixture",
        discover_docker=False,
        discover_host=False,
        discover_xray=True,
    )
    first = subject_row()
    second_result = sync_subject_inventory(
        requested_by="startup-xray-fixture",
        discover_docker=False,
        discover_host=False,
        discover_xray=True,
    )
    second = subject_row()

    assert first_result["ok"] is True and second_result["ok"] is True
    assert first["updated_at"] > before["updated_at"]
    assert second["updated_at"] >= first["updated_at"]
    assert json.loads(first["metadata_json"])["collected_at"] == "2026-10-19T10:00:01+00:00"
    assert json.loads(second["metadata_json"])["collected_at"] == "2026-10-19T10:00:02+00:00"
    for previous, observed in ((first, second),):
        previous_metadata = json.loads(previous["metadata_json"])
        observed_metadata = json.loads(observed["metadata_json"])
        assert previous_metadata.keys() == observed_metadata.keys()
        previous_metadata.pop("collected_at")
        observed_metadata.pop("collected_at")
        assert previous_metadata == observed_metadata
        assert {
            key: value for key, value in previous.items()
            if key not in {"updated_at", "metadata_json"}
        } == {
            key: value for key, value in observed.items()
            if key not in {"updated_at", "metadata_json"}
        }
    assert second["alias"] == "operator alias"
    assert second["desired_mode"] == "direct" and second["applied_mode"] == "direct"
    assert second["apply_state"] == "clean" and second["last_seen_at"] == "2026-10-19 09:00:00"


def test_compose_upgrade_preserves_subject_history_and_settings_across_discovery(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode,
                runtime_state, is_active, is_deleted, inactive_since
            ) VALUES (
                'docker:project-service', 'docker', 'docker:project-service', 'service',
                'direct', 'missing', 0, 0, datetime('now', '-1 hour')
            )
            """
        )
        connection.execute(
            """
            INSERT INTO subject_docker (
                subject_id, compose_project, compose_service, container_name, image_name
            ) VALUES (
                'docker:project-service', 'project', 'service', 'project-service-1', 'example:old'
            )
            """
        )

        connection.execute("UPDATE subjects SET alias='custom',desired_mode='vpn' WHERE subject_id='docker:project-service'")
        connection.execute("INSERT INTO traffic_monthly(subject_id,period_month,vpn_rx_bytes) VALUES ('docker:project-service','2026-03',72)")
        connection.execute("INSERT INTO traffic_counter_snapshots(counter_key,subject_id,path) VALUES ('meter','docker:project-service','vpn')")
        connection.execute("INSERT INTO subject_user_overrides(subject_id,override_mode) VALUES ('docker:project-service','selective')")
        connection.execute("INSERT INTO subject_server_overrides(subject_id,selected_target_kind) VALUES ('docker:project-service','vpn_auto')")
        connection.execute(
            "INSERT INTO settings(key,value_json) VALUES ('ui.admin_client_display.v1',?)",
            (json.dumps({"hidden_subject_ids": ["docker:project-service"],
                         "subject_traffic_preferences": {"docker:project-service": ["rx", "tx"]}}),),
        )

    assert upgrade_subject_identities()["system"] == 1
    assert upgrade_subject_identities()["system"] == 0
    with db_session() as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        for table in ("traffic_monthly", "traffic_counter_snapshots", "subject_user_overrides", "subject_server_overrides"):
            assert connection.execute(f"SELECT subject_id FROM {table}").fetchone()[0] == "docker:project:service"
        assert connection.execute("SELECT vpn_rx_bytes FROM traffic_monthly").fetchone()[0] == 72
        settings = json.loads(connection.execute("SELECT value_json FROM settings WHERE key='ui.admin_client_display.v1'").fetchone()[0])
        assert settings["hidden_subject_ids"] == ["docker:project:service"]
        assert settings["subject_traffic_preferences"] == {"docker:project:service": ["rx", "tx"]}

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult(
                "docker_inventory",
                json.dumps(
                    {
                        "ID": "a" * 12,
                        "Inspect": {"Id": "a" * 64},
                        "Image": "example:new",
                        "Names": "project-service-1",
                        "Labels": {
                            "com.docker.compose.project": "project",
                            "com.docker.compose.service": "service",
                        },
                        "State": "running",
                    }
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(requested_by="pytest", discover_docker=True)

    assert result["synced_counts"]["docker"] == 1
    subjects = list_subjects(subject_type="docker", include_deleted=True)
    canonical = next(
        subject for subject in subjects if subject["subject_id"] == "docker:project:service"
    )
    assert canonical["is_active"] is True
    assert canonical["alias"] == "custom"
    assert canonical["desired_mode"] == "vpn"
    assert {row["subject_id"] for row in subjects} == {"docker:project:service"}


def test_compose_upgrade_requires_evidence_and_rolls_back_conflicting_history(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        for key in ("docker:a-b", "docker:a:b", "docker:stand-alone"):
            connection.execute(
                "INSERT INTO subjects(subject_id,subject_type,stable_key,desired_mode) VALUES (?,'docker',?,'direct')",
                (key, key),
            )
            if key != "docker:stand-alone":
                connection.execute("INSERT INTO subject_docker(subject_id,compose_project,compose_service) VALUES (?,'a','b')", (key,))
                connection.execute("INSERT INTO traffic_monthly(subject_id,period_month,vpn_tx_bytes) VALUES (?,'2026-01',23)", (key,))
    with pytest.raises(sqlite3.IntegrityError):
        upgrade_subject_identities()
    with db_session() as connection:
        assert connection.execute("SELECT count(*) FROM traffic_monthly").fetchone()[0] == 2
        connection.execute("UPDATE traffic_monthly SET period_month='2026-02' WHERE subject_id='docker:a:b'")
    assert upgrade_subject_identities()["system"] == 1
    with db_session() as connection:
        assert {r[0] for r in connection.execute("SELECT subject_id FROM subjects")} == {"docker:a:b", "docker:stand-alone"}
        assert connection.execute("SELECT sum(vpn_tx_bytes) FROM traffic_monthly WHERE subject_id='docker:a:b'").fetchone()[0] == 46


def test_subject_inventory_sync_imports_enriched_docker_runtime_details(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id == "docker_inventory":
            return _FakeScriptResult(
                script_id,
                json.dumps(
                    {
                        "ID": "a" * 12,
                        "Inspect": {"Id": "a" * 64},
                        "Image": "ghcr.io/example/automation-hub:latest",
                        "Names": "automation-hub",
                        "Labels": {
                            "com.docker.compose.project": "compose",
                            "com.docker.compose.service": "automation-hub",
                        },
                        "State": "running",
                        "NetworkMode": "host",
                        "ProcessUids": [0, 65532],
                        "IPAddress": "",
                        "NetworkName": None,
                        "Listeners": [
                            {"proto": "tcp", "address": "0.0.0.0", "port": 8123, "pid": 123}
                        ],
                    }
                ),
            )
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(requested_by="pytest", discover_docker=True)

    assert result["sources"]["docker"]["script_id"] == "docker_inventory"
    subject = next(subject for subject in list_subjects(subject_type="docker") if subject["subject_id"] == "docker:compose:automation-hub")
    assert subject["detail"]["ip_address"] is None
    assert subject["detail"]["source"]["NetworkMode"] == "host"
    assert subject["detail"]["source"]["ProcessUids"] == [0, 65532]
    assert subject["detail"]["source"]["Listeners"][0]["port"] == 8123






@pytest.mark.parametrize("failure", [
    "malformed", "bad_shape", "missing_id", "incomplete", "identity_changed",
    "duplicate", "timeout", "missing_helper", "permission", "bare_listing", "string_labels", "partial_compose",
])
def test_docker_partial_snapshot_preserves_last_good_subjects(monkeypatch, failure):
    from fwrouter_api.adapters.scripts import ScriptRunnerError
    from fwrouter_api.services import subject_inventory

    record = {"ID": "a" * 12, "Labels": {}, "Names": "service", "IPAddress": "172.20.0.5",
              "Inspect": {"Id": "a" * 64}}
    snapshot = json.dumps(record)
    monkeypatch.setattr(subject_inventory, "_run_script", lambda name: _FakeScriptResult(name, snapshot))
    assert sync_subject_inventory()["synced_counts"]["docker"] == 1
    with db_session() as connection:
        connection.execute("UPDATE subjects SET desired_mode='vpn' WHERE subject_id='docker:service'")

    def saved():
        with db_session() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT s.*, d.* FROM subjects s JOIN subject_docker d USING (subject_id) ORDER BY s.subject_id"
            )]

    before = saved()
    assert len(before) == 1

    def broken(name):
        assert name == "docker_inventory"
        if failure == "timeout":
            return _FakeScriptResult(name, "", ok=False, stderr="private diagnostic")
        if failure == "missing_helper":
            raise ScriptRunnerError("private diagnostic")
        if failure == "permission":
            raise PermissionError("private diagnostic")
        additional = {
            "malformed": "{", "bad_shape": "null", "missing_id": "{}",
            "identity_changed": json.dumps({**record, "ID": "b" * 12}),
            "incomplete": json.dumps({**record, "Inspect": {"Id": None}}),
            "bare_listing": json.dumps({"ID": "b" * 12, "Names": "other", "Labels": {}}),
            "string_labels": json.dumps({**record, "Names": "other", "Labels": "project=x"}),
            "partial_compose": json.dumps({**record, "Names": "other", "Labels": {"com.docker.compose.project": "p"}}),
            "duplicate": snapshot,
        }
        changed = json.dumps({**record, "IPAddress": "172.20.0.9"})
        return _FakeScriptResult(name, changed + "\n" + additional[failure])

    monkeypatch.setattr(subject_inventory, "_run_script", broken)
    result = sync_subject_inventory()
    assert result["warnings"] and "private diagnostic" not in repr(result)
    assert result["synced_counts"]["docker"] == 0
    assert "docker" not in result["stale_counts"] and saved() == before

    # A verified empty inventory must still report a real removal.
    monkeypatch.setattr(subject_inventory, "_run_script", lambda name: _FakeScriptResult(name, ""))
    assert sync_subject_inventory()["stale_counts"]["docker"] == 1


@pytest.mark.parametrize("bad", ["", "{}", "[null]", '[{"process_name":"ssh"}]', '[{"systemd_unit":"a.service","is_active":"true"}]',
                                 '[{"systemd_unit":"a.service"},{"systemd_unit":"a.service"}]'])
def test_split_host_inventory_preserves_previous_subjects(monkeypatch, tmp_path, bad):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    responses = iter(['[{"systemd_unit":"example.service","is_active":true}]', bad])
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script",
                        lambda name: _FakeScriptResult(name, next(responses)))
    args = dict(requested_by="pytest", discover_docker=False, discover_host=True, discover_xray=False)
    sync_subject_inventory(**args)
    result = sync_subject_inventory(**args)
    assert "host" not in result["stale_counts"]
    assert result["warnings"][0]["error_code"] == "HOST_DISCOVERY_ERROR"
    assert list_subjects(subject_type="host")[0]["is_active"] is True


def test_split_xray_duplicate_subject_and_foreign_collector_do_not_replace_inventory(mesh_ingress, monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_active_xray_subject()
    upsert_external_connection_record({
        "connection_id": "foreign", "system_id": "foreign", "label": "foreign",
        "connection_type": "external_network_source", "runtime_type": "mesh",
        "integration_mode": "command_probe", "refresh_mode": "manual",
        "collector_config": {"script_id": "dataplane_apply"},
    })
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script",
                        lambda *args, **kwargs: pytest.fail("unexpected command"))
    monkeypatch.setattr("fwrouter_api.services.subject_inventory.DEFAULT_XRAY_ADAPTER.list_clients",
                        lambda: [XrayClient(client_id=value, client_uuid=value) for value in ("A-B", "a_b")])
    result = sync_subject_inventory(requested_by="pytest", discover_external_ingress=True,
                                    discover_docker=False, discover_host=False, discover_xray=True)
    assert {item["error_code"] for item in result["warnings"]} == {
        "EXTERNAL_INGRESS_COLLECTOR_NOT_CONFIGURED", "XRAY_DISCOVERY_ERROR",
    }
    subjects = list_subjects(subject_type="explicit_external_client")
    assert len(subjects) == 1 and subjects[0]["is_active"] is True


@pytest.mark.parametrize("discover", [False, True])
def test_split_explicit_host_rows_do_not_retire_unobserved_services(monkeypatch, tmp_path, discover):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    responses = iter(['[{"systemd_unit":"existing.service"}]', "invalid"])
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script",
                        lambda name: _FakeScriptResult(name, next(responses)))
    sync_subject_inventory(discover_docker=False, discover_host=True)
    result = sync_subject_inventory(discover_docker=False, discover_host=discover,
                                    host_services=[{"systemd_unit": "added.service"}])
    assert "host" not in result["stale_counts"]
    assert {row["subject_id"] for row in list_subjects(subject_type="host") if row["is_active"]} == {
        "host:existing-service", "host:added-service",
    }


def test_subject_type_filter_uses_canonical_rows_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, runtime_state, is_active, is_deleted
            ) VALUES ('external:canonical', 'external_network_client', 'external_network_source',
                      'provider-a', 'external:canonical', 'External', 'global', 'active', 1, 0)"""
        )
    rows = list_subjects(subject_type="external_network_client", limit=10)
    assert [item["subject_id"] for item in rows] == ["external:canonical"]


def test_explicit_external_connection_assignment_is_scoped_and_persists(mesh_ingress, monkeypatch, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from fwrouter_api.main import create_app

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    upsert_external_connection_record({
        "connection_id": "mesh-a", "system_id": "mesh-a", "label": "Mesh A",
        "connection_type": "external_network_source", "runtime_type": "mesh",
        "enabled": True, "value_json": "{}",
    })
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode, runtime_state, is_active, metadata_json) "
            "VALUES ('external:mesh:peer-a', 'external_network_client', 'external_network_source', 'mesh', 'peer-a', 'Peer A', 'global', 'inactive', 0, ?)",
            ('{"connection_id":"retired-connection"}',),
        )
        connection.execute("""INSERT INTO traffic_monthly(subject_id,period_month,direct_rx_bytes)
                              VALUES ('external:mesh:peer-a','2026-10',313)""")
        connection.execute("""INSERT INTO traffic_counter_snapshots(counter_key,subject_id,path)
                              VALUES ('fixture','external:mesh:peer-a','direct')""")
        connection.execute("""INSERT INTO subject_user_overrides(subject_id,override_mode)
                              VALUES ('external:mesh:peer-a','direct')""")
    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.put(
        "/api/v2/subjects/external:mesh:peer-a/external-connection",
        json={"connection_id": "mesh-a"},
    ).json()
    assert response["ok"] is True
    assert response["data"]["subject"]["subject_id"] == "mesh-a:peer-a"
    sync_subject_inventory(discover_docker=False, discover_external_ingress=False,
                           external_ingress_nodes=[{"connection_id": "mesh-a", "node_id": "peer-a"}])
    saved = list_subjects(subject_type="external_network_client")
    assert [item["subject_id"] for item in saved] == ["mesh-a:peer-a"]
    assert saved[0]["metadata"]["connection_id"] == "mesh-a"
    assert saved[0]["stable_key"] == "mesh-a:peer-a" and saved[0]["is_active"]
    collision = sync_subject_inventory(
        discover_docker=False, discover_external_ingress=False,
        external_ingress_nodes=[{"connection_id": "mesh-a", "node_id": "peer.a"}],
    )
    assert collision["ok"] is False and collision["synced_counts"]["external_network_client"] == 0
    assert list_subjects(subject_type="external_network_client")[0]["detail"]["node_id"] == "peer-a"
    with db_session() as connection:
        for table in ("traffic_monthly", "traffic_counter_snapshots", "subject_user_overrides"):
            assert connection.execute(f"SELECT subject_id FROM {table}").fetchone()[0] == "mesh-a:peer-a"
        assert connection.execute("SELECT direct_rx_bytes FROM traffic_monthly").fetchone()[0] == 313
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    assert client.get("/api/v2/ui/external-connections/preflight").json()["ok"]
    upsert_external_connection_record({
        "connection_id": "mesh-b", "system_id": "mesh-b", "label": "Mesh B",
        "connection_type": "external_network_source", "runtime_type": "mesh",
        "enabled": True, "value_json": "{}",
    })
    owner_conflict = client.put(
        "/api/v2/subjects/mesh-a:peer-a/external-connection",
        json={"connection_id": "mesh-b"},
    ).json()
    assert owner_conflict["ok"] is False
    assert owner_conflict["error"]["code"] == "EXTERNAL_SUBJECT_CONNECTION_CONFLICT"
    rejected = client.put(
        "/api/v2/subjects/mesh-a:peer-a/external-connection",
        json={"connection_id": "missing"},
    ).json()
    assert rejected["ok"] is False
    assert rejected["error"]["code"] == "EXTERNAL_NETWORK_SOURCE_NOT_FOUND"


def test_builtin_and_external_subject_identity_conflicts_are_rejected_both_ways(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    built_in = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="xray", stable_key="xray:peer-a",
        display_name="Built-in", desired_mode="enabled", runtime_state="active",
        is_active=True, alias=None, metadata={}, detail={}, implementation_kind="xray",
    )
    external = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="external_network_client", stable_key="xray:peer-a",
        display_name="External", desired_mode="global", runtime_state="active",
        is_active=True, alias=None, metadata={"connection_id": "mesh-a"}, detail={},
        implementation_kind="mesh",
    )
    assert _upsert_subject(built_in) is True
    assert _upsert_subject(external) is False
    assert _upsert_subject(external) is False
    saved = next(item for item in list_subjects() if item["subject_id"] == "xray:peer-a")
    assert saved["subject_type"] == "xray"
    assert saved["display_name"] == "Built-in"


def test_sync_identity_collision_is_not_counted_and_stales_only_exact_external_owner(
    mesh_ingress, monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services import subject_inventory as inventory

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    built_in = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="xray", stable_key="xray:peer-a",
        display_name="Built-in", desired_mode="enabled", runtime_state="active",
        is_active=True, alias=None, metadata={}, detail={}, implementation_kind="xray",
    )
    scoped_existing = SubjectInventoryRecord(
        subject_id="external:mesh:stale", subject_type="external_network_client", stable_key="external:mesh:stale",
        display_name="Stale peer", desired_mode="global", runtime_state="active",
        is_active=True, alias=None, metadata={"connection_id": "mesh-a"}, detail={}, implementation_kind="mesh",
    )
    collision = SubjectInventoryRecord(
        subject_id="xray:peer-a", subject_type="external_network_client", stable_key="xray:peer-a",
        display_name="Collision", desired_mode="global", runtime_state="active",
        is_active=True, alias=None, metadata={"connection_id": "mesh-a"}, detail={}, implementation_kind="mesh",
    )
    assert _upsert_subject(built_in) is True
    assert _upsert_subject(scoped_existing) is True
    upsert_external_connection_record({
        "connection_id": "mesh-a", "system_id": "mesh-a", "label": "Mesh A",
        "connection_type": "external_network_source", "runtime_type": "mesh",
        "enabled": True, "collector_config": {"script_id": "mesh_probe"}, "value_json": "{}",
    })
    contract = {"subject_type": "external_network_client", "implementation_kind": "mesh", "collector_config": {"script_id": "mesh_probe"}}
    from fwrouter_api.services.external_connections_registry import get_external_connection

    monkeypatch.setattr(inventory, "enabled_ingress_connections", lambda: {"mesh-a": get_external_connection("mesh-a")})
    monkeypatch.setattr(inventory, "ingress_probe_enabled", lambda item: True)
    monkeypatch.setattr(inventory, "external_ingress_contract", lambda provider: contract if provider == "mesh" else None)
    monkeypatch.setattr(inventory, "_run_script", lambda *args, **kwargs: _FakeScriptResult("mesh_probe", "{}"))
    monkeypatch.setattr(inventory, "external_ingress_clients_from_script_result", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(inventory, "_verified_external_inventory_records", lambda *args, **kwargs: ([collision], True))

    result = sync_subject_inventory(discover_external_ingress=True, discover_docker=False)
    assert result["ok"] is False
    assert result["synced_counts"]["external_network_client"] == 0
    assert result["stale_counts"]["external_network_client"] == 1
    saved = {item["subject_id"]: item for item in list_subjects()}
    assert saved["xray:peer-a"]["subject_type"] == "xray"
    assert saved["xray:peer-a"]["is_active"] is True
    assert saved["external:mesh:stale"]["is_active"] is False


@pytest.mark.parametrize("change", ["disabled", "replaced", "recreated", "empty"])
def test_inventory_discards_late_peer_changes_only_for_changed_owner(mesh_ingress, monkeypatch, tmp_path, change):
    from fwrouter_api.services.external_connections_registry import delete_external_connection_record

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    configs = {}
    for key in ("first", "second"):
        configs[key] = {
            "connection_id": key, "connection_type": "external_network_source",
            "runtime_type": "mesh", "integration_mode": "command_probe",
            "collector_config": {"script_id": "mesh_status", "extra_args": [key]},
        }
        upsert_external_connection_record(configs[key])
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    sync_subject_inventory(discover_docker=False, external_ingress_nodes=[
        {"connection_id": key, "node_id": "old"} for key in configs
    ])

    def probe(script_id, extra_args):
        if extra_args == ["first"]:
            config = configs["first"].copy()
            if change == "recreated":
                assert delete_external_connection_record("first")
            elif change == "disabled":
                config["enabled"] = False
            else:
                config["address"] = "replacement.invalid"
            upsert_external_connection_record(config)
            if change == "empty":
                return _FakeScriptResult(script_id, '{"Peer":[]}')
        return _FakeScriptResult(script_id, '{"Peer":[{"ID":"new","Online":true,"Addresses":["192.0.2.1"]}]}')

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", probe)
    result = sync_subject_inventory(discover_docker=False, discover_external_ingress=True)
    assert result["ok"] is False
    assert [w["error_code"] for w in result["warnings"]] == ["EXTERNAL_INGRESS_SOURCE_CONFLICT"]
    assert result["sources"]["first"]["complete"] is False
    assert result["sources"]["first"]["peers_imported_count"] == 0
    assert result["synced_counts"]["external_network_client"] == 1
    assert result["stale_counts"]["external_network_client"] == 1
    assert {row["subject_id"] for row in list_subjects(subject_type="external_network_client") if row["is_active"]} == {
        "first:old", "second:new",
    }

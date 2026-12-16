from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env
from fwrouter_api.db.connection import initialize_database


import json
from pathlib import Path
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.adapters.xray import XrayClient
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
from fwrouter_api.services.subject_inventory import sync_subject_inventory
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
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult(
                "docker_ps",
                json.dumps(
                    {
                        "ID": "abc",
                        "Image": "ghcr.io/example/app:latest",
                        "Names": "homeassistant",
                        "Labels": {
                            "com.docker.compose.project": "compose",
                            "com.docker.compose.service": "homeassistant",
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
    assert docker_subjects[0]["display_name"] == "homeassistant"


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


def test_only_complete_dhcpv4_snapshots_retire_lan_clients(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import subject_inventory

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    leases = tmp_path / "synthetic.leases"
    monkeypatch.setattr(subject_inventory, "Path", lambda _: leases)

    def sync():
        return sync_subject_inventory(requested_by="pytest", discover_docker=False)["stale_counts"]

    def active_ids():
        return {row["subject_id"] for row in list_subjects(subject_type="lan") if row["is_active"]}

    first = "lan:02-00-00-00-00-01"
    second = "lan:02-00-00-00-00-02"
    leases.write_bytes(b"0 02:00:00:00:00:01 192.0.2.1 first *\n")
    sync()
    assert active_ids() == {first}

    leases.unlink()
    assert "lan" not in sync()
    assert active_ids() == {first}
    leases.mkdir()  # A directory at the lease path makes the read raise OSError.
    assert "lan" not in sync()
    assert active_ids() == {first}
    leases.rmdir()

    valid_lease = b"0 02:00:00:00:00:02 192.0.2.2 second 01:02:00:00:00:02\n"
    for malformed in (
        b"truncated\n",
        b"0 02:00:00:00:00:04 192.0.2.4 incomplete\n",
        b"0 broken-identity 192.0.2.4 bad-identity *\n",
        b"0 02:00:00:00:00:04 999.0.2.4 bad-address *\n",
        b"0 02:00:00:00:00:04 192.0.2.4 bad-client-id not-hex\n",
        b"0 02:00:00:00:00:04 192.0.2.4 bad-encoding-\xff *\n",
    ):
        leases.write_bytes(malformed + valid_lease)
        assert "lan" not in sync()
        assert {row["subject_id"] for row in list_subjects(subject_type="lan")} == {first, second}
        assert active_ids() == {first, second}

    fragment = b"0 02:00:00:00:00:03 192.0.2.3 phantom *"
    leases.write_bytes(valid_lease + fragment)
    assert "lan" not in sync()
    assert {row["subject_id"] for row in list_subjects(subject_type="lan")} == {first, second}
    assert active_ids() == {first, second}

    leases.write_bytes(b"")
    assert sync()["lan"] == 2
    assert active_ids() == set()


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

    lan = find_subject_by_ip("192.168.0.10")
    external = find_subject_by_ip("100.64.0.10")

    assert lan is not None
    assert lan["subject_id"] == "lan:active"
    assert lan["detail"]["hostname"] == "active-lan"
    assert find_subject_by_ip("192.168.0.11") is None
    assert external is not None
    assert external["subject_id"] == "connection-a:active"
    assert external["detail"]["hostname"] == "active-external"


def test_subject_inventory_sync_imports_docker_with_string_labels(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult(
                "docker_ps",
                json.dumps(
                    {
                        "ID": "abc",
                        "Image": "ghcr.io/example/app:latest",
                        "Names": "fwrouter-mihomo",
                        "Labels": "com.docker.compose.project=fwrouter-mihomo,com.docker.compose.service=mihomo",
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
    assert docker_subjects[0]["subject_id"] == "docker:fwrouter-mihomo:mihomo"
    assert docker_subjects[0]["display_name"] == "mihomo"


def test_subject_inventory_sync_imports_routed_and_online_tailscale_peers(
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
            "runtime_type": "tailscale",
            "integration_mode": "command_probe",
            "refresh_mode": "manual",
            "collector_config": {"script_id": "tailscale_status"},
        }
    )

    tailscale_payload = {
        "Peer": {
            "peer-1": {
                "ID": "peer-1",
                "HostName": "routed-node",
                "TailscaleIPs": ["100.64.0.2"],
                "Online": True,
                "through_fwrouter": True,
            },
            "peer-2": {
                "ID": "peer-2",
                "HostName": "online-overlay",
                "TailscaleIPs": ["100.64.0.3"],
                "Online": True,
            },
            "peer-3": {
                "ID": "peer-3",
                "HostName": "offline-overlay",
                "TailscaleIPs": ["100.64.0.4"],
                "Online": False,
            },
        }
    }

    def _fake_run(script_id: str, extra_args=None):
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult("docker_ps", "")
        if script_id == "tailscale_status":
            return _FakeScriptResult("tailscale_status", json.dumps(tailscale_payload))
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_tailscale=True,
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


def test_external_ingress_provider_discovery_requires_registered_connection(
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
        discover_external_ingress_providers=["tailscale"],
    )

    assert result["synced_counts"]["external_network_client"] == 0
    assert result["external_ingress_policy"]["providers"] == ["tailscale"]
    assert result["external_ingress_policy"]["connections"] == []
    assert result["warnings"][0]["error_code"] == "EXTERNAL_INGRESS_CONNECTION_REQUIRED"
    assert list_subjects(subject_type="external_network_client") == []


def test_external_ingress_sync_scopes_subjects_and_stale_state_by_connection(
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
                "runtime_type": "tailscale",
                "integration_mode": "command_probe",
                "refresh_mode": "manual",
                "collector_config": {"script_id": "tailscale_status", "extra_args": [extra_arg]},
            }
        )

    payloads = {
        "home": {
            "Peer": {
                "shared-node": {
                    "ID": "shared-node",
                    "HostName": "Home",
                    "TailscaleIPs": ["100.64.0.2"],
                    "Online": True,
                }
            }
        },
        "lab": {
            "Peer": {
                "shared-node": {
                    "ID": "shared-node",
                    "HostName": "Lab",
                    "TailscaleIPs": ["100.64.0.3"],
                    "Online": True,
                }
            }
        },
    }

    def _fake_run(script_id: str, extra_args=None):
        return _FakeScriptResult(script_id, json.dumps(payloads[extra_args[0]]))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["tailscale"],
    )

    assert result["synced_counts"]["external_network_client"] == 2
    assert set(result["external_ingress_policy"]["connections"]) == {"connection-a", "connection-b"}
    subjects = list_subjects(subject_type="external_network_client")
    assert {subject["subject_id"] for subject in subjects} == {
        "connection-a:shared-node",
        "connection-b:shared-node",
    }
    assert {subject["runtime_state"] for subject in subjects} == {"active"}

    lab_before_failure = payloads["lab"]
    failed_envelope = {
        "ok": False,
        "Peer": {
            "invalid-node": {
                "ID": "invalid-node",
                "HostName": "Do not import",
                "TailscaleIPs": ["192.0.2.99"],
                "Online": True,
            }
        },
    }
    assert _FakeScriptResult("tailscale_status", json.dumps(failed_envelope)).ok is True
    payloads["lab"] = failed_envelope
    payloads["home"]["ok"] = True

    def scoped_states():
        return {
            subject["subject_id"]: subject["runtime_state"]
            for subject in list_subjects(subject_type="external_network_client")
        }

    both_active = {"connection-a:shared-node": "active", "connection-b:shared-node": "active"}
    failed_scope = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["tailscale"],
    )
    assert scoped_states() == both_active
    assert failed_scope["synced_counts"]["external_network_client"] == 1
    assert failed_scope["stale_counts"]["external_network_client"] == 0
    assert "connection-a" in failed_scope["sources"]
    assert "connection-b" not in failed_scope["sources"]
    assert {
        "source": "tailscale_status",
        "error_code": "TAILSCALE_STATUS_FAILED",
        "message": "tailscale_status failed.",
    } in failed_scope["warnings"]

    # Explicit rows remain writable, but failed scoped attempts can't retire other rows.
    supplied = [{"connection_id": "connection-a", "node_id": "shared-node", "online": True}]
    payloads["home"] = failed_envelope
    mixed = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["tailscale"],
        tailscale_nodes=supplied,
    )
    assert mixed["synced_counts"]["external_network_client"] == 1
    assert "external_network_client" not in mixed["stale_counts"]
    assert scoped_states() == both_active

    manual_only = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        tailscale_nodes=supplied,
    )
    assert manual_only["stale_counts"]["external_network_client"] == 1
    assert scoped_states() == {"connection-a:shared-node": "active", "connection-b:shared-node": "inactive"}
    payloads["lab"] = lab_before_failure

    payloads["home"] = {"Peer": {}}
    result = sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress_providers=["tailscale"],
    )

    subjects_by_id = {subject["subject_id"]: subject for subject in list_subjects(subject_type="external_network_client")}
    assert result["stale_counts"]["external_network_client"] == 1
    assert subjects_by_id["connection-a:shared-node"]["runtime_state"] == "inactive"
    assert subjects_by_id["connection-b:shared-node"]["runtime_state"] == "active"


def test_scoped_external_inventory_keeps_uncertain_prior_records_and_updates_neighbors(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    for connection_id in ("synthetic-a", "synthetic-b"):
        upsert_external_connection_record({
            "connection_id": connection_id,
            "system_id": connection_id,
            "label": connection_id,
            "connection_type": "external_network_source",
            "runtime_type": "tailscale",
            "integration_mode": "command_probe",
            "refresh_mode": "manual",
            "collector_config": {"script_id": "tailscale_status", "extra_args": [connection_id]},
        })

    def peer(peer_id, name):
        return {"ID": peer_id, "HostName": name, "Online": True, "TailscaleIPs": ["192.0.2.24"]}

    initial_a = {
        "shared": peer("shared", "Prior A"),
        "bad-online": peer("bad-online", "Prior bad"),
        "unknown-online": peer("unknown-online", "Prior unknown"),
        "absent": peer("absent", "Prior absent"),
        "neighbor": peer("neighbor", "Prior neighbor"),
    }
    payloads = {
        "synthetic-a": {"Peer": initial_a},
        "synthetic-b": {"Peer": {"shared": peer("shared", "Prior B")}},
    }

    def fake_run(script_id, extra_args=None):
        assert script_id == "tailscale_status" and extra_args in (["synthetic-a"], ["synthetic-b"])
        return _FakeScriptResult(script_id, json.dumps(payloads[extra_args[0]]))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", fake_run)

    def sync(*, include_all=False):
        return sync_subject_inventory(
            requested_by="pytest",
            discover_docker=False,
            discover_external_ingress_providers=["tailscale"],
            include_all_external_ingress_peers=include_all,
        )

    def states():
        return {
            subject["subject_id"]: (subject["display_name"], subject["is_active"])
            for subject in list_subjects(subject_type="external_network_client")
        }

    sync()
    prior = states()
    payloads["synthetic-a"] = {"Peer": [
        peer("shared", "Conflicting edit"),
        {"ID": "shared", "Online": False},  # The legacy default filter hides this row.
        {**peer("bad-online", "Untyped edit"), "Online": "false"},
        {"ID": "unknown-online", "HostName": "Untyped routed", "through_fwrouter": True},
        {**peer("bad-id", "Malformed identity"), "ID": {"invalid": "id"}},
        peer("neighbor", "Updated neighbor"),
    ]}
    changed = sync()
    assert changed["synced_counts"]["external_network_client"] == 2
    assert changed["stale_counts"]["external_network_client"] == 0
    assert states() == {**prior, "synthetic-a:neighbor": ("Updated neighbor", True)}

    payloads["synthetic-a"] = {"Peer": {}, "Peers": {"absent": peer("absent", "Secondary alias")}}
    conflicting_alias = sync()
    assert conflicting_alias["warnings"] == []
    assert conflicting_alias["synced_counts"]["external_network_client"] == 1
    assert conflicting_alias["stale_counts"]["external_network_client"] == 0
    assert states() == {**prior, "synthetic-a:neighbor": ("Updated neighbor", True)}

    payloads["synthetic-a"] = {"Peer": {"neighbor": peer("neighbor", "Primary alias")}, "Peers": "invalid"}
    malformed_alias = sync()
    assert malformed_alias["warnings"] == []
    assert malformed_alias["synced_counts"]["external_network_client"] == 2
    assert malformed_alias["stale_counts"]["external_network_client"] == 0
    assert states() == {**prior, "synthetic-a:neighbor": ("Primary alias", True)}

    payloads["synthetic-a"] = {"Peer": {"dropped": "invalid row", "neighbor": peer("neighbor", "Still confirmed")}}
    payloads["synthetic-b"] = {"Peer": {}}
    incomplete = sync(include_all=True)
    assert incomplete["synced_counts"]["external_network_client"] == 1
    assert incomplete["stale_counts"]["external_network_client"] == 1
    assert states() == {
        **prior,
        "synthetic-a:neighbor": ("Still confirmed", True),
        "synthetic-b:shared": ("Prior B", False),
    }

    payloads["synthetic-a"] = {"Peer": [], "complete": True}
    payloads["synthetic-b"] = {"Peer": {"shared": peer("shared", "Prior B")}}
    cleared = sync()
    assert cleared["synced_counts"]["external_network_client"] == 1
    assert cleared["stale_counts"]["external_network_client"] == len(initial_a)
    assert states() == {
        **{subject_id: (name, False) for subject_id, (name, _) in prior.items()},
        "synthetic-a:neighbor": ("Still confirmed", False),
        "synthetic-b:shared": ("Prior B", True),
    }


def test_tailscale_inventory_evidence_stays_separate_from_scoped_subject_intent(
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
            "runtime_type": "tailscale",
            "integration_mode": "command_probe",
            "refresh_mode": "manual",
            "collector_config": {"script_id": "tailscale_status", "extra_args": [tag]},
        })

    peer_id = "shared-peer"
    subject_a, subject_b = "synthetic-a:shared-peer", "synthetic-b:shared-peer"
    peers = {
        "scope-a": {"ID": peer_id, "Online": False, "through_fwrouter": True},
        "scope-b": {"ID": peer_id, "Online": True, "TailscaleIPs": ["192.0.2.24"]},
    }
    script_calls = []

    def fake_run(script_id, extra_args=None):
        assert script_id == "tailscale_status" and extra_args in (["scope-a"], ["scope-b"])
        tag = extra_args[0]
        script_calls.append(tag)
        return _FakeScriptResult(script_id, json.dumps({"Peer": {peer_id: peers[tag]}}))

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._discover_lan_records", lambda: ([], True))
    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", fake_run)

    def sync(*, include_all=False):
        result = sync_subject_inventory(
            requested_by="pytest", discover_docker=False, discover_host=False, discover_xray=False,
            discover_external_ingress_providers=["tailscale"], include_all_external_ingress_peers=include_all,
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
        assert contract["provider"] == "tailscale"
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
    assert result["tombstoned_counts"]["host_legacy"] == 1
    subjects = list_subjects(subject_type="host", include_deleted=True)
    subject_ids = {subject["subject_id"] for subject in subjects}
    assert "host:ssh" in subject_ids
    legacy = next(subject for subject in subjects if subject["subject_id"] == "host:ssh-service")
    assert legacy["is_deleted"] is True
    ssh = next(subject for subject in subjects if subject["subject_id"] == "host:ssh")
    assert ssh["is_active"] is True
    assert ssh["runtime_state"] == "running"


def test_subject_inventory_sync_does_not_mark_host_missing_when_host_discovery_is_disabled(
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
        if script_id == "tailscale_status":
            return _FakeScriptResult("tailscale_status", json.dumps({"Peer": {}}))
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
        discover_tailscale=True,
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
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult("docker_ps", "", ok=False, stderr="docker unavailable")
        raise AssertionError(script_id)

    monkeypatch.setattr("fwrouter_api.services.subject_inventory._run_script", _fake_run)

    result = sync_subject_inventory(requested_by="pytest", discover_docker=True)

    assert result["warnings"][0]["error_code"] == "DOCKER_PS_FAILED"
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


def test_subject_inventory_sync_tombstones_inactive_legacy_compose_docker_subject(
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

    def _fake_run(script_id: str, extra_args=None):
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult(
                "docker_ps",
                json.dumps(
                    {
                        "ID": "abc",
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
    assert result["tombstoned_counts"]["docker_legacy"] == 1
    subjects = list_subjects(subject_type="docker", include_deleted=True)
    canonical = next(
        subject for subject in subjects if subject["subject_id"] == "docker:project:service"
    )
    legacy = next(
        subject for subject in subjects if subject["subject_id"] == "docker:project-service"
    )
    assert canonical["is_active"] is True
    assert legacy["is_deleted"] is True


def test_subject_inventory_sync_imports_enriched_docker_runtime_details(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    def _fake_run(script_id: str, extra_args=None):
        if script_id in {"docker_inventory", "docker_ps"}:
            return _FakeScriptResult(
                script_id,
                json.dumps(
                    {
                        "ID": "abc",
                        "Image": "ghcr.io/example/homeassistant:latest",
                        "Names": "homeassistant",
                        "Labels": {
                            "com.docker.compose.project": "compose",
                            "com.docker.compose.service": "homeassistant",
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
    subject = next(subject for subject in list_subjects(subject_type="docker") if subject["subject_id"] == "docker:compose:homeassistant")
    assert subject["detail"]["ip_address"] is None
    assert subject["detail"]["source"]["NetworkMode"] == "host"
    assert subject["detail"]["source"]["ProcessUids"] == [0, 65532]
    assert subject["detail"]["source"]["Listeners"][0]["port"] == 8123

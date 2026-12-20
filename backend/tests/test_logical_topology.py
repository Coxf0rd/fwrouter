from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.services import logical_topology
from fwrouter_api.services import server_ping
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_CAPABILITY_HEALTH,
    RUNTIME_CAPABILITY_LIST_SERVERS,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
    RUNTIME_ROLE_VPN_DATAPLANE,
    RuntimeAdapterRegistration,
    register_runtime_adapter,
)




@pytest.mark.parametrize("bound", [False, True])
def test_malformed_capabilities_cannot_authorize_bulk_probe(monkeypatch, bound) -> None:
    def unexpected(*_args, **_kwargs):
        pytest.fail("malformed declarations must stop before database or runtime access")

    adapter = {"capabilities": {
        RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE: False,
        RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE: False,
        RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY: False,
    }}
    operations = SimpleNamespace(
        get_logical_group_state=unexpected, probe_logical_group=unexpected, probe_logical_groups=unexpected,
    )
    monkeypatch.setattr(logical_topology, "db_session", unexpected)
    monkeypatch.setattr(logical_topology, "active_runtime_adapter", lambda _role: adapter)
    monkeypatch.setattr(logical_topology, "runtime_adapter_operations", lambda _adapter: operations)
    runtime = (adapter, operations, ("test", "owner", "generation")) if bound else None
    assert logical_topology.check_logical_server_delays(["test"], _bound_runtime=runtime) is None


def _server(server_id: str, name: str, endpoints: list[tuple[str, int]]) -> dict:
    raw = {"name": name, "_fwrouter_runtime_name": name}
    if endpoints:
        raw["_fwrouter_topology"] = {
            "kind": "logical_profile",
            "endpoints": [
                {
                    "identity": member_id,
                    "runtime": {"name": name, "type": "socks5", "server": "203.0.113.10", "port": port},
                }
                for member_id, port in endpoints
            ],
        }
    return {"server_id": server_id, "raw": raw}


def _seed_servers(*servers: dict) -> None:
    with db_session() as connection:
        for server in servers:
            connection.execute(
                "INSERT INTO servers (server_id, server_name, provider_name, raw_json, inventory_state) VALUES (?, ?, 'pytest', ?, 'active')",
                (server["server_id"], server["raw"]["name"], json.dumps(server["raw"])),
            )


class _NativeRuntime:
    def __init__(self, snapshots: dict[str, dict], probe_snapshots: dict[str, dict] | None = None, server_targets: list[str] | None = None) -> None:
        self.snapshots = snapshots
        self.probe_snapshots = probe_snapshots or snapshots
        self.server_targets = server_targets
        self.group_probes: list[str] = []
        self.bulk_probes: list[list[str]] = []
        self.member_probes: list[tuple[str, str]] = []
        self.local_probes: list[str] = []
        self.group_states: list[str] = []

    def list_servers(self):
        if self.server_targets is None:
            raise NotImplementedError
        return [SimpleNamespace(server_id=value) for value in self.server_targets]

    def get_logical_group_state(self, target: str) -> dict:
        self.group_states.append(target)
        return json.loads(json.dumps(self.snapshots[target]))

    def get_logical_groups_state(self, targets: list[str]) -> list[dict]:
        return [self.get_logical_group_state(target) for target in targets]

    def probe_logical_group(self, target: str, **kwargs) -> dict:
        self.group_probes.append(target)
        return json.loads(json.dumps(self.probe_snapshots[target]))

    def probe_logical_member(self, target: str, member: str, **kwargs) -> dict:
        self.member_probes.append((target, member))
        return json.loads(json.dumps(self.probe_snapshots[target]))

    def probe_logical_groups(self, targets: list[str], **kwargs) -> list[dict]:
        self.bulk_probes.append(list(targets))
        return [json.loads(json.dumps(self.probe_snapshots[target])) for target in targets]

    def check_delay(self, target: str, **kwargs):
        self.local_probes.append(target)
        raise AssertionError("local probe must not run")


def _register_native_runtime(
    monkeypatch, runtime: _NativeRuntime, *, bulk: bool = False, source: dict | None = None,
) -> None:
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="native-runtime",
            capabilities=frozenset(
                {
                    RUNTIME_CAPABILITY_HEALTH,
                    RUNTIME_CAPABILITY_LIST_SERVERS,
                    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
                    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
                    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
                    RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
                }
                | ({RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY} if bulk else set())
            ),
            priority=100,
            replacement_targets=frozenset({"native-runtime"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "native-runtime",
                "lifecycle_mode": "external",
                "ready": True,
                "source": source if source is not None else {"kind": "test"},
            },
            operations_factory=lambda adapter: runtime,
        )
    )


def _snapshot(
    target: str,
    effective: str,
    members: list[tuple[str, str, int | None, str | None]],
) -> dict:
    return {
        "ok": True,
        "logical_runtime_target": target,
        "effective_member_runtime_identity": effective,
        "observed_at": "2026-09-20T00:00:00+00:00",
        "evidence_source": "runtime_native",
        "members": [
            {
                "runtime_identity": identity,
                "status": status,
                "latency_ms": latency,
                "checked_at": checked_at,
                "error_code": None if status == "healthy" else "RUNTIME_MEMBER_UNAVAILABLE",
                "error_message": None,
            }
            for identity, status, latency, checked_at in members
        ],
    }


def test_topology_keeps_distinct_same_name_profiles_and_member_churn(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    first = _server("logical-a", "Same label", [("member-a", 1001), ("member-b", 1002)])
    second = _server("logical-b", "Same label", [("member-c", 1003)])
    _seed_servers(first, second)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [first, second])
    first_topology = logical_topology.get_logical_topology("logical-a")
    second_topology = logical_topology.get_logical_topology("logical-b")
    assert first_topology["topology_kind"] == "structured_profile"
    assert first_topology["health"]["total_members"] == 2
    assert second_topology["health"]["total_members"] == 1
    changed = _server("logical-a", "Renamed label", [("member-b", 1002), ("member-d", 1004)])
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [changed])
    topology = logical_topology.get_logical_topology("logical-a")
    assert [item["member_id"] for item in topology["members"] if item["is_active"]] == ["member-b", "member-d"]
    assert topology["logical_server_id"] == "logical-a"


def test_active_observation_follows_current_routing_target_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    first = _server("logical-a", "Alpha", [("member-a", 1001)])
    second = _server("logical-b", "Beta", [("member-b", 1002)])
    _seed_servers(first, second)
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [first, second])
        connection.execute(
            "UPDATE routing_global_state SET server_mode = 'auto', active_auto_server_id = 'logical-b' WHERE id = 1"
        )
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    runtime = _NativeRuntime(
        {
            "Beta": _snapshot("Beta", "Beta :: member-b", [("Beta :: member-b", "healthy", 42, checked_at)]),
            "Alpha": _snapshot("Alpha", "Alpha :: member-a", [("Alpha :: member-a", "healthy", 99, checked_at)]),
        }
    )
    _register_native_runtime(monkeypatch, runtime)

    result = logical_topology.observe_active_paths()

    assert result["observed"] == 1
    assert result["mapped"] == 1
    assert runtime.group_states == ["Beta"]
    topology = logical_topology.get_logical_topology("logical-b")
    assert topology["members"][0]["latency_ms"] == 42
    assert topology["members"][0]["checked_at"] == checked_at.replace("T", " ").replace("+00:00", "")
    assert topology["members"][0]["source"] == "runtime_native"
    assert topology["members"][0]["freshness"] == "fresh"
    other = logical_topology.get_logical_topology("logical-a")
    assert other["members"][0]["latency_ms"] is None


def test_active_lane_imports_only_runtime_effective_member(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-active-only", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    snapshot = _snapshot("Profile", "Profile :: member-b", [
        ("Profile :: member-a", "healthy", 31, checked_at),
        ("Profile :: member-b", "healthy", 42, checked_at),
    ])
    imported = logical_topology._import_runtime_snapshot(
        "logical-active-only", snapshot, adapter={"adapter_id": "test"},
        probe_reason="active_observation", probe_lane="active", effective_only=True,
    )
    assert imported["imported"] == 1
    topology = logical_topology.get_logical_topology("logical-active-only")
    assert [member["status"] for member in topology["members"]] == ["unknown", "healthy"]
    assert topology["members"][1]["checked_at"] == checked_at.replace("T", " ").replace("+00:00", "")


def test_explicit_recovery_health_refresh_persists_successful_group_outcome(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-recovery-refresh", "Profile", [("member-a", 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    snapshot = _snapshot("Profile", "Profile :: member-a", [("Profile :: member-a", "healthy", 37, checked_at)])
    logical_topology.import_runtime_health_snapshot(
        "logical-recovery-refresh", snapshot, adapter={"adapter_id": "test"},
        probe_reason="watchdog_recovery", probe_lane="recovery_full_refresh",
    )
    with db_session() as connection:
        outcome = connection.execute("SELECT outcome, checked_at FROM logical_server_group_probe_outcome WHERE logical_server_id = ?", ("logical-recovery-refresh",)).fetchone()
    assert outcome["outcome"] == "success"
    assert outcome["checked_at"] == snapshot["observed_at"].replace("T", " ").replace("+00:00", "")


def test_single_endpoint_is_logical_server_with_one_member(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("single-a", "Single Alpha", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])

    topology = logical_topology.get_logical_topology("single-a")

    assert topology["logical_server_id"] == "single-a"
    assert topology["topology_kind"] == "concrete_single"
    assert topology["health"]["total_members"] == 1
    assert topology["members"][0]["member_id"] == "single-a"
    assert topology["members"][0]["runtime_name"] == "Single Alpha"


def test_member_health_aggregates_without_crossing_logical_boundary(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute("INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status) VALUES ('logical-a', 'member-a', ?, 'failed')", (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,))
        connection.execute("INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status) VALUES ('logical-a', 'member-b', ?, 'healthy')", (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,))
    topology = logical_topology.get_logical_topology("logical-a")
    assert topology["health"] == {"status": "usable", "usable_members": 1, "total_members": 2}
    with db_session() as connection:
        connection.execute("UPDATE logical_server_member_health SET status = 'failed' WHERE logical_server_id = 'logical-a'")
    assert logical_topology.get_logical_topology("logical-a")["health"]["status"] == "unavailable"


def test_mixed_failed_and_unknown_member_health_is_unknown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status) VALUES ('logical-a', 'member-a', ?, 'failed')",
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        )

    assert logical_topology.get_logical_topology("logical-a")["health"]["status"] == "unknown"


def test_stale_member_health_is_not_healthy_or_failed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            """
            INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status, checked_at)
            VALUES ('logical-a', 'member-a', ?, 'healthy', datetime('now', '-3600 seconds'))
            """,
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        )

    topology = logical_topology.get_logical_topology("logical-a")

    assert topology["members"][0]["status"] == "stale"
    assert topology["health"]["status"] == "unknown"


def test_failed_stale_member_reprobe_can_recover_to_healthy(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            """
            INSERT INTO logical_server_member_health (
                logical_server_id,
                member_id,
                provider_role,
                status,
                checked_at,
                consecutive_failures
            )
            VALUES ('logical-a', 'member-a', ?, 'failed', datetime('now', '-3600 seconds'), 3)
            """,
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        )

    class _Adapter:
        def check_delay(self, server_id: str, **kwargs):
            return SimpleNamespace(ok=True, delay_ms=77, error_code=None, error_message=None, details={})

    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _Adapter())

    result = logical_topology.check_member_delay("logical-a", "member-a")
    topology = logical_topology.get_logical_topology("logical-a")

    assert result["ok"] is True
    assert result["status"] == "healthy"
    assert topology["members"][0]["status"] == "healthy"
    assert topology["members"][0]["latency_ms"] == 77
    assert topology["health"] == {"status": "usable", "usable_members": 1, "total_members": 1}
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT consecutive_failures
            FROM logical_server_member_health
            WHERE logical_server_id = 'logical-a'
              AND member_id = 'member-a'
              AND provider_role = ?
            """,
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        ).fetchone()
        assert row["consecutive_failures"] == 0


def test_same_raw_member_failure_after_ttl_does_not_duplicate_transition(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-stale", "Laptop Exit", [("member-stale", 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        old = "2026-09-28T00:00:00+00:00"
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="failed",
            latency_ms=None, error_code="TIMEOUT", error_message=None, evidence={"evidence_source": "test"}, checked_at=old,
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="failed",
            latency_ms=None, error_code="TIMEOUT", error_message=None, evidence={"evidence_source": "test"}, checked_at="2026-09-28T00:01:00+00:00",
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="healthy",
            latency_ms=20, error_code=None, error_message=None, evidence={"evidence_source": "test"}, checked_at="2026-09-28T00:02:00+00:00",
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="healthy",
            latency_ms=20, error_code=None, error_message=None, evidence={"evidence_source": "test"}, checked_at="2026-09-28T00:03:00+00:00",
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="stale",
            latency_ms=None, error_code="STALE_SAMPLE", error_message=None, evidence={"evidence_source": "test"}, checked_at="2026-09-28T00:04:00+00:00",
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-stale", member_id="member-stale", status="unknown",
            latency_ms=None, error_code=None, error_message=None, evidence={"evidence_source": "test"}, checked_at="2026-09-28T00:05:00+00:00",
        )
        rows = connection.execute(
            "SELECT level, details_json FROM operational_logs WHERE event_type = 'logical_member_health_transition' ORDER BY created_at, event_id"
        ).fetchall()

    details = [json.loads(row["details_json"]) for row in rows]
    assert len(details) == 4
    assert {item["new_status"] for item in details} == {"failed", "healthy", "stale", "unknown"}
    recovery = next(item for item in details if item["new_status"] == "healthy")
    assert recovery["event_code"] == "HEALTH_MEMBER_RECOVERED"
    assert recovery["logical_server_label"] == "Laptop Exit"
    assert recovery["member_number"] == 1
    assert {row["level"] for row in rows if json.loads(row["details_json"])["new_status"] in {"stale", "unknown"}} == {"info"}


class _FakeDelayAdapter:
    def __init__(self) -> None:
        self.now = "Profile :: member-a"
        self.delays = {
            "Profile": SimpleNamespace(ok=True, delay_ms=200, error_code=None, error_message=None, details={}, to_dict=lambda: {"ok": True, "delay_ms": 200}),
            "Profile :: member-a": SimpleNamespace(ok=True, delay_ms=80, error_code=None, error_message=None, details={}, to_dict=lambda: {"ok": True, "delay_ms": 80}),
            "Profile :: member-b": SimpleNamespace(ok=True, delay_ms=140, error_code=None, error_message=None, details={}, to_dict=lambda: {"ok": True, "delay_ms": 140}),
        }

    def get_proxy_state(self, proxy_name: str) -> dict:
        return {"name": proxy_name, "type": "Fallback", "now": self.now, "all": ["Profile :: member-a", "Profile :: member-b"]}

    def check_delay(self, server_id: str, **kwargs):
        return self.delays[server_id]


def test_active_member_observation_tracks_mihomo_runtime_switch(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    adapter = _FakeDelayAdapter()
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    first = logical_topology.observe_active_member("logical-a")
    adapter.now = "Profile :: member-b"
    second = logical_topology.observe_active_member("logical-a")

    assert first["member_id"] == "member-a"
    assert second["member_id"] == "member-b"
    assert logical_topology.get_logical_topology("logical-a")["active_member_id"] == "member-b"
    logical_topology.observe_active_member("logical-a")
    with db_session() as connection:
        rows = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type = 'logical_effective_member_changed'"
        ).fetchall()
    assert len(rows) == 2
    details = json.loads(rows[-1]["details_json"])
    assert details["old_member_id"] == "member-a"
    assert details["new_member_id"] == "member-b"


def test_member_health_transitions_emit_only_on_state_changes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-health", "Health", [("member-1", 1080)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    checked = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    evidence = {"adapter_id": "test-adapter", "evidence_source": "runtime_native"}
    with db_session() as connection:
        connection.execute(
            """INSERT INTO logical_server_member_health
            (logical_server_id, member_id, provider_role, status, checked_at)
            VALUES ('logical-health', 'member-1', 'vpn_dataplane', 'healthy', ?)""",
            (checked,),
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-health", member_id="member-1",
            status="failed", latency_ms=None, error_code="PROBE_TIMEOUT",
            error_message="Probe timed out.", evidence=evidence, checked_at=checked,
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-health", member_id="member-1",
            status="failed", latency_ms=None, error_code="PROBE_TIMEOUT",
            error_message="Probe timed out.", evidence=evidence,
            checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
        logical_topology._persist_member_health(
            connection, logical_server_id="logical-health", member_id="member-1",
            status="healthy", latency_ms=41, error_code=None,
            error_message=None, evidence=evidence,
            checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
        rows = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type = 'logical_member_health_transition' ORDER BY created_at, rowid"
        ).fetchall()

    assert len(rows) == 2
    failed, recovered = [json.loads(row["details_json"]) for row in rows]
    assert failed["old_status"] == "healthy" and failed["new_status"] == "failed"
    assert failed["logical_server_id"] == "logical-health" and failed["member_id"] == "member-1"
    assert failed["adapter_id"] == "test-adapter" and failed["evidence_source"] == "runtime_native"
    assert recovered["old_status"] == "failed" and recovered["new_status"] == "healthy"
    assert recovered["event_code"] == "HEALTH_MEMBER_RECOVERED"


def test_group_probe_timeout_to_success_emits_recovery_transition(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-group-health", "Group Health", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    checked = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as connection:
        connection.execute(
            """INSERT INTO logical_server_group_probe_outcome
            (logical_server_id, provider_role, outcome, checked_at)
            VALUES ('logical-group-health', 'vpn_dataplane', 'timeout', ?)""",
            (checked,),
        )
        logical_topology._persist_group_probe_outcome(
            connection, "logical-group-health",
            {"ok": True, "checked_at": checked, "probe_outcome": "success"},
            {"adapter_id": "test-adapter"},
        )
        rows = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type = 'logical_group_probe_transition'"
        ).fetchall()
    assert len(rows) == 1
    details = json.loads(rows[0]["details_json"])
    assert details["old_outcome"] == "timeout"
    assert details["new_outcome"] == "success"
    assert details["adapter_id"] == "test-adapter"


def test_runtime_projection_replaces_stale_persisted_active_member(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "UPDATE logical_server_topology SET active_member_id = 'member-a' WHERE logical_server_id = 'logical-a'"
        )
        connection.execute(
            """
            INSERT INTO logical_server_member_health (
                logical_server_id, member_id, provider_role, status, latency_ms
            ) VALUES ('logical-a', 'member-a', ?, 'healthy', 81)
            """,
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        )
    adapter = _FakeDelayAdapter()
    adapter.now = "Profile :: member-b"
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    topology = logical_topology.get_runtime_logical_topology("logical-a")

    assert topology["logical_server_id"] == "logical-a"
    assert topology["active_member_id"] == "member-b"
    assert topology["active_member_source"] == "runtime_state"
    assert topology["effective_latency_ms"] is None
    assert next(item for item in topology["members"] if item["member_id"] == "member-b")["is_effective_active"] is True
    assert next(item for item in topology["members"] if item["member_id"] == "member-a")["is_effective_active"] is False


def test_member_probe_does_not_change_effective_member(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "UPDATE logical_server_topology SET active_member_id = 'member-a' WHERE logical_server_id = 'logical-a'"
        )
    adapter = _FakeDelayAdapter()
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    result = logical_topology.check_member_delay("logical-a", "member-b")

    assert result["ok"] is True
    assert logical_topology.get_logical_topology("logical-a")["active_member_id"] == "member-a"


def test_logical_ping_uses_effective_member_latency_not_group_or_minimum(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    adapter = _FakeDelayAdapter()
    adapter.now = "Profile :: member-b"
    adapter.delays["Profile :: member-a"] = SimpleNamespace(ok=True, delay_ms=10, error_code=None, error_message=None, details={}, to_dict=lambda: {"ok": True, "delay_ms": 10})
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    result = server_ping.check_server_delay("logical-a", update_state=True, checked_by="selector")

    assert result["ok"] is True
    assert result["last_ping_ms"] == 140
    assert result["active_member_id"] == "member-b"
    topology = logical_topology.get_logical_topology("logical-a")
    member_b = next(item for item in topology["members"] if item["member_id"] == "member-b")
    assert member_b["status"] == "healthy"
    assert member_b["latency_ms"] == 140


@pytest.fixture
def local_observation(monkeypatch, tmp_path: Path):
    from fwrouter_api.services import live_probe_cache, runtime_adapters
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("local-observation", "Profile", [("member-a", 1001), ("member-b", 1002), ("member-c", 1003)])
    server_id = server["server_id"]
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        revision = read_selection_revision(connection)

    observed_at, checked_at = "2099-01-01 00:00:00", "2099-01-01 00:00:01"
    now = [observed_at]
    member_checked_at = [checked_at]
    calls: list[str] = []
    before_member_probe = []
    fake = _FakeDelayAdapter()

    def check_delay(target, **_kwargs):
        calls.append(target)
        if target != "Profile":
            now[0] = member_checked_at[0]
            for callback in before_member_probe:
                callback()
        return fake.delays[target]

    monkeypatch.setattr(fake, "check_delay", check_delay)
    monkeypatch.setattr(logical_topology, "_utc_timestamp", lambda: now[0])
    monkeypatch.setattr(server_ping, "_utc_timestamp", lambda: "2099-01-01T00:00:02+00:00")
    monkeypatch.setattr(server_ping, "monotonic", lambda: 10.0)
    monkeypatch.setattr(live_probe_cache, "monotonic", lambda: 10.0)
    monkeypatch.setattr(server_ping, "_AUTOMATIC_PROBE_FAILURES", {})
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="local-observation",
            capabilities=frozenset(),
            priority=100,
            replacement_targets=frozenset({"local-observation"}),
            resolver=lambda: {"lifecycle_mode": "external", "ready": True},
            operations_factory=lambda _adapter: fake,
        )
    )
    assert logical_topology.observe_active_member(server_id)["member_id"] == "member-a"
    fake.now = "Profile :: member-b"
    return SimpleNamespace(
        server_id=server_id, revision=revision, runtime=fake, calls=calls, before_member_probe=before_member_probe,
        observed_at=observed_at, checked_at=checked_at, member_checked_at=member_checked_at,
    )


def _ping_observation_rows() -> dict:
    with db_session() as connection:
        return {
            "topology": [dict(row) for row in connection.execute("SELECT * FROM logical_server_topology ORDER BY logical_server_id")],
            "health": [dict(row) for row in connection.execute("SELECT * FROM logical_server_member_health ORDER BY logical_server_id, member_id")],
            "events": [dict(row) for row in connection.execute(
                "SELECT event_type, details_json FROM operational_logs "
                "WHERE event_type IN ('logical_effective_member_changed', 'logical_member_health_transition') ORDER BY rowid"
            )],
            "ping": [dict(row) for row in connection.execute("SELECT * FROM server_ping_state ORDER BY server_id")],
        }


def _automatic_local_ping(fixture, lane, *, update_state):
    kwargs = {
        "update_state": update_state, "source": "selector", "checked_by": "selector:local-observation",
        "expected_selection_revision": fixture.revision,
    }
    if lane == "batch":
        return server_ping.check_server_delays([fixture.server_id], **kwargs)[0]
    return server_ping.check_server_delay(fixture.server_id, **kwargs)


@pytest.mark.parametrize("lane", ["single", "batch"])
def test_local_logical_ping_defers_observation_until_writable_cache_hit(local_observation, lane) -> None:
    fixture = local_observation
    before = _ping_observation_rows()
    readonly = _automatic_local_ping(fixture, lane, update_state=False)
    assert readonly["ok"] is True and readonly["updated_state"] is False
    assert readonly["probe_backend"] == "local_fallback"
    assert readonly["active_member_id"] == "member-b" and readonly["last_ping_ms"] == 140
    assert "pending_observation" not in readonly
    assert _ping_observation_rows() == before

    written = _automatic_local_ping(fixture, lane, update_state=True)
    assert written["ok"] is True and written["updated_state"] is True and written["probe_cache_reused"] is True
    assert "pending_observation" not in written
    after = _ping_observation_rows()
    assert after["topology"][0]["active_member_id"] == "member-b"
    [health] = after["health"]
    assert (health["member_id"], health["status"], health["latency_ms"], health["checked_at"]) == (
        "member-b", "healthy", 140, fixture.checked_at,
    )
    assert json.loads(health["evidence_json"]) == {
        "provider_role": RUNTIME_ROLE_VPN_DATAPLANE,
        "adapter_id": "local-observation",
        "evidence_source": "local_fallback",
        "probe_reason": "selector:local-observation",
        "probe_lane": "selector",
        "runtime_name": "Profile :: member-b",
        "logical_runtime_name": "Profile",
        "group_delay": {"ok": True, "delay_ms": 200},
    }
    effective, health_event = after["events"][len(before["events"]):]
    assert effective["event_type"] == "logical_effective_member_changed"
    assert health_event["event_type"] == "logical_member_health_transition"
    details = json.loads(effective["details_json"])
    assert (details["old_member_id"], details["new_member_id"], details["evidence_source"], details["checked_at"]) == (
        "member-a", "member-b", "runtime_state", fixture.observed_at,
    )

    repeated = _automatic_local_ping(fixture, lane, update_state=True)
    assert repeated["ok"] is True and repeated["probe_cache_reused"] is True
    assert _ping_observation_rows() == after
    assert fixture.calls == ["Profile", "Profile :: member-b"]


@pytest.mark.parametrize("lane", ["single", "batch"])
def test_local_logical_ping_rejects_stale_revision_before_observation(local_observation, lane) -> None:
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    fixture = local_observation
    before = _ping_observation_rows()

    def advance():
        with db_session() as connection:
            assert advance_selection_revision(connection, expected_revision=fixture.revision) == fixture.revision + 1

    fixture.before_member_probe.append(advance)
    refused = _automatic_local_ping(fixture, lane, update_state=True)
    assert refused["stale_observation"] is True and refused["updated_state"] is False
    assert refused["ok"] is False and refused["status"] == "unknown"
    assert "pending_observation" not in refused
    assert fixture.calls == ["Profile", "Profile :: member-b"]
    assert _ping_observation_rows() == before


@pytest.mark.parametrize("case", ["changed", "projected-same"])
def test_failed_local_logical_ping_preserves_effective_observation(local_observation, case) -> None:
    fixture = local_observation
    failed_target = "Profile :: member-b"
    if case == "projected-same":
        failed_target = fixture.runtime.now = "Profile :: member-a"
        fixture.member_checked_at[0] = fixture.observed_at
        assert logical_topology.check_member_delay(fixture.server_id, "member-a")["ok"] is True
        fixture.member_checked_at[0] = fixture.checked_at
        with db_session() as connection:
            connection.execute(
                "UPDATE logical_server_topology SET active_member_id = NULL WHERE logical_server_id = ?",
                (fixture.server_id,),
            )
        assert logical_topology.get_logical_topology(fixture.server_id)["active_member_id"] == "member-a"
    fixture.runtime.delays[failed_target] = SimpleNamespace(
        ok=False, delay_ms=None, error_code="TEST_DELAY_FAILED", error_message="Synthetic delay failure.",
    )
    before = _ping_observation_rows()
    result = _automatic_local_ping(fixture, "single", update_state=True)
    assert result["ok"] is False and result["status"] == "failed" and result["updated_state"] is True
    assert result["error_code"] == "TEST_DELAY_FAILED"
    after = _ping_observation_rows()
    [member] = after["health"]
    assert member["status"] == "failed" and member["error_code"] == "TEST_DELAY_FAILED"
    events = after["events"][len(before["events"]):]
    if case == "changed":
        assert after["topology"][0]["active_member_id"] == "member-b"
        assert [event["event_type"] for event in events] == [
            "logical_effective_member_changed", "logical_member_health_transition",
        ]
    else:
        assert after["topology"][0]["active_member_id"] is None
        assert [event["event_type"] for event in events] == ["logical_member_health_transition"]


@pytest.mark.parametrize(
    "case", ["other-effective", "already-observed", "same-second-conflict", "newer-health", "returned-to-baseline"]
)
def test_cached_local_logical_ping_revalidates_current_observation(local_observation, case) -> None:
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    fixture = local_observation
    assert _automatic_local_ping(fixture, "single", update_state=False)["active_member_id"] == "member-b"

    if case == "other-effective":
        fixture.runtime.now = "Profile :: member-c"
    elif case == "returned-to-baseline":
        admitted = _automatic_local_ping(fixture, "single", update_state=True)
        assert admitted["ok"] is True and admitted["updated_state"] is True and admitted["probe_cache_reused"] is True
        assert _ping_observation_rows()["topology"][0]["active_member_id"] == "member-b"
        fixture.runtime.now = "Profile :: member-a"
    expected_member = {"other-effective": "member-c", "returned-to-baseline": "member-a"}.get(case, "member-b")
    assert logical_topology.observe_active_member(fixture.server_id)["member_id"] == expected_member
    if case in {"same-second-conflict", "newer-health"}:
        if case == "same-second-conflict":
            fixture.runtime.delays["Profile :: member-b"].delay_ms = 115
        else:
            fixture.member_checked_at[0] = "2099-01-01 00:00:02"
        assert logical_topology.check_member_delay(fixture.server_id, "member-b")["ok"] is True
    expected_calls = fixture.calls.copy()
    before = _ping_observation_rows()
    with db_session() as connection:
        assert read_selection_revision(connection) == fixture.revision

    result = _automatic_local_ping(fixture, "single", update_state=True)
    assert result["probe_cache_reused"] is True and fixture.calls == expected_calls
    after = _ping_observation_rows()
    if case == "already-observed":
        assert result["ok"] is True and result["updated_state"] is True
        assert after["health"][0]["status"] == "healthy"
        assert [event["event_type"] for event in after["events"][len(before["events"]):]] == ["logical_member_health_transition"]
    else:
        assert result["ok"] is False and result["stale_observation"] is True and result["updated_state"] is False
        assert after == before


def test_deferred_local_observation_requires_consistent_runtime_owner(local_observation) -> None:
    fixture = local_observation
    before = _ping_observation_rows()
    result = logical_topology.check_logical_server_delay(
        fixture.server_id, persist_observation=False, expected_selection_revision=fixture.revision,
        probe_reason="source-probe", probe_lane="selector",
    )
    pending = result["pending_observation"]
    assert result["ok"] is True and pending["kind"] == "member_health"
    assert pending["evidence"]["adapter_id"] == pending["effective_observation"]["runtime_adapter_id"] == "local-observation"
    assert _ping_observation_rows() == before

    def persist(observation, *, adapter_id):
        return logical_topology.persist_logical_server_probe_result(
            fixture.server_id, observation, adapter_id=adapter_id, probe_reason="writer-probe",
            probe_lane="background", expected_selection_revision=fixture.revision,
        )

    other_owner = "other-synthetic-runtime"
    stale = {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
    assert persist(pending, adapter_id=other_owner) == stale
    assert _ping_observation_rows() == before
    for field, key in (("evidence", "adapter_id"), ("effective_observation", "runtime_adapter_id")):
        mismatched = {**pending, field: {**pending[field], key: other_owner}}
        assert persist(mismatched, adapter_id="local-observation") == stale
        assert _ping_observation_rows() == before

    assert persist(pending, adapter_id="local-observation") == {"ok": True, "member_id": "member-b"}
    after = _ping_observation_rows()
    assert after["topology"][0]["active_member_id"] == "member-b"
    [health] = after["health"]
    evidence = json.loads(health["evidence_json"])
    assert (evidence["adapter_id"], evidence["probe_reason"], evidence["probe_lane"]) == (
        "local-observation", "source-probe", "selector",
    )
    assert [event["event_type"] for event in after["events"][len(before["events"]):]] == [
        "logical_effective_member_changed", "logical_member_health_transition",
    ]


@pytest.mark.parametrize("explicit_revision", [False, True], ids=["immediate", "explicit-revision"])
def test_manual_local_logical_ping_does_not_expose_pending_observation(local_observation, explicit_revision) -> None:
    fixture = local_observation
    before = _ping_observation_rows()
    result = server_ping.check_server_delay(
        fixture.server_id, update_state=True, checked_by="manual",
        expected_selection_revision=fixture.revision if explicit_revision else None,
    )
    assert result["ok"] is True and result["updated_state"] is True
    assert result["pending_observation"] is None
    after = _ping_observation_rows()
    [ping] = after["ping"]
    assert "pending_observation" not in json.loads(ping["metadata_json"])["details"]
    if explicit_revision:
        assert {k: after[k] for k in ("topology", "health", "events")} == {
            k: before[k] for k in ("topology", "health", "events")
        }
    else:
        assert after["topology"][0]["active_member_id"] == "member-b"
        assert after["health"][0]["status"] == "healthy"


def test_server_ping_keeps_direct_runtime_for_custom_server_without_topology(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, raw_json, inventory_state) VALUES ('custom-a', 'Custom A', 'custom', '{}', 'active')"
        )
    calls: list[str] = []

    class _Adapter:
        def check_delay(self, server_id: str, **kwargs):
            calls.append(server_id)
            return SimpleNamespace(ok=True, delay_ms=55, error_code=None, error_message=None, details={})

    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _Adapter())

    result = server_ping.check_server_delay("custom-a")

    assert result["ok"] is True
    assert result["last_ping_ms"] == 55
    assert calls == ["Custom A"]


def test_member_probe_honors_budget_and_persists_cursor(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002), ("member-c", 1003)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(logical_topology, "observe_effective_members", lambda: {"observed": 1, "mapped": 1, "results": []})
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: ({"adapter_id": "local"}, object(), set()))
    monkeypatch.setattr(logical_topology, "check_member_delay", lambda logical_server_id, member_id, **kwargs: called.append((logical_server_id, member_id)) or {"ok": True})
    first = logical_topology.probe_members(budget=2)
    second = logical_topology.probe_members(budget=2)
    assert first["probed"] == 2
    assert second["probed"] == 2
    assert len(called) == 4
    assert called[0:2] != called[2:4]


def test_member_probe_prioritizes_effective_member_and_advances_no_evidence(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server(
        "logical-a",
        "Profile",
        [("member-a", 1001), ("member-b", 1002), ("member-c", 1003), ("member-d", 1004)],
    )
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "UPDATE logical_server_topology SET active_member_id = 'member-c' WHERE logical_server_id = 'logical-a'"
        )
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(logical_topology, "observe_effective_members", lambda: {"observed": 1, "mapped": 1, "results": []})
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: ({"adapter_id": "local"}, object(), set()))
    monkeypatch.setattr(
        logical_topology,
        "check_member_delay",
        lambda logical_server_id, member_id, **kwargs: called.append((logical_server_id, member_id)) or {"ok": True},
    )

    first = logical_topology.probe_members(budget=2)
    second = logical_topology.probe_members(budget=2)

    assert first["probed"] == 2
    assert called[0] == ("logical-a", "member-c")
    assert len(set(called)) >= 3
    assert first["runtime_observations"]["mapped"] == 1
    assert second["probed"] == 2


def test_fresh_healthy_member_is_not_reprobed_before_ttl(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            """
            INSERT INTO logical_server_member_health (
                logical_server_id, member_id, provider_role, status, checked_at
            ) VALUES ('logical-a', 'member-a', ?, 'healthy', CURRENT_TIMESTAMP)
            """,
            (logical_topology.PROVIDER_ROLE_VPN_DATAPLANE,),
        )
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(logical_topology, "observe_effective_members", lambda: {"observed": 1, "mapped": 1, "results": []})
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: ({"adapter_id": "local"}, object(), set()))
    monkeypatch.setattr(
        logical_topology,
        "check_member_delay",
        lambda logical_server_id, member_id, **kwargs: called.append((logical_server_id, member_id)) or {"ok": True},
    )

    logical_topology.probe_members(budget=2)

    assert called == [("logical-a", "member-b")]


def test_failed_member_is_reprobed_after_backoff(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.executemany(
            """
            INSERT INTO logical_server_member_health (
                logical_server_id, member_id, provider_role, status, checked_at
            ) VALUES ('logical-a', ?, ?, ?, ?)
            """,
            [
                ("member-a", logical_topology.PROVIDER_ROLE_VPN_DATAPLANE, "failed", "2000-01-01 00:00:00"),
                ("member-b", logical_topology.PROVIDER_ROLE_VPN_DATAPLANE, "healthy", "2999-01-01 00:00:00"),
            ],
        )
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(logical_topology, "observe_effective_members", lambda: {"observed": 1, "mapped": 1, "results": []})
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: ({"adapter_id": "local"}, object(), set()))
    monkeypatch.setattr(
        logical_topology,
        "check_member_delay",
        lambda logical_server_id, member_id, **kwargs: called.append((logical_server_id, member_id)) or {"ok": True},
    )

    logical_topology.probe_members(budget=2)

    assert called == [("logical-a", "member-a")]


def test_logical_ping_resolves_the_logical_runtime_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    target = server_ping.resolve_server_runtime_target("logical-a")
    assert target["runtime_target"] == "Profile"


def test_native_health_runtime_owns_background_probe_without_local_probe(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("single-a", "Single", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    runtime = _NativeRuntime(
        {"Single": _snapshot("Single", "Single", [("Single", "unknown", None, None)])},
        {"Single": _snapshot("Single", "Single", [("Single", "healthy", 71, "2999-01-01T00:00:00+00:00")])},
    )
    _register_native_runtime(monkeypatch, runtime)

    result = logical_topology.probe_members(budget=1)

    assert result["probe_backend"] == "runtime_native"
    assert runtime.member_probes == [("Single", "Single")]
    assert runtime.local_probes == []
    topology = logical_topology.get_logical_topology("single-a")
    assert topology["members"][0]["status"] == "healthy"
    with db_session() as connection:
        evidence = json.loads(
            connection.execute(
                "SELECT evidence_json FROM logical_server_member_health WHERE logical_server_id = 'single-a'"
            ).fetchone()["evidence_json"]
        )
    assert evidence["adapter_id"] == "native-runtime"
    assert evidence["evidence_source"] == "runtime_native"
    assert evidence["probe_lane"] == "background"


def test_native_background_probe_coalesces_selected_logical_groups(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_a = _server("single-a", "Single A", [])
    server_b = _server("single-b", "Single B", [])
    _seed_servers(server_a, server_b)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server_a, server_b])
    runtime = _NativeRuntime(
        {
            "Single A": _snapshot("Single A", "Single A", [("Single A", "unknown", None, None)]),
            "Single B": _snapshot("Single B", "Single B", [("Single B", "unknown", None, None)]),
        },
        {
            "Single A": _snapshot("Single A", "Single A", [("Single A", "healthy", 61, "2999-01-01T00:00:00+00:00")]),
            "Single B": _snapshot("Single B", "Single B", [("Single B", "healthy", 72, "2999-01-01T00:00:01+00:00")]),
        },
    )
    _register_native_runtime(monkeypatch, runtime, bulk=True)

    result = logical_topology.probe_members(budget=2)

    assert result["probe_backend"] == "runtime_native"
    assert runtime.bulk_probes == [["Single A", "Single B"]]
    assert runtime.group_probes == []
    assert runtime.member_probes == []
    assert runtime.local_probes == []


@pytest.fixture
def native_auto_bulk(monkeypatch, tmp_path):
    from fwrouter_api.services import live_probe_cache
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    monkeypatch.setattr(server_ping, "monotonic", lambda: 10.0)
    monkeypatch.setattr(live_probe_cache, "monotonic", lambda: 10.0)
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(server_ping, "_AUTOMATIC_PROBE_FAILURES", {})
    ids = ("native-bulk-a", "native-bulk-b")
    servers = [
        _server(ids[0], "Native A", [("a-first", 1010), ("a-effective", 1011), ("a-other", 1012)]),
        _server(ids[1], "Native B", []),
    ]
    _seed_servers(*servers)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, servers)
        connection.execute("UPDATE logical_server_topology SET active_member_id = 'a-first' WHERE logical_server_id = ?", (ids[0],))
        revision = read_selection_revision(connection)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    member_at = (now - timedelta(seconds=5)).isoformat()
    group_at = (now - timedelta(seconds=2)).isoformat()
    snapshots = {
        "Native A": _snapshot("Native A", "Native A :: a-effective", [
            ("Native A :: a-first", "failed", None, member_at),
            ("Native A :: a-effective", "healthy", 81, member_at),
        ]),
        "Native B": _snapshot("Native B", "Native B", [("Native B", "healthy", 34, member_at)]),
    }
    for snapshot in snapshots.values():
        snapshot.update(observed_at=group_at, private_payload="not-a-ping-metadata-field")
    runtime = _NativeRuntime(snapshots)
    incarnation_reads = []

    def incarnation():
        incarnation_reads.append(True)
        return "native-bulk-incarnation"

    runtime.runtime_incarnation = incarnation
    runtime_source = {"kind": "test", "connection_id": "native-bulk-owner"}
    _register_native_runtime(monkeypatch, runtime, bulk=True, source=runtime_source)
    return SimpleNamespace(
        ids=ids, snapshots=snapshots, runtime=runtime, runtime_source=runtime_source, incarnation_reads=incarnation_reads,
        revision=revision, member_at=member_at[:19].replace("T", " "), group_at=group_at[:19].replace("T", " "),
    )


def _native_bulk_rows() -> dict:
    rows = _ping_observation_rows()
    with db_session() as connection:
        rows["groups"] = [dict(row) for row in connection.execute(
            "SELECT * FROM logical_server_group_probe_outcome ORDER BY logical_server_id",
        )]
        rows["events"] = [dict(row) for row in connection.execute(
            """SELECT event_type, details_json FROM operational_logs
               WHERE event_type IN ('logical_group_probe_transition', 'logical_member_health_transition',
                                    'logical_effective_member_changed') ORDER BY rowid""",
        )]
    return rows


def _native_auto_ping(fixture, ids, *, update_state, source="selector", checked_by="selector:native-bulk"):
    kwargs = {
        "update_state": update_state, "source": source, "checked_by": checked_by,
        "expected_selection_revision": fixture.revision,
    }
    if isinstance(ids, str):
        return server_ping.check_server_delay(ids, **kwargs)
    return server_ping.check_server_delays(list(ids), **kwargs)


def _assert_no_native_probe_payload(result, rows):
    for value in (json.dumps(result), json.dumps(rows["ping"])):
        assert "pending_observation" not in value and "probe_details" not in value
        assert all(field not in value for field in ("private_payload", "native_auto_bulk", "native_auto_direct"))


def test_native_single_member_uses_bound_operations_for_state_and_probe(monkeypatch, native_auto_bulk) -> None:
    f = native_auto_bulk
    monkeypatch.setattr(f.runtime, "probe_logical_group", None)
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: pytest.fail("must not resolve a second runtime"))
    before = _native_bulk_rows()

    result = server_ping.check_server_delay(
        f.ids[0], source="selector", checked_by="selector:member", update_state=False,
        expected_selection_revision=f.revision, force_refresh=True,
    )

    assert result["ok"] is True and (result["active_member_id"], result["last_ping_ms"]) == ("a-effective", 81)
    assert f.runtime.group_states == ["Native A"]
    assert f.runtime.member_probes == [("Native A", "Native A :: a-effective")]
    assert not f.runtime.group_probes and not f.runtime.local_probes
    assert _native_bulk_rows() == before


def test_native_auto_bulk_publishes_only_bound_observations(monkeypatch, native_auto_bulk) -> None:
    f = native_auto_bulk
    f.snapshots["Native B"].update(
        ok=False, effective_member_runtime_identity=None, members=[],
        error_code="RUNTIME_LOGICAL_GROUP_PROBE_TIMEOUT", error_message="Synthetic timeout",
    )
    probe_groups = f.runtime.probe_logical_groups
    monkeypatch.setattr(f.runtime, "probe_logical_groups", lambda targets, **kwargs: list(reversed(probe_groups(targets, **kwargs))))
    load_owners = logical_topology._native_bulk_owners
    owner_lookups = []

    def count_lookups(connection, ids):
        assert connection.in_transaction
        owner_lookups.append(tuple(ids))
        return load_owners(connection, ids)

    monkeypatch.setattr(logical_topology, "_native_bulk_owners", count_lookups)
    before = _native_bulk_rows()

    read = _native_auto_ping(f, f.ids, update_state=False)
    assert [(item["server_id"], item["status"], item["updated_state"]) for item in read] == [
        (f.ids[0], "success", False), (f.ids[1], "failed", False),
    ]
    assert _native_bulk_rows() == before and not server_ping._AUTOMATIC_PROBE_FAILURES
    assert owner_lookups == [f.ids, f.ids] and len(f.incarnation_reads) == 2
    written = _native_auto_ping(f, f.ids, update_state=True)
    assert all(item["updated_state"] and item["probe_cache_reused"] for item in written)
    assert owner_lookups == [f.ids, f.ids, f.ids] and len(f.incarnation_reads) == 4
    assert [item["checked_at"] for item in written] == [f.member_at, f.group_at]
    assert (written[0]["active_member_id"], written[0]["last_ping_ms"]) == ("a-effective", 81)
    assert written[1]["error_code"] == "RUNTIME_LOGICAL_GROUP_PROBE_TIMEOUT"
    assert written[1]["error_message"] == "Synthetic timeout" and not written[1].get("stale_observation")

    after = _native_bulk_rows()
    assert [row["active_member_id"] for row in after["topology"]] == ["a-effective", None]
    assert [(row["logical_server_id"], row["member_id"], row["checked_at"]) for row in after["health"]] == [
        (f.ids[0], "a-effective", f.member_at), (f.ids[0], "a-first", f.member_at),
    ]
    assert [(row["outcome"], row["checked_at"]) for row in after["groups"]] == [
        ("success", f.group_at), ("timeout", f.group_at),
    ]
    assert [(row["status"], row["checked_at"], row["last_ping_ms"]) for row in after["ping"]] == [
        ("success", f.member_at, 81), ("failed", f.group_at, None),
    ]
    assert [row["event_type"] for row in after["events"]].count("logical_group_probe_transition") == 1
    assert [row["event_type"] for row in after["events"]].count("logical_effective_member_changed") == 1
    _assert_no_native_probe_payload(written, after)

    repeat = _native_auto_ping(f, f.ids[:1], update_state=True)[0]
    assert repeat["ok"] is True and repeat["probe_cache_reused"] is True and repeat["updated_state"] is False
    assert _native_bulk_rows() == after
    assert f.runtime.bulk_probes == [["Native A", "Native B"]] and f.runtime.local_probes == []

    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    f.snapshots["Native A"]["observed_at"] = (
        datetime.fromisoformat(f.group_at).replace(tzinfo=timezone.utc) + timedelta(seconds=1)
    ).isoformat()
    clear_live_probe_cache()
    refreshed = _native_auto_ping(f, f.ids[:1], update_state=True)[0]
    assert refreshed["ok"] is True and not refreshed.get("stale_observation")
    later = _native_bulk_rows()
    assert later["health"] == after["health"] and later["events"] == after["events"]
    failed_member = next(row for row in later["health"] if row["member_id"] == "a-first")
    assert failed_member["consecutive_failures"] == 1
    assert later["groups"][0]["checked_at"] > after["groups"][0]["checked_at"]


@pytest.mark.parametrize("case", [
    "missing", "wrong-target", "duplicate-target", "unowned-member", "invalid-time",
    "alias-outside-batch", "direct-alias-outside-batch", "late-direct-alias",
    "member-drift", "effective-drift", "runtime-owner-drift", "older", "batch-exception",
    "future-group", "future-effective", "future-other", "group-error-shape", "member-error-shape",
    "invalid-status", "bool-latency", "http-error-with-timeout-in-url",
    "incarnation-pre-empty", "incarnation-pre-throw", "incarnation-post-empty", "incarnation-post-throw",
])
def test_native_auto_bulk_ignores_unbound_or_stale_result(monkeypatch, native_auto_bulk, case) -> None:
    f = native_auto_bulk
    a, b = f.ids
    before = _native_bulk_rows()
    probe_groups = f.runtime.probe_logical_groups
    incarnation_case = case.startswith("incarnation-")
    if incarnation_case:
        failed_read = 1 if case.startswith("incarnation-pre-") else 2
        read_incarnation = f.runtime.runtime_incarnation

        def read_unstable_incarnation():
            current = read_incarnation()
            if len(f.incarnation_reads) != failed_read:
                return current
            if case.endswith("-throw"):
                raise RuntimeError("Synthetic incarnation read failure")
            return ""

        monkeypatch.setattr(f.runtime, "runtime_incarnation", read_unstable_incarnation)
    if case in {"alias-outside-batch", "direct-alias-outside-batch"}:
        other = _server("alias-owner-not-in-batch", "Native A", [])
        _seed_servers(other)
        if case == "alias-outside-batch":
            with db_session() as connection:
                logical_topology.sync_logical_topology(connection, [other])

    def probe(targets, **kwargs):
        snapshots = probe_groups(targets, **kwargs)
        if case == "batch-exception":
            raise RuntimeError("batch diagnostics are not individual observations")
        if case == "late-direct-alias":
            _seed_servers(_server("late-direct-owner", "Native A", []))
        if case in {"member-drift", "effective-drift", "older"}:
            with db_session() as connection:
                if case == "member-drift":
                    connection.execute(
                        "UPDATE logical_server_members SET transport_fingerprint = 'different' "
                        "WHERE logical_server_id = ? AND member_id = 'a-effective'", (a,),
                    )
                elif case == "effective-drift":
                    connection.execute(
                        "UPDATE logical_server_topology SET active_member_id = 'a-other' WHERE logical_server_id = ?", (a,),
                    )
                else:
                    connection.execute(
                        """INSERT INTO logical_server_group_probe_outcome
                           (logical_server_id, provider_role, outcome, checked_at)
                           VALUES (?, ?, 'success', datetime(?, '+1 second'))""",
                        (a, logical_topology.PROVIDER_ROLE_VPN_DATAPLANE, f.group_at),
                    )
        if case == "runtime-owner-drift":
            f.runtime_source["connection_id"] = "another-owner"
        if case == "missing":
            return snapshots[1:]
        if case == "duplicate-target":
            return [snapshots[0], *snapshots]
        if case == "wrong-target":
            snapshots[0]["logical_runtime_target"] = "Not a requested target"
        if case == "unowned-member":
            snapshots[0]["members"][0]["runtime_identity"] = "Not an owned member"
        if case == "invalid-time":
            snapshots[0]["observed_at"] = "not-a-timestamp"
        if case.startswith("future-"):
            future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            if case == "future-group":
                snapshots[0]["observed_at"] = future
            else:
                snapshots[0]["members"][int(case == "future-effective")]["checked_at"] = future
        if case == "group-error-shape":
            snapshots[0]["error_code"] = {"unrecognized": True}
        if case == "member-error-shape":
            snapshots[0]["members"][0]["error_message"] = ["not text"]
        if case == "invalid-status":
            snapshots[0]["members"][0]["status"] = "invented"
        if case == "bool-latency":
            snapshots[0]["members"][1]["latency_ms"] = False
        if case == "http-error-with-timeout-in-url":
            snapshots[0].update(
                ok=False, members=[], effective_member_runtime_identity=None,
                error_code="RUNTIME_LOGICAL_GROUP_PROBE_FAILED",
                error_message="HTTP 503 from http://synthetic.invalid/group/A/delay?timeout=5000",
            )
        return snapshots

    monkeypatch.setattr(f.runtime, "probe_logical_groups", probe)
    readonly = case == "effective-drift"
    results = _native_auto_ping(f, f.ids, update_state=not readonly)
    assert [result["server_id"] for result in results] == [a, b]
    assert results[0]["status"] == "unknown" and results[0]["checked_at"] is None
    assert results[0]["updated_state"] is False and results[0]["latency_ms"] is None
    assert not server_ping._AUTOMATIC_PROBE_FAILURES
    after = _native_bulk_rows()
    assert all(row["logical_server_id"] != a for row in after["health"])
    assert all(row["server_id"] != a for row in after["ping"])
    assert all(json.loads(row["details_json"]).get("logical_server_id") != a for row in after["events"])
    if case in {"runtime-owner-drift", "batch-exception"} or incarnation_case:
        assert results[1]["status"] == "unknown" and after == before
    else:
        assert results[1]["status"] == "success" and results[1]["updated_state"] is (not readonly)
        assert [row["server_id"] for row in after["ping"]] == ([] if readonly else [b])
        if case == "older":
            stored = next(row for row in after["groups"] if row["logical_server_id"] == a)
            assert stored["checked_at"] > f.group_at
        else:
            assert all(row["logical_server_id"] != a for row in after["groups"])
    if case in {"alias-outside-batch", "direct-alias-outside-batch"}:
        assert f.runtime.bulk_probes == [["Native B"]]
    if case == "late-direct-alias":
        assert f.runtime.bulk_probes == [["Native A", "Native B"]]
    if incarnation_case:
        assert all(item["checked_at"] is None and item["updated_state"] is False for item in results)
        assert len(f.incarnation_reads) == 2
        assert f.runtime.bulk_probes == ([] if failed_read == 1 else [["Native A", "Native B"]])
    _assert_no_native_probe_payload(results, after)


@pytest.mark.parametrize("direction", ["bulk-to-single", "single-to-bulk"])
def test_native_probe_cache_preserves_publication_origin(native_auto_bulk, direction) -> None:
    f = native_auto_bulk
    a, b = f.ids
    before = _native_bulk_rows()
    if direction == "bulk-to-single":
        first = _native_auto_ping(f, [a], update_state=False)[0]
        assert _native_bulk_rows() == before
        written = _native_auto_ping(f, a, update_state=True, source="watchdog", checked_by="watchdog:cache-hit")
        assert written["checked_at"] == first["checked_at"] == f.member_at
        assert f.runtime.bulk_probes == [["Native A"]] and f.runtime.group_probes == []
    else:
        first = _native_auto_ping(f, a, update_state=False)
        assert _native_bulk_rows() == before
        written, neighbor = _native_auto_ping(f, [a, b], update_state=True)
        assert written["checked_at"] == first["checked_at"] != f.member_at
        assert neighbor["ok"] is True and neighbor["updated_state"] is True and neighbor["checked_at"] == f.member_at
        assert f.runtime.group_probes == ["Native A"] and f.runtime.bulk_probes == [["Native B"]]
    assert written["ok"] is True and written["updated_state"] is True and written["probe_cache_reused"] is True
    after = _native_bulk_rows()
    health = next(row for row in after["health"] if row["logical_server_id"] == a and row["member_id"] == "a-effective")
    ping = next(row for row in after["ping"] if row["server_id"] == a)
    assert ping["checked_at"] == written["checked_at"]
    if direction == "bulk-to-single":
        evidence = json.loads(health["evidence_json"])
        assert (evidence["probe_reason"], evidence["probe_lane"], ping["checked_by"]) == (
            "selector:native-bulk", "selector", "selector:native-bulk",
        )
    _assert_no_native_probe_payload(written, after)


@pytest.mark.parametrize("case", ["stable", "appears-before-probe", "appears-after-probe"])
def test_native_auto_bulk_preserves_only_witnessed_direct_fallback(monkeypatch, native_auto_bulk, case) -> None:
    f = native_auto_bulk
    custom = _server("native-custom", "Stored Proxy Name", [])
    inactive = _server("native-inactive", "Inactive Proxy", [])
    _seed_servers(custom, inactive)
    with db_session() as connection:
        connection.execute("UPDATE servers SET server_name='Custom Display' WHERE server_id='native-custom'")
        connection.execute("UPDATE servers SET inventory_state='missing' WHERE server_id='native-inactive'")
        connection.execute(
            "INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port) VALUES (?, 'socks5', 'custom.invalid', 1080)",
            (custom["server_id"],),
        )

    def add_topology():
        with db_session() as connection:
            logical_topology.sync_logical_topology(connection, [custom])

    if case == "appears-before-probe":
        logical_ping = server_ping.check_logical_server_delay

        def publish_topology(server_id, **kwargs):
            assert server_id == custom["server_id"]
            add_topology()
            return logical_ping(server_id, **kwargs)

        monkeypatch.setattr(server_ping, "check_logical_server_delay", publish_topology)

    def direct_probe(target, **_kwargs):
        f.runtime.local_probes.append(target)
        if case == "appears-after-probe":
            add_topology()
        return SimpleNamespace(ok=True, delay_ms=0, details={}, error_code=None, error_message=None)

    monkeypatch.setattr(f.runtime, "check_delay", direct_probe)
    missing = "nonexistent-probe"
    results = _native_auto_ping(f, [custom["server_id"], f.ids[1], inactive["server_id"], missing], update_state=True)
    direct, neighbor, inactive_result, absent_result = results
    assert [row["server_id"] for row in results] == [custom["server_id"], f.ids[1], inactive["server_id"], missing]
    assert direct["runtime_target"] == "Custom Display"
    assert neighbor["ok"] is True and neighbor["updated_state"] is True and neighbor["last_ping_ms"] == 34
    assert inactive_result["status"] == absent_result["status"] == "unknown"
    assert f.runtime.bulk_probes == [["Native B"]] and f.runtime.group_probes == []
    assert f.runtime.local_probes == ([] if case == "appears-before-probe" else ["Custom Display"])
    rows = _native_bulk_rows()
    if case == "stable":
        assert direct["ok"] is True and direct["updated_state"] is True and direct["last_ping_ms"] == 0
        assert {row["server_id"] for row in rows["ping"]} == {custom["server_id"], f.ids[1]}
    else:
        assert direct["status"] == "unknown" and direct["updated_state"] is False
        assert {row["server_id"] for row in rows["ping"]} == {f.ids[1]}
    assert {row["logical_server_id"] for row in rows["groups"]} == {f.ids[1]}
    _assert_no_native_probe_payload(results, rows)


def test_native_auto_bulk_rechecks_cached_group_and_member_utc_window(monkeypatch, native_auto_bulk) -> None:
    f = native_auto_bulk
    before = _native_bulk_rows()
    member_at = datetime.fromisoformat(f.member_at).replace(tzinfo=timezone.utc)
    group_at = datetime.fromisoformat(f.group_at).replace(tzinfo=timezone.utc)
    ttl = timedelta(seconds=logical_topology.DEFAULT_STALE_TTL_SECONDS)
    member_expires_at = member_at + ttl
    assert member_at < group_at <= member_expires_at

    def assert_cached_observation_is_rejected(checked_now: datetime) -> None:
        primed = _native_auto_ping(f, f.ids, update_state=False)
        assert [(row["server_id"], row["ok"]) for row in primed] == [(server_id, True) for server_id in f.ids]
        bulk_probes = list(f.runtime.bulk_probes)

        class FixedUtc(datetime):
            @classmethod
            def now(cls, tz=None):
                return checked_now.astimezone(tz) if tz is not None else checked_now.replace(tzinfo=None)

        with monkeypatch.context() as clock:
            clock.setattr(logical_topology, "datetime", FixedUtc)
            refused = _native_auto_ping(f, f.ids, update_state=True)

        assert [row["server_id"] for row in refused] == list(f.ids)
        assert all(row["status"] == "unknown" and row["checked_at"] is None for row in refused)
        assert all(row["probe_cache_reused"] is True and row["updated_state"] is False for row in refused)
        assert f.runtime.bulk_probes == bulk_probes
        assert not (f.runtime.group_probes or f.runtime.member_probes or f.runtime.local_probes)
        assert _native_bulk_rows() == before and not server_ping._AUTOMATIC_PROBE_FAILURES

    assert_cached_observation_is_rejected(member_at - timedelta(minutes=1))
    assert f.runtime.bulk_probes == [["Native A", "Native B"]]

    # The lower TTL bound is strict: the member expires while the group is fresh.
    assert_cached_observation_is_rejected(member_expires_at)


def test_native_bulk_http_adapter_types_only_target_timeout_and_keeps_real_zero(monkeypatch, tmp_path) -> None:
    from fwrouter_api.adapters import mihomo

    seen = []

    class InertClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, *, headers, params):
            assert url.startswith("http://adapter.invalid/group/") and headers == {}
            target = url.rsplit("/", 2)[-2]
            seen.append(target)
            request = mihomo.httpx.Request("GET", url, params=params)
            if target == "timed":
                raise mihomo.httpx.ReadTimeout("typed transport timeout", request=request)
            if target == "pooled":
                raise mihomo.httpx.PoolTimeout("no target request", request=request)
            if target == "http-error":
                assert "timeout=" in str(request.url)
                return mihomo.httpx.Response(503, request=request)
            if target == "non-object":
                return mihomo.httpx.Response(200, request=request, json=[0])
            assert target == "healthy"
            return mihomo.httpx.Response(200, request=request, json={"healthy": 0})

    class InlineExecutor(InertClient):
        def map(self, function, sequence):
            return map(function, sequence)

    adapter = mihomo.MihomoHttpAdapter(base_url="http://adapter.invalid", config_path=tmp_path / "none")
    monkeypatch.setattr(mihomo.httpx, "Client", InertClient)
    monkeypatch.setattr(mihomo, "ThreadPoolExecutor", InlineExecutor)
    monkeypatch.setattr(adapter, "_headers", lambda: {})
    history_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

    def group_readback(targets):
        return [
            {**_snapshot(target, target, [
                (target, "healthy", 37, history_at) if target == "non-object" else (target, "unknown", None, None),
            ]), "error_code": None, "error_message": None}
            for target in targets
        ]

    monkeypatch.setattr(adapter, "get_logical_groups_state", group_readback)
    targets = ["timed", "http-error", "pooled", "non-object", "healthy"]
    replies = adapter.probe_logical_groups(targets, test_url="https://synthetic.invalid/", timeout_ms=2000)
    assert seen == targets and [item["logical_runtime_target"] for item in replies] == targets
    assert [item["error_code"] for item in replies] == [
        "RUNTIME_LOGICAL_GROUP_PROBE_TIMEOUT", "RUNTIME_LOGICAL_GROUP_PROBE_FAILED",
        "RUNTIME_LOGICAL_GROUP_PROBE_FAILED", "RUNTIME_LOGICAL_GROUP_PROBE_FAILED", None,
    ]
    assert all(item["ok"] is False and item["members"] == [] for item in replies[:4])
    assert replies[4]["ok"] is True and replies[4]["error_message"] is None
    assert replies[4]["members"][0]["status"] == "healthy" and replies[4]["members"][0]["latency_ms"] == 0


def test_runtime_without_native_capability_uses_local_probe(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("single-a", "Single", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    calls: list[str] = []

    class _LocalRuntime:
        def check_delay(self, target: str, **kwargs):
            calls.append(target)
            return SimpleNamespace(ok=True, delay_ms=63, error_code=None, error_message=None, details={})

    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _LocalRuntime())

    result = logical_topology.check_member_delay("single-a", "single-a")

    assert result["probe_backend"] == "local_fallback"
    assert calls == ["Single"]


def test_runtime_state_without_refresh_capability_uses_local_probe(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("single-a", "Single", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    calls: list[str] = []

    class _StateOnlyRuntime:
        def get_logical_group_state(self, target: str) -> dict:
            return _snapshot(target, target, [(target, "healthy", 41, "2999-01-01T00:00:00+00:00")])

        def check_delay(self, target: str, **kwargs):
            calls.append(target)
            return SimpleNamespace(ok=True, delay_ms=65, error_code=None, error_message=None, details={})

    from fwrouter_api.services import runtime_adapters

    runtime = _StateOnlyRuntime()
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="state-only-runtime",
            capabilities=frozenset({RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE}),
            priority=100,
            replacement_targets=frozenset({"state-only-runtime"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "state-only-runtime",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "test"},
            },
            operations_factory=lambda adapter: runtime,
        )
    )

    result = logical_topology.check_member_delay("single-a", "single-a")

    assert result["probe_backend"] == "local_fallback"
    assert calls == ["Single"]


def test_native_runtime_timestamp_remains_stale_after_import(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("single-a", "Single", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    runtime = _NativeRuntime(
        {"Single": _snapshot("Single", "Single", [("Single", "healthy", 54, "2000-01-01T00:00:00+00:00")])}
    )
    _register_native_runtime(monkeypatch, runtime)

    logical_topology.observe_effective_members()
    topology = logical_topology.get_logical_topology("single-a")

    assert topology["members"][0]["status"] == "stale"
    assert topology["members"][0]["checked_at"] == "2000-01-01 00:00:00"
    assert topology["health"]["status"] == "unknown"


def test_native_effective_member_controls_persisted_active_and_logical_latency(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    member_a = "Profile :: member-a"
    member_b = "Profile :: member-b"
    now = datetime.now(timezone.utc)
    runtime = _NativeRuntime(
        {
            "Profile": _snapshot(
                "Profile",
                member_b,
                [
                    (member_a, "healthy", 9, (now - timedelta(seconds=2)).isoformat()),
                    (member_b, "healthy", 143, (now - timedelta(seconds=1)).isoformat()),
                ],
            )
        }
    )
    runtime.probe_snapshots["Profile"]["observed_at"] = now.isoformat()
    _register_native_runtime(monkeypatch, runtime)

    measured = server_ping.check_server_delay("logical-a", update_state=True, checked_by="selector", source="selector")
    topology = logical_topology.get_runtime_logical_topology("logical-a")

    assert measured["probe_backend"] == "runtime_native"
    assert measured["active_member_id"] == "member-b"
    assert measured["last_ping_ms"] == 143
    assert topology["active_member_id"] == "member-b"
    assert topology["effective_latency_ms"] == 143
    assert runtime.group_probes == ["Profile"]
    assert runtime.member_probes == []
    assert runtime.local_probes == []


def test_readonly_native_probe_batch_verifies_active_member_without_persisting(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-batch-readonly", "Read only batch", [("member-a", 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    before = logical_topology.get_logical_topology("logical-batch-readonly")
    active_member = next(member for member in before["members"] if member["is_active"])
    snapshot = _snapshot(
        "Read only batch", active_member["runtime_name"],
        [(active_member["runtime_name"], "healthy", 23, "2026-09-20T00:00:00+00:00")],
    )
    runtime = _NativeRuntime({"Read only batch": snapshot})
    _register_native_runtime(monkeypatch, runtime, bulk=True)

    result = logical_topology.check_logical_server_delays(
        ["logical-batch-readonly"], persist_observation=False,
    )

    assert result is not None and len(result) == 1
    assert result[0]["ok"] is True
    assert result[0]["status"] == "success"
    assert result[0]["member_id"] == active_member["member_id"]
    assert result[0]["member_runtime_name"] == active_member["runtime_name"]
    assert result[0]["latency_ms"] == 23
    assert result[0]["pending_observation"]["kind"] == "runtime_snapshot"
    after = logical_topology.get_logical_topology("logical-batch-readonly")
    assert after["members"] == before["members"], "read-only batch probe persisted health state"

    # A healthy sample for an unowned runtime member is insufficient proof.
    runtime.probe_snapshots["Read only batch"] = _snapshot(
        "Read only batch", "unowned-runtime-member",
        [("unowned-runtime-member", "healthy", 19, "2026-09-20T00:00:01+00:00")],
    )
    rejected = logical_topology.check_logical_server_delays(
        ["logical-batch-readonly"], persist_observation=False,
    )
    assert rejected is not None and rejected[0]["ok"] is False
    assert rejected[0]["status"] == "failed"
    assert rejected[0]["member_id"] is None
    assert logical_topology.get_logical_topology("logical-batch-readonly")["members"] == before["members"]


@pytest.mark.parametrize(
    ("member_probe", "latency", "offset_us", "precision", "expected"), [
        (True, 0, 50_000, "microseconds", {0}),
        (False, 0, 0, "microseconds", set()),
        (True, True, 50_000, "microseconds", set()),
        (True, 17, -1_000_000, "microseconds", set()),
        (True, 17, -800_000, "microseconds", set()),
        (True, 17, 0, "seconds", set()),
        (True, 0, 100_000, "seconds", {0}),
        (True, 17, 1_100_000, "microseconds", set()),
    ], ids=["measured-zero", "passive-state", "non-integer-native-delay", "older-native-member",
            "older-same-second", "coarse-before-start", "coarse-after-start", "future-native-member"],
)
def test_provider_verification_records_only_the_active_native_member_measurement(
    monkeypatch, tmp_path: Path, member_probe, latency, offset_us, precision, expected,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    logical_id, target, member_id = "fixture-single", "Single fixture", "fixture-member"
    server = _server(logical_id, target, [(member_id, 1001)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    topology = logical_topology.get_logical_topology(logical_id)
    member = topology["members"][0]["runtime_name"]
    started = (datetime.now(timezone.utc) - timedelta(seconds=2)).replace(microsecond=900_000)
    wall_time = [started]
    sampled = (started + timedelta(microseconds=offset_us)).isoformat(timespec=precision)
    snapshot = _snapshot(target, member, [(member, "healthy", latency, sampled)])
    snapshot["checked_at"] = snapshot["observed_at"] = sampled
    runtime = _NativeRuntime({target: snapshot})
    native_probe = runtime.probe_logical_member

    class ProbeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall_time[0].astimezone(tz) if tz is not None else wall_time[0].replace(tzinfo=None)

    def complete_probe(*args, **kwargs):
        wall_time[0] = started + timedelta(seconds=1)
        return native_probe(*args, **kwargs)

    monkeypatch.setattr(logical_topology, "datetime", ProbeClock)
    monkeypatch.setattr(runtime, "probe_logical_member", complete_probe)
    capabilities = {RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE, RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE}
    if member_probe:
        capabilities.add(RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE)
    adapter = {"adapter_id": "native-runtime", "capabilities": capabilities}
    monkeypatch.setattr(logical_topology, "_utc_timestamp", lambda: started.strftime("%Y-%m-%d %H:%M:%S"))
    measured: set[int] = set()
    token = logical_topology._PROVIDER_VERIFICATION_DELAYS.set((logical_id, target, member, measured))
    try:
        result = logical_topology.check_logical_server_delay(
            logical_id, persist_observation=False, _bound_runtime=(adapter, runtime, ("native-runtime", "fixture", "incarnation")),
        )
    finally:
        logical_topology._PROVIDER_VERIFICATION_DELAYS.reset(token)
    assert result["ok"] is True and result["probe_backend"] == "runtime_native"
    assert runtime.member_probes == ([(target, member)] if member_probe else [])
    assert not runtime.group_probes and measured == expected


def test_provider_material_health_fences_aba_late_result_and_preserves_noop(monkeypatch, tmp_path: Path) -> None:
    from contextlib import contextmanager
    import sqlite3

    from fwrouter_api.services import provider_managed, subscription

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    url = "https://provider.example.invalid/inventory"
    ref = subscription._source_id(url)
    provider = {"provider_id": "stealthsurf", "source_ref": ref}
    logical_id, target = "provider-fixture", "Provider Fixture"
    member_id = provider_managed.provider_runtime_member_id(provider, "901", "hysteria2")
    runtime_name = f"{target} :: {member_id.removeprefix('sub:')[:12]}"
    unrelated = _server("unrelated-fixture", "Unrelated Fixture", [("unrelated-member", 991)])
    _seed_servers(unrelated)
    with db_session() as connection:
        connection.execute(
            "INSERT INTO provider_bindings(source_ref,provider_id,resource_id,logical_server_id,protocol,enabled,"
            "binding_revision,current_member_id,current_location_id,observed_protocol,applied_member_id,applied_protocol,"
            "applied_revision,updated_at) VALUES (?,'stealthsurf','11',?,'hysteria2',1,1,'901','6','hysteria2','901','hysteria2',1,1)",
            (ref, logical_id),
        )
        logical_topology.sync_logical_topology(connection, [unrelated])
        connection.execute(
            "INSERT INTO logical_server_member_health(logical_server_id,member_id,provider_role,status,latency_ms,checked_at) "
            "VALUES ('unrelated-fixture','unrelated-member','vpn_dataplane','healthy',91,CURRENT_TIMESTAMP)"
        )

    marker_key = subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY
    prepared = {"refresh": {"batch": {"items": [{"ok": True, "url": url}]}}}
    verdict = {"ok": True, "error_code": None}

    def verified_handoff(_prepared):
        provider_managed._PROVIDER_VERIFIED_SOURCES.get().add(ref)
        return verdict

    monkeypatch.setattr(provider_managed, "verify_provider_handoff", verified_handoff)
    monkeypatch.setattr("fwrouter_api.adapters.xray_common.xray_writer_guard_is_held", lambda: True)

    def stage(port, revision):
        candidate = _server(logical_id, target, [(member_id, port)])
        candidate["raw"].update(_fwrouter_parser_format="provider_managed", _fwrouter_server_id=logical_id)
        topology = candidate["raw"]["_fwrouter_topology"]
        topology["source_semantic"] = "provider_managed"
        topology["endpoints"][0]["runtime"]["type"] = "hysteria2"
        with db_session() as connection:
            connection.execute(
                "INSERT INTO servers(server_id,server_name,provider_name,raw_json,inventory_state) VALUES (?,?,?,?, 'active') "
                "ON CONFLICT(server_id) DO UPDATE SET raw_json=excluded.raw_json",
                (logical_id, target, "stealthsurf", json.dumps(candidate["raw"])),
            )
            connection.execute(
                "INSERT OR IGNORE INTO subscription_server_memberships(source_id,server_id,source_url,entry_identity_hash,parser_format) "
                "VALUES (?,?,?,?, 'provider_managed')", (ref, logical_id, url, member_id),
            )
            logical_topology.sync_logical_topology(connection, [candidate])
            previous = connection.execute("SELECT value_json FROM settings WHERE key=?", (marker_key,)).fetchone()
            prior = json.loads(previous["value_json"]) if previous else {}
            digest, _ = subscription._subscription_inventory_digest(connection)
            same = prior.get("verified_digest") == digest
            marker = {"schema": 1, "status": "verified" if same else "pending",
                      "candidate_digest": digest, "candidate_revision": revision,
                      "verified_digest": digest if same else prior.get("verified_digest"),
                      "verified_revision": revision if same else prior.get("verified_revision")}
            connection.execute(
                "INSERT INTO settings(key,value_json) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                (marker_key, json.dumps(marker)),
            )
        return marker

    def promote(marker):
        digest, revision = marker["candidate_digest"], marker["candidate_revision"]
        with provider_managed.collect_provider_applied_receipts(SimpleNamespace(digest=digest, revision=revision)) as receipts:
            assert provider_managed.verify_provider_handoff_for_apply(prepared, operation_id=f"fixture-{revision}") is verdict
        assert len(receipts) == 1
        with db_session() as connection:
            final = {**marker, "status": "verified", "verified_digest": digest, "verified_revision": revision}
            connection.execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(final), marker_key))
        return tuple(receipts), {"ok": True, "digest": digest, "revision": revision}

    def stamp():
        with db_session() as connection:
            row = connection.execute(
                "SELECT source_metadata_json FROM logical_server_topology WHERE logical_server_id=?", (logical_id,),
            ).fetchone()
        return json.loads(row["source_metadata_json"])["_provider_material"]

    def current():
        single = logical_topology.get_logical_topology(logical_id)
        batch = logical_topology.get_logical_topologies([logical_id, "unrelated-fixture"])
        assert single["members"] == batch[logical_id]["members"]
        assert batch["unrelated-fixture"]["members"][0]["latency_ms"] == 91
        encoded = json.dumps(single)
        assert "incarnation" not in encoded and "provider_material_witness" not in encoded
        return single["members"][0]

    from fwrouter_api.services.servers import ensure_routing_global_state
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    ensure_routing_global_state()
    base = datetime.now(timezone.utc)
    clock = [base - timedelta(seconds=18)]
    receipt_clock = [base - timedelta(seconds=19)]
    monkeypatch.setattr(logical_topology, "_utc_timestamp", lambda: clock[0].strftime("%Y-%m-%d %H:%M:%S"))
    monkeypatch.setattr(provider_managed, "time", SimpleNamespace(time=lambda: receipt_clock[0].timestamp()))
    runtime = _NativeRuntime({}, server_targets=[target])
    _register_native_runtime(monkeypatch, runtime, bulk=True)

    def probe(latency, *, checked_at=None):
        checked_at = checked_at or clock[0].isoformat()
        sample = _snapshot(target, runtime_name, [(runtime_name, "healthy", latency, checked_at)])
        sample["checked_at"] = sample["observed_at"] = checked_at
        runtime.probe_snapshots[target] = sample
        return logical_topology.check_logical_server_delay(logical_id, persist_observation=False)["pending_observation"]

    def persist(observation):
        return logical_topology.persist_logical_server_probe_result(
            logical_id, observation, adapter_id="native-runtime",
            probe_reason="provider-fixture", probe_lane="manual", expected_selection_revision=None,
        )

    def manual(pending):
        snapshot = pending["snapshot"]
        result = {"server_id": logical_id, "checked_at": snapshot["checked_at"],
                  "active_member_id": member_id, "active_member_runtime_name": runtime_name,
                  "runtime_target": target, "runtime_adapter_id": "native-runtime"}
        return server_ping._publish_logical_probe(
            result, pending, adapter_id="native-runtime", checked_by="provider-fixture", lane="manual", revision=None,
        )

    def bulk_pending():
        with db_session() as connection:
            revision = read_selection_revision(connection)
        owner = ("native-runtime", "test", "fixture-incarnation")
        results = logical_topology._bound_native_bulk_delays(
            [logical_id], operations=runtime, runtime_owner=owner, revision=revision,
            test_url="https://validation.example.invalid/", timeout_ms=1000, probe_reason="provider-fixture", probe_lane="selector",
        )
        assert results[0]["ok"] is True
        return results[0]["pending_observation"], owner, revision

    def validate_bulk(sample):
        pending, owner, revision = sample
        return logical_topology._accept_native_bulk_observations(
            {logical_id: (target, pending)}, runtime_owner=owner, revision=revision, validate_only=True,
        )[logical_id]

    staged_a = stage(1001, 1)
    original_stamp = stamp()
    receipt_a, promotion_a = promote(staged_a)
    assert current()["status"] == "unknown"
    provider_managed.record_verified_provider_material(receipt_a, promotion_a)
    original_probe = probe(17)
    original_bulk = bulk_pending()
    assert validate_bulk(original_bulk)["accepted"] is True
    assert persist(original_probe)["ok"]
    assert current()["latency_ms"] == 17

    staged_b = stage(1002, 2)
    assert stamp()["ordinal"] == original_stamp["ordinal"] + 1
    assert (current()["status"], current()["latency_ms"]) == ("unknown", None)
    receipt_b, promotion_b = promote(staged_b)
    clock[0] = base - timedelta(seconds=15)
    pending_without_receipt = probe(29)
    bulk_without_receipt = bulk_pending()
    assert validate_bulk(bulk_without_receipt) == {"accepted": True, "reused": False}
    assert current()["status"] == "unknown"
    assert manual(pending_without_receipt) and current()["status"] == "unknown"
    with db_session() as connection:
        assert logical_topology._read_logical_topology(connection, logical_id)["members"][0]["latency_ms"] == 29

    class UnavailableProofStore:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, statement, *args):
            if statement.startswith("UPDATE provider_evidence"):
                raise sqlite3.OperationalError("synthetic proof write failure")
            return self.connection.execute(statement, *args)

    @contextmanager
    def unavailable_proof_session():
        with db_session() as connection:
            yield UnavailableProofStore(connection)

    with monkeypatch.context() as scoped:
        scoped.setattr(provider_managed, "db_session", unavailable_proof_session)
        provider_managed.record_verified_provider_material(receipt_b, promotion_b)
    assert promotion_b["ok"] is True and current()["status"] == "unknown"
    with db_session() as connection:
        assert subscription._read_subscription_native_generation(connection)["verified_revision"] == 2

    receipt_clock[0] = base - timedelta(seconds=12)
    provider_managed.record_verified_provider_material(receipt_b, promotion_b)
    assert not persist(original_probe)["ok"]
    historical = probe(17, checked_at=original_probe["snapshot"]["checked_at"])
    assert not manual(historical) and current()["status"] == "unknown"
    clock[0] = base - timedelta(seconds=10)
    malformed = probe(17)
    malformed["snapshot"]["members"][0]["status"] = ["healthy"]
    assert persist(malformed)["ok"] and current()["status"] == "unknown"
    clock[0] = base - timedelta(seconds=9)
    assert persist(probe(0))["ok"]
    assert current()["status"] == "healthy" and current()["latency_ms"] == 0
    b_stamp = stamp()
    noop_receipt, noop_promotion = promote(stage(1002, 3))
    provider_managed.record_verified_provider_material(noop_receipt, noop_promotion)
    assert stamp() == b_stamp and current()["latency_ms"] == 0

    next_receipt, next_promotion = promote(stage(1001, 4))
    assert stamp()["ordinal"] == original_stamp["ordinal"] + 2
    assert current()["status"] == "unknown"
    assert validate_bulk(bulk_without_receipt).get("accepted") is not True
    # Delayed A returned a recent timestamp after A was restored. The name,
    # member, transport fingerprint and selection revision are the same.
    old, owner, selection = original_bulk
    late_time = (base - timedelta(seconds=7)).strftime("%Y-%m-%d %H:%M:%S")
    late_snapshot = {**old["snapshot"], "checked_at": late_time, "observed_at": late_time,
                     "members": [{**item, "checked_at": late_time} for item in old["snapshot"]["members"]]}
    assert validate_bulk(({**old, "checked_at": late_time, "snapshot": late_snapshot}, owner, selection)).get("accepted") is not True
    with db_session() as connection:
        assert logical_topology._read_logical_topology(connection, logical_id)["members"][0]["status"] == "unknown"
    receipt_clock[0] = base - timedelta(seconds=8)
    provider_managed.record_verified_provider_material(next_receipt, next_promotion)
    assert not persist(original_probe)["ok"] and current()["status"] == "unknown"
    clock[0] = base - timedelta(seconds=6)
    assert persist(probe(23))["ok"] and current()["latency_ms"] == 23
    assert not persist(original_probe)["ok"] and current()["latency_ms"] == 23

    with monkeypatch.context() as scoped:
        supplied = SimpleNamespace(ok=True, delay_ms=0, error_code=None, error_message=None)
        fallback = SimpleNamespace(check_delay=lambda _name, **_kwargs: supplied)
        scoped.setattr(logical_topology, "_runtime_context", lambda: ({"adapter_id": "native-runtime"}, fallback, set()))

        def fallback_probe(seconds_before_base, *, ok, latency, lane):
            clock[0] = base - timedelta(seconds=seconds_before_base)
            supplied.ok, supplied.delay_ms = ok, latency
            if lane == "member":
                return logical_topology.check_member_delay(logical_id, member_id)
            result = logical_topology.check_logical_server_delay(logical_id, persist_observation=lane != "pending")
            if lane == "pending":
                assert persist(result["pending_observation"])["ok"] is True
            return result

        for lane, offset in (("immediate", 5), ("pending", 3), ("member", 1)):
            malformed = fallback_probe(offset, ok=1, latency=True, lane=lane)
            assert malformed["ok"] == 1 and malformed["latency_ms"] is True
            assert (current()["status"], current()["latency_ms"]) == ("unknown", None)
            proved = fallback_probe(offset - 1, ok=True, latency=0, lane=lane)
            assert proved["ok"] is True and (current()["status"], current()["latency_ms"]) == ("healthy", 0)

    previous_incarnation = stamp()["incarnation"]
    with db_session() as connection:
        connection.execute("UPDATE logical_server_topology SET source_metadata_json='{' WHERE logical_server_id=?", (logical_id,))
        connection.execute("DELETE FROM provider_bindings WHERE source_ref=?", (ref,))
    assert current()["status"] == "unknown"
    with db_session() as connection:
        connection.execute("UPDATE logical_server_topology SET source_metadata_json='{}' WHERE logical_server_id=?", (logical_id,))
    assert current()["status"] == "unknown"
    with db_session() as connection:
        connection.execute("DELETE FROM servers WHERE server_id=?", (logical_id,))
    stage(1001, 5)
    assert stamp()["incarnation"] != previous_incarnation and current()["status"] == "unknown"


def test_provider_generation_probe_keeps_automatic_health_and_refresh_admission(monkeypatch, tmp_path: Path) -> None:
    assert server_ping._normalize_ping_source(
        "provider_validation", checked_by="manual"
    ) == "manual"
    assert server_ping._normalize_ping_source(
        "untrusted_source", checked_by="provider_generation"
    ) == "manual"

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-provider", "Provider profile", [("member-a", 1001)])
    _seed_servers(server)
    from fwrouter_api.services.servers import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "INSERT INTO server_preferences (server_id, vpn_auto, global_list) VALUES ('logical-provider', 1, 1) "
            "ON CONFLICT(server_id) DO UPDATE SET vpn_auto = 1, global_list = 1"
        )
        connection.execute(
            "UPDATE routing_global_state SET server_mode = 'auto', active_auto_server_id = 'logical-provider' WHERE id = 1"
        )
    snapshot = _snapshot(
        "Provider profile",
        "Provider profile :: member-a",
        [("Provider profile :: member-a", "healthy", 37, (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat())],
    )
    snapshot["observed_at"] = snapshot["members"][0]["checked_at"]
    _register_native_runtime(
        monkeypatch,
        _NativeRuntime({"Provider profile": snapshot}, server_targets=["Provider profile"]),
    )
    from fwrouter_api.services import selector
    from fwrouter_api.services.subscription_pipeline import _subscription_transition_preflight

    assert server_ping._normalize_ping_source(
        "provider_validation", checked_by="provider_generation"
    ) == "provider_validation"
    monkeypatch.setattr(
        selector,
        "_active_selector_runtime",
        lambda: (
            {"adapter_id": "test-runtime", "capabilities": ["health", "list_servers"]},
            SimpleNamespace(
                health=lambda: SimpleNamespace(
                    runtime_state="running",
                    active_server_id=None,
                    details={"selectors": {"vpn_auto_targets": ["Provider profile"]}},
                ),
                list_servers=lambda: [SimpleNamespace(server_id="Provider profile")],
            ),
        ),
    )

    refreshed = server_ping.check_server_delay(
        "logical-provider",
        update_state=True,
        source="provider_validation",
        checked_by="provider_generation",
    )
    topology = logical_topology.get_logical_topology("logical-provider")
    active_member = next(member for member in topology["members"] if member["is_effective_active"])

    assert refreshed["ok"] is True
    assert refreshed["source"] == "provider_validation"
    assert active_member["probe_lane"] == "provider_validation"
    assert _subscription_transition_preflight()["ok"] is True

    snapshot["observed_at"] = snapshot["members"][0]["checked_at"] = datetime.now(timezone.utc).isoformat()
    manual = server_ping.check_server_delay(
        "logical-provider",
        update_state=True,
        source="manual",
        checked_by="manual",
    )
    topology = logical_topology.get_logical_topology("logical-provider")
    active_member = next(member for member in topology["members"] if member["is_effective_active"])

    assert manual["source"] == "manual"
    assert active_member["probe_lane"] == "manual"
    assert _subscription_transition_preflight()["error"]["code"] == "VPN_AUTO_NO_ELIGIBLE_ALTERNATIVE"


def test_runtime_projection_marks_imported_single_member_pending_until_runtime_presence(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("subscription-new", "Imported", [("entry", 443)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        member = connection.execute(
            "SELECT member_id FROM logical_server_members WHERE logical_server_id='subscription-new'"
        ).fetchone()["member_id"]
        connection.execute(
            """INSERT INTO logical_server_member_health
            (logical_server_id, member_id, provider_role, status, latency_ms, checked_at)
            VALUES ('subscription-new', ?, 'vpn_dataplane', 'healthy', 77, '2999-01-01 00:00:00')""",
            (member,),
        )
    runtime = _NativeRuntime({}, server_targets=[])
    _register_native_runtime(monkeypatch, runtime)

    pending = logical_topology.get_runtime_logical_topology("subscription-new")

    assert pending["runtime_observation_ok"] is False
    assert pending["health"]["status"] == "unknown"
    assert pending["health_reason"] == "runtime_not_applied"
    assert pending["effective_latency_ms"] is None

    runtime.server_targets = ["Imported"]
    applied = logical_topology.get_runtime_logical_topology("subscription-new")
    assert applied["runtime_observation_ok"] is True
    assert applied["health"]["status"] == "usable"
    assert applied["effective_latency_ms"] == 77


def test_native_manual_member_ping_uses_member_operation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    member_a = "Profile :: member-a"
    member_b = "Profile :: member-b"
    runtime = _NativeRuntime(
        {
            "Profile": _snapshot(
                "Profile",
                member_a,
                [(member_a, "healthy", 60, "2999-01-01T00:00:00+00:00"), (member_b, "unknown", None, None)],
            )
        },
        {
            "Profile": _snapshot(
                "Profile",
                member_a,
                [(member_a, "healthy", 60, "2999-01-01T00:00:00+00:00"), (member_b, "healthy", 82, "2999-01-01T00:00:01+00:00")],
            )
        },
    )
    _register_native_runtime(monkeypatch, runtime)

    result = logical_topology.check_member_delay("logical-a", "member-b")

    assert result["ok"] is True
    assert result["latency_ms"] == 82
    assert runtime.member_probes == [("Profile", member_b)]
    assert runtime.group_probes == []


@pytest.mark.parametrize("case", ["absent", "undeclared-member", "missing-method"])
def test_member_ping_runtime_capability_contract(monkeypatch, tmp_path: Path, case: str) -> None:
    from fwrouter_api.routes.servers import MemberPingRequest, ping_server_member_endpoint
    from fwrouter_api.services import runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
        connection.execute(
            "UPDATE logical_server_topology SET active_member_id = 'member-a' WHERE logical_server_id = 'logical-a'"
        )

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    if case != "absent":
        snapshot = _snapshot(
            "Profile",
            "Profile :: member-a",
            [
                ("Profile :: member-a", "healthy", 23, "2999-01-01T00:00:00+00:00"),
                ("Profile :: member-b", "healthy", 82, "2999-01-01T00:00:00+00:00"),
            ],
        )

        def group_state(target):
            calls.append(("state", target))
            return snapshot

        def group_probe(target, *, timeout_ms):
            calls.append(("group", target, timeout_ms))
            return snapshot

        def member_probe(target, member, *, timeout_ms):
            calls.append(("member", target, member, timeout_ms))
            return snapshot

        capabilities = {RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE}
        operations = SimpleNamespace(get_logical_group_state=group_state)
        if case == "undeclared-member":
            capabilities.add(RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE)
            operations.probe_logical_group = group_probe
            operations.probe_logical_member = member_probe
        else:
            capabilities.add(RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE)

        register_runtime_adapter(
            RuntimeAdapterRegistration(
                role=RUNTIME_ROLE_VPN_DATAPLANE,
                adapter_id="member-ping-runtime",
                capabilities=frozenset(capabilities),
                priority=100,
                replacement_targets=frozenset({"mihomo"}),
                resolver=lambda: {"lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
                operations_factory=lambda adapter: operations,
            )
        )

    before = logical_topology.get_logical_topology("logical-a")
    assert before is not None
    response = ping_server_member_endpoint("logical-a", "member-b", MemberPingRequest(timeout_ms=1200))
    assert response.error is None
    if case == "undeclared-member":
        assert response.ok is True
        result = response.data["member_ping"]
        assert result["ok"] is True
        assert result["logical_server_id"] == "logical-a"
        assert result["member_id"] == "member-b"
        assert result["status"] == "healthy"
        assert result["latency_ms"] == 82
        assert result["probe_backend"] == "runtime_native"
        assert result["runtime_adapter_id"] == "member-ping-runtime"
        assert result["error_code"] is None
        assert calls == [("group", "Profile", 1200)]
    else:
        assert response.ok is False
        assert response.data == {"member_ping": {"ok": False, "error_code": "RUNTIME_LOCAL_PROBE_UNAVAILABLE"}}
        assert calls == []
        assert logical_topology.get_logical_topology("logical-a") == before


def test_group_timeout_does_not_synthesize_member_failures(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-a", "Profile", [("member-a", 1080), ("member-b", 1081)])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    topology = logical_topology.get_logical_topology("logical-a")
    assert topology is not None
    adapter = {"adapter_id": "test-runtime"}
    for member in topology["members"]:
        with db_session() as connection:
            connection.execute(
                "INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status, latency_ms, checked_at) VALUES (?, ?, 'vpn_dataplane', 'healthy', 42, '2026-01-01 00:00:00')",
                ("logical-a", member["member_id"]),
            )
    failure = {"ok": False, "logical_runtime_target": "Profile", "error_code": "TIMEOUT", "error_message": "Timed out.", "members": []}
    before = [(item["status"], item["latency_ms"]) for item in (logical_topology.get_logical_topology("logical-a") or {})["members"]]
    result = logical_topology._import_runtime_snapshot("logical-a", failure, adapter=adapter, probe_reason="active_observation", probe_lane="active")
    assert result["imported"] == 0
    after = [(item["status"], item["latency_ms"]) for item in (logical_topology.get_logical_topology("logical-a") or {})["members"]]
    assert after == before
    result = logical_topology._import_runtime_snapshot("logical-a", failure, adapter=adapter, probe_reason="manual_health_refresh", probe_lane="manual", record_probe_outcome=True)
    assert result["imported"] == 0
    refreshed = logical_topology.get_logical_topology("logical-a")
    assert refreshed is not None
    assert [(item["status"], item["latency_ms"]) for item in refreshed["members"]] == before
    with db_session() as connection:
        outcome = connection.execute("SELECT outcome FROM logical_server_group_probe_outcome WHERE logical_server_id = 'logical-a'").fetchone()
    assert outcome["outcome"] == "timeout"
    batch = logical_topology.get_logical_topologies(["logical-a"])["logical-a"]
    assert batch["group_probe_outcome"]["outcome"] == "timeout"
    assert batch["breakdown"] == {"healthy": 0, "failed": 0, "stale": 2, "unknown": 0, "unsupported": 0}
    from fwrouter_api.services.server_inventory import list_servers
    api_server = next(item for item in list_servers() if item["server_id"] == "logical-a")
    assert api_server["topology"]["group_probe_outcome"]["outcome"] == "timeout"
    assert api_server["topology"]["breakdown"] == batch["breakdown"]
    import httpx
    assert logical_topology._probe_error_code(httpx.ReadTimeout("timed out"), "GROUP") == "GROUP_TIMEOUT"
    assert logical_topology._probe_outcome("GROUP_TIMEOUT") == "timeout"
    assert logical_topology._probe_outcome("HTTP_404") == "runtime_missing"
    assert logical_topology._probe_outcome("NETWORK_ERROR") == "transport_error"


def test_older_group_probe_does_not_emit_rejected_health_transition(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server = _server("logical-old-probe", "Old Probe", [])
    _seed_servers(server)
    with db_session() as connection:
        logical_topology.sync_logical_topology(connection, [server])
    with db_session() as connection:
        connection.execute(
            """INSERT INTO logical_server_group_probe_outcome
            (logical_server_id, provider_role, outcome, checked_at)
            VALUES ('logical-old-probe', 'vpn_dataplane', 'success', '2026-09-25 12:00:00')"""
        )
        before = connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_type = 'logical_group_probe_transition'"
        ).fetchone()[0]
        logical_topology._persist_group_probe_outcome(
            connection,
            "logical-old-probe",
            {
                "ok": False,
                "probe_outcome": "timeout",
                "checked_at": "2026-09-25 11:59:00",
                "error_code": "GROUP_TIMEOUT",
                "error_message": "Timed out.",
            },
            {"adapter_id": "test-adapter"},
        )
        current = connection.execute(
            "SELECT outcome, checked_at FROM logical_server_group_probe_outcome WHERE logical_server_id = 'logical-old-probe'"
        ).fetchone()
        after = connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_type = 'logical_group_probe_transition'"
        ).fetchone()[0]

    assert current["outcome"] == "success"
    assert current["checked_at"] == "2026-09-25 12:00:00"
    assert after == before

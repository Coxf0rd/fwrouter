import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env

import pytest
from _example_provider import provider_catalog as provider_catalog

from fwrouter_api.db.connection import initialize_database
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH,
    RUNTIME_CAPABILITY_HEALTH,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
    RUNTIME_CAPABILITY_MEMBER_RESELECT,
    RUNTIME_ROLE_VPN_DATAPLANE,
    RuntimeAdapterRegistration,
    active_runtime_adapter,
    active_explicit_client_runtime_adapter,
    active_vpn_dataplane_adapter,
    register_runtime_adapter,
    registered_runtime_adapters,
    runtime_adapter_operations,
    runtime_role_for_replacement_target,
    vpn_runtime_not_configured,
)
from fwrouter_api.services.ui_display_settings import ExternalConnectionValidationError
from fwrouter_api.services.vpn_runtime_control import MihomoVpnRuntimeController, VpnRuntimeController




def test_runtime_adapter_prefers_ready_external_vpn_dataplane(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.external_vpn._external_vpn_runtime_ready",
        lambda module: True,
    )
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "location": "host",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
        }
    )

    adapter = active_vpn_dataplane_adapter()

    assert adapter["role"] == "vpn_dataplane"
    assert adapter["adapter_id"] == "external_vpn_module"
    assert adapter["lifecycle_mode"] == "external"
    assert adapter["ready"] is True
    assert adapter["source"]["connection_id"] == "connection-a"
    assert adapter["contour"]["tproxy_port"] == 16081


def test_persisted_external_vpn_keeps_read_model_health_applicable(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
    upsert_external_connection_record(
        {
            "connection_id": "configured-external-vpn",
            "system_id": "configured-external-vpn",
            "label": "Configured external VPN",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "location": "host",
            "endpoints": {"tcp_redir_port": "16080", "udp_tproxy_port": "16081"},
        }
    )

    assert vpn_runtime_not_configured() is False


def test_custom_vpn_adapter_registration_keeps_health_applicable_without_resolving(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters._RUNTIME_ADAPTER_REGISTRY",
        list(registered_runtime_adapters()),
    )

    def forbidden_resolver():
        raise AssertionError("applicability must inspect registration metadata only")

    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="custom-vpn-test",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=forbidden_resolver,
        )
    )

    assert vpn_runtime_not_configured() is False


def test_core_direct_pending_without_vpn_is_not_a_vpn_runtime_dependency(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode, apply_state
            ) VALUES (1, 'direct', NULL, 'direct', 'auto', 'pending')"""
        )

    assert vpn_runtime_not_configured() is True


def test_direct_subject_apply_pending_does_not_make_vpn_runtime_configured(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode, apply_state
            ) VALUES (1, 'direct', 'direct', 'direct', 'auto', 'clean')"""
        )
        connection.execute(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, applied_mode, apply_state, is_active, is_deleted
            ) VALUES ('lan:pending-direct', 'lan', 'lan_client', 'lan', 'lan:pending-direct',
                'Pending direct', 'direct', 'direct', 'pending', 1, 0)"""
        )

    assert vpn_runtime_not_configured() is True


def test_managed_vpn_runtime_declares_logical_health_operations(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    adapter = active_vpn_dataplane_adapter()
    operations = runtime_adapter_operations(adapter)

    assert {
        RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
        RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
        RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
        RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
        RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
        RUNTIME_CAPABILITY_MEMBER_RESELECT,
        RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH,
    }.issubset(set(adapter["capabilities"]))
    assert callable(operations.get_logical_group_state)
    assert callable(operations.get_logical_groups_state)
    assert callable(operations.probe_logical_group)
    assert callable(operations.probe_logical_groups)
    assert callable(operations.probe_logical_member)
    assert callable(operations.get_active_member_state)
    assert callable(operations.get_member_health)
    assert callable(operations.get_member_latency)
    assert callable(operations.request_member_reselection)
    assert callable(operations.request_group_health_refresh)


def test_runtime_health_refresh_is_scoped_to_vpn_auto_servers(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        for server_id in ("auto-server", "non-auto-server"):
            connection.execute(
                "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) VALUES (?, ?, 'pytest', 'active')",
                (server_id, server_id),
            )
            connection.execute(
                "INSERT INTO server_preferences (server_id, vpn_auto, global_list) VALUES (?, ?, 1)",
                (server_id, 1 if server_id == "auto-server" else 0),
            )
            connection.execute(
                "INSERT INTO logical_server_topology (logical_server_id, topology_kind, selection_policy) VALUES (?, 'concrete_single', 'single')",
                (server_id,),
            )
            connection.execute(
                "INSERT INTO logical_server_members (logical_server_id, member_id, member_runtime_name, member_config_json, transport_fingerprint, member_order, is_active) VALUES (?, ?, ?, '{}', 'pytest', 0, 1)",
                (server_id, f"{server_id}:member", server_id),
            )
    calls: list[str] = []

    class Operations:
        def request_group_health_refresh(self, target, **kwargs):
            calls.append(target)
            return {"ok": False, "logical_runtime_target": target, "members": [], "observed_at": "2026-07-01T00:00:00+00:00"}

    controller = VpnRuntimeController(
        vpn_adapter={"adapter_id": "test-runtime", "role": "vpn_dataplane", "ready": True},
    )
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.runtime_adapter_operations", lambda adapter: Operations())

    result = controller.full_health_refresh(timeout_ms=1000)

    assert result["logical_servers"] == 1
    assert calls == ["auto-server"]


@pytest.mark.parametrize(
    ("declaration", "operation"),
    [
        (declaration, operation)
        for declaration in ("absent", "null", "malformed", "mixed", "noncallable")
        for operation in ("member", "refresh")
    ]
    + [("missing-managed-lifecycle", "refresh"), ("missing-mihomo-identity", "member")],
)
def test_runtime_recovery_operations_require_declared_capability(monkeypatch, operation, declaration) -> None:
    from fwrouter_api.services import vpn_runtime_control

    capability = RUNTIME_CAPABILITY_MEMBER_RESELECT if operation == "member" else RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH
    capabilities = {
        "absent": [], "null": None, "malformed": capability, "mixed": [capability, None], "noncallable": [capability],
    }
    if declaration == "missing-managed-lifecycle":
        descriptor = {"adapter_id": "test", "lifecycle_mode": " Managed "}
    elif declaration == "missing-mihomo-identity":
        descriptor = {"adapter_id": " MiHoMo "}
    else:
        descriptor = {"adapter_id": "test", "capabilities": capabilities[declaration]}
    controller = VpnRuntimeController(descriptor)
    resolutions = []

    def never():
        pytest.fail("undeclared recovery must not read state or invoke a runtime operation")

    class Operations:
        request_member_reselection = request_group_health_refresh = None if declaration == "noncallable" else staticmethod(never)

    def factory(adapter):
        resolutions.append(adapter)
        return Operations()

    monkeypatch.setattr(controller, "get_state", never)
    monkeypatch.setattr(vpn_runtime_control, "runtime_adapter_operations", factory)
    result = controller.request_member_reselection() if operation == "member" else controller.full_health_refresh(timeout_ms=1000)
    assert result["ok"] is False and result["supported"] is False
    assert result["error_code"] == (
        "RUNTIME_MEMBER_RESELECT_UNSUPPORTED" if operation == "member" else "RUNTIME_GROUP_HEALTH_REFRESH_UNSUPPORTED"
    )
    assert resolutions == ([controller.vpn_adapter] if declaration == "noncallable" else [])


@pytest.mark.parametrize("case", [
    "confirmed", "before-missing-now", "before-coerced-now", "before-unowned-now", "before-missing-record",
    "singleton", "no-alternate", "after-missing-now", "after-wrong-group", "after-different-member",
    "after-outside-roster", "after-missing-record",
])
def test_runtime_member_reselection_requires_matching_native_readback(monkeypatch, tmp_path: Path, case) -> None:
    from fwrouter_api.adapters import mihomo
    from fwrouter_api.services import vpn_runtime_control

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO servers (server_id, server_name) VALUES ('logical-choice', 'Group Owned')")
    group = {"type": "Fallback", "now": "peer-a", "all": ["peer-a", "peer-b"]}
    before = {"Group Owned": dict(group), "peer-a": {}, "peer-b": {}, "123": {}}
    after = {**before, "Group Owned": {**group, "now": "peer-b"}}
    if case == "before-missing-now":
        before["Group Owned"].pop("now")
    elif case == "before-coerced-now":
        before["Group Owned"].update(now=123, all=["123", "peer-b"])
    elif case == "before-unowned-now":
        before["Group Owned"]["now"] = "alien"
    elif case == "before-missing-record":
        before.pop("peer-a")
    elif case == "no-alternate":
        before["Group Owned"]["all"] = ["peer-a"]
    elif case == "singleton":
        before["Group Owned"] = {"type": "Socks5"}
    elif case == "after-missing-now":
        after["Group Owned"].pop("now")
    elif case == "after-wrong-group":
        after["Group Elsewhere"] = after.pop("Group Owned")
    elif case == "after-different-member":
        after["Group Owned"]["now"] = "peer-a"
    elif case == "after-outside-roster":
        after["Group Owned"]["all"] = ["peer-a"]
    elif case == "after-missing-record":
        after.pop("peer-b")

    journal = []
    adapter = mihomo.MihomoHttpAdapter(base_url="http://adapter.invalid", config_path=tmp_path / "none")

    def read_proxies():
        step = before if not journal else after
        journal.append("read")
        return step

    monkeypatch.setattr(adapter, "_proxies", read_proxies)
    monkeypatch.setattr(adapter, "_put_json", lambda path, payload: journal.append((path, payload)))
    monkeypatch.setattr(vpn_runtime_control, "runtime_adapter_operations", lambda _: adapter)
    controller = VpnRuntimeController({"adapter_id": "mihomo", "capabilities": [RUNTIME_CAPABILITY_MEMBER_RESELECT]})
    result = controller.request_member_reselection(logical_server_id="logical-choice", exclude_member_runtime_identity="peer-a")

    assert result["logical_server_id"] == "logical-choice" and result["logical_runtime_target"] == "Group Owned"
    assert result["supported"] is True and result["ok"] is (case == "confirmed")
    writes = case == "confirmed" or case.startswith("after-")
    assert journal == (["read", ("/proxies/Group%20Owned", {"name": "peer-b"}), "read"] if writes else ["read"])
    if case == "confirmed":
        assert result["active_member_runtime_identity"] == "peer-b"
    else:
        assert "active_member_runtime_identity" not in result
        assert result["error_code"] == (
            "NO_ALTERNATE_MEMBER" if case in {"no-alternate", "singleton"} else "MEMBER_RESELECTION_FAILED"
        )


@pytest.mark.parametrize("case", [
    "confirmed", "null-previous", "truthy", "wrong-target", "missing-member", "malformed-previous",
    "blank-previous", "same-member", "excluded-member", "typed-refusal",
])
def test_runtime_member_reselection_binds_generic_receipt(monkeypatch, tmp_path: Path, case) -> None:
    from fwrouter_api.services import vpn_runtime_control

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO servers (server_id, server_name) VALUES ('logical-choice', 'Group Owned')")
    receipt = {
        "ok": True, "logical_runtime_target": "Group Owned", "active_member_runtime_identity": "new-member",
        "previous_member_runtime_identity": "old-member",
    }
    if case == "null-previous":
        receipt["previous_member_runtime_identity"] = None
    elif case == "truthy":
        receipt["ok"] = 1
    elif case == "wrong-target":
        receipt["logical_runtime_target"] = "Group Elsewhere"
    elif case == "missing-member":
        receipt.pop("active_member_runtime_identity")
    elif case == "malformed-previous":
        receipt["previous_member_runtime_identity"] = 1
    elif case == "blank-previous":
        receipt["previous_member_runtime_identity"] = " "
    elif case == "same-member":
        receipt["previous_member_runtime_identity"] = "new-member"
    elif case == "excluded-member":
        receipt["active_member_runtime_identity"] = "excluded"
    elif case == "typed-refusal":
        receipt = {"ok": False, "supported": False, "logical_server_id": "other", "logical_runtime_target": "Group Elsewhere",
                   "error_code": "NO_ALTERNATE_MEMBER"}

    calls = []

    class Operations:
        def request_member_reselection(self, target, *, exclude_member_runtime_identity):
            calls.append((target, exclude_member_runtime_identity))
            return receipt

    monkeypatch.setattr(vpn_runtime_control, "runtime_adapter_operations", lambda _: Operations())
    controller = VpnRuntimeController({"adapter_id": "test", "capabilities": [RUNTIME_CAPABILITY_MEMBER_RESELECT]})
    result = controller.request_member_reselection(
        logical_server_id="logical-choice", exclude_member_runtime_identity="excluded",
    )
    assert calls == [("Group Owned", "excluded")]
    accepted = case in {"confirmed", "null-previous"}
    assert result["ok"] is accepted and result["supported"] is True
    assert (result["logical_server_id"], result["logical_runtime_target"]) == ("logical-choice", "Group Owned")
    if accepted:
        assert result["active_member_runtime_identity"] == "new-member"
        assert result["previous_member_runtime_identity"] == receipt["previous_member_runtime_identity"]
        assert "error_code" not in result
    else:
        assert "active_member_runtime_identity" not in result
        assert result["error_code"] == ("NO_ALTERNATE_MEMBER" if case == "typed-refusal" else "RUNTIME_MEMBER_RESELECT_FAILED")


def _seed_recovery_targets():
    with db_session() as connection:
        for logical_id, name in (("alpha", "Group A"), ("beta", "Group B")):
            connection.execute("INSERT INTO servers (server_id, server_name) VALUES (?, ?)", (logical_id, name))
            connection.execute("INSERT INTO server_preferences (server_id, vpn_auto) VALUES (?, 1)", (logical_id,))
            connection.execute(
                """INSERT INTO logical_server_topology (logical_server_id, topology_kind, selection_policy, active_member_id)
                   VALUES (?, 'structured_profile', 'fallback', ?)""", (logical_id, f"{logical_id}-before"),
            )
            connection.executemany(
                """INSERT INTO logical_server_members (logical_server_id, member_id, member_runtime_name,
                       member_config_json, transport_fingerprint, member_order, is_active)
                   VALUES (?, ?, ?, '{}', 'synthetic', ?, 1)""",
                [(logical_id, f"{logical_id}-{suffix}", f"{name} {suffix}", index)
                 for index, suffix in enumerate(("before", "after"))],
            )


def _recovery_evidence():
    with db_session() as connection:
        return {
            "group": {(row["logical_server_id"], row["provider_role"]): row["outcome"] for row in connection.execute(
                "SELECT logical_server_id, provider_role, outcome FROM logical_server_group_probe_outcome",
            )},
            "member": {
                (row["logical_server_id"], row["member_id"], row["provider_role"]): (row["status"], row["latency_ms"])
                for row in connection.execute(
                    "SELECT logical_server_id, member_id, provider_role, status, latency_ms FROM logical_server_member_health",
                )
            },
            "active": {row["logical_server_id"]: row["active_member_id"] for row in connection.execute(
                "SELECT logical_server_id, active_member_id FROM logical_server_topology",
            )},
            "events": {json.loads(row["details_json"]).get("logical_server_id") for row in connection.execute(
                """SELECT details_json FROM operational_logs WHERE event_type IN
                   ('logical_group_probe_transition', 'logical_member_health_transition', 'logical_effective_member_changed')""",
            )},
        }


@pytest.mark.parametrize("case", [
    "wrong-target", "missing-target", "wrong-member", "truthy-status", "bound-failure", "bound-partial",
    "failed-success-outcome", "success-refusal-outcome", "success-error-code", "invalid-outcome",
    "ambiguous-alias", "late-alias", "duplicate-active-name", "target-drift",
    "bool-latency", "out-of-range-latency", "invalid-member-time", "future-member-time",
    "invalid-group-time", "future-group-time", "stale-checked-group-time", "stale-observed-group-time",
    "invalid-secondary-group-time", "future-secondary-group-time", "history-only", "unknown-only", "all-failed",
])
def test_runtime_health_refresh_rejects_unbound_snapshot_but_retains_owned_observation(monkeypatch, tmp_path: Path, case) -> None:
    from fwrouter_api.services import vpn_runtime_control

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_recovery_targets()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    checked_at = now.isoformat()
    history = now - timedelta(hours=1)
    future = (now + timedelta(hours=1)).isoformat()
    calls = []
    if case in {"ambiguous-alias", "duplicate-active-name"}:
        with db_session() as connection:
            if case == "ambiguous-alias":
                connection.execute("INSERT INTO servers (server_id, server_name) VALUES ('outside-vpn-auto', 'Group A')")
            else:
                connection.execute(
                    "UPDATE logical_server_members SET member_runtime_name = 'Group A after' WHERE member_id = 'alpha-before'",
                )

    class Operations:
        def request_group_health_refresh(self, target, *, timeout_ms):
            calls.append(target)
            assert timeout_ms == 1000
            effective = f"{target} after"
            snapshot = {
                "ok": True, "logical_runtime_target": target, "effective_member_runtime_identity": effective,
                "observed_at": checked_at, "members": [
                    {"runtime_identity": effective, "status": "healthy", "latency_ms": 0, "checked_at": checked_at},
                ],
            }
            if target == "Group B":
                snapshot.update(checked_at=checked_at, observed_at=history.isoformat())
                snapshot["members"].append({
                    "runtime_identity": "Group B before", "status": "healthy", "latency_ms": 24,
                    "checked_at": history.isoformat(),
                })
            if target == "Group A":
                if case == "wrong-target":
                    snapshot["logical_runtime_target"] = "Group B"
                elif case == "missing-target":
                    snapshot.pop("logical_runtime_target")
                elif case == "wrong-member":
                    snapshot["members"][0]["runtime_identity"] = "Group B after"
                elif case == "truthy-status":
                    snapshot["ok"] = 1
                elif case == "bound-failure":
                    snapshot.update(ok=False, members=[], effective_member_runtime_identity=None,
                                    probe_outcome="timeout", error_code="RUNTIME_LOGICAL_GROUP_PROBE_FAILED")
                elif case == "bound-partial":
                    snapshot.update(ok=False, probe_outcome="transport_error", error_code="PARTIAL_HEALTH_OBSERVATION")
                    snapshot["members"][0].update(status="failed", latency_ms=None)
                elif case == "failed-success-outcome":
                    snapshot.update(ok=False, probe_outcome="success")
                elif case == "success-refusal-outcome":
                    snapshot["probe_outcome"] = "timeout"
                elif case == "success-error-code":
                    snapshot.update(probe_outcome="success", error_code="RUNTIME_LOGICAL_GROUP_PROBE_FAILED")
                elif case == "invalid-outcome":
                    snapshot.update(ok=False, probe_outcome="other")
                elif case in {"bool-latency", "out-of-range-latency"}:
                    snapshot["members"][0]["latency_ms"] = False if case == "bool-latency" else 65536
                elif case in {"invalid-member-time", "future-member-time"}:
                    snapshot["members"][0]["checked_at"] = "not-a-timestamp" if case == "invalid-member-time" else future
                elif case == "invalid-group-time":
                    snapshot["observed_at"] = "not-a-timestamp"
                elif case == "future-group-time":
                    snapshot["checked_at"] = future
                elif case == "stale-checked-group-time":
                    snapshot["checked_at"] = history.isoformat()
                elif case == "stale-observed-group-time":
                    snapshot["observed_at"] = history.isoformat()
                elif case == "invalid-secondary-group-time":
                    snapshot.update(checked_at=checked_at, observed_at=[])
                elif case == "future-secondary-group-time":
                    snapshot.update(checked_at=checked_at, observed_at=future)
                elif case == "history-only":
                    snapshot["members"][0]["checked_at"] = history.isoformat()
                    snapshot["members"].append({
                        "runtime_identity": "Group A before", "status": "failed", "latency_ms": None,
                        "checked_at": history.isoformat(),
                    })
                elif case == "unknown-only":
                    snapshot["members"][0].update(status="unknown", latency_ms=None, checked_at=None)
                elif case == "all-failed":
                    snapshot["members"][0].update(status="failed", latency_ms=None)
                    snapshot["members"].append({
                        "runtime_identity": "Group A before", "status": "failed", "latency_ms": None,
                        "checked_at": checked_at,
                    })
                elif case == "late-alias":
                    with db_session() as connection:
                        connection.execute("INSERT INTO servers (server_id, server_name) VALUES ('late-owner', 'Group A')")
                elif case == "target-drift":
                    with db_session() as connection:
                        connection.execute("UPDATE servers SET server_name='Renamed' WHERE server_id='alpha'")
            return snapshot

    monkeypatch.setattr(vpn_runtime_control, "runtime_adapter_operations", lambda _: Operations())
    controller = VpnRuntimeController({"adapter_id": "test", "capabilities": [RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH]})
    result = controller.full_health_refresh(timeout_ms=1000)
    all_failed = case == "all-failed"
    assert result["supported"] is True and result["ok"] is all_failed and result["logical_servers"] == 2
    first, second = result["results"]
    assert (first["logical_server_id"], second["logical_server_id"]) == ("alpha", "beta")
    assert first["ok"] is all_failed and second["ok"] is True and second["imported"] == 2
    assert calls == (["Group B"] if case == "ambiguous-alias" else ["Group A", "Group B"])
    evidence = _recovery_evidence()
    assert evidence["active"] == {"alpha": "alpha-after" if all_failed else "alpha-before", "beta": "beta-after"}
    role = RUNTIME_ROLE_VPN_DATAPLANE
    groups = {("beta", role): "success"}
    members = {("beta", "beta-after", role): ("healthy", 0), ("beta", "beta-before", role): ("healthy", 24)}
    events = {"beta"}
    if all_failed:
        assert first["imported"] == 2
        groups[("alpha", role)] = "success"
        members[("alpha", "alpha-after", role)] = ("failed", None)
        members[("alpha", "alpha-before", role)] = ("failed", None)
        events.add("alpha")
    elif case in {"bound-failure", "bound-partial"}:
        assert first["member_id"] is None and first["member_runtime_name"] is None
        groups[("alpha", role)] = "timeout" if case == "bound-failure" else "transport_error"
        events.add("alpha")
        if case == "bound-partial":
            members[("alpha", "alpha-after", role)] = ("failed", None)
    else:
        assert first["error_code"] == "RUNTIME_INVALID_HEALTH_REFRESH"
    assert evidence["group"] == groups and evidence["member"] == members and evidence["events"] == events
    with db_session() as connection:
        persisted_history = connection.execute(
            """SELECT checked_at FROM logical_server_member_health
               WHERE logical_server_id = ? AND member_id = ? AND provider_role = ?""",
            ("beta", "beta-before", role),
        ).fetchone()
        persisted_group = connection.execute(
            """SELECT checked_at FROM logical_server_group_probe_outcome
               WHERE logical_server_id = ? AND provider_role = ?""",
            ("beta", role),
        ).fetchone()
    assert persisted_history["checked_at"] == history.strftime("%Y-%m-%d %H:%M:%S")
    assert persisted_group["checked_at"] == now.strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize("payload", [
    pytest.param([0], id="non-object"),
    pytest.param({}, id="empty"),
    pytest.param({"Group B after": 0}, id="foreign-member"),
    pytest.param({"Group A after": False, "other": 19}, id="bool-and-foreign"),
    pytest.param({"Group A after": "37"}, id="string"),
    pytest.param({"Group A after": -1}, id="negative"),
    pytest.param({"Group A after": 65536}, id="out-of-range"),
])
def test_runtime_recovery_refresh_rejects_unmeasured_response_despite_fresh_history(monkeypatch, tmp_path: Path, payload) -> None:
    from fwrouter_api.adapters import mihomo
    from fwrouter_api.services import vpn_runtime_control

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_recovery_targets()
    calls = []
    old_history = datetime.now(timezone.utc) - timedelta(days=1)

    class InertClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, *, headers, params):
            assert url in {"http://adapter.invalid/group/Group%20A/delay", "http://adapter.invalid/group/Group%20B/delay"}
            assert headers == {} and params["timeout"] == 1000
            label = "Group A" if "Group%20A" in url else "Group B"
            calls.append(("delay", label))
            request = mihomo.httpx.Request("GET", url, params=params)
            return mihomo.httpx.Response(200, request=request, json=payload if label == "Group A" else {"Group B after": 0})

    def readback(label):
        calls.append(("readback", label))
        beta = label == "Group B"
        history = (old_history if beta else datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        members = [
            {"runtime_identity": f"{label} after", "status": "healthy", "checked_at": history,
             "latency_ms": 0 if beta else 37},
        ]
        if beta:
            members.append({
                "runtime_identity": "Group B before", "status": "healthy", "checked_at": history, "latency_ms": 24,
            })
        return {
            "ok": True, "logical_runtime_target": label, "effective_member_runtime_identity": f"{label} after",
            "observed_at": history, "members": members,
        }

    adapter = mihomo.MihomoHttpAdapter(base_url="http://adapter.invalid", config_path=tmp_path / "none")
    monkeypatch.setattr(mihomo.httpx, "Client", InertClient)
    monkeypatch.setattr(adapter, "_headers", lambda: {})
    monkeypatch.setattr(adapter, "get_logical_group_state", readback)
    monkeypatch.setattr(vpn_runtime_control, "runtime_adapter_operations", lambda _: adapter)
    controller = VpnRuntimeController({"adapter_id": "mihomo", "capabilities": [RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH]})

    result = controller.full_health_refresh(timeout_ms=1000)
    assert result["ok"] is False and result["results"][0]["error_code"] == "RUNTIME_INVALID_HEALTH_REFRESH"
    assert result["results"][1]["ok"] is True and result["results"][1]["imported"] == 2
    expected = [("delay", "Group A")]
    if isinstance(payload, dict):
        expected.append(("readback", "Group A"))
    assert calls == [*expected, ("delay", "Group B"), ("readback", "Group B")]
    assert _recovery_evidence() == {
        "group": {("beta", RUNTIME_ROLE_VPN_DATAPLANE): "success"},
        "member": {
            ("beta", "beta-after", RUNTIME_ROLE_VPN_DATAPLANE): ("healthy", 0),
            ("beta", "beta-before", RUNTIME_ROLE_VPN_DATAPLANE): ("healthy", 24),
        },
        "active": {"alpha": "alpha-before", "beta": "beta-after"}, "events": {"beta"},
    }
    with db_session() as connection:
        member_times = dict(connection.execute(
            """SELECT member_id, checked_at FROM logical_server_member_health
               WHERE logical_server_id = ? AND provider_role = ?""",
            ("beta", RUNTIME_ROLE_VPN_DATAPLANE),
        ))
        group_time = connection.execute(
            """SELECT checked_at FROM logical_server_group_probe_outcome
               WHERE logical_server_id = ? AND provider_role = ?""",
            ("beta", RUNTIME_ROLE_VPN_DATAPLANE),
        ).fetchone()["checked_at"]
    old_time = old_history.strftime("%Y-%m-%d %H:%M:%S")
    assert group_time > old_time
    assert member_times == {"beta-after": group_time, "beta-before": old_time}

    legacy_same_value = adapter.probe_logical_group("Group B", timeout_ms=1000)
    assert legacy_same_value["ok"] is True
    assert [(item["latency_ms"], item["checked_at"]) for item in legacy_same_value["members"]] == [
        (0, old_history.isoformat()), (24, old_history.isoformat()),
    ]
    assert calls[-2:] == [("delay", "Group B"), ("readback", "Group B")]

    legacy = adapter.probe_logical_group("Group A", timeout_ms=1000)
    assert legacy["ok"] is True and legacy["members"][0]["latency_ms"] == 37
    assert calls[-2:] == [("delay", "Group A"), ("readback", "Group A")]


def test_runtime_controller_does_not_report_unconfirmed_apply_as_failover(monkeypatch) -> None:
    controller = MihomoVpnRuntimeController(vpn_adapter={"adapter_id": "mihomo", "ready": True})
    state = {"active_target_id": "server-old", "failover_supported": True}
    controller.get_state = lambda: state
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": False,
            "applied": True,
            "selection_outcome": "unconfirmed",
            "active_before": "server-old",
            "selected_server_id": "server-new",
            "active_after": None,
        },
    )

    result = controller.failover(
        apply=True, reason="degraded", update_ping_state=False,
        candidate_limit=5, timeout_ms=1000,
    )

    assert result["ok"] is False
    assert result["applied"] is False
    assert result["action"] == "none"
    assert result["selection_outcome"] == "unconfirmed"

    initial = controller.initial_select(
        apply=True, reason="startup", update_ping_state=False,
        candidate_limit=5, timeout_ms=1000,
    )
    assert initial["ok"] is False
    assert initial["applied"] is False
    assert initial["action"] == "none"
    assert initial["selection_outcome"] == "unconfirmed"

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": True,
            "applied": False,
            "selection_outcome": "selected",
            "active_before": "server-old",
            "selected_server_id": "server-new",
            "active_after": "server-new",
        },
    )
    contradictory = controller.failover(
        apply=True, reason="degraded", update_ping_state=False,
        candidate_limit=5, timeout_ms=1000,
    )
    assert contradictory["ok"] is False
    assert contradictory["applied"] is False
    assert contradictory["action"] == "none"


def test_mihomo_controller_uses_structural_target_validity_not_health(monkeypatch) -> None:
    controller = MihomoVpnRuntimeController(vpn_adapter={"adapter_id": "mihomo", "ready": True})
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {
            "server_mode": "auto",
            "active_auto_server_id": "srv-current",
            "active_auto_target_valid": True,
            "active_auto_server_valid": False,
            "mihomo_runtime_state": "running",
        },
    )

    state = controller.get_state()

    assert state["active_target_id"] == "srv-current"
    assert state["active_target_valid"] is True
    assert state["selector_state"]["active_auto_server_valid"] is False


def test_runtime_controller_preserves_confirmed_selector_noop(monkeypatch) -> None:
    controller = MihomoVpnRuntimeController(vpn_adapter={"adapter_id": "mihomo", "ready": True})
    state = {"active_target_id": "server-current", "failover_supported": True}
    controller.get_state = lambda: state
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": True,
            "applied": False,
            "selection_outcome": "noop",
            "noop": True,
            "active_before": "server-current",
            "selected_server_id": "server-current",
            "active_after": "server-current",
        },
    )

    result = controller.failover(
        apply=True, reason="degraded", update_ping_state=False,
        candidate_limit=5, timeout_ms=1000,
    )

    assert result["ok"] is True
    assert result["applied"] is False
    assert result["action"] == "noop"
    assert result["selection_outcome"] == "noop"


def test_runtime_registry_resolves_active_adapter_by_role(monkeypatch) -> None:
    from fwrouter_api.services import runtime_adapters

    fake_operations = object()
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="low",
            capabilities=frozenset(),
            priority=0,
            replacement_targets=frozenset({"low-target"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "low",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "fake"},
            },
        )
    )
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="high",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=100,
            replacement_targets=frozenset({"high-target"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "high",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "fake"},
            },
            operations_factory=lambda adapter: fake_operations,
        )
    )

    adapter = active_runtime_adapter(RUNTIME_ROLE_VPN_DATAPLANE)

    assert adapter["adapter_id"] == "high"
    assert adapter["capabilities"] == [RUNTIME_CAPABILITY_HEALTH]
    assert runtime_adapter_operations(adapter) is fake_operations
    assert runtime_role_for_replacement_target("high-target") == RUNTIME_ROLE_VPN_DATAPLANE


def test_runtime_registry_empty_role_does_not_resolve_any_adapter(monkeypatch) -> None:
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])

    def forbidden(*_args, **_kwargs):
        raise AssertionError("unscoped role must not call another role's adapter")

    for role, adapter_id in (("role-a", "a"), ("role-b", "b")):
        register_runtime_adapter(RuntimeAdapterRegistration(
            role=role, adapter_id=adapter_id, capabilities=frozenset(), priority=1,
            replacement_targets=frozenset(), resolver=forbidden, operations_factory=forbidden))
    assert len(registered_runtime_adapters()) == 2
    assert [item.adapter_id for item in registered_runtime_adapters(" ROLE-A ")] == ["a"]
    assert runtime_adapter_operations({"adapter_id": "a"}) is None
    for role in (None, "", "   "):
        adapter, registration = runtime_adapters.active_runtime_adapter_selection(role)
        assert registration is None and adapter["adapter_id"] == "none"
        assert runtime_adapter_operations({"role": role, "adapter_id": "a"}) is None


@pytest.mark.parametrize("value", ["health", {"health": True}, {"health", None}, ["health", 3], ["health", ""], ["health", "  "]])
def test_runtime_capability_normalizer_rejects_ambiguous_values(value) -> None:
    from fwrouter_api.services.runtime_adapters import declared_runtime_capabilities

    assert declared_runtime_capabilities(value) is None


def test_runtime_capability_normalizer_accepts_declared_collection_types() -> None:
    from fwrouter_api.services.runtime_adapters import declared_runtime_capabilities

    for value in (["health", "list_servers"], ("health", "list_servers"),
                  {"health", "list_servers"}, frozenset({"health", "list_servers"})):
        assert declared_runtime_capabilities(value) == frozenset({"health", "list_servers"})


def test_only_registration_normalizes_runtime_capability_names() -> None:
    from fwrouter_api.services.runtime_adapters import runtime_capabilities

    for raw in (" HEALTH ", "Health", "health "):
        assert RUNTIME_CAPABILITY_HEALTH not in runtime_capabilities({"capabilities": [raw]})
    assert runtime_capabilities({"capabilities": ["health"]}) == {RUNTIME_CAPABILITY_HEALTH}


def test_runtime_registration_rejects_malformed_capabilities_without_replacing_prior(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    prior = RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="safe", capabilities=frozenset({"health"}),
        priority=1, replacement_targets=frozenset(), resolver=lambda: None,
    )
    register_runtime_adapter(prior)
    installed = registered_runtime_adapters()[0]
    for malformed in ({"health": True}, "health", {"health", None}, ["health", 1], ["health", " "]):
        with pytest.raises(ValueError):
            register_runtime_adapter(replace(prior, capabilities=malformed))
        assert runtime_adapters._RUNTIME_ADAPTER_REGISTRY == [prior]
        assert registered_runtime_adapters()[0] is installed


def test_runtime_registry_allows_role_implementation_switch(monkeypatch) -> None:
    from dataclasses import replace

    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="runtime-a",
            capabilities=frozenset(),
            priority=0,
            replacement_targets=frozenset({"vpn"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "runtime-a",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "a"},
            },
        )
    )
    assert active_runtime_adapter(RUNTIME_ROLE_VPN_DATAPLANE)["adapter_id"] == "runtime-a"

    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="runtime-b",
            capabilities=frozenset(),
            priority=50,
            replacement_targets=frozenset({"vpn"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "runtime-b",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "b"},
            },
        )
    )

    assert active_runtime_adapter(RUNTIME_ROLE_VPN_DATAPLANE)["adapter_id"] == "runtime-b"

    registry = runtime_adapters._RUNTIME_ADAPTER_REGISTRY
    prior_a, prior_b = registry
    calls = []
    operations = object()

    def resolve_a():
        calls.append("resolver")
        return {"lifecycle_mode": "external", "ready": True, "source": {"kind": "replacement"}}

    def operations_for_a(adapter):
        assert adapter["source"] == {"kind": "replacement"}
        calls.append("factory")
        return operations

    replacement = replace(
        prior_a,
        role=f" {RUNTIME_ROLE_VPN_DATAPLANE.upper()} ",
        adapter_id=" Runtime-A ",
        priority=75,
        capabilities=frozenset({f" {RUNTIME_CAPABILITY_HEALTH.upper()} "}),
        replacement_targets=frozenset({" Replacement-VPN "}),
        resolver=resolve_a,
        operations_factory=operations_for_a,
    )
    register_runtime_adapter(replacement)

    assert runtime_adapters._RUNTIME_ADAPTER_REGISTRY is registry
    assert len(registry) == 2 and registry[0] is prior_b and registry[1] is not prior_a
    assert calls == []
    adapter, selected = runtime_adapters.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    assert selected is registry[1]
    assert adapter["role"] == RUNTIME_ROLE_VPN_DATAPLANE
    assert adapter["adapter_id"] == "runtime-a" and adapter["registry_priority"] == 75
    assert adapter["capabilities"] == [RUNTIME_CAPABILITY_HEALTH]
    assert runtime_role_for_replacement_target("replacement-vpn") == RUNTIME_ROLE_VPN_DATAPLANE
    assert calls == ["resolver"]
    assert runtime_adapter_operations(adapter, registration=selected) is operations
    assert calls == ["resolver", "factory"]

    with pytest.raises(ValueError):
        register_runtime_adapter(replace(replacement, priority="not-an-integer"))

    assert runtime_adapters._RUNTIME_ADAPTER_REGISTRY is registry
    assert len(registry) == 2 and registry[0] is prior_b and registry[1] is selected
    assert calls == ["resolver", "factory"]
    active_after, selected_after = runtime_adapters.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    assert active_after == adapter and selected_after is selected
    assert runtime_adapter_operations(active_after, registration=selected_after) is operations
    assert calls == ["resolver", "factory", "resolver", "factory"]


def test_stale_registration_with_same_id_cannot_create_operations(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    old = RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="same", capabilities=frozenset(), priority=1,
        replacement_targets=frozenset(), resolver=lambda: {"source": {"kind": "old"}},
        operations_factory=lambda _adapter: calls.append("old") or object(),
    )
    register_runtime_adapter(old)
    adapter, selected = runtime_adapters.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    assert selected is not None
    register_runtime_adapter(replace(old))
    replacement = registered_runtime_adapters()[0]
    assert replacement == selected and replacement is not selected
    assert runtime_adapter_operations(adapter, registration=selected) is None
    assert calls == []


def test_active_runtime_with_operations_uses_one_exact_registration(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    operations = object()

    def factory(adapter):
        calls.append(("factory", adapter["source"]))
        return operations

    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="active", capabilities=frozenset(), priority=1,
        replacement_targets=frozenset(), resolver=lambda: calls.append(("resolver",)) or {"source": {"owner": "a"}},
        operations_factory=factory,
    ))
    adapter, resolved = runtime_adapters.active_runtime_with_operations(RUNTIME_ROLE_VPN_DATAPLANE)
    assert adapter["adapter_id"] == "active" and resolved is operations
    assert calls == [("resolver",), ("factory", {"owner": "a"})]

    stale = runtime_adapters._RUNTIME_ADAPTER_REGISTRY[0]
    calls.clear()

    def replace_in_factory(_adapter):
        runtime_adapters.register_runtime_adapter(replace(stale, resolver=lambda: {"owner": "b"}))
        return operations

    register_runtime_adapter(replace(stale, operations_factory=replace_in_factory))
    _, result = runtime_adapters.active_runtime_with_operations(RUNTIME_ROLE_VPN_DATAPLANE)
    assert result is None
    assert calls == [("resolver",)]


def test_absent_runtime_does_not_bind_to_reserved_none_id(monkeypatch) -> None:
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="none", capabilities=frozenset(), priority=1,
        replacement_targets=frozenset(), resolver=lambda: None,
        operations_factory=lambda _: pytest.fail("unselected registration must not supply operations"),
    ))
    adapter, operations = runtime_adapters.active_runtime_with_operations(RUNTIME_ROLE_VPN_DATAPLANE)
    assert adapter["adapter_id"] == "none" and operations is None
    assert runtime_adapter_operations(adapter) is None


def test_runtime_adapter_exposes_external_explicit_client_replacement(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "xray",
            "location": "ip",
            "address": "127.0.0.1:18080",
            "endpoints": {
                "controller_url": "http://127.0.0.1:18080/api",
            },
        }
    )

    adapter = active_explicit_client_runtime_adapter()

    assert adapter["role"] == "explicit_client_runtime"
    assert adapter["adapter_id"] == "external_explicit_client_runtime"
    assert adapter["lifecycle_mode"] == "external"
    assert adapter["ready"] is True
    assert adapter["source"]["connection_id"] == "connection-a"
    assert adapter["source"]["runtime_type"] == "provider-a"


def test_external_vpn_module_rejects_duplicate_active_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "External VPN A",
            "connection_type": "external_vpn_module",
            "runtime_type": "generic",
            "replacement_target": "mihomo",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
        }
    )

    try:
        upsert_external_connection_record(
            {
                "connection_id": "connection-b",
                "system_id": "connection-b",
                "label": "External VPN B",
                "connection_type": "external_vpn_module",
                "runtime_type": "generic",
                "replacement_target": "mihomo",
                "endpoints": {
                    "tcp_redir_port": "17080",
                    "udp_tproxy_port": "17081",
                },
            }
        )
    except ExternalConnectionValidationError as exc:
        assert exc.code == "EXTERNAL_VPN_MODULE_TARGET_CONFLICT"
    else:  # pragma: no cover - defensive
        raise AssertionError("duplicate external VPN module target must be rejected")


def test_external_vpn_modules_allow_disabled_duplicate_and_different_targets(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    first = upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "shared-vpn",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
        }
    )
    disabled_duplicate = upsert_external_connection_record(
        {
            "connection_id": "connection-b",
            "system_id": "shared-vpn",
            "label": "Connection B",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "enabled": False,
            "endpoints": {
                "tcp_redir_port": "17080",
                "udp_tproxy_port": "17081",
            },
        }
    )
    different_target = upsert_external_connection_record(
        {
            "connection_id": "connection-c",
            "system_id": "shared-vpn",
            "label": "Connection C",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "xray",
            "endpoints": {
                "controller_url": "http://127.0.0.1:18080/api",
            },
        }
    )

    assert first["connection_id"] == "connection-a"
    assert disabled_duplicate["connection_id"] == "connection-b"
    assert disabled_duplicate["enabled"] is False
    assert different_target["connection_id"] == "connection-c"


@pytest.mark.parametrize("entry", ["failover", "initial_select"])
@pytest.mark.parametrize(
    "apply, active, reply, action, outcome, previous, selected",
    [
        pytest.param(
            True, None,
            {"ok": False, "selection_outcome": " Deferred ", "error_code": "VPN_AUTO_SELECTION_STALE"},
            "deferred", "deferred", None, None, id="deferred-without-fence",
        ),
        pytest.param(
            True, "before-state",
            {"ok": True, "selection_outcome": " Selected ", "applied": True,
             "active_before": "prior", "active_after": "actual", "selected_server_id": "candidate"},
            "switch_vpn_auto", "selected", "prior", "actual", id="selected-priority",
        ),
        pytest.param(
            True, "prior",
            {"ok": True, "selection_outcome": "noop", "applied": False,
             "selected_server_id": "prior", "noop_reason": "already-active"},
            "noop", "noop", "prior", "prior", id="noop-fallback",
        ),
        pytest.param(
            True, "prior",
            {"ok": True, "selection_outcome": "selected", "applied": 1, "active_after": "next"},
            "none", "selected", "prior", "next", id="one-is-not-true",
        ),
        pytest.param(
            True, "prior",
            {"ok": True, "selection_outcome": "noop", "applied": 0, "active_after": "prior"},
            "none", "noop", "prior", "prior", id="zero-is-not-false",
        ),
        pytest.param(
            False, "prior",
            {"ok": True, "selected_server_id": "prior", "applied": False},
            "noop", "noop", "prior", "prior", id="dry-same",
        ),
        pytest.param(
            False, "prior",
            {"ok": True, "selected_server_id": "next", "applied": False},
            "dry_run_only", None, "prior", "next", id="dry-different",
        ),
        pytest.param(
            False, "prior",
            {"ok": True, "selection_outcome": "not_applied", "applied": False,
             "active_before": "prior", "active_after": "prior", "selected_server_id": "next"},
            "dry_run_only", "not_applied", "prior", "next", id="dry-different-unchanged-active",
        ),
        pytest.param(
            False, "prior",
            {"ok": True, "selection_outcome": "candidate", "applied": False,
             "active_before": "prior", "active_after": "prior", "selected_server_id": "next"},
            "dry_run_only", "candidate", "prior", "next", id="dry-provider-candidate",
        ),
        pytest.param(
            False, "prior",
            {"ok": True, "selection_outcome": "noop", "noop": True, "applied": False,
             "active_before": "prior", "active_after": "prior", "selected_server_id": "alias"},
            "noop", "noop", "prior", "prior", id="dry-explicit-noop",
        ),
        pytest.param(
            False, "prior",
            {"ok": False, "selection_outcome": "not_applied", "applied": False,
             "active_before": "prior", "active_after": "prior", "selected_server_id": None},
            "dry_run_only", "not_applied", "prior", "prior", id="dry-no-candidate",
        ),
    ],
)
def test_mihomo_watchdog_selection_contract(
    monkeypatch, entry, apply, active, reply, action, outcome, previous, selected,
):
    from fwrouter_api.services import vpn_runtime_control as runtime

    controller = runtime.MihomoVpnRuntimeController(vpn_adapter={"adapter_id": "mihomo"})
    if action == "deferred":
        fence = {"expected_selection_revision": -1, "expected_active_server_id": None}
    else:
        controller.selection_revision_snapshot = 17
        controller.selection_active_snapshot = "db-at-capture"
        controller.selection_runtime_target_snapshot = "target-at-capture"
        controller.selection_runtime_target_snapshot_valid = False
        fence = {
            "expected_selection_revision": 17,
            "expected_active_server_id": "db-at-capture",
            "expected_runtime_target": "target-at-capture",
            "expected_runtime_target_valid": False,
        }

    before = {"active_target_id": active}
    after = {"active_target_id": "readback"}
    states = iter((before, after))
    events = []
    raw = dict(reply)

    def get_state():
        events.append("get_state")
        return next(states)

    def select(**kwargs):
        events.append("selector")
        assert kwargs == {
            "apply": apply,
            "reason": f"watchdog_{entry}:signal",
            "check_on_demand": True,
            "update_ping_state": not apply,
            "on_demand_limit": 7,
            "timeout_ms": 830,
            "exclude_active": entry == "failover" or active is not None,
            "post_check": True,
            "origin": "watchdog",
            **fence,
        }
        for key in ("apply", "check_on_demand", "update_ping_state", "exclude_active", "post_check"):
            assert type(kwargs[key]) is bool
        if "expected_runtime_target_valid" in fence:
            assert kwargs["expected_runtime_target_valid"] is False
        return raw

    monkeypatch.setattr(controller, "get_state", get_state)
    monkeypatch.setattr(runtime, "select_vpn_auto_server", select)
    result = getattr(controller, entry)(
        apply=apply, reason="signal", update_ping_state=not apply, candidate_limit=7, timeout_ms=830,
    )

    assert before == {"active_target_id": active} and after == {"active_target_id": "readback"}
    assert result["selector"] is raw
    assert raw == reply
    if "applied" in reply:
        assert type(raw["applied"]) is type(reply["applied"])
    if action == "deferred":
        assert events == ["get_state", "selector"]
        assert result == {
            "ok": False, "deferred": True, "applied": False, "action": "deferred",
            "selection_outcome": "deferred", "error_code": "VPN_AUTO_SELECTION_STALE",
            "selector": reply, "runtime_state": before,
        }
        assert result["ok"] is False and result["deferred"] is True and result["applied"] is False
        assert result["runtime_state"] is before
        return

    assert events == ["get_state", "selector", "get_state"]
    assert result["runtime_state"] is after
    expected_ok = action != "none" if apply else reply["ok"]
    assert result["ok"] is expected_ok
    assert result["applied"] is (action == "switch_vpn_auto")
    assert result["noop"] is (action == "noop")
    assert result == {
        "ok": expected_ok, "applied": action == "switch_vpn_auto",
        "action": action, "selection_outcome": outcome, "noop": action == "noop",
        "noop_reason": reply.get("noop_reason"), "reason": "signal",
        "previous_target_id": previous, "selected_target_id": selected,
        "selector": reply, "runtime_state": after,
    }


def test_external_owner_resolution_keeps_replacement_targets_separate(monkeypatch):
    from fwrouter_api.services import external_connections_registry, external_vpn

    def row(connection_id, system_id, target, tcp, udp=None, **extra):
        endpoints = {"tcp_redir_port": tcp, **extra}
        if udp is not None:
            endpoints["udp_tproxy_port"] = udp
        return {
            "connection_type": "external_vpn_module",
            "connection_id": connection_id,
            "system_id": system_id,
            "replacement_target": target,
            "endpoints": endpoints,
        }

    other = row("Link.Other", "Node.Other", "synthetic", 14001, 14002)
    records = [
        row("Link.Hidden", "Node.Visible", "mihomo", 11001, 11002),
        row("Link.Partial", "Node.Partial", "synthetic", 12001),
        row("Link.Unassigned", "Node.Unassigned", "", 12501, 12502),
        row(
            "Link.Main", "Node.Main", "mihomo", 13001, 13002,
            full_tcp_redir_port=13003, full_udp_tproxy_port=13004,
        ),
        other,
        row("Link.Later", "Node.Later", "mihomo", 15001, 15002),
    ]
    cache = {}
    lookups = []
    probes = []

    def registry(*, enabled_only):
        assert enabled_only is True
        return records

    def ready(module):
        assert "healthcheck_url" not in module["endpoints"]
        probes.append(module["redir_port"])
        return True

    def cached(key, *, ttl_seconds, loader):
        lookups.append((key, ttl_seconds))
        if key not in cache:
            cache[key] = loader()
        return cache[key]

    monkeypatch.setattr(external_connections_registry, "list_external_connections", registry)
    settings = {"system_visibility": {"link-hidden": False}}
    monkeypatch.setattr(external_vpn, "_load_display_settings", lambda: settings)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", ready)
    monkeypatch.setattr(external_vpn, "get_live_probe_cache", cached)

    def owner(module):
        return (
            module["connection_id"], module["system_id"], module["replacement_target"],
            module["redir_port"], module["tproxy_port"],
            module["full_vpn_redir_port"], module["full_vpn_tproxy_port"],
        )

    resolve = external_vpn.active_external_vpn_module_for_replacement_target
    assert resolve("  ") is None
    assert owner(resolve(" Synthetic ")) == (
        "link-other", "node-other", "synthetic", 14001, 14002, 14001, 14002,
    )
    main = ("link-main", "node-main", "mihomo", 13001, 13002, 13003, 13004)
    assert owner(resolve(" Mihomo ")) == main
    skip = external_vpn.external_vpn_mihomo_reconcile_skip()
    assert skip["skipped"] is True
    assert skip["reconcile_action"] == "none"
    assert skip["reconcile_reason"] == "external_vpn_module_owns_vpn_egress"
    assert owner(skip["external_vpn_module"]) == main

    records = [other]
    cache.clear()
    assert external_vpn.external_vpn_mihomo_reconcile_skip() is None
    assert probes == [14001, 13001]
    assert lookups == [
        ("external_vpn.active_module.synthetic", 2.0),
        ("external_vpn.active_module.mihomo", 2.0),
        ("external_vpn.active_module.mihomo", 2.0),
        ("external_vpn.active_module.mihomo", 2.0),
    ]


def test_external_runtime_ownership_preserves_connection_and_role_boundaries(monkeypatch) -> None:
    from fwrouter_api.services import external_connections_registry, external_vpn, runtime_adapters

    vpn_key, explicit_key = "link-vpn01", "link-xray01"
    vpn, explicit = [
        {
            "connection_type": "external_vpn_module",
            "system_id": "Shared.Edge",
            "connection_id": connection_id,
            "replacement_target": target,
            "endpoints": endpoints,
        }
        for connection_id, target, endpoints in (
            (" Link...VPN+01 ", "mihomo", {"tcp_redir_port": 16080, "udp_tproxy_port": 16081}),
            ("Link:Xray+01", "xray", {"controller_url": "https://example.invalid/controller"}),
        )
    ]

    def registry(*, enabled_only):
        assert enabled_only is True
        return [vpn, explicit]

    def ready(module):
        assert module["connection_id"] == vpn_key
        return True

    visibility = {"shared-edge": False}
    for owner in (external_vpn, runtime_adapters):
        monkeypatch.setattr(owner, "_load_display_settings", lambda: {"system_visibility": visibility})
        monkeypatch.setattr(owner, "get_live_probe_cache", lambda key, *, ttl_seconds, loader: loader())
    monkeypatch.setattr(external_connections_registry, "list_external_connections", registry)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", ready)
    monkeypatch.setattr(runtime_adapters, "get_module_state", lambda module_name: None)

    def owners():
        return active_vpn_dataplane_adapter(), active_explicit_client_runtime_adapter()

    def expect_managed(adapter, module):
        assert adapter["adapter_id"] == module
        assert adapter["lifecycle_mode"] == "managed"
        assert adapter["ready"] is False

    dataplane, clients = owners()
    assert dataplane["adapter_id"] == "external_vpn_module"
    assert clients["adapter_id"] == "external_explicit_client_runtime"
    assert dataplane["role"] == RUNTIME_ROLE_VPN_DATAPLANE
    assert clients["role"] == runtime_adapters.RUNTIME_ROLE_EXPLICIT_CLIENT
    assert dataplane["capabilities"] == [runtime_adapters.RUNTIME_CAPABILITY_TRANSPARENT_PROXY]
    assert clients["capabilities"] == [runtime_adapters.RUNTIME_CAPABILITY_EXPLICIT_CLIENTS]
    assert dataplane["source"]["connection_id"] == vpn_key
    assert clients["source"]["connection_id"] == explicit_key
    assert dataplane["contour"]["redir_port"] == 16080
    assert dataplane["contour"]["tproxy_port"] == 16081
    assert clients["contour"] is None
    for adapter in (dataplane, clients):
        assert adapter["source"]["system_id"] == "shared-edge"
        assert adapter["lifecycle_mode"] == "external"
        assert adapter["ready"] is True
        assert runtime_adapter_operations(adapter) is None

    visibility[vpn_key] = False
    dataplane, clients = owners()
    expect_managed(dataplane, "mihomo")
    assert clients["source"]["connection_id"] == explicit_key

    del visibility[vpn_key]
    visibility[explicit_key] = False
    dataplane, clients = owners()
    assert dataplane["source"]["connection_id"] == vpn_key
    expect_managed(clients, "xray")

    del visibility[explicit_key]
    explicit["endpoints"] = dict(vpn["endpoints"])
    expect_managed(active_explicit_client_runtime_adapter(), "xray")
    explicit["endpoints"] = {"healthcheck_url": "https://example.invalid/health"}
    assert active_explicit_client_runtime_adapter()["source"]["connection_id"] == explicit_key

    # Legacy stored values are read differently by the two resolvers.
    visibility.update({vpn_key: 0, explicit_key: 0})
    dataplane, clients = owners()
    assert dataplane["source"]["connection_id"] == vpn_key
    expect_managed(clients, "xray")


_MIHOMO_OWNER_KEY = "external_vpn.active_module.mihomo"
_XRAY_OWNER_KEY = "runtime_adapters.external_explicit_client_runtime"


def _freshness_fixture(monkeypatch, tmp_path: Path):
    from fwrouter_api.services import apply_orchestrator_handler_common, external_vpn, live_probe_cache
    from fwrouter_api.services import modules

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(live_probe_cache, "monotonic", lambda: 100.0)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", lambda module: True)
    managed = {"managed_reconcile": True}
    monkeypatch.setattr(
        apply_orchestrator_handler_common, "reconcile_mihomo_runtime", lambda **kwargs: managed,
    )

    def reconcile():
        return apply_orchestrator_handler_common._reconcile_vpn_runtime_for_apply({}, job_id="pytest")

    return reconcile, managed, live_probe_cache


def _external_row_for_freshness(target: str) -> dict:
    return {
        "connection_id": "external-owner",
        "system_id": "external-runtime",
        "label": "Synthetic external owner",
        "connection_type": "external_vpn_module",
        "runtime_type": "generic",
        "replacement_target": target,
        "endpoints": (
            {"controller_url": "http://127.0.0.1:18080/api"}
            if target == "xray" else {"tcp_redir_port": "16080", "udp_tproxy_port": "16081"}
        ),
    }


def test_external_owner_cache_follows_committed_registry_changes(monkeypatch, tmp_path: Path):
    from fwrouter_api.services import events, external_connections_registry as registry

    reconcile, managed, cache = _freshness_fixture(monkeypatch, tmp_path)
    peek = cache.peek_live_probe_cache_with_expiry
    neighbor_key = "external_vpn.active_module.mihomo-other"
    neighbor = cache.get_live_probe_cache(neighbor_key, ttl_seconds=2.0, loader=lambda: {"other": True})
    assert reconcile() is managed
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "xray"
    assert peek(_MIHOMO_OWNER_KEY) == (None, 102.0)
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)

    mihomo = _external_row_for_freshness("mihomo")
    assert registry.upsert_external_connection_record(mihomo)["replacement_target"] == "mihomo"
    assert peek(_MIHOMO_OWNER_KEY) is None
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)
    assert reconcile()["external_vpn_module"]["connection_id"] == "external-owner"
    cached_mihomo = peek(_MIHOMO_OWNER_KEY)
    assert cached_mihomo is not None and cached_mihomo[0]["tproxy_port"] == 16081

    registry.upsert_external_connection_record(mihomo)
    registry.mark_external_connection_seen("external-owner")
    assert peek(_MIHOMO_OWNER_KEY)[0] is cached_mihomo[0]

    xray = _external_row_for_freshness("xray")

    def fail_audit(**kwargs):
        raise RuntimeError("synthetic audit failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(events, "write_audit_event", fail_audit)
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            registry.upsert_external_connection_record(xray)
    assert registry.get_external_connection("external-owner")["replacement_target"] == "mihomo"
    assert peek(_MIHOMO_OWNER_KEY)[0] is cached_mihomo[0]
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)

    registry.upsert_external_connection_record(xray)
    assert peek(_MIHOMO_OWNER_KEY) is None
    assert peek(_XRAY_OWNER_KEY) is None
    assert reconcile() is managed
    assert active_explicit_client_runtime_adapter()["source"]["connection_id"] == "external-owner"

    registry.upsert_external_connection_record({**xray, "enabled": False})
    assert peek(_XRAY_OWNER_KEY) is None
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "xray"
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)

    registry.upsert_external_connection_record(xray)
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "external_explicit_client_runtime"
    assert registry.delete_external_connection_record("external-owner") is True
    assert peek(_XRAY_OWNER_KEY) is None
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "xray"
    assert peek(_MIHOMO_OWNER_KEY) == (None, 102.0)
    assert peek(neighbor_key)[0] is neighbor


@pytest.mark.parametrize("legacy_zero", [False, True], ids=["visibility", "legacy-zero"])
def test_mihomo_owner_cache_follows_committed_visibility(monkeypatch, tmp_path: Path, legacy_zero):
    from fwrouter_api.services import external_connections_registry as registry
    from fwrouter_api.services import ui_client_list_settings as settings

    reconcile, managed, cache = _freshness_fixture(monkeypatch, tmp_path)
    peek = cache.peek_live_probe_cache_with_expiry
    registry.upsert_external_connection_record(_external_row_for_freshness("mihomo"))
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "xray"
    if legacy_zero:
        with db_session() as connection:
            connection.execute(
                "INSERT INTO settings (key, value_json) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (settings.SETTINGS_KEY, '{"system_visibility":{"external-owner":0}}'),
            )
    assert reconcile()["external_vpn_module"]["connection_id"] == "external-owner"
    cached_owner = peek(_MIHOMO_OWNER_KEY)[0]

    def forbid_registry_read(*args, **kwargs):
        pytest.fail("unrelated visibility settings must not query the registry")

    with monkeypatch.context() as scoped:
        scoped.setattr(registry, "_list_external_connections", forbid_registry_read)
        settings.save_display_settings_delta(
            {"hidden_subject_ids": ["other-subject"]}, update_fields={"hidden_subject_ids"},
        )
    assert peek(_MIHOMO_OWNER_KEY)[0] is cached_owner

    if legacy_zero:
        hidden = {"system_visibility": {"external-owner": False}}
        result = settings.save_display_settings_delta(hidden, update_fields=set(hidden))
        assert result["changed"] is False
        assert peek(_MIHOMO_OWNER_KEY)[0] is cached_owner
        with_sibling = {**hidden, "show_internal_vless": True}
        result = settings.save_display_settings_delta(with_sibling, update_fields=set(with_sibling))
    else:
        result = settings.save_visibility_update(
            "system_visibility", {"system_id": "external-owner", "visible": False}, {"external-owner"},
        )
    assert result["changed"] is True
    assert peek(_MIHOMO_OWNER_KEY) is None
    assert reconcile() is managed
    assert peek(_MIHOMO_OWNER_KEY) == (None, 102.0)
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)

    settings.merge_external_visibility_delta({"external-owner": True})
    assert peek(_MIHOMO_OWNER_KEY) == (None, 102.0)  # setdefault preserves an explicit hide
    if legacy_zero:
        settings.merge_external_visibility_delta({"external-owner": None})
    else:
        settings.save_visibility_update(
            "system_visibility", {"system_id": "external-owner", "visible": True}, {"external-owner"},
        )
    assert peek(_MIHOMO_OWNER_KEY) is None
    assert reconcile()["external_vpn_module"]["connection_id"] == "external-owner"
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)


def test_xray_owner_cache_follows_committed_visibility(monkeypatch, tmp_path: Path):
    from fwrouter_api.services import ui_client_list_settings as settings

    reconcile, managed, cache = _freshness_fixture(monkeypatch, tmp_path)
    peek = cache.peek_live_probe_cache_with_expiry
    upsert_external_connection_record(_external_row_for_freshness("xray"))
    assert reconcile() is managed
    assert active_explicit_client_runtime_adapter()["source"]["connection_id"] == "external-owner"

    settings.save_visibility_update(
        "system_visibility", {"system_id": "external-owner", "visible": False}, {"external-owner"},
    )
    assert peek(_XRAY_OWNER_KEY) is None
    assert active_explicit_client_runtime_adapter()["adapter_id"] == "xray"
    assert peek(_XRAY_OWNER_KEY) == (None, 102.0)

    settings.save_visibility_update(
        "system_visibility", {"system_id": "external-owner", "visible": True}, {"external-owner"},
    )
    assert peek(_XRAY_OWNER_KEY) is None
    assert active_explicit_client_runtime_adapter()["source"]["connection_id"] == "external-owner"
    assert peek(_MIHOMO_OWNER_KEY) == (None, 102.0)


def test_runtime_contract_version_and_descriptor_are_fenced(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as runtime

    monkeypatch.setattr(runtime, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    operations = object()
    registration = RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="instance-a",
        capabilities=frozenset({"health"}), priority=1, replacement_targets=frozenset(),
        resolver=lambda: {"source": {"kind": "external", "connection_id": "a"}},
        operations_factory=lambda adapter: calls.append(adapter["source"]["connection_id"]) or operations,
    )
    register_runtime_adapter(registration)
    installed = registered_runtime_adapters()[0]
    for version in (0, 2, "1", True, None):
        with pytest.raises(ValueError, match="contract version"):
            register_runtime_adapter(replace(registration, contract_version=version))
        assert registered_runtime_adapters()[0] is installed
    adapter, selected = runtime.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    assert adapter["contract_version"] == 1
    assert runtime_adapter_operations(adapter, registration=selected) is operations
    for changes in ({"contract_version": 2}, {"contract_version": True},
                    {"capabilities": ["health", "apply_server"]}, {"capabilities": "health"}):
        assert runtime_adapter_operations({**adapter, **changes}, registration=selected) is None
    assert calls == ["a"]


def test_empty_runtime_capabilities_do_not_accept_malformed_descriptors(monkeypatch) -> None:
    from fwrouter_api.services import runtime_adapters as runtime

    monkeypatch.setattr(runtime, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    operations = object()
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="empty",
        capabilities=frozenset(), priority=1, replacement_targets=frozenset(),
        resolver=lambda: {"source": {"kind": "managed", "module": "empty"}},
        operations_factory=lambda adapter: calls.append(adapter) or operations,
    ))
    adapter, selected = runtime.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    for malformed in (None, "health", {}, [None]):
        assert runtime_adapter_operations({**adapter, "capabilities": malformed}, registration=selected) is None
    assert calls == []
    assert runtime_adapter_operations(adapter, registration=selected) is operations
    assert calls == [adapter]


@pytest.mark.parametrize("version", [2, "1", True, None])
def test_incompatible_resolver_version_blocks_fallback_and_operations(monkeypatch, version) -> None:
    from fwrouter_api.services import runtime_adapters as runtime

    monkeypatch.setattr(runtime, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    for adapter_id, priority, resolver in (
        ("primary", 2, lambda: calls.append("primary") or {"contract_version": version}),
        ("fallback", 1, lambda: calls.append("fallback") or {}),
    ):
        register_runtime_adapter(RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id=adapter_id, priority=priority,
            capabilities=frozenset({"health"}), replacement_targets=frozenset(),
            resolver=resolver, operations_factory=lambda _: calls.append("factory"),
        ))
    adapter, operations = runtime.active_runtime_with_operations(RUNTIME_ROLE_VPN_DATAPLANE)
    assert adapter["adapter_id"] == "none"
    assert adapter["reason"] == "runtime_adapter_contract_incompatible"
    assert operations is None
    assert calls == ["primary"]


@pytest.mark.parametrize("result", [None, {"contract_version": 1}])
def test_registration_changed_during_resolution_blocks_stale_owner_and_fallback(monkeypatch, result) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as runtime

    monkeypatch.setattr(runtime, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []

    def resolve():
        calls.append("primary")
        register_runtime_adapter(replace(primary, resolver=lambda: calls.append("replacement") or {}))
        return result

    primary = RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="primary", priority=2,
        capabilities=frozenset({"health"}), replacement_targets=frozenset(),
        resolver=resolve, operations_factory=lambda _: calls.append("factory"),
    )
    register_runtime_adapter(primary)
    register_runtime_adapter(replace(primary, adapter_id="fallback", priority=1,
                                     resolver=lambda: calls.append("fallback") or {}))
    adapter, operations = runtime.active_runtime_with_operations(RUNTIME_ROLE_VPN_DATAPLANE)
    assert adapter["adapter_id"] == "none"
    assert adapter["reason"] == "runtime_adapter_registration_changed"
    assert operations is None
    assert calls == ["primary"]


@pytest.mark.parametrize("descriptor", [{}, {"contract_version": 1, "capabilities": ["untrusted"]}])
def test_compatible_resolver_uses_registration_capabilities(monkeypatch, descriptor) -> None:
    from fwrouter_api.services import runtime_adapters as runtime

    monkeypatch.setattr(runtime, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="primary", priority=1,
        capabilities=frozenset({"health"}), replacement_targets=frozenset(),
        resolver=lambda: descriptor,
    ))
    adapter, registration = runtime.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)
    assert registration is not None
    assert adapter["contract_version"] == 1
    assert adapter["capabilities"] == ["health"]


@pytest.mark.usefixtures("provider_catalog")
def test_discovery_is_pure_and_scoped_by_family(monkeypatch, mesh_ingress):
    from fwrouter_api.services import runtime_adapters, adapter_catalog
    from fwrouter_api.adapters.registry import AdapterContractError, AdapterManifest, AdapterRegistry

    def unexpected(*args, **kwargs):
        pytest.fail("discovery cannot open an instance")

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", registered_runtime_adapters())
    monkeypatch.setattr(runtime_adapters, "db_session", unexpected)
    monkeypatch.setattr("fwrouter_api.db.connection.db_session", unexpected)
    register_runtime_adapter(RuntimeAdapterRegistration(
        role="probe", adapter_id="vless", capabilities=frozenset({"health"}), priority=5,
        replacement_targets=frozenset(), resolver=unexpected, operations_factory=unexpected,
    ))
    registry = adapter_catalog.discover_adapter_registry()
    entries = registry.discover()
    keys = [(item.family, item.adapter_id) for item in entries]
    assert keys == sorted(set(keys))
    for key in (("runtime.probe", "vless"), ("protocol", "vless"), ("metrics", "standard_http_v1"),
                ("subscription", "clash_yaml"), ("provider", "example"),
                ("external.client", "xray"), ("external.ingress", "mesh")):
        assert key in keys
    assert registry.select("protocol", "vless", requires=("parse_uri",)).contract_version == 1
    assert registry.select("runtime.probe", "vless", requires=("health",)).required == frozenset()
    with pytest.raises(AdapterContractError, match="CAPABILITY_UNAVAILABLE"):
        registry.select("runtime.probe", "vless", requires=("parse_uri",))
    with pytest.raises(AdapterContractError, match="NOT_REGISTERED"):
        registry.select("provider", "vless")
    with pytest.raises(AdapterContractError, match="ID_DUPLICATE"):
        AdapterRegistry((*entries, entries[0]))
    for item in entries:
        wire = json.loads(json.dumps(item.to_dict()))
        assert set(wire) == {"family", "adapter_id", "contract_version", "required", "optional"}
        assert AdapterManifest.from_dict(wire) == item
        wire["required"].append("write")
        assert "write" not in item.required


@pytest.mark.parametrize("change", [
    {"contract_version": True}, {"contract_version": 1.0}, {"contract_version": 2},
    {"contract_version": "1"}, {"entrypoint": "private-value"}, {"database": "private-value"},
    {"adapter_id": "../private-value"}, {"required": "parse"}, {"optional": {"write": True}},
    {"optional": ["parse"]}, {"required": ["parse", "parse"]}, {"required": ["parse", None]},
])
def test_untrusted_manifests_fail_without_echoing_input(change):
    from fwrouter_api.adapters.registry import AdapterContractError, AdapterManifest
    wire = {"family": "subscription", "adapter_id": "simple", "contract_version": 1,
            "required": ["parse"], "optional": []}
    with pytest.raises(AdapterContractError) as error:
        AdapterManifest.from_dict({**wire, **change})
    assert "private-value" not in str(error.value)


def test_requirements_and_ownership_changes_block_the_factory_result(monkeypatch):
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as registry

    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []

    def factory(adapter):
        calls.append(adapter["adapter_id"])
        register_runtime_adapter(replace(owner, adapter_id="preferred", priority=3))
        return object()

    owner = RuntimeAdapterRegistration(
        role="probe", adapter_id="selected", capabilities=frozenset({"health"}), priority=1,
        replacement_targets=frozenset({"probe"}), resolver=lambda: {"ready": True}, operations_factory=factory,
    )
    register_runtime_adapter(owner)
    adapter, selected = registry.active_runtime_adapter_selection("probe")
    assert runtime_adapter_operations(adapter, registration=selected, requires=("write",)) is None
    assert not calls
    assert runtime_adapter_operations(adapter, registration=selected, requires=("health",)) is None
    assert calls == ["selected"]
    with pytest.raises(ValueError, match="TARGET_CONFLICT"):
        register_runtime_adapter(replace(owner, role="different"))
    assert runtime_role_for_replacement_target("probe") == "probe"


@pytest.mark.parametrize("descriptor", [[], "bad", {"ready": 1}, {"role": "other"}, {"adapter_id": "other"}])
def test_invalid_resolver_cannot_claim_another_adapter_or_fall_back(monkeypatch, descriptor):
    from fwrouter_api.services import runtime_adapters as registry
    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [])
    for name, priority, resolve in [("primary", 2, lambda: descriptor),
                                    ("fallback", 1, lambda: pytest.fail("unsafe fallback"))]:
        register_runtime_adapter(RuntimeAdapterRegistration(
            role="probe", adapter_id=name, capabilities=frozenset(), priority=priority,
            replacement_targets=frozenset(), resolver=resolve,
        ))
    adapter, selected = registry.active_runtime_adapter_selection("probe")
    assert selected is None and adapter["reason"] == "runtime_adapter_descriptor_invalid"


def test_runtime_adapter_resolver_failure_fails_closed_at_registry_boundary(monkeypatch):
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])

    def broken_resolver():
        raise RuntimeError("optional runtime unavailable")

    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id="broken-optional-runtime",
        capabilities=frozenset(),
        priority=1,
        replacement_targets=frozenset(),
        resolver=broken_resolver,
    ))

    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id="fallback",
        capabilities=frozenset(),
        priority=0,
        replacement_targets=frozenset(),
        resolver=lambda: pytest.fail("A failed resolver cannot transfer ownership"),
    ))

    adapter, selected = runtime_adapters.active_runtime_adapter_selection(RUNTIME_ROLE_VPN_DATAPLANE)

    assert selected is None
    assert adapter["adapter_id"] == "none"
    assert adapter["ready"] is False
    assert adapter["reason"] == "runtime_adapter_resolution_failed"

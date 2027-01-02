from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env

from pathlib import Path
import pytest

from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.services.subject_policy import get_subject_with_effective_state
from fwrouter_api.services.subject_policy import resolve_effective_vpn_target
from fwrouter_api.services.custom_servers import VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
from fwrouter_api.services.subject_server_override_codec import decode_target, encode_target
from fwrouter_api.services.subject_taxonomy import explicit_external_client_subject_allows_virtual_vpn_auto




def _seed_subject(subject_id: str, *, desired_mode: str = "global") -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                applied_mode,
                runtime_state,
                is_active
            )
            VALUES (?, 'lan', ?, ?, ?, ?, 'active', 1)
            """,
            (subject_id, subject_id, subject_id, desired_mode, desired_mode),
        )
        connection.execute(
            """
            INSERT INTO subject_lan (
                subject_id,
                mac_address,
                ip_address,
                hostname,
                dhcp_hostname
            )
            VALUES (?, 'aa:bb:cc:dd:ee:ff', '192.168.10.4', ?, 'pytest')
            """,
            (subject_id, subject_id),
        )


def _seed_server(server_id: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state,
                raw_json
            )
            VALUES (?, ?, 'provider', 'active', '{}')
            """,
            (server_id, server_id),
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                global_list
            )
            VALUES (?, 1, 1)
            """,
            (server_id,),
        )


def _seed_routing_state(
    *,
    desired_mode: str,
    selective_default: str = "direct",
    server_mode: str = "auto",
    desired_fixed_server_id: str | None = None,
    applied_fixed_server_id: str | None = None,
    active_auto_server_id: str | None = None,
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                desired_fixed_server_id,
                applied_fixed_server_id,
                active_auto_server_id,
                apply_state
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'clean')
            ON CONFLICT(id) DO UPDATE SET
                desired_mode = excluded.desired_mode,
                applied_mode = excluded.applied_mode,
                selective_default = excluded.selective_default,
                server_mode = excluded.server_mode,
                desired_fixed_server_id = excluded.desired_fixed_server_id,
                applied_fixed_server_id = excluded.applied_fixed_server_id,
                active_auto_server_id = excluded.active_auto_server_id,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                desired_mode,
                desired_mode,
                selective_default,
                server_mode,
                desired_fixed_server_id,
                applied_fixed_server_id,
                active_auto_server_id,
            ),
        )


def _seed_user_override(subject_id: str, *, override_mode: str, ttl_hours: int) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_user_overrides (
                subject_id,
                override_mode,
                override_until,
                created_by
            )
            VALUES (
                ?,
                ?,
                datetime('now', ?),
                'pytest'
            )
            ON CONFLICT(subject_id) DO UPDATE SET
                override_mode = excluded.override_mode,
                override_until = excluded.override_until,
                created_by = excluded.created_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (subject_id, override_mode, f"{ttl_hours:+d} hours"),
        )


def _seed_server_override(subject_id: str, *, server_id: str, ttl_hours: int) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (
                ?,
                ?,
                datetime('now', ?),
                'pending'
            )
            ON CONFLICT(subject_id) DO UPDATE SET
                selected_server_id = excluded.selected_server_id,
                selected_until = excluded.selected_until,
                apply_state = 'pending',
                updated_at = CURRENT_TIMESTAMP
            """,
            (subject_id, server_id, f"{ttl_hours:+d} hours"),
        )


def test_effective_summaries_follow_emergency_direct_and_reentry(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from fwrouter_api.services import provider_recovery, scoped_egress, subject_policy

    subjects = [
        {"subject_id": key, "subject_type": kind, "desired_mode": mode, "is_active": True}
        for key, kind, mode in (
            ("user", "lan", "global"),
            ("selective", "lan", "selective"),
            ("forced", "explicit_external_client", "enabled"),
            ("direct", "lan", "direct"),
            ("disabled", "lan", "disabled"),
            ("core", "fwrouter", "direct"),
        )
    ]
    routing = {
        "desired_mode": "selective", "selective_default": "direct", "server_mode": "auto",
        "desired_fixed_server_id": None, "applied_fixed_server_id": None, "active_auto_server_id": "auto-a",
    }
    inputs = {"runtime_enforcement": {"supported_modes": {"vpn": True}}, "bypass_state": {"enabled": False}}
    emergency = Mock(return_value=None)
    monkeypatch.setattr(provider_recovery, "emergency_override", emergency)
    monkeypatch.setattr(subject_policy, "_routing_snapshot", lambda: routing)
    monkeypatch.setattr(subject_policy, "list_subjects", lambda **kwargs: subjects)
    monkeypatch.setattr(subject_policy, "_load_active_user_overrides", lambda ids: {"user": {"override_mode": "vpn"}})
    overrides = {"user": {"selected_server_id": "user-a"}, "selective": {"selected_server_id": "selective-a"}}
    monkeypatch.setattr(subject_policy, "_load_active_server_overrides", lambda ids: overrides)
    monkeypatch.setattr(scoped_egress, "_load_explicit_client_runtime_bindings", lambda *args: {})

    def snapshot():
        emergency.reset_mock()
        summaries = subject_policy.list_subjects_effective_summaries(**inputs)
        emergency.assert_called_once_with()
        full = subject_policy.list_subjects_with_effective_state(**inputs)
        states = {item["subject_id"]: item["effective_state"] for item in summaries}
        for item in full:
            short = states[item["subject_id"]]
            assert short == {key: item["effective_state"][key] for key in short}
        return states

    before = snapshot()
    assert before["user"]["effective_mode"] == "vpn"
    assert before["user"]["mode_source"] == "user_override"
    assert before["user"]["vpn_target_id"] == "user-a"
    assert before["selective"]["capture_mode"] == "selective"
    assert before["selective"]["selected_server_id"] == "selective-a"
    assert before["forced"]["effective_mode"] == "forced_vpn"
    assert before["forced"]["selected_server_id"] == "auto-a"
    assert before["forced"]["vpn_target_id"] == "vpn-global"

    emergency.return_value = {"provider_managed": True, "emergency_direct": True}
    during = snapshot()
    for key in ("user", "selective", "forced"):
        state = during[key]
        assert state["effective_mode"] == state["capture_mode"] == state["dataplane_path"] == "direct"
        assert state["mode_source"] == state["capture_mode_source"] == "emergency_direct"
        assert state["selected_server_id"] is None
        assert state["vpn_target_id"] is None
        assert state["vpn_target_source"] is None
        assert state["selected_server_source"] == "direct"
    for key in ("user", "selective"):
        assert during[key]["scoped_runtime"]["status"] == "pending_not_vpn_path"
    assert during["core"]["selected_server_source"] == "fwrouter_direct_safe"
    assert during["direct"]["mode_source"] == "admin_locked"
    assert during["disabled"]["dataplane_path"] == "blocked"
    for key in ("core", "disabled", "direct"):
        assert during[key] == before[key]

    emergency.return_value = None
    assert snapshot() == before
    subjects.clear()
    emergency.reset_mock()
    assert subject_policy.list_subjects_effective_summaries(**inputs) == []
    emergency.assert_not_called()


def test_selective_default_is_capture_fallback_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-selective-direct", desired_mode="selective")
    _seed_routing_state(desired_mode="selective", selective_default="direct")

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-selective-direct")
    assert subject is not None
    state = subject["effective_state"]
    assert state["capture_mode"] == "selective"
    assert state["selective_default"] == "direct"
    assert state["vpn_target_id"] is None
    assert state["vpn_target_source"] is None
    assert state["selected_server_source"] == "direct"


def test_explicit_virtual_vpn_auto_is_distinct_from_inherited_global_fixed() -> None:
    routing = {
        "server_mode": "fixed",
        "desired_fixed_server_id": "server-fixed",
        "applied_fixed_server_id": "server-fixed",
        "active_auto_server_id": "server-auto",
    }
    explicit = resolve_effective_vpn_target(
        "vpn",
        subject_type="explicit_external_client",
        subject_server_override={"selected_server_id": VIRTUAL_XRAY_VPN_AUTO_SERVER_ID},
        routing=routing,
        runtime_enforcement={"supported_modes": {"vpn": True}},
    )
    inherited = resolve_effective_vpn_target(
        "vpn",
        subject_type="explicit_external_client",
        subject_server_override=None,
        routing=routing,
        runtime_enforcement={"supported_modes": {"vpn": True}},
    )
    assert explicit["selected_server_id"] == VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
    assert explicit["selected_server_source"] == "subject_override"
    assert inherited["selected_server_id"] == "server-fixed"
    assert inherited["selected_server_source"] == "global_fixed"


def test_virtual_override_codec_never_infers_from_legacy_null_and_requires_xray_contract() -> None:
    assert encode_target(VIRTUAL_XRAY_VPN_AUTO_SERVER_ID) == ("vpn_auto", None)
    assert decode_target({"selected_server_id": None, "selected_target_kind": "server"}) is None
    assert decode_target({"selected_server_id": None, "selected_target_kind": "vpn_auto"}) == VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
    assert explicit_external_client_subject_allows_virtual_vpn_auto("explicit_external_client", "xray") is True
    assert explicit_external_client_subject_allows_virtual_vpn_auto("xray", "xray") is False
    assert explicit_external_client_subject_allows_virtual_vpn_auto("explicit_external_client", "unknown") is False
    assert explicit_external_client_subject_allows_virtual_vpn_auto("lan", "xray") is False


@pytest.mark.parametrize("subject_type", ["lan", "docker", "host"])
def test_virtual_vpn_auto_request_rejects_non_xray_subject_types(subject_type: str) -> None:
    from fwrouter_api.services.apply_orchestrator_commits import _validate_subject_server_override_request

    result = _validate_subject_server_override_request(
        {"subject_type": subject_type, "implementation_kind": "xray"},
        VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
    )
    assert result is not None
    assert result["code"] in {"SUBJECT_TYPE_NOT_SUPPORTED", "SERVER_OVERRIDE_VPN_AUTO_XRAY_ONLY"}


def test_virtual_vpn_auto_request_rejects_unknown_explicit_xray_implementation() -> None:
    from fwrouter_api.services.apply_orchestrator_commits import _validate_subject_server_override_request

    result = _validate_subject_server_override_request(
        {"subject_type": "explicit_external_client", "implementation_kind": "future-xray-engine"},
        VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
    )
    assert result is not None
    assert result["code"] == "SERVER_OVERRIDE_VPN_AUTO_XRAY_ONLY"


def test_virtual_vpn_auto_request_rejects_noncanonical_subject_type() -> None:
    from fwrouter_api.services.apply_orchestrator_commits import _validate_subject_server_override_request

    result = _validate_subject_server_override_request(
        {"subject_type": "xray", "implementation_kind": "xray"},
        VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
    )
    assert result["code"] == "SERVER_OVERRIDE_VPN_AUTO_XRAY_ONLY"


@pytest.mark.parametrize(
    "binding,expected_status",
    [
        (None, "pending_unresolved_subject_match"),
        ({"status": "applied", "selected_server_id": "wrong-server"}, "pending_unresolved_subject_match"),
        ({"status": "applied", "selected_server_id": "vpn-global"}, "applied"),
    ],
)
def test_virtual_handoff_readback_requires_matching_applied_native_binding(
    monkeypatch: pytest.MonkeyPatch,
    binding: dict[str, str] | None,
    expected_status: str,
) -> None:
    from fwrouter_api.services import scoped_egress

    monkeypatch.setattr(
        scoped_egress,
        "_load_explicit_client_runtime_bindings",
        lambda *_args: {"xray:scoped": binding} if binding else {},
    )
    result = scoped_egress.build_scoped_subject_runtime(
        {
            "subject_id": "xray:scoped",
            "subject_type": "explicit_external_client",
            "implementation_kind": "xray",
            "is_active": True,
        },
        dataplane_path="vpn",
        selected_server_id=VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
        selected_server_source="subject_override",
        vpn_target_id=VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
        vpn_target_source="subject_override",
        server_override={"selected_server_id": VIRTUAL_XRAY_VPN_AUTO_SERVER_ID},
        vpn_supported=True,
        bypass_enabled=False,
    )
    assert result["status"] == expected_status
    assert result["applied"] is (expected_status == "applied")


def test_selective_default_vpn_keeps_vpn_bound_and_no_server_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-selective-vpn", desired_mode="selective")
    _seed_routing_state(desired_mode="selective", selective_default="vpn")

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-selective-vpn")
    assert subject is not None
    state = subject["effective_state"]
    assert state["capture_mode"] == "selective"
    assert state["selective_default"] == "vpn"
    assert state["vpn_target_id"] is None
    assert state["vpn_target_source"] is None
    assert state["selected_server_source"] == "vpn"


def test_subject_read_model_keeps_selective_when_global_mode_is_direct(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-scoped-selective", desired_mode="selective")
    _seed_routing_state(desired_mode="direct", selective_default="direct")

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-scoped-selective")
    assert subject is not None
    state = subject["effective_state"]
    assert state["effective_mode"] == "selective"
    assert state["dataplane_path"] == "selective"
    assert state["selected_server_source"] == "direct"


def test_scoped_selective_not_demoted_when_global_selective_contract_is_degraded(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-scoped-selective-degraded-global", desired_mode="selective")
    _seed_routing_state(desired_mode="direct", selective_default="direct")

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "missing_runtime_requirements": ["dnsmasq_domain_selective_contract_not_ready"],
        },
    )

    subject = get_subject_with_effective_state("lan-scoped-selective-degraded-global")
    assert subject is not None
    state = subject["effective_state"]
    assert state["effective_mode"] == "selective"
    assert state["dataplane_path"] == "selective"
    assert state["selected_server_source"] == "direct"
    assert state["runtime_enforcement"]["supported_modes"]["selective"] is False
    assert state["scoped_runtime"]["status"] == "applied"
    assert state["scoped_runtime"]["resolution_reason"] == "subject_selective_runtime_materialized"


def test_vpn_target_priority_prefers_subject_override_over_global_fixed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-vpn-priority", desired_mode="vpn")
    _seed_server("server-fixed")
    _seed_server("server-user")
    _seed_routing_state(
        desired_mode="vpn",
        server_mode="fixed",
        desired_fixed_server_id="server-fixed",
        applied_fixed_server_id="server-fixed",
    )
    _seed_server_override("lan-vpn-priority", server_id="server-user", ttl_hours=24)

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-vpn-priority")
    assert subject is not None
    state = subject["effective_state"]
    assert state["capture_mode"] == "vpn"
    assert state["vpn_target_id"] == "server-user"
    assert state["vpn_target_source"] == "subject_override"
    assert state["selected_server_source"] == "subject_override"


def test_fixed_routing_uses_logical_server_identity_not_member(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-fixed-logical", desired_mode="vpn")
    _seed_server("logical-alpha")
    _seed_routing_state(
        desired_mode="vpn",
        server_mode="fixed",
        desired_fixed_server_id="logical-alpha",
        applied_fixed_server_id="logical-alpha",
    )
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO logical_server_topology (logical_server_id, topology_kind, selection_policy, active_member_id)
            VALUES ('logical-alpha', 'structured_profile', 'source_defined', 'member-b')
            """
        )
        connection.execute(
            """
            INSERT INTO logical_server_members (logical_server_id, member_id, member_runtime_name, member_config_json, transport_fingerprint, member_order)
            VALUES
              ('logical-alpha', 'member-a', 'Logical Alpha :: member-a', '{}', 'a', 0),
              ('logical-alpha', 'member-b', 'Logical Alpha :: member-b', '{}', 'b', 1)
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-fixed-logical")
    assert subject is not None
    state = subject["effective_state"]
    assert state["vpn_target_id"] == "logical-alpha"
    assert state["selected_server_id"] == "logical-alpha"
    assert state["selected_server_id"] != "member-b"
    assert state["vpn_target_source"] == "global_fixed"


def test_selective_subject_server_override_sets_vpn_target_without_full_vpn(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-selective-server", desired_mode="global")
    _seed_server("server-user")
    _seed_routing_state(desired_mode="selective", selective_default="direct")
    _seed_server_override("lan-selective-server", server_id="server-user", ttl_hours=24)

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-selective-server")
    assert subject is not None
    state = subject["effective_state"]
    assert state["capture_mode"] == "selective"
    assert state["dataplane_path"] == "selective"
    assert state["vpn_target_id"] == "server-user"
    assert state["vpn_target_source"] == "subject_override"
    assert state["selected_server_id"] == "server-user"
    assert state["selected_server_source"] == "subject_override"
    assert state["selective_default"] == "direct"


def test_expired_user_mode_override_is_ignored(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-user-expired", desired_mode="global")
    _seed_routing_state(desired_mode="direct")
    _seed_user_override("lan-user-expired", override_mode="vpn", ttl_hours=-1)
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT override_until, datetime(override_until) < CURRENT_TIMESTAMP AS expired
            FROM subject_user_overrides
            WHERE subject_id = ?
            """,
            ("lan-user-expired",),
        ).fetchone()
    assert row is not None
    assert row["override_until"]
    assert row["expired"] == 1

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-user-expired")
    assert subject is not None
    state = subject["effective_state"]
    assert state["capture_mode"] == "direct"
    assert state["mode_source"] == "global"


def test_expired_subject_server_override_is_ignored(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-server-expired", desired_mode="vpn")
    _seed_routing_state(desired_mode="vpn")
    _seed_server("server-old")
    _seed_server_override("lan-server-expired", server_id="server-old", ttl_hours=-1)
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT selected_until, datetime(selected_until) < CURRENT_TIMESTAMP AS expired
            FROM subject_server_overrides
            WHERE subject_id = ?
            """,
            ("lan-server-expired",),
        ).fetchone()
    assert row is not None
    assert row["selected_until"]
    assert row["expired"] == 1

    monkeypatch.setattr(
        "fwrouter_api.services.subject_policy._default_subject_runtime_enforcement",
        lambda **kwargs: {"supported_modes": {"direct": True, "selective": True, "vpn": True}},
    )

    subject = get_subject_with_effective_state("lan-server-expired")
    assert subject is not None
    state = subject["effective_state"]
    assert state["vpn_target_id"] == "vpn-global"
    assert state["vpn_target_source"] == "vpn_auto"


@pytest.mark.parametrize("kind", ["lan", "external_network_client"])
def test_user_modes_require_global_ingress_and_preserve_validation_order(kind):
    from fwrouter_api.services.apply_orchestrator import _validate_subject_user_mode

    subject = {"subject_type": kind, "desired_mode": "global"}
    for mode in ("direct", "selective", "vpn"):
        assert _validate_subject_user_mode(subject, mode) is None
    for locked in ("disabled", "direct", None):
        subject["desired_mode"] = locked
        assert _validate_subject_user_mode(subject, "vpn")["code"] == "SUBJECT_MODE_ADMIN_LOCKED"
        assert _validate_subject_user_mode(subject, "disabled")["code"] == "SUBJECT_MODE_INVALID"


@pytest.mark.parametrize("kind", ["explicit_external_client"])
def test_explicit_mode_validation_preserves_xray_and_other_provider_boundaries(kind):
    from fwrouter_api.services.apply_orchestrator import _validate_subject_admin_mode, _validate_subject_user_mode

    subject = {"subject_type": kind, "desired_mode": "enabled", "implementation_kind": "xray"}
    assert _validate_subject_user_mode(subject, "vpn")["code"] == "SUBJECT_MODE_FORBIDDEN"
    for mode in ("enabled", "vpn", "disabled"):
        assert _validate_subject_admin_mode(subject, mode) is None
    for mode in ("direct", "selective"):
        assert _validate_subject_admin_mode(subject, mode)["code"] == "SUBJECT_MODE_UNSUPPORTED"
    if kind == "explicit_external_client":
        subject["implementation_kind"] = "provider-a"
        assert _validate_subject_admin_mode(subject, "direct") is None
        assert _validate_subject_user_mode(subject, "vpn")["code"] == "SUBJECT_MODE_FORBIDDEN"


@pytest.mark.parametrize("reject_event", [False, True])
def test_override_expiry_uses_one_cutoff_and_commits_events_with_deletions(monkeypatch, tmp_path, reject_event):
    import json
    import sqlite3
    from contextlib import contextmanager

    from fwrouter_api.core.config import get_settings
    from fwrouter_api.services import subject_policy

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("fixed")
    _seed_subject("lan:later")
    _seed_subject("lan:expired")
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
               stable_key, desired_mode, runtime_state, is_active)
               VALUES ('xr:expired', 'explicit_external_client', 'vless_client', 'xray',
                       'xr:expired', 'enabled', 'active', 1)"""
        )
        connection.execute(
            """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until) VALUES
               ('lan:expired', 'vpn', '2026-01-01 00:00:00'), ('lan:later', 'direct', '2026-01-01 00:00:01')"""
        )
        connection.execute(
            """INSERT INTO subject_server_overrides
               (subject_id, selected_target_kind, selected_server_id, selected_until) VALUES
               ('xr:expired', 'vpn_auto', NULL, '2026-01-01 00:00:00'),
               ('lan:later', 'server', 'fixed', '2026-01-01 00:00:01')"""
        )

    @contextmanager
    def expiry_session():
        with db_session() as connection:
            ticks = iter(["2026-01-01 00:00:00"])
            connection.create_function("current_timestamp", 0, lambda: next(ticks, "2026-01-01 00:00:02"))
            if reject_event:
                connection.execute(
                    """CREATE TEMP TRIGGER reject_expiry BEFORE INSERT ON main.operational_logs
                       WHEN NEW.event_type = 'subject_server_override_expired'
                       BEGIN SELECT RAISE(ABORT, 'expiry refused'); END"""
                )
            yield connection

    monkeypatch.setattr(subject_policy, "db_session", expiry_session)
    path = get_settings().paths.operational_events_path

    def snapshot():
        with db_session() as connection:
            users = {r[0] for r in connection.execute("SELECT subject_id FROM subject_user_overrides")}
            servers = {r[0] for r in connection.execute("SELECT subject_id FROM subject_server_overrides")}
            logs = {r[0]: r[1] for r in connection.execute(
                "SELECT event_id, subject_id FROM operational_logs WHERE event_type IN "
                "('subject_server_override_expired', 'subject_user_override_expired')"
            )}
        lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        mirrored = {r["event_id"]: r["subject_id"] for r in lines if r["event_type"] in {
            "subject_server_override_expired", "subject_user_override_expired",
        }}
        assert mirrored == logs
        return users, servers, logs

    before = snapshot()
    preview = subject_policy.expire_subject_overrides()
    assert preview["expired_user_overrides_count"] == preview["expired_server_overrides_count"] == 1
    assert preview["expired_server_overrides"][0]["selected_server_id"] == VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
    assert snapshot() == before
    if reject_event:
        with pytest.raises(sqlite3.IntegrityError, match="expiry refused"):
            subject_policy.expire_subject_overrides(dry_run=False)
        assert snapshot() == before
        return

    result = subject_policy.expire_subject_overrides(dry_run=False)
    assert result == {**preview, "dry_run": False}
    users, servers, logs = snapshot()
    assert users == servers == {"lan:later"}
    assert sorted(logs.values()) == ["lan:expired", "xr:expired"]
    repeated = subject_policy.expire_subject_overrides(dry_run=False)
    assert repeated["expired_user_overrides_count"] == repeated["expired_server_overrides_count"] == 0
    assert snapshot() == (users, servers, logs)


@pytest.mark.parametrize("failure", ["commit", "mirror"])
def test_override_expiry_distinguishes_commit_and_mirror_failure(monkeypatch, tmp_path, failure):
    import sqlite3
    from contextlib import contextmanager

    from fwrouter_api.services import logs, subject_policy

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    key = "lan:expiry-failure"
    _seed_subject(key)
    _seed_user_override(key, override_mode="vpn", ttl_hours=-1)
    attempts = []

    @contextmanager
    def reject_commit():
        with db_session() as connection:
            yield connection
            assert connection.in_transaction
            assert connection.execute(
                "SELECT 1 FROM operational_logs WHERE event_type='subject_user_override_expired' AND subject_id=?",
                (key,),
            ).fetchone()
            connection.set_authorizer(
                lambda action, op, *_: sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_TRANSACTION and op == "COMMIT" else sqlite3.SQLITE_OK
            )

    def fail_append(path, payload):
        attempts.append(payload["event_id"])
        raise OSError("private fixture path")

    monkeypatch.setattr(logs, "_append_jsonl", fail_append)
    if failure == "commit":
        monkeypatch.setattr(subject_policy, "db_session", reject_commit)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            subject_policy.expire_subject_overrides(dry_run=False)
    else:
        with pytest.raises(RuntimeError, match="committed in SQLite.*JSONL publication incomplete") as error:
            subject_policy.expire_subject_overrides(dry_run=False)
        assert "private fixture path" not in str(error.value)

    with db_session() as connection:
        remaining = connection.execute(
            "SELECT override_mode FROM subject_user_overrides WHERE subject_id=?", (key,),
        ).fetchone()
        recorded = [row[0] for row in connection.execute(
            "SELECT event_id FROM operational_logs WHERE event_type='subject_user_override_expired' AND subject_id=?",
            (key,),
        )]
    assert attempts == recorded
    if failure == "commit":
        assert remaining["override_mode"] == "vpn" and not recorded
    else:
        assert remaining is None and len(recorded) == 1
        assert subject_policy.expire_subject_overrides(dry_run=False)["expired_user_overrides_count"] == 0
        assert attempts == recorded

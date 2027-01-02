from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env
from fwrouter_api.db.connection import initialize_database


import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import fwrouter_api.services.apply as apply_service
import fwrouter_api.services.apply_orchestrator as apply_orchestrator_service
import fwrouter_api.services.dataplane_global as dataplane_global_service
import fwrouter_api.services.runtime as runtime_service
import fwrouter_api.services.scoped_egress as scoped_egress_service
import fwrouter_api.services.subject_policy as subject_policy_service
from fwrouter_api.adapters.dataplane import DataplaneOperation, DataplaneResult
from fwrouter_api.adapters.mihomo import MihomoApplyResult, MihomoHealth, MihomoRuntimeState
from fwrouter_api.db.connection import db_session
from fwrouter_api.jobs.extended_handlers import register_extended_handlers
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.main import create_app
from fwrouter_api.services.apply import ApplyMode, run_apply_pipeline
from fwrouter_api.services.jobs import create_job
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache
from fwrouter_api.services.servers import ensure_routing_global_state
from fwrouter_api.services.servers import get_subject_server_override
from fwrouter_api.services.subject_policy import get_subject_with_effective_state
from fwrouter_api.services.system_subjects import ensure_builtin_system_subjects
from fwrouter_api.services.system_summary import build_system_summary


@pytest.mark.parametrize(
    (
        "dataplane_path",
        "is_active",
        "selected_server_id",
        "selected_server_source",
        "server_override",
        "expected_status",
    ),
    [
        ("direct", True, "server-1", "global_fixed", None, "not_applicable"),
        pytest.param(
            "disabled",
            True,
            "server-1",
            "global_fixed",
            None,
            "not_applicable",
            id="disabled_path",
        ),
        ("direct", True, "server-1", "global_fixed", {"server_id": "server-1"}, "pending_not_vpn_path"),
        ("vpn", False, "server-1", "global_fixed", None, "pending_inactive_subject"),
        ("vpn", True, None, None, None, "pending_no_selected_server"),
    ],
)
def test_explicit_client_binding_load_waits_for_terminal_gates(
    monkeypatch,
    dataplane_path: str,
    is_active: bool,
    selected_server_id: str | None,
    selected_server_source: str | None,
    server_override: dict[str, str] | None,
    expected_status: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def load_bindings(subject_type: str, implementation_kind: str):
        calls.append((subject_type, implementation_kind))
        return {}

    monkeypatch.setattr(
        scoped_egress_service,
        "_load_explicit_client_runtime_bindings",
        load_bindings,
    )
    result = scoped_egress_service.build_scoped_subject_runtime(
        {
            "subject_id": "client-1",
            "subject_type": "explicit_external_client",
            "implementation_kind": "xray",
            "is_active": is_active,
        },
        dataplane_path=dataplane_path,
        selected_server_id=selected_server_id,
        selected_server_source=selected_server_source,
        server_override=server_override,
        vpn_supported=True,
        bypass_enabled=False,
    )

    assert calls == []
    assert result["applied"] is False
    assert result["status"] == expected_status


@pytest.mark.parametrize(
    ("selected_server_id", "selected_server_source", "binding_server_id", "vpn_supported"),
    [
        ("server-1", "global_fixed", "server-1", True),
        ("server-1", "global_fixed", "server-1", False),
        (None, "vpn_auto", "vpn-global", True),
    ],
)
def test_explicit_client_binding_is_loaded_after_eligibility_gates(
    monkeypatch,
    selected_server_id: str | None,
    selected_server_source: str,
    binding_server_id: str,
    vpn_supported: bool,
) -> None:
    calls: list[tuple[str, str]] = []

    def load_bindings(subject_type: str, implementation_kind: str):
        calls.append((subject_type, implementation_kind))
        return {
            "client-1": {
                "status": "applied",
                "selected_server_id": binding_server_id,
            }
        }

    monkeypatch.setattr(
        scoped_egress_service,
        "_load_explicit_client_runtime_bindings",
        load_bindings,
    )
    result = scoped_egress_service.build_scoped_subject_runtime(
        {
            "subject_id": "client-1",
            "subject_type": "explicit_external_client",
            "implementation_kind": "xray",
            "is_active": True,
        },
        dataplane_path="vpn",
        selected_server_id=selected_server_id,
        selected_server_source=selected_server_source,
        server_override=None,
        vpn_supported=vpn_supported,
        bypass_enabled=False,
    )

    assert calls == [("explicit_external_client", "xray")]
    assert result["applied"] is True




def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


class _ReadyMihomoAdapter:
    def health(self) -> MihomoHealth:
        return MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            message="mihomo ready",
            details={
                "adapter": "fake",
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 5,
                    "vpn_global_has_vpn_auto": True,
                    "vpn_global_now": "vpn-auto",
                },
            },
        )

    def list_servers(self):  # noqa: ANN001
        return []

    def apply_server_to_selector(self, selector_name: str, server_id: str) -> MihomoApplyResult:
        return MihomoApplyResult(
            ok=True,
            message="selector switched",
            active_server_id=server_id,
            details={
                "selector": selector_name,
                "requested_server_id": server_id,
            },
        )


class _RecordingMihomoAdapter(_ReadyMihomoAdapter):
    def __init__(self) -> None:
        self.switch_calls: list[tuple[str, str]] = []

    def apply_server_to_selector(self, selector_name: str, server_id: str) -> MihomoApplyResult:
        self.switch_calls.append((selector_name, server_id))
        return super().apply_server_to_selector(selector_name, server_id)


class _MissingSelectorMihomoAdapter(_RecordingMihomoAdapter):
    def apply_server_to_selector(self, selector_name: str, server_id: str) -> MihomoApplyResult:
        self.switch_calls.append((selector_name, server_id))
        return MihomoApplyResult(
            ok=False,
            message="selector missing",
            error_code="MIHOMO_SELECTOR_NOT_FOUND",
            error_message=f"Mihomo selector not found or has no targets: {selector_name}",
            details={"selector": selector_name, "requested_server_id": server_id},
        )


class _SuccessfulDataplaneAdapter:
    def check(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.CHECK,
            message="check ok",
            details={
                "stage": "check",
                "owned_table": "inet fwrouter_v2",
                "table_exists": True,
                "required_chains": {
                    "prerouting": True,
                    "output": True,
                    "forward": True,
                    "postrouting": True,
                    "fwrouter_classify": True,
                    "fwrouter_direct": True,
                    "fwrouter_vpn": True,
                },
            },
        )

    def apply(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.APPLY,
            message="apply ok",
            details={
                "stage": "verify",
                "owned_table": "inet fwrouter_v2",
                "table_exists": True,
                "routing_mode": "vpn",
                "vpn_contract_ready": True,
                "vpn_external_path_verified": True,
                "vpn_tproxy_port": 5203,
                "required_chains": {
                    "prerouting": True,
                    "output": True,
                    "forward": True,
                    "postrouting": True,
                    "fwrouter_classify": True,
                    "fwrouter_direct": True,
                    "fwrouter_vpn": True,
                },
            },
        )

    def rollback(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.ROLLBACK,
            message="rollback ok",
            details={"stage": "rollback"},
        )


def _patch_runtime(monkeypatch) -> None:
    adapter = _SuccessfulDataplaneAdapter()
    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", adapter)
    monkeypatch.setattr(runtime_service, "DEFAULT_DATAPLANE_ADAPTER", adapter)
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(runtime_service, "_cached_mihomo_health", _ReadyMihomoAdapter().health)
    monkeypatch.setattr(
        runtime_service,
        "read_live_dataplane_payload",
        lambda: {
            "ok": True,
            "message": "live direct ok",
            "table_exists": True,
            "required_chains": {
                "prerouting": True,
                "output": True,
                "forward": True,
                "postrouting": True,
                "fwrouter_classify": True,
                "fwrouter_direct": True,
                "fwrouter_vpn": True,
            },
        },
    )
    monkeypatch.setattr(
        runtime_service,
        "build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_direct_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {"profile": "global_v1"},
            "active_mode_matches_intent": True,
            "live_global_mode": "direct",
            "live_selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "direct",
            "selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        apply_orchestrator_service,
        "reconcile_mihomo_runtime",
        lambda **kwargs: {
            "ok": True,
            "reconcile_action": "none",
            "reconcile_reason": "pytest_runtime_ready",
        },
    )


def _unit_vpn_policy_preflight(**_kwargs) -> dict:
    """Provide explicit policy readiness to unit paths that require VPN eligibility."""
    return {
        "profile": {"profile": "pytest-unit-owned-table"},
        "can_enforce_global_direct": True,
        "can_enforce_global_selective": True,
        "can_enforce_global_vpn": True,
        "missing": [],
        "selective_rules": {"requires_vpn_runtime": False, "path_kind": "ip_only"},
        "vpn_contour": {"ready": True, "required": True},
    }


def _patch_subject_vpn_policy_preflight(monkeypatch) -> None:
    monkeypatch.setattr(
        subject_policy_service,
        "build_global_preflight",
        _unit_vpn_policy_preflight,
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
        connection.execute(
            "INSERT OR IGNORE INTO server_ping_state (server_id, status) VALUES (?, 'success')",
            (server_id,),
        )


def _seed_lan_subject(
    subject_id: str,
    *,
    desired_mode: str,
    ip_address: str | None,
) -> None:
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
            VALUES (?, 'aa:bb:cc:dd:ee:ff', ?, ?, 'pytest')
            """,
            (subject_id, ip_address, subject_id),
        )


def _seed_docker_subject(
    subject_id: str,
    *,
    desired_mode: str,
    ip_address: str | None,
) -> None:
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
            VALUES (?, 'docker', ?, ?, ?, ?, 'running', 1)
            """,
            (subject_id, subject_id, subject_id, desired_mode, desired_mode),
        )
        connection.execute(
            """
            INSERT INTO subject_docker (
                subject_id,
                compose_project,
                compose_service,
                container_name,
                container_id,
                image_name,
                ip_address,
                network_name,
                source_json
            )
            VALUES (?, 'pytest', 'svc', 'svc', 'container-1', 'image:latest', ?, 'bridge', ?)
            """,
            (
                subject_id,
                ip_address,
                json.dumps(
                    {
                        "NetworkMode": "bridge",
                        "IPv4InventoryComplete": True,
                        "IPv4Addresses": [ip_address],
                        "IPv6InventoryComplete": True,
                        "IPv6Addresses": [],
                    }
                ),
            ),
        )


def _seed_routing_state(*, desired_mode: str, active_auto_server_id: str | None = None) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                active_auto_server_id,
                apply_state
            )
            VALUES (1, ?, ?, 'direct', 'auto', ?, 'clean')
            ON CONFLICT(id) DO UPDATE SET
                desired_mode = excluded.desired_mode,
                applied_mode = excluded.applied_mode,
                active_auto_server_id = excluded.active_auto_server_id,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            """,
            (desired_mode, desired_mode, active_auto_server_id),
        )


def _create_apply_job() -> dict[str, object]:
    return create_job(
        "apply_pipeline_test",
        lock_key="apply-pipeline-test",
        requested_by="pytest",
        input_data={"source": "pytest"},
    )


def test_subject_effective_state_exposes_scoped_runtime(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    _seed_lan_subject("lan-1", desired_mode="vpn", ip_address="192.168.10.4")

    _patch_subject_vpn_policy_preflight(monkeypatch)

    subject = get_subject_with_effective_state("lan-1")

    assert subject is not None
    scoped_runtime = subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["eligible"] is True
    assert scoped_runtime["applied"] is True
    assert scoped_runtime["status"] == "applied"
    assert scoped_runtime["match_key"] == "ip:192.168.10.4"


def test_subject_effective_state_exposes_scoped_runtime_for_selective_lan(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-selective", desired_mode="selective", ip_address="192.168.10.44")

    monkeypatch.setattr(
        subject_policy_service,
        "_default_subject_runtime_enforcement",
        lambda **kwargs: {
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "enforcement_level": "global_direct_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )

    subject = get_subject_with_effective_state("lan-selective")

    assert subject is not None
    scoped_runtime = subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["tracked"] is True
    assert scoped_runtime["eligible"] is True
    assert scoped_runtime["applied"] is True
    assert scoped_runtime["status"] == "applied"
    assert scoped_runtime["match_key"] == "ip:192.168.10.44"
    assert scoped_runtime["materialized_by"] == "nft_subject_classify"


def test_subject_server_override_endpoint_switches_selector_without_apply(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    _patch_subject_vpn_policy_preflight(monkeypatch)
    mihomo_adapter = _RecordingMihomoAdapter()
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", mihomo_adapter)
    monkeypatch.setattr(
        apply_orchestrator_service,
        "_run_pipeline_for_state",
        lambda **kwargs: pytest.fail("subject server override should not run the dataplane apply pipeline"),
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-override", desired_mode="vpn", ip_address="192.168.20.5")

    with _client() as client:
        response = client.post(
            "/api/v2/subjects/lan-override/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload
        override_payload = payload["data"]["server_override"]
        if isinstance(override_payload, dict) and "server_override" in override_payload:
            override_payload = override_payload["server_override"]
        assert override_payload["apply_state"] == "clean"

        subject = client.get("/api/v2/subjects/lan-override").json()["data"]["subject"]
        assert subject["effective_state"]["scoped_runtime"]["status"] == "applied"

        runtime = client.get("/api/v2/runtime").json()["data"]["runtime"]
        assert runtime["dataplane"]["scoped_egress"]["state"] == "active"
        assert runtime["dataplane"]["scoped_egress"]["applied_count"] >= 1
        assert runtime["dataplane"]["scoped_egress_readiness"]["state"] == "ready"

        scoped = client.get("/api/v2/runtime/scoped-egress").json()["data"]["scoped_egress"]
        assert scoped["diagnostics"]["state"] == "active"
        assert scoped["readiness"]["ready_for_server_rollout"] is True
        assert mihomo_adapter.switch_calls == [
            (
                apply_orchestrator_service.subject_selector_name("lan-override"),
                "server-1",
            )
        ]


def test_subject_server_override_pending_when_subject_not_in_vpn_path(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    mihomo_adapter = _RecordingMihomoAdapter()
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", mihomo_adapter)
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "direct",
            "selective_default": "direct",
        },
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-direct", desired_mode="direct", ip_address="192.168.30.6")

    with _client() as client:
        response = client.post(
            "/api/v2/subjects/lan-direct/server-override",
            json={"server_id": "server-1", "requested_by": "pytest", "actor_scope": "admin"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload
        override_payload = payload["data"]["server_override"]
        if isinstance(override_payload, dict) and "server_override" in override_payload:
            override_payload = override_payload["server_override"]
        assert override_payload["apply_state"] == "pending"

        subject = client.get("/api/v2/subjects/lan-direct").json()["data"]["subject"]
        assert subject["effective_state"]["scoped_runtime"]["status"] == "pending_not_vpn_path"
        assert mihomo_adapter.switch_calls == []


def test_user_subject_server_override_is_blocked_when_admin_mode_direct(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    mihomo_adapter = _RecordingMihomoAdapter()
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", mihomo_adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="selective")
    _seed_lan_subject("lan-user-locked-direct", desired_mode="direct", ip_address="192.168.30.9")

    with _client() as client:
        response = client.post(
            "/api/v2/subjects/lan-user-locked-direct/server-override",
            json={"server_id": "server-1", "requested_by": "pytest", "actor_scope": "user"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is False
        assert payload["error"]["code"] == "SUBJECT_SERVER_OVERRIDE_ADMIN_LOCKED"
        assert get_subject_server_override("lan-user-locked-direct") is None
        assert mihomo_adapter.switch_calls == []


def test_clear_subject_user_mode_returns_client_to_global(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-clear-user-mode", desired_mode="global", ip_address="192.168.30.10")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_user_overrides (
                subject_id,
                override_mode,
                override_until,
                created_by
            )
            VALUES (?, 'vpn', datetime('now', '+24 hours'), 'pytest')
            """,
            ("lan-clear-user-mode",),
        )

    assert get_subject_with_effective_state("lan-clear-user-mode")["effective_state"]["mode_source"] == "user_override"

    with _client() as client:
        response = client.delete("/api/v2/subjects/lan-clear-user-mode/mode?requested_by=pytest")

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload

    with db_session() as connection:
        row = connection.execute(
            "SELECT subject_id FROM subject_user_overrides WHERE subject_id = ?",
            ("lan-clear-user-mode",),
        ).fetchone()

    assert row is None
    subject = get_subject_with_effective_state("lan-clear-user-mode")
    assert subject["effective_state"]["mode_source"] == "global"
    assert subject["effective_state"]["effective_mode"] == "direct"


def test_clear_subject_server_override_succeeds_when_mihomo_selector_missing(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    mihomo_adapter = _MissingSelectorMihomoAdapter()
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", mihomo_adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="selective")
    _seed_lan_subject("lan-clear-missing-selector", desired_mode="global", ip_address="192.168.30.8")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, ?, datetime('now', '+24 hours'), 'clean')
            """,
            ("lan-clear-missing-selector", "server-1"),
        )

    with _client() as client:
        response = client.delete("/api/v2/subjects/lan-clear-missing-selector/server-override")

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload
        assert get_subject_server_override("lan-clear-missing-selector") is None
        assert mihomo_adapter.switch_calls == [
            (
                apply_orchestrator_service.subject_selector_name("lan-clear-missing-selector"),
                "vpn-global",
            )
        ]


@pytest.mark.parametrize(
    ("subject_mode", "routing_mode", "user_override"),
    [
        ("direct", "direct", None),
        ("global", "direct", None),
        ("disabled", "selective", None),
        ("global", "selective", "direct"),
    ],
    ids=["direct", "global-direct", "admin-disabled", "user-direct"],
)
def test_clear_subject_server_override_skips_mihomo_outside_vpn_path(
    monkeypatch, tmp_path: Path, subject_mode: str, routing_mode: str,
    user_override: str | None,
) -> None:
    from fwrouter_api.services import apply_orchestrator_server_handlers as handlers

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-clear-no-vpn")
    _seed_routing_state(desired_mode=routing_mode)
    _seed_lan_subject(
        "lan-clear-no-vpn", desired_mode=subject_mode, ip_address="192.168.30.18"
    )
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subject_server_overrides "
            "(subject_id, selected_server_id, selected_until, apply_state) "
            "VALUES ('lan-clear-no-vpn', 'server-clear-no-vpn', datetime('now', '+1 day'), 'clean')"
        )
        if user_override is not None:
            connection.execute(
                "INSERT INTO subject_user_overrides "
                "(subject_id, override_mode, override_until, created_by) "
                "VALUES ('lan-clear-no-vpn', ?, datetime('now', '+1 day'), 'pytest')",
                (user_override,),
            )

    selector_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        handlers,
        "_switch_subject_mihomo_selector",
        lambda subject_id, server_id: selector_calls.append((subject_id, server_id))
        or {"ok": False, "error_code": "UNEXPECTED_MIHOMO_CALL"},
    )

    result = handlers._execute_clear_subject_server_override(
        {"job_id": "clear-no-vpn", "requested_by": "pytest"},
        {"subject_id": "lan-clear-no-vpn"},
    )

    assert result["ok"] is True, result
    assert selector_calls == []
    assert get_subject_server_override("lan-clear-no-vpn") is None
    assert result["server_override"]["cleared_override"]["selected_server_id"] == (
        "server-clear-no-vpn"
    )
    assert result["message"] == (
        "Subject server override cleared; no Mihomo selector change was required."
    )
    assert result["audit_context"] == {
        "action": "server_assignment_changed",
        "entity_type": "subject",
        "entity_id": "lan-clear-no-vpn",
        "previous_value": {"server_id": "server-clear-no-vpn"},
        "new_value": {"server_id": None},
    }


def test_clear_subject_server_override_preserves_selective_selector_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from fwrouter_api.services import apply_orchestrator_server_handlers as handlers

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-clear-vpn")
    _seed_routing_state(desired_mode="selective")
    _seed_lan_subject(
        "lan-clear-vpn-failure", desired_mode="global", ip_address="192.168.30.19"
    )
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subject_server_overrides "
            "(subject_id, selected_server_id, selected_until, apply_state) "
            "VALUES ('lan-clear-vpn-failure', 'server-clear-vpn', datetime('now', '+1 day'), 'clean')"
        )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        handlers,
        "_switch_subject_mihomo_selector",
        lambda subject_id, server_id: calls.append((subject_id, server_id))
        or {"ok": False, "error_code": "MIHOMO_UNAVAILABLE", "error_message": "unavailable"},
    )

    result = handlers._execute_clear_subject_server_override(
        {"job_id": "clear-vpn-failure", "requested_by": "pytest"},
        {"subject_id": "lan-clear-vpn-failure"},
    )

    assert result["ok"] is False
    assert result["stage"] == "mihomo_selector_switch"
    assert result["code"] == "MIHOMO_UNAVAILABLE"
    assert calls == [("lan-clear-vpn-failure", "vpn-global")]
    assert get_subject_server_override("lan-clear-vpn-failure")["selected_server_id"] == (
        "server-clear-vpn"
    )


def test_subject_server_override_applies_for_selective_vpn_rules(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        apply_service,
        "probe_live_global_mode",
        lambda: {
            "ok": True,
            "table_exists": True,
            "mode": "selective",
            "selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        subject_policy_service,
        "_default_subject_runtime_enforcement",
        lambda **kwargs: {
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "enforcement_level": "global_selective_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    reconcile_calls: list[dict] = []
    mihomo_adapter = _RecordingMihomoAdapter()
    monkeypatch.setattr(apply_orchestrator_service, "DEFAULT_MIHOMO_ADAPTER", mihomo_adapter)
    monkeypatch.setattr(
        apply_orchestrator_service,
        "reconcile_mihomo_runtime",
        lambda **kwargs: reconcile_calls.append(kwargs)
        or {"ok": True, "reconcile_action": "promote", "reconcile_reason": "pytest"},
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="selective")
    _seed_lan_subject("lan-selective-override", desired_mode="global", ip_address="192.168.30.7")

    with _client() as client:
        response = client.post(
            "/api/v2/subjects/lan-selective-override/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload
        override_payload = payload["data"]["server_override"]
        if isinstance(override_payload, dict) and "server_override" in override_payload:
            override_payload = override_payload["server_override"]
        assert override_payload["apply_state"] == "clean"

        subject = client.get("/api/v2/subjects/lan-selective-override").json()["data"]["subject"]
        state = subject["effective_state"]
        assert state["dataplane_path"] == "selective"
        assert state["vpn_target_id"] == "server-1"
        assert state["vpn_target_source"] == "subject_override"
        assert state["scoped_runtime"]["status"] == "applied"
        assert state["scoped_runtime"]["materialized_by"] == "nft_subject_classify"
        assert mihomo_adapter.switch_calls == [
            (
                apply_orchestrator_service.subject_selector_name("lan-selective-override"),
                "server-1",
            )
        ]
        assert reconcile_calls == []


def test_apply_pipeline_renders_scoped_vpn_rules(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.routing_manifest.build_global_preflight",
        _unit_vpn_policy_preflight,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-candidate", desired_mode="vpn", ip_address="192.168.40.7")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, ?, datetime('now', '+24 hours'), 'pending')
            """,
            ("lan-candidate", "server-1"),
        )

    job = _create_apply_job()
    result = run_apply_pipeline(
        job_id=str(job["job_id"]),
        reason="pytest_scoped_egress",
        mode=ApplyMode.APPLY,
    )

    assert result["ok"] is True
    assert result["scoped_egress"]["applied_count"] >= 1
    candidate_path = Path(result["manifest"]["paths"]["candidate_nft_path"])
    candidate_text = candidate_path.read_text(encoding="utf-8")
    # Removed NFT comment expectation
    assert "192.168.40.7" in candidate_text
    assert get_subject_server_override("lan-candidate") is not None


def test_docker_subject_server_override_is_counted_as_scoped_when_matcher_resolves(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    _patch_subject_vpn_policy_preflight(monkeypatch)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="direct")
    _seed_docker_subject("docker-scoped", desired_mode="vpn", ip_address="172.18.0.8")

    with _client() as client:
        response = client.post(
            "/api/v2/subjects/docker-scoped/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )

        assert response.status_code == 200
        subject = client.get("/api/v2/subjects/docker-scoped").json()["data"]["subject"]
        scoped_runtime = subject["effective_state"]["scoped_runtime"]
        assert scoped_runtime["eligible"] is True
        assert scoped_runtime["applied"] is True
        assert scoped_runtime["status"] == "applied"

        runtime = client.get("/api/v2/runtime/scoped-egress").json()["data"]["scoped_egress"]
        assert runtime["diagnostics"]["eligible_count"] >= 1
        assert runtime["diagnostics"]["inventory_counts"]["eligible_for_scoped_vpn"] >= 1


def test_fwrouter_subject_is_excluded_from_scoped_vpn_accounting(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    ensure_builtin_system_subjects()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET desired_mode = 'vpn', applied_mode = 'vpn'
            WHERE subject_id = 'fwrouter:global'
            """
        )

    summary = runtime_service.get_runtime_summary()
    bindings = summary["dataplane"]["scoped_egress"]["bindings"]
    assert all(binding["subject_id"] != "fwrouter:global" for binding in bindings)
    assert summary["dataplane"]["scoped_egress"]["inventory_counts"]["control_plane_direct_safe"] >= 1


def test_scoped_egress_flags_selective_runtime_when_transparent_tcp_is_unhealthy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-selective-unhealthy", desired_mode="selective", ip_address="192.168.10.55")

    monkeypatch.setattr(
        runtime_service,
        "build_runtime_enforcement_state",
        lambda **kwargs: {
            "dataplane_capability": "global_policy_v1",
            "capability": "global_policy_v1",
            "enforcement_level": "global_direct_enforced",
            "traffic_enforcement_guaranteed": True,
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "missing_runtime_requirements": [],
            "profile": {
                "mihomo": {
                    "contours": {
                        "transparent_tcp_ready": False,
                        "transparent_udp_ready": True,
                    }
                }
            },
            "active_mode_matches_intent": True,
            "live_global_mode": "direct",
            "live_selective_default": "direct",
        },
    )
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "enforcement_level": "global_direct_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    clear_live_probe_cache()

    summary = runtime_service.get_runtime_summary()

    blockers = summary["dataplane"]["scoped_egress"]["blockers"]
    statuses = {item.get("status") for item in blockers}
    assert "selective_materialized_but_transparent_tcp_unhealthy" in statuses


def test_system_summary_exposes_scoped_egress_blocked_warning(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="direct")
    _seed_lan_subject("lan-blocked", desired_mode="vpn", ip_address="192.168.50.8")

    with _client() as client:
        client.post(
            "/api/v2/core/bypass/enable",
            json={"confirm_apply": True, "requested_by": "pytest"},
        )
        client.post(
            "/api/v2/subjects/lan-blocked/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )

    summary = build_system_summary()
    assert summary["backend"]["readiness"]["scoped_egress"]["state"] == "blocked"
    assert any(
        warning["code"] == "FWROUTER_SCOPED_EGRESS_BLOCKED"
        for warning in summary["warnings"]
    )


@pytest.mark.parametrize("endpoint", ["mode", "server-override"])
def test_repeat_clear_without_override_preserves_pending_recovery(
    monkeypatch, tmp_path: Path, isolated_host_observations, endpoint: str,
) -> None:
    from fwrouter_api.services import apply_orchestrator_server_handlers as servers
    from fwrouter_api.services import apply_orchestrator_subject_handlers as subjects

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    _seed_routing_state(desired_mode="vpn")
    subject_id = "lan-repeat-clear"
    _seed_lan_subject(subject_id, desired_mode="global", ip_address="192.168.30.19")
    with db_session() as connection:
        connection.execute(
            "UPDATE subjects SET apply_state='pending', updated_at='2000-01-01 00:00:00' WHERE subject_id=?",
            (subject_id,),
        )
        before = dict(connection.execute("SELECT * FROM subjects WHERE subject_id=?", (subject_id,)).fetchone())

    def unexpected(*args, **kwargs):
        pytest.fail("Clearing an absent override must not apply, switch selectors or write policy")

    monkeypatch.setattr(servers, "_switch_subject_mihomo_selector", unexpected)
    monkeypatch.setattr(servers, "clear_subject_server_override", unexpected)
    monkeypatch.setattr(subjects, "_run_pipeline_for_state", unexpected)
    monkeypatch.setattr(subjects, "_clear_subject_user_mode", unexpected)
    with _client() as client:
        for _ in range(2):
            response = client.delete(f"/api/v2/subjects/{subject_id}/{endpoint}")
            assert response.status_code == 200 and response.json()["ok"] is True
            job = response.json()["data"]["job"]
            mutation = job["result"]["mutation"]
            assert mutation["ok"] is True and mutation["runtime_state_unchanged"] is True
            assert mutation["apply_id"] is None and "audit_context" not in mutation
            assert mutation["subject"]["apply_state"] == "pending"
            with db_session() as connection:
                assert dict(connection.execute(
                    "SELECT * FROM subjects WHERE subject_id=?", (subject_id,),
                ).fetchone()) == before
                assert connection.execute(
                    "SELECT 1 FROM apply_versions WHERE job_id=?", (job["job_id"],),
                ).fetchone() is None


def test_independent_ingress_networks_cannot_share_address_or_counter(mesh_ingress, isolated_host_observations):
    from fwrouter_api.services.dataplane_nft_render import IngressPolicyConflictError, render_owned_table_candidate

    def peer(key, address):
        return {
            "subject_id": key, "subject_type": "external_network_client",
            "is_active": True, "dataplane_path": "direct",
            "scoped_runtime": {"matcher": {"nft_expr": "ip saddr", "family": "ipv4", "value": address}},
        }

    first = peer("one:peer-a", "192.0.2.10")
    other = peer("two:peer-a", "192.0.2.11")
    manifest = {
        "summary": {"global_mode": "direct"},
        "global_preflight": {"vpn_contour": {}},
        "subjects": [first, other],
        "extra": {"rules_effective": {"rules": []}},
    }
    assert "cnt_two_peer_a_direct_tx" in render_owned_table_candidate(manifest)
    for conflict in (peer("two:peer-a", "192.0.2.10"), peer("one-peer:a", "192.0.2.11")):
        manifest["subjects"] = [first, conflict]
        with pytest.raises(IngressPolicyConflictError):
            render_owned_table_candidate(manifest)
    manifest["extra"]["core_bypass"] = {"enabled": True}
    assert "intentional bypass" in render_owned_table_candidate(manifest)

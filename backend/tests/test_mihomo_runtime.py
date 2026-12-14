from __future__ import annotations

from pathlib import Path

import pytest
from contextlib import nullcontext

from fwrouter_api.services import mihomo_runtime
from fwrouter_api.adapters.mihomo import MihomoHttpAdapter

_REAL_RESTART = mihomo_runtime.restart_mihomo_container


def test_mihomo_compose_probe_uses_fwrouter_docker_cli_state(monkeypatch, tmp_path: Path) -> None:
    docker_cli_state = tmp_path / "run" / "docker-cli"
    compose_file = tmp_path / "docker-compose.yml"
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):  # noqa: ANN001, ANN003
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        return mihomo_runtime.subprocess.CompletedProcess(
            command,
            0,
            stdout="NAME              STATUS\nfwrouter-mihomo   running\n",
            stderr="",
        )

    monkeypatch.setattr(mihomo_runtime, "DOCKER_CLI_STATE_DIR", docker_cli_state)
    monkeypatch.setattr(mihomo_runtime, "MIHOMO_COMPOSE_FILE", Path(compose_file))
    monkeypatch.setattr(mihomo_runtime.subprocess, "run", fake_run)

    result = mihomo_runtime.get_mihomo_container_status()

    assert result["ok"] is True
    assert docker_cli_state.exists()
    assert captured["command"] == [
        "docker",
        "compose",
        "-f",
        str(compose_file),
        "ps",
        "mihomo",
    ]
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["DOCKER_CONFIG"] == str(docker_cli_state)
    assert env["HOME"] == str(docker_cli_state)


def test_mihomo_controller_readiness_only_checks_version(monkeypatch, tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(config_path=tmp_path / "large-config.yaml")
    captured: dict[str, object] = {}

    def fake_get_json(path: str, *, timeout_seconds: float | None = None):
        captured["path"] = path
        captured["timeout_seconds"] = timeout_seconds
        return {"version": "1.19.0"}

    monkeypatch.setattr(adapter, "_get_json", fake_get_json)

    assert adapter.controller_ready(timeout_seconds=0.75) == {"ok": True, "version": "1.19.0"}
    assert captured == {"path": "/version", "timeout_seconds": 0.75}


def test_mihomo_controller_readiness_rejects_malformed_version(monkeypatch, tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(config_path=tmp_path / "large-config.yaml")
    monkeypatch.setattr(adapter, "_get_json", lambda *_args, **_kwargs: {"version": "  "})

    try:
        adapter.controller_ready(timeout_seconds=0.5)
    except ValueError as exc:
        assert "invalid version response" in str(exc)
    else:  # pragma: no cover - assertion branch
        raise AssertionError("malformed version response must not count as ready")


def test_wait_for_mihomo_controller_does_not_run_full_health(monkeypatch) -> None:
    calls: list[float] = []

    class ReadinessOnlyAdapter:
        timeout_seconds = 3.0

        def controller_ready(self, *, timeout_seconds: float):
            calls.append(timeout_seconds)
            return {"ok": True, "version": "1.19.0"}

        def health(self):  # pragma: no cover - must remain unused
            raise AssertionError("controller readiness must not run full policy health")

    monkeypatch.setattr(mihomo_runtime, "DEFAULT_MIHOMO_ADAPTER", ReadinessOnlyAdapter())
    result = mihomo_runtime.wait_for_mihomo_controller(timeout_seconds=2.0)

    assert result["ok"] is True
    assert result["policy_proven"] is False
    assert result["readiness"] == {"ok": True, "version": "1.19.0"}
    assert len(calls) == 1
    assert 0 < calls[0] <= 2.0


def test_wait_for_mihomo_controller_retries_with_deadline_bounded_sleep(monkeypatch) -> None:
    now = [0.0]
    timeouts: list[float] = []
    sleeps: list[float] = []

    class UnreachableAdapter:
        timeout_seconds = 3.0

        def controller_ready(self, *, timeout_seconds: float):
            timeouts.append(timeout_seconds)
            raise OSError("connection refused")

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(mihomo_runtime, "DEFAULT_MIHOMO_ADAPTER", UnreachableAdapter())
    monkeypatch.setattr(mihomo_runtime.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mihomo_runtime.time, "sleep", fake_sleep)

    result = mihomo_runtime.wait_for_mihomo_controller(timeout_seconds=1.0, poll_interval_seconds=0.5)

    assert result["ok"] is False
    assert result["policy_proven"] is False
    assert result["attempts"] == 2
    assert timeouts == [1.0, 0.5]
    assert sleeps == [0.5, 0.5]
    assert sum(sleeps) == 1.0
    assert result["readiness"] == {"ok": False, "error_type": "OSError"}


@pytest.mark.parametrize("mode", ["external", "none"])
def test_unmanaged_mihomo_restart_preserves_selection(monkeypatch, tmp_path: Path, mode: str) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.services import modules
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    def unexpected_restart(**_kwargs):
        pytest.fail("Unmanaged Mihomo must not enter runtime restart")

    configure_test_state_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(mihomo_runtime, "_restart_mihomo_container", unexpected_restart)
    initialize_database()
    modules.set_module_lifecycle_mode("vpn", mode)
    with db_session() as connection:
        revision = read_selection_revision(connection)

    result = _REAL_RESTART()

    assert result["ok"] is False
    assert (result["status"], result["stage"]) == ("blocked", "lifecycle")
    assert result["operation"] == "mihomo_container_restart"
    assert result["error_code"] == "MIHOMO_MANAGED_RUNTIME_REQUIRED"
    assert result["module"]["module_name"] == "vpn"
    assert result["module"]["lifecycle_mode"] == mode
    assert result["module"]["installed"] is (mode == "external")
    with db_session() as connection:
        assert read_selection_revision(connection) == revision


def test_mihomo_restart_still_fails_when_selector_restore_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        mihomo_runtime,
        "_run_compose_command",
        lambda *_args, **_kwargs: {"ok": True, "returncode": 0, "stdout": "", "stderr": ""},
    )
    monkeypatch.setattr(
        mihomo_runtime,
        "get_mihomo_container_status",
        lambda: {"ok": True, "returncode": 0, "stdout": "", "stderr": ""},
    )
    monkeypatch.setattr(
        mihomo_runtime,
        "wait_for_mihomo_controller",
        lambda **_kwargs: {"ok": True, "readiness": {"ok": True}, "policy_proven": False},
    )
    selector_restore = {"ok": False, "runtime_state": "degraded"}
    monkeypatch.setattr(
        "fwrouter_api.services.selector.restore_mihomo_selector_state",
        lambda **_kwargs: selector_restore,
    )

    result = mihomo_runtime._restart_mihomo_container(action="restart")

    assert result["controller_wait"]["ok"] is True
    assert result["controller_wait"]["policy_proven"] is False
    assert result["selector_restore"] == selector_restore
    assert result["ok"] is False


@pytest.mark.parametrize("failure", [None, "unfenced", "missing_lock", "stale_revision", "selected", "exception", "cas_drift"])
def test_fenced_fixed_generation_restart_uses_materialization_restore_callback(monkeypatch, tmp_path: Path, failure) -> None:
    from types import SimpleNamespace

    from _test_support import configure_test_state_dir
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.services import core_intent, mihomo_runtime, selector
    from fwrouter_api.services.server_state import ensure_routing_global_state
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers(server_id, server_name, provider_name, inventory_state, raw_json) "
            "VALUES ('fixed-pending-restart', 'Fixed Pending Restart', 'pytest', 'active', '{}')"
        )
        connection.execute(
            """
            UPDATE routing_global_state
            SET server_mode='fixed', desired_fixed_server_id='fixed-pending-restart',
                applied_fixed_server_id='fixed-pending-restart',
                fixed_server_until=datetime('now', '+1 day'), apply_state='pending',
                error_code=NULL, error_message=NULL
            WHERE id=1
            """
        )
        expected_revision = read_selection_revision(connection)

    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "pending-fixed-runtime")
    monkeypatch.setattr(mihomo_runtime, "_run_compose_command", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_container_status", lambda: {"ok": True})
    monkeypatch.setattr(mihomo_runtime, "wait_for_mihomo_controller", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(selector, "_active_selector_runtime", lambda: (
        {"adapter_id": "mihomo", "capabilities": ["health", "list_servers", "apply_selector"]},
        SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", details={"selectors": {}}),
            list_servers=lambda: [],
            apply_server_to_selector=lambda *_args: (_ for _ in ()).throw(
                AssertionError("generation restore must prove membership without a selector PUT")
            ),
        ),
    ))
    callback_receipts = []

    def membership_proof(**kwargs):
        callback_receipts.append((kwargs["operation_id"], kwargs["expected_selection_revision"]))
        if failure == "exception":
            raise OSError("synthetic readback failure")
        if failure == "cas_drift":
            from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
            with db_session() as connection:
                assert advance_selection_revision(connection, expected_revision=expected_revision) is not None
        return {**kwargs, "selection_revision": kwargs["expected_selection_revision"],
                "ok": True, "config_membership_ok": True, "native_membership_ok": True,
                "logical_group_native_membership_ok": True,
                "vpn_global_now": "fixed-target" if failure == "selected" else "REJECT",
                "selected_fixed_target": failure == "selected"}

    monkeypatch.setattr(mihomo_runtime, "managed_runtime_operation_blocked", lambda *a, **kw: None)
    with (nullcontext() if failure == "missing_lock" else xray_writer_guard(timeout_seconds=5.0)):
        result = _REAL_RESTART(
            action="restart", selection_fenced=failure != "unfenced",
            expected_selection_revision=expected_revision + (1 if failure == "stale_revision" else 0),
            generation_verification_callback=membership_proof,
            operation_id="fixed-generation-operation",
        )

    if failure is not None:
        assert result["ok"] is False, result
        if failure in {"unfenced", "missing_lock", "stale_revision"}:
            assert callback_receipts == []
        return
    assert result["ok"] is True, result
    assert result["selector_restore"]["generation_materialization"] is True
    assert result["selector_restore"]["selected_fixed_target"] is False
    assert callback_receipts == [("fixed-generation-operation", expected_revision)]

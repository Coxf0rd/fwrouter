from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Callable
from typing import Any

import httpx

from fwrouter_api.adapters.managed_components import MIHOMO_AVAILABLE
from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER
from fwrouter_api.services.modules import managed_runtime_operation_blocked


if MIHOMO_AVAILABLE:
    from fwrouter_api.adapters import mihomo_http


MIHOMO_COMPOSE_FILE = Path("/opt/fwrouter-mihomo/docker-compose.yml")
MIHOMO_COMPOSE_SERVICE = "mihomo"
DOCKER_CLI_STATE_DIR = Path("/run/fwrouter-v2/docker-cli")


def _run_compose_command(args: list[str], *, timeout_seconds: float = 30) -> dict[str, Any]:
    if not MIHOMO_AVAILABLE:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "",
                "error_code": "MIHOMO_ADAPTER_UNAVAILABLE"}
    return mihomo_http.compose_command(MIHOMO_COMPOSE_FILE, DOCKER_CLI_STATE_DIR, args, timeout_seconds)


def get_mihomo_runtime_incarnation(*, timeout_seconds: float | None = None) -> str | None:
    """Read the container ID and StartedAt value as a restart fence."""
    if not MIHOMO_AVAILABLE or os.environ.get("FWROUTER_ENVIRONMENT", "production").strip().lower() == "test":
        return None
    return mihomo_http.container_incarnation(
        MIHOMO_COMPOSE_FILE, DOCKER_CLI_STATE_DIR, MIHOMO_COMPOSE_SERVICE, timeout_seconds,
    )


def get_mihomo_container_status() -> dict[str, Any]:
    """Return Docker Compose status for Mihomo without changing runtime state."""

    result = _run_compose_command(
        ["ps", MIHOMO_COMPOSE_SERVICE],
        timeout_seconds=20,
    )

    return {
        "compose_file": str(MIHOMO_COMPOSE_FILE),
        "service": MIHOMO_COMPOSE_SERVICE,
        "ok": result["ok"],
        "returncode": result["returncode"],
        "stdout": result["stdout"],
        "stderr": result["stderr"],
        **({"error_code": result["error_code"]} if result.get("error_code") else {}),
    }


def wait_for_mihomo_controller(
    *,
    timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 0.5,
    heartbeat: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Wait until the local Mihomo controller is reachable after restart."""

    if not MIHOMO_AVAILABLE:
        return {"ok": False, "attempts": 0, "policy_proven": False, "error_code": "MIHOMO_ADAPTER_UNAVAILABLE"}
    deadline = time.monotonic() + timeout_seconds
    attempts = 0
    last_readiness: dict[str, Any] | None = None

    while time.monotonic() < deadline:
        attempts += 1
        if heartbeat is not None:
            heartbeat()
        request_timeout = max(0.1, min(DEFAULT_MIHOMO_ADAPTER.timeout_seconds, deadline - time.monotonic()))
        try:
            readiness = DEFAULT_MIHOMO_ADAPTER.controller_ready(timeout_seconds=request_timeout)
            last_readiness = {"ok": bool(readiness.get("ok")), "version": readiness.get("version")}
        except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
            last_readiness = {"ok": False, "error_type": type(exc).__name__}
        if last_readiness.get("ok"):
            return {
                "ok": True,
                "attempts": attempts,
                "timeout_seconds": timeout_seconds,
                "readiness": last_readiness,
                "policy_proven": False,
            }
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(poll_interval_seconds, remaining))

    return {
        "ok": False,
        "attempts": attempts,
        "timeout_seconds": timeout_seconds,
        "readiness": last_readiness,
        "policy_proven": False,
        "error_code": "MIHOMO_CONTROLLER_NOT_READY",
        "error_message": "Mihomo controller did not become reachable after container restart.",
    }


def _restart_mihomo_container(
    *,
    action: str = "restart",
    heartbeat: Callable[[], None] | None = None,
    generation_verification_callback: Callable[..., dict[str, Any]] | None = None,
    operation_id: str | None = None,
    expected_selection_revision: int | None = None,
) -> dict[str, Any]:
    from fwrouter_api.services.selector import restore_mihomo_selector_state

    if generation_verification_callback is not None:
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
        from fwrouter_api.db.connection import db_session
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        if (not xray_writer_guard_is_held() or type(expected_selection_revision) is not int
                or not isinstance(operation_id, str) or not operation_id):
            return {"ok": False, "error_code": "MIHOMO_GENERATION_VERIFICATION_FENCE_REQUIRED"}
        with db_session() as connection:
            if read_selection_revision(connection) != expected_selection_revision:
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_REVISION_CONFLICT"}

    if action == "force_recreate":
        restart_result = _run_compose_command(
            ["up", "-d", "--force-recreate", MIHOMO_COMPOSE_SERVICE],
            timeout_seconds=60,
        )
    elif action == "restart":
        restart_result = _run_compose_command(
            ["restart", MIHOMO_COMPOSE_SERVICE],
            timeout_seconds=60,
        )
    else:
        raise ValueError(f"Unsupported Mihomo restart action: {action}")
    if heartbeat is not None:
        heartbeat()

    status_result = (get_mihomo_container_status() if restart_result["ok"]
                     else {"ok": False, "skipped": True})
    if heartbeat is not None:
        heartbeat()
    controller_wait = (wait_for_mihomo_controller(heartbeat=heartbeat) if status_result["ok"]
                       else {"ok": False, "skipped": True, "policy_proven": False})
    selector_restore = None
    if controller_wait["ok"]:
        if generation_verification_callback is None:
            selector_restore = restore_mihomo_selector_state(requested_by=f"mihomo_restart:{action}")
        else:
            try:
                proof = generation_verification_callback(
                    operation_id=operation_id,
                    expected_selection_revision=expected_selection_revision,
                )
            except Exception:
                proof = None
            proof_ok = bool(
                isinstance(proof, dict)
                and proof.get("ok") is True
                and proof.get("operation_id") == operation_id
                and proof.get("selection_revision") == expected_selection_revision
                and type(expected_selection_revision) is int
                and isinstance(operation_id, str)
                and operation_id
                and proof.get("config_membership_ok") is True
                and proof.get("native_membership_ok") is True
                and proof.get("logical_group_native_membership_ok") is True
                and proof.get("vpn_global_now") == "REJECT"
                and proof.get("selected_fixed_target") is False
            )
            with db_session() as connection:
                proof_ok = bool(proof_ok and read_selection_revision(connection) == expected_selection_revision)
            selector_restore = {
                "ok": proof_ok,
                "blocked": not proof_ok,
                "generation_materialization": True,
                "operation_id": operation_id,
                "selection_revision": expected_selection_revision,
                "config_membership_ok": bool(isinstance(proof, dict) and proof.get("config_membership_ok") is True),
                "native_membership_ok": bool(isinstance(proof, dict) and proof.get("native_membership_ok") is True),
                "logical_group_native_membership_ok": bool(
                    isinstance(proof, dict) and proof.get("logical_group_native_membership_ok") is True
                ),
                "vpn_global_now": "REJECT" if isinstance(proof, dict) and proof.get("vpn_global_now") == "REJECT" else None,
                "selected_fixed_target": False,
                "error_code": None if proof_ok else "MIHOMO_GENERATION_SELECTOR_PROOF_FAILED",
            }

    return {
        "compose_file": str(MIHOMO_COMPOSE_FILE),
        "service": MIHOMO_COMPOSE_SERVICE,
        "action": action,
        "restart": restart_result,
        "status": status_result,
        "controller_wait": controller_wait,
        "selector_restore": selector_restore,
        "ok": (
            restart_result["ok"]
            and status_result["ok"]
            and controller_wait["ok"]
            and (selector_restore is None or bool(selector_restore.get("ok")))
        ),
    }


def restart_mihomo_container(
    *,
    action: str = "restart",
    heartbeat: Callable[[], None] | None = None,
    selection_fenced: bool = False,
    expected_selection_revision: int | None = None,
    generation_verification_callback: Callable[..., dict[str, Any]] | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Restart Mihomo runtime with optional job heartbeat callback."""

    blocked = managed_runtime_operation_blocked(
        "vpn",
        error_code="MIHOMO_MANAGED_RUNTIME_REQUIRED",
        operation=f"mihomo_container_{action}",
    )
    if blocked is not None:
        return {
            **blocked,
            "compose_file": str(MIHOMO_COMPOSE_FILE),
            "service": MIHOMO_COMPOSE_SERVICE,
            "action": action,
        }

    if generation_verification_callback is not None and (
        not selection_fenced or not isinstance(operation_id, str) or not operation_id
    ):
        return {
            "ok": False,
            "action": action,
            "error_code": "MIHOMO_GENERATION_VERIFICATION_FENCE_REQUIRED",
        }

    if selection_fenced:
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
        from fwrouter_api.db.connection import db_session
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
        if not xray_writer_guard_is_held() or type(expected_selection_revision) is not int:
            return {"ok": False, "action": action, "error_code": "VPN_AUTO_SELECTION_FENCE_REQUIRED"}
        with db_session() as connection:
            if read_selection_revision(connection) != expected_selection_revision:
                return {"ok": False, "action": action, "error_code": "VPN_AUTO_SELECTION_REVISION_CONFLICT"}
        return _restart_mihomo_container(
            action=action,
            heartbeat=heartbeat,
            generation_verification_callback=generation_verification_callback,
            operation_id=operation_id,
            expected_selection_revision=expected_selection_revision,
        )

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_revision

    with xray_writer_guard(timeout_seconds=30.0):
        with db_session() as connection:
            revision = read_selection_revision(connection)
            next_revision = advance_selection_revision(connection, expected_revision=revision)
        if next_revision is None:
            return {
                "ok": False, "action": action,
                "error_code": "VPN_AUTO_SELECTION_REVISION_CONFLICT",
            }
        result = _restart_mihomo_container(action=action, heartbeat=heartbeat)
        return {**result, "selection_revision": next_revision}

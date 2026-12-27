"""Mihomo boundary types shared with Core even in a headless installation."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:5200"
DEFAULT_CONFIG_PATH = Path("/var/lib/fwrouter-v2/generated/mihomo/config.yaml")
DEFAULT_CONTOURS_PATH = Path("/var/lib/fwrouter-v2/generated/mihomo/contours.json")
NON_SERVER_PROXY_TARGETS = frozenset({"DIRECT", "REJECT", "REJECT-DROP", "PASS", "PASS-RULE", "COMPATIBLE"})


class MihomoRuntimeState(str, Enum):
    UNKNOWN = "unknown"
    NOT_CONFIGURED = "not_configured"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"
    DEGRADED = "degraded"
    PAUSED = "paused"


@dataclass(frozen=True)
class MihomoServer:
    """VPN server as exposed by Mihomo/provider inventory."""

    server_id: str
    server_name: str
    provider_name: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MihomoHealth:
    """Current Mihomo runtime health as seen by adapter."""

    runtime_state: MihomoRuntimeState
    active_server_id: str | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MihomoApplyResult:
    """Result of applying Mihomo active server/config."""

    ok: bool
    message: str
    active_server_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "active_server_id": self.active_server_id,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "details": self.details,
        }


@dataclass(frozen=True)
class MihomoDelayResult:
    """Result of checking latency through one Mihomo proxy."""

    ok: bool
    server_id: str
    delay_ms: int | None = None
    test_url: str = "https://www.gstatic.com/generate_204"
    timeout_ms: int = 5000
    error_code: str | None = None
    error_message: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "server_id": self.server_id,
            "delay_ms": self.delay_ms,
            "test_url": self.test_url,
            "timeout_ms": self.timeout_ms,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "details": self.details,
        }


class MihomoAdapter:
    """Base interface for Mihomo VPN egress integration."""

    def runtime_incarnation(self, *, timeout_seconds: float | None = None) -> str | None:
        from fwrouter_api.services.mihomo_runtime import get_mihomo_runtime_incarnation

        return (get_mihomo_runtime_incarnation() if timeout_seconds is None
                else get_mihomo_runtime_incarnation(timeout_seconds=timeout_seconds))

    def health(self) -> MihomoHealth:
        raise NotImplementedError

    def list_servers(self) -> list[MihomoServer]:
        raise NotImplementedError

    def get_active_server_id(self) -> str | None:
        raise NotImplementedError

    def apply_server(self, server_id: str) -> MihomoApplyResult:
        raise NotImplementedError

    def apply_server_to_selector(
        self,
        selector_name: str,
        server_id: str,
    ) -> MihomoApplyResult:
        raise NotImplementedError

    def get_proxy_state(self, proxy_name: str) -> dict[str, Any]:
        raise NotImplementedError

    def get_logical_group_state(self, logical_runtime_target: str) -> dict[str, Any]:
        raise NotImplementedError

    def get_recovery_selection_snapshot(self, logical_runtime_target: str, *, timeout_seconds: float = 1.5) -> dict[str, Any]:
        raise NotImplementedError

    # Provider-neutral health/recovery boundary.  Concrete adapters translate
    # these operations to their runtime-native API.
    def get_active_member_state(self, logical_runtime_target: str) -> dict[str, Any]:
        return self.get_logical_group_state(logical_runtime_target)

    def get_member_health(
        self, logical_runtime_target: str, member_runtime_identity: str
    ) -> dict[str, Any]:
        snapshot = self.get_logical_group_state(logical_runtime_target)
        member = next(
            (
                item
                for item in snapshot.get("members", [])
                if isinstance(item, dict)
                and str(item.get("runtime_identity") or "") == member_runtime_identity
            ),
            {"runtime_identity": member_runtime_identity, "status": "unknown"},
        )
        result = dict(member)
        result.setdefault("source", snapshot.get("evidence_source") or "runtime_native")
        result.setdefault(
            "freshness",
            "fresh" if result.get("status") in {"healthy", "failed"} and result.get("checked_at") else "unknown",
        )
        return result

    def get_member_latency(
        self, logical_runtime_target: str, member_runtime_identity: str
    ) -> int | None:
        value = self.get_member_health(logical_runtime_target, member_runtime_identity).get("latency_ms")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def request_member_reselection(
        self, logical_runtime_target: str, *, exclude_member_runtime_identity: str | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError

    def request_group_health_refresh(
        self,
        logical_runtime_target: str,
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        return self.probe_logical_group(logical_runtime_target, test_url=test_url, timeout_ms=timeout_ms)

    def get_logical_groups_state(
        self,
        logical_runtime_targets: list[str],
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def probe_logical_group(
        self,
        logical_runtime_target: str,
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def probe_logical_member(
        self,
        logical_runtime_target: str,
        member_runtime_identity: str,
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def probe_logical_groups(
        self,
        logical_runtime_targets: list[str],
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def check_delay(
        self,
        server_id: str,
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> MihomoDelayResult:
        raise NotImplementedError

    def check_port(self, port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
        raise NotImplementedError

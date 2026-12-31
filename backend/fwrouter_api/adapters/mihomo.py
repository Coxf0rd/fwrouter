"""Stable Mihomo API for full and headless backend packages."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

_DEFAULT_THREAD_POOL_EXECUTOR = ThreadPoolExecutor
from typing import Any

import httpx as httpx

from .managed_components import MIHOMO_AVAILABLE
from .mihomo_common import (
    DEFAULT_BASE_URL as DEFAULT_BASE_URL,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CONTOURS_PATH,
    NON_SERVER_PROXY_TARGETS as NON_SERVER_PROXY_TARGETS,
    MihomoAdapter, MihomoApplyResult, MihomoDelayResult, MihomoHealth, MihomoRuntimeState,
    MihomoServer,
)


class UnavailableMihomoAdapter(MihomoAdapter):
    """Report unknown evidence without contacting a controller or faking empty inventory."""

    config_path = DEFAULT_CONFIG_PATH
    contours_path = DEFAULT_CONTOURS_PATH
    timeout_seconds = 0.0

    def health(self) -> MihomoHealth:
        return MihomoHealth(MihomoRuntimeState.UNKNOWN, message="Mihomo adapter is absent.",
                            details={"adapter": "none", "error_code": "MIHOMO_ADAPTER_UNAVAILABLE"})

    def runtime_incarnation(self, *, timeout_seconds: float | None = None) -> None:
        return None

    def controller_ready(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return {"ok": False, "error_code": "MIHOMO_ADAPTER_UNAVAILABLE"}

    def get_active_server_id(self) -> None:
        return None

    def list_servers(self) -> list[MihomoServer]:
        raise OSError("MIHOMO_ADAPTER_UNAVAILABLE")

    def apply_server(self, server_id: str) -> MihomoApplyResult:
        return MihomoApplyResult(False, "Mihomo adapter is absent.", error_code="MIHOMO_ADAPTER_UNAVAILABLE")

    def apply_server_to_selector(self, selector_name: str, server_id: str) -> MihomoApplyResult:
        return self.apply_server(server_id)

    def check_delay(self, server_id: str, *, test_url: str = "https://www.gstatic.com/generate_204",
                    timeout_ms: int = 5000) -> MihomoDelayResult:
        return MihomoDelayResult(False, server_id, test_url=test_url, timeout_ms=timeout_ms,
                                 error_code="MIHOMO_ADAPTER_UNAVAILABLE")

    def check_port(self, port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
        return False


if MIHOMO_AVAILABLE:
    from .mihomo_http import DEFAULT_MIHOMO_ADAPTER as DEFAULT_MIHOMO_ADAPTER
    from .mihomo_http import MihomoHttpAdapter as MihomoHttpAdapter
else:
    MihomoHttpAdapter = None
    DEFAULT_MIHOMO_ADAPTER = UnavailableMihomoAdapter()

"""Source-installed provider definition. Runtime credentials are scoped to one binding."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..provider_base import RequestBudget
from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest


@runtime_checkable
class ProviderAdapter(Protocol):
    """Provider service boundary. Protocol parsing belongs to protocol adapters."""

    provider_id: str

    def get_configs(self, config_id: int | None = None, *, budget: RequestBudget | None = None, max_age_s: float | None = None) -> list[dict[str, object]]: ...

    def get_locations(self, *, budget: RequestBudget | None = None) -> list[dict[str, object]]: ...

    def discover(self, location_id: int, protocol: str, *, max_age_s: float = 10.0, budget: RequestBudget | None = None) -> list[dict[str, object]]: ...

    def get_server_stats(self, config_id: int, *, budget: RequestBudget | None = None) -> dict[str, object]: ...

    def switch_member(self, config_id: int, location_id: int, server_id: int, protocol: str, *, budget: RequestBudget | None = None) -> dict[str, object]: ...

    def change_protocol(self, config_id: int, location_id: int, protocol: str, *, budget: RequestBudget | None = None) -> dict[str, object]: ...

    @property
    def supported_protocols(self) -> tuple[str, ...]: ...

    def close(self) -> None: ...

    def record_operation_outcome(self, outcome: str) -> None: ...


@dataclass(frozen=True)
class ProviderDefinition:
    provider_id: str
    label: str
    factory: Callable[..., ProviderAdapter]
    protocols: Callable[[], tuple[str, ...]]
    parse_material: Callable[[str, dict[str, Any]], Any]
    validate_change: Callable[[str, dict[str, Any]], None] | None = None
    metrics: Callable[[], dict[str, Any]] | None = None
    bootstrap_key: Callable[[Any], str] | None = None
    bootstrap_binding: Callable[[Any], dict[str, Any] | None] | None = None
    contract_version: int = CONTRACT_VERSION

    def manifest(self) -> AdapterManifest:
        required = frozenset({"factory", "protocols", "parse_material"})
        optional = frozenset(name for name in ("validate_change", "metrics") if getattr(self, name) is not None)
        if not all(callable(getattr(self, name)) for name in required | optional):
            raise AdapterContractError("ADAPTER_HOOK_INVALID")
        if any(hook is not None and not callable(hook) for hook in (self.bootstrap_key, self.bootstrap_binding)):
            raise AdapterContractError("ADAPTER_HOOK_INVALID")
        return AdapterManifest("provider", self.provider_id, required, optional, self.contract_version)

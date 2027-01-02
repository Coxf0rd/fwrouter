from __future__ import annotations

from collections.abc import Callable
from threading import Lock
from types import MappingProxyType
from typing import Any

from fwrouter_api.adapters.provider_base import ProviderError, RequestBudget as RequestBudget
from fwrouter_api.adapters.registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry
from fwrouter_api.adapters.providers import DEFAULT_PROVIDER, PROVIDERS as _DEFINITIONS
from fwrouter_api.adapters.providers.base import ProviderAdapter as ProviderAdapter, ProviderDefinition


class ProviderRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}
        self._registry = AdapterRegistry(())
        self._lock = Lock()

    def register(self, adapter: ProviderAdapter) -> None:
        key = adapter.provider_id.strip().lower()
        operations = ("get_configs", "get_locations", "discover", "get_server_stats",
                      "switch_member", "change_protocol", "close", "record_operation_outcome")
        available = frozenset(name for name in operations if callable(getattr(adapter, name, None)))
        manifest = AdapterManifest("provider.instance", key, optional=available,
                                   contract_version=getattr(adapter, "contract_version", CONTRACT_VERSION))
        with self._lock:
            candidate = AdapterRegistry((*self._registry.discover(), manifest))
            self._adapters[key] = adapter
            self._registry = candidate

    def get(self, provider_id: str, *, version: int = CONTRACT_VERSION,
            requires: tuple[str, ...] = ()) -> ProviderAdapter:
        try:
            with self._lock:
                manifest = self._registry.select("provider.instance", provider_id.strip().lower(),
                                                 version=version, requires=requires)
                adapter = self._adapters[manifest.adapter_id]
        except AdapterContractError as exc:
            raise LookupError("provider adapter is not registered or compatible") from exc
        if (adapter.provider_id.strip().lower() != manifest.adapter_id
                or type(getattr(adapter, "contract_version", CONTRACT_VERSION)) is not int
                or getattr(adapter, "contract_version", CONTRACT_VERSION) != version
                or not all(callable(getattr(adapter, name, None)) for name in requires)):
            raise LookupError("provider adapter contract changed")
        return adapter

    def ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._adapters))


PROVIDER_REGISTRY = AdapterRegistry(item.manifest() for item in _DEFINITIONS)
_PROVIDERS = MappingProxyType({item.provider_id: item for item in _DEFINITIONS})


def _definition(provider_id: str, operation: str, version: int = CONTRACT_VERSION) -> ProviderDefinition:
    selected = PROVIDER_REGISTRY.select("provider", provider_id.strip().lower(),
                                        version=version, requires=(operation,))
    return _PROVIDERS[selected.adapter_id]


def provider_adapter(provider_id: str, binding_revision: str | int = "0", *,
                     settings_getter: Callable[[], object] | None = None,
                     client_factory: Callable[..., ProviderAdapter] | None = None,
                     source_ref: str | None = None, contract_version: int = CONTRACT_VERSION) -> ProviderAdapter:
    """Compose the configured concrete adapter at the service boundary."""
    try:
        definition = _definition(provider_id, "factory", contract_version)
    except AdapterContractError as exc:
        raise LookupError("provider adapter is not registered or compatible") from exc
    if source_ref is not None:
        from fwrouter_api.db.connection import db_session
        from fwrouter_api.db.provider_managed import get_bound_credential
        with db_session() as conn:
            bound = get_bound_credential(conn, source_ref, definition.provider_id)
        if bound is None:
            raise ProviderError("PROVIDER_NOT_CONFIGURED")
        key, revision = bound
        current = f"{source_ref}:{revision}"
        # Existing callers pass either a source-qualified revision or the
        # default zero for a fresh binding. Never pool two sources under zero.
        if str(binding_revision) not in {"0", str(revision), current}:
            raise ProviderError("PROVIDER_BINDING_REVISION_CONFLICT", retryable=True)
        binding_revision = current
    elif settings_getter is not None and definition.bootstrap_key is not None:
        # Explicit bootstrap/test composition only; runtime callers require source_ref.
        key = definition.bootstrap_key(settings_getter())
    else:
        key = None
    if not key:
        raise ProviderError("PROVIDER_NOT_CONFIGURED")
    if client_factory is None:
        client_factory = definition.factory
    return client_factory(key, binding_revision=str(binding_revision))


def supported_provider_protocols(provider_id: str) -> tuple[str, ...]:
    try:
        definition = _definition(provider_id, "protocols")
    except AdapterContractError:
        return ()
    return definition.protocols()


def parse_provider_material(provider_id: str, protocol: str, config: dict[str, object]) -> Any:
    try:
        definition = _definition(provider_id, "parse_material")
    except AdapterContractError as exc:
        raise ProviderError("PROVIDER_NOT_CONFIGURED") from exc
    return definition.parse_material(protocol, config)


def validate_provider_protocol_change(provider_id: str, protocol: str, current: dict[str, object]) -> None:
    try:
        validate = _definition(provider_id, "validate_change").validate_change
    except AdapterContractError as exc:
        raise ProviderError("PROVIDER_NOT_CONFIGURED") from exc
    if validate is None:
        raise ProviderError("PROVIDER_NOT_CONFIGURED")
    validate(protocol, current)


SUPPORTED_PROTOCOLS = {item.provider_id: item.protocols() for item in _DEFINITIONS}


def provider_metrics(provider_id: str) -> dict[str, object]:
    """Provider-neutral metrics projection with no account IDs or request payloads."""
    try:
        definition = _definition(provider_id, "metrics")
    except AdapterContractError:
        return {"provider_id": provider_id.strip().lower(), "available": False}
    if definition.metrics is None:
        return {"provider_id": definition.provider_id, "available": False}
    return {"provider_id": definition.provider_id, "available": True, **definition.metrics()}


def configured_provider_binding() -> dict[str, object] | None:
    """Operator configuration composition; Core receives a non-secret binding descriptor."""
    from fwrouter_api.core.config import get_settings
    settings = get_settings()
    for item in _DEFINITIONS:
        if item.bootstrap_binding is None:
            continue
        data = item.bootstrap_binding(settings)
        if data:
            return {**data, "provider_id": item.provider_id,
                    "supported_protocols": SUPPORTED_PROTOCOLS[item.provider_id]}
    return None


DEFAULT_PROVIDER_ID = DEFAULT_PROVIDER.provider_id if DEFAULT_PROVIDER is not None else None


def provider_choices() -> list[dict[str, str]]:
    return [{"id": item.provider_id, "label": item.label} for item in _DEFINITIONS]

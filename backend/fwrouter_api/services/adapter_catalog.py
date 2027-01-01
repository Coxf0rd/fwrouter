"""Read-only inventory of shipped adapter contracts, independent of configured instances.

Call discover_adapter_registry().discover() for metadata or select(family, adapter_id,
version=1, requires=(... ,)) on the returned registry for preflight. This does not
activate anything. Runtime dispatch must still select and fence the current owner.
"""
from __future__ import annotations

from fwrouter_api.adapters.dns_events import dns_events_registry
from fwrouter_api.adapters.external_services.catalog import EXTERNAL_REGISTRY
from fwrouter_api.adapters.metrics import metrics_registry
from fwrouter_api.adapters.metrics.sinks import metrics_sink_registry
from fwrouter_api.adapters.protocol_integration import protocol_registry
from fwrouter_api.adapters.registry import AdapterRegistry
from fwrouter_api.adapters.rule_sources import SOURCES
from fwrouter_api.adapters.subscription import SUBSCRIPTION_REGISTRY
from fwrouter_api.services.provider_adapters import PROVIDER_REGISTRY
from fwrouter_api.services.runtime_adapters import runtime_registry


def discover_adapter_registry() -> AdapterRegistry:
    """Snapshot metadata only. Excludes endpoints, factories, keys and live state."""
    return AdapterRegistry((
        *runtime_registry().discover(), *protocol_registry().discover(),
        *SUBSCRIPTION_REGISTRY.discover(), *PROVIDER_REGISTRY.discover(),
        *SOURCES.registry.discover(), *metrics_registry().discover(), *dns_events_registry().discover(),
        *EXTERNAL_REGISTRY.discover(), *metrics_sink_registry().discover(),
    ))

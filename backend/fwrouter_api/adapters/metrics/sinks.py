"""Reviewed metrics sink implementations and versioned dispatch.

Registrations are source code reviewed with their implementation. Discovery
exposes only manifests and grants no runtime or lifecycle authority.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import MappingProxyType

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry
from .transport import METRICS_SINK_ADAPTER_ID, _send_standard_http_push

SinkHandler = Callable[[dict[str, object], dict[str, object]], int]


@dataclass(frozen=True, slots=True)
class SinkRegistration:
    manifest: AdapterManifest
    send: SinkHandler

    def __post_init__(self) -> None:
        if self.manifest.family != "metrics.sink" or not callable(self.send):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        self.manifest.require(("push",))


_SINKS = (
    SinkRegistration(
        AdapterManifest("metrics.sink", METRICS_SINK_ADAPTER_ID, frozenset({"push"})),
        _send_standard_http_push,
    ),
)

# Validate the complete registration set before exposing any implementation.
_REGISTRY = AdapterRegistry(item.manifest for item in _SINKS)
_HANDLERS = MappingProxyType({item.manifest.adapter_id: item.send for item in _SINKS})


def metrics_sink_registry() -> AdapterRegistry:
    return _REGISTRY


def send_to_metrics_sink(adapter_id: str, config: dict[str, object], payload: dict[str, object], *,
                         version: int = CONTRACT_VERSION, requires: Iterable[str] = ("push",)) -> int:
    manifest = _REGISTRY.select("metrics.sink", adapter_id, version=version, requires=requires)
    manifest.require(("push",))
    return _HANDLERS[manifest.adapter_id](config, payload)

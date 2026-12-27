"""Source-installed JSON transformations for ordinary pull collectors.

A decoder receives decoded data only. Transport, identity, authorizations,
ownership and database writes stay with the caller.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry
from .roles import ROLE_OPERATIONS

DEFAULT_PAYLOAD_ADAPTER = "standard_json"
PULL_ROLES = frozenset({"management_client", "vpn_dataplane", "explicit_client_runtime", "network_source"})


@dataclass(frozen=True, slots=True)
class PayloadAdapter:
    adapter_id: str
    roles: frozenset[str]
    decode: Callable[[dict[str, Any]], dict[str, Any]]
    contract_version: int = CONTRACT_VERSION

    def manifest(self) -> AdapterManifest:
        if not callable(self.decode) or not self.roles or not self.roles <= PULL_ROLES:
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        return AdapterManifest("external.payload", self.adapter_id, frozenset({"decode"}),
                               self.roles, self.contract_version)

    def normalize(self, raw: dict[str, Any], role: str) -> dict[str, Any]:
        self.manifest().require((role,))
        try:
            payload = self.decode(raw)
        except Exception as exc:
            # Third-party errors may include response or credential fragments.
            raise AdapterContractError("EXTERNAL_PAYLOAD_DECODE_FAILED") from exc
        if not isinstance(payload, dict):
            raise AdapterContractError("EXTERNAL_PAYLOAD_INVALID")
        if "samples" in payload and "traffic_samples" in payload:
            raise AdapterContractError("EXTERNAL_PAYLOAD_AMBIGUOUS")
        samples = payload.get("traffic_samples", payload.get("samples", []))
        if not isinstance(samples, list) or not all(isinstance(item, dict) for item in samples):
            raise AdapterContractError("EXTERNAL_PAYLOAD_INVALID")
        if samples and "traffic_samples" not in ROLE_OPERATIONS[role]:
            raise AdapterContractError("EXTERNAL_PAYLOAD_TRAFFIC_UNSUPPORTED")
        return payload


def _client_list(payload: dict[str, Any]) -> dict[str, Any]:
    # The transport wraps a top-level JSON array as {"items": [...]}.
    clients = payload["items"]
    if not isinstance(clients, list) or not all(isinstance(item, dict) for item in clients):
        raise ValueError("Invalid client list.")
    return {"clients": clients, "status": payload.get("status", "ok")}


# Add a reviewed transformation here. It cannot change the collector role.
PAYLOAD_ADAPTERS = (
    PayloadAdapter(DEFAULT_PAYLOAD_ADAPTER, PULL_ROLES, lambda payload: payload),
    PayloadAdapter("client_list", frozenset({"network_source", "explicit_client_runtime"}), _client_list),
)
PAYLOAD_REGISTRY = AdapterRegistry(item.manifest() for item in PAYLOAD_ADAPTERS)


def select_payload_adapter(config: dict[str, Any], role: str) -> PayloadAdapter:
    selected = PAYLOAD_REGISTRY.select(
        "external.payload", config.get("payload_adapter", DEFAULT_PAYLOAD_ADAPTER),
        requires=("decode", role),
    )
    return next(item for item in PAYLOAD_ADAPTERS if item.adapter_id == selected.adapter_id)


def payload_choices(role: str) -> list[str]:
    return [item.adapter_id for item in PAYLOAD_REGISTRY.discover() if role in item.optional]

"""Single source of reviewed external identities, roles and contract versions."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from ipaddress import IPv4Network
import re
from typing import Any

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry
from fwrouter_api.core.private import load_family
from .management import EXTERNAL_MANAGEMENT_ADAPTERS as BUILTIN_EXTERNAL_MANAGEMENT_ADAPTERS
from .payloads import PAYLOAD_REGISTRY
from . import xray_client

EXTERNAL_INGRESS_ADAPTERS = tuple(load_family("external.ingress"))


@dataclass(frozen=True)
class ClientAdapter:
    contract: dict[str, Any]
    read_bindings: Callable[[], dict[str, dict[str, Any]]]
    materialize: Callable[..., dict[str, Any]]


EXTERNAL_CLIENT_ADAPTERS = (
    ClientAdapter(xray_client.XRAY_CLIENT_PROVIDER, xray_client.read_bindings, xray_client.materialize),
    *load_family("external.client"),
)
EXTERNAL_MANAGEMENT_ADAPTERS = (
    *BUILTIN_EXTERNAL_MANAGEMENT_ADAPTERS,
    *load_family("external.management"),
)


def client_adapter_for(contract: dict[str, Any] | None) -> ClientAdapter | None:
    if contract is None:
        return None
    return next((item for item in EXTERNAL_CLIENT_ADAPTERS if item.contract == contract), None)


def _validate_catalog() -> None:
    modules = set()
    for item in EXTERNAL_INGRESS_ADAPTERS:
        if not isinstance(item, dict) or not isinstance(item.get("provider"), str):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        module = item.get("module_concept") or item["provider"]
        if module in modules or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", module):
            raise AdapterContractError("ADAPTER_MODULE_INVALID")
        modules.add(module)
        if item["subject_type"] != "external_network_client" or not item.get("identity_kind"):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        for field in ("ingress_interface", "ingress_interface_prefix"):
            if item.get(field) and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", item[field]):
                raise AdapterContractError("ADAPTER_INTERFACE_INVALID")
        if item.get("payload_source_cidr"):
            IPv4Network(item["payload_source_cidr"], strict=False)
        if type(item.get("router_dns", False)) is not bool or (item.get("router_dns") and not (
            item.get("payload_source_cidr") and (item.get("ingress_interface") or item.get("ingress_interface_prefix"))
        )):
            raise AdapterContractError("ADAPTER_DNS_INVALID")
    for adapter in EXTERNAL_CLIENT_ADAPTERS:
        if not isinstance(adapter, ClientAdapter):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        if (not isinstance(adapter.contract, dict)
                or adapter.contract.get("subject_type") != "explicit_external_client"
                or not adapter.contract.get("runtime_binding")
                or not callable(adapter.read_bindings) or not callable(adapter.materialize)):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
    for item in EXTERNAL_MANAGEMENT_ADAPTERS:
        if (not isinstance(item, dict)
                or not isinstance(item.get("adapter_id"), str)
                or not isinstance(item.get("capabilities"), (tuple, list, frozenset, set))
                or not isinstance(item.get("contract_version"), int)):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
    for group in (EXTERNAL_INGRESS_ADAPTERS, tuple(item.contract for item in EXTERNAL_CLIENT_ADAPTERS)):
        kinds = [item.get("implementation_kind") or item["provider"] for item in group]
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", kind) for kind in kinds):
            raise AdapterContractError("ADAPTER_IDENTIFIER_INVALID")
        if len(set(kinds)) != len(kinds):
            raise AdapterContractError("ADAPTER_IMPLEMENTATION_DUPLICATE")


_validate_catalog()


def external_client_adapters() -> tuple[dict[str, Any], ...]:
    return tuple(deepcopy(item.contract) for item in EXTERNAL_CLIENT_ADAPTERS)


def _provider_manifests(family: str, items: tuple[dict[str, Any], ...], operation: str):
    for item in items:
        yield AdapterManifest(
            family, item["provider"], frozenset({operation}),
            contract_version=item.get("contract_version", CONTRACT_VERSION),
        )


# Validate before constructing a lookup dictionary. Duplicate providers must
# never overwrite an earlier observation contract.
EXTERNAL_REGISTRY = AdapterRegistry((
    *PAYLOAD_REGISTRY.discover(),
    *_provider_manifests("external.ingress", EXTERNAL_INGRESS_ADAPTERS, "observe"),
    *_provider_manifests("external.client", external_client_adapters(), "runtime_binding"),
    *(AdapterManifest(
        "external.management", item["adapter_id"], item["capabilities"],
        contract_version=item["contract_version"],
    ) for item in EXTERNAL_MANAGEMENT_ADAPTERS),
))


def external_ingress_adapters() -> tuple[dict[str, Any], ...]:
    return deepcopy(EXTERNAL_INGRESS_ADAPTERS)

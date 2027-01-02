from __future__ import annotations

from typing import Any

from fwrouter_api.services.external_provider_registry import (
    explicit_external_client_provider_contracts,
    external_ingress_provider_contract,
    external_ingress_provider_contracts,
)


NATIVE_INGRESS_SUBJECT_TYPES = frozenset({"lan"})
EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE = "external_network_client"
EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE = "explicit_external_client"
SYSTEM_SUBJECT_ROLE_BY_TYPE = {
    "docker": "docker_runtime",
    "host": "host_runtime",
    "fwrouter": "router_core",
}
SUBJECT_ROLE_BY_TYPE = {
    "lan": "lan_client",
    EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE: "external_network_source",
    EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE: "vless_client",
    **SYSTEM_SUBJECT_ROLE_BY_TYPE,
}
# The stored role survives disabling or removing the last ingress adapter.
# Actual observation and routing still require the installed provider contract.
EXTERNAL_INGRESS_SUBJECT_TYPES = frozenset({EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE})

TRANSPARENT_INGRESS_CLIENT_SUBJECT_TYPES = frozenset(
    {*NATIVE_INGRESS_SUBJECT_TYPES, *EXTERNAL_INGRESS_SUBJECT_TYPES}
)

EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPES = frozenset(
    str(provider["subject_type"])
    for provider in explicit_external_client_provider_contracts()
)

CLIENT_PLANE_SUBJECT_TYPES = frozenset(
    {*TRANSPARENT_INGRESS_CLIENT_SUBJECT_TYPES, *EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPES}
)

SYSTEM_SCOPED_SUBJECT_TYPES = frozenset({"host", "docker"})
CONTROL_PLANE_DIRECT_SAFE_SUBJECT_TYPES = frozenset({"host", "docker", "fwrouter"})
UI_ACTIVE_SUBJECT_TYPES = CLIENT_PLANE_SUBJECT_TYPES
SERVER_OVERRIDE_SUBJECT_TYPES = frozenset({
    *TRANSPARENT_INGRESS_CLIENT_SUBJECT_TYPES,
    *EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPES,
    *SYSTEM_SCOPED_SUBJECT_TYPES,
})


def subject_slug(value: str) -> str:
    return "".join(character.lower() if character.isalnum() else "-" for character in value).strip("-")


def external_ingress_contracts() -> list[dict[str, Any]]:
    return external_ingress_provider_contracts()


def external_ingress_contract(provider: str | None) -> dict[str, Any] | None:
    normalized = str(provider or "").strip().lower()
    contract = external_ingress_provider_contract(normalized)
    return dict(contract) if contract else None


def external_ingress_contract_by_module(module_concept: str | None) -> dict[str, Any] | None:
    normalized = str(module_concept or "").strip().lower()
    for contract in external_ingress_provider_contracts():
        contract_module = str(
            contract.get("module_concept") or contract.get("provider") or ""
        ).strip().lower()
        if contract_module == normalized:
            return dict(contract)
    return None


def explicit_external_client_contracts() -> list[dict[str, Any]]:
    return explicit_external_client_provider_contracts()


def transparent_ingress_contract(subject_type: str | None) -> dict[str, Any] | None:
    normalized = normalize_subject_type(subject_type)
    if normalized in NATIVE_INGRESS_SUBJECT_TYPES:
        return {
            "provider": "native_lan",
            "subject_type": normalized,
            "identity_kind": "ip_address",
        }
    matches = [item for item in external_ingress_provider_contracts() if item["subject_type"] == normalized]
    return dict(matches[0]) if len(matches) == 1 else None


def _implementation_kind(subject_type: str | None, implementation_kind: str | None) -> str:
    return str(implementation_kind or "").strip().lower()


def transparent_ingress_contract_for_subject(
    subject_type: str | None,
    implementation_kind: str | None,
) -> dict[str, Any] | None:
    normalized = normalize_subject_type(subject_type)
    if normalized in NATIVE_INGRESS_SUBJECT_TYPES:
        return transparent_ingress_contract(normalized)
    kind = _implementation_kind(subject_type, implementation_kind)
    for contract in external_ingress_provider_contracts():
        if (contract["subject_type"] == normalized
                and (contract.get("implementation_kind") or contract["provider"]) == kind):
            return dict(contract)
    return None


def external_network_source_display_contract(
    subject_type: str | None, implementation_kind: str | None = None,
) -> dict[str, Any] | None:
    contract = (
        transparent_ingress_contract_for_subject(subject_type, implementation_kind)
        if implementation_kind is not None else transparent_ingress_contract(subject_type)
    )
    if not contract or contract.get("provider") == "native_lan":
        return None
    provider = str(contract.get("provider") or "").strip().lower()
    module_concept = str(contract.get("module_concept") or provider).strip().lower()
    if not provider or not module_concept:
        return None
    label = str(contract.get("display_label") or provider.replace("_", " ").title()).strip()
    return {
        "system_id": f"external-network-{module_concept}",
        "label": label,
        "runtime_type": provider,
        "description": str(
            contract.get("description")
            or f"External network source discovered from {label} inventory."
        ),
        "location": str(contract.get("location") or "host"),
        "integration_mode": str(contract.get("integration_mode") or "command_probe"),
        "refresh_mode": str(contract.get("refresh_mode") or "interval"),
        "collector_config": dict(contract.get("collector_config") or {}),
    }


def stored_subject_types_for_filter(subject_type: str) -> tuple[str, ...]:
    return (normalize_subject_type(subject_type),)


def normalize_subject_type(subject_type: str | None) -> str:
    return str(subject_type or "").strip().lower()


def is_transparent_ingress_subject_type(subject_type: str | None) -> bool:
    return normalize_subject_type(subject_type) in TRANSPARENT_INGRESS_CLIENT_SUBJECT_TYPES


def is_explicit_external_client_subject_type(subject_type: str | None) -> bool:
    return normalize_subject_type(subject_type) in EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPES


def is_system_scoped_subject_type(subject_type: str | None) -> bool:
    return normalize_subject_type(subject_type) in SYSTEM_SCOPED_SUBJECT_TYPES


def subject_follows_global_mode(subject_type: str | None) -> bool:
    return is_transparent_ingress_subject_type(subject_type)


def explicit_external_client_contract(subject_type: str | None) -> dict[str, Any] | None:
    normalized = normalize_subject_type(subject_type)
    matches = [item for item in explicit_external_client_provider_contracts() if item["subject_type"] == normalized]
    return dict(matches[0]) if len(matches) == 1 else None


def explicit_external_client_contract_for_subject(
    subject_type: str | None,
    implementation_kind: str | None,
) -> dict[str, Any] | None:
    normalized = normalize_subject_type(subject_type)
    provider = _implementation_kind(subject_type, implementation_kind)
    for contract in explicit_external_client_provider_contracts():
        if (
            str(contract["subject_type"]) == normalized
            and str(contract.get("implementation_kind") or contract.get("provider") or "").strip().lower() == provider
        ):
            return dict(contract)
    return None


def explicit_external_client_runtime_binding(subject_type: str | None) -> str | None:
    contract = explicit_external_client_contract(subject_type)
    if contract is None:
        return None
    return str(contract.get("runtime_binding") or "").strip() or None


def explicit_external_client_allows_virtual_vpn_auto(subject_type: str | None) -> bool:
    contract = explicit_external_client_contract(subject_type)
    return bool(contract and contract.get("virtual_vpn_auto_override"))


def explicit_external_client_subject_allows_virtual_vpn_auto(
    subject_type: str | None,
    implementation_kind: str | None,
) -> bool:
    """Require the registered implementation contract for virtual Xray targets."""
    normalized = normalize_subject_type(subject_type)
    provider = str(implementation_kind or "").strip().lower()
    return any(
        str(contract.get("subject_type") or "") == normalized
        and str(contract.get("implementation_kind") or contract.get("provider") or "").strip().lower() == provider
        and bool(contract.get("virtual_vpn_auto_override"))
        for contract in explicit_external_client_provider_contracts()
    )


def explicit_external_client_uses_transparent_policy(subject_type: str | None) -> bool:
    contract = explicit_external_client_contract(subject_type)
    return bool(contract and contract.get("transparent_dataplane_policy"))


def subject_needs_transparent_policy(subject_type: str | None) -> bool:
    if is_explicit_external_client_subject_type(subject_type):
        return explicit_external_client_uses_transparent_policy(subject_type)
    return True


def watchdog_nft_subject_counter_prefixes() -> tuple[str, ...]:
    subject_types = sorted(
        {
            *TRANSPARENT_INGRESS_CLIENT_SUBJECT_TYPES,
            *SYSTEM_SCOPED_SUBJECT_TYPES,
        }
    )
    return tuple(f"{subject_type}_" for subject_type in subject_types) + ("fwrouter_global_",)

from __future__ import annotations

from copy import deepcopy
from typing import Any

from fwrouter_api.adapters.external_services.catalog import external_client_adapters, external_ingress_adapters


EXTERNAL_INGRESS_PROVIDERS: dict[str, dict[str, Any]] = {
    item["provider"]: item for item in external_ingress_adapters()
}


EXPLICIT_EXTERNAL_CLIENT_PROVIDERS: dict[str, dict[str, Any]] = {
    item["provider"]: item for item in external_client_adapters()
}


def external_ingress_provider_contracts() -> list[dict[str, Any]]:
    return [deepcopy(provider) for provider in EXTERNAL_INGRESS_PROVIDERS.values()]


def external_ingress_provider_contract(provider: str | None) -> dict[str, Any] | None:
    normalized = str(provider or "").strip().lower()
    contract = EXTERNAL_INGRESS_PROVIDERS.get(normalized)
    return deepcopy(contract) if contract else None


def explicit_external_client_provider_contracts() -> list[dict[str, Any]]:
    return [deepcopy(provider) for provider in EXPLICIT_EXTERNAL_CLIENT_PROVIDERS.values()]

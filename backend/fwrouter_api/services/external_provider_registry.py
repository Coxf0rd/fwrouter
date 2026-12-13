"""Compatibility facade for established external service contracts."""
from fwrouter_api.adapters.external_services.providers import (
    EXPLICIT_EXTERNAL_CLIENT_PROVIDERS, EXTERNAL_INGRESS_PROVIDERS,
    explicit_external_client_provider_contracts,
    external_ingress_provider_contract, external_ingress_provider_contracts,
)
__all__ = ["EXPLICIT_EXTERNAL_CLIENT_PROVIDERS", "EXTERNAL_INGRESS_PROVIDERS",
           "explicit_external_client_provider_contracts", "external_ingress_provider_contract",
           "external_ingress_provider_contracts"]

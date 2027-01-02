"""Load provider definitions from the installation-local adapter catalog."""
from __future__ import annotations

from fwrouter_api.adapters.registry import AdapterContractError
from fwrouter_api.adapters.providers.base import ProviderDefinition
from fwrouter_api.core.private import load_family

PROVIDERS = tuple(load_family("provider"))
if not all(isinstance(item, ProviderDefinition) for item in PROVIDERS):
    raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
DEFAULT_PROVIDER = PROVIDERS[0] if PROVIDERS else None

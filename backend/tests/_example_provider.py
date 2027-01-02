"""Test-only provider using the public subscription parser and adapter contract."""
from __future__ import annotations

from types import MappingProxyType

import pytest

from fwrouter_api.adapters.provider_base import ProviderError
from fwrouter_api.adapters.providers.base import ProviderDefinition
from fwrouter_api.adapters.registry import AdapterRegistry
from fwrouter_api.adapters.subscription import parse_subscription_payload

# Distinct external variants can share a runtime protocol family.
WIRE_VARIANTS = {"vless_variant_a": "vless-a", "trojan_variant_b": "trojan-b"}
FAMILIES = {
    "hysteria2": "hysteria2", "trojan": "trojan", "vless": "vless",
    "shadowsocks2022": "ss", "wireguard": "wireguard", "amneziawg2": "wireguard",
    **{key: variant.partition("-")[0] for key, variant in WIRE_VARIANTS.items()},
}


def parse_material(protocol, config):
    # Structured material is authoritative, even if a second URI is valid.
    source = next((config[key] for key in ("xray_config", "awg_config", "connection_url") if key in config), None)
    if not isinstance(source, str) or not source.strip():
        raise ProviderError("PROVIDER_PROTOCOL_VALIDATION_FAILED")
    result = parse_subscription_payload(source)
    if (not result.ok or len(result.servers) != 1 or result.metadata.get("unsupported_count")
            or result.servers[0].raw.get("type") != FAMILIES.get(protocol)
            or len((result.servers[0].raw.get("_fwrouter_topology") or {}).get("endpoints", ())) > 1):
        raise ProviderError("PROVIDER_PROTOCOL_VALIDATION_FAILED")
    return result


def validate_change(protocol, current):
    if protocol not in FAMILIES:
        raise ProviderError("PROVIDER_PROTOCOL_UNSUPPORTED")
    if current.get("is_extended_settings_enabled") is True or (
        "xray_config" in current and current.get("is_extended_settings_enabled") is not False
    ):
        raise ProviderError("PROVIDER_PROTOCOL_EXTENDED_SETTINGS_UNSUPPORTED")


def offline_factory(*args, **kwargs):
    raise AssertionError("an offline provider test must supply its own client")


def install_catalog(patch, factory, *, protocols=tuple(FAMILIES)):
    """Scope the same manifest to one unit test or the isolated acceptance worker."""
    from fwrouter_api.services import adapter_catalog, provider_adapters, provider_managed

    definition = ProviderDefinition(
        provider_id="example", label="Example", factory=factory,
        protocols=lambda: protocols, parse_material=parse_material,
        validate_change=validate_change, bootstrap_key=lambda settings: settings.fixture_key,
    )
    registry = AdapterRegistry((definition.manifest(),))
    patch.setattr(provider_adapters, "_DEFINITIONS", (definition,))
    patch.setattr(provider_adapters, "_PROVIDERS", MappingProxyType({"example": definition}))
    patch.setattr(provider_adapters, "PROVIDER_REGISTRY", registry)
    patch.setattr(adapter_catalog, "PROVIDER_REGISTRY", registry)
    for service in (provider_adapters, provider_managed):
        patch.setattr(service, "DEFAULT_PROVIDER_ID", definition.provider_id)
        patch.setattr(service, "SUPPORTED_PROTOCOLS", {definition.provider_id: definition.protocols()})
    return definition


@pytest.fixture
def provider_catalog(monkeypatch):
    return install_catalog(monkeypatch, offline_factory)

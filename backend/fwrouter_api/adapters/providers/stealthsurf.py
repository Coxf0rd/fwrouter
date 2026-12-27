"""Bind the reviewed service, material parser and legacy bootstrap settings."""

from .. import stealthsurf, stealthsurf_protocols
from .base import ProviderDefinition


def _key(settings):
    return settings.stealthsurf_api_key.get_secret_value()


def _binding(settings):
    if not _key(settings) or not settings.stealthsurf_config_id:
        return None
    return {"resource_id": settings.stealthsurf_config_id, "default_protocol": "hysteria2"}


PROVIDER = ProviderDefinition(
    "stealthsurf", "StealthSurf", stealthsurf.StealthSurfClient, stealthsurf_protocols.supported_protocols,
    stealthsurf_protocols.parse_material, stealthsurf_protocols.validate_change_preflight,
    stealthsurf.provider_metrics_snapshot, bootstrap_key=_key, bootstrap_binding=_binding,
)

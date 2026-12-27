"""Contracts and reviewed adapter definitions for external services."""

from .catalog import EXTERNAL_MANAGEMENT_ADAPTERS, external_ingress_adapters
from .tailscale import TAILSCALE_INGRESS_PROVIDER

__all__ = ["TAILSCALE_INGRESS_PROVIDER", "EXTERNAL_MANAGEMENT_ADAPTERS", "external_ingress_adapters"]

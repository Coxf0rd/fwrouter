"""Protocol-specific subscription contracts and their small generic dispatcher.

Each protocol implementation lives under ``adapters.protocols``. Runtime
health/latency remains owned by the active runtime adapter.
"""

from __future__ import annotations

from typing import Any

from .registry import AdapterContractError, AdapterRegistry

from fwrouter_api.adapters.protocols.base import (
    ProtocolHookResult,
    ProtocolIntegration,
    ProtocolIntegrationCapabilities,
    ProtocolNormalizationResult,
    ProtocolValidationIssue,
)
from .protocols.catalog import (
    HYSTERIA2, PROTOCOL_INTEGRATIONS, SHADOWSOCKS2022, TROJAN, VLESS_REALITY, WIREGUARD,
)


_BUILTINS = PROTOCOL_INTEGRATIONS
_BUILTIN_REGISTRY = AdapterRegistry(item.manifest() for item in _BUILTINS)


def protocol_registry(integrations: tuple[ProtocolIntegration, ...] | None = None) -> AdapterRegistry:
    selected = PROTOCOL_INTEGRATIONS if integrations is None else integrations
    if selected is _BUILTINS:
        return _BUILTIN_REGISTRY
    return AdapterRegistry(item.manifest() for item in selected)


def integration_for_proxy(
    proxy: dict[str, Any],
    *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolIntegration | None:
    selected = PROTOCOL_INTEGRATIONS if integrations is None else integrations
    protocol_registry(selected)  # Reject ambiguous identities before any matcher runs.
    matches = [item for item in selected if item.matches(proxy)]
    if len(matches) > 1:
        raise AdapterContractError("ADAPTER_MATCH_AMBIGUOUS")
    return matches[0] if matches else None


def normalize_protocol_proxy(
    proxy: dict[str, Any],
    *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolNormalizationResult:
    try:
        integration = integration_for_proxy(proxy, integrations=integrations)
    except AdapterContractError as exc:
        return ProtocolNormalizationResult(
            proxy={}, issues=(ProtocolValidationIssue(exc.code, "adapter"),), handled=True,
        )
    if integration is None:
        return ProtocolNormalizationResult(proxy=dict(proxy))
    return integration.normalize(proxy)


def _dispatch_format_hook(
    value: Any,
    *,
    hook_name: str,
    integrations: tuple[ProtocolIntegration, ...] | None,
) -> ProtocolNormalizationResult | None:
    selected = PROTOCOL_INTEGRATIONS if integrations is None else integrations
    try:
        registry = protocol_registry(selected)
    except AdapterContractError as exc:
        return ProtocolNormalizationResult(
            proxy={}, issues=(ProtocolValidationIssue(exc.code, "adapter"),), handled=True,
        )
    for integration in selected:
        manifest = registry.select("protocol", integration.capabilities.protocol)
        if hook_name not in manifest.optional:
            continue
        hook = getattr(integration, hook_name)
        try:
            result = hook(value)
            if (not isinstance(result, ProtocolHookResult) or type(result.handled) is not bool
                    or not isinstance(result.issues, tuple)
                    or not all(isinstance(issue, ProtocolValidationIssue) for issue in result.issues)
                    or (not result.handled and (result.proxy is not None or result.issues))):
                raise ValueError("Invalid protocol hook result.")
        except (ValueError, TypeError):
            return ProtocolNormalizationResult(
                proxy={}, issues=(ProtocolValidationIssue("invalid_protocol_payload", hook_name),), handled=True
            )
        if not result.handled:
            continue
        if result.issues:
            return ProtocolNormalizationResult(proxy={}, issues=result.issues, handled=True)
        if result.proxy is None:
            return ProtocolNormalizationResult(
                proxy={}, issues=(ProtocolValidationIssue("invalid_endpoint", hook_name),), handled=True
            )
        if not isinstance(result.proxy, dict) or not integration.matches(result.proxy):
            return ProtocolNormalizationResult(
                proxy={}, issues=(ProtocolValidationIssue("protocol_mismatch", hook_name),), handled=True,
            )
        return integration.normalize(result.proxy)
    return None


def parse_uri_protocol_proxy(
    uri: str,
    *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolNormalizationResult | None:
    return _dispatch_format_hook(uri, hook_name="parse_uri", integrations=integrations)


def parse_xray_protocol_outbound(
    outbound: dict[str, Any],
    *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolNormalizationResult | None:
    return _dispatch_format_hook(outbound, hook_name="parse_xray_outbound", integrations=integrations)


def project_mihomo_protocol_proxy(
    proxy: dict[str, Any], *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolHookResult:
    """Render one private Mihomo proxy. Leave unregistered native types to Mihomo."""
    normalized = normalize_protocol_proxy(proxy, integrations=integrations)
    if normalized.issues:
        return ProtocolHookResult(True, issues=normalized.issues)
    native = {key: value for key, value in normalized.proxy.items() if not key.startswith("_fwrouter")}
    return ProtocolHookResult(True, native)


def project_xray_protocol_outbound(
    proxy: dict[str, Any], *, tag: str,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolHookResult:
    """Build private config only. Never return credentials in diagnostics."""
    def failure(code: str) -> ProtocolHookResult:
        return ProtocolHookResult(True, issues=(ProtocolValidationIssue(code, "project_xray"),))

    try:
        if not isinstance(proxy, dict) or not isinstance(tag, str) or not tag.strip():
            return failure("invalid_endpoint")
        if "_fwrouter_topology" in proxy:
            topology = proxy["_fwrouter_topology"]
            if (not isinstance(topology, dict) or topology.get("kind") != "logical_profile"
                    or len(topology.get("endpoints", ())) != 1 or topology.get("balancers")
                    or topology.get("rules_count") or topology.get("unsupported")):
                return failure("unsupported_xray_topology")
            proxy = topology["endpoints"][0]["runtime"]
        integration = integration_for_proxy(proxy, integrations=integrations)
        if integration is None or integration.project_xray is None:
            return failure("projection_unavailable")
        issues = integration.validator(proxy)
        if issues:
            return failure("invalid_protocol_payload")
        result = integration.project_xray(dict(proxy))
        if (not isinstance(result, ProtocolHookResult) or result.handled is not True
                or result.issues or not isinstance(result.proxy, dict)
                or not isinstance(result.proxy.get("protocol"), str) or not result.proxy["protocol"].strip()
                or not isinstance(result.proxy.get("settings"), dict)
                or result.proxy.keys() - {"protocol", "settings", "streamSettings", "mux"}):
            return failure("invalid_xray_projection")
        return ProtocolHookResult(True, {**result.proxy, "tag": tag})
    except AdapterContractError as exc:
        return failure(exc.code)
    except Exception:
        return failure("unsupported_xray_options")


def parse_ini_protocol_payload(
    text: str,
    *,
    integrations: tuple[ProtocolIntegration, ...] | None = None,
) -> ProtocolNormalizationResult | None:
    return _dispatch_format_hook(text, hook_name="parse_ini", integrations=integrations)


def protocol_capabilities_for_proxy(proxy: dict[str, Any]) -> ProtocolIntegrationCapabilities | None:
    integration = integration_for_proxy(proxy)
    return integration.capabilities if integration else None


__all__ = [
    "ProtocolIntegration",
    "ProtocolIntegrationCapabilities",
    "ProtocolHookResult",
    "ProtocolNormalizationResult",
    "ProtocolValidationIssue",
    "PROTOCOL_INTEGRATIONS",
    "VLESS_REALITY",
    "HYSTERIA2",
    "TROJAN",
    "SHADOWSOCKS2022",
    "WIREGUARD",
    "protocol_registry",
    "integration_for_proxy",
    "normalize_protocol_proxy",
    "parse_uri_protocol_proxy",
    "parse_xray_protocol_outbound",
    "project_xray_protocol_outbound",
    "project_mihomo_protocol_proxy",
    "parse_ini_protocol_payload",
    "protocol_capabilities_for_proxy",
]

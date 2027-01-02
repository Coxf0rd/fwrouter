from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

import yaml

from fwrouter_api.services.mihomo_config_paths import (
    DEFAULT_FULL_VPN_TCP_REDIR_PORT,
    DEFAULT_FULL_VPN_UDP_TPROXY_PORT,
    DEFAULT_TRANSPARENT_TCP_REDIR_PORT,
    DEFAULT_TRANSPARENT_UDP_TPROXY_PORT,
    EXPLICIT_MIXED_LISTENER_BIND,
    EXPLICIT_MIXED_LISTENER_NAME,
    EXPLICIT_MIXED_LISTENER_PORT,
    FULL_VPN_REDIR_LISTENER_NAME,
    FULL_VPN_RULE_NAME,
    FULL_VPN_TPROXY_LISTENER_NAME,
    UNSUPPORTED_INBOUND_KEYS,
    MAX_BASE_CONFIG_BYTES,
    TRANSPARENT_BIND_ADDRESS,
    TRANSPARENT_REDIR_LISTENER_NAME,
    TRANSPARENT_TPROXY_LISTENER_NAME,
    TRANSPARENT_TPROXY_RULE_NAME,
    XRAY_MIHOMO_LISTENER_PREFIX,
    _resolved_base_config_path,
    _resolved_contours_path,
    _resolved_debug_dir,
    _resolved_last_good_mihomo_dir,
    _resolve_proxy_bypass_mark_value,
)
from fwrouter_api.services.mihomo_config_yaml import (
    MihomoYamlError,
    MihomoYamlLimitError,
    load_mihomo_yaml_mapping,
)


def _normalize_proxy_list(config: dict[str, Any]) -> dict[str, Any]:
    proxies = config.get("proxies")
    if isinstance(proxies, list):
        normalized_proxies: list[dict[str, Any]] = []
        for proxy in proxies:
            if not isinstance(proxy, dict):
                continue
            normalized = dict(proxy)
            proxy_type = normalized.get("type")
            if isinstance(proxy_type, str):
                normalized["type"] = proxy_type.lower()
            normalized_proxies.append(normalized)
        config["proxies"] = normalized_proxies
    return config


def _has_valid_proxy_definitions(config: dict[str, Any]) -> bool:
    proxies = config.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        return False
    first_proxy = next((proxy for proxy in proxies if isinstance(proxy, dict)), None)
    if first_proxy is None:
        return False
    has_valid_first_proxy = bool(
        str(first_proxy.get("type") or "").strip().lower()
        and str(first_proxy.get("server") or "").strip()
    )
    proxy_groups = config.get("proxy-groups")
    has_vpn_global = isinstance(proxy_groups, list) and any(
        isinstance(group, dict) and str(group.get("name") or "").strip() == "vpn-global"
        for group in proxy_groups
    )
    return has_valid_first_proxy and has_vpn_global


def _candidate_base_config_paths() -> list[Path]:
    paths: list[Path] = [Path(_resolved_base_config_path())]

    last_good_dir = _resolved_last_good_mihomo_dir()
    if last_good_dir.exists():
        for candidate in sorted(last_good_dir.glob("config.*.yaml"), reverse=True):
            if candidate not in paths:
                paths.append(candidate)

    debug_dir = _resolved_debug_dir()
    if debug_dir.exists():
        for candidate in sorted(debug_dir.glob("*/mihomo-config.yaml"), reverse=True):
            if candidate not in paths:
                paths.append(candidate)

    previous = last_good_dir / "config.previous.yaml"
    if previous not in paths:
        paths.append(previous)

    return paths


def _load_base_config() -> dict[str, Any]:
    config: dict[str, Any] = {}
    candidates = _candidate_base_config_paths()
    primary = Path(_resolved_base_config_path())
    for candidate in candidates:
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            if candidate == primary:
                raise
            continue
        try:
            loaded = load_mihomo_yaml_mapping(candidate, max_bytes=MAX_BASE_CONFIG_BYTES)
        except MihomoYamlLimitError:
            # An existing current base is authoritative. Falling through to a
            # stale last-good because it crossed an obsolete safety threshold
            # could silently change the generated runtime projection.
            if candidate == primary:
                raise
            continue
        except MihomoYamlError:
            if candidate == primary:
                raise
            continue
        if not isinstance(loaded, dict):
            continue
        normalized = _normalize_proxy_list(dict(loaded))
        if _has_valid_proxy_definitions(normalized):
            config = normalized
            break
        if not config:
            config = normalized
    config["routing-mark"] = _resolve_proxy_bypass_mark_value()
    return config


def _load_contours() -> dict[str, Any]:
    contours_path = _resolved_contours_path()
    if not contours_path.exists():
        return {}
    try:
        loaded = yaml.safe_load(contours_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _collect_xray_handoff_assignments() -> list[dict[str, Any]]:
    from fwrouter_api.services.xray import collect_xray_runtime_bindings
    from fwrouter_api.services.xray_handoff import build_xray_handoff_assignments
    from fwrouter_api.services.xray_runtime_state import _load_xray_bindings_state

    current = build_xray_handoff_assignments(collect_xray_runtime_bindings())
    by_listener = {str(item["listener_name"]): item for item in current}

    # Inventory is persisted before Xray profile convergence. Retain listeners
    # from the last applied binding state while that candidate is in flight so
    # an already running Xray config never loses its downstream SOCKS handoff.
    state = _load_xray_bindings_state()
    for binding in state.get("bindings") or []:
        if not isinstance(binding, dict) or binding.get("status") != "applied":
            continue
        handoff = binding.get("handoff") if isinstance(binding.get("handoff"), dict) else {}
        listener_name = str(handoff.get("listener_name") or "").strip()
        selected_server_id = str(binding.get("selected_server_id") or "").strip()
        if not listener_name or not selected_server_id or listener_name in by_listener:
            continue
        try:
            port = int(handoff.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if port <= 0:
            continue
        by_listener[listener_name] = {
            "selected_server_id": selected_server_id,
            "listener_name": listener_name,
            "listen": str(handoff.get("listen") or "172.18.0.1"),
            "port": port,
            "tag": str(handoff.get("outbound_tag") or ""),
            "proxy": str(binding.get("handoff_proxy_name") or selected_server_id),
            "client_emails": [str(binding.get("client_email") or "")],
        }

    return list(by_listener.values())


def _build_xray_handoff_listeners(assignments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    listeners: list[dict[str, Any]] = []
    for assignment in assignments:
        listeners.append(
            {
                "name": assignment["listener_name"],
                "type": "mixed",
                "listen": assignment["listen"],
                "port": int(assignment["port"]),
                "udp": True,
                "proxy": str(assignment.get("proxy") or assignment["selected_server_id"]),
            }
        )
    return listeners


def _resolve_transparent_tproxy_port() -> int:
    contours = _load_contours()
    transparent = contours.get("transparent_vpn") if isinstance(contours, dict) else None
    redir_port = transparent.get("redir_port") if isinstance(transparent, dict) else None
    tproxy_port = transparent.get("tproxy_port") if isinstance(transparent, dict) else None
    if (
        isinstance(tproxy_port, int)
        and tproxy_port > 0
        and isinstance(redir_port, int)
        and redir_port > 0
        and tproxy_port != redir_port
    ):
        return int(tproxy_port)
    if not isinstance(tproxy_port, int) or tproxy_port <= 0:
        tproxy_port = DEFAULT_TRANSPARENT_UDP_TPROXY_PORT
    # Legacy contours stored a single tproxy_port=5202 for all transparent
    # ingress. Split-port contour upgrades that legacy value to
    # redir=5202/tproxy=5203 instead of reusing 5202 twice.
    if int(tproxy_port) == DEFAULT_TRANSPARENT_TCP_REDIR_PORT:
        return DEFAULT_TRANSPARENT_UDP_TPROXY_PORT
    return int(tproxy_port)


def _build_explicit_mixed_listener() -> dict[str, Any]:
    return {
        "name": EXPLICIT_MIXED_LISTENER_NAME,
        "type": "mixed",
        "port": EXPLICIT_MIXED_LISTENER_PORT,
        "listen": EXPLICIT_MIXED_LISTENER_BIND,
        "proxy": "vpn-global",
    }


def _resolve_transparent_bind_address() -> str:
    return TRANSPARENT_BIND_ADDRESS


def _transparent_bind_address_valid(value: str | None) -> bool:
    bind = str(value or "").strip()
    if not bind:
        return False
    if bind == TRANSPARENT_BIND_ADDRESS:
        return True
    try:
        parsed = ipaddress.ip_address(bind)
    except ValueError:
        return False
    return parsed.version == 4 and not parsed.is_loopback


def _resolve_transparent_redir_port() -> int:
    contours = _load_contours()
    transparent = contours.get("transparent_vpn") if isinstance(contours, dict) else None
    redir_port = transparent.get("redir_port") if isinstance(transparent, dict) else None
    if not isinstance(redir_port, int) or redir_port <= 0:
        unsupported_tproxy_port = transparent.get("tproxy_port") if isinstance(transparent, dict) else None
        if isinstance(unsupported_tproxy_port, int) and unsupported_tproxy_port > 0:
            redir_port = unsupported_tproxy_port
        else:
            redir_port = DEFAULT_TRANSPARENT_TCP_REDIR_PORT
    return int(redir_port)


def _managed_transparent_redir_port() -> int:
    return _resolve_transparent_redir_port()


def _managed_transparent_tproxy_port() -> int:
    return _resolve_transparent_tproxy_port()


def _managed_full_vpn_redir_port() -> int:
    return DEFAULT_FULL_VPN_TCP_REDIR_PORT


def _managed_full_vpn_tproxy_port() -> int:
    return DEFAULT_FULL_VPN_UDP_TPROXY_PORT


def _build_managed_transparent_listeners(bind_address: str) -> list[dict[str, Any]]:
    return [
        {
            "name": TRANSPARENT_REDIR_LISTENER_NAME,
            "type": "redir",
            "listen": bind_address,
            "port": _managed_transparent_redir_port(),
            "rule": TRANSPARENT_TPROXY_RULE_NAME,
        },
        {
            "name": TRANSPARENT_TPROXY_LISTENER_NAME,
            "type": "tproxy",
            "listen": bind_address,
            "port": _managed_transparent_tproxy_port(),
            "rule": TRANSPARENT_TPROXY_RULE_NAME,
            "udp": True,
        },
        {
            "name": FULL_VPN_REDIR_LISTENER_NAME,
            "type": "redir",
            "listen": bind_address,
            "port": _managed_full_vpn_redir_port(),
            "rule": FULL_VPN_RULE_NAME,
        },
        {
            "name": FULL_VPN_TPROXY_LISTENER_NAME,
            "type": "tproxy",
            "listen": bind_address,
            "port": _managed_full_vpn_tproxy_port(),
            "rule": FULL_VPN_RULE_NAME,
            "udp": True,
        },
    ]


def _ensure_fwrouter_sniffer(base_config: dict[str, Any]) -> None:
    """Keep sniffed names for policy without dialing an ECH outer name.

    REDIR and TPROXY supply the destination. TLS and QUIC can expose a shared
    cover name instead of the requested host. Only plain HTTP may recover
    the target from its Host header.
    """
    previous = base_config.get("sniffer")
    sniffer = dict(previous) if isinstance(previous, dict) else {}
    protocols = sniffer.get("sniff")
    sniff = dict(protocols) if isinstance(protocols, dict) else {}

    # Mihomo folds protocol names to uppercase. A second spelling with an
    # old override would otherwise win or lose according to Go map order.
    for name in list(sniff):
        canonical = str(name).upper()
        if canonical in ("HTTP", "TLS", "QUIC") and name != canonical:
            options = sniff.pop(name)
            sniff.setdefault(canonical, options)

    for name, ports in (("HTTP", [80, 8080]), ("TLS", [443, 8443]), ("QUIC", [443, 8443])):
        options = sniff.get(name)
        entry = dict(options) if isinstance(options, dict) else {}
        entry["ports"] = ports
        entry["override-destination"] = name == "HTTP"
        sniff[name] = entry

    sniffer["enable"] = True
    sniffer["force-dns-mapping"] = True
    sniffer["parse-pure-ip"] = True
    sniffer["override-destination"] = False
    sniffer["sniff"] = sniff
    base_config["sniffer"] = sniffer


def _sniffer_preserves_destination(config: dict[str, Any]) -> bool:
    """Reject stale candidates that can still replace TLS or QUIC targets."""
    sniffer = config.get("sniffer")
    if not isinstance(sniffer, dict) or not sniffer.get("enable"):
        return True
    default = sniffer.get("override-destination", True)
    protocols = sniffer.get("sniff")
    if not isinstance(protocols, dict) or not protocols:
        return default is False
    for name, options in protocols.items():
        if str(name).upper() in ("TLS", "QUIC"):
            if not isinstance(options, dict) or options.get("override-destination", default) is not False:
                return False
    return True


def _sanitize_fwrouter_managed_inbounds(base_config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Remove unsupported inbound state that must not leak from base config."""

    removed_top_level_keys: list[str] = []
    for unsupported_key in UNSUPPORTED_INBOUND_KEYS:
        if unsupported_key in base_config:
            removed_top_level_keys.append(unsupported_key)
            base_config.pop(unsupported_key, None)

    existing_listeners = base_config.get("listeners") if isinstance(base_config.get("listeners"), list) else []
    preserved_listeners: list[dict[str, Any]] = []
    removed_listener_names: list[str] = []
    for listener in existing_listeners:
        if not isinstance(listener, dict):
            continue
        listener_name = str(listener.get("name") or "")
        if listener_name.startswith(XRAY_MIHOMO_LISTENER_PREFIX):
            removed_listener_names.append(listener_name)
            continue
        if listener_name in {
            EXPLICIT_MIXED_LISTENER_NAME,
            TRANSPARENT_REDIR_LISTENER_NAME,
            TRANSPARENT_TPROXY_LISTENER_NAME,
            FULL_VPN_REDIR_LISTENER_NAME,
            FULL_VPN_TPROXY_LISTENER_NAME,
        }:
            removed_listener_names.append(listener_name)
            continue
        preserved_listeners.append(dict(listener))

    base_config["listeners"] = preserved_listeners
    return base_config, {
        "removed_top_level_keys": removed_top_level_keys,
        "removed_listener_names": removed_listener_names,
    }

"""Private Xray outbound builders. Reject options that cannot be preserved."""

from __future__ import annotations

from typing import Any

from .base import ProtocolHookResult

TLS_FIELDS = {"sni", "servername", "skip-cert-verify", "alpn"}
STREAM_FIELDS = TLS_FIELDS | {
    "network", "tls", "security", "client-fingerprint", "reality-opts", "ws-opts", "grpc-opts", "xhttp-opts",
}


def check_fields(proxy: dict, fields: set[str]) -> None:
    allowed = fields | {"name", "type", "protocol", "udp"}
    if any(key not in allowed and not key.startswith("_fwrouter_") for key in proxy):
        raise ValueError
    if proxy.get("udp", True) is not True or proxy.get("_fwrouter_udp_capability") == "unsupported":
        raise ValueError
    if "type" in proxy and "protocol" in proxy and proxy["type"] != proxy["protocol"]:
        raise ValueError


def string(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
        raise ValueError
    return value


def endpoint(proxy: dict) -> dict:
    port = proxy["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    return {"address": string(proxy["server"]), "port": port}


def output(protocol: str, settings: dict, stream: dict | None = None) -> ProtocolHookResult:
    outbound = {"protocol": protocol, "settings": settings}
    if stream is not None:
        outbound["streamSettings"] = stream
    return ProtocolHookResult(True, outbound)


def tls_settings(proxy: dict) -> dict:
    settings = {}
    if "sni" in proxy and "servername" in proxy and proxy["sni"] != proxy["servername"]:
        raise ValueError
    if "sni" in proxy or "servername" in proxy:
        settings["serverName"] = string(proxy.get("sni", proxy.get("servername")))
    if "client-fingerprint" in proxy:
        settings["fingerprint"] = string(proxy["client-fingerprint"])
    if "skip-cert-verify" in proxy:
        if type(proxy["skip-cert-verify"]) is not bool:
            raise ValueError
        settings["allowInsecure"] = proxy["skip-cert-verify"]
    if "alpn" in proxy:
        if not isinstance(proxy["alpn"], list):
            raise ValueError
        settings["alpn"] = [string(value) for value in proxy["alpn"]]
    return settings


def stream_settings(proxy: dict, *, require_tls: bool) -> dict:
    network = proxy.get("network", "tcp")
    if network not in {"tcp", "ws", "grpc", "xhttp"}:
        raise ValueError
    opts_key = f"{network}-opts"
    if ({"grpc-opts", "ws-opts", "xhttp-opts"} - {opts_key}) & proxy.keys():
        raise ValueError
    opts = proxy.get(opts_key, {})
    if not isinstance(opts, dict):
        raise ValueError
    default = "tls" if require_tls or proxy.get("tls") else "none"
    security = proxy.get("security") or ("reality" if "reality-opts" in proxy else default)
    if "tls" in proxy and proxy["tls"] is not (security != "none"):
        raise ValueError
    if ("reality-opts" in proxy) != (security == "reality"):
        raise ValueError
    stream = {"network": network, "security": security}
    tls = tls_settings(proxy)
    if security == "reality":
        reality = proxy["reality-opts"]
        if (not isinstance(reality, dict) or reality.keys() - {"short-id", "public-key"}
                or "alpn" in tls or tls.pop("allowInsecure", False)):
            raise ValueError
        tls.setdefault("fingerprint", "chrome")
        short_id = reality.get("short-id") or ""
        if not isinstance(short_id, str) or len(short_id) > 16 or len(bytes.fromhex(short_id)) * 2 != len(short_id):
            raise ValueError
        stream["realitySettings"] = {**tls, "publicKey": string(reality["public-key"]), "shortId": short_id}
    elif security == "tls":
        stream["tlsSettings"] = tls
    elif security != "none" or require_tls or tls:
        raise ValueError

    if network == "grpc":
        service = opts.get("grpc-service-name", "")
        if opts.keys() - {"grpc-service-name"} or not isinstance(service, str):
            raise ValueError
        stream["grpcSettings"] = {"serviceName": service}
    elif network == "ws":
        headers = opts.get("headers", {})
        if opts.keys() - {"path", "headers"} or not isinstance(headers, dict):
            raise ValueError
        stream["wsSettings"] = {
            "path": string(opts.get("path", "/")),
            "headers": {string(key): string(value) for key, value in headers.items()},
        }
    elif network == "xhttp":
        if opts.keys() - {"path", "host", "mode"}:
            raise ValueError
        stream["xhttpSettings"] = {key: string(value) for key, value in opts.items()}
    return stream

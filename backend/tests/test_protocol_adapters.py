from __future__ import annotations

import pytest

from fwrouter_api.adapters.protocol_integration import (
    ProtocolValidationIssue,
    normalize_protocol_proxy,
    parse_uri_protocol_proxy,
    parse_xray_protocol_outbound,
)
from fwrouter_api.adapters.subscription import (
    SubscriptionFetchResult,
    SubscriptionRefreshStatus,
    choose_preferred_fetch_result,
    detect_subscription_payload,
    parse_subscription_payload,
)


def test_trojan_uri_normalizes_tls_transport_and_rejects_unknown_security() -> None:
    parsed = parse_uri_protocol_proxy(
        "trojan://secret@edge.example:443?security=tls&sni=front.example&type=ws&path=%2Fgate&host=cdn.example#node"
    )
    assert parsed is not None and parsed.issues == ()
    assert parsed.proxy["type"] == "trojan"
    assert parsed.proxy["network"] == "ws"
    assert parsed.proxy["ws-opts"] == {"path": "/gate", "headers": {"Host": "cdn.example"}}
    assert parsed.proxy["sni"] == "front.example"

    rejected = parse_uri_protocol_proxy("trojan://secret@edge.example:443?security=xtls#node")
    assert rejected is not None
    assert [(issue.code, issue.field) for issue in rejected.issues] == [("unsupported_security", "security")]


def test_trojan_and_vless_reality_reject_native_validator_transport_blind_spots() -> None:
    trojan = normalize_protocol_proxy({
        "type": "trojan", "server": "edge.example", "port": 443, "password": "secret", "network": "xhttp"
    })
    vless = normalize_protocol_proxy({
        "type": "vless", "server": "edge.example", "port": 443, "uuid": "id", "security": "reality",
        "network": "quic", "reality-opts": {},
    })
    assert [(issue.code, issue.field) for issue in trojan.issues] == [("unsupported_transport", "network")]
    assert [(issue.code, issue.field) for issue in vless.issues] == [("unsupported_transport", "network")]

    from fwrouter_api.adapters.protocol_integration import parse_xray_protocol_outbound
    xray_trojan = parse_xray_protocol_outbound({
        "protocol": "trojan", "settings": {"servers": [{"address": "edge.example", "port": 443, "password": "secret"}]},
        "streamSettings": {"network": "xhttp", "security": "none"},
    })
    assert xray_trojan is not None
    assert [(issue.code, issue.field) for issue in xray_trojan.issues] == [
        ("unsupported_security", "streamSettings.security")
    ]


def test_shadowsocks2022_uri_projects_to_mihomo_ss() -> None:
    parsed = parse_uri_protocol_proxy(
        "ss://2022-blake3-aes-128-gcm:YWJjZGVmZ2hpamtsbW5vcA==@ss.example:8388#Oslo"
    )
    assert parsed is not None and parsed.issues == ()
    assert parsed.proxy == {
        "type": "ss", "name": "Oslo", "server": "ss.example", "port": 8388,
        "cipher": "2022-blake3-aes-128-gcm", "password": "YWJjZGVmZ2hpamtsbW5vcA==",
    }

    bad_key = parse_uri_protocol_proxy(
        "ss://2022-blake3-aes-128-gcm:YWJj@ss.example:8388#Oslo"
    )
    assert bad_key is not None
    assert [(issue.code, issue.field) for issue in bad_key.issues] == [
        ("invalid_credential", "password")
    ]

    from fwrouter_api.adapters.protocol_integration import parse_xray_protocol_outbound
    xray = parse_xray_protocol_outbound({
        "protocol": "shadowsocks", "tag": "ss", "settings": {"servers": [{
            "address": "ss.example", "port": 8388,
            "method": "2022-blake3-aes-128-gcm", "password": "YWJjZGVmZ2hpamtsbW5vcA==",
        }]},
    })
    assert xray is not None and xray.issues == ()
    assert xray.proxy["type"] == "ss"
    assert xray.proxy["cipher"] == "2022-blake3-aes-128-gcm"


def test_wireguard_yaml_awg2_normalizes_and_rejects_v3_security_fields() -> None:
    source = {
        "type": "wireguard", "name": "wg", "server": "wg.example", "port": 51820,
        "ip": "10.0.0.2/32", "private-key": "private", "public-key": "public", "udp": True,
        "amnezia-wg-option": {"version": 2, "jc": 4, "jmin": 40, "jmax": 80, "s1": 1, "h1": "100-200", "i1": "noise"},
    }
    parsed = normalize_protocol_proxy(source)
    assert parsed.issues == ()
    assert parsed.proxy["amnezia-wg-option"]["version"] == 2

    v3 = normalize_protocol_proxy({**source, "amnezia-wg-option": {"version": 3, "header-protection-key": "sensitive"}})
    assert {issue.code for issue in v3.issues} == {"unsupported_option", "unsupported_security"}
    assert "sensitive" not in repr(v3.issues)


def test_wireguard_ini_dispatch_builds_one_canonical_subscription_server() -> None:
    text = """[Interface]
PrivateKey = private-key
Address = 10.0.0.2/32, fd00::2/128
Jc = 4
Jmin = 40
Jmax = 80
S1 = 1
H1 = 100-200
I1 = noise

[Peer]
PublicKey = public-key
PresharedKey = shared-key
Endpoint = wg.example:51820
AllowedIPs = 0.0.0.0/0, ::/0
PersistentKeepalive = 25
"""
    detection = detect_subscription_payload(text)
    assert detection.detected_format == "wireguard_ini"
    candidate = SubscriptionFetchResult(ok=True, body=text, detection=detection)
    unsupported = '{"outbounds":[{"protocol":"freedom"}]}'
    assert choose_preferred_fetch_result([
        SubscriptionFetchResult(ok=True, body=unsupported, detection=detect_subscription_payload(unsupported)),
        candidate,
    ]) is candidate
    result = parse_subscription_payload(text)
    assert result.status == SubscriptionRefreshStatus.SUCCESS
    assert len(result.servers) == 1
    server = result.servers[0]
    assert (server.protocol, server.host, server.port, server.parser_format) == ("wireguard", "wg.example", 51820, "wireguard_ini")
    assert server.raw["ip"] == "10.0.0.2/32"
    assert server.raw["ipv6"] == "fd00::2/128"
    assert server.raw["amnezia-wg-option"]["version"] == 2
    assert server.raw["amnezia-wg-option"]["h1"] == "100-200"


def test_wireguard_ini_rejects_unsupported_material_without_echoing_values() -> None:
    result = parse_subscription_payload("""[Interface]
PrivateKey = super-secret
Address = 10.0.0.2/32
HeaderProtectionKey = secret-v3
[Peer]
PublicKey = peer-key
Endpoint = wg.example:51820
""")
    assert result.status == SubscriptionRefreshStatus.FAILED
    assert result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert "secret-v3" not in repr(result.metadata)


def test_existing_vless_reality_and_hysteria2_uri_adapters_remain_registered() -> None:
    vless = parse_uri_protocol_proxy(
        "vless://id@edge.example:443?security=reality&pbk=public&sid=1234#node"
    )
    hysteria2 = parse_uri_protocol_proxy("hy2://secret@edge.example:443?sni=front.example#node")
    assert vless is not None and vless.issues == ()
    assert vless.proxy["reality-opts"] == {"public-key": "public", "short-id": "1234"}
    assert hysteria2 is not None and hysteria2.issues == ()
    assert hysteria2.proxy["type"] == "hysteria2"


def test_vless_non_reality_uri_is_owned_by_adapter_and_preserves_tls_transport() -> None:
    parsed = parse_uri_protocol_proxy(
        "vless://client-id@edge.example:443?security=tls&type=grpc&serviceName=svc&encryption=none#ordinary"
    )
    assert parsed is not None and parsed.issues == ()
    assert parsed.proxy["type"] == "vless"
    assert parsed.proxy["tls"] is True
    assert parsed.proxy["network"] == "grpc"
    assert parsed.proxy["grpc-opts"] == {"grpc-service-name": "svc"}
    assert parsed.proxy["security"] == "tls"


def test_vless_udp_capability_is_tri_state_and_native_attempt_is_idempotent() -> None:
    supported = parse_uri_protocol_proxy("vless://id@edge.example:443?udp=true#supported")
    unsupported = parse_uri_protocol_proxy("vless://id@edge.example:443?udp=0#unsupported")
    unknown = parse_uri_protocol_proxy("vless://id@edge.example:443#unknown")
    explicit_unknown = parse_uri_protocol_proxy("vless://id@edge.example:443?udp=unknown#unknown")
    assert supported and supported.issues == ()
    assert unsupported and unsupported.issues == ()
    assert unknown and unknown.issues == ()
    assert explicit_unknown and explicit_unknown.issues == ()
    assert supported.proxy["_fwrouter_udp_capability"] == "supported"
    assert unsupported.proxy["_fwrouter_udp_capability"] == "unsupported"
    assert unknown.proxy["_fwrouter_udp_capability"] == "unknown"
    assert explicit_unknown.proxy["_fwrouter_udp_capability"] == "unknown"
    assert supported.proxy["udp"] is True
    assert unsupported.proxy["udp"] is False
    assert unknown.proxy["udp"] is True
    assert explicit_unknown.proxy["udp"] is True

    from fwrouter_api.adapters.protocols.vless import normalize_vless_udp_capability
    assert normalize_vless_udp_capability({"type": "vless", "network": "grpc", "udp": True}) == ("supported", True)
    assert normalize_vless_udp_capability({"type": "vless", "network": "grpc", "udp": False}) == ("unsupported", False)
    # The marker prevents an unknown attempt projection from becoming declared support on refresh.
    assert normalize_vless_udp_capability({**unknown.proxy, "udp": True}) == ("unknown", True)
    assert normalize_vless_udp_capability({"type": "vless", "network": "quic"}) == ("unknown", False)


def test_vless_udp_capability_rejects_invalid_and_duplicate_uri_values() -> None:
    invalid = parse_uri_protocol_proxy("vless://id@edge.example:443?udp=maybe#node")
    duplicate = parse_uri_protocol_proxy("vless://id@edge.example:443?udp=true&udp=false#node")
    assert invalid and [(issue.code, issue.field) for issue in invalid.issues] == [("invalid_field", "udp")]
    assert duplicate and [(issue.code, issue.field) for issue in duplicate.issues] == [("duplicate_parameter", "uri.query")]
    from fwrouter_api.adapters.protocols.vless import normalize_vless_udp_capability
    assert normalize_vless_udp_capability({"type": "vless", "network": "grpc", "udp": "maybe"}) == ("invalid", False)


def test_vless_xray_json_adapter_handles_tls_and_rejects_unknown_security_and_network() -> None:
    from fwrouter_api.adapters.protocol_integration import parse_xray_protocol_outbound

    outbound = {
        "protocol": "vless", "tag": "out", "settings": {"vnext": [{
            "address": "edge.example", "port": 443,
            "users": [{"id": "client-id", "encryption": "none", "flow": ""}],
        }]},
        "streamSettings": {"network": "ws", "security": "tls", "tlsSettings": {"serverName": "front.example"},
                            "wsSettings": {"path": "/gate", "headers": {"Host": "cdn.example"}}},
    }
    parsed = parse_xray_protocol_outbound(outbound)
    assert parsed is not None and parsed.issues == ()
    assert parsed.proxy["tls"] is True
    assert parsed.proxy["servername"] == "front.example"
    assert parsed.proxy["ws-opts"]["path"] == "/gate"

    unsupported = parse_xray_protocol_outbound({
        **outbound, "streamSettings": {"network": "quic", "security": "xtls"}
    })
    assert unsupported is not None
    assert (unsupported.issues[0].code, unsupported.issues[0].field) == (
        "unsupported_security", "streamSettings.security"
    )


def test_subscription_json_profile_uses_vless_protocol_adapter() -> None:
    payload = {
        "remarks": "ordinary JSON profile",
        "outbounds": [{
            "protocol": "vless", "tag": "main", "settings": {"vnext": [{
                "address": "edge.example", "port": 443, "users": [{"id": "client-id", "encryption": "none"}]
            }]},
            "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {"serverName": "front.example"}},
        }],
    }
    import json
    result = parse_subscription_payload(json.dumps(payload))
    assert result.status == SubscriptionRefreshStatus.SUCCESS
    assert result.servers[0].raw["type"] == "vless"
    topology = result.servers[0].raw["_fwrouter_topology"]
    assert topology["endpoints"][0]["runtime"]["tls"] is True


def test_shadowsocks_json_cannot_silently_discard_tls_or_websocket():
    from fwrouter_api.adapters.protocol_integration import parse_xray_protocol_outbound
    outbound={'protocol':'shadowsocks','settings':{'servers':[{'address':'edge.example','port':443,
        'method':'2022-blake3-aes-128-gcm','password':'AAAAAAAAAAAAAAAAAAAAAA=='}]}}
    for stream, field in [({'security':'tls'},'streamSettings.security'),({'network':'ws'},'streamSettings.network')]:
        parsed=parse_xray_protocol_outbound({**outbound,'streamSettings':stream})
        assert parsed.issues[0].field==field


@pytest.mark.parametrize("field", ["settings.vnext", "settings.vnext.users"])
def test_vless_xray_json_rejects_compound_settings(field: str) -> None:
    first_user = {"id": "fixture-first-id"}
    second_user = {"id": "fixture-second-id"}
    first = {"address": "first.example", "port": 443, "users": [first_user]}
    second = {"address": "second.example", "port": 443, "users": [second_user]}
    if field == "settings.vnext":
        vnext = [first, second]
    else:
        vnext = [{**first, "users": [first_user, second_user]}]
    outbound = {"protocol": "vless", "settings": {"vnext": vnext}}

    result = parse_xray_protocol_outbound(outbound)

    assert result is not None and result.handled
    assert result.proxy == {}
    assert result.issues == (ProtocolValidationIssue("unsupported_option", field),)

    invalid_tls = parse_xray_protocol_outbound({
        **outbound,
        "streamSettings": {"security": "tls", "tlsSettings": {"allowInsecure": "fixture-invalid"}},
    })
    assert invalid_tls is not None and invalid_tls.proxy == {}
    assert invalid_tls.issues == (
        ProtocolValidationIssue("invalid_field", "tlsSettings.allowInsecure"),
    )


def test_trojan_xray_json_rejects_multiple_servers_after_security_validation() -> None:
    servers = [
        {"address": "first.example", "port": 443, "password": "fixture-first-password"},
        {"address": "second.example", "port": 443, "password": "fixture-second-password"},
    ]
    outbound = {
        "protocol": "trojan",
        "settings": {"servers": servers},
        "streamSettings": {"security": "tls"},
    }

    result = parse_xray_protocol_outbound(outbound)

    assert result is not None and result.handled
    assert result.proxy == {}
    assert result.issues == (ProtocolValidationIssue("unsupported_option", "settings.servers"),)

    invalid_tls = parse_xray_protocol_outbound({
        **outbound,
        "streamSettings": {"security": "tls", "tlsSettings": {"allowInsecure": "fixture-invalid"}},
    })
    assert invalid_tls is not None and invalid_tls.proxy == {}
    assert invalid_tls.issues == (
        ProtocolValidationIssue("invalid_field", "tlsSettings.allowInsecure"),
    )


@pytest.mark.parametrize("order", ["ss2022-first", "legacy-first", "non-dict-first", "ss2022-pair"])
def test_shadowsocks_xray_json_rejects_compound_settings_in_any_order(order: str) -> None:
    ss2022 = {
        "address": "first.example",
        "port": 8388,
        "method": "2022-blake3-aes-128-gcm",
        "password": "YWJjZGVmZ2hpamtsbW5vcA==",
    }
    legacy = {**ss2022, "address": "legacy.example", "method": "aes-256-gcm"}
    orders = {
        "ss2022-first": [ss2022, legacy],
        "legacy-first": [legacy, ss2022],
        "non-dict-first": [None, ss2022],
        "ss2022-pair": [ss2022, {**ss2022, "address": "second.example"}],
    }
    outbound = {"protocol": "shadowsocks", "settings": {"servers": orders[order]}}

    result = parse_xray_protocol_outbound(outbound)

    assert result is not None and result.handled
    assert result.proxy == {}
    assert result.issues == (ProtocolValidationIssue("unsupported_option", "settings.servers"),)


def test_shadowsocks2022_xray_json_leaves_unregistered_ciphers_unhandled() -> None:
    legacy = {"address": "first.example", "port": 8388, "method": "aes-256-gcm"}
    unregistered = {**legacy, "address": "second.example", "method": "2022-unknown"}
    for servers in ([legacy], [legacy, unregistered], [unregistered, legacy]):
        outbound = {"protocol": "shadowsocks", "settings": {"servers": servers}}
        assert parse_xray_protocol_outbound(outbound) is None


def test_malformed_uri_authority_has_sanitized_protocol_failure():
    for protocol in ('vless','trojan','hysteria2','ss'):
        parsed=parse_uri_protocol_proxy(f'{protocol}://fixture-secret@[broken:443')
        assert parsed.issues[0].code=='invalid_protocol_payload'
        assert 'fixture-secret' not in repr(parsed.issues)


@pytest.mark.parametrize("query", [
    "private-option=hidden", "type=grpc&network=ws", "type=grpc&serviceName=a&grpc-service-name=b",
    "type=tcp&path=hidden", "type=ws&mode=hidden",
])
def test_vless_refuses_unrepresentable_parameters_in_ordinary_subscriptions(query):
    response = parse_subscription_payload(f"vless://id@edge.example:443?security=tls&{query}#node")
    assert response.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert response.servers == []
    assert "hidden" not in repr(response)


def test_protocol_registry_rejects_bad_contract_before_any_hook():
    from dataclasses import replace
    from fwrouter_api.adapters.protocol_integration import VLESS_REALITY, protocol_registry
    from fwrouter_api.adapters.registry import AdapterContractError

    def unexpected(value):
        pytest.fail("must validate registrations before dispatch")

    safe = replace(VLESS_REALITY, parse_uri=unexpected)
    assert protocol_registry().select("protocol", "wireguard").optional == {"parse_ini", "project_mihomo", "project_xray"}
    with pytest.raises(AdapterContractError, match="UNAVAILABLE"):
        protocol_registry().select("protocol", "wireguard", requires=("parse_uri",))
    for other, code in [(safe, "ADAPTER_ID_DUPLICATE"), (replace(safe, contract_version=True), "ADAPTER_VERSION_UNSUPPORTED"),
                        (replace(safe, validator=None), "ADAPTER_HOOK_INVALID")]:
        result = parse_uri_protocol_proxy("custom://example", integrations=(safe, other))
        assert result.handled and result.proxy == {} and result.issues[0].code == code


@pytest.mark.parametrize("payload", [
    "vless://id@edge.example:443#node", "proxies: []", '{"outbounds":[]}',
    "[Interface]\\n[Peer]\\n", "dmxlc3M6Ly91dWlkQG9uZS5leGFtcGxlOjQ0Mz9zZWN1cml0eT1yZWFsaXR5I2FscGhhCg==",
])
def test_format_selection_rejects_unsupported_versions(payload):
    response = parse_subscription_payload(payload, contract_version=2)
    assert response.error_code == "SUBSCRIPTION_FORMAT_UNSUPPORTED"
    assert response.metadata["adapter_error_code"] == "ADAPTER_VERSION_UNSUPPORTED"


@pytest.mark.parametrize("payload,code", [
    ('{"outbounds":[{"protocol":"private-value","protocol":"vless"}]}', "SUBSCRIPTION_JSON_INVALID"),
    ("proxies: [{name: node, type: vless, uuid: private-value, uuid: replacement}]", "SUBSCRIPTION_YAML_INVALID"),
])
def test_subscription_duplicate_keys_are_not_overwritten(payload, code):
    result = parse_subscription_payload(payload)
    assert result.error_code == code and not result.servers
    assert "private-value" not in repr(result)


@pytest.mark.parametrize("query", ["type=grpc&path=ignored", "type=ws&serviceName=ignored",
                                   "security=tls&sid=aa", "security=reality&sid=aa"])
def test_trojan_rejects_unrepresentable_security_or_transport_options(query):
    response = parse_uri_protocol_proxy(f"trojan://fixture@edge.example:443?{query}")
    assert response.handled and response.issues and not response.proxy


def test_trojan_preserves_tls_fingerprint():
    result = parse_uri_protocol_proxy("trojan://fixture@edge.example:443?security=tls&fp=chrome")
    assert result.proxy["client-fingerprint"] == "chrome"


def test_invalid_parser_result_cannot_fall_through_to_next_implementation():
    from dataclasses import replace
    from fwrouter_api.adapters.protocol_integration import VLESS_REALITY, TROJAN, ProtocolHookResult

    def unexpected(uri):
        pytest.fail("malformed response must not reach another adapter")

    for bad in (None, ProtocolHookResult(False, {"type": "vless"}), ProtocolHookResult(True, {"type": "trojan"})):
        result = parse_uri_protocol_proxy("custom://example", integrations=(
            replace(VLESS_REALITY, parse_uri=lambda uri: bad), replace(TROJAN, parse_uri=unexpected),
        ))
        assert result.handled and result.issues and result.proxy == {}

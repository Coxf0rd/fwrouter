from __future__ import annotations

import gc
import json
import os
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from fwrouter_api.adapters.mihomo import (
    DEFAULT_BASE_URL,
    MihomoHttpAdapter,
    MihomoRuntimeState,
)
from fwrouter_api.adapters import mihomo_http as mihomo_module

_REAL_HTTPX_CLIENT = httpx.Client


def test_vpn_udp_native_readback_requires_reject_groups_and_paired_guards() -> None:
    from fwrouter_api.adapters.mihomo import MihomoHttpAdapter

    config = yaml.safe_dump({
        "rules": ["DOMAIN,example.test,vpn-global", "AND,((NETWORK,udp),(DOMAIN,example.test)),REJECT", "MATCH,DIRECT"],
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
            {"name": "fwrouter-subject-test", "proxies": ["vpn-global", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    }, sort_keys=False)
    proxies = {
        name: {"all": group["proxies"], "now": "REJECT" if name == "vpn-auto" else group["proxies"][0]}
        for name, group in {
            "vpn-auto": {"proxies": ["REJECT"]},
            "vpn-global": {"proxies": ["vpn-auto", "REJECT"]},
            "fwrouter-subject-test": {"proxies": ["vpn-global", "REJECT"]},
        }.items()
    }
    result = MihomoHttpAdapter._vpn_udp_policy_readback(config, proxies)
    assert result["policy_installed"] is True
    assert result["selector_membership_matches"] is True
    assert result["guarded_rules_match"] is True

    unsafe_config = config.replace("AND,((NETWORK,udp),(DOMAIN,example.test)),REJECT", "MATCH,DIRECT")
    unsafe = MihomoHttpAdapter._vpn_udp_policy_readback(unsafe_config, proxies)
    assert unsafe["policy_installed"] is False
    unsafe_members = {**proxies, "vpn-auto": {"all": ["DIRECT", "REJECT"]}}
    unsafe_group = MihomoHttpAdapter._vpn_udp_policy_readback(config, unsafe_members)
    assert unsafe_group["selector_membership_matches"] is False

    unsafe_selection = {**proxies, "vpn-auto": {"all": ["REJECT"], "now": "DIRECT"}}
    assert MihomoHttpAdapter._vpn_udp_policy_readback(config, unsafe_selection)["selector_membership_matches"] is False


def test_targetless_direct_legacy_global_group_remains_native_policy_compatible() -> None:
    """This proves only installed fail-closed policy, never a fixed target."""
    config = yaml.safe_dump({
        "rules": ["MATCH,DIRECT"],
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["Runtime Direct Legacy", "REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "Runtime Direct Legacy", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    }, sort_keys=False)
    proxies = {
        "vpn-auto": {"all": ["Runtime Direct Legacy", "REJECT"], "now": "Runtime Direct Legacy"},
        "vpn-global": {"all": ["vpn-auto", "Runtime Direct Legacy", "REJECT"], "now": "vpn-auto"},
    }

    proof = MihomoHttpAdapter._vpn_udp_policy_readback(config, proxies)
    assert proof["policy_installed"] is True
    assert proof["selector_membership_matches"] is True


def test_vpn_udp_native_rule_readback_normalizes_pinned_mihomo_types() -> None:
    from fwrouter_api.adapters.mihomo import MihomoHttpAdapter
    from fwrouter_api.services.mihomo_config_rules import _mandatory_vpn_udp_guard

    assert _mandatory_vpn_udp_guard(
        "IP-CIDR6,2001:db8::1/64,vpn-global,no-resolve",
    ) == "AND,((NETWORK,udp),(IP-CIDR6,2001:db8::1/64,no-resolve)),REJECT"
    assert _mandatory_vpn_udp_guard(
        "IP-CIDR6,2001:db8::1/64,no-resolve,vpn-global",
    ) is None
    assert _mandatory_vpn_udp_guard(
        "IP-CIDR6,2001:db8::1/64,vpn-global,no-resolve,src",
    ) == "AND,((NETWORK,udp),(IP-CIDR6,2001:db8::1/64,src,no-resolve)),REJECT"

    config = yaml.safe_dump({
        "rules": [
            "DOMAIN-SUFFIX,example.test,vpn-global",
            "AND,((NETWORK,udp),(DOMAIN-SUFFIX,example.test)),REJECT",
            "IP-CIDR6,2001:db8::1/64,vpn-global,no-resolve",
            "AND,((NETWORK,udp),(IP-CIDR6,2001:db8::1/64,no-resolve)),REJECT",
            "AND,((SRC-IP-CIDR,192.0.2.4/32),(DOMAIN-SUFFIX,example.test)),vpn-global",
            "AND,((NETWORK,udp),(AND,((SRC-IP-CIDR,192.0.2.4/32),(DOMAIN-SUFFIX,example.test)))),REJECT",
            "MATCH,DIRECT",
        ],
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
        ],
        "sub-rules": {"fwrouter-transparent": ["MATCH,DIRECT"], "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"]},
    }, sort_keys=False)
    proxies = {
        "vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
        "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"},
    }
    native_rules = [
        {"type": "DomainSuffix", "payload": "example.test", "proxy": "vpn-global"},
        {"type": "AND", "payload": "((Network,udp) && (DomainSuffix,example.test))", "proxy": "REJECT",
         "extra": {"disabled": False}},
        {"type": "IPCIDR", "payload": "2001:db8::/64", "proxy": "vpn-global"},
        {"type": "AND", "payload": "((Network,udp) && (IPCIDR,2001:db8::/64))", "proxy": "REJECT"},
        {"type": "AND", "payload": "((SrcIPCIDR,192.0.2.4/32) && (DomainSuffix,example.test))", "proxy": "vpn-global"},
        {"type": "AND", "payload": "((Network,udp) && (AND,((SrcIPCIDR,192.0.2.4/32) && (DomainSuffix,example.test))))", "proxy": "REJECT"},
        {"type": "Match", "payload": "", "proxy": "DIRECT"},
    ]
    proof = MihomoHttpAdapter._vpn_udp_policy_readback(config, proxies, native_rules)
    assert proof["native_top_level_rules_match"] is True
    assert proof["policy_installed"] is True

    source_config = yaml.safe_load(config)
    source_config["rules"][2] = "IP-CIDR6,2001:db8::1/64,vpn-global,src,no-resolve"
    source_config["rules"][3] = (
        "AND,((NETWORK,udp),(IP-CIDR6,2001:db8::1/64,src,no-resolve)),REJECT"
    )
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        yaml.safe_dump(source_config, sort_keys=False), proxies, native_rules,
    )["native_top_level_rules_match"] is False
    source_native_rules = [dict(rule) for rule in native_rules]
    source_native_rules[2] = {
        "type": "SrcIPCIDR", "payload": "2001:db8::/64", "proxy": "vpn-global",
    }
    source_native_rules[3] = {
        "type": "AND",
        "payload": "((Network,udp) && (SrcIPCIDR,2001:db8::/64))",
        "proxy": "REJECT",
    }
    source_proof = MihomoHttpAdapter._vpn_udp_policy_readback(
        yaml.safe_dump(source_config, sort_keys=False), proxies, source_native_rules,
    )
    assert source_proof["native_top_level_rules_match"] is True
    assert source_proof["policy_installed"] is True

    malformed_disabled = [dict(rule) for rule in native_rules]
    malformed_disabled[1]["extra"] = {"disabled": 1}
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, malformed_disabled,
    )["native_top_level_rules_match"] is False

    indexed_rules = [dict(rule, index=position) for position, rule in enumerate(native_rules)]
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, indexed_rules,
    )["native_top_level_rules_match"] is True
    indexed_rules[2]["index"] = True
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, indexed_rules,
    )["native_top_level_rules_match"] is False

    duplicate_groups_config = yaml.safe_load(config)
    duplicate_groups_config["proxy-groups"].append({"name": "vpn-auto", "proxies": ["REJECT"]})
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        yaml.safe_dump(duplicate_groups_config, sort_keys=False), proxies,
    )["selector_membership_matches"] is False


def test_vpn_udp_native_stream_comparison_fails_closed_on_late_mismatch_and_malformed_rule() -> None:
    from fwrouter_api.services.mihomo_config_rules import _mandatory_vpn_udp_guard

    rules = []
    native_rules = []
    for index in range(128):
        domain = f"stream-{index}.example.test"
        rule = f"DOMAIN,{domain},vpn-global"
        rules.extend([rule, _mandatory_vpn_udp_guard(rule)])
        native_rules.extend([
            {"type": "Domain", "payload": domain, "proxy": "vpn-global", "index": len(native_rules)},
            {
                "type": "AND",
                "payload": f"((Network,udp) && (Domain,{domain}))",
                "proxy": "REJECT",
                "index": len(native_rules) + 1,
            },
        ])
    rules.append("MATCH,DIRECT")
    native_rules.append({"type": "Match", "payload": "", "proxy": "DIRECT", "index": len(native_rules)})
    config = yaml.safe_dump({
        "rules": rules,
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    }, sort_keys=False)
    proxies = {
        "vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
        "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"},
    }

    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, native_rules,
    )["native_top_level_rules_match"] is True

    missing_final_rule = native_rules[:-1]
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, missing_final_rule,
    )["native_top_level_rules_match"] is False

    late_mismatch = [dict(item) for item in native_rules]
    late_mismatch[-1]["proxy"] = "REJECT"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, late_mismatch,
    )["native_top_level_rules_match"] is False

    malformed_late_rule = [dict(item) for item in native_rules]
    malformed_late_rule[-1]["type"] = "UnknownNativeType"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        config, proxies, malformed_late_rule,
    )["native_top_level_rules_match"] is False



def test_vpn_udp_safe_yaml_readers_preserve_large_native_proof_and_reject_stale_readback(monkeypatch) -> None:
    from fwrouter_api.services.mihomo_config_rules import _mandatory_vpn_udp_guard

    rules = []
    native_rules = []
    for index in range(512):
        domain = f"node-{index}.example.test"
        rule = f"DOMAIN,{domain},vpn-global"
        rules.extend([rule, _mandatory_vpn_udp_guard(rule)])
        native_rules.extend([
            {"type": "Domain", "payload": domain, "proxy": "vpn-global"},
            {"type": "AND", "payload": f"((Network,udp) && (Domain,{domain}))", "proxy": "REJECT"},
        ])
    rules.append("MATCH,DIRECT")
    native_rules.append({"type": "Match", "payload": "", "proxy": "DIRECT"})
    config = {
        "rules": rules,
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    }
    proxies = {
        "vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
        "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"},
    }
    text = yaml.safe_dump(config, sort_keys=False)
    accelerated = MihomoHttpAdapter._vpn_udp_policy_readback(text, proxies, native_rules)
    assert accelerated["policy_installed"] is True
    assert accelerated["native_top_level_rules_match"] is True
    late_mismatch = [dict(rule) for rule in native_rules]
    late_mismatch[-1]["proxy"] = "REJECT"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        text, proxies, late_mismatch,
    )["native_top_level_rules_match"] is False
    malformed_native = [dict(rule) for rule in native_rules]
    malformed_native[-1]["type"] = "UnknownNativeType"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        text, proxies, malformed_native,
    )["native_top_level_rules_match"] is False
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    fallback = MihomoHttpAdapter._vpn_udp_policy_readback(text, proxies, native_rules)
    assert fallback == accelerated
    stale_native = [dict(rule) for rule in native_rules]
    stale_native[1]["proxy"] = "DIRECT"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(text, proxies, stale_native)["native_top_level_rules_match"] is False
    config["rules"][1] = "MATCH,DIRECT"
    assert MihomoHttpAdapter._vpn_udp_policy_readback(
        yaml.safe_dump(config, sort_keys=False), proxies, native_rules,
    )["policy_installed"] is False


def test_vpn_udp_yaml_parse_errors_and_unsafe_constructors_fail_closed(monkeypatch, tmp_path) -> None:
    sentinel = tmp_path / "unsafe-constructor-executed"
    documents = ["rules: [unterminated", f"!!python/object/apply:os.system ['touch {sentinel}']", "- not-a-policy"]
    for document in documents:
        proof = MihomoHttpAdapter._vpn_udp_policy_readback(document, {})
        assert proof["policy_installed"] is False
        assert proof["selector_membership_matches"] is False
    assert not sentinel.exists()
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    for document in documents:
        assert MihomoHttpAdapter._vpn_udp_policy_readback(document, {})["policy_installed"] is False
    assert not sentinel.exists()


def test_mihomo_health_refuses_unsafe_or_oversized_config_before_controller_read(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    adapter = MihomoHttpAdapter(config_path=config_path)
    controller_calls: list[str] = []
    adapter._get_json = lambda path: controller_calls.append(path) or {}  # type: ignore[method-assign]

    config_path.write_text("secret: hidden\nsecret: duplicate\n", encoding="utf-8")
    duplicate = adapter.health()
    assert duplicate.runtime_state is MihomoRuntimeState.DEGRADED
    assert duplicate.details["error"] == "duplicate_mapping_key"
    assert "hidden" not in str(duplicate.details)
    assert controller_calls == []

    config_path.unlink()
    config_path.touch()
    with config_path.open("r+b") as handle:
        handle.truncate(32 * 1024 * 1024 + 1)
    oversized = adapter.health()
    assert oversized.runtime_state is MihomoRuntimeState.DEGRADED
    assert oversized.details["error"] == "byte_limit"
    assert controller_calls == []

    config_path.unlink()
    target = tmp_path / "target.yaml"
    target.write_text("secret: hidden\n", encoding="utf-8")
    config_path.symlink_to(target)
    symlink = adapter.health()
    assert symlink.runtime_state is MihomoRuntimeState.DEGRADED
    assert symlink.details["error"] == "not_regular_file"
    assert controller_calls == []


def test_policy_parse_cache_reuses_exact_content_and_invalidates_same_size_rewrite(
    monkeypatch, tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("rules: [old]\n", encoding="utf-8")
    adapter = MihomoHttpAdapter(config_path=config_path)
    parse_calls: list[str] = []
    original_parse = adapter._parse_vpn_udp_policy_config

    def counted_parse(text: str) -> dict[str, Any]:
        parse_calls.append(text)
        return original_parse(text)

    monkeypatch.setattr(adapter, "_parse_vpn_udp_policy_config", counted_parse)

    first_text = adapter._config_text()
    first = adapter._parsed_vpn_udp_policy_config(first_text)
    assert adapter._parsed_vpn_udp_policy_config(adapter._config_text()) is first
    assert len(parse_calls) == 1

    old_mtime_ns = config_path.stat().st_mtime_ns
    config_path.write_text("rules: [new]\n", encoding="utf-8")
    os.utime(config_path, ns=(old_mtime_ns, old_mtime_ns))
    changed_text = adapter._config_text()
    assert len(changed_text.encode("utf-8")) == len(first_text.encode("utf-8"))
    assert config_path.stat().st_mtime_ns == old_mtime_ns
    changed = adapter._parsed_vpn_udp_policy_config(changed_text)

    assert changed is not first
    assert changed["rules"] == ["new"]
    assert parse_calls == [first_text, changed_text]


def test_policy_parse_cache_never_caches_proof_or_native_rule_readback(tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(config_path=tmp_path / "unused.yaml")
    config_text = yaml.safe_dump({
        "rules": ["MATCH,DIRECT"],
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    }, sort_keys=False)
    parsed = adapter._parsed_vpn_udp_policy_config(config_text)
    proxies = {
        "vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
        "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"},
    }
    fresh_native_rules = [{"type": "Match", "payload": "", "proxy": "DIRECT"}]

    valid = adapter._vpn_udp_policy_readback(
        config_text, proxies, fresh_native_rules, _parsed_config=parsed,
    )
    changed_native = adapter._vpn_udp_policy_readback(
        config_text,
        proxies,
        [{"type": "Match", "payload": "", "proxy": "REJECT"}],
        _parsed_config=parsed,
    )

    assert valid["native_top_level_rules_match"] is True
    assert changed_native["native_top_level_rules_match"] is False
    assert changed_native["guarded_rules_match"] is True


def test_mihomo_health_reuses_only_config_analysis_and_rereads_native_policy_each_call(
    monkeypatch, tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_yaml(config_path, {
        "rules": ["MATCH,DIRECT"],
        "proxy-groups": [
            {"name": "vpn-auto", "proxies": ["REJECT"]},
            {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]},
        ],
        "sub-rules": {
            "fwrouter-transparent": ["MATCH,DIRECT"],
            "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"],
        },
    })
    adapter = MihomoHttpAdapter(config_path=config_path)
    monkeypatch.setattr(adapter, "_config_runtime_details", lambda **_kwargs: {})
    proxies = {
        "vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
        "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"},
    }
    valid_native_rules = [{"type": "Match", "payload": "", "proxy": "DIRECT"}]
    bad_native_rules = [{"type": "Match", "payload": "", "proxy": "REJECT"}]
    current_native = [valid_native_rules]
    endpoint_calls: dict[str, int] = {}

    def fake_get_json(path: str) -> dict[str, Any]:
        endpoint_calls[path] = endpoint_calls.get(path, 0) + 1
        if path == "/version":
            return {"version": "test"}
        if path == "/proxies":
            return {"proxies": proxies}
        if path == "/rules":
            return {"rules": current_native[0]}
        if path == "/connections":
            return {"connections": []}
        raise AssertionError(f"unexpected controller endpoint: {path}")

    monkeypatch.setattr(adapter, "_get_json", fake_get_json)
    receipt_module = __import__(
        "fwrouter_api.services.mihomo_reconcile_fingerprint", fromlist=["mihomo_udp_policy_receipt_matches"],
    )
    monkeypatch.setattr(receipt_module, "mihomo_udp_policy_receipt_matches", lambda: True)
    parse_calls = 0
    original_parse = adapter._parse_vpn_udp_policy_config

    def counted_parse(text: str) -> dict[str, Any]:
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(text)

    monkeypatch.setattr(adapter, "_parse_vpn_udp_policy_config", counted_parse)
    from fwrouter_api.services import mihomo_config_rules as rule_module
    guard_calls = []
    original_guard = rule_module._mandatory_vpn_udp_guard
    def counted_guard(rule: str):
        guard_calls.append(True)
        return original_guard(rule)
    monkeypatch.setattr(rule_module, "_mandatory_vpn_udp_guard", counted_guard)

    first_health = adapter.health()
    first_guard_count = len(guard_calls)
    assert first_guard_count > 0
    current_native[0] = bad_native_rules
    second_health = adapter.health()
    assert len(guard_calls) == first_guard_count

    assert parse_calls == 1
    assert endpoint_calls == {"/version": 2, "/proxies": 2, "/rules": 2, "/connections": 2}
    assert first_health.details["vpn_udp_policy"]["policy_installed"] is True
    assert second_health.details["vpn_udp_policy"]["native_top_level_rules_match"] is False
    assert second_health.details["vpn_udp_policy"]["policy_installed"] is False

    # Exact-byte changes invalidate both parsed and derived configuration.
    changed_config = yaml.safe_load(config_path.read_text())
    changed_config["rules"] = ["MATCH,REJECT"]
    _write_yaml(config_path, changed_config)
    third_health = adapter.health()
    assert parse_calls == 2 and len(guard_calls) > first_guard_count
    assert third_health.details["vpn_udp_policy"]["native_top_level_rules_match"] is True
    assert third_health.details["vpn_udp_policy"]["policy_installed"] is True
    third_guard_count = len(guard_calls)
    monkeypatch.setattr(yaml, "CSafeLoader", yaml.SafeLoader)
    fourth_health = adapter.health()
    assert parse_calls == 3 and len(guard_calls) > third_guard_count
    assert fourth_health.details["vpn_udp_policy"]["native_top_level_rules_match"] is True

    # A changed validator must not retain an earlier positive config verdict.
    monkeypatch.setattr(rule_module, "_mandatory_vpn_udp_guard", lambda _rule: "NETWORK,udp,REJECT")
    fifth_health = adapter.health()
    assert fifth_health.details["vpn_udp_policy"]["guarded_rules_match"] is False
    assert fifth_health.details["vpn_udp_policy"]["policy_installed"] is False
    assert endpoint_calls == {"/version": 5, "/proxies": 5, "/rules": 5, "/connections": 5}


def test_config_analysis_cache_preserves_streaming_fallback_above_rule_budget(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.adapters import mihomo_http as adapter_module
    monkeypatch.setattr(adapter_module, "MAX_CACHED_POLICY_RULE_COUNT", 2)
    adapter = MihomoHttpAdapter(config_path=tmp_path / "config.yaml")
    text = yaml.safe_dump({"rules": ["DOMAIN,a.test,DIRECT", "DOMAIN,b.test,DIRECT", "MATCH,DIRECT"]})
    parsed = adapter._parsed_vpn_udp_policy_config(text)
    for _ in range(2):
        result = adapter._readback_with_config_analysis(text, {}, [], parsed)
        assert result["native_top_level_rules_match"] is False
        assert result["policy_installed"] is False
        assert adapter._policy_config_cache[3] == {}


def test_config_analysis_cache_bounds_expanded_yaml_scalar_aliases(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.adapters import mihomo_http as adapter_module
    rule = "DOMAIN," + "a" * 100 + ".test,DIRECT"
    text = "rules:\n  - &owned " + rule + "\n  - *owned\n  - *owned\n"
    monkeypatch.setattr(adapter_module, "MAX_CACHED_POLICY_CONFIG_BYTES", len(text.encode("utf-8")))
    adapter = MihomoHttpAdapter(config_path=tmp_path / "config.yaml")
    with pytest.raises(ValueError, match="aliases_unsupported"):
        adapter._parsed_vpn_udp_policy_config(text)
    assert adapter._policy_config_cache is None
    proof = MihomoHttpAdapter._vpn_udp_policy_readback(text, {})
    assert proof["policy_installed"] is False
    assert proof["selector_membership_matches"] is False


def test_policy_parse_cache_rejects_changed_unsafe_content_and_loader_changes(monkeypatch, tmp_path: Path) -> None:
    sentinel = tmp_path / "unsafe-cache-constructor-ran"
    adapter = MihomoHttpAdapter(config_path=tmp_path / "unused.yaml")
    safe_text = 'rules: ["MATCH,DIRECT"]\n'
    unsafe_text = f"!!python/object/apply:os.system ['touch {sentinel}']"

    safe = adapter._parsed_vpn_udp_policy_config(safe_text)
    with pytest.raises(ValueError) as error:
        adapter._parsed_vpn_udp_policy_config(unsafe_text)
    assert safe["rules"] == ["MATCH,DIRECT"]
    assert str(error.value) == "root_mapping_required"
    assert error.value.__cause__ is None
    assert str(sentinel) not in str(error.value)
    assert not sentinel.exists()

    cached_loader = adapter._policy_config_cache[1]
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    fallback = adapter._parsed_vpn_udp_policy_config(safe_text)
    assert adapter._policy_config_cache[1] is not cached_loader
    assert fallback == safe


def test_policy_parse_cache_does_not_retain_oversized_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(mihomo_module, "MAX_CACHED_POLICY_CONFIG_BYTES", 4)
    adapter = MihomoHttpAdapter(config_path=tmp_path / "unused.yaml")
    text = 'rules: ["MATCH,DIRECT"]\n'

    first = adapter._parsed_vpn_udp_policy_config(text)
    assert adapter._policy_config_cache is None
    second = adapter._parsed_vpn_udp_policy_config(text)

    assert second == first
    assert second is not first


def test_policy_parse_cache_serializes_concurrent_same_content_parse(monkeypatch, tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(config_path=tmp_path / "unused.yaml")
    text = 'rules: ["MATCH,DIRECT"]\n'
    parse_entered = threading.Event()
    second_call_entered = threading.Event()
    release_parse = threading.Event()
    parse_calls = 0
    original_parse = adapter._parse_vpn_udp_policy_config

    def blocked_parse(config_text: str) -> dict[str, Any]:
        nonlocal parse_calls
        parse_calls += 1
        parse_entered.set()
        assert release_parse.wait(timeout=2)
        return original_parse(config_text)

    monkeypatch.setattr(adapter, "_parse_vpn_udp_policy_config", blocked_parse)

    def first_call() -> dict[str, Any]:
        return adapter._parsed_vpn_udp_policy_config(text)

    def second_call() -> dict[str, Any]:
        second_call_entered.set()
        return adapter._parsed_vpn_udp_policy_config(text)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(first_call)
        assert parse_entered.wait(timeout=2)
        second = executor.submit(second_call)
        try:
            assert second_call_entered.wait(timeout=2)
        finally:
            release_parse.set()
        first_value = first.result(timeout=2)
        second_value = second.result(timeout=2)

    assert parse_calls == 1
    assert first_value is second_value


def test_vpn_udp_active_server_does_not_fall_through_when_owned_selector_rejects() -> None:
    adapter = MihomoHttpAdapter()
    assert adapter._active_server_id_from_proxies({
        "vpn-global": {"now": "vpn-auto", "all": ["vpn-auto", "REJECT"]},
        "vpn-auto": {"now": "REJECT", "all": ["REJECT"]},
        "GLOBAL": {"now": "unrelated-server", "all": ["unrelated-server"]},
    }) is None


def _use_adapter_clock(monkeypatch, *times: datetime) -> None:
    class SequenceDateTime(datetime):
        _times = list(times)

        @classmethod
        def now(cls, tz=None):
            if not cls._times:
                raise AssertionError("adapter clock exhausted")
            value = cls._times.pop(0)
            return value.replace(tzinfo=None) if tz is None else value.astimezone(tz)

    monkeypatch.setattr(mihomo_module, "datetime", SequenceDateTime)


def _write_yaml(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def test_mihomo_health_marks_loopback_bound_transparent_listener_degraded(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(
        config_path,
        {
            "secret": "secret",
            "bind-address": "127.0.0.1",
            "listeners": [
                {"name": "fwrouter-mixed", "type": "mixed", "listen": "127.0.0.1", "port": 5201},
                {"name": "fwrouter-redir", "type": "redir", "listen": "127.0.0.1", "port": 5202, "proxy": "vpn-global"},
                {"name": "fwrouter-tproxy", "type": "tproxy", "listen": "127.0.0.1", "port": 5203, "proxy": "vpn-global", "udp": True},
            ],
        },
    )
    _write_yaml(
        contours_path,
        {
            "transparent_vpn": {"ready": True, "isolated_from_explicit_proxy": True, "redir_port": 5202, "tproxy_port": 5203},
            "explicit_proxy": {"preserved": True},
        },
    )

    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    config_reads = 0
    original_config_text = adapter._config_text

    def counted_config_text() -> str:
        nonlocal config_reads
        config_reads += 1
        return original_config_text()

    adapter._config_text = counted_config_text  # type: ignore[method-assign]
    adapter._get_json = lambda path: (  # type: ignore[method-assign]
        {"version": "test"}
        if path == "/version"
        else {"proxies": {"vpn-auto": {"all": ["DIRECT"]}, "vpn-global": {"all": ["vpn-auto", "DIRECT"], "now": "vpn-auto"}}}
    )

    health = adapter.health()

    assert config_reads == 1
    assert health.runtime_state == MihomoRuntimeState.DEGRADED
    assert "transparent TPROXY listener bind is invalid" in health.message
    contours = health.details["config"]["fwrouter_contours"]
    assert contours["transparent_vpn"]["listener_loopback_bound"] is True
    assert contours["transparent_vpn"]["listener_bind_valid"] is False
    assert contours["transparent_vpn"]["ready"] is False


def test_mihomo_health_uses_managed_split_listeners_as_canonical_source(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(
        config_path,
        {
            "secret": "secret",
            "redir-port": 6202,
            "tproxy-port": 6203,
            "listeners": [
                {"name": "fwrouter-mixed", "type": "mixed", "listen": "127.0.0.1", "port": 5201},
                {"name": "fwrouter-redir", "type": "redir", "listen": "0.0.0.0", "port": 5202, "proxy": "vpn-global"},
                {"name": "fwrouter-tproxy", "type": "tproxy", "listen": "0.0.0.0", "port": 5203, "proxy": "vpn-global", "udp": True},
            ],
        },
    )
    _write_yaml(contours_path, {"transparent_vpn": {"ready": True}})

    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    socket_snapshots = 0

    def socket_snapshot(*, ports: set[int]) -> str:
        nonlocal socket_snapshots
        socket_snapshots += 1
        assert ports == {5202, 5203}
        return (
            "tcp LISTEN 0 4096 0.0.0.0:5202 0.0.0.0:* ino:1 sk:1\n"
            "udp UNCONN 0 0 0.0.0.0:5203 0.0.0.0:* ino:2 sk:2\n"
        )

    adapter._listener_socket_snapshot = socket_snapshot  # type: ignore[method-assign]
    adapter.check_port = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not connect to transparent listeners"))  # type: ignore[method-assign]
    adapter._get_json = lambda path: (  # type: ignore[method-assign]
        {"version": "test"}
        if path == "/version"
        else {
            "connections": [
                {"network": "tcp", "inbound": "fwrouter-redir", "proxy": "vpn-global"},
            ]
        }
        if path == "/connections"
        else {"proxies": {"vpn-auto": {"all": ["DIRECT"]}, "vpn-global": {"all": ["vpn-auto", "DIRECT"], "now": "vpn-auto"}}}
    )

    health = adapter.health()

    assert health.runtime_state == MihomoRuntimeState.RUNNING
    assert health.details["config"]["redir_port"] == 5202
    assert health.details["config"]["tproxy_port"] == 5203
    assert health.details["config"]["fwrouter_contours"]["transparent_vpn"]["transparent_tcp_ready"] is True
    assert health.details["config"]["fwrouter_contours"]["transparent_vpn"]["transparent_udp_ready"] is True
    assert health.details["transparent_runtime"]["transparent_tcp_session_materialized"] is True
    assert health.details["config"]["transparent_tcp_listener_socket_present"] is True
    assert health.details["config"]["transparent_udp_listener_socket_present"] is True
    assert socket_snapshots == 1
    assert adapter.health().runtime_state == MihomoRuntimeState.RUNNING
    assert socket_snapshots == 2


def test_mihomo_health_accepts_rule_based_transparent_listeners(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(
        config_path,
        {
            "secret": "secret",
            "listeners": [
                {"name": "fwrouter-mixed", "type": "mixed", "listen": "127.0.0.1", "port": 5201, "proxy": "vpn-global"},
                {"name": "fwrouter-redir", "type": "redir", "listen": "0.0.0.0", "port": 5202, "rule": "fwrouter-transparent"},
                {"name": "fwrouter-tproxy", "type": "tproxy", "listen": "0.0.0.0", "port": 5203, "rule": "fwrouter-transparent", "udp": True},
            ],
        },
    )
    _write_yaml(contours_path, {"transparent_vpn": {"ready": True}})

    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    adapter._listener_socket_snapshot = lambda **_kwargs: (  # type: ignore[method-assign]
        "tcp LISTEN 0 4096 0.0.0.0:5202 0.0.0.0:* ino:1 sk:1\n"
        "udp UNCONN 0 0 0.0.0.0:5203 0.0.0.0:* ino:2 sk:2\n"
    )
    adapter.check_port = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not connect to transparent listeners"))  # type: ignore[method-assign]
    adapter._get_json = lambda path: (  # type: ignore[method-assign]
        {"version": "test"}
        if path == "/version"
        else {"connections": []}
        if path == "/connections"
        else {"proxies": {"vpn-auto": {"all": ["DIRECT"]}, "vpn-global": {"all": ["vpn-auto", "DIRECT"], "now": "vpn-auto"}}}
    )

    health = adapter.health()

    transparent = health.details["config"]["fwrouter_contours"]["transparent_vpn"]
    assert health.runtime_state == MihomoRuntimeState.RUNNING
    assert transparent["listener_rule"] == "fwrouter-transparent"
    assert transparent["listener_proxy"] is None
    assert transparent["transparent_tcp_ready"] is True
    assert transparent["transparent_udp_ready"] is True


def test_transparent_listener_presence_requires_protocol_port_and_exact_bind() -> None:
    adapter = MihomoHttpAdapter()
    snapshot = (
        "tcp LISTEN 0 4096 0.0.0.0:61001 0.0.0.0:* ino:1 sk:1\n"
        "udp UNCONN 0 0 [::]:61002 [::]:* ino:2 sk:2 v6only:0\n"
    )

    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61001, protocol="tcp", snapshot=snapshot
    ) is True
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61002, protocol="udp", snapshot=snapshot
    ) is True
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61001, protocol="udp", snapshot=snapshot
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61002, protocol="tcp", snapshot=snapshot
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61003, protocol="tcp", snapshot=snapshot
    ) is False


def test_transparent_listener_presence_rejects_wrong_binding_and_ambiguous_dual_stack() -> None:
    adapter = MihomoHttpAdapter()
    loopback = "tcp LISTEN 0 4096 127.0.0.1:61001 0.0.0.0:* ino:1 sk:1\n"
    wrong_address = "tcp LISTEN 0 4096 192.0.2.1:61001 0.0.0.0:* ino:1 sk:1\n"
    dual_stack = "udp UNCONN 0 0 *:61002 *:* ino:2 sk:2 v6only:0\n"
    v6_only = "udp UNCONN 0 0 [::]:61002 [::]:* ino:2 sk:2 v6only:1\n"
    ambiguous = "udp UNCONN 0 0 *:61002 *:* ino:2 sk:2\n"

    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61001, protocol="tcp", snapshot=loopback
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="198.51.100.2", port=61001, protocol="tcp", snapshot=wrong_address
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61002, protocol="udp", snapshot=dual_stack
    ) is True
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61002, protocol="udp", snapshot=v6_only
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=61002, protocol="udp", snapshot=ambiguous
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="127.0.0.1", port=61001, protocol="tcp", snapshot=loopback
    ) is False


def test_transparent_listener_presence_fails_closed_when_ss_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MihomoHttpAdapter()
    monkeypatch.setattr(adapter, "_listener_socket_snapshot", lambda **_kwargs: None)

    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=5202, protocol="tcp", snapshot=adapter._listener_socket_snapshot(ports={5202})
    ) is False
    assert adapter._transparent_listener_socket_present(
        bind="0.0.0.0", port=5203, protocol="udp", snapshot=adapter._listener_socket_snapshot(ports={5203})
    ) is False


def test_listener_socket_snapshot_is_bounded_filtered_and_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MihomoHttpAdapter()
    calls: list[tuple[list[str], float]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs["timeout"]))
        return type("Result", (), {"returncode": 0, "stdout": "tcp LISTEN 0 1 0.0.0.0:5202 *:*\\n"})()

    monkeypatch.setattr(mihomo_module.subprocess, "run", run)

    assert adapter._listener_socket_snapshot(ports={5202, 5203}) == "tcp LISTEN 0 1 0.0.0.0:5202 *:*\\n"
    assert calls == [(["ss", "-H", "-n", "-l", "-t", "-u", "-e", "( sport = :5202 or sport = :5203 )"], 1.0)]


def test_listener_socket_snapshot_fails_closed_on_command_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MihomoHttpAdapter()
    monkeypatch.setattr(
        mihomo_module.subprocess,
        "run",
        lambda *_args, **_kwargs: type("Result", (), {"returncode": 1, "stdout": ""})(),
    )
    assert adapter._listener_socket_snapshot(ports={5202}) is None

    def timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise mihomo_module.subprocess.TimeoutExpired("ss", 1.0)

    monkeypatch.setattr(mihomo_module.subprocess, "run", timeout)
    assert adapter._listener_socket_snapshot(ports={5203}) is None

    monkeypatch.setattr(
        mihomo_module.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("ss unavailable")),
    )
    assert adapter._listener_socket_snapshot(ports={5202}) is None


def test_listener_socket_snapshot_rejects_oversized_output(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MihomoHttpAdapter()
    monkeypatch.setattr(
        mihomo_module.subprocess,
        "run",
        lambda *_args, **_kwargs: type("Result", (), {"returncode": 0, "stdout": "x" * (64 * 1024 + 1)})(),
    )
    assert adapter._listener_socket_snapshot(ports={5202}) is None


def test_apply_server_to_selector_treats_controller_404_as_missing_selector(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(config_path, {"secret": "secret"})

    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)

    def _raise_404(path: str) -> dict:  # noqa: ANN001
        request = httpx.Request("GET", f"{DEFAULT_BASE_URL}{path}")
        response = httpx.Response(404, request=request)
        raise httpx.HTTPStatusError("not found", request=request, response=response)

    adapter._get_json = _raise_404  # type: ignore[method-assign]

    result = adapter.apply_server_to_selector("fwrouter-subject-missing", "vpn-global")

    assert result.ok is False
    assert result.error_code == "MIHOMO_SELECTOR_NOT_FOUND"
    assert result.details["http_status"] == 404


def test_mihomo_delay_accepts_logical_fallback_group(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(config_path, {"secret": "secret"})
    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    adapter._proxies = lambda: {  # type: ignore[method-assign]
        "logical profile": {"type": "Fallback", "all": ["member-a", "member-b"]},
        "member-a": {"type": "Vless"},
        "member-b": {"type": "Vless"},
    }
    adapter._delay_json = lambda *_args, **_kwargs: {"delay": 42}  # type: ignore[method-assign]

    result = adapter.check_delay("logical profile", timeout_ms=1000)

    assert result.ok is True
    assert result.delay_ms == 42
    assert result.details["logical_group"] is True


def test_mihomo_logical_group_state_normalizes_native_member_history(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(config_path, {"secret": "secret"})
    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    adapter._proxies = lambda: {
        "logical profile": {
            "type": "Fallback",
            "now": "member-b",
            "all": ["member-a", "member-b", "member-c"],
        },
        "member-a": {
            "type": "Vless",
            "alive": True,
            "history": [{"time": "2026-09-19T10:00:00Z", "delay": 41}],
        },
        "member-b": {
            "type": "Vless",
            "alive": False,
            "history": [{"time": "2026-09-19T10:01:00Z", "delay": 0}],
        },
        "member-c": {"type": "Vless", "alive": True, "history": []},
    }

    result = adapter.get_logical_group_state("logical profile")

    assert result["ok"] is True
    assert result["effective_member_runtime_identity"] == "member-b"
    assert result["evidence_source"] == "runtime_native"
    assert result["members"] == [
        {
            "runtime_identity": "member-a",
            "status": "healthy",
            "latency_ms": 41,
            "checked_at": "2026-09-19T10:00:00Z",
            "error_code": None,
            "error_message": None,
        },
        {
            "runtime_identity": "member-b",
            "status": "failed",
            "latency_ms": 0,
            "checked_at": "2026-09-19T10:01:00Z",
            "error_code": "RUNTIME_MEMBER_UNAVAILABLE",
            "error_message": None,
        },
        {
            "runtime_identity": "member-c",
            "status": "unknown",
            "latency_ms": None,
            "checked_at": None,
            "error_code": None,
            "error_message": None,
        },
    ]


def test_mihomo_zero_history_is_healthy_only_when_native_alive_and_well_formed(tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(
        base_url=DEFAULT_BASE_URL,
        config_path=tmp_path / "config.yaml",
        contours_path=tmp_path / "contours.json",
    )
    valid_time = "2026-10-10T12:00:00Z"
    adapter._proxies = lambda: {
        "group": {"type": "Fallback", "all": ["zero-live", "zero-dead", "missing", "bool-delay", "negative", "bad-time", "naive-time"]},
        "zero-live": {"alive": True, "history": [{"time": valid_time, "delay": 0}]},
        "zero-dead": {"alive": False, "history": [{"time": valid_time, "delay": 0}]},
        "missing": {"alive": True, "history": []},
        "bool-delay": {"alive": True, "history": [{"time": valid_time, "delay": True}]},
        "negative": {"alive": True, "history": [{"time": valid_time, "delay": -1}]},
        "bad-time": {"alive": True, "history": [{"time": "not-a-time", "delay": 1}]},
        "naive-time": {"alive": True, "history": [{"time": "2026-10-10T12:00:00", "delay": 1}]},
    }

    members = {item["runtime_identity"]: item for item in adapter.get_logical_group_state("group")["members"]}

    assert (members["zero-live"]["status"], members["zero-live"]["latency_ms"]) == ("healthy", 0)
    assert (members["zero-dead"]["status"], members["zero-dead"]["latency_ms"]) == ("failed", 0)
    for name in ("missing", "bool-delay", "negative", "bad-time", "naive-time"):
        assert members[name]["status"] == "unknown"
        assert members[name]["latency_ms"] is None


@pytest.mark.parametrize("strict_recovery", [False, True])
def test_mihomo_group_probe_accepts_zero_and_preserves_last_good_for_invalid_samples(strict_recovery) -> None:
    checked_at = "2026-10-10T12:00:00+00:00"
    snapshot = {
        "ok": True,
        "effective_member_runtime_identity": "bad",
        "members": [
            {"runtime_identity": "zero", "status": "unknown", "latency_ms": None, "checked_at": None},
            {"runtime_identity": "positive", "status": "unknown", "latency_ms": None, "checked_at": None},
            {"runtime_identity": "bad", "status": "healthy", "latency_ms": 17, "checked_at": "previous"},
            {"runtime_identity": "missing", "status": "unknown", "latency_ms": None, "checked_at": None},
        ],
    }

    result = MihomoHttpAdapter._apply_probe_delays(
        snapshot,
        {"zero": 0, "positive": 23, "bad": True, "foreign": 11},
        checked_at=checked_at,
        strict_recovery=strict_recovery,
    )
    assert result["ok"] is True and result["observed_at"] == checked_at
    members = {item["runtime_identity"]: item for item in result["members"]}

    assert set(members) == {"zero", "positive", "bad", "missing"}
    assert members["zero"]["checked_at"] == members["positive"]["checked_at"] == checked_at
    assert members[result["effective_member_runtime_identity"]]["checked_at"] == "previous"
    assert (members["zero"]["status"], members["zero"]["latency_ms"]) == ("healthy", 0)
    assert (members["positive"]["status"], members["positive"]["latency_ms"]) == ("healthy", 23)
    assert members["bad"] == snapshot["members"][2]
    assert members["missing"] == snapshot["members"][3]


def test_mihomo_member_zero_503_requires_fresh_exact_url_state_readback(tmp_path: Path, monkeypatch) -> None:
    adapter = MihomoHttpAdapter(
        base_url=DEFAULT_BASE_URL,
        config_path=tmp_path / "config.yaml",
        contours_path=tmp_path / "contours.json",
    )
    adapter._proxies = lambda: {
        "group": {"type": "Fallback", "now": "member-a", "all": ["member-a"]},
        "member-a": {"type": "Vless", "alive": True, "history": []},
    }  # type: ignore[method-assign]
    probe_url = "https://probe.example.test/generate_204"
    request = httpx.Request("GET", f"{DEFAULT_BASE_URL}/proxies/member-a/delay")
    response = httpx.Response(
        503,
        request=request,
        json={"message": "An error occurred in the delay test"},
    )
    status_error = httpx.HTTPStatusError("503", request=request, response=response)
    adapter._delay_json = lambda *_args, **_kwargs: (_ for _ in ()).throw(status_error)  # type: ignore[method-assign]
    reads: list[tuple[str, float | None]] = []
    probe_start = datetime.fromisoformat("2026-10-10T12:00:00+00:00")
    sample_time = datetime.fromisoformat("2026-10-10T12:00:00.500000+00:00")
    observed_end = datetime.fromisoformat("2026-10-10T12:00:01+00:00")

    def read_proxy_state(path: str, *, timeout_seconds: float | None = None) -> dict:
        reads.append((path, timeout_seconds))
        return {
            "extra": {
                probe_url: {
                    "alive": True,
                    "history": [{"time": sample_time.isoformat(), "delay": 0}],
                },
            },
        }

    adapter._get_json = read_proxy_state  # type: ignore[method-assign]

    _use_adapter_clock(monkeypatch, probe_start, observed_end)
    result = adapter.check_delay("member-a", test_url=probe_url, timeout_ms=1000)

    assert result.ok is True
    assert result.delay_ms == 0
    assert reads == [("/proxies/member-a", 1.5)]
    zero_evidence = result.details["controller_response"]["native_zero_readback"]
    assert zero_evidence["evidence_source"] == "runtime_native_url_history"
    assert zero_evidence["controller_http_status"] == 503
    assert datetime.fromisoformat(zero_evidence["confirmed_at"]) == observed_end
    assert probe_url not in repr(zero_evidence)

    _use_adapter_clock(monkeypatch, probe_start, observed_end, observed_end, observed_end)
    member_probe = adapter.probe_logical_member("group", "member-a", test_url=probe_url, timeout_ms=1000)
    assert member_probe["ok"] is True
    assert member_probe["members"][0]["status"] == "healthy"
    assert member_probe["members"][0]["latency_ms"] == 0
    assert member_probe["probe_evidence"]["controller_http_status"] == 503
    assert reads == [("/proxies/member-a", 1.5), ("/proxies/member-a", 1.5)]


def test_mihomo_member_zero_503_without_exact_fresh_proof_stays_failed(tmp_path: Path, monkeypatch) -> None:
    adapter = MihomoHttpAdapter(
        base_url=DEFAULT_BASE_URL,
        config_path=tmp_path / "config.yaml",
        contours_path=tmp_path / "contours.json",
    )
    adapter._proxies = lambda: {
        "group": {"type": "Fallback", "now": "member-a", "all": ["member-a"]},
        "member-a": {"type": "Vless", "alive": True, "history": []},
    }  # type: ignore[method-assign]
    probe_url = "https://probe.example.test/generate_204"
    request = httpx.Request("GET", f"{DEFAULT_BASE_URL}/proxies/member-a/delay")
    generic_error = httpx.HTTPStatusError(
        "503",
        request=request,
        response=httpx.Response(
            503,
            request=request,
            json={"message": "An error occurred in the delay test"},
        ),
    )

    probe_start = datetime.fromisoformat("2026-10-10T12:00:00+00:00")
    sample_time = datetime.fromisoformat("2026-10-10T12:00:00.500000+00:00")
    observed_end = datetime.fromisoformat("2026-10-10T12:00:01+00:00")
    stale_time = datetime.fromisoformat("2026-10-10T11:59:59+00:00")
    future_time = datetime.fromisoformat("2026-10-10T12:00:02+00:00")

    def check_state(state_or_factory: Any) -> None:
        _use_adapter_clock(monkeypatch, probe_start, observed_end)
        adapter._delay_json = lambda *_args, **_kwargs: (_ for _ in ()).throw(generic_error)  # type: ignore[method-assign]
        state_factory = state_or_factory if callable(state_or_factory) else lambda: state_or_factory
        adapter._get_json = lambda *_args, **_kwargs: state_factory()  # type: ignore[method-assign]
        result = adapter.check_delay("member-a", test_url=probe_url, timeout_ms=1000)
        assert result.ok is False
        assert result.delay_ms is None
        assert result.error_code == "MIHOMO_DELAY_FAILED"

    fresh = lambda alive=True, delay=0, checked_at=sample_time: {
        "alive": alive,
        "history": [{"time": checked_at.isoformat(), "delay": delay}],
    }
    check_state(lambda: {"extra": {"another-url": fresh()}})
    check_state(lambda: {"extra": {probe_url: fresh(alive=False)}})
    check_state(lambda: {"extra": {probe_url: {"alive": True, "history": [{"time": sample_time.isoformat(), "delay": True}]}}})
    check_state(lambda: {"extra": {probe_url: fresh(delay=-1)}})
    check_state(lambda: {"extra": {probe_url: fresh(delay=65536)}})
    check_state(lambda: {"extra": {probe_url: {"alive": True, "history": [{"time": "not-a-time", "delay": 0}]}}})
    check_state(lambda: {"extra": {probe_url: {"alive": True, "history": [{"time": "2026-10-10T12:00:00", "delay": 0}]}}})
    check_state(lambda: {"extra": {probe_url: {"alive": True, "history": [{"delay": 0}]}}})
    check_state(lambda: {"extra": {probe_url: {"history": [{"time": sample_time.isoformat(), "delay": 0}]}}})
    check_state(lambda: {"alive": True, "history": [{"time": sample_time.isoformat(), "delay": 0}]})
    check_state(lambda: {"extra": {probe_url: fresh(checked_at=stale_time)}})
    check_state(lambda: {"extra": {probe_url: fresh(checked_at=future_time)}})

    _use_adapter_clock(monkeypatch, probe_start, observed_end, observed_end)
    adapter._delay_json = lambda *_args, **_kwargs: (_ for _ in ()).throw(generic_error)  # type: ignore[method-assign]
    adapter._get_json = lambda *_args, **_kwargs: {"extra": {}}  # type: ignore[method-assign]
    member_probe = adapter.probe_logical_member("group", "member-a", test_url=probe_url, timeout_ms=1000)
    assert member_probe["ok"] is False
    assert member_probe["members"] == []


def test_mihomo_delay_zero_fallback_does_not_probe_on_other_errors(tmp_path: Path, monkeypatch) -> None:
    adapter = MihomoHttpAdapter(
        base_url=DEFAULT_BASE_URL,
        config_path=tmp_path / "config.yaml",
        contours_path=tmp_path / "contours.json",
    )
    adapter._proxies = lambda: {"member-a": {"type": "Vless"}}  # type: ignore[method-assign]
    request = httpx.Request("GET", f"{DEFAULT_BASE_URL}/proxies/member-a/delay")
    calls: list[str] = []
    adapter._get_json = lambda path, **_kwargs: calls.append(path) or {"extra": {}}  # type: ignore[method-assign]

    adapter._delay_json = lambda *_args, **_kwargs: {"delay": 0}  # type: ignore[method-assign]
    normal_zero = adapter.check_delay("member-a", test_url="https://probe.example.test/generate_204")
    assert normal_zero.ok is True
    assert normal_zero.delay_ms == 0
    assert normal_zero.details["controller_response"] == {"delay": 0}
    assert calls == []

    for invalid_delay in (True, -1, 65536, 1.5, "0", None):
        adapter._delay_json = lambda *_args, _delay=invalid_delay, **_kwargs: {"delay": _delay}  # type: ignore[method-assign]
        invalid_result = adapter.check_delay("member-a", test_url="https://probe.example.test/generate_204")
        assert invalid_result.ok is False
        assert invalid_result.error_code == "MIHOMO_DELAY_RESPONSE_INVALID"

    for exception in (
        httpx.HTTPStatusError("429", request=request, response=httpx.Response(429, request=request)),
        httpx.HTTPStatusError("500", request=request, response=httpx.Response(500, request=request)),
        httpx.ReadTimeout("timeout", request=request),
        httpx.HTTPStatusError(
            "503 other",
            request=request,
            response=httpx.Response(503, request=request, json={"message": "unrelated"}),
        ),
    ):
        adapter._delay_json = lambda *_args, _exception=exception, **_kwargs: (_ for _ in ()).throw(_exception)  # type: ignore[method-assign]
        result = adapter.check_delay("member-a", test_url="https://probe.example.test/generate_204")
        assert result.ok is False

    assert calls == []

    generic_error = httpx.HTTPStatusError(
        "503",
        request=request,
        response=httpx.Response(
            503,
            request=request,
            json={"message": "An error occurred in the delay test"},
        ),
    )
    adapter._delay_json = lambda *_args, **_kwargs: (_ for _ in ()).throw(generic_error)  # type: ignore[method-assign]
    adapter._get_json = lambda *_args, **_kwargs: (_ for _ in ()).throw(httpx.ConnectTimeout("readback timeout"))  # type: ignore[method-assign]
    _use_adapter_clock(monkeypatch, datetime.fromisoformat("2026-10-10T12:00:00+00:00"))
    no_readback = adapter.check_delay("member-a", test_url="https://probe.example.test/generate_204")
    assert no_readback.ok is False
    assert no_readback.error_code == "MIHOMO_DELAY_FAILED"


def test_mihomo_bulk_logical_state_uses_one_runtime_inventory_snapshot(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    contours_path = tmp_path / "contours.yaml"
    _write_yaml(config_path, {"secret": "secret"})
    adapter = MihomoHttpAdapter(base_url=DEFAULT_BASE_URL, config_path=config_path, contours_path=contours_path)
    calls: list[bool] = []

    def _proxies() -> dict:
        calls.append(True)
        return {
            "group-a": {"type": "Fallback", "now": "member-a", "all": ["member-a"]},
            "group-b": {"type": "Fallback", "now": "member-b", "all": ["member-b"]},
            "member-a": {"alive": True, "history": [{"time": "2026-09-19T10:00:00Z", "delay": 41}]},
            "member-b": {"alive": True, "history": [{"time": "2026-09-19T10:00:00Z", "delay": 52}]},
        }

    adapter._proxies = _proxies

    result = adapter.get_logical_groups_state(["group-a", "group-b"])

    assert len(result) == 2
    assert calls == [True]


def test_mihomo_probe_delay_preserves_matching_runtime_timestamp() -> None:
    snapshot = {
        "members": [
            {
                "runtime_identity": "member-a",
                "status": "healthy",
                "latency_ms": 41,
                "checked_at": "2026-09-20T04:06:49.742098336Z",
                "error_code": None,
                "error_message": None,
            }
        ]
    }

    result = MihomoHttpAdapter._apply_probe_delays(
        snapshot,
        {"member-a": 41},
        checked_at="2026-09-20T04:06:50.100000+00:00",
    )

    assert result["members"][0]["checked_at"] == "2026-09-20T04:06:49.742098336Z"


def test_recovery_selection_snapshot_uses_one_bounded_nested_selector_read(monkeypatch, tmp_path):
    adapter = MihomoHttpAdapter(
        base_url=DEFAULT_BASE_URL,
        config_path=tmp_path / "config.yaml",
        contours_path=tmp_path / "contours.json",
    )
    proxies = {
        "vpn-global": {"type": "Selector", "now": "vpn-auto", "all": ["vpn-auto", "DIRECT"]},
        "vpn-auto": {"type": "Selector", "now": "logical-runtime-name", "all": ["logical-runtime-name"]},
        "logical-runtime-name": {"type": "Fallback", "now": "member-runtime-name", "all": ["member-runtime-name"]},
        "member-runtime-name": {"type": "Shadowsocks", "alive": True, "history": []},
    }
    reads = []
    monkeypatch.setattr(adapter, "_proxies", lambda *, timeout_seconds=None: reads.append(timeout_seconds) or proxies)

    result = adapter.get_recovery_selection_snapshot("logical-runtime-name", timeout_seconds=1.5)

    assert result == {
        "active_target": "logical-runtime-name",
        "effective_member_runtime_identity": "member-runtime-name",
        "ok": True,
    }
    assert reads == [1.5]
    assert result["active_target"] != "logical-provider-id"
    assert result["effective_member_runtime_identity"] != "provider-member-id"


def test_simple_udp_domain_native_guard_aliases_preserve_exact_parity_and_reject_extra_conditions() -> None:
    proxies = {"vpn-auto": {"all": ["REJECT"], "now": "REJECT"},
               "vpn-global": {"all": ["vpn-auto", "REJECT"], "now": "vpn-auto"}}
    for native_type, config_type in [("Domain", "DOMAIN"), ("DomainSuffix", "DOMAIN-SUFFIX"), ("DomainKeyword", "DOMAIN-KEYWORD")]:
        guard = f"AND,((NETWORK,udp),({config_type},owned.test)),REJECT"
        config = yaml.safe_dump({"rules": [f"{config_type},owned.test,vpn-global", guard, "MATCH,DIRECT"],
            "proxy-groups": [{"name": "vpn-auto", "proxies": ["REJECT"]},
                             {"name": "vpn-global", "proxies": ["vpn-auto", "REJECT"]}],
            "sub-rules": {"fwrouter-transparent": [f"{config_type},owned.test,vpn-global", guard, "MATCH,DIRECT"],
                          "fwrouter-full-vpn": ["MATCH,vpn-global", "NETWORK,udp,REJECT"]}})
        for condition, operator in [(native_type, " && "), (native_type, ","), (config_type, ",")]:
            native = [{"type": native_type, "payload": "owned.test", "proxy": "vpn-global"},
                      {"type": "AND", "payload": f"((Network,udp){operator}({condition},owned.test))", "proxy": "REJECT"},
                      {"type": "Match", "payload": "", "proxy": "DIRECT"}]
            assert MihomoHttpAdapter._vpn_udp_policy_readback(config, proxies, native)["native_top_level_rules_match"] is True
            native[1]["payload"] = f"((Network,udp),({condition},owned.test),(Network,tcp))"
            assert MihomoHttpAdapter._vpn_udp_policy_readback(config, proxies, native)["native_top_level_rules_match"] is False


def _install_streaming_mock_controller(monkeypatch, status: int, body: bytes):
    responses: list[weakref.ReferenceType] = []
    requests = []
    streams = []

    class TrackingByteStream(httpx.SyncByteStream):
        def __init__(self, content: bytes) -> None:
            self._chunks = [content]
            self.was_closed = False

        def __iter__(self):
            while self._chunks:
                yield self._chunks.pop(0)

        def close(self) -> None:
            self.was_closed = True
            self._chunks.clear()

    def handler(request):
        requests.append(request)
        stream = TrackingByteStream(body)
        response = httpx.Response(status, stream=stream, headers={"content-type": "application/json"})
        streams.append(stream)
        responses.append(weakref.ref(response))
        return response

    transport = httpx.MockTransport(handler)
    client_options = []

    def make_client(*, timeout, trust_env):
        client_options.append((timeout, trust_env))
        return _REAL_HTTPX_CLIENT(transport=transport, timeout=timeout, trust_env=trust_env)

    monkeypatch.setattr(mihomo_module.httpx, "Client", make_client)
    adapter = MihomoHttpAdapter(base_url="http://controller.test", timeout_seconds=7.0)
    adapter._headers = lambda: {"Authorization": "Bearer synthetic-test-token"}  # type: ignore[method-assign]
    return adapter, responses, requests, streams, client_options


def test_get_json_streams_large_rule_body_without_caching_raw_response_content(monkeypatch) -> None:
    rules = [f"DOMAIN-SUFFIX,r{index:06d}.test,vpn-global" for index in range(199_257)]
    payload = {"rules": rules, "metadata": {"source": "synthetic"}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    adapter, response_refs, requests, streams, client_options = _install_streaming_mock_controller(
        monkeypatch, 200, body,
    )
    monkeypatch.setattr(adapter, "_headers", lambda: {"Authorization": "Bearer synthetic-test-token"})
    was_enabled = gc.isenabled()
    try:
        gc.disable()
        result = adapter._get_json("/rules", timeout_seconds=2.5)
        assert result == payload
        assert len(result["rules"]) == 199_257
        assert result["rules"][0] == rules[0]
        assert result["rules"][-1] == rules[-1]
        response = response_refs[0]()
        assert response is not None
        assert getattr(response, "_content", None) is None
        assert response.is_closed
        assert streams[0].was_closed
        assert streams[0]._chunks == []
        assert requests[0].method == "GET"
        assert str(requests[0].url) == "http://controller.test/rules"
        assert requests[0].headers["authorization"] == "Bearer synthetic-test-token"
        assert client_options == [(2.5, False)]
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_get_json_wraps_non_dict_streamed_json(monkeypatch) -> None:
    adapter, _refs, _requests, streams, _options = _install_streaming_mock_controller(
        monkeypatch, 200, b'["first", "last"]',
    )

    assert adapter._get_json("/proxies") == {"value": ["first", "last"]}
    assert streams[0].was_closed


def test_get_json_stream_parse_and_status_errors_close_stream_without_changing_errors(monkeypatch) -> None:
    invalid_adapter, invalid_refs, _requests, invalid_streams, _options = _install_streaming_mock_controller(
        monkeypatch, 200, b"{invalid-json",
    )
    with pytest.raises(json.JSONDecodeError):
        invalid_adapter._get_json("/rules")
    invalid_response = invalid_refs[0]()
    assert invalid_response is not None and getattr(invalid_response, "_content", None) is None
    assert invalid_streams[0].was_closed

    status_adapter, status_refs, _requests, status_streams, _options = _install_streaming_mock_controller(
        monkeypatch, 503, b'{"error":"unavailable"}',
    )
    with pytest.raises(httpx.HTTPStatusError) as raised:
        status_adapter._get_json("/rules")
    assert raised.value.response.status_code == 503
    status_response = status_refs[0]()
    assert status_response is not None and getattr(status_response, "_content", None) is None
    assert status_streams[0].was_closed


def test_raw_reject_selector_observation_is_distinct_from_active_server_identity(tmp_path: Path) -> None:
    adapter = MihomoHttpAdapter(config_path=tmp_path / "config.yaml")
    proxies = {"vpn-global": {"now": "REJECT", "all": ["REJECT", "fixed-target"]}}
    assert adapter._selected_proxy_id("vpn-global", proxies=proxies) is None
    assert adapter._selected_target("vpn-global", proxies=proxies) == "REJECT"

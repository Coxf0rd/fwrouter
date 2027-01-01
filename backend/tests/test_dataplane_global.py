from __future__ import annotations
from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env

import json
from pathlib import Path
import subprocess
from threading import Event
from types import SimpleNamespace

import pytest

from fwrouter_api.services.dataplane_nft_constants import REQUIRED_CHAINS
from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
from fwrouter_api.adapters.scripts import ScriptResult
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.services import dataplane_status
from fwrouter_api.services.dataplane_global import (
    MISSING_ACTIVE_DATAPLANE_MODE_MISMATCH,
    MISSING_DNSMASQ_DOMAIN_SELECTIVE,
    MISSING_EFFECTIVE_RULES,
    MISSING_MIHOMO_TPROXY,
    MISSING_MIHOMO_TRANSPARENT_CONTOUR,
    MISSING_OWNED_TABLE,
    MISSING_VPN_TPROXY_HANDOFF,
    build_applied_runtime_enforcement,
    build_global_preflight,
    build_nft_rule_sets,
    read_effective_rules_artifact,
    validate_global_mode_request,
)
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
from fwrouter_api.services.live_probe_cache import _CACHE, _CACHE_LOCK, _INFLIGHT, clear_live_probe_cache
from fwrouter_api.services import live_probe_cache




def test_runtime_check_paths_uses_manifest_without_revalidating_applied_file(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    paths = get_settings().paths.generated_dir / "dataplane"
    paths.mkdir(parents=True)
    applied_nft = paths / "applied.nft"
    applied_manifest = paths / "applied-manifest.json"
    applied_nft.write_text("table inet fwrouter_v2 {}", encoding="utf-8")
    applied_manifest.write_text("{}", encoding="utf-8")
    candidate_nft = paths / "candidate.nft"
    candidate_manifest = paths / "candidate-manifest.json"
    candidate_nft.write_text("table inet fwrouter_v2 {}", encoding="utf-8")
    candidate_manifest.write_text("{}", encoding="utf-8")

    assert dataplane_status._runtime_check_paths() == (None, str(applied_manifest))
    applied_nft.unlink()
    assert dataplane_status._runtime_check_paths() == (None, str(applied_manifest))


def test_runtime_check_paths_keeps_candidate_validation_and_empty_fallback(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    paths = get_settings().paths.generated_dir / "dataplane"
    paths.mkdir(parents=True)
    candidate_nft = paths / "candidate.nft"
    candidate_manifest = paths / "candidate-manifest.json"
    candidate_nft.write_text("table inet fwrouter_v2 {}", encoding="utf-8")
    candidate_manifest.write_text("{}", encoding="utf-8")

    assert dataplane_status._runtime_check_paths() == (
        str(candidate_nft),
        str(candidate_manifest),
    )

    candidate_manifest.unlink()
    assert dataplane_status._runtime_check_paths() == (None, None)


def test_runtime_status_passes_empty_candidate_and_preserves_live_readback(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    paths = get_settings().paths.generated_dir / "dataplane"
    paths.mkdir(parents=True)
    applied_nft = paths / "applied.nft"
    applied_manifest = paths / "applied-manifest.json"
    applied_nft.write_text("table inet fwrouter_v2 {}", encoding="utf-8")
    applied_manifest.write_text("{}", encoding="utf-8")
    calls: list[tuple[str, list[str] | None]] = []

    class Runner:
        def run(self, script_id: str, *, extra_args: list[str] | None = None):
            calls.append((script_id, extra_args))
            return ScriptResult(
                script_id=script_id,
                argv=(),
                returncode=0,
                stdout='{"ok":true,"table_exists":true}',
                stderr="",
            )

    monkeypatch.setattr(dataplane_status, "DEFAULT_SCRIPT_RUNNER", Runner())
    monkeypatch.setattr(
        dataplane_status,
        "inspect_transparent_path_counters",
        lambda: {"mark_observed": False},
    )
    monkeypatch.setattr(
        dataplane_status,
        "applied_nft_markers_match_live",
        lambda path: {"ok": True, "checked": path == applied_nft},
    )

    payload = dataplane_status._read_live_dataplane_payload()

    assert calls == [("dataplane_check", ["", str(applied_manifest)])]
    assert payload is not None
    assert payload["table_exists"] is True
    assert payload["transparent_path"] == {"mark_observed": False}
    assert payload["artifact_consistency"] == {"ok": True, "checked": True}

    monkeypatch.setattr(
        dataplane_status,
        "applied_nft_markers_match_live",
        lambda path: {"ok": False, "missing_markers_count": 1},
    )
    drift_payload = dataplane_status._read_live_dataplane_payload()
    assert drift_payload is not None
    assert drift_payload["ok"] is False
    assert drift_payload["error_code"] == "LIVE_DATAPLANE_ARTIFACT_DRIFT"
    assert drift_payload["artifact_consistency"]["missing_markers_count"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "absent", "required", "unknown", "missing-intent", "explicit-health", "explicit-payload",
        "failed-direct", "live-unknown", "live-vpn", "live-selective",
    ],
)
def test_generic_core_status_skips_mihomo_only_when_absence_is_confirmed(
    monkeypatch, tmp_path: Path, isolated_host_observations, case: str,
) -> None:
    from fwrouter_api.services import dataplane_global, dnsmasq

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    routing = {"desired_mode": "direct", "applied_mode": "direct", "apply_state": "clean"}
    rules = {"selective_default": "direct", "rules": []}
    live_payload = {"table_exists": True, "required_chains": dict.fromkeys(REQUIRED_CHAINS, True)}
    provided = MihomoHealth(MihomoRuntimeState.RUNNING, details={"checked_at": "existing-observation"})
    probed = MihomoHealth(MihomoRuntimeState.FAILED, details={"checked_at": "managed-adapter-observation"})
    unconfirmed = {
        "failed-direct": {"ok": False, "mode": "direct"},
        "live-unknown": {"ok": True, "mode": "unknown"},
        "live-vpn": {"ok": True, "mode": "vpn"},
        "live-selective": {"ok": True, "mode": "selective"},
    }
    readback = unconfirmed.get(case, {"ok": True, "mode": "direct"})
    mode_calls = []
    classifications = []
    health_calls = []
    seen_preflights = []

    def probe_mode():
        mode_calls.append(True)
        return readback

    def classify(snapshot):
        classifications.append(snapshot)
        return {"required": False, "unknown": None}.get(case, True)

    def adapter_health():
        health_calls.append(True)
        return probed

    def capture_preflight(**kwargs):
        preflight = build_global_preflight(**kwargs)
        seen_preflights.append((kwargs["mihomo_health"], preflight["mihomo"]))
        return preflight

    def read_intent(*, expire_ttl):
        assert expire_ttl is False
        return None if case == "missing-intent" else routing

    monkeypatch.setattr(dataplane_status, "get_routing_global_state", read_intent)
    monkeypatch.setattr(dataplane_status, "get_core_bypass_state", lambda: {"enabled": False})
    monkeypatch.setattr(dataplane_status, "read_live_dataplane_payload", lambda: live_payload)
    monkeypatch.setattr(dataplane_status, "read_applied_manifest", lambda: {
        "routing_global_state": routing, "extra": {"rules_effective": rules},
    })
    monkeypatch.setattr(dataplane_status, "probe_live_global_mode", probe_mode)
    monkeypatch.setattr(dataplane_status, "vpn_runtime_not_configured", classify)
    monkeypatch.setattr(dataplane_status, "build_global_preflight", capture_preflight)
    monkeypatch.setattr(dataplane_global, "active_vpn_dataplane_adapter", lambda: {})
    monkeypatch.setattr(dataplane_global, "DEFAULT_MIHOMO_ADAPTER", SimpleNamespace(health=adapter_health))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})

    options = {
        "explicit-payload": {"live_payload": live_payload},
        "explicit-health": {"mihomo_health": provided},
    }.get(case, {})
    state = dataplane_status.build_runtime_enforcement_state(force_refresh=True, **options)
    assert mode_calls == [True]
    assert state["live_global_mode"] == readback["mode"]
    if case in unconfirmed:
        assert state["active_mode_matches_intent"] is False
        assert state["traffic_enforcement_guaranteed"] is False
        assert state["missing_runtime_requirements"] == [MISSING_ACTIVE_DATAPLANE_MODE_MISMATCH]
    else:
        assert state["enforcement_level"] == "global_direct_enforced"
        assert state["active_mode_matches_intent"] is True
        assert state["traffic_enforcement_guaranteed"] is True
    assert state["supported_modes"]["vpn"] is False
    ((used_health, observed),) = seen_preflights
    if case == "absent":
        assert classifications == [routing] and health_calls == []
        assert used_health.runtime_state == MihomoRuntimeState.NOT_CONFIGURED
        assert observed == {"runtime_state": "not_configured", "message": "VPN runtime is not configured.", "details": {}}
    elif case == "explicit-health":
        assert classifications == health_calls == []
        assert used_health is provided and observed["details"] is provided.details
    else:
        assert classifications == ([routing] if case in {"required", "unknown"} else [])
        assert health_calls == [True] and used_health is None
        assert observed["runtime_state"] == "failed" and observed["details"] is probed.details


def test_runtime_status_script_failure_remains_unavailable(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    paths = get_settings().paths.generated_dir / "dataplane"
    paths.mkdir(parents=True)
    applied_manifest = paths / "applied-manifest.json"
    applied_manifest.write_text("{}", encoding="utf-8")

    class Runner:
        def run(self, script_id: str, *, extra_args: list[str] | None = None):
            raise dataplane_status.ScriptRunnerError("bounded fake failure")

    monkeypatch.setattr(dataplane_status, "DEFAULT_SCRIPT_RUNNER", Runner())

    def fail_if_counter_read():
        raise AssertionError("must not read counters after check failure")

    monkeypatch.setattr(dataplane_status, "inspect_transparent_path_counters", fail_if_counter_read)

    assert dataplane_status._read_live_dataplane_payload() is None


def test_build_nft_rule_sets_protects_custom_proxy_ip(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "custom-https:test:deadbeef",
                "Test Proxy",
                "pytest",
                "active",
            ),
        )
        connection.execute(
            """
            INSERT INTO server_custom_https_proxy (
                server_id,
                host,
                port,
                username,
                password,
                tls,
                sni,
                skip_cert_verify,
                path,
                proxy_type
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "custom-https:test:deadbeef",
                "192.0.2.44",
                8000,
                "user",
                "pass",
                0,
                "",
                0,
                "",
                "socks5",
            ),
        )

    nft_sets = build_nft_rule_sets(None)

    assert "192.0.2.44/32" in nft_sets["protected_ipv4"]
    assert "192.168.0.0/16" in nft_sets["protected_ipv4"]


def test_read_effective_rules_artifact_falls_back_to_last_good(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    clear_live_probe_cache()
    paths = get_settings().paths
    last_good_rules = paths.state_dir / "last-good" / "rules"
    last_good_rules.mkdir(parents=True, exist_ok=True)
    (last_good_rules / "effective-rules.json").write_text(
        '{"selective_default":"direct","rules":[{"kind":"domain","action":"VPN","value":"instagram.com"}]}',
        encoding="utf-8",
    )

    artifact = read_effective_rules_artifact()

    assert artifact is not None
    assert artifact["rules"][0]["value"] == "instagram.com"


def test_read_effective_rules_artifact_fresh_bypasses_stale_cache_and_inflight(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    clear_live_probe_cache()
    monkeypatch.setattr(live_probe_cache, "monotonic", lambda: 1234.0)
    paths = get_settings().paths
    generated_rules = paths.generated_dir / "rules"
    generated_rules.mkdir(parents=True)
    effective_path = generated_rules / "effective-rules.json"
    key = "dataplane_global.effective_rules_artifact"
    latest = {"selective_default": "direct", "rules": [{"kind": "domain", "action": "VPN", "value": "fresh.example"}]}
    older = {"selective_default": "direct", "rules": [{"kind": "domain", "action": "VPN", "value": "older.example"}]}

    assert read_effective_rules_artifact() is None
    with _CACHE_LOCK:
        cached_none = _CACHE[key]
    effective_path.write_text(json.dumps(latest), encoding="utf-8")
    assert read_effective_rules_artifact() is None
    assert read_effective_rules_artifact(fresh=True) == latest
    with _CACHE_LOCK:
        assert _CACHE[key] is cached_none

    clear_live_probe_cache()
    assert read_effective_rules_artifact() == latest
    with _CACHE_LOCK:
        cached_old_artifact = _CACHE[key]
    effective_path.write_text(json.dumps(older), encoding="utf-8")
    assert read_effective_rules_artifact() == latest
    class NeverWaitEvent(Event):
        def wait(self, timeout=None):
            raise AssertionError("fresh artifact read waited for a stale in-flight cache loader")

    with _CACHE_LOCK:
        monkeypatch.setitem(_INFLIGHT, key, (NeverWaitEvent(), {"value": latest}))
        inflight_entry = _INFLIGHT[key]
    assert read_effective_rules_artifact(fresh=True) == older
    with _CACHE_LOCK:
        assert _CACHE[key] is cached_old_artifact
        assert _INFLIGHT[key] is inflight_entry

    with _CACHE_LOCK:
        monkeypatch.delitem(_CACHE, key)
    assert read_effective_rules_artifact(fresh=True) == older
    with _CACHE_LOCK:
        assert key not in _CACHE
        assert _INFLIGHT[key] is inflight_entry
    with _CACHE_LOCK:
        monkeypatch.delitem(_INFLIGHT, key)

    effective_path.unlink()
    last_good_path = paths.state_dir / "last-good" / "rules" / "effective-rules.json"
    last_good_path.parent.mkdir(parents=True, exist_ok=True)
    last_good_path.write_text(json.dumps(latest), encoding="utf-8")
    assert read_effective_rules_artifact(fresh=True) == latest
    last_good_path.unlink()
    assert read_effective_rules_artifact(fresh=True) is None


def test_external_vpn_module_can_supply_vpn_contour(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.external_vpn._external_vpn_runtime_ready",
        lambda module: True,
    )
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "replacement_target": "mihomo",
            "location": "host",
            "runtime_type": "provider-a",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
                "full_tcp_redir_port": "16082",
                "full_udp_tproxy_port": "16083",
            },
        }
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "vpn"},
        mihomo_health=MihomoHealth(
            runtime_state=MihomoRuntimeState.STOPPED,
            message="mihomo unavailable",
            details={},
        ),
    )

    assert preflight["can_enforce_global_vpn"] is True
    assert preflight["vpn_adapter"]["adapter"] == "external_vpn_module"
    assert preflight["vpn_contour"]["adapter"] == "external_vpn_module"
    assert preflight["vpn_contour"]["redir_port"] == 16080
    assert preflight["vpn_contour"]["tproxy_port"] == 16081
    assert preflight["vpn_contour"]["full_vpn_redir_port"] == 16082
    assert preflight["vpn_contour"]["full_vpn_tproxy_port"] == 16083


def test_global_vpn_preflight_allows_prepare_with_empty_reject_selector_without_egress(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._module_state",
        lambda _name: {"desired_state": "enabled"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    preflight = build_global_preflight(
        routing={"desired_mode": "vpn", "applied_mode": "vpn", "server_mode": "auto"},
        mihomo_health=MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id=None,
            message="empty eligible pool",
            details={
                "vpn_udp_policy": {"policy_installed": True},
                "config": {
                    "redir_port": 5202, "tproxy_port": 5203, "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {
                            "ready": True, "isolated_from_explicit_proxy": True,
                            "redir_port": 5202, "tproxy_port": 5203,
                            "transparent_tcp_listener_present": True,
                            "transparent_udp_listener_present": True,
                            "transparent_tcp_ready": True, "transparent_udp_ready": True,
                        },
                        "domain_selective": {"ready": True},
                    },
                },
                "selectors": {
                    "vpn_global_exists": True, "vpn_global_now": "vpn-auto",
                    "vpn_auto_now": None, "vpn_auto_selected_target": "REJECT",
                    "vpn_global_targets": ["vpn-auto", "REJECT"],
                    "vpn_auto_targets": ["REJECT"],
                },
            },
        ),
        check_details={"vpn_external_path_verified": False},
        effective_rules_artifact={"rules": []},
    )
    assert preflight["can_prepare_global_vpn"] is True
    assert preflight["can_enforce_global_vpn"] is True
    assert preflight["vpn_policy_installed"] is True
    assert preflight["vpn_egress_ready"] is False
    assert preflight["vpn_egress_target_present"] is False
    assert validate_global_mode_request("vpn", preflight=preflight)["ok"] is True
    enforcement = build_applied_runtime_enforcement(
        routing={"desired_mode": "vpn", "applied_mode": "vpn"},
        preflight=preflight,
        live_mode_probe={"ok": True, "mode": "vpn"},
    )
    assert enforcement["enforcement_level"] == "global_vpn_fail_closed"
    assert enforcement["traffic_enforcement_guaranteed"] is True
    assert enforcement["vpn_egress_ready"] is False


def test_selective_vpn_policy_prepare_is_separate_from_egress_verification(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._module_state",
        lambda _name: {"desired_state": "enabled"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    health = MihomoHealth(
        runtime_state=MihomoRuntimeState.RUNNING,
        active_server_id=None,
        message="empty eligible pool",
        details={
            "vpn_udp_policy": {"policy_installed": True},
            "config": {
                "redir_port": 5202, "tproxy_port": 5203, "tun_enabled": True,
                "fwrouter_contours": {
                    "explicit_proxy": {"preserved": True},
                    "transparent_vpn": {
                        "ready": True, "isolated_from_explicit_proxy": True,
                        "redir_port": 5202, "tproxy_port": 5203,
                        "transparent_tcp_listener_present": True,
                        "transparent_udp_listener_present": True,
                        "transparent_tcp_ready": True, "transparent_udp_ready": True,
                    },
                    "domain_selective": {"ready": True},
                },
            },
            "selectors": {
                "vpn_global_exists": True, "vpn_global_now": "vpn-auto",
                "vpn_auto_now": None, "vpn_auto_selected_target": "REJECT",
                "vpn_global_targets": ["vpn-auto", "REJECT"],
                "vpn_auto_targets": ["REJECT"],
            },
        },
    )

    for check_details in (None, {"vpn_external_path_verified": False}):
        preflight = build_global_preflight(
            routing={"desired_mode": "selective", "applied_mode": "selective",
                     "selective_default": "vpn", "server_mode": "auto"},
            mihomo_health=health,
            check_details=check_details,
            effective_rules_artifact={"selective_default": "vpn", "rules": []},
        )
        assert preflight["can_prepare_global_vpn"] is True
        assert preflight["vpn_policy_installed"] is True
        assert preflight["vpn_egress_ready"] is False
        assert preflight["vpn_egress_target_present"] is False
        assert preflight["selective_vpn_ready"] is False
        assert preflight["selective_vpn_policy_ready"] is True
        assert preflight["selective_degraded"] is True

        direct_readback = build_applied_runtime_enforcement(
            routing={"desired_mode": "selective", "applied_mode": "selective",
                     "selective_default": "vpn"},
            preflight=preflight,
            live_mode_probe={"ok": True, "mode": "selective", "selective_default": "direct"},
        )
        assert direct_readback["active_mode_matches_intent"] is False
        assert direct_readback["traffic_enforcement_guaranteed"] is False
        assert direct_readback["missing_runtime_requirements"] == [
            MISSING_ACTIVE_DATAPLANE_MODE_MISMATCH
        ]
        assert direct_readback.get("vpn_egress_ready") is not True


def test_external_vpn_module_without_ready_runtime_is_ignored(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.external_vpn._external_vpn_runtime_ready",
        lambda module: False,
    )
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "replacement_target": "mihomo",
            "runtime_type": "provider-a",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
        }
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "vpn"},
        mihomo_health=MihomoHealth(
            runtime_state=MihomoRuntimeState.STOPPED,
            message="mihomo unavailable",
            details={},
        ),
    )

    assert preflight["vpn_adapter"]["adapter"] == "mihomo"
    assert preflight["can_enforce_global_vpn"] is False


def test_build_nft_rule_sets_includes_local_interface_networks(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._discover_local_interface_protected_networks",
        lambda: (["198.19.77.0/24"], ["2001:db8:77::/64"]),
    )

    nft_sets = build_nft_rule_sets(None)

    assert "198.19.77.0/24" in nft_sets["protected_ipv4"]
    assert "2001:db8:77::/64" in nft_sets["protected_ipv6"]
def test_build_nft_rule_sets_keeps_big_vpn_ip_aggregates(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    nft_sets = build_nft_rule_sets(
        {
            "selective_default": "vpn",
            "rules": [
                {"action": "VPN", "kind": "ip", "value": "8.6.112.0", "source": "big_vpn"},
                {"action": "VPN", "kind": "cidr", "value": "8.47.69.0/32", "source": "big_vpn"},
            ],
        }
    )

    assert "8.6.112.0/32" in nft_sets["vpn_ipv4"]
    assert "8.47.69.0/32" in nft_sets["vpn_ipv4"]


def test_build_nft_rule_sets_forces_android_connectivity_domains_direct(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    nft_sets = build_nft_rule_sets(
        {
            "selective_default": "direct",
            "rules": [
                {"action": "VPN", "kind": "domain", "value": "connectivitycheck.gstatic.com", "source": "big_vpn"},
                {"action": "VPN", "kind": "domain", "value": "clients3.google.com", "source": "big_vpn"},
                {"action": "VPN", "kind": "domain", "value": "www.gstatic.com", "source": "big_vpn"},
            ],
        }
    )

    assert "connectivitycheck.gstatic.com" in nft_sets["direct_domains"]
    assert "clients3.google.com" in nft_sets["direct_domains"]
    assert "www.gstatic.com" in nft_sets["direct_domains"]
    assert "connectivitycheck.gstatic.com" not in nft_sets["vpn_domains"]
    assert "clients3.google.com" not in nft_sets["vpn_domains"]
    assert "www.gstatic.com" not in nft_sets["vpn_domains"]


def test_build_global_preflight_marks_domain_aware_selective_missing_dnsmasq_contract(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._mihomo_health",
        lambda: MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id=None,
            message="ok",
            details={
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {"ready": True, "isolated_from_explicit_proxy": True, "redir_port": 5202, "tproxy_port": 5203},
                        "domain_selective": {"ready": True},
                    },
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 1,
                    "vpn_global_has_vpn_auto": True,
                },
            },
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": False, "missing": ["dhcp_dns_force_mismatch"]},
    )

    routing = {"desired_mode": "selective", "applied_mode": "selective", "selective_default": "direct"}
    chains = {"prerouting": True, "output": True, "forward": True, "postrouting": True}
    artifact = {
        "selective_default": "direct",
        "rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}],
    }
    preflight = build_global_preflight(
        routing=routing, check_details={"required_chains": chains}, effective_rules_artifact=artifact,
        require_runtime_verify=False,
    )

    assert preflight["selective_rules"]["path_kind"] == "domain_aware"
    assert preflight["missing_by_mode"]["selective"] == [MISSING_DNSMASQ_DOMAIN_SELECTIVE]
    assert preflight["can_enforce_global_selective"] is False
    assert preflight["dnsmasq_selective_status"]["ok"] is False
    denial = validate_global_mode_request("selective", preflight=preflight)
    assert denial["ok"] is False
    assert denial["message"] == (
        "Selective routing is blocked because dnsmasq readiness for domain rules is unconfirmed."
    )

    monkeypatch.setattr("fwrouter_api.services.dataplane_global.read_effective_rules_artifact", lambda: None)
    no_rules = build_global_preflight(routing=routing, check_details={"required_chains": chains})
    mixed = build_global_preflight(
        routing=routing,
        check_details={"required_chains": {**chains, "forward": False}},
        effective_rules_artifact=artifact,
    )
    for blocked, missing in (
        (no_rules, [MISSING_EFFECTIVE_RULES]),
        (mixed, [MISSING_DNSMASQ_DOMAIN_SELECTIVE, MISSING_OWNED_TABLE]),
    ):
        result = validate_global_mode_request("selective", preflight=blocked)
        assert result["ok"] is False
        assert (result["stage"], result["code"]) == ("preflight", "SELECTIVE_ENFORCEMENT_NOT_READY")
        assert result["missing"] == missing
        assert result["message"] == (
            "Selective enforcement is not ready because the effective rules artifact or owned-table foundation is missing."
        )


def test_build_global_preflight_marks_transparent_contour_missing_for_vpn_selective(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._mihomo_health",
        lambda: MihomoHealth(
            runtime_state=MihomoRuntimeState.DEGRADED,
            active_server_id=None,
            message="transparent contour invalid",
            details={
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {
                            "ready": False,
                            "isolated_from_explicit_proxy": True,
                            "redir_port": 5202,
                            "tproxy_port": 5203,
                            "listener_loopback_bound": True,
                            "listener_bind_valid": False,
                        },
                        "domain_selective": {"ready": True, "uses_transparent_contour": True},
                    },
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 1,
                    "vpn_global_has_vpn_auto": True,
                },
            },
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "selective", "applied_mode": "selective", "selective_default": "direct"},
        check_details={"required_chains": {"prerouting": True, "output": True, "forward": True, "postrouting": True}},
        effective_rules_artifact={
            "selective_default": "direct",
            "rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}],
        },
        require_runtime_verify=False,
    )

    assert MISSING_MIHOMO_TRANSPARENT_CONTOUR in preflight["missing_by_mode"]["vpn"]
    assert MISSING_MIHOMO_TRANSPARENT_CONTOUR in preflight["missing"]
    assert preflight["can_enforce_global_selective"] is True
    assert preflight["can_enforce_global_vpn"] is False
    assert preflight["selective_vpn_ready"] is False
    assert preflight["selective_degraded"] is True


def test_build_global_preflight_marks_missing_tproxy_handoff_when_mark_seen_without_handoff(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._mihomo_health",
        lambda: MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id="vpn-auto",
            message="ok",
            details={
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {"ready": True, "isolated_from_explicit_proxy": True, "redir_port": 5202, "tproxy_port": 5203},
                        "domain_selective": {"ready": True},
                    },
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 1,
                    "vpn_global_has_vpn_auto": True,
                },
            },
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "vpn", "applied_mode": "vpn", "selective_default": "direct"},
        check_details={
            "required_chains": {"prerouting": True, "output": True, "forward": True, "postrouting": True},
            "transparent_path": {
                "vpn_mark_packets": 12,
                "vpn_mark_tcp_packets": 12,
                "tproxy_handoff_packets": 0,
                "redirect_handoff_tcp_packets": 0,
                "transparent_tcp_flow_observed": False,
                "transparent_flow_observed": False,
                "failure_stage": "vpn_mark_tcp_without_redirect_handoff",
            },
        },
        mihomo_health=MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id="vpn-auto",
            message="ok",
            details={
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {
                            "ready": True,
                            "isolated_from_explicit_proxy": True,
                            "redir_port": 5202,
                            "tproxy_port": 5203,
                            "transparent_tcp_listener_present": True,
                            "transparent_udp_listener_present": True,
                            "transparent_tcp_ready": True,
                            "transparent_udp_ready": True,
                        },
                        "domain_selective": {"ready": True},
                    },
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 1,
                    "vpn_global_has_vpn_auto": True,
                },
                "transparent_runtime": {
                    "transparent_tcp_session_materialized": False,
                    "transparent_udp_session_materialized": False,
                },
            },
        ),
        effective_rules_artifact={
            "selective_default": "direct",
            "rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}],
        },
        require_runtime_verify=True,
    )

    assert MISSING_VPN_TPROXY_HANDOFF in preflight["missing_by_mode"]["vpn"]
    assert preflight["transparent_path"]["failure_stage"] == "vpn_mark_tcp_without_redirect_handoff"
    assert preflight["transparent_path"]["transparent_tcp_session_materialized"] is False


def test_build_global_preflight_requires_canonical_transparent_tcp_listener_for_selective(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "selective", "applied_mode": "selective", "selective_default": "direct"},
        mihomo_health=MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id="vpn-auto",
            message="legacy top-level ports only",
            details={
                "config": {
                    "redir_port": 5202,
                    "tproxy_port": 5203,
                    "tun_enabled": True,
                    "fwrouter_contours": {},
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 1,
                    "vpn_global_has_vpn_auto": True,
                },
            },
        ),
        effective_rules_artifact={
            "selective_default": "direct",
            "rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}],
        },
    )

    assert MISSING_MIHOMO_TRANSPARENT_CONTOUR in preflight["missing_by_mode"]["vpn"]
    assert preflight["mihomo_contours"]["transparent_tcp_listener_present"] is False
    assert preflight["mihomo_contours"]["transparent_tcp_ready"] is False


def test_build_global_preflight_uses_contour_tproxy_port_when_controller_is_degraded(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_global._mihomo_health",
        lambda: MihomoHealth(
            runtime_state=MihomoRuntimeState.DEGRADED,
            active_server_id=None,
            message="controller unauthorized but generated config is present",
            details={
                "config": {
                    "tproxy_port": None,
                    "redir_port": None,
                    "tun_enabled": False,
                    "fwrouter_contours": {
                        "explicit_proxy": {"preserved": True},
                        "transparent_vpn": {
                            "ready": True,
                            "isolated_from_explicit_proxy": True,
                            "redir_port": 5202,
                            "tproxy_port": 5203,
                        },
                        "domain_selective": {
                            "ready": True,
                            "uses_transparent_contour": True,
                            "explicit_proxy_preserved": True,
                        },
                    },
                },
                "selectors": {},
                "error": "401 Unauthorized",
            },
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )

    preflight = build_global_preflight(
        routing={"desired_mode": "direct", "applied_mode": "direct", "selective_default": "direct"},
        check_details={"required_chains": {"prerouting": True, "output": True, "forward": True, "postrouting": True}},
        effective_rules_artifact={
            "selective_default": "direct",
            "rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}],
        },
        require_runtime_verify=False,
    )

    assert preflight["profile"]["mihomo"]["redir_port"] == 5202
    assert preflight["profile"]["mihomo"]["tproxy_port"] == 5203
    assert preflight["profile"]["vpn_routing_contract"]["redir_port"] == 5202
    assert preflight["profile"]["vpn_routing_contract"]["tproxy_port"] == 5203
    assert preflight["vpn_contour"]["redir_port"] == 5202
    assert preflight["vpn_contour"]["tproxy_port"] == 5203
    assert MISSING_MIHOMO_TPROXY not in preflight["missing_by_mode"]["vpn"]


def _counter_output_fixture(*, omit_chain: str | None = None) -> tuple[str, dict[str, str]]:
    required_chains = {
        chain
        for chain, _comment_prefix in dataplane_status.TRANSPARENT_COUNTER_PATTERNS.values()
    }
    entries: list[dict[str, object]] = []
    chain_lines = {chain: [] for chain in required_chains}
    for chain in sorted(required_chains):
        if chain != omit_chain:
            entries.append({"chain": {"family": "inet", "table": "fwrouter_v2", "name": chain}})

    for index, (key, (chain, prefix)) in enumerate(
        dataplane_status.TRANSPARENT_COUNTER_PATTERNS.items(),
        start=1,
    ):
        if chain == omit_chain:
            continue
        # A matching comment without a counter must stay zero. Duplicate
        # comments prove the projection keeps the first matching counter.
        if key == "vpn_mark_udp_selective":
            values: list[tuple[int, int] | None] = [None]
        elif key == "vpn_mark_tcp_full":
            values = [(index, index * 100), (index + 100, (index + 100) * 100)]
        else:
            values = [(index, index * 100)]
        for value in values:
            comment = (
                f"context before {prefix} synthetic suffix"
                if key == "tproxy_handoff_tcp"
                else f"{prefix} synthetic suffix"
            )
            expressions: list[dict[str, object]] = []
            if value is not None:
                packets, byte_count = value
                expressions.append({"counter": {"packets": packets, "bytes": byte_count}})
                chain_lines[chain].append(
                    f'counter packets {packets} bytes {byte_count} comment "{comment}"'
                )
            else:
                chain_lines[chain].append(f'comment "{comment}"')
            entries.append(
                {
                    "rule": {
                        "family": "inet",
                        "table": "fwrouter_v2",
                        "chain": chain,
                        "expr": expressions,
                        "comment": comment,
                    }
                }
            )
    return json.dumps({"nftables": entries}), {
        chain: "\n".join(lines) for chain, lines in chain_lines.items()
    }


def test_transparent_counters_use_one_table_read_and_match_chain_projection(monkeypatch) -> None:
    table_json, chain_outputs = _counter_output_fixture()
    table_calls: list[list[str]] = []

    def table_runner(argv, **_kwargs):
        table_calls.append(argv)
        return SimpleNamespace(stdout=table_json)

    monkeypatch.setattr(dataplane_status.subprocess, "run", table_runner)
    table_projection = dataplane_status.inspect_transparent_path_counters()
    assert len(table_calls) == 1
    assert "table" in table_calls[0]

    chain_calls: list[list[str]] = []

    def chain_runner(argv, **_kwargs):
        chain_calls.append(argv)
        if "table" in argv:
            raise subprocess.CalledProcessError(1, argv, stderr="table snapshot unavailable")
        return SimpleNamespace(stdout=chain_outputs[argv[-1]])

    monkeypatch.setattr(dataplane_status.subprocess, "run", chain_runner)
    chain_projection = dataplane_status.inspect_transparent_path_counters()
    assert table_projection == chain_projection
    assert len(chain_calls) == 6  # failed table request plus the five-chain fallback
    assert table_projection["vpn_mark_tcp_full"] == {"packets": 3, "bytes": 300}
    assert table_projection["vpn_mark_udp_selective"] == {"packets": 0, "bytes": 0}


def test_transparent_counters_fallback_only_for_missing_chain_and_preserve_zero(
    monkeypatch,
) -> None:
    missing = "output_nat"
    table_json, chain_outputs = _counter_output_fixture(omit_chain=missing)
    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        if "table" in argv:
            return SimpleNamespace(stdout=table_json)
        if argv[-1] == missing:
            raise subprocess.CalledProcessError(1, argv, stderr="chain absent")
        raise AssertionError(f"unexpected fallback for {argv[-1]}")

    monkeypatch.setattr(dataplane_status.subprocess, "run", runner)
    result = dataplane_status.inspect_transparent_path_counters()

    assert len(calls) == 2
    assert calls[1][-1] == missing
    assert result["redirect_handoff_tcp_output"] == {"packets": 0, "bytes": 0}
    assert result["full_vpn_redirect_handoff_tcp_output"] == {"packets": 0, "bytes": 0}
    assert result["vpn_mark_tcp_selective"]["packets"] > 0


def test_transparent_counters_malformed_table_falls_back_to_chain_reads(monkeypatch) -> None:
    _table_json, chain_outputs = _counter_output_fixture()
    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        if "table" in argv:
            return SimpleNamespace(stdout="{malformed")
        return SimpleNamespace(stdout=chain_outputs[argv[-1]])

    monkeypatch.setattr(dataplane_status.subprocess, "run", runner)
    result = dataplane_status.inspect_transparent_path_counters()

    assert len(calls) == 6
    assert calls[0][0:2] == ["nft", "-t"]
    assert all(call[0:2] == ["nft", "-a"] for call in calls[1:])
    assert result["tproxy_handoff_tcp"]["packets"] > 0


def test_transparent_counters_malformed_matching_counter_falls_back_for_its_chain(
    monkeypatch,
) -> None:
    table_json, chain_outputs = _counter_output_fixture()
    for field, invalid_value in (
        ("packets", "invalid"),
        ("packets", -1),
        ("bytes", "invalid"),
        ("bytes", -1),
    ):
        payload = json.loads(table_json)
        for entry in payload["nftables"]:
            rule = entry.get("rule") if isinstance(entry, dict) else None
            if (
                isinstance(rule, dict)
                and rule.get("chain") == "fwrouter_vpn"
                and isinstance(rule.get("comment"), str)
                and rule["comment"].startswith("fwrouter vpn mark tcp:")
            ):
                rule["expr"][0]["counter"][field] = invalid_value
                break
        malformed_json = json.dumps(payload)
        calls: list[list[str]] = []

        def runner(argv, **_kwargs):
            calls.append(argv)
            if "table" in argv:
                return SimpleNamespace(stdout=malformed_json)
            if argv[-1] == "fwrouter_vpn":
                return SimpleNamespace(stdout=chain_outputs[argv[-1]])
            raise AssertionError(f"unexpected fallback for {argv[-1]}")

        monkeypatch.setattr(dataplane_status.subprocess, "run", runner)
        result = dataplane_status.inspect_transparent_path_counters()

        assert len(calls) == 2
        assert calls[1][-1] == "fwrouter_vpn"
        assert result["vpn_mark_tcp_selective"]["packets"] == 1
        assert result["vpn_mark_udp_selective"]["packets"] == 0
        assert result["vpn_mark_tcp_full"]["packets"] > 0

@pytest.mark.parametrize("invalid", ['{"rules":[],"rules":[]}', '[]', '{"rules":[NaN]}', '{'])
def test_split_invalid_current_policy_does_not_authorize_last_good(monkeypatch, tmp_path, invalid):
    _configure_env(monkeypatch, tmp_path)
    paths = get_settings().paths
    current = paths.generated_dir / "rules" / "effective-rules.json"
    backup = paths.state_dir / "last-good" / "rules" / "effective-rules.json"
    for path in (current, backup):
        path.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text('{"rules":[]}')
    current.write_text(invalid)
    assert read_effective_rules_artifact(fresh=True) is None


def test_split_required_chains_are_shared_by_status_startup_and_hot_swap(monkeypatch):
    from fwrouter_api.services import apply_hot_swap, bootstrap

    monkeypatch.setattr(apply_hot_swap, "_extract_classify_rules", lambda _: ["return"])
    good = {"table_exists": True, "required_chains": dict.fromkeys(REQUIRED_CHAINS, True)}
    for payload in [
        good, {**good, "table_exists": 1}, {**good, "required_chains": {}}, {**good, "ok": False},
        {**good, "required_chains": {"fwrouter_classify": True}},
        {**good, "required_chains": {**good["required_chains"], "input": "false"}},
        {**good, "artifact_consistency": {}}, {**good, "owned_table": "foreign"},
    ]:
        valid = payload is good
        assert dataplane_status._live_owned_table_ready(payload) is valid
        assert bootstrap._live_dataplane_missing(payload) is not valid
        arguments = dict(manifest={"routing_global_state": {"desired_mode": "direct"}},
                         check_details=payload, preflight={"can_enforce_global_direct": True}, candidate_path="unused")
        assert (apply_hot_swap._global_mode_hot_swap_context(
            input_data={"intent": "set_global_mode"}, **arguments,
        ) is not None) is valid
        assert (apply_hot_swap._subject_mode_hot_swap_context(
            fast_subject_apply={"target_mode": "direct"}, **arguments,
        ) is not None) is valid


def test_split_enforcement_cannot_infer_selective_from_missing_default_or_failed_read():
    from fwrouter_api.services.dataplane_global import build_applied_runtime_enforcement

    for probe in (None, {}, {"ok": True, "mode": "selective"},
                  {"ok": "true", "mode": "selective", "selective_default": "direct"},
                  {"ok": True, "mode": "selective", "selective_default": "direct", "table_exists": False}):
        state = build_applied_runtime_enforcement(
            routing={"desired_mode": "selective", "applied_mode": "selective", "selective_default": "direct"},
            preflight={"can_enforce_global_direct": True, "can_enforce_global_selective": True,
                       "can_enforce_global_vpn": False, "profile": "fixture"}, live_mode_probe=probe,
        )
        assert state["traffic_enforcement_guaranteed"] is False
        assert state["active_mode_matches_intent"] is False

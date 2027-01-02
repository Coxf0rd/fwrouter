from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fwrouter_api.core.config import get_settings
from fwrouter_api.services import dnsmasq as dnsmasq_service
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache


@pytest.mark.parametrize(
    ("vpn_addresses", "materialized", "expected_ok", "restart_recommended"),
    [([], True, False, False), (["203.0.113.10"], True, True, False),
     (["203.0.113.10"], False, False, True)],
)
def test_nftset_probe_distinguishes_resolution_from_materialization_failure(
    monkeypatch, vpn_addresses, materialized, expected_ok, restart_recommended,
) -> None:
    monkeypatch.setattr(
        dnsmasq_service, "read_effective_rules_artifact",
        lambda **_kwargs: {"rules": [{"action": "VPN", "kind": "domain", "value": "example.test"}]},
    )
    monkeypatch.setattr(dnsmasq_service, "_resolve_ipv4_via_local_dnsmasq", lambda _domain: vpn_addresses)
    monkeypatch.setattr(dnsmasq_service, "_nft_set_contains_ipv4", lambda *_args: materialized)

    result = dnsmasq_service._probe_dnsmasq_nftset_materialization()

    assert result["ok"] is expected_ok
    assert result["restart_recommended"] is restart_recommended
    if not vpn_addresses:
        assert result["probes"][0]["error_code"] == "dnsmasq_probe_resolve_failed"
        assert result["missing"]
    elif not materialized:
        assert result["probes"][0]["error_code"] == "dnsmasq_probe_materialization_missing"


def test_reconcile_resolution_failure_remains_failed_without_dnsmasq_restart(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", tmp_path / "local.conf")
    monkeypatch.setattr(
        dnsmasq_service, "read_effective_rules_artifact",
        lambda **_kwargs: {"rules": [{"action": "VPN", "kind": "domain_suffix", "value": "example.test"}]},
    )
    monkeypatch.setattr(dnsmasq_service, "_resolve_ipv4_via_local_dnsmasq", lambda _domain: [])
    monkeypatch.setattr(dnsmasq_service, "_write_text_if_changed", lambda *_args: False)
    monkeypatch.setattr(dnsmasq_service, "_discover_router_dns_bindings", lambda: [])
    monkeypatch.setattr(dnsmasq_service, "ensure_dns_capture_rules", lambda: {"ok": True})
    monkeypatch.setattr(
        dnsmasq_service, "inspect_dnsmasq_selective_status",
        lambda: {"ok": False, "nftset_probe_status": dnsmasq_service._probe_dnsmasq_nftset_materialization()},
    )
    actions = []

    def fake_run(argv, **_kwargs):
        actions.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dnsmasq_service.subprocess, "run", fake_run)
    monkeypatch.setattr(
        dnsmasq_service, "_wait_for_dnsmasq_selective_status_after_restart",
        lambda: {"ok": False},
    )

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is False
    assert result["error_code"] == "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"
    assert result["restart_required"] is False
    assert result["restart_reason"] is None
    assert result["selective_status"]["nftset_probe_status"]["probes"][0]["error_code"] == "dnsmasq_probe_resolve_failed"
    assert actions == []


def test_inspect_dnsmasq_selective_status_requires_dns_capture(monkeypatch, tmp_path: Path) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    rules_path.write_text("# managed\n", encoding="utf-8")
    dhcp_path.write_text("dhcp-option-force=option:dns-server,192.168.0.1\n", encoding="utf-8")
    ipv6_lan_path.write_text("filter-AAAA\n", encoding="utf-8")
    local_hosts_path.write_text("address=/fwrouter.lan/192.168.0.1\n", encoding="utf-8")

    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dns_capture_status",
        lambda: {
            "ok": False,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "rules_present": [{"ifname": "enp2s0", "address": "192.168.0.1", "udp": False, "tcp": False}],
            "missing": ["dns_capture_udp_missing:enp2s0:192.168.0.1", "dns_capture_tcp_missing:enp2s0:192.168.0.1"],
        },
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_probe_dnsmasq_nftset_materialization",
        lambda: {"ok": True, "missing": [], "probes": [], "probe_count": 0, "restart_recommended": False, "status": "not_applicable"},
    )

    result = dnsmasq_service.inspect_dnsmasq_selective_status()

    assert result["ok"] is False
    assert result["forced_dns_configured"] is True
    assert result["router_dns_interfaces"] == ["enp2s0"]
    assert "dns_capture_udp_missing:enp2s0:192.168.0.1" in result["missing"]
    assert "dns_capture_tcp_missing:enp2s0:192.168.0.1" in result["missing"]


def test_reconcile_dnsmasq_rules_fails_when_dns_capture_enforcement_fails(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}]},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": False,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "errors": ["enp2s0:192.168.0.1:iptables failed"],
            "status": {"ok": False, "missing": ["dns_capture_udp_missing:enp2s0:192.168.0.1"]},
        },
    )

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is False
    assert result["error_code"] == "DNSMASQ_DNS_CAPTURE_FAILED"
    assert result["dns_capture"]["ok"] is False


def test_reconcile_dnsmasq_rules_reports_dns_capture_success(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    artifact = {"rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}]}
    artifact_reads: list[bool] = []

    def read_artifact(*, fresh: bool = False):
        artifact_reads.append(fresh)
        return artifact

    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        read_artifact,
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": True,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "inserted": [{"ifname": "enp2s0", "address": "192.168.0.1", "udp_changed": True, "tcp_changed": True}],
            "errors": [],
            "status": {"ok": True, "missing": []},
        },
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dnsmasq_selective_status",
        lambda: {
            "ok": True,
            "missing": [],
            "router_dns_ipv4": ["192.168.0.1"],
            "router_dns_interfaces": ["enp2s0"],
            "nftset_probe_status": {"ok": True, "missing": [], "restart_recommended": False},
        },
    )

    calls: list[list[str]] = []

    def fake_run(argv: list[str], check: bool, capture_output: bool, text: bool = False):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dnsmasq_service.subprocess, "run", fake_run)

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is True
    assert result["dns_capture"]["ok"] is True
    assert any(argv[:3] == ["systemctl", "restart", "dnsmasq"] for argv in calls)
    assert result["restart_reason"] == "config_changed"
    assert artifact_reads == [True]
    assert result["ipv6_lan_changed"] is True
    assert result["local_hosts_changed"] is True
    assert rules_path.read_text(encoding="utf-8").splitlines() == [
        "# Generated by FWRouter v2",
        "# Decision logic is in the core; dnsmasq populates nft sets and applies DNS upstream overrides.",
        "",
        f"nftset=/connectivitycheck.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/connectivitycheck.android.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/clients3.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/clients.l.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/www.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/www.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        "server=/example.com/1.1.1.1",
        f"nftset=/example.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_VPN_IPV4_SET}",
    ]
    assert ipv6_lan_path.read_text(encoding="utf-8").splitlines() == [
        "# Generated by FWRouter v2",
        "# LAN clients must stay IPv4-only; do not hand AAAA answers to local DNS clients.",
        "",
        "filter-AAAA",
    ]
    assert local_hosts_path.read_text(encoding="utf-8").splitlines() == [
        "# Generated by FWRouter v2",
        "# Local LAN ingress hostnames. HTTP Host routing is handled by reverse proxy.",
        "",
        "address=/fwrouter.lan/192.168.0.1",
    ]

    monkeypatch.setattr(dnsmasq_service, "_resolve_ipv4_via_local_dnsmasq", lambda _domain: ["198.51.100.20"])
    monkeypatch.setattr(dnsmasq_service, "_nft_set_contains_ipv4", lambda _set_name, _address: True)
    probe = dnsmasq_service._probe_dnsmasq_nftset_materialization()
    assert probe["ok"] is True
    assert artifact_reads == [True, True]


def test_reconcile_dnsmasq_rules_force_restarts_without_config_change(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}]},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": True,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "inserted": [],
            "errors": [],
            "status": {"ok": True, "missing": []},
        },
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dnsmasq_selective_status",
        lambda: {
            "ok": True,
            "missing": [],
            "router_dns_ipv4": ["192.168.0.1"],
            "router_dns_interfaces": ["enp2s0"],
            "nftset_probe_status": {"ok": True, "missing": [], "restart_recommended": False},
        },
    )

    calls: list[list[str]] = []

    def fake_run(argv: list[str], check: bool, capture_output: bool, text: bool = False):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dnsmasq_service.subprocess, "run", fake_run)

    first_result = dnsmasq_service.reconcile_dnsmasq_rules()
    calls.clear()

    result = dnsmasq_service.reconcile_dnsmasq_rules(force_restart_reason="nft_table_recreated")

    assert first_result["restart_reason"] == "config_changed"
    assert result["ok"] is True
    assert result["rules_changed"] is False
    assert result["dhcp_dns_changed"] is False
    assert result["ipv6_lan_changed"] is False
    assert result["local_hosts_changed"] is False
    assert result["restart_required"] is True
    assert result["restart_reason"] == "nft_table_recreated"
    assert [argv[:3] for argv in calls] == [["systemctl", "restart", "dnsmasq"]]


def test_reconcile_dnsmasq_rules_forces_android_connectivity_domains_direct(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": [{"action": "VPN", "kind": "domain", "value": "connectivitycheck.gstatic.com"}]},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": True,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "inserted": [],
            "errors": [],
            "status": {"ok": True, "missing": []},
        },
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dnsmasq_selective_status",
        lambda: {
            "ok": True,
            "missing": [],
            "router_dns_ipv4": ["192.168.0.1"],
            "router_dns_interfaces": ["enp2s0"],
            "nftset_probe_status": {"ok": True, "missing": [], "restart_recommended": False},
        },
    )
    monkeypatch.setattr(
        dnsmasq_service.subprocess,
        "run",
        lambda argv, check, capture_output, text=False: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is True
    assert rules_path.read_text(encoding="utf-8").splitlines() == [
        "# Generated by FWRouter v2",
        "# Decision logic is in the core; dnsmasq populates nft sets and applies DNS upstream overrides.",
        "",
        f"nftset=/connectivitycheck.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/connectivitycheck.android.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/clients3.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/clients.l.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/www.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
        f"nftset=/www.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
    ]


def test_mesh_dns_fragment_is_listener_only(mesh_ingress, monkeypatch, tmp_path: Path) -> None:
    fragment = tmp_path / "fwrouter-external-dns.conf"
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_EXTERNAL_DNS_CONF_PATH", fragment)
    text = dnsmasq_service._build_external_dnsmasq_text(["mesh0", "mesh0"])
    fragment.write_text(text, encoding="utf-8")

    assert text.splitlines()[-2:] == ["interface=mesh0", "no-dhcp-interface=mesh0"]
    assert "dhcp-option-force" not in text
    assert "100.64.0.0/10" not in text


def test_reconcile_dnsmasq_rules_restarts_when_nftset_probe_is_unhealthy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    rules_path.write_text(
        "\n".join(
            [
                "# Generated by FWRouter v2",
                "# Decision logic is in the core; dnsmasq populates nft sets and applies DNS upstream overrides.",
                "",
                f"nftset=/connectivitycheck.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                f"nftset=/connectivitycheck.android.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                f"nftset=/clients3.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                f"nftset=/clients.l.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                f"nftset=/www.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                f"nftset=/www.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
                "server=/example.com/1.1.1.1",
                f"nftset=/example.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_VPN_IPV4_SET}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    dhcp_path.write_text(
        "\n".join(
            [
                "# Generated by FWRouter v2",
                "# Force LAN clients to use router DNS so domain-aware selective nft sets materialize.",
                "",
                "dhcp-option-force=option:dns-server,192.168.0.1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    ipv6_lan_path.write_text(
        "\n".join(
            [
                "# Generated by FWRouter v2",
                "# LAN clients must stay IPv4-only; do not hand AAAA answers to local DNS clients.",
                "",
                "filter-AAAA",
                "",
            ]
        ),
        encoding="utf-8",
    )
    local_hosts_path.write_text(
        "\n".join(
            [
                "# Generated by FWRouter v2",
                "# Local LAN ingress hostnames. HTTP Host routing is handled by reverse proxy.",
                "",
                "address=/fwrouter.lan/192.168.0.1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}]},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": True,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "inserted": [],
            "errors": [],
            "status": {"ok": True, "missing": []},
        },
    )

    selective_statuses = iter(
        [
            {
                "ok": False,
                "missing": ["dnsmasq_nftset_probe_materialization_missing:vpn:example.com:203.0.113.10"],
                "router_dns_ipv4": ["192.168.0.1"],
                "router_dns_interfaces": ["enp2s0"],
                "nftset_probe_status": {
                    "ok": False,
                    "missing": ["dnsmasq_nftset_probe_materialization_missing:vpn:example.com:203.0.113.10"],
                    "restart_recommended": True,
                },
            },
            {
                "ok": True,
                "missing": [],
                "router_dns_ipv4": ["192.168.0.1"],
                "router_dns_interfaces": ["enp2s0"],
                "nftset_probe_status": {
                    "ok": True,
                    "missing": [],
                    "restart_recommended": False,
                },
            },
        ]
    )
    monkeypatch.setattr(dnsmasq_service, "inspect_dnsmasq_selective_status", lambda: next(selective_statuses))

    calls: list[list[str]] = []

    def fake_run(argv: list[str], check: bool, capture_output: bool, text: bool = False):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dnsmasq_service.subprocess, "run", fake_run)

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is True
    assert result["restart_required"] is True
    assert result["restart_reason"] == "nftset_probe_unhealthy"
    assert any(argv[:3] == ["systemctl", "restart", "dnsmasq"] for argv in calls)


def test_reconcile_dnsmasq_rules_waits_for_nftset_probe_after_restart(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    rules_path = tmp_path / "fwrouter-rules.conf"
    dhcp_path = tmp_path / "fwrouter-dhcp-dns.conf"
    ipv6_lan_path = tmp_path / "fwrouter-ipv6-lan.conf"
    local_hosts_path = tmp_path / "fwrouter-local-hosts.conf"
    rules_text = "\n".join(
        [
            "# Generated by FWRouter v2",
            "# Decision logic is in the core; dnsmasq populates nft sets and applies DNS upstream overrides.",
            "",
            f"nftset=/connectivitycheck.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            f"nftset=/connectivitycheck.android.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            f"nftset=/clients3.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            f"nftset=/clients.l.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            f"nftset=/www.google.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            f"nftset=/www.gstatic.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_DIRECT_IPV4_SET}",
            "server=/example.com/1.1.1.1",
            f"nftset=/example.com/4#{dnsmasq_service.DNSMASQ_NFTSET_TABLE}#{dnsmasq_service.DNSMASQ_VPN_IPV4_SET}",
            "",
        ]
    )
    rules_path.write_text(rules_text, encoding="utf-8")
    dhcp_path.write_text(
        "# Generated by FWRouter v2\n\n"
        "dhcp-option-force=option:dns-server,192.168.0.1\n",
        encoding="utf-8",
    )
    ipv6_lan_path.write_text("# Generated by FWRouter v2\n\nfilter-AAAA\n", encoding="utf-8")
    local_hosts_path.write_text(
        "# Generated by FWRouter v2\n\n"
        "address=/fwrouter.lan/192.168.0.1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RULES_CONF_PATH", rules_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_DHCP_DNS_CONF_PATH", dhcp_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_IPV6_LAN_CONF_PATH", ipv6_lan_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", local_hosts_path)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_RESTART_VERIFY_DELAY_SECONDS", 0)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": [{"action": "VPN", "kind": "domain", "value": "example.com"}]},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "_discover_router_dns_bindings",
        lambda: [{"ifname": "enp2s0", "address": "192.168.0.1"}],
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "ensure_dns_capture_rules",
        lambda: {
            "ok": True,
            "interfaces": ["enp2s0"],
            "bindings": [{"ifname": "enp2s0", "address": "192.168.0.1"}],
            "inserted": [],
            "errors": [],
            "status": {"ok": True, "missing": []},
        },
    )

    unhealthy = {
        "ok": False,
        "missing": ["dnsmasq_nftset_probe_materialization_missing:vpn:example.com:203.0.113.10"],
        "router_dns_ipv4": ["192.168.0.1"],
        "router_dns_interfaces": ["enp2s0"],
        "nftset_probe_status": {
            "ok": False,
            "missing": ["dnsmasq_nftset_probe_materialization_missing:vpn:example.com:203.0.113.10"],
            "restart_recommended": True,
        },
    }
    healthy = {
        "ok": True,
        "missing": [],
        "router_dns_ipv4": ["192.168.0.1"],
        "router_dns_interfaces": ["enp2s0"],
        "nftset_probe_status": {"ok": True, "missing": [], "restart_recommended": False},
    }
    selective_statuses = iter([unhealthy, unhealthy, healthy])
    monkeypatch.setattr(dnsmasq_service, "inspect_dnsmasq_selective_status", lambda: next(selective_statuses))
    monkeypatch.setattr(
        dnsmasq_service.subprocess,
        "run",
        lambda argv, check, capture_output, text=False: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    assert result["ok"] is True
    assert result["restart_reason"] == "config_changed"
    assert result["selective_status"]["ok"] is True


def test_reconcile_uses_real_discovery_for_lan_dhcp_hosts_and_capture_candidates(
    mesh_ingress,
    monkeypatch,
    tmp_path: Path,
) -> None:
    clear_live_probe_cache()
    monkeypatch.setenv(
        "FWROUTER_LAN_INTERFACE_ALLOWLIST",
        json.dumps(["bridge0", "lan0", "rescue0", "tun-custom", "vlan100"]),
    )
    monkeypatch.setenv("FWROUTER_LOCAL_LAN_HOSTS", json.dumps({"fwrouter.lan": "UI", "service.test": "Example"}))
    get_settings.cache_clear()

    paths = {
        "DNSMASQ_RULES_CONF_PATH": tmp_path / "fwrouter-rules.conf",
        "DNSMASQ_DHCP_DNS_CONF_PATH": tmp_path / "fwrouter-dhcp-dns.conf",
        "DNSMASQ_IPV6_LAN_CONF_PATH": tmp_path / "fwrouter-ipv6-lan.conf",
        "DNSMASQ_LOCAL_HOSTS_CONF_PATH": tmp_path / "fwrouter-local-hosts.conf",
        "DNSMASQ_EXTERNAL_DNS_CONF_PATH": tmp_path / "fwrouter-external-dns.conf",
    }
    for name, path in paths.items():
        monkeypatch.setattr(dnsmasq_service, name, path)

    discovered_links = [
        {"ifname": "rescue0", "addr_info": [{"family": "inet", "local": "10.254.254.1"}]},
        {"ifname": "lan0", "addr_info": [
            {"family": "inet", "local": "192.168.1.2"},
            {"family": "inet", "local": "192.168.1.1"},
        ]},
        {"ifname": "bridge0", "addr_info": [{"family": "inet", "local": "192.168.0.1"}]},
        {"ifname": "vlan100", "addr_info": [{"family": "inet", "local": "192.168.2.1"}]},
        {"ifname": "tun-custom", "addr_info": [{"family": "inet", "local": "192.168.3.1"}]},
        {"ifname": "mesh0", "addr_info": [{"family": "inet", "local": "100.64.0.1"}]},
        {"ifname": "br-custom", "addr_info": [{"family": "inet", "local": "192.168.4.1"}]},
    ]
    command_log: list[list[str]] = []

    def fake_run(argv: list[str], check: bool, capture_output: bool, text: bool = False):
        command_log.append(argv)
        if argv == ["ip", "-json", "address", "show"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(discovered_links), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dnsmasq_service.subprocess, "run", fake_run)
    monkeypatch.setattr(
        dnsmasq_service,
        "read_effective_rules_artifact",
        lambda *, fresh=False: {"rules": []},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "inspect_dnsmasq_selective_status",
        lambda: {
            "ok": True,
            "missing": [],
            "router_dns_ipv4": [
                "192.168.0.1",
                "192.168.1.1",
                "192.168.1.2",
                "192.168.2.1",
                "192.168.3.1",
            ],
            "router_dns_interfaces": ["bridge0", "lan0", "tun-custom", "vlan100"],
            "nftset_probe_status": {"ok": True, "missing": [], "restart_recommended": False},
        },
    )

    result = dnsmasq_service.reconcile_dnsmasq_rules()

    expected_bindings = [
        {"ifname": "bridge0", "address": "192.168.0.1"},
        {"ifname": "lan0", "address": "192.168.1.1"},
        {"ifname": "lan0", "address": "192.168.1.2"},
        {"ifname": "tun-custom", "address": "192.168.3.1"},
        {"ifname": "vlan100", "address": "192.168.2.1"},
    ]
    expected_addresses = sorted({binding["address"] for binding in expected_bindings})
    assert result["ok"] is True
    assert result["router_dns_ipv4"] == expected_addresses
    assert result["dns_capture"]["bindings"] == expected_bindings
    assert result["dns_capture"]["interfaces"] == ["bridge0", "lan0", "tun-custom", "vlan100"]
    assert result["external_dns_interfaces"] == ["mesh0"]
    assert paths["DNSMASQ_EXTERNAL_DNS_CONF_PATH"].read_text(encoding="utf-8").splitlines()[-2:] == [
        "interface=mesh0",
        "no-dhcp-interface=mesh0",
    ]
    assert "100.64.0.1" not in paths["DNSMASQ_DHCP_DNS_CONF_PATH"].read_text(encoding="utf-8")
    assert paths["DNSMASQ_DHCP_DNS_CONF_PATH"].read_text(encoding="utf-8").splitlines()[-1] == (
        "dhcp-option-force=option:dns-server," + ",".join(expected_addresses)
    )
    assert paths["DNSMASQ_LOCAL_HOSTS_CONF_PATH"].read_text(encoding="utf-8").splitlines()[-2:] == [
        "address=/fwrouter.lan/192.168.0.1",
        "address=/service.test/192.168.0.1",
    ]
    capture_commands = [argv for argv in command_log if argv and argv[0] == "iptables"]
    assert capture_commands
    assert {argv[argv.index("-i") + 1] for argv in capture_commands} == {
        "bridge0",
        "lan0",
        "tun-custom",
        "vlan100",
    }

    # With only the reserved interface allowlisted, discovery returns no LAN
    # DNS address and reconciliation must omit forced client DNS and host VIPs.
    monkeypatch.setenv("FWROUTER_LAN_INTERFACE_ALLOWLIST", json.dumps(["rescue0"]))
    get_settings.cache_clear()
    discovered_links[:] = [
        {"ifname": "rescue0", "addr_info": [{"family": "inet", "local": "10.254.254.1"}]},
    ]
    clear_live_probe_cache()
    rescue_only = dnsmasq_service.reconcile_dnsmasq_rules()

    assert rescue_only["ok"] is False
    assert rescue_only["error_code"] == "DNSMASQ_DNS_CAPTURE_FAILED"
    assert rescue_only["router_dns_ipv4"] == []
    assert "dhcp-option-force=option:dns-server" not in paths["DNSMASQ_DHCP_DNS_CONF_PATH"].read_text(
        encoding="utf-8"
    )
    assert "address=/" not in paths["DNSMASQ_LOCAL_HOSTS_CONF_PATH"].read_text(encoding="utf-8")


def test_local_alias_migration_protects_prior_dns_until_explicit_selection(monkeypatch, tmp_path):
    from fwrouter_api.core.config import Settings
    from fwrouter_api.services import network_contract

    previous = tmp_path / "fwrouter-local-hosts.conf"
    prior = "# Generated by FWRouter v2\naddress=/fwrouter.lan/192.0.2.1\naddress=/site.test/192.0.2.1\n"
    previous.write_text(prior)
    monkeypatch.setattr(dnsmasq_service, "DNSMASQ_LOCAL_HOSTS_CONF_PATH", previous)
    monkeypatch.setattr(dnsmasq_service, "read_effective_rules_artifact", lambda **kw: {"rules": []})
    monkeypatch.setattr(dnsmasq_service, "_discover_router_dns_bindings", lambda: [])
    monkeypatch.setattr(dnsmasq_service, "_write_text_if_changed", lambda *_: pytest.fail("early write"))
    monkeypatch.setattr(dnsmasq_service, "ensure_dns_capture_rules", lambda: pytest.fail("early capture"))
    monkeypatch.delenv("FWROUTER_LOCAL_LAN_HOSTS", raising=False)
    settings = Settings(_env_file=None)
    monkeypatch.setattr(network_contract, "get_settings", lambda: settings)
    result = dnsmasq_service.reconcile_dnsmasq_rules()
    assert result["error_code"] == "DNSMASQ_LOCAL_HOSTS_MIGRATION_REQUIRED"
    assert previous.read_text() == prior

    env = tmp_path / ".env.sample"
    env.write_text("""FWROUTER_LOCAL_LAN_HOSTS='{"fwrouter.lan":"UI","Site.TEST.":"Local"}'\n""")
    settings = Settings(_env_file=env)
    hosts = network_contract.local_lan_hosts()
    assert not dnsmasq_service._local_hosts_need_migration(hosts)
    rendered = dnsmasq_service._build_local_hosts_dnsmasq_text(["192.0.2.2"])
    assert "address=/site.test/192.0.2.2" in rendered
    assert "address=/fwrouter.lan/192.0.2.2" in rendered
    assert "192.0.2.1" not in rendered

    for bad in ({"bad/name": "x"}, {"site.test": "A", "SITE.TEST.": "B"}, {}):
        settings = Settings(_env_file=None, local_lan_hosts=bad)
        result = dnsmasq_service.reconcile_dnsmasq_rules()
        assert result["error_code"] == "DNSMASQ_LOCAL_HOSTS_INVALID"
        assert previous.read_text() == prior

from fwrouter_api.services import dataplane_live
from fwrouter_api.services.dataplane_live import (
    _classify_live_global_mode,
    live_mode_matches_intent,
)


def test_live_global_mode_classifies_normal_and_degraded_selective_defaults() -> None:
    normal_direct = '''
        chain fwrouter_classify {
            goto fwrouter_direct comment "global direct v1"
        }
    '''
    normal_vpn = '''
        chain fwrouter_classify {
            goto fwrouter_vpn_full comment "selective default vpn"
        }
    '''
    degraded_direct = '''
        chain fwrouter_classify {
            goto fwrouter_direct comment "selective degraded default direct"
        }
    '''

    assert _classify_live_global_mode(normal_vpn) == ("selective", "vpn")
    assert _classify_live_global_mode(degraded_direct) == ("selective", "direct")
    assert live_mode_matches_intent(
        expected_mode="selective", expected_selective_default="direct",
        probe={"ok": True, "mode": "selective", "selective_default": "direct"})
    assert not live_mode_matches_intent(
        expected_mode="selective", expected_selective_default="vpn",
        probe={"ok": True, "mode": "selective", "selective_default": "direct"})
    assert _classify_live_global_mode(normal_direct) == ("direct", None)
    assert live_mode_matches_intent(
        expected_mode="direct", probe={"ok": True, "mode": "direct"})
    assert _classify_live_global_mode(normal_vpn) == ("selective", "vpn")
    normal_vpn_mode = _classify_live_global_mode('''
        chain fwrouter_classify {
            goto fwrouter_vpn_full comment "global vpn v1"
        }
    ''')
    assert normal_vpn_mode == ("vpn", None)
    assert live_mode_matches_intent(
        expected_mode="vpn", probe={"ok": True, "mode": normal_vpn_mode[0]})
    normal_core_bypass = _classify_live_global_mode('''
        chain fwrouter_classify {
            goto fwrouter_core_bypass comment "fwrouter core bypass"
        }
    ''')
    assert normal_core_bypass == ("core_bypass", None)
    assert live_mode_matches_intent(
        expected_mode="core_bypass", probe={"ok": True, "mode": normal_core_bypass[0]})


def test_live_global_mode_keeps_conflicting_selective_defaults_ambiguous() -> None:
    conflicting = '''
        chain fwrouter_classify {
            goto fwrouter_vpn_full comment "selective default vpn"
            goto fwrouter_direct comment "selective degraded default direct"
        }
    '''

    probe_mode, selective_default = _classify_live_global_mode(conflicting)
    assert (probe_mode, selective_default) == ("unknown", None)
    assert not live_mode_matches_intent(
        expected_mode="selective",
        expected_selective_default="vpn",
        probe={"ok": True, "mode": probe_mode, "selective_default": selective_default},
    )
    assert not live_mode_matches_intent(
        expected_mode="selective",
        expected_selective_default="direct",
        probe={"ok": True, "mode": probe_mode, "selective_default": selective_default},
    )


def test_live_global_mode_does_not_infer_default_from_selective_marker_alone() -> None:
    marker_without_default = '''
        chain fwrouter_classify {
            goto fwrouter_direct comment "selective default unexpected"
        }
    '''

    probe_mode, selective_default = _classify_live_global_mode(marker_without_default)
    probe = {"ok": True, "mode": probe_mode, "selective_default": selective_default}
    assert (probe_mode, selective_default) == ("unknown", None)
    assert not live_mode_matches_intent(
        expected_mode="selective", expected_selective_default="vpn", probe=probe)
    assert not live_mode_matches_intent(
        expected_mode="selective", expected_selective_default="direct", probe=probe)


def test_applied_nft_markers_detect_stale_reserved_lan_ingress_rules(
    monkeypatch,
    tmp_path,
) -> None:
    applied = tmp_path / "applied.nft"
    applied.write_text(
        'table inet fwrouter_v2 { chain prerouting { '
        'comment "fwrouter tproxy handoff udp:5203"; } }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        dataplane_live,
        "_read_live_table",
        lambda: {
            "ok": True,
            "raw_table": '''table inet fwrouter_v2 {
                chain prerouting {
                    comment "fwrouter tproxy handoff udp:5203"
                    comment "block IPv6 from LAN ingress rescue0"
                    comment "allow LAN DNS capture before VPN classify rescue0"
                }
            }''',
        },
    )

    result = dataplane_live.applied_nft_markers_match_live(applied)

    assert result["ok"] is False
    assert result["reason"] == "live_table_has_stale_lan_role_markers"
    assert result["missing_markers_count"] == 0
    assert result["stale_lan_role_markers"] == [
        "allow LAN DNS capture before VPN classify rescue0",
        "block IPv6 from LAN ingress rescue0",
    ]


def test_applied_nft_markers_ignore_current_lan_and_unrelated_rescue_comments(
    monkeypatch,
    tmp_path,
) -> None:
    applied = tmp_path / "applied.nft"
    applied.write_text(
        'table inet fwrouter_v2 { chain prerouting { '
        'comment "fwrouter tproxy handoff udp:5203"; } }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        dataplane_live,
        "_read_live_table",
        lambda: {
            "ok": True,
            "raw_table": '''table inet fwrouter_v2 {
                chain prerouting {
                    comment "fwrouter tproxy handoff udp:5203"
                    comment "block IPv6 from LAN ingress enp2s0"
                    comment "allow LAN DNS capture before VPN classify enp2s0"
                    comment "rescue service marker"
                }
            }''',
        },
    )

    result = dataplane_live.applied_nft_markers_match_live(applied)

    assert result["ok"] is True
    assert result["stale_lan_role_markers_count"] == 0
    assert result["stale_lan_role_markers"] == []


def test_split_conflicting_live_modes_do_not_authorize_recovery():
    direct = 'goto fwrouter_direct comment "global direct v1"'
    vpn = 'goto fwrouter_vpn_full comment "global vpn v1"'
    selective = 'goto fwrouter_direct comment "selective default direct"'
    for pair in ((direct, vpn), (direct, selective), (vpn, selective)):
        assert _classify_live_global_mode("\n".join(pair)) == ("unknown", None)


def test_split_nft_timeout_is_unknown_not_table_absence(monkeypatch):
    def timeout(argv, **kwargs):
        assert 0 < kwargs["timeout"] <= 4
        raise dataplane_live.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(dataplane_live.subprocess, "run", timeout)
    for read in (dataplane_live._probe_live_global_mode_uncached, dataplane_live._read_live_table):
        probe = read()
        assert probe["ok"] is False
        assert probe["table_exists"] is None
        assert probe["error_code"] == "NFT_READ_UNAVAILABLE"


def test_split_marker_and_probe_evidence_cannot_be_inferred_from_prefixes(monkeypatch, tmp_path):
    path = tmp_path / "applied.nft"
    path.write_text('goto fwrouter_direct comment "scoped direct override: lan:abc"')
    monkeypatch.setattr(dataplane_live, "_read_live_table", lambda: {
        "ok": True, "raw_table": 'goto fwrouter_direct comment "scoped direct override: lan:abcdef"',
    })
    assert not dataplane_live.applied_nft_markers_match_live(path)["ok"]
    for probe in ({"ok": True}, {"ok": 1, "selective_default": "direct"},
                  {"ok": True, "selective_default": "direct", "table_exists": False}):
        assert not live_mode_matches_intent(
            expected_mode="selective", expected_selective_default="direct", probe={**probe, "mode": "selective"},
        )


def test_split_global_verdict_must_match_comment_and_degraded_policy():
    classify = _classify_live_global_mode
    assert classify('goto fwrouter_direct comment "selective default vpn"') == ("unknown", None)
    assert classify('drop comment "selective default vpn"') == ("unknown", None)
    assert classify('counter packets 0 bytes 0 return comment "fwrouter core bypass classify"') == ("core_bypass", None)
    blocked = 'counter comment "selective degraded default vpn blocked"\ndrop comment "selective default vpn"'
    assert classify(blocked) == ("selective", "vpn")
    assert classify(blocked.replace("drop", "goto fwrouter_vpn_full")) == ("unknown", None)


def _selective_scoped_rules(subject_id: str, family: str, default: str, degraded: bool = False) -> str:
    if family == "ipv4":
        branches = [
            ("direct IPv4", "goto fwrouter_direct"),
            ("dns direct IPv4", "goto fwrouter_direct"),
            ("degraded block VPN IPv4" if degraded else "vpn IPv4", "drop" if degraded else "goto fwrouter_vpn"),
            ("degraded block DNS VPN IPv4" if degraded else "dns vpn IPv4", "drop" if degraded else "goto fwrouter_vpn"),
        ]
    else:
        branches = [
            ("direct IPv6", "goto fwrouter_direct"),
            ("degraded block VPN IPv6" if degraded else "vpn IPv6", "drop" if degraded else "goto fwrouter_vpn"),
        ]
    lines = [f'{action} comment "scoped selective {label}: {subject_id}"' for label, action in branches]
    if default == "vpn" and degraded:
        lines.append(f'drop comment "scoped selective degraded default vpn blocked: {subject_id}"')
    else:
        label = f"scoped selective {'degraded ' if degraded and default == 'direct' else ''}default {default}"
        target = "fwrouter_vpn" if default == "vpn" else "fwrouter_direct"
        lines.append(f'goto {target} comment "{label}: {subject_id}"')
    return "\n".join(lines)


def test_split_scoped_selective_identity_requires_complete_same_family_and_mode_set():
    identity = ("lan:x", "selective")
    for family, default, degraded in (
        ("ipv4", "direct", False),
        ("ipv4", "direct", True),
        ("ipv4", "vpn", False),
        ("ipv4", "vpn", True),
        ("ipv6", "direct", False),
        ("ipv6", "vpn", True),
    ):
        chain = _selective_scoped_rules("lan:x", family, default, degraded)
        assert dataplane_live.scoped_rule_identities(chain) == {identity}
    direct_chain = _selective_scoped_rules("lan:x", "ipv4", "direct")
    assert dataplane_live.scoped_rule_identities(direct_chain, selective_default="vpn") == set()

    complete = _selective_scoped_rules("lan:x", "ipv4", "vpn", True).splitlines()
    missing_branch = "\n".join(complete[:-2] + complete[-1:])
    mixed_family = "\n".join(complete[:-2] + [
        line.replace("IPv4", "IPv6") for line in complete[-2:-1]
    ] + complete[-1:])
    mixed_subject = "\n".join(complete[:-2] + [complete[-2].replace("lan:x", "lan:y")] + complete[-1:])
    wrong_action = "\n".join(complete[:-2] + [complete[-2].replace("drop", "goto fwrouter_vpn")] + complete[-1:])
    mixed_mode = "\n".join(complete[:-3] + [
        'goto fwrouter_vpn_full comment "scoped vpn override: lan:x"'
    ] + complete[-2:])
    default_only = complete[-1]
    terminal_first = "\n".join([complete[-1]] + complete[:-1])
    for chain in (missing_branch, mixed_family, mixed_subject, wrong_action, mixed_mode, default_only, terminal_first):
        assert identity not in dataplane_live.scoped_rule_identities(chain)


def test_split_scoped_rule_verdict_mismatch_and_conflicting_duplicates_are_not_evidence(monkeypatch, tmp_path):
    rule = 'goto fwrouter_direct comment "scoped direct override: lan:x"'
    wrong = rule.replace("fwrouter_direct", "fwrouter_vpn_full")
    path = tmp_path / "applied.nft"
    path.write_text(rule)
    for chain in (wrong, rule + "\n" + wrong, 'comment "scoped direct override: lan:x"'):
        monkeypatch.setattr(dataplane_live, "_read_live_table", lambda: {"ok": True, "raw_table": chain})
        assert not dataplane_live.applied_nft_markers_match_live(path)["ok"]
        assert not dataplane_live.scoped_rule_identities(chain)
    assert not dataplane_live.scoped_rule_identities(rule + "\n" + wrong.replace("direct override", "vpn override"))


def test_split_global_default_must_be_unconditional_and_last():
    default = 'goto fwrouter_direct comment "global direct v1"'
    scoped = 'ip saddr 192.0.2.1 goto fwrouter_vpn_full comment "scoped vpn override: lan:x"'
    assert _classify_live_global_mode(scoped + "\n" + default) == ("direct", None)
    for chain in ("ip saddr 192.0.2.1 " + default, default + "\n" + scoped, default + "\n" + default):
        assert _classify_live_global_mode(chain) == ("unknown", None)


def test_split_selective_source_and_destination_sets_must_match_manifest():
    required = {"tailscale:x": "selective"}
    subjects = [{"subject_id": "tailscale:x", "scoped_runtime": {"matcher": {
        "family": "ipv6", "value": "2001:0db8::1", "nft_expr": "ip6 saddr",
    }}}]
    chain = (
        'ip6 saddr 2001:db8::1 ip6 daddr @direct_ipv6 goto fwrouter_direct comment "scoped selective direct IPv6: tailscale:x"\n'
        'ip6 saddr 2001:db8::1 ip6 daddr @vpn_ipv6 drop comment "scoped selective degraded block VPN IPv6: tailscale:x"\n'
        'ip6 saddr 2001:db8::1 drop comment "scoped selective degraded default vpn blocked: tailscale:x"'
    )
    assert dataplane_live.scoped_manifest_matches(chain, subjects, required, "vpn")
    for drift in (chain.replace("::1", "::2", 1), chain.replace("@vpn_ipv6", "@direct_ipv6"),
                  chain.replace("::1 drop", "::1 ip6 daddr @vpn_ipv6 drop"), chain + "\n" + chain):
        assert not dataplane_live.scoped_manifest_matches(drift, subjects, required, "vpn")

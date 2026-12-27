from __future__ import annotations

import re
import subprocess
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from fwrouter_api.services.artifacts import read_regular_artifact

from fwrouter_api.services.live_probe_cache import get_live_probe_cache
from fwrouter_api.services.network_contract import reserved_interface_role


_TERMINAL_ACTION = re.compile(r"(?:^|\s)(goto\s+\w+|drop|return|accept)\s+$")
_SCOPED_TERMINALS = {
    "scoped direct override": ("direct", "goto fwrouter_direct"),
    "scoped vpn override": ("vpn", "goto fwrouter_vpn_full"),
    "scoped selective default direct": ("selective", "goto fwrouter_direct"),
    "scoped selective degraded default direct": ("selective", "goto fwrouter_direct"),
    "scoped selective default vpn": ("selective", "goto fwrouter_vpn"),
    "scoped selective degraded default vpn blocked": ("selective", "drop"),
}
_GLOBAL_TERMINALS = {
    "global direct v1": ("direct", None, "goto fwrouter_direct"),
    "global vpn v1": ("vpn", None, "goto fwrouter_vpn_full"),
    "selective default direct": ("selective", "direct", "goto fwrouter_direct"),
    "selective degraded default direct": ("selective", "direct", "goto fwrouter_direct"),
    "selective default vpn": ("selective", "vpn", "goto fwrouter_vpn_full"),
    "fwrouter core bypass": ("core_bypass", None, "goto fwrouter_core_bypass"),
    "fwrouter core bypass classify": ("core_bypass", None, "return"),
}
_COMMENT_PATTERN = re.compile(r'comment "([^"]+)"')
_LAN_ROLE_MARKER_PATTERNS = (
    re.compile(r"^block IPv6 from LAN ingress (?P<interface>[^ ]+)$"),
    re.compile(r"^allow LAN DNS capture before VPN classify (?P<interface>[^ ]+)$"),
)


def _read_live_table() -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["nft", "list", "table", "inet", "fwrouter_v2"],
            check=True,
            capture_output=True,
            text=True, timeout=4,
        )
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "table_exists": False,
            "raw_table": "",
            "error_code": "NFT_NOT_AVAILABLE",
            "error_message": str(exc),
        }
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or exc.stdout or "").strip()
        return {
            "ok": False,
            "table_exists": "No such file or directory" not in stderr,
            "raw_table": exc.stdout or "",
            "error_code": "NFT_TABLE_READ_FAILED",
            "error_message": stderr or str(exc),
        }

    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return {
            "ok": False, "table_exists": None, "raw_table": "",
            "error_code": "NFT_READ_UNAVAILABLE", "error_message": "Live nftables read unavailable.",
        }

    return {
        "ok": True,
        "table_exists": True,
        "raw_table": completed.stdout,
        "error_code": None,
        "error_message": None,
    }


def _critical_comments_from_nft_text(nft_text: str) -> list[str]:
    comments = _COMMENT_PATTERN.findall(nft_text)
    return sorted(
        {
            comment
            for comment in comments
            if comment.startswith("scoped ")
            or "fwrouter vpn policy contract required v1" in comment
            or comment.startswith("fwrouter redirect handoff tcp:")
            or comment.startswith("fwrouter tproxy handoff udp:")
            or comment.startswith("fwrouter full-vpn redirect handoff tcp:")
            or comment.startswith("fwrouter full-vpn tproxy handoff udp:")
        }
    )


def _stale_lan_role_markers_from_nft_text(nft_text: str) -> list[str]:
    """Find owned LAN ingress markers that now belong to a reserved role."""

    stale: set[str] = set()
    for comment in _COMMENT_PATTERN.findall(nft_text):
        for pattern in _LAN_ROLE_MARKER_PATTERNS:
            match = pattern.fullmatch(comment)
            if match is None:
                continue
            interface = match.group("interface")
            if reserved_interface_role(interface) is not None:
                stale.add(comment)
            break
    return sorted(stale)


def applied_nft_markers_match_live(applied_nft_path: str | Path | None) -> dict[str, Any]:
    """Return whether live nft contains the critical markers from applied.nft."""

    if not applied_nft_path:
        return {
            "ok": True,
            "checked": False,
            "reason": "applied_nft_path_missing",
            "expected_markers_count": 0,
            "missing_markers_count": 0,
            "missing_markers": [],
        }

    path = Path(applied_nft_path)
    try:
        expected_text = read_regular_artifact(path, maximum_bytes=64 * 1024 * 1024).decode("utf-8")
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "checked": False,
            "reason": "applied_nft_read_failed",
            "error_message": str(exc),
            "expected_markers_count": 0,
            "missing_markers_count": 0,
            "missing_markers": [],
        }

    expected_markers = _critical_comments_from_nft_text(expected_text)
    live = _read_live_table()
    if not live.get("ok"):
        return {
            "ok": False,
            "checked": True,
            "reason": "live_table_read_failed",
            "live_error_code": live.get("error_code"),
            "live_error_message": live.get("error_message"),
            "expected_markers_count": len(expected_markers),
            "missing_markers_count": len(expected_markers),
            "missing_markers": expected_markers[:50],
        }

    raw_live = str(live.get("raw_table") or "")
    missing = mismatched_rule_markers(expected_text, raw_live, expected_markers)
    stale_lan_role_markers = _stale_lan_role_markers_from_nft_text(raw_live)
    drift_detected = bool(missing or stale_lan_role_markers)
    return {
        "ok": not drift_detected,
        "checked": True,
        "reason": (
            "live_table_has_stale_lan_role_markers"
            if stale_lan_role_markers
            else "live_table_missing_applied_markers"
            if missing
            else None
        ),
        "expected_markers_count": len(expected_markers),
        "missing_markers_count": len(missing),
        "missing_markers": missing[:50],
        "stale_lan_role_markers_count": len(stale_lan_role_markers),
        "stale_lan_role_markers": stale_lan_role_markers[:50],
    }


def nft_comment_actions(text: str) -> dict[str, set[str]]:
    """Keep the verdict attached to its own comment, including contradicting duplicates."""
    result: dict[str, set[str]] = {}
    for line in text.splitlines():
        for match in _COMMENT_PATTERN.finditer(line):
            action = _TERMINAL_ACTION.search(line, 0, match.start())
            verdict = " ".join(action[1].split()) if action else ""
            result.setdefault(match[1], set()).add(verdict)
    return result


def mismatched_rule_markers(expected: str, live: str, markers: list[str] | None = None) -> list[str]:
    wanted = nft_comment_actions(expected)
    observed = nft_comment_actions(live)
    return [label for label in (wanted if markers is None else markers) if observed.get(label) != wanted[label]]


def _complete_selective_rules(
    rules: dict[str, set[str]], terminal: str, expected_default: str | None,
) -> bool:
    """Check all branches emitted by the scoped classifier for a single subject."""
    vpn_default = terminal in {"scoped selective default vpn", "scoped selective degraded default vpn blocked"}
    if expected_default is not None and expected_default != ("vpn" if vpn_default else "direct"):
        return False

    ipv4 = "scoped selective direct IPv4" in rules
    family = "IPv4" if ipv4 else "IPv6"
    blocked = f"scoped selective degraded block VPN {family}" in rules
    if vpn_default and blocked != (terminal == "scoped selective degraded default vpn blocked"):
        return False

    vpn_branch = "degraded block VPN" if blocked else "vpn"
    vpn_action = "drop" if blocked else "goto fwrouter_vpn"
    expected = {
        terminal: {_SCOPED_TERMINALS[terminal][1]},
        f"scoped selective direct {family}": {"goto fwrouter_direct"},
        f"scoped selective {vpn_branch} {family}": {vpn_action},
    }
    if ipv4:
        dns_branch = "degraded block DNS VPN" if blocked else "dns vpn"
        expected["scoped selective dns direct IPv4"] = {"goto fwrouter_direct"}
        expected[f"scoped selective {dns_branch} IPv4"] = {vpn_action}
    # A default before a more specific branch makes that branch unreachable.
    return rules == expected and next(reversed(rules)) == terminal


def _scoped_selector_matches(fields: list[str], label: str, matcher: Any) -> bool:
    """Bind the rule to the source address and destination set of this branch."""
    if (len(fields) < 4 or fields[1] != "saddr" or not isinstance(matcher, dict)
            or not isinstance(matcher.get("value"), str)):
        return False
    try:
        address = ip_address(matcher["value"])
        if ip_address(fields[2]) != address:
            return False
    except ValueError:
        return False
    protocol = "ip" if address.version == 4 else "ip6"
    family = f"ipv{address.version}"
    if (fields[0] != protocol or matcher.get("nft_expr") != f"{protocol} saddr"
            or matcher.get("family") != family):
        return False

    selector = fields[3:-1] if fields[-1] == "drop" else fields[3:-2]
    if label in _SCOPED_TERMINALS:
        return not selector
    target = "direct" if "direct" in label else "vpn"
    prefix = "dns_" if "dns" in label.lower() else ""
    return label.lower().endswith(family) and selector == [protocol, "daddr", f"@{prefix}{target}_{family}"]


def scoped_rule_identities(
    raw_chain: str, *, selective_default: str | None = None, matchers: dict[str, Any] | None = None,
) -> set[tuple[str, str]]:
    """Only accept unambiguous policies with all branches for the same subject."""
    subjects: dict[str, dict[str, set[str]]] = {}
    invalid: set[str] = set()
    for line in raw_chain.splitlines():
        comment = _COMMENT_PATTERN.search(line)
        if not comment:
            continue
        label, _, subject_id = comment[1].partition(": ")
        if not subject_id or not label.startswith("scoped "):
            continue
        rules = subjects.setdefault(subject_id, {})
        if label in rules or (matchers is not None and subject_id in matchers and not _scoped_selector_matches(
            line[:comment.start()].split(), label, matchers[subject_id],
        )):
            invalid.add(subject_id)
        action = _TERMINAL_ACTION.search(line, 0, comment.start())
        rules[label] = {" ".join(action[1].split()) if action else ""}

    present: set[tuple[str, str]] = set()
    for subject_id, rules in subjects.items():
        terminals = rules.keys() & _SCOPED_TERMINALS.keys()
        if subject_id in invalid or len(terminals) != 1:
            continue
        terminal = terminals.pop()
        mode, action = _SCOPED_TERMINALS[terminal]
        if mode == "selective":
            if not _complete_selective_rules(rules, terminal, selective_default):
                continue
        elif len(rules) != 1 or rules[terminal] != {action}:
            continue
        present.add((subject_id, mode))
    return present


def scoped_manifest_matches(
    raw_chain: str, subjects: list[dict[str, Any]], required: dict[str, str], selective_default: str | None,
) -> bool:
    """Require one resolved manifest selector for every subject being restored."""
    matchers = {}
    for subject in subjects:
        ident = subject.get("subject_id")
        if ident not in required:
            continue
        runtime = subject.get("scoped_runtime")
        if ident in matchers or not isinstance(runtime, dict):
            return False
        matchers[ident] = runtime.get("matcher")
    return matchers.keys() == required.keys() and required.items() <= scoped_rule_identities(
        raw_chain, selective_default=selective_default, matchers=matchers,
    )


def probe_live_global_mode() -> dict[str, Any]:
    return get_live_probe_cache(
        "dataplane_live.global_mode",
        ttl_seconds=2.0,
        loader=_probe_live_global_mode_uncached,
    )


def _probe_live_global_mode_uncached() -> dict[str, Any]:
    """Inspect the live fwrouter classify chain and resolve the active global mode."""

    try:
        completed = subprocess.run(
            ["nft", "list", "chain", "inet", "fwrouter_v2", "fwrouter_classify"],
            check=True,
            capture_output=True,
            text=True, timeout=4,
        )
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "table_exists": False,
            "mode": "unknown",
            "selective_default": None,
            "error_code": "NFT_NOT_AVAILABLE",
            "error_message": str(exc),
            "raw_chain": "",
        }
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or exc.stdout or "").strip()
        table_exists = "No such file or directory" not in stderr
        return {
            "ok": False,
            "table_exists": table_exists,
            "mode": "unknown",
            "selective_default": None,
            "error_code": "NFT_CHAIN_READ_FAILED",
            "error_message": stderr or str(exc),
            "raw_chain": (exc.stdout or ""),
        }

    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return {
            "ok": False, "table_exists": None, "raw_chain": "",
            "error_code": "NFT_READ_UNAVAILABLE", "error_message": "Live nftables read unavailable.",
            "mode": "unknown", "selective_default": None,
        }

    raw_chain = completed.stdout
    mode, selective_default = _classify_live_global_mode(raw_chain)

    return {
        "ok": True,
        "table_exists": True,
        "mode": mode,
        "selective_default": selective_default,
        "error_code": None,
        "error_message": None,
        "raw_chain": raw_chain,
    }


def _classify_live_global_mode(raw_chain: str) -> tuple[str, str | None]:
    """Classify the terminal global-mode markers in the live classify chain."""
    actions = nft_comment_actions(raw_chain)
    terminals = actions.keys() & _GLOBAL_TERMINALS.keys()
    if len(terminals) != 1:
        return "unknown", None
    label = terminals.pop()
    mode, default, expected = _GLOBAL_TERMINALS[label]
    if "selective degraded default vpn blocked" in actions:
        if label != "selective default vpn":
            return "unknown", None
        expected = "drop"
    if actions[label] != {expected}:
        return "unknown", None
    # A conditional rule or an early default cannot attest the global fallback.
    marker = f'comment "{label}"'
    if raw_chain.count(marker) != 1:
        return "unknown", None
    before, _, after = raw_chain.partition(marker)
    prefix = before.rsplit("\n", 1)[-1].strip().removeprefix("chain fwrouter_classify {").strip()
    if mode == "core_bypass":
        prefix = re.sub(r"^counter(?: packets \d+ bytes \d+)?\s+", "", prefix)
    if " ".join(prefix.split()) != expected or _COMMENT_PATTERN.search(after):
        return "unknown", None
    return mode, default


def live_mode_matches_intent(
    *,
    expected_mode: str,
    expected_selective_default: str | None = None,
    probe: dict[str, Any] | None,
) -> bool:
    if (not isinstance(probe, dict) or probe.get("ok") is not True
            or probe.get("table_exists", True) is not True):
        return False

    resolved_mode = str(probe.get("mode") or "unknown").lower()
    if resolved_mode not in {"direct", "selective", "vpn", "core_bypass"} or resolved_mode != expected_mode.strip().lower():
        return False

    if resolved_mode != "selective":
        return True

    expected_default = str(expected_selective_default or "direct").lower()
    resolved_default = str(probe.get("selective_default") or "").lower()
    return resolved_default in {"direct", "vpn"} and resolved_default == expected_default

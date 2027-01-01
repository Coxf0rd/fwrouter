from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.dataplane import (
    DataplaneOperation,
    DataplanePlan,
    DataplaneResult,
)
from fwrouter_api.services.artifacts import read_regular_artifact
from fwrouter_api.services.dataplane_live import (
    _probe_live_global_mode_uncached,
    mismatched_rule_markers,
    nft_comment_actions,
    scoped_rule_identities,
)
from fwrouter_api.services.dataplane_nft_constants import owned_table_ready
from fwrouter_api.services.apply_manifest import (
    _manifest_requests_core_bypass,
    _runtime_mode_from_manifest,
)
from fwrouter_api.services.subject_taxonomy import subject_follows_global_mode


_FAST_SUBJECT_APPLY_MODES = {"direct", "selective", "vpn"}
_GLOBAL_MODE_HOT_SWAP_INTENTS = {"set_global_mode"}


def _fast_subject_apply_context(
    *,
    input_data: dict[str, Any] | None,
    manifest: dict[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(input_data, dict):
        return None
    fast_apply = input_data.get("fast_subject_apply")
    if not isinstance(fast_apply, dict) or not bool(fast_apply.get("enabled")):
        return None

    global_mode = _runtime_mode_from_manifest(manifest).strip().lower()
    if global_mode != "direct":
        return None

    subject_id = str(fast_apply.get("subject_id") or "").strip()
    subject_type = str(fast_apply.get("subject_type") or "").strip().lower()
    target_mode = str(fast_apply.get("target_mode") or "").strip().lower()
    if not subject_id or not subject_follows_global_mode(subject_type) or target_mode not in _FAST_SUBJECT_APPLY_MODES:
        return None

    subjects = manifest.get("subjects") if isinstance(manifest, dict) else None
    if not isinstance(subjects, list):
        return None
    manifest_subject = next(
        (
            subject
            for subject in subjects
            if isinstance(subject, dict) and str(subject.get("subject_id") or "") == subject_id
        ),
        None,
    )
    if not isinstance(manifest_subject, dict):
        return None
    expected_path = "vpn" if target_mode == "vpn" else target_mode
    manifest_path = str(manifest_subject.get("dataplane_path") or "").strip().lower()
    if manifest_path != expected_path:
        return None

    return {
        "subject_id": subject_id,
        "subject_type": subject_type,
        "target_mode": target_mode,
        "manifest_subject": manifest_subject,
        "global_mode": global_mode,
        "selective_default": (manifest.get("summary") or {}).get("selective_default") or "direct",
    }


def _verify_fast_subject_apply(context: dict[str, Any]) -> dict[str, Any]:
    subject_id = str(context.get("subject_id") or "")
    target_mode = str(context.get("target_mode") or "")
    manifest_subject = context.get("manifest_subject") if isinstance(context.get("manifest_subject"), dict) else {}
    scoped_runtime = manifest_subject.get("scoped_runtime") if isinstance(manifest_subject, dict) else {}
    matcher = scoped_runtime.get("matcher") if isinstance(scoped_runtime, dict) else {}
    family = str(matcher.get("family") or "").strip().lower() if isinstance(matcher, dict) else ""

    probe = _probe_live_global_mode_uncached()
    if not probe["ok"]:
        return {**probe, "subject_id": subject_id, "target_mode": target_mode}

    raw_chain = probe["raw_chain"]
    actions = nft_comment_actions(raw_chain)
    ok = (subject_id, target_mode) in scoped_rule_identities(
        raw_chain, selective_default=context.get("selective_default"),
        matchers={subject_id: matcher} if manifest_subject else None,
    )
    if target_mode == "direct" and not ok:
        # A global direct fallback is valid only without any override for this exact subject.
        scoped = any(
            label.startswith("scoped ") and ident == subject_id
            for label, _, ident in (comment.partition(": ") for comment in actions)
        )
        ok = not scoped and probe["mode"] == "direct"
    elif target_mode == "selective":
        version = "IPv6" if family == "ipv6" else "IPv4"
        ok = ok and f"scoped selective direct {version}: {subject_id}" in actions

    return {
        "ok": ok,
        "mode": probe["mode"],
        "selective_default": probe["selective_default"],
        "error_code": None if ok else "FAST_SUBJECT_APPLY_VERIFY_FAILED",
        "error_message": None if ok else f"Live classify chain is missing expected subject rule for {subject_id}.",
        "subject_id": subject_id,
        "target_mode": target_mode,
        "raw_chain": raw_chain,
    }


def _extract_classify_rules(candidate_path: str | None) -> list[str]:
    if not candidate_path:
        return []
    path = Path(candidate_path)
    # Only the classify chain is replaced by this operation. Publishing the
    # whole candidate is safe only when every other chain, set and counter
    # already matches the last applied artifact, including policy markers.
    def split_chain(source: Path) -> tuple[str, str, str]:
        text = read_regular_artifact(source, maximum_bytes=64 * 1024 * 1024).decode("utf-8")
        header = "\n    chain fwrouter_classify {\n"
        if text.count(header) != 1:
            raise ValueError("ambiguous classify chain")
        before, _, rest = text.partition(header)
        body, end, after = rest.partition("\n    }\n")
        if not end or not body or any(not line.startswith("        ") for line in body.splitlines() if line):
            raise ValueError("invalid classify chain")
        return before, body, after

    try:
        before, body, after = split_chain(path)
        old_before, _, old_after = split_chain(path.with_name("applied.nft"))
    except (OSError, ValueError):
        return []
    if (before, after) != (old_before, old_after):
        return []
    return [line.strip() for line in body.splitlines() if line.strip()]


def _global_mode_hot_swap_context(
    *,
    input_data: dict[str, Any] | None,
    manifest: dict[str, Any],
    check_details: dict[str, Any],
    preflight: dict[str, Any],
    candidate_path: str | None,
) -> dict[str, Any] | None:
    if not isinstance(input_data, dict):
        return None
    # Classify-only replacement cannot repair drift in other owned chains.
    if input_data.get("repair_owned_table") is True:
        return None
    if str(input_data.get("intent") or "").strip() not in _GLOBAL_MODE_HOT_SWAP_INTENTS:
        return None
    if _manifest_requests_core_bypass(manifest):
        return None

    if not owned_table_ready(check_details):
        return None

    if bool((manifest.get("summary") or {}).get("requires_vpn_policy_routing")):
        if check_details.get("vpn_external_path_verified") is not True:
            return None

    if preflight.get("can_enforce_global_direct") is not True:
        return None

    rules = _extract_classify_rules(candidate_path)
    if not rules:
        return None

    return {
        "target_mode": _runtime_mode_from_manifest(manifest),
        "hot_swap_kind": "global_mode",
        "rules": rules,
        "candidate_path": candidate_path,
    }


def _subject_mode_hot_swap_context(
    *,
    fast_subject_apply: dict[str, Any] | None,
    manifest: dict[str, Any],
    check_details: dict[str, Any],
    preflight: dict[str, Any],
    candidate_path: str | None,
) -> dict[str, Any] | None:
    if fast_subject_apply is None:
        return None
    if _manifest_requests_core_bypass(manifest):
        return None

    if not owned_table_ready(check_details):
        return None

    if bool((manifest.get("summary") or {}).get("requires_vpn_policy_routing")):
        if check_details.get("vpn_external_path_verified") is not True:
            return None

    if preflight.get("can_enforce_global_direct") is not True:
        return None

    rules = _extract_classify_rules(candidate_path)
    if not rules:
        return None

    return {
        **fast_subject_apply,
        "hot_swap_kind": "subject_mode",
        "target_mode": str(fast_subject_apply.get("target_mode") or ""),
        "rules": rules,
        "candidate_path": candidate_path,
    }


def _apply_global_mode_hot_swap(
    *,
    context: dict[str, Any],
    plan: DataplanePlan,
    check_details: dict[str, Any],
) -> DataplaneResult:
    rules = [str(rule) for rule in context.get("rules") or [] if str(rule).strip()]
    commands = ["flush chain inet fwrouter_v2 fwrouter_classify"]
    commands.extend(
        f"add rule inet fwrouter_v2 fwrouter_classify {rule}"
        for rule in rules
    )
    payload = "\n".join(commands) + "\n"

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="fwrouter-global-hot-swap-",
        suffix=".nft",
        delete=False,
    ) as handle:
        handle.write(payload)
        command_path = handle.name

    def _run_nft_payload() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["nft", "-f", command_path],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def _verify_live_comments() -> dict[str, Any]:
        probe = _probe_live_global_mode_uncached()
        if not probe["ok"]:
            return {**probe, "missing_comments": list(nft_comment_actions(payload))}
        raw_chain = probe["raw_chain"]
        missing = mismatched_rule_markers(payload, raw_chain)
        return {
            "ok": not missing,
            "error_code": None if not missing else "NFT_GLOBAL_MODE_HOT_SWAP_VERIFY_FAILED",
            "error_message": None if not missing else "Live classify chain is missing hot-swapped rule markers.",
            "missing_comments": missing,
            "raw_chain": raw_chain,
        }

    try:
        completed = _run_nft_payload()
        hot_swap_verify = _verify_live_comments() if completed.returncode == 0 else {
            "ok": False,
            "error_code": "NFT_GLOBAL_MODE_HOT_SWAP_FAILED",
            "error_message": (completed.stderr or completed.stdout or "nft hot-swap failed.").strip(),
            "missing_comments": [],
        }
        retried = False
        if completed.returncode == 0 and not bool(hot_swap_verify.get("ok")):
            retried = True
            completed = _run_nft_payload()
            hot_swap_verify = _verify_live_comments() if completed.returncode == 0 else hot_swap_verify
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return DataplaneResult(
            ok=False, operation=DataplaneOperation.APPLY,
            message="FWRouter classify chain hot-swap could not be confirmed.",
            details={**check_details, "stage": "apply", "hot_swap": True},
            error_code="NFT_GLOBAL_MODE_HOT_SWAP_FAILED",
            error_message="Could not complete the nftables update.",
        )
    finally:
        try:
            Path(command_path).unlink()
        except FileNotFoundError:
            pass

    details = {
        **check_details,
        "adapter": "nft-owned-table",
        "operation": DataplaneOperation.APPLY.value,
        "stage": "verify" if completed.returncode == 0 else "apply",
        "hot_swap": True,
        "hot_swap_kind": context.get("hot_swap_kind") or "global_mode",
        "hot_swap_scope": "fwrouter_classify",
        "hot_swap_rules_count": len(rules),
        "hot_swap_verify": hot_swap_verify,
        "hot_swap_retried": retried,
        "candidate_path": context.get("candidate_path"),
        "script": {
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        },
    }
    ok = completed.returncode == 0 and bool(hot_swap_verify.get("ok"))
    return DataplaneResult(
        ok=ok,
        operation=DataplaneOperation.APPLY,
        message=(
            "FWRouter global mode classify chain hot-swapped."
            if ok
            else "FWRouter global mode classify chain hot-swap failed."
        ),
        details=details,
        error_code=None if ok else str(hot_swap_verify.get("error_code") or "NFT_GLOBAL_MODE_HOT_SWAP_FAILED"),
        error_message=None if ok else str(
            hot_swap_verify.get("error_message")
            or completed.stderr
            or completed.stdout
            or "nft hot-swap failed."
        ).strip(),
    )

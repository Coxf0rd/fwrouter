"""Read-only Core enforcement evidence for routing and generation owners."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fwrouter_api.db.connection import db_session


def verified_owner_binding_current(proof: dict[str, Any], apply_id: str, revision: int) -> bool:
    """Recheck the native proof's durable inputs under the Core settlement lock."""
    from fwrouter_api.services import dataplane_global, native_proof

    try:
        binding = proof.get("native_binding")
        receipt = native_proof._read_core_native_receipt()
        if (not isinstance(binding, dict) or not receipt or receipt["apply_id"] != apply_id
                or type(revision) is not int or receipt["core_intent_revision"] != revision):
            return False
        for key in ("native_semantics_sha256", "native_ip_semantics_sha256",
                    "candidate_nft_sha256", "applied_manifest_sha256"):
            if binding.get(key) != receipt[key]:
                return False
        root = dataplane_global.get_settings().paths.generated_dir / "dataplane"
        manifest, manifest_sha = native_proof._read_core_applied_manifest(root / "applied-manifest.json")
        if (
            manifest_sha != receipt["applied_manifest_sha256"]
            or native_proof._hash_regular_file(root / "applied.nft") != receipt["candidate_nft_sha256"]
        ):
            return False
        # The settlement lock protects the database fence, while this final
        # readback protects the native owner boundary. Re-check live nft and IP
        # semantics so a host-side drift between proof collection and settlement
        # cannot be accepted as the apply that was just verified.
        if (
            native_proof.read_live_nft_semantic_sha256() != receipt["native_semantics_sha256"]
            or native_proof._manifest_ip_facts(manifest)["semantic_sha256"] != receipt["native_ip_semantics_sha256"]
        ):
            return False
        return True
    except (OSError, ValueError, RuntimeError, RecursionError):
        return False


def collect_core_native_proof() -> dict[str, Any]:
    """Prove the currently-owned Core apply and its live enforcement mode.

    This is a read-only proof collector. It refreshes only existing short-lived
    readback cache keys and never invokes the Core apply owner.
    """
    from fwrouter_api.services import dataplane_global, dataplane_live, dataplane_status
    from fwrouter_api.services.live_probe_cache import get_live_probe_cache
    from fwrouter_api.services.core_intent import read_core_runtime_context

    try:
        runtime_context_before = read_core_runtime_context()
        if runtime_context_before is None:
            return {"ok": False, "reason": "core_runtime_context_unavailable"}
        manifest = get_live_probe_cache(
            "dataplane_global.applied_manifest", ttl_seconds=5.0,
            loader=dataplane_global._read_applied_manifest_uncached, force_refresh=True,
        )
        if not isinstance(manifest, dict) or not isinstance(manifest.get("plan_id"), str):
            return {"ok": False, "reason": "core_applied_manifest_unavailable"}
        manifest_apply_id = manifest["plan_id"]
        if not manifest_apply_id or (
            "apply_id" in manifest and manifest.get("apply_id") != manifest_apply_id
        ):
            return {"ok": False, "reason": "core_applied_manifest_unavailable"}
        with db_session() as connection:
            routing_row = connection.execute(
                "SELECT desired_mode, applied_mode, selective_default, server_mode, "
                "desired_fixed_server_id, applied_fixed_server_id, fixed_server_until, "
                "active_auto_server_id, apply_state FROM routing_global_state WHERE id=1",
            ).fetchone()
            owned_apply = connection.execute(
                "SELECT status, core_intent_revision FROM apply_versions WHERE apply_id=?", (manifest_apply_id,),
            ).fetchone()
            latest_apply = connection.execute(
                "SELECT apply_id, status, core_intent_revision FROM apply_versions ORDER BY created_at DESC, apply_id DESC LIMIT 1",
            ).fetchone()
            from fwrouter_api.services.core_intent import read_core_intent_revision
            try:
                core_revision = read_core_intent_revision(connection)
            except ValueError:
                return {"ok": False, "reason": "core_intent_revision_unverifiable"}
            routing = dict(routing_row) if routing_row is not None else None
        if routing is None or routing["apply_state"] != "clean":
            return {"ok": False, "reason": "core_routing_state_unverified"}
        if (
            owned_apply is None or owned_apply["status"] != "applied"
            or latest_apply is None or latest_apply["status"] != "applied"
            or str(latest_apply["apply_id"]) != manifest_apply_id
            or latest_apply["core_intent_revision"] != core_revision
            or owned_apply["core_intent_revision"] != core_revision
        ):
            return {"ok": False, "reason": "core_applied_generation_unowned"}
        manifest_routing = manifest.get("routing_global_state")
        if not isinstance(manifest_routing, dict):
            return {"ok": False, "reason": "core_applied_routing_unavailable"}
        routing_keys = (
            "desired_mode", "applied_mode", "selective_default", "server_mode",
            "desired_fixed_server_id", "applied_fixed_server_id", "fixed_server_until",
            "active_auto_server_id",
        )
        if any(
            str(manifest_routing.get(key) or "") != str(routing.get(key) or "")
            for key in routing_keys
        ):
            return {"ok": False, "reason": "core_applied_routing_mismatch"}
        mode = str(routing.get("desired_mode") or "").strip().lower()
        if mode not in {"direct", "selective", "vpn"} or routing.get("applied_mode") != mode:
            return {"ok": False, "reason": "core_routing_mode_unverified"}

        payload = dataplane_status._read_live_dataplane_payload()
        if not dataplane_status._live_owned_table_ready(payload):
            return {"ok": False, "reason": "core_live_dataplane_unready"}
        # Refresh the existing active-mode probe explicitly; runtime enforcement
        # consumes this freshly populated cache entry along with the payload.
        get_live_probe_cache(
            "dataplane_live.global_mode", ttl_seconds=2.0,
            loader=dataplane_live._probe_live_global_mode_uncached, force_refresh=True,
        )
        enforcement = dataplane_status.build_runtime_enforcement_state(live_payload=payload)
        expected_levels = {
            "direct": "global_direct_enforced",
            "selective": "global_selective_enforced",
            "vpn": "global_vpn_enforced",
        }
        if (
            not isinstance(enforcement, dict)
            or enforcement.get("enforcement_level") != expected_levels[mode]
            or enforcement.get("traffic_enforcement_guaranteed") is not True
            or enforcement.get("active_mode_matches_intent") is not True
            or str(enforcement.get("live_global_mode") or "").strip().lower() != mode
            or enforcement.get("bypass_active") is True
        ):
            return {"ok": False, "reason": "core_native_enforcement_unproven"}
        manifest_hash = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"),
        ).hexdigest()
        runtime_context_after = read_core_runtime_context()
        if runtime_context_after is None or runtime_context_after != runtime_context_before:
            return {"ok": False, "reason": "core_runtime_context_changed"}
        from fwrouter_api.services.native_proof import _core_readback

        # The status projection alone cannot detect changed rules with the
        # same terminal mode. Check both native samples against the apply owner.
        native = _core_readback(
            {"latest_apply": dict(latest_apply), "routing": routing, "core_revision": core_revision},
            _expected_manifest=manifest,
        )
        if (native.get("native_rule_semantics_match_owner_receipt") is not True
                or native.get("applied_manifest_mode_status") != "MATCH"
                or read_core_runtime_context() != runtime_context_before):
            return {"ok": False, "reason": "core_native_enforcement_unproven"}
        return {
            "ok": True,
            "apply_id": manifest_apply_id,
            "native_binding": {
                "native_semantics_sha256": native["native_rule_semantics_sha256"],
                "native_ip_semantics_sha256": native["native_ip_semantics_sha256"],
                "applied_manifest_sha256": native["applied_manifest_sha256"],
                "candidate_nft_sha256": native["applied_nft_sha256"],
            },
            "manifest_hash": manifest_hash,
            "enforcement_level": enforcement["enforcement_level"],
            "traffic_enforcement_guaranteed": True,
            "active_mode_matches_intent": True,
            "live_global_mode": mode,
            "live_selective_default": enforcement.get("live_selective_default"),
            "runtime_context": runtime_context_after,
        }
    except Exception:
        return {"ok": False, "reason": "core_native_readback_unavailable"}

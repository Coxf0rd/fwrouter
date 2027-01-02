"""Explicit inventory admission under the generation writer guard."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from fwrouter_api.services import xray_subscription_service as runtime


def _generation_admission_checkpoint_parent_ready(path: Path) -> bool:
    """Create a new private checkpoint parent safely, without following or chmodding it."""
    parent = path.parent
    try:
        try:
            before = parent.lstat()
        except FileNotFoundError:
            ancestor = parent.parent.lstat()
            if not stat.S_ISDIR(ancestor.st_mode) or stat.S_ISLNK(ancestor.st_mode) or ancestor.st_uid != os.geteuid():
                return False
            try:
                os.mkdir(parent, 0o700)
            except FileExistsError:
                pass
            before = parent.lstat()
        if (
            not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode)
            or before.st_uid != os.geteuid() or stat.S_IMODE(before.st_mode) & 0o077
            or stat.S_IMODE(before.st_mode) & 0o700 != 0o700
        ):
            return False
        descriptor = os.open(
            parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            opened = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        after = parent.lstat()
        return bool(
            stat.S_ISDIR(opened.st_mode) and opened.st_uid == os.geteuid()
            and stat.S_IMODE(opened.st_mode) & 0o077 == 0
            and (before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino)
            and (after.st_dev, after.st_ino) == (opened.st_dev, opened.st_ino)
        )
    except OSError:
        return False


_ADMISSION_CONFIRMATION = "PROOF_ONLY_GENERATION_ADMISSION"


def _generation_admission_durable_fences_match(
    *, expected_digest: str, expected_source: str, selection_revision: int,
    selection_decision_id: str | None, expected_status: str, expected_revision: int,
    expected_core_runtime_fingerprint: str,
) -> bool:
    """Recheck the admission tuple in one immediate transaction before closure."""
    try:
        from fwrouter_api.services.subscription import _read_subscription_native_generation, _subscription_inventory_digest
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        with runtime.db_session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            digest, count = _subscription_inventory_digest(connection)
            source = runtime._generation_admission_source_fingerprint(connection)
            selection = read_selection_fence(connection)
            generation = _read_subscription_native_generation(connection)
            return bool(
                digest == expected_digest and count > 0 and source == expected_source
                and selection.get("revision") == selection_revision
                and selection.get("decision_id") == selection_decision_id
                and runtime._generation_admission_core_runtime_fingerprint(connection)
                == expected_core_runtime_fingerprint
                and runtime._generation_admission_core_unavailable_reason(connection) is None
                and generation.get("status") == expected_status
                and generation.get("candidate_digest") == expected_digest
                and generation.get("candidate_revision") == expected_revision
                and (expected_status != "verified" or (
                    generation.get("verified_digest") == expected_digest
                    and generation.get("verified_revision") == expected_revision
                ))
            )
    except Exception:
        return False


def _publish_generation_admission_mihomo_receipt(proof: dict[str, Any], operation_id: str) -> bool:
    if not isinstance(proof, dict) or proof.get("mihomo_native_policy_match") is not True:
        return False
    try:
        fence_view = runtime._AdmissionFenceView(
            proof_only_source_fingerprint=str(proof["source_fingerprint"]),
            proof_only_core_runtime_fingerprint=str(proof["core_runtime_fingerprint"]),
            proof_only_selection_revision=int(proof["selection_revision"]),
            proof_only_selection_decision_id=proof.get("selection_decision_id"),
            proof_only_selection_snapshot=proof["selection_snapshot"],
            proof_only_routing_snapshot=proof["routing_snapshot"],
            proof_only_xray_incarnation=str(proof["xray_runtime_incarnation"]),
            proof_only_mihomo_incarnation=str(proof["mihomo_runtime_incarnation"]),
            proof_only_xray_config_sha256=str(proof["xray_config_sha256"]),
            proof_only_mihomo_config_sha256=str(proof["mihomo_config_sha256"]),
            proof_only_mihomo_fingerprint_hash=str(proof["mihomo_fingerprint_hash"]),
            proof_only_core_manifest_hash=str(proof["core_dataplane_proof"]["manifest_hash"]),
            proof_only_core_apply_id=str(proof["core_dataplane_proof"]["apply_id"]),
            proof_only_core_enforcement_level=str(proof["core_dataplane_proof"]["enforcement_level"]),
            proof_only_core_live_mode=str(proof["core_dataplane_proof"]["live_global_mode"]),
        )
    except (KeyError, TypeError, ValueError):
        return False
    return runtime._publish_mihomo_udp_receipt_with_owner(
        expected_mihomo_runtime=str(proof.get("mihomo_runtime_incarnation") or ""),
        expected_mihomo_sha=str(proof.get("mihomo_config_sha256") or ""),
        reconcile_reason="proof_only_generation_admission",
        operation_id=operation_id,
        routing_snapshot=proof.get("routing_snapshot"),
        owner_matches=lambda fingerprint_hash: (
            fingerprint_hash == proof.get("mihomo_fingerprint_hash")
            and runtime._generation_admission_source_fingerprint() == proof.get("source_fingerprint")
            and runtime._generation_admission_runtime_fences_match(fence_view)
        ),
    )


def _stale_proof_checkpoint_can_rebase(
    checkpoint: dict[str, Any], generation: dict[str, Any], *, digest: str,
    selection: dict[str, Any], require_native_proof: bool,
) -> bool:
    """Allow a fresh proof attempt only for the exact already-verified generation."""
    revision = checkpoint.get("candidate_revision")
    return bool(
        require_native_proof
        and checkpoint.get("operation_mode") == "proof_only_generation_admission"
        and checkpoint.get("require_native_proof") is True
        and checkpoint.get("phase") in {"proof_started", "proof_complete"}
        and checkpoint.get("candidate_digest") == digest
        and type(revision) is int
        and generation.get("status") == "verified"
        and generation.get("candidate_digest") == digest
        and generation.get("verified_digest") == digest
        and generation.get("candidate_revision") == revision
        and generation.get("verified_revision") == revision
        and checkpoint.get("selection_revision") == selection.get("revision")
        and checkpoint.get("selection_decision_id") == selection.get("decision_id")
    )


def admit_subscription_inventory(
    *, expected_digest: str, operator_confirmation: str, require_native_proof: bool = False,
) -> dict[str, Any]:
    """Explicitly admit an unmarked inventory after fresh native proof.

    Generic startup/recovery does not invoke this operation. It is intentionally
    operator-confirmed, exact-digest-bound, and unable to mutate providers,
    credentials, or native runtime. Failures retain the private owner checkpoint
    so only this same explicit operation can retry.
    """
    import re
    if operator_confirmation != _ADMISSION_CONFIRMATION:
        return {"ok": False, "status": "blocked", "reason": "operator_confirmation_required"}
    if not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return {"ok": False, "status": "blocked", "reason": "inventory_digest_invalid"}
    try:
        with runtime.xray_writer_guard(timeout_seconds=30.0):
            adapter = runtime._xray_adapter()
            checkpoint_path = runtime._xray_generation_checkpoint_path(adapter)
            from fwrouter_api.services.subscription import (
                SUBSCRIPTION_NATIVE_GENERATION_KEY, _read_subscription_native_generation,
                _subscription_inventory_digest, _write_subscription_inventory_candidate,
                _claim_subscription_inventory_admission, _promote_subscription_inventory_generation,
            )
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
            with runtime.db_session() as connection:
                from fwrouter_api.services.xray_vpn_auto_pending import _admission_fixed_workflow_pending
                if _admission_fixed_workflow_pending(connection):
                    return {"ok": False, "status": "blocked", "reason": "fixed_server_workflow_pending"}
                digest, count = _subscription_inventory_digest(connection)
                state = _read_subscription_native_generation(connection)
                marker_row = connection.execute(
                    "SELECT value_json FROM settings WHERE key=?", (SUBSCRIPTION_NATIVE_GENERATION_KEY,),
                ).fetchone()
                source_fingerprint = runtime._generation_admission_source_fingerprint(connection)
                selection = read_selection_fence(connection)
                core_unavailable = runtime._generation_admission_core_unavailable_reason(connection)
                if digest != expected_digest or count <= 0:
                    return {"ok": False, "status": "blocked", "reason": "inventory_digest_mismatch"}
                if core_unavailable is not None:
                    return {"ok": False, "status": "blocked", "reason": core_unavailable}
                if require_native_proof and state.get("status") != "verified":
                    return {"ok": False, "status": "blocked", "reason": "native_proof_refresh_requires_verified_generation"}

            checkpoint_entry_exists = checkpoint_path.exists() or checkpoint_path.is_symlink()
            checkpoint = runtime._generation_admission_checkpoint_payload(checkpoint_path) if checkpoint_entry_exists else None
            if checkpoint_entry_exists and checkpoint is None:
                return {"ok": False, "status": "blocked", "reason": "checkpoint_unverifiable"}
            if checkpoint is not None:
                checkpoint_requires_native_proof = checkpoint.get("require_native_proof", False)
                if type(checkpoint_requires_native_proof) is not bool:
                    return {"ok": False, "status": "blocked", "reason": "checkpoint_unverifiable"}
                if checkpoint_requires_native_proof is not require_native_proof:
                    return {"ok": False, "status": "blocked", "reason": "checkpoint_proof_requirement_mismatch"}
                if checkpoint.get("candidate_digest") != expected_digest:
                    return {"ok": False, "status": "blocked", "reason": "checkpoint_inventory_mismatch"}
                if checkpoint.get("source_fingerprint") != source_fingerprint:
                    if not _stale_proof_checkpoint_can_rebase(
                        checkpoint, state, digest=expected_digest, selection=selection,
                        require_native_proof=require_native_proof,
                    ):
                        return {"ok": False, "status": "blocked", "reason": "generation_admission_fence_changed"}
                    # Preserve the completed attempt as evidence, then let the
                    # existing proof path capture current source/runtime state.
                    checkpoint_raw = checkpoint_path.read_bytes()
                    runtime._archive_checkpoint_exact(checkpoint_path, hashlib.sha256(checkpoint_raw).hexdigest())
                    checkpoint = {
                        "schema": 1,
                        "operation_mode": "proof_only_generation_admission",
                        "operation_id": uuid4().hex,
                        "phase": "proof_started",
                        "candidate_digest": expected_digest,
                        "candidate_revision": checkpoint["candidate_revision"],
                        "source_fingerprint": source_fingerprint,
                        "selection_revision": selection.get("revision"),
                        "selection_decision_id": selection.get("decision_id"),
                        "created_at": time.time(),
                        "require_native_proof": True,
                    }
                    runtime._atomic_write_private_checkpoint(
                        checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
                    )
                if checkpoint.get("selection_revision") != selection.get("revision") or checkpoint.get(
                    "selection_decision_id"
                ) != selection.get("decision_id"):
                    return {"ok": False, "status": "blocked", "reason": "selection_fence_changed"}
                expected_revision = checkpoint["candidate_revision"]
                if state.get("status") == "pending" and (
                    state.get("candidate_digest") != expected_digest
                    or state.get("candidate_revision") != expected_revision
                ):
                    return {"ok": False, "status": "blocked", "reason": "inventory_generation_stale"}
                if state.get("status") == "verified" and (
                    state.get("candidate_digest") != expected_digest
                    or state.get("candidate_revision") != expected_revision
                    or state.get("verified_digest") != expected_digest
                    or state.get("verified_revision") != expected_revision
                ):
                    return {"ok": False, "status": "blocked", "reason": "inventory_generation_stale"}
                if state.get("status") not in {"unknown", "pending", "verified"}:
                    return {"ok": False, "status": "blocked", "reason": "inventory_generation_unexpected"}
            else:
                if marker_row is not None:
                    # Pending/unknown markers and malformed state are owned by
                    # their existing lifecycle; admission cannot appropriate it.
                    # A verified exact marker may be re-proved idempotently.
                    if not (
                        state.get("status") == "verified"
                        and state.get("candidate_digest") == expected_digest
                        and state.get("verified_digest") == expected_digest
                        and type(state.get("candidate_revision")) is int
                        and state.get("candidate_revision") == state.get("verified_revision")
                    ):
                        return {"ok": False, "status": "blocked", "reason": "generation_marker_already_present"}
                    candidate_revision = int(state["candidate_revision"])
                else:
                    if state.get("status") != "unknown" or state.get("reason") != "verified_generation_missing":
                        return {"ok": False, "status": "blocked", "reason": "inventory_not_admissible"}
                    candidate_revision = 1
                checkpoint = {
                    "schema": 1,
                    "operation_mode": "proof_only_generation_admission",
                    "operation_id": uuid4().hex,
                    "phase": "proof_started",
                    "candidate_digest": expected_digest,
                    "candidate_revision": candidate_revision,
                    "source_fingerprint": source_fingerprint,
                    "selection_revision": selection.get("revision"),
                    "selection_decision_id": selection.get("decision_id"),
                    "created_at": time.time(),
                }
                if require_native_proof:
                    checkpoint["require_native_proof"] = True
                if not _generation_admission_checkpoint_parent_ready(checkpoint_path):
                    return {"ok": False, "status": "blocked", "reason": "checkpoint_directory_untrusted"}
                runtime._atomic_write_private_checkpoint(
                    checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
                )
            assert checkpoint is not None
            required_truths = (
                "xray_config_match", "xray_loaded_users_match", "xray_bindings_match",
                "xray_modes_match", "core_selection_match", "mihomo_candidate_match",
                "mihomo_native_policy_match", "core_native_policy_match",
            )

            def collect_current_proof() -> tuple[dict[str, Any] | None, str | None]:
                current_proof = runtime._collect_inventory_native_proof(
                    adapter, expected_digest=expected_digest,
                    source_fingerprint=source_fingerprint, checkpoint_path=checkpoint_path,
                )
                if (current_proof.get("ok") is not True
                        or any(current_proof.get(key) is not True for key in required_truths)):
                    reason = current_proof.get("reason")
                    return None, reason if isinstance(reason, str) else "native_proof_incomplete"
                if current_proof.get("source_fingerprint") != source_fingerprint:
                    return None, "generation_admission_fence_changed"
                current_selection = runtime._capture_generation_auto_selection()
                if (current_selection.get("selection_revision") != checkpoint.get("selection_revision")
                        or current_selection.get("selection_decision_id") != checkpoint.get("selection_decision_id")):
                    return None, "selection_fence_changed"
                with runtime.db_session() as connection:
                    current_inventory_digest, current_inventory_count = _subscription_inventory_digest(connection)
                    current_source_fingerprint = runtime._generation_admission_source_fingerprint(connection)
                    core_unavailable = runtime._generation_admission_core_unavailable_reason(connection)
                    current_core_runtime_fingerprint = runtime._generation_admission_core_runtime_fingerprint(connection)
                    current_generation = _read_subscription_native_generation(connection)
                if (current_inventory_digest != expected_digest or current_inventory_count <= 0
                        or current_source_fingerprint != source_fingerprint or core_unavailable is not None
                        or current_core_runtime_fingerprint != current_proof.get("core_runtime_fingerprint")):
                    return None, "generation_admission_fence_changed"
                generation_status = current_generation.get("status")
                if generation_status == "unknown":
                    if (current_generation.get("reason") != "verified_generation_missing"
                            or current_generation.get("candidate_revision") is not None
                            or checkpoint.get("candidate_revision") != 1):
                        return None, "inventory_generation_stale"
                elif generation_status in {"pending", "verified"}:
                    if (current_generation.get("candidate_digest") != expected_digest
                            or current_generation.get("candidate_revision")
                            != checkpoint.get("candidate_revision")):
                        return None, "inventory_generation_stale"
                else:
                    return None, "inventory_generation_stale"
                return current_proof, None

            def record_proof_complete(current_proof: dict[str, Any]) -> None:
                # This phase means a fresh native proof was collected. It does
                # not mean that a receipt or verified generation was published.
                checkpoint.update({
                    "phase": "proof_complete",
                    "proof_summary": {key: True for key in required_truths},
                    "xray_runtime_incarnation": current_proof["xray_runtime_incarnation"],
                    "mihomo_runtime_incarnation": current_proof["mihomo_runtime_incarnation"],
                    "xray_config_sha256": current_proof["xray_config_sha256"],
                    "mihomo_config_sha256": current_proof["mihomo_config_sha256"],
                    "mihomo_fingerprint_hash": current_proof["mihomo_fingerprint_hash"],
                })
                runtime._atomic_write_private_checkpoint(
                    checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
                )

            proof, proof_error = collect_current_proof()
            if proof is None:
                return {"ok": False, "status": "blocked", "reason": proof_error or "native_proof_incomplete",
                        "last_good_retained": True}
            # Keep this checkpoint resumable across the marker-write crash
            # window. A resume always gathers fresh proof before receipt/promotion.
            record_proof_complete(proof)

            # Close the missing-marker crash window by publishing a pending
            # generation only after proof, under the same immediate SQLite
            # transaction that verifies every durable source and selection
            # fence. Existing verified exact-generation retries do not bump it.
            if state.get("status") == "verified":
                verified_fences = runtime._AdmissionFenceView(
                    proof_only_source_fingerprint=source_fingerprint,
                    proof_only_core_runtime_fingerprint=str(proof["core_runtime_fingerprint"]),
                    proof_only_selection_revision=int(proof["selection_revision"]),
                    proof_only_selection_decision_id=proof.get("selection_decision_id"),
                    proof_only_selection_snapshot=proof["selection_snapshot"],
                    proof_only_routing_snapshot=proof["routing_snapshot"],
                    proof_only_xray_incarnation=str(proof["xray_runtime_incarnation"]),
                    proof_only_mihomo_incarnation=str(proof["mihomo_runtime_incarnation"]),
                    proof_only_xray_config_sha256=str(proof["xray_config_sha256"]),
                    proof_only_mihomo_config_sha256=str(proof["mihomo_config_sha256"]),
                    proof_only_mihomo_fingerprint_hash=str(proof["mihomo_fingerprint_hash"]),
                    proof_only_core_manifest_hash=str(proof["core_dataplane_proof"]["manifest_hash"]),
                    proof_only_core_apply_id=str(proof["core_dataplane_proof"]["apply_id"]),
                    proof_only_core_enforcement_level=str(proof["core_dataplane_proof"]["enforcement_level"]),
                    proof_only_core_live_mode=str(proof["core_dataplane_proof"]["live_global_mode"]),
                )
                if (
                    not runtime._generation_admission_runtime_fences_match(verified_fences)
                    or not _generation_admission_durable_fences_match(
                        expected_digest=expected_digest, expected_source=source_fingerprint,
                        selection_revision=int(proof["selection_revision"]),
                        selection_decision_id=proof.get("selection_decision_id"),
                        expected_status="verified", expected_revision=int(state["candidate_revision"]),
                        expected_core_runtime_fingerprint=str(proof["core_runtime_fingerprint"]),
                    )
                ):
                    return {"ok": False, "status": "blocked", "reason": "generation_admission_fence_changed",
                            "last_good_retained": True}
            if state.get("status") == "unknown":
                with runtime.db_session() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    current_digest, current_count = _subscription_inventory_digest(connection)
                    current_marker = connection.execute(
                        "SELECT 1 FROM settings WHERE key=?", (SUBSCRIPTION_NATIVE_GENERATION_KEY,),
                    ).fetchone()
                    current_selection = read_selection_fence(connection)
                    if (
                        current_marker is not None or current_digest != expected_digest or current_count <= 0
                        or runtime._generation_admission_source_fingerprint(connection) != source_fingerprint
                        or current_selection.get("revision") != selection.get("revision")
                        or current_selection.get("decision_id") != selection.get("decision_id")
                    ):
                        return {"ok": False, "status": "blocked", "reason": "generation_admission_fence_changed",
                                "last_good_retained": True}
                    _write_subscription_inventory_candidate(connection, force_pending=True)
                    current = _read_subscription_native_generation(connection)
                    if current.get("status") != "pending" or current.get("candidate_digest") != expected_digest:
                        return {"ok": False, "status": "blocked", "reason": "pending_generation_publish_failed",
                                "last_good_retained": True}
                    if current.get("candidate_revision") != checkpoint.get("candidate_revision"):
                        checkpoint["candidate_revision"] = current.get("candidate_revision")
                        runtime._atomic_write_private_checkpoint(
                            checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
                        )
                    # Subsequent capability/receipt work belongs to the
                    # pending generation, not the stale pre-marker snapshot.
                    state = current
                # Publishing the generation marker changes Mihomo's input
                # fingerprint. Re-prove that exact pending generation before
                # writing a receipt, so promotion consumes the same fence.
                proof, proof_error = collect_current_proof()
                if proof is None:
                    return {"ok": False, "status": "blocked", "reason": proof_error or "native_proof_incomplete",
                            "last_good_retained": True}
                record_proof_complete(proof)
            admission = _claim_subscription_inventory_admission(
                allow_verified_proof_refresh=state.get("status") == "verified",
                expected_digest=expected_digest,
                expected_revision=checkpoint.get("candidate_revision"),
            )
            if admission is None:
                return {"ok": False, "status": "blocked", "reason": "inventory_generation_admission_missing",
                        "last_good_retained": True}
            from dataclasses import replace
            admission = replace(
                admission,
                proof_only_source_fingerprint=source_fingerprint,
                proof_only_core_runtime_fingerprint=str(proof["core_runtime_fingerprint"]),
                proof_only_selection_revision=int(proof["selection_revision"]),
                proof_only_selection_decision_id=proof.get("selection_decision_id"),
                proof_only_selection_snapshot=proof["selection_snapshot"],
                proof_only_routing_snapshot=proof["routing_snapshot"],
                proof_only_xray_incarnation=str(proof["xray_runtime_incarnation"]),
                proof_only_mihomo_incarnation=str(proof["mihomo_runtime_incarnation"]),
                proof_only_xray_config_sha256=str(proof["xray_config_sha256"]),
                proof_only_mihomo_config_sha256=str(proof["mihomo_config_sha256"]),
                proof_only_mihomo_fingerprint_hash=str(proof["mihomo_fingerprint_hash"]),
                proof_only_core_manifest_hash=str(proof["core_dataplane_proof"]["manifest_hash"]),
                proof_only_core_apply_id=str(proof["core_dataplane_proof"]["apply_id"]),
                proof_only_core_enforcement_level=str(proof["core_dataplane_proof"]["enforcement_level"]),
                proof_only_core_live_mode=str(proof["core_dataplane_proof"]["live_global_mode"]),
            )
            if not _publish_generation_admission_mihomo_receipt(proof, str(checkpoint["operation_id"])):
                return {"ok": False, "status": "blocked", "reason": "native_receipt_unverified",
                        "last_good_retained": True}
            if state.get("status") == "verified" and not require_native_proof:
                # Preserve the established verified inventory reproof contract:
                # this owner refreshes the Mihomo receipt and closes its
                # checkpoint, but does not require or rewrite the newer full
                # Native Generation proof tuple. Operators can explicitly opt
                # into that stronger persisted-proof refresh when needed.
                checkpoint["phase"] = "verified"
                runtime._atomic_write_private_checkpoint(
                    checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
                )
                checkpoint_path.unlink(missing_ok=True)
                runtime._fsync_directory(checkpoint_path.parent)
                return {"ok": True, "status": "verified", "digest": expected_digest,
                        "revision": state.get("candidate_revision"), "already_admitted": True,
                        "proof_receipt_written": True}
            promoted = _promote_subscription_inventory_generation(admission)
            if not promoted.get("ok"):
                return {"ok": False, "status": "blocked", "reason": promoted.get("reason") or "inventory_promotion_failed",
                        "last_good_retained": True,
                        **({"native_proof_reason": promoted["native_proof_reason"]}
                           if isinstance(promoted.get("native_proof_reason"), str) else {})}
            checkpoint["phase"] = "verified"
            runtime._atomic_write_private_checkpoint(
                checkpoint_path, json.dumps(checkpoint, sort_keys=True, separators=(",", ":")),
            )
            checkpoint_path.unlink(missing_ok=True)
            runtime._fsync_directory(checkpoint_path.parent)
            return {"ok": True, "status": "verified", "digest": expected_digest,
                    "revision": promoted.get("revision", admission.revision),
                    "already_admitted": promoted.get("already_promoted") is True,
                    "proof_receipt_written": True}
    except Exception as exc:
        name = type(exc).__name__
        safe_name = name if name.isascii() and name.isalnum() and name.endswith(("Error", "Exception")) else "admission_error"
        return {"ok": False, "status": "blocked", "reason": safe_name,
                "last_good_retained": True}


def inspect_subscription_inventory_admission(*, require_native_proof: bool = False) -> dict[str, Any]:
    """Return a read-only operator plan without native reads or state writes."""
    try:
        from fwrouter_api.db.connection import get_db_path
        from fwrouter_api.services.subscription import (
            SUBSCRIPTION_NATIVE_GENERATION_KEY, _read_subscription_native_generation,
            _subscription_inventory_digest,
        )
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        from fwrouter_api.adapters.xray_common import _default_xray_config_path
        checkpoint_path = Path(_default_xray_config_path()).parent / ".generation" / "generation-checkpoint.json"
        db_path = get_db_path().resolve(strict=True)
        readonly_uri = db_path.as_uri() + "?mode=ro"
        connection = sqlite3.connect(readonly_uri, uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        try:
            digest, count = _subscription_inventory_digest(connection)
            generation = _read_subscription_native_generation(connection)
            marker = connection.execute(
                "SELECT 1 FROM settings WHERE key=?", (SUBSCRIPTION_NATIVE_GENERATION_KEY,),
            ).fetchone()
            source_fingerprint = runtime._generation_admission_source_fingerprint(connection)
            selection = read_selection_fence(connection)
            core_unavailable = runtime._generation_admission_core_unavailable_reason(connection)
        finally:
            connection.close()
        checkpoint_entry_exists = checkpoint_path.exists() or checkpoint_path.is_symlink()
        checkpoint = runtime._generation_admission_checkpoint_payload(checkpoint_path) if checkpoint_entry_exists else None
        if checkpoint_entry_exists and checkpoint is None:
            checkpoint_mode, checkpoint_phase = "unknown", "unknown"
        else:
            checkpoint_mode = checkpoint.get("operation_mode") if checkpoint else None
            checkpoint_phase = checkpoint.get("phase") if checkpoint else None
        action, reason = "blocked", None
        if not count or digest != generation.get("inventory_digest"):
            reason = "inventory_digest_unavailable_or_mismatched"
        elif core_unavailable is not None:
            reason = core_unavailable
        elif checkpoint_entry_exists and checkpoint is None:
            reason = "checkpoint_unverifiable"
        elif checkpoint is not None:
            checkpoint_requires_native_proof = checkpoint.get("require_native_proof", False)
            if type(checkpoint_requires_native_proof) is not bool:
                reason = "checkpoint_unverifiable"
            elif checkpoint_requires_native_proof is not require_native_proof:
                reason = "checkpoint_proof_requirement_mismatch"
            elif checkpoint.get("candidate_digest") != digest:
                reason = "checkpoint_inventory_mismatch"
            elif checkpoint.get("source_fingerprint") != source_fingerprint:
                if _stale_proof_checkpoint_can_rebase(
                    checkpoint, generation, digest=digest, selection=selection,
                    require_native_proof=require_native_proof,
                ):
                    action = "reprove_verified"
                else:
                    reason = "generation_admission_fence_changed"
            elif (checkpoint.get("selection_revision") != selection.get("revision")
                  or checkpoint.get("selection_decision_id") != selection.get("decision_id")):
                reason = "selection_fence_changed"
            elif generation.get("status") == "unknown" and marker is None:
                if (checkpoint.get("candidate_revision") == 1
                        and generation.get("reason") == "verified_generation_missing"
                        and checkpoint.get("phase") != "verified"):
                    action = "resume_proof_only"
                else:
                    reason = "checkpoint_generation_state_mismatch"
            elif generation.get("status") == "pending" and (
                generation.get("candidate_digest") == digest
                and generation.get("candidate_revision") == checkpoint.get("candidate_revision")
                and checkpoint.get("phase") in {"proof_complete", "verified"}
            ):
                action = "resume_proof_only"
            elif generation.get("status") == "verified" and (
                generation.get("candidate_digest") == digest
                and generation.get("verified_digest") == digest
                and generation.get("candidate_revision") == checkpoint.get("candidate_revision")
                and generation.get("verified_revision") == checkpoint.get("candidate_revision")
            ):
                action = "reprove_verified"
            else:
                reason = "checkpoint_generation_state_mismatch"
        elif marker is None and generation.get("status") == "unknown" and (
            generation.get("reason") == "verified_generation_missing"
        ):
            action = "fresh_admission"
        elif marker is not None and generation.get("status") == "verified" and (
            generation.get("candidate_digest") == digest
            and generation.get("verified_digest") == digest
            and type(generation.get("candidate_revision")) is int
            and generation.get("candidate_revision") == generation.get("verified_revision")
        ):
            action = "reprove_verified"
        else:
            reason = "generation_marker_not_admissible"
        if require_native_proof and action != "reprove_verified":
            if reason is None and generation.get("status") != "verified":
                reason = "native_proof_refresh_requires_verified_generation"
            action = "blocked"
        eligible = action != "blocked"
        return {
            "ok": True, "status": "plan", "eligible": eligible,
            "action": action, "reason": reason, "native_proof_required": True,
            "native_generation_proof_refresh": require_native_proof,
            "inventory_digest": digest, "inventory_count": count,
            "generation_status": generation.get("status"),
            "generation_reason": generation.get("reason"),
            "checkpoint_mode": checkpoint_mode, "checkpoint_phase": checkpoint_phase,
            "source_fingerprint": source_fingerprint,
        }
    except Exception as exc:
        name = type(exc).__name__
        safe_name = name if name.isascii() and name.isalnum() and name.endswith(("Error", "Exception")) else "inspection_error"
        return {"ok": False, "status": "unavailable", "reason": safe_name}

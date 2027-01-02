from __future__ import annotations

import hashlib
import json
import os as os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.artifacts import atomic_write_json
from fwrouter_api.services.mihomo_config_yaml import hash_mihomo_yaml_file
from fwrouter_api.services.mihomo_config_paths import (
    _resolved_applied_manifest_path,
    _resolved_base_config_path,
    _resolved_candidate_config_path,
    _resolved_contours_path,
)

FINGERPRINT_VERSION = 3
UDP_POLICY_RECEIPT_VERSION = 1
STATE_FILE_NAME = "reconcile-state.json"
CANDIDATE_PROVENANCE_FILE_NAME = "config.next.provenance.json"


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _file_hash(path: str | Path) -> str | None:
    file_path = Path(path)
    if not file_path.exists() or not file_path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _state_path() -> Path:
    return Path(_resolved_candidate_config_path()).with_name(STATE_FILE_NAME)


def _candidate_provenance_path() -> Path:
    return Path(_resolved_candidate_config_path()).with_name(CANDIDATE_PROVENANCE_FILE_NAME)


def record_candidate_provenance(*, candidate_path: str | Path, fingerprint: dict[str, Any]) -> bool:
    """Record bounded, non-secret provenance for the generated default candidate."""
    candidate = Path(candidate_path)
    if candidate.resolve(strict=False) != Path(_resolved_candidate_config_path()).resolve(strict=False):
        return False
    fingerprint_hash = fingerprint.get("hash") if isinstance(fingerprint, dict) else None
    candidate_hash = _file_hash(candidate)
    if not isinstance(fingerprint_hash, str) or len(fingerprint_hash) != 64 or not candidate_hash:
        _candidate_provenance_path().unlink(missing_ok=True)
        return False
    try:
        atomic_write_json(_candidate_provenance_path(), {
            "schema": 1,
            "candidate_sha256": candidate_hash,
            "input_fingerprint_hash": fingerprint_hash,
        })
        return True
    except OSError:
        return False


def candidate_provenance_matches(
    *, expected_fingerprint_hash: str, candidate_bytes: bytes | None = None,
) -> bool:
    """Verify the exact candidate bytes were generated from the expected inputs."""
    try:
        value = json.loads(_candidate_provenance_path().read_text(encoding="utf-8"))
        return bool(
            isinstance(value, dict)
            and type(value.get("schema")) is int
            and value.get("schema") == 1
            and value.get("input_fingerprint_hash") == expected_fingerprint_hash
            and isinstance(value.get("candidate_sha256"), str)
            and value.get("candidate_sha256") == (
                hashlib.sha256(candidate_bytes).hexdigest()
                if candidate_bytes is not None else _file_hash(_resolved_candidate_config_path())
            )
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _load_state() -> dict[str, Any] | None:
    path = _state_path()
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _query_rows(sql: str) -> list[dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(sql).fetchall()
    return [dict(row) for row in rows]


def _table_fingerprint() -> dict[str, Any]:
    return {
        "servers": _query_rows(
            """
            SELECT server_id, server_name, provider_name, country_code, region,
                   raw_json, inventory_state
            FROM servers
            ORDER BY server_id
            """
        ),
        "server_preferences": _query_rows(
            """
            SELECT server_id, vpn_auto, vpn_auto_priority, vpn_auto_priority_origin,
                   global_list, remembered_until, manually_deleted_at
            FROM server_preferences
            ORDER BY server_id
            """
        ),
        "vpn_auto_exclusive": _query_rows(
            """
            SELECT CASE WHEN json_valid(value_json)
                        THEN json_extract(value_json, '$.source_ref') ELSE NULL END AS source_ref
            FROM settings
            WHERE key = 'vpn_auto_exclusive_source_ref'
            """
        ),
        # The verified inventory digest is a durable input to every native
        # projection. Bind the existing native receipt to it without exposing
        # inventory contents or changing the receipt's ownership model.
        "subscription_inventory_generation": _query_rows(
            """SELECT CASE WHEN json_valid(value_json)
                            THEN json_extract(value_json, '$.candidate_digest') ELSE NULL END AS digest
               FROM settings
               WHERE key = 'subscriptions.native_generation.v1'"""
        ),
        "server_custom_https_proxy": _query_rows(
            """
            SELECT server_id, host, port, username, password, tls, sni,
                   skip_cert_verify, path, proxy_type
            FROM server_custom_https_proxy
            ORDER BY server_id
            """
        ),
        "subject_routes": _query_rows(
            """
            SELECT s.subject_id, s.subject_type, s.is_active, s.is_deleted,
                   l.ip_address AS lan_ip,
                   json_extract(s.metadata_json, '$.detail.provider_ip') AS external_provider_ip,
                   json_extract(s.metadata_json, '$.detail.ip_address') AS external_ip,
                   json_extract(s.metadata_json, '$.detail.provider_ip') AS legacy_external_ip,
                   d.ip_address AS docker_ip,
                   o.selected_server_id,
                   o.selected_target_kind,
                   o.selected_until
            FROM subjects AS s
            LEFT JOIN subject_lan AS l ON l.subject_id = s.subject_id
            LEFT JOIN subject_docker AS d ON d.subject_id = s.subject_id
            LEFT JOIN subject_server_overrides AS o ON o.subject_id = s.subject_id
            WHERE EXISTS (
                      SELECT 1
                      FROM subject_server_overrides AS server_override
                      WHERE server_override.subject_id = s.subject_id
                  )
               OR EXISTS (
                      SELECT 1
                      FROM subject_user_overrides AS user_override
                      WHERE user_override.subject_id = s.subject_id
                  )
               OR s.implementation_kind = 'xray'
               OR s.subject_role = 'vless_client'
            ORDER BY s.subject_id
            """
        ),
        "subject_user_overrides": _query_rows(
            """
            SELECT subject_id, override_mode, override_until
            FROM subject_user_overrides
            ORDER BY subject_id
            """
        ),
        "explicit_external_clients": _query_rows(
            """
            SELECT
                subject_id,
                implementation_kind,
                json_extract(metadata_json, '$.detail.client_id') AS client_id,
                json_extract(metadata_json, '$.detail.client_uuid') AS client_uuid,
                json_extract(metadata_json, '$.detail.email') AS email,
                json_extract(metadata_json, '$.detail.subscription_path') AS subscription_path,
                json_extract(metadata_json, '$.detail.enabled') AS enabled
            FROM subjects
            WHERE subject_role = 'vless_client'
               OR implementation_kind = 'xray'
            ORDER BY subject_id
            """
        ),
        "routing_global_state": _query_rows(
            """
            SELECT id, desired_mode, applied_mode, selective_default, server_mode,
                   desired_fixed_server_id, applied_fixed_server_id, fixed_server_until
            FROM routing_global_state
            ORDER BY id
            """
        ),
        "rules_state": _query_rows(
            """
            SELECT id, selective_default, effective_json_path, metadata_path
            FROM rules_state
            ORDER BY id
            """
        ),
        "modules": _query_rows(
            """
            SELECT module_name, desired_state, runtime_state, apply_state,
                   lifecycle_mode
            FROM modules
            WHERE module_name IN ('vpn', 'xray')
            ORDER BY module_name
            """
        ),
    }


def _input_files_fingerprint() -> dict[str, Any]:
    paths = get_settings().paths
    effective_rules_path = paths.generated_dir / "rules" / "effective-rules.json"
    last_good_effective_rules_path = paths.state_dir / "last-good" / "rules" / "effective-rules.json"
    return {
        "effective_rules": _file_hash(effective_rules_path),
        "last_good_effective_rules": _file_hash(last_good_effective_rules_path),
        "applied_manifest": _file_hash(_resolved_applied_manifest_path()),
        "contours": _file_hash(_resolved_contours_path()),
    }


def _source_fingerprint() -> dict[str, Any]:
    service_dir = Path(__file__).resolve().parent
    files = [
        "mihomo_config.py",
        "mihomo_config_yaml.py",
        "mihomo_config_inbounds.py",
        "mihomo_config_paths.py",
        "mihomo_config_validation.py",
        "mihomo_reconcile.py",
        "mihomo_reconcile_fingerprint.py",
        "xray_bindings.py",
        "xray_handoff.py",
        "xray_subscription_service.py",
        "xray_admission_config_proof.py",
        "xray_inventory_admission.py",
        "xray_identity_migration.py",
        "xray_generation_checkpoint.py",
        "xray_generation_fingerprint.py",
        "xray_profile_planning.py",
        "xray_generation_observation.py",
        "core_native_proof.py",
        "xray_generation_views.py",
        "xray_generation_staging.py",
        "module_attribute_aliases.py",
        "artifacts.py",
    ]
    fingerprints = {name: _file_hash(service_dir / name) for name in files}
    # The facades can remain unchanged when an optional implementation is
    # updated or removed. Bind receipts to the actual adapter source as well.
    for name in (
        "managed_components.py", "container_identity.py",
        "mihomo.py", "mihomo_common.py", "mihomo_http.py",
        "xray.py", "xray_common.py", "xray_real.py",
    ):
        fingerprints[f"adapters/{name}"] = _file_hash(service_dir.parent / "adapters" / name)
    return fingerprints


def current_mihomo_input_fingerprint(routing: dict[str, Any] | None = None) -> dict[str, Any]:
    routing_projection = dict(routing) if isinstance(routing, dict) else None
    if routing_projection is not None:
        # Core's current vpn-auto selection is enforced by the independent
        # selection revision fence. It does not alter Mihomo's generated
        # structure; intent and fixed-server fields remain fingerprinted.
        routing_projection.pop("active_auto_server_id", None)
    payload = {
        "version": FINGERPRINT_VERSION,
        "routing": routing_projection,
        "tables": _table_fingerprint(),
        "files": _input_files_fingerprint(),
        "source": _source_fingerprint(),
    }
    return {
        "version": FINGERPRINT_VERSION,
        "hash": _json_hash(payload),
        "payload": payload,
    }


def mihomo_input_fingerprint_profiles(
    routing: dict[str, Any] | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Derive only routing profiles used by existing receipt producers.

    Tables, source files and generated-input hashes are captured once. The
    proof-only generation owner captures ten durable routing fields, and the
    ordinary fixed-generation owner captures its established eight-field
    projection. Ordinary reconciliation uses its full routing argument or
    ``None``. No arbitrary subset is accepted.
    """
    base = current_mihomo_input_fingerprint(routing)
    payload = base.get("payload")
    if not isinstance(payload, dict):
        return []
    current_routing = payload.get("routing")
    profiles: list[tuple[str, Any]] = [("ordinary_full", current_routing)]
    if isinstance(routing, dict):
        generation_fields = (
            "server_mode", "desired_fixed_server_id", "applied_fixed_server_id",
            "fixed_server_until", "active_auto_server_id", "desired_mode",
            "applied_mode", "selective_default", "apply_state", "updated_at",
        )
        fixed_fields = (
            "desired_mode", "applied_mode", "selective_default", "server_mode",
            "desired_fixed_server_id", "applied_fixed_server_id", "fixed_server_until", "apply_state",
        )
        if all(key in routing for key in generation_fields):
            profiles.append(("proof_only_generation", {key: routing[key] for key in generation_fields}))
        if all(key in routing for key in fixed_fields):
            profiles.append(("fixed_generation", {key: routing[key] for key in fixed_fields}))
    profiles.append(("ordinary_none", None))

    result: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for name, profile_routing in profiles:
        if isinstance(profile_routing, dict):
            profile_routing = dict(profile_routing)
            # Preserve the established current-input rule: selection identity
            # is fenced separately and is not Mihomo generated structure.
            profile_routing.pop("active_auto_server_id", None)
        profile_payload = dict(payload)
        profile_payload["routing"] = profile_routing
        fingerprint = {
            "version": base.get("version"),
            "hash": _json_hash(profile_payload),
            "payload": profile_payload,
        }
        payload_identity = json.dumps(profile_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if payload_identity in seen:
            continue
        seen.add(payload_identity)
        result.append((name, fingerprint))
    return result


def fingerprint_category_hashes(fingerprint: dict[str, Any] | None) -> dict[str, str]:
    """Return safe hashes for fingerprint subcategories, never their raw values."""
    payload = fingerprint.get("payload") if isinstance(fingerprint, dict) else None
    if not isinstance(payload, dict):
        return {}
    hashes: dict[str, str] = {}
    for category, value in sorted(payload.items(), key=lambda item: str(item[0])):
        category_name = str(category)
        if isinstance(value, dict):
            for subcategory, subvalue in sorted(value.items(), key=lambda item: str(item[0])):
                hashes[f"{category_name}.{subcategory}"] = _json_hash(subvalue)
        else:
            hashes[category_name] = _json_hash(value)
    return hashes


def active_config_hash() -> str | None:
    try:
        return hash_mihomo_yaml_file(_resolved_base_config_path())
    except (OSError, ValueError):
        return None


def mihomo_input_unchanged(fingerprint: dict[str, Any]) -> bool:
    state = _load_state()
    if not isinstance(state, dict):
        return False
    if state.get("fingerprint_hash") != fingerprint.get("hash"):
        return False
    active_hash = active_config_hash()
    if not active_hash:
        return False
    if state.get("active_config_hash") != active_hash:
        return False
    return _receipt_runtime_matches(state)


def matching_mihomo_input_fingerprint(
    fingerprints: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return the matched fingerprint and the exact stable owner receipt.

    Some established owners fingerprint a full API routing projection, while
    generation owners fingerprint their narrower durable snapshot (or no
    explicit routing argument). The receipt stores the complete fingerprint
    hash, so accept only an exact match to a caller-supplied, finite set of
    supported profiles. Unknown and ambiguous inputs remain unproven.
    """
    state = _load_state()
    if not isinstance(state, dict) or state.get("version") != FINGERPRINT_VERSION:
        return None
    receipt_hash = state.get("fingerprint_hash")
    matches: dict[str, dict[str, Any]] = {}
    for fingerprint in fingerprints:
        payload = fingerprint.get("payload") if isinstance(fingerprint, dict) else None
        if (
            not isinstance(fingerprint, dict)
            or fingerprint.get("version") != FINGERPRINT_VERSION
            or not isinstance(payload, dict)
            or fingerprint.get("hash") != _json_hash(payload)
            or fingerprint.get("hash") != receipt_hash
        ):
            continue
        payload_identity = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        matches[payload_identity] = fingerprint
    if len(matches) != 1:
        return None
    if not mihomo_input_receipt_snapshot_matches(state):
        return None
    return next(iter(matches.values())), state


def mihomo_input_receipt_snapshot_matches(receipt: dict[str, Any]) -> bool:
    """Check that one exact receipt, config hash, and runtime remain current."""
    if not isinstance(receipt, dict) or receipt.get("version") != FINGERPRINT_VERSION:
        return False
    state_before = _load_state()
    active_before = active_config_hash()
    runtime_before = _current_runtime_incarnation()
    if (
        state_before != receipt
        or not active_before
        or active_before != receipt.get("active_config_hash")
        or not runtime_before
        or runtime_before != receipt.get("runtime_incarnation")
        or not _receipt_runtime_matches(receipt)
    ):
        return False
    state_after = _load_state()
    active_after = active_config_hash()
    runtime_after = _current_runtime_incarnation()
    return bool(
        state_after == state_before == receipt
        and active_after == active_before == receipt.get("active_config_hash")
        and runtime_after == runtime_before == receipt.get("runtime_incarnation")
        and _receipt_runtime_matches(state_after)
    )


def _current_runtime_incarnation() -> str | None:
    try:
        from fwrouter_api.services.mihomo_runtime import get_mihomo_runtime_incarnation

        value = get_mihomo_runtime_incarnation()
    except Exception:
        return None
    return str(value).strip() if value else None


def _receipt_runtime_matches(state: dict[str, Any]) -> bool:
    incarnation = _current_runtime_incarnation()
    return bool(
        incarnation
        and state.get("runtime_incarnation") == incarnation
        and state.get("udp_policy_version") == UDP_POLICY_RECEIPT_VERSION
    )


def mihomo_udp_policy_receipt_matches(receipt_state: dict[str, Any] | None = None) -> bool:
    """Confirm the active config hash and runtime are the reconciled instance."""
    state = receipt_state if isinstance(receipt_state, dict) else _load_state()
    active_hash = active_config_hash()
    return bool(
        isinstance(state, dict)
        and active_hash
        and state.get("active_config_hash") == active_hash
        and _receipt_runtime_matches(state)
        and state.get("native_top_level_rules_match") is True
        and state.get("native_selector_membership_match") is True
        and state.get("subrule_config_guard_match") is True
    )


def write_mihomo_reconcile_fingerprint_state(
    *,
    fingerprint: dict[str, Any],
    result: dict[str, Any],
    native_proof: dict[str, Any] | None = None,
    expected_active_hash: str | None = None,
    expected_runtime_incarnation: str | None = None,
) -> bool:
    active_hash = active_config_hash()
    incarnation = _current_runtime_incarnation()
    if (
        not active_hash
        or not incarnation
        or active_hash != expected_active_hash
        or incarnation != expected_runtime_incarnation
        or not isinstance(native_proof, dict)
        or native_proof.get("native_top_level_rules_match") is not True
        or native_proof.get("selector_membership_matches") is not True
        or native_proof.get("guarded_rules_match") is not True
    ):
        return False
    data = {
        "version": FINGERPRINT_VERSION,
        "fingerprint_hash": fingerprint.get("hash"),
        "active_config_hash": active_hash,
        "runtime_incarnation": incarnation,
        "udp_policy_version": UDP_POLICY_RECEIPT_VERSION,
        "native_top_level_rules_match": True,
        "native_selector_membership_match": True,
        "subrule_config_guard_match": True,
        "candidate_config_hash": _file_hash(_resolved_candidate_config_path()),
        "updated_at": _utc_timestamp(),
        "reconcile_reason": result.get("reconcile_reason"),
        "reconcile_action": result.get("reconcile_action"),
    }
    atomic_write_json(_state_path(), data)
    # A pre-publication health probe may have cached policy_installed=False
    # before this native proof and receipt existed. Invalidate derived runtime
    # summaries only after the receipt is durable so they cannot report that
    # stale state as the result of a successfully verified generation.
    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    clear_live_probe_cache()
    return True

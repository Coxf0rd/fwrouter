from __future__ import annotations

from typing import Any

from fwrouter_api.services.core_bypass import get_core_bypass_state
from fwrouter_api.services.dataplane_global import build_global_preflight
from fwrouter_api.services.dataplane_status import (
    DATAPLANE_CAPABILITY_NFT_OWNED_TABLE,
    ENFORCEMENT_LEVEL_OWNED_TABLE_READY,
    build_bypass_runtime_enforcement,
    build_runtime_enforcement_state,
)
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.events import classify_event
from fwrouter_api.services.logs import publish_committed_operational_event, write_operational_log_in_connection
from fwrouter_api.services.scoped_egress import build_scoped_subject_runtime
from fwrouter_api.services.servers import get_routing_global_state
from fwrouter_api.services.subject_taxonomy import (
    UI_ACTIVE_SUBJECT_TYPES,
    is_explicit_external_client_subject_type,
    subject_follows_global_mode,
)
from fwrouter_api.services.subject_server_override_codec import project_row
from fwrouter_api.services.subjects import get_subject, list_subjects


USER_OVERRIDE_TTL_DAYS = 7
ADMIN_MODES_BY_SUBJECT_TYPE = {
    "lan": {"global", "direct", "selective", "vpn", "disabled"},
    "external_network_client": {"global", "direct", "selective", "vpn", "disabled"},
    "tailscale": {"global", "direct", "selective", "vpn", "disabled"},
    "tailscale_node": {"global", "direct", "selective", "vpn", "disabled"},
    "explicit_external_client": {"enabled", "direct", "selective", "vpn", "disabled"},
    "xray": {"enabled", "direct", "selective", "vpn", "disabled"},
    "host": {"direct", "vpn", "disabled"},
    "docker": {"direct", "vpn", "disabled"},
    "fwrouter": {"direct"},
}
USER_MODES = {"direct", "selective", "vpn"}
_OVERRIDE_NOT_PROVIDED = object()


def _routing_snapshot() -> dict[str, Any]:
    return get_routing_global_state() or {
        "desired_mode": "direct",
        "applied_mode": None,
        "selective_default": "direct",
        "server_mode": "auto",
        "desired_fixed_server_id": None,
        "applied_fixed_server_id": None,
        "fixed_server_until": None,
        "active_auto_server_id": None,
        "apply_state": "pending",
        "error_code": None,
        "error_message": None,
        "updated_at": None,
    }


def get_routing_snapshot() -> dict[str, Any]:
    """Return current committed routing snapshot for effective-state builders."""

    return _routing_snapshot()


def _default_subject_runtime_enforcement(
    *,
    routing: dict[str, Any],
    bypass_state: dict[str, Any],
) -> dict[str, Any]:
    preflight = build_global_preflight(
        routing=routing,
        require_runtime_verify=False,
    )
    if bool(bypass_state.get("enabled")):
        return build_bypass_runtime_enforcement(preflight=preflight)
    return {
        "dataplane_capability": DATAPLANE_CAPABILITY_NFT_OWNED_TABLE,
        "capability": DATAPLANE_CAPABILITY_NFT_OWNED_TABLE,
        "enforcement_level": ENFORCEMENT_LEVEL_OWNED_TABLE_READY,
        "traffic_enforcement_guaranteed": False,
        "supported_modes": {
            "direct": bool(preflight["can_enforce_global_direct"]),
            "selective": bool(preflight["can_enforce_global_selective"]),
            "vpn": bool(preflight["can_enforce_global_vpn"]),
        },
        "missing_runtime_requirements": list(preflight["missing"]),
        "profile": preflight["profile"],
        "bypass_active": False,
    }


def resolve_selective_default(routing: dict[str, Any]) -> str:
    """Return the capture fallback for selective mode.

    This is a capture-decision fallback only. It does not select a VPN server.
    """

    return str(routing.get("selective_default") or "direct")


def _load_active_user_override(subject_id: str) -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                subject_id,
                override_mode,
                override_until,
                created_by,
                updated_at
            FROM subject_user_overrides
            WHERE subject_id = ?
              AND override_mode IS NOT NULL
              AND override_until > CURRENT_TIMESTAMP
            """,
            (subject_id,),
        ).fetchone()

    return dict(row) if row else None


def _load_active_user_overrides(subject_ids: list[str]) -> dict[str, dict[str, Any]]:
    normalized = [str(subject_id).strip() for subject_id in subject_ids if str(subject_id).strip()]
    if not normalized:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT
                subject_id,
                override_mode,
                override_until,
                created_by,
                updated_at
            FROM subject_user_overrides
            WHERE subject_id IN ({placeholders})
              AND override_mode IS NOT NULL
              AND override_until > CURRENT_TIMESTAMP
            """,
            tuple(normalized),
        ).fetchall()
    return {str(row["subject_id"]): dict(row) for row in rows}


def _load_active_server_override(subject_id: str) -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                subject_id,
                selected_server_id,
                selected_target_kind,
                selected_until,
                apply_state,
                error_code,
                error_message,
                updated_at
            FROM subject_server_overrides
            WHERE subject_id = ?
              AND (selected_target_kind = 'vpn_auto' OR selected_server_id IS NOT NULL)
              AND selected_until > CURRENT_TIMESTAMP
            """,
            (subject_id,),
        ).fetchone()

    return project_row(row)


def _load_active_server_overrides(subject_ids: list[str]) -> dict[str, dict[str, Any]]:
    normalized = [str(subject_id).strip() for subject_id in subject_ids if str(subject_id).strip()]
    if not normalized:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT
                subject_id,
                selected_server_id,
                selected_target_kind,
                selected_until,
                apply_state,
                error_code,
                error_message,
                updated_at
            FROM subject_server_overrides
            WHERE subject_id IN ({placeholders})
              AND (selected_target_kind = 'vpn_auto' OR selected_server_id IS NOT NULL)
              AND selected_until > CURRENT_TIMESTAMP
            """,
            tuple(normalized),
        ).fetchall()
    return {
        str(row["subject_id"]): project_row(row)
        for row in rows
        if project_row(row) is not None
    }


def _xray_effective_mode(
    desired_mode: str,
    *,
    user_override: dict[str, Any] | None,
) -> tuple[str, str]:
    if desired_mode == "disabled":
        return "disabled", "subject"

    if desired_mode == "enabled":
        if user_override is not None:
            return str(user_override["override_mode"]), "user_override"
        return "forced_vpn", "subject_default"

    if desired_mode == "forced_vpn":
        return "forced_vpn", "subject"

    if desired_mode in {"direct", "selective", "vpn"}:
        return desired_mode, "admin_locked"

    return "disabled", "subject"


def resolve_effective_capture_mode(
    subject: dict[str, Any],
    routing: dict[str, Any],
    *,
    user_override: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
) -> tuple[str, str]:
    subject_type = str(subject["subject_type"])
    desired_mode = str(subject["desired_mode"])
    resolved_user_override = (
        user_override
        if user_override is not _OVERRIDE_NOT_PROVIDED
        else _load_active_user_override(subject["subject_id"])
    )

    if subject_follows_global_mode(subject_type):
        if desired_mode == "global":
            if resolved_user_override is not None:
                return str(resolved_user_override["override_mode"]), "user_override"
            return str(routing["desired_mode"]), "global"
        return desired_mode, "admin_locked"

    if is_explicit_external_client_subject_type(subject_type):
        return _xray_effective_mode(desired_mode, user_override=resolved_user_override)

    return desired_mode, "subject"


def _effective_mode_with_override(
    subject: dict[str, Any],
    routing: dict[str, Any],
    *,
    user_override: dict[str, Any] | None | object,
) -> tuple[str, str]:
    subject_type = str(subject["subject_type"])
    if subject_type == "fwrouter":
        return "direct", "architectural_invariant"
    return resolve_effective_capture_mode(subject, routing, user_override=user_override)


def resolve_effective_vpn_target(
    effective_mode: str,
    *,
    subject_type: str | None = None,
    subject_server_override: dict[str, Any] | None,
    routing: dict[str, Any],
    runtime_enforcement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if runtime_enforcement is None:
        runtime_enforcement = build_runtime_enforcement_state()

    if str(subject_type or "") == "fwrouter":
        return {
            "vpn_target_id": None,
            "vpn_target_source": None,
            "selected_server_id": None,
            "selected_server_source": "fwrouter_direct_safe",
        }

    if effective_mode == "disabled":
        return {
            "vpn_target_id": None,
            "vpn_target_source": None,
            "selected_server_id": None,
            "selected_server_source": "disabled",
        }

    if effective_mode == "direct":
        return {
            "vpn_target_id": None,
            "vpn_target_source": None,
            "selected_server_id": None,
            "selected_server_source": "direct",
        }

    if effective_mode == "selective":
        if subject_server_override is not None:
            return {
                "vpn_target_id": str(subject_server_override["selected_server_id"]),
                "vpn_target_source": "subject_override",
                "selected_server_id": subject_server_override["selected_server_id"],
                "selected_server_source": "subject_override",
                "selective_default": resolve_selective_default(routing),
            }

        # Legacy compatibility field: the capture fallback is still reported
        # here, but the real VPN target remains global until traffic is VPN-bound.
        return {
            "vpn_target_id": None,
            "vpn_target_source": None,
            "selected_server_id": None,
            "selected_server_source": resolve_selective_default(routing),
            "selective_default": resolve_selective_default(routing),
        }

    if effective_mode not in {"vpn", "forced_vpn"}:
        return {
            "vpn_target_id": None,
            "vpn_target_source": None,
            "selected_server_id": None,
            "selected_server_source": "unknown",
        }

    if subject_server_override is not None:
        return {
            "vpn_target_id": str(subject_server_override["selected_server_id"]),
            "vpn_target_source": "subject_override",
            "selected_server_id": subject_server_override["selected_server_id"],
            "selected_server_source": "subject_override",
        }

    fixed_server_id = routing["applied_fixed_server_id"] or routing["desired_fixed_server_id"]
    if routing["server_mode"] == "fixed" and fixed_server_id:
        return {
            "vpn_target_id": str(fixed_server_id),
            "vpn_target_source": "global_fixed",
            "selected_server_id": fixed_server_id,
            "selected_server_source": "global_fixed",
        }

    return {
        "vpn_target_id": "vpn-global",
        "vpn_target_source": "vpn_auto",
        "selected_server_id": routing["active_auto_server_id"],
        "selected_server_source": "vpn_auto",
    }


def _effective_binding(
    effective_mode: str,
    *,
    subject_type: str | None = None,
    subject_server_override: dict[str, Any] | None,
    routing: dict[str, Any],
    runtime_enforcement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if runtime_enforcement is None:
        runtime_enforcement = build_runtime_enforcement_state()

    if str(subject_type or "") == "fwrouter":
        return {
            "dataplane_path": "direct",
            **resolve_effective_vpn_target(
                effective_mode,
                subject_type=subject_type,
                subject_server_override=subject_server_override,
                routing=routing,
                runtime_enforcement=runtime_enforcement,
            ),
        }

    if effective_mode == "disabled":
        return {
            "dataplane_path": "blocked",
            **resolve_effective_vpn_target(
                effective_mode,
                subject_type=subject_type,
                subject_server_override=subject_server_override,
                routing=routing,
                runtime_enforcement=runtime_enforcement,
            ),
        }

    if effective_mode == "direct":
        return {
            "dataplane_path": "direct",
            **resolve_effective_vpn_target(
                effective_mode,
                subject_type=subject_type,
                subject_server_override=subject_server_override,
                routing=routing,
                runtime_enforcement=runtime_enforcement,
            ),
        }

    if effective_mode == "selective":
        return {
            "dataplane_path": "selective",
            **resolve_effective_vpn_target(
                effective_mode,
                subject_type=subject_type,
                subject_server_override=subject_server_override,
                routing=routing,
                runtime_enforcement=runtime_enforcement,
            ),
        }

    if effective_mode not in {"vpn", "forced_vpn"}:
        return {
            "dataplane_path": effective_mode,
            **resolve_effective_vpn_target(
                effective_mode,
                subject_type=subject_type,
                subject_server_override=subject_server_override,
                routing=routing,
                runtime_enforcement=runtime_enforcement,
            ),
        }

    return {
        "dataplane_path": "vpn",
        **resolve_effective_vpn_target(
            effective_mode,
            subject_type=subject_type,
            subject_server_override=subject_server_override,
            routing=routing,
            runtime_enforcement=runtime_enforcement,
        ),
    }


def project_emergency_mode(effective_mode: str, mode_source: str, *, emergency: bool) -> tuple[str, str]:
    """Project the temporary policy without changing intent or consulting runtime."""
    if emergency and effective_mode in {"vpn", "forced_vpn", "selective"}:
        return "direct", "emergency_direct"
    return effective_mode, mode_source


def _resolve_subject_policy(
    subject: dict[str, Any],
    *,
    routing_snapshot: dict[str, Any],
    resolved_user_override: dict[str, Any] | None | object,
    resolved_server_override: dict[str, Any] | None | object,
    resolved_runtime_enforcement: dict[str, Any],
    resolved_bypass_state: dict[str, Any],
    emergency: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    effective_mode, mode_source = _effective_mode_with_override(
        subject,
        routing_snapshot,
        user_override=resolved_user_override if isinstance(resolved_user_override, dict) else None,
    )
    binding = _effective_binding(
        effective_mode,
        subject_type=str(subject.get("subject_type") or ""),
        subject_server_override=resolved_server_override if isinstance(resolved_server_override, dict) else None,
        routing=routing_snapshot,
        runtime_enforcement=resolved_runtime_enforcement,
    )
    if emergency is _OVERRIDE_NOT_PROVIDED:
        from fwrouter_api.services.provider_recovery import emergency_override

        emergency = emergency_override()
    bound_mode = effective_mode
    effective_mode, mode_source = project_emergency_mode(bound_mode, mode_source, emergency=bool(emergency))
    if effective_mode != bound_mode:
        binding = _effective_binding(
            effective_mode, subject_type=str(subject.get("subject_type") or ""),
            subject_server_override=None, routing=routing_snapshot,
            runtime_enforcement=resolved_runtime_enforcement,
        )
    scoped_runtime = build_scoped_subject_runtime(
        subject,
        dataplane_path=str(binding["dataplane_path"]),
        global_mode="direct" if emergency else str(routing_snapshot.get("desired_mode") or "direct"),
        selected_server_id=(
            str(binding["selected_server_id"])
            if binding.get("selected_server_id") is not None
            else None
        ),
        selected_server_source=(
            str(binding["selected_server_source"])
            if binding.get("selected_server_source") is not None
            else None
        ),
        vpn_target_id=(
            str(binding["vpn_target_id"])
            if binding.get("vpn_target_id") is not None
            else None
        ),
        vpn_target_source=(
            str(binding["vpn_target_source"])
            if binding.get("vpn_target_source") is not None
            else None
        ),
        server_override=resolved_server_override if isinstance(resolved_server_override, dict) else None,
        vpn_supported=bool(
            (resolved_runtime_enforcement.get("supported_modes") or {}).get("vpn", False)
        ),
        bypass_enabled=bool(resolved_bypass_state.get("enabled")),
    )
    return effective_mode, mode_source, binding, scoped_runtime


def enrich_subject_with_effective_state(
    subject: dict[str, Any],
    *,
    routing: dict[str, Any] | None = None,
    user_override: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
    server_override: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
    runtime_enforcement: dict[str, Any] | None = None,
    bypass_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    routing_snapshot = routing or _routing_snapshot()
    resolved_user_override = (
        user_override
        if user_override is not _OVERRIDE_NOT_PROVIDED
        else _load_active_user_override(subject["subject_id"])
    )
    resolved_server_override = (
        server_override
        if server_override is not _OVERRIDE_NOT_PROVIDED
        else _load_active_server_override(subject["subject_id"])
    )
    resolved_bypass_state = bypass_state or get_core_bypass_state()
    resolved_runtime_enforcement = (
        runtime_enforcement
        if runtime_enforcement is not None
        else _default_subject_runtime_enforcement(
            routing=routing_snapshot,
            bypass_state=resolved_bypass_state,
        )
    )
    effective_mode, mode_source, binding, scoped_runtime = _resolve_subject_policy(
        subject,
        routing_snapshot=routing_snapshot,
        resolved_user_override=resolved_user_override,
        resolved_server_override=resolved_server_override,
        resolved_runtime_enforcement=resolved_runtime_enforcement,
        resolved_bypass_state=resolved_bypass_state,
    )

    enriched = dict(subject)
    enriched["lifecycle"] = {
        "visible_in_ui": bool(subject["is_active"]) and subject["subject_type"] in UI_ACTIVE_SUBJECT_TYPES,
        "known_only": not bool(subject["is_active"]),
    }
    enriched["effective_state"] = {
        "committed_desired_mode": subject["desired_mode"],
        "applied_control_plane_mode": effective_mode,
        "effective_mode": effective_mode,
        "mode_source": mode_source,
        "capture_mode": effective_mode,
        "capture_mode_source": mode_source,
        "dataplane_path": binding["dataplane_path"],
        "selected_server_id": binding.get("selected_server_id"),
        "selected_server_source": binding.get("selected_server_source"),
        "vpn_target_id": binding.get("vpn_target_id"),
        "vpn_target_source": binding.get("vpn_target_source"),
        "selective_default": binding.get("selective_default"),
        "global_routing": routing_snapshot,
        "user_override": resolved_user_override,
        "server_override": resolved_server_override,
        "runtime_enforcement": resolved_runtime_enforcement,
        "scoped_runtime": scoped_runtime,
    }
    return enriched


def _subject_effective_state_summary(
    subject: dict[str, Any],
    *,
    routing: dict[str, Any],
    runtime_enforcement: dict[str, Any],
    bypass_state: dict[str, Any],
    user_override: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
    server_override: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
    emergency: dict[str, Any] | None | object = _OVERRIDE_NOT_PROVIDED,
) -> dict[str, Any]:
    resolved_user_override = (
        user_override
        if user_override is not _OVERRIDE_NOT_PROVIDED
        else _load_active_user_override(subject["subject_id"])
    )
    resolved_server_override = (
        server_override
        if server_override is not _OVERRIDE_NOT_PROVIDED
        else _load_active_server_override(subject["subject_id"])
    )
    effective_mode, mode_source, binding, scoped_runtime = _resolve_subject_policy(
        subject,
        routing_snapshot=routing,
        resolved_user_override=resolved_user_override,
        resolved_server_override=resolved_server_override,
        resolved_runtime_enforcement=runtime_enforcement,
        resolved_bypass_state=bypass_state,
        emergency=emergency,
    )
    return {
        "subject_id": subject["subject_id"],
        "subject_type": subject["subject_type"],
        "display_name": subject.get("display_name"),
        "is_active": bool(subject.get("is_active")),
        "is_deleted": bool(subject.get("is_deleted")),
        "runtime_state": subject.get("runtime_state"),
        "visibility": subject.get("visibility"),
        "effective_state": {
            "effective_mode": effective_mode,
            "mode_source": mode_source,
            "capture_mode": effective_mode,
            "capture_mode_source": mode_source,
            "dataplane_path": binding["dataplane_path"],
            "selected_server_id": binding.get("selected_server_id"),
            "selected_server_source": binding.get("selected_server_source"),
            "vpn_target_id": binding.get("vpn_target_id"),
            "vpn_target_source": binding.get("vpn_target_source"),
            "scoped_runtime": scoped_runtime,
        },
    }


def list_subjects_with_effective_state(
    *,
    subject_type: str | None = None,
    is_active: bool | None = None,
    include_deleted: bool = False,
    limit: int = 100,
    after_subject_id: str | None = None,
    runtime_enforcement: dict[str, Any] | None = None,
    bypass_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    routing = _routing_snapshot()
    resolved_bypass_state = (
        bypass_state
        if bypass_state is not None
        else get_core_bypass_state()
    )
    resolved_runtime_enforcement = (
        runtime_enforcement
        if runtime_enforcement is not None
        else _default_subject_runtime_enforcement(
            routing=routing,
            bypass_state=resolved_bypass_state,
        )
    )
    subjects = list_subjects(
        subject_type=subject_type,
        is_active=is_active,
        include_deleted=include_deleted,
        include_detail=True,
        limit=limit,
        **({"after_subject_id": after_subject_id} if after_subject_id is not None else {}),
    )
    subject_ids = [str(subject["subject_id"]) for subject in subjects]
    user_overrides = _load_active_user_overrides(subject_ids)
    server_overrides = _load_active_server_overrides(subject_ids)
    return [
        enrich_subject_with_effective_state(
            subject,
            routing=routing,
            user_override=user_overrides.get(str(subject["subject_id"])),
            server_override=server_overrides.get(str(subject["subject_id"])),
            runtime_enforcement=resolved_runtime_enforcement,
            bypass_state=resolved_bypass_state,
        )
        for subject in subjects
    ]


def list_subjects_effective_summaries(
    *,
    subject_type: str | None = None,
    is_active: bool | None = None,
    include_deleted: bool = False,
    limit: int = 100,
    runtime_enforcement: dict[str, Any] | None = None,
    bypass_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    routing = _routing_snapshot()
    resolved_bypass_state = (
        bypass_state
        if bypass_state is not None
        else get_core_bypass_state()
    )
    resolved_runtime_enforcement = (
        runtime_enforcement
        if runtime_enforcement is not None
        else _default_subject_runtime_enforcement(
            routing=routing,
            bypass_state=resolved_bypass_state,
        )
    )
    subjects = list_subjects(
        subject_type=subject_type,
        is_active=is_active,
        include_deleted=include_deleted,
        include_detail=True,
        limit=limit,
    )
    if not subjects:
        return []

    from fwrouter_api.services.provider_recovery import emergency_override

    subject_ids = [str(subject["subject_id"]) for subject in subjects]
    user_overrides = _load_active_user_overrides(subject_ids)
    server_overrides = _load_active_server_overrides(subject_ids)
    emergency = emergency_override()
    return [
        _subject_effective_state_summary(
            subject,
            routing=routing,
            runtime_enforcement=resolved_runtime_enforcement,
            bypass_state=resolved_bypass_state,
            emergency=emergency,
            user_override=user_overrides.get(str(subject["subject_id"])),
            server_override=server_overrides.get(str(subject["subject_id"])),
        )
        for subject in subjects
    ]


def get_subject_with_effective_state(subject_id: str) -> dict[str, Any] | None:
    subject = get_subject(subject_id)
    if subject is None:
        return None
    routing = _routing_snapshot()
    bypass_state = get_core_bypass_state()
    return enrich_subject_with_effective_state(
        subject,
        routing=routing,
        runtime_enforcement=_default_subject_runtime_enforcement(
            routing=routing,
            bypass_state=bypass_state,
        ),
        bypass_state=bypass_state,
    )


def _validate_subject_mode(
    subject: dict[str, Any],
    *,
    mode: str,
    actor_scope: str,
) -> dict[str, str] | None:
    subject_type = str(subject["subject_type"])
    if actor_scope == "user":
        if is_explicit_external_client_subject_type(subject_type):
            return {
                "code": "SUBJECT_MODE_FORBIDDEN",
                "message": "User mode changes are not allowed for explicit external client subjects.",
            }
        if subject_type not in ADMIN_MODES_BY_SUBJECT_TYPE:
            return {
                "code": "SUBJECT_TYPE_NOT_SUPPORTED",
                "message": f"User mode control is not supported for subject type: {subject_type}.",
            }
        if not subject_follows_global_mode(subject_type):
            return {
                "code": "SUBJECT_MODE_FORBIDDEN",
                "message": "User mode changes are allowed only for LAN and managed external ingress subjects.",
            }
        if mode not in USER_MODES:
            return {
                "code": "SUBJECT_MODE_INVALID",
                "message": f"User mode must be one of: {', '.join(sorted(USER_MODES))}.",
            }
        if subject.get("desired_mode") != "global":
            return {
                "code": "SUBJECT_MODE_ADMIN_LOCKED",
                "message": "User override is allowed only while admin mode is global.",
            }
        return None

    if (
        is_explicit_external_client_subject_type(subject_type)
        and str(subject.get("implementation_kind") or "").strip().lower() == "xray"
        and mode not in {"vpn", "disabled", "enabled"}
    ):
        return {
            "code": "SUBJECT_MODE_UNSUPPORTED",
            "message": "Explicit Xray clients support only VPN or Disabled mode. Existing Direct mode remains enforced; legacy Selective mode is unsupported and blocked.",
        }
    if subject_type == "fwrouter" and mode != "direct":
        return {
            "code": "FWROUTER_DIRECT_ONLY",
            "message": "FWRouter own traffic is pinned to direct as an architectural invariant. Use a separate technical subject/service contour for any future special-case egress.",
        }
    allowed_modes = ADMIN_MODES_BY_SUBJECT_TYPE.get(subject_type, set())
    if mode not in allowed_modes:
        return {
            "code": "SUBJECT_MODE_INVALID",
            "message": f"Admin mode {mode} is not allowed for subject type {subject_type}. Allowed: {', '.join(sorted(allowed_modes))}.",
        }
    return None


def set_subject_mode(
    subject_id: str,
    mode: str,
    *,
    actor_scope: str = "admin",
    requested_by: str = "api",
) -> dict[str, Any]:
    from fwrouter_api.services.apply_orchestrator import set_subject_mode as run_subject_mode_transaction

    return run_subject_mode_transaction(
        subject_id,
        mode,
        actor_scope=actor_scope,
        requested_by=requested_by,
    )


def expire_subject_overrides(*, dry_run: bool = True) -> dict[str, Any]:
    events = []
    with db_session() as connection:
        connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        cutoff = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        expired_user_rows = connection.execute(
            """
            SELECT subject_id, override_mode, override_until
            FROM subject_user_overrides
            WHERE override_until IS NOT NULL
              AND override_until <= ?
            ORDER BY override_until
            """,
            (cutoff,),
        ).fetchall()
        expired_server_rows = connection.execute(
            """
            SELECT subject_id, selected_server_id, selected_target_kind, selected_until
            FROM subject_server_overrides
            WHERE selected_until IS NOT NULL
              AND selected_until <= ?
            ORDER BY selected_until
            """,
            (cutoff,),
        ).fetchall()

        expired_user_overrides = [dict(row) for row in expired_user_rows]
        expired_server_overrides = [
            project_row(row) for row in expired_server_rows
        ]

        if not dry_run:
            if expired_user_overrides:
                connection.execute(
                    """
                    DELETE FROM subject_user_overrides
                    WHERE override_until IS NOT NULL
                      AND override_until <= ?
                    """,
                    (cutoff,),
                )
            if expired_server_overrides:
                connection.execute(
                    """
                    DELETE FROM subject_server_overrides
                    WHERE selected_until IS NOT NULL
                      AND selected_until <= ?
                    """,
                    (cutoff,),
                )

            for rows, event_type, message in (
                (expired_user_overrides, "subject_user_override_expired", "User override expired and was cleared."),
                (expired_server_overrides, "subject_server_override_expired", "Subject server override expired and was cleared."),
            ):
                for override in rows:
                    events.append(write_operational_log_in_connection(
                        connection, event_type=event_type, subject_id=str(override["subject_id"]),
                        level="info", message=message, details=override, component="fwrouter-api",
                        event_category=classify_event(event_type, details=override),
                    ))

    for published, event in enumerate(events):
        try:
            publish_committed_operational_event(event)
        except OSError as exc:
            # An interrupted append may already have written bytes. Blind
            # replay could duplicate events or extend a partial JSONL record.
            raise RuntimeError(
                f"Override expiry committed in SQLite ({len(events)} events). "
                f"JSONL publication incomplete after {published} confirmed appends."
            ) from exc

    return {
        "dry_run": dry_run,
        "expired_user_overrides_count": len(expired_user_overrides),
        "expired_user_overrides": expired_user_overrides,
        "expired_server_overrides_count": len(expired_server_overrides),
        "expired_server_overrides": expired_server_overrides,
    }

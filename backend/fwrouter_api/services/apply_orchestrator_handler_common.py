from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.subject_taxonomy import subject_follows_global_mode

from fwrouter_api.adapters.mihomo import (
    DEFAULT_MIHOMO_ADAPTER as DEFAULT_MIHOMO_ADAPTER,
)
from fwrouter_api.services.apply_orchestrator_state import (
    _load_user_override_map as _load_user_override_map,
)
from fwrouter_api.services.external_vpn import (
    external_vpn_mihomo_reconcile_skip as external_vpn_mihomo_reconcile_skip,
)
from fwrouter_api.services.mihomo_config_paths import (
    subject_selector_name as subject_selector_name,
)
from fwrouter_api.services.mihomo_reconcile import (
    reconcile_mihomo_runtime as reconcile_mihomo_runtime,
)




def _reconcile_vpn_runtime_for_apply(routing: dict[str, Any], *, job_id: str) -> dict[str, Any]:
    external_skip = external_vpn_mihomo_reconcile_skip()
    if external_skip is not None:
        return external_skip
    return reconcile_mihomo_runtime(routing=routing, job_id=job_id)


def _server_mode_requires_mihomo_reconcile(routing: dict[str, Any]) -> bool:
    """Keep the old reconcile path unless Core-only DIRECT is proven from intent.

    This gate is intentionally limited to the generic server-mode operation.
    It does not infer that a runtime is healthy; it only avoids asking the
    managed VPN adapter to reconcile when no VPN runtime is configured or
    referenced by the durable routing state.
    """
    try:
        from fwrouter_api.adapters import xray as xray_adapter_module
        from fwrouter_api.services.apply_orchestrator_state import _load_user_override_map
        from fwrouter_api.services.mihomo_config_paths import (
            _resolved_base_config_path,
            _resolved_candidate_config_path,
            _resolved_contours_path,
            _resolved_debug_dir,
            _resolved_last_good_mihomo_dir,
        )
        from fwrouter_api.services.modules import get_module_state
        from fwrouter_api.services.subject_policy import resolve_effective_capture_mode
        from fwrouter_api.services.xray_runtime_state import (
            _load_xray_bindings_state,
            xray_runtime_not_configured,
        )

        if (
            str(routing.get("desired_mode") or "").strip().lower() != "direct"
            or str(routing.get("applied_mode") or "").strip().lower() != "direct"
            or str(routing.get("apply_state") or "").strip().lower() != "clean"
            or get_module_state("vpn") is not None
        ):
            return True

        user_overrides = _load_user_override_map()
        with db_session() as connection:
            rows = connection.execute(
                """
                SELECT subject_id, subject_type, implementation_kind, desired_mode,
                       applied_mode, apply_state, is_active, is_deleted
                FROM subjects
                WHERE is_deleted = 0
                """
            ).fetchall()

        subjects = [dict(row) for row in rows]
        for subject in subjects:
            if str(subject.get("apply_state") or "").strip().lower() != "clean":
                return True
            for mode_key in ("desired_mode", "applied_mode"):
                raw_mode = str(subject.get(mode_key) or "").strip().lower()
                if not raw_mode:
                    if mode_key == "applied_mode":
                        continue
                    return True
                mode_subject = {**subject, "desired_mode": raw_mode}
                effective_mode, _source = resolve_effective_capture_mode(
                    mode_subject,
                    routing,
                    user_override=(
                        user_overrides.get(str(subject.get("subject_id") or ""))
                        if mode_key == "desired_mode"
                        else None
                    ),
                )
                if str(effective_mode or "").strip().lower() not in {"direct", "disabled"}:
                    return True

        # A registered Xray module or any residual Xray state keeps its normal
        # reconciliation path. The shared predicate also checks pending owner
        # records, bindings, config and generation checkpoints without probing
        # the adapter.
        if not xray_runtime_not_configured(
            module=get_module_state("xray"),
            subjects=subjects,
            bindings=_load_xray_bindings_state(),
            adapter=xray_adapter_module.DEFAULT_XRAY_ADAPTER,
        ):
            return True

        # Do not bypass recovery/reconciliation when generated Mihomo files or
        # last-good generations exist. lstat makes symlinks and unreadable
        # paths conservative evidence rather than treating them as absent.
        for raw_path in (
            _resolved_base_config_path(),
            _resolved_candidate_config_path(),
            _resolved_contours_path(),
        ):
            try:
                Path(raw_path).lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return True
            return True

        last_good = _resolved_last_good_mihomo_dir()
        try:
            info = last_good.lstat()
        except FileNotFoundError:
            info = None
        except OSError:
            return True
        if info is not None:
            if not last_good.is_dir() or last_good.is_symlink():
                return True
            try:
                with os.scandir(last_good) as entries:
                    if next(entries, None) is not None:
                        return True
            except OSError:
                return True

        debug_dir = _resolved_debug_dir()
        try:
            debug_info = debug_dir.lstat()
        except FileNotFoundError:
            debug_info = None
        except OSError:
            return True
        if debug_info is not None:
            if not debug_dir.is_dir() or debug_dir.is_symlink():
                return True
            try:
                with os.scandir(debug_dir) as entries:
                    for entry in entries:
                        if entry.is_symlink():
                            return True
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        candidate = Path(entry.path) / "mihomo-config.yaml"
                        try:
                            candidate.lstat()
                        except FileNotFoundError:
                            continue
                        except OSError:
                            return True
                        return True
            except OSError:
                return True
        return False
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # Missing or ambiguous evidence retains the existing strict reconcile.
        return True


def _switch_subject_mihomo_selector(subject_id: str, server_id: str) -> dict[str, Any]:
    selector_name = subject_selector_name(subject_id)
    result = DEFAULT_MIHOMO_ADAPTER.apply_server_to_selector(
        selector_name,
        server_id,
    )
    return {
        **result.to_dict(),
        "selector_name": selector_name,
        "requested_server_id": server_id,
    }


def _subject_needs_mihomo_selector_from_committed(
    subject: dict[str, Any],
    *,
    routing: dict[str, Any],
) -> bool:
    subject_type = str(subject.get("subject_type") or "").strip().lower()
    if external_vpn_mihomo_reconcile_skip() is not None:
        return False
    desired_mode = str(subject.get("desired_mode") or "").strip().lower()
    effective_mode = desired_mode
    if subject_follows_global_mode(subject_type) and desired_mode == "global":
        user_override = _load_user_override_map().get(str(subject.get("subject_id")))
        if user_override is not None:
            effective_mode = str(user_override.get("override_mode") or "").strip().lower()
        else:
            effective_mode = str(
                routing.get("applied_mode")
                or routing.get("desired_mode")
                or "direct"
            ).strip().lower()
    return effective_mode in {"selective", "vpn"}


def _selective_default_artifact_drift_is_ignorable_for_global_direct(
    *,
    routing: dict[str, Any],
    artifact_drift: dict[str, Any],
) -> bool:
    if not artifact_drift.get("detected"):
        return True
    mode = str(routing.get("applied_mode") or routing.get("desired_mode") or "").strip().lower()
    if mode != "direct":
        return False
    mismatches = artifact_drift.get("mismatches")
    if not isinstance(mismatches, dict):
        return False
    return set(mismatches.keys()) == {"selective_default"}


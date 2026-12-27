from __future__ import annotations

import json
import os
import sqlite3
from threading import RLock
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.registry import (
    AdapterContractError, AdapterRegistry, check_version,
)
from fwrouter_api.adapters.runtimes.catalog import registrations
from fwrouter_api.adapters.runtimes.base import (
    RuntimeAdapterRegistration,
    SelectorEvidence,
    external_selection_cache_key,
    RUNTIME_ADAPTER_CONTRACT_VERSION as RUNTIME_ADAPTER_CONTRACT_VERSION,
    RUNTIME_ROLE_VPN_DATAPLANE as RUNTIME_ROLE_VPN_DATAPLANE,
    RUNTIME_ROLE_EXPLICIT_CLIENT as RUNTIME_ROLE_EXPLICIT_CLIENT,
    RUNTIME_CAPABILITY_HEALTH as RUNTIME_CAPABILITY_HEALTH,
    RUNTIME_CAPABILITY_LIST_SERVERS as RUNTIME_CAPABILITY_LIST_SERVERS,
    RUNTIME_CAPABILITY_APPLY_SERVER as RUNTIME_CAPABILITY_APPLY_SERVER,
    RUNTIME_CAPABILITY_APPLY_SELECTOR as RUNTIME_CAPABILITY_APPLY_SELECTOR,
    RUNTIME_CAPABILITY_TRANSPARENT_PROXY as RUNTIME_CAPABILITY_TRANSPARENT_PROXY,
    RUNTIME_CAPABILITY_EXPLICIT_CLIENTS as RUNTIME_CAPABILITY_EXPLICIT_CLIENTS,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE as RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY as RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE as RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY as RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE as RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
    RUNTIME_CAPABILITY_ACTIVE_MEMBER_STATE as RUNTIME_CAPABILITY_ACTIVE_MEMBER_STATE,
    RUNTIME_CAPABILITY_MEMBER_HEALTH as RUNTIME_CAPABILITY_MEMBER_HEALTH,
    RUNTIME_CAPABILITY_MEMBER_LATENCY as RUNTIME_CAPABILITY_MEMBER_LATENCY,
    RUNTIME_CAPABILITY_HEALTH_FRESHNESS as RUNTIME_CAPABILITY_HEALTH_FRESHNESS,
    RUNTIME_CAPABILITY_MEMBER_RESELECT as RUNTIME_CAPABILITY_MEMBER_RESELECT,
    RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH as RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH,
    RUNTIME_ID_EXTERNAL_VPN as RUNTIME_ID_EXTERNAL_VPN,
    RUNTIME_ID_MIHOMO as RUNTIME_ID_MIHOMO,
    RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT as RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT,
    RUNTIME_ID_XRAY as RUNTIME_ID_XRAY,
)
from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.external_vpn import (
    active_external_vpn_module_for_replacement_target,
    build_external_vpn_contour,
    normalize_external_runtime_id,
)
from fwrouter_api.services.live_probe_cache import get_live_probe_cache, peek_live_probe_cache
from fwrouter_api.services.modules import get_module_state


UI_DISPLAY_SETTINGS_KEY = "ui.admin_client_display.v1"


_RUNTIME_ADAPTER_REGISTRY: list[RuntimeAdapterRegistration] = []
_REGISTRY_LOCK = RLock()


def _normalize_token(value: Any) -> str:
    return str(value or "").strip().lower()


def declared_runtime_capabilities(value: Any) -> frozenset[str] | None:
    """Validate the complete declaration without granting capabilities by coercion."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return None
    return frozenset(value)


def runtime_capabilities(adapter: dict[str, Any]) -> set[str]:
    """Invalid or absent descriptors grant no operations."""
    return set(declared_runtime_capabilities(adapter.get("capabilities")) or ())


def register_runtime_adapter(registration: RuntimeAdapterRegistration) -> None:
    if (not isinstance(registration.role, str) or not isinstance(registration.adapter_id, str)
            or type(registration.priority) is not int or not callable(registration.resolver)
            or (registration.operations_factory is not None and not callable(registration.operations_factory))):
        raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
    evidence = registration.selector_evidence
    if registration.controller_factory is not None and not callable(registration.controller_factory):
        raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
    if evidence is not None and (
        not isinstance(evidence, SelectorEvidence)
        or type(evidence.require_incarnation) is not bool
        or (evidence.config_digest is not None and not callable(evidence.config_digest))
        or ((evidence.fixed_incarnation is not None or evidence.fixed_target is not None)
            and not (callable(evidence.fixed_incarnation) and callable(evidence.fixed_target)))
    ):
        raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
    targets = declared_runtime_capabilities(registration.replacement_targets)
    if targets is None:
        raise AdapterContractError("ADAPTER_TARGETS_INVALID")
    role = _normalize_token(registration.role)
    adapter_id = _normalize_token(registration.adapter_id)
    if not role or not adapter_id:
        raise ValueError("Runtime adapter registration requires role and adapter_id.")
    try:
        check_version(registration.contract_version)
    except AdapterContractError as exc:
        raise ValueError("Unsupported runtime adapter contract version.") from exc
    capabilities = declared_runtime_capabilities(registration.capabilities)
    if capabilities is None:
        raise ValueError("Runtime adapter capabilities must be a collection of strings.")
    normalized = RuntimeAdapterRegistration(
        role=role,
        adapter_id=adapter_id,
        capabilities=frozenset(_normalize_token(item) for item in capabilities),
        priority=registration.priority,
        replacement_targets=frozenset(
            _normalize_token(item) for item in targets
        ),
        resolver=registration.resolver,
        operations_factory=registration.operations_factory,
        selector_evidence=evidence,
        controller_factory=registration.controller_factory,
        contract_version=registration.contract_version,
    )
    normalized.manifest()  # Validate the complete candidate before replacing any owner.
    with _REGISTRY_LOCK:
        updated = [
            item for item in _RUNTIME_ADAPTER_REGISTRY
            if (item.role, item.adapter_id) != (role, adapter_id)
        ]
        if any(item.role != role and item.replacement_targets & normalized.replacement_targets
               for item in updated):
            raise AdapterContractError("ADAPTER_TARGET_CONFLICT")
        updated.append(normalized)
        _RUNTIME_ADAPTER_REGISTRY[:] = updated


def registered_runtime_adapters(role: str | None = None) -> list[RuntimeAdapterRegistration]:
    # Only an unfiltered enumeration may span roles.
    normalized_role = _normalize_token(role)
    with _REGISTRY_LOCK:
        registrations = [item for item in _RUNTIME_ADAPTER_REGISTRY
                         if role is None or item.role == normalized_role]
    return sorted(registrations, key=lambda item: (-item.priority, item.adapter_id))


def runtime_registry() -> AdapterRegistry:
    """Discover registered implementations without executing resolvers or factories."""
    return AdapterRegistry(item.manifest() for item in registered_runtime_adapters() if item.adapter_id != "none")


def _json_loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _load_display_settings() -> dict[str, Any]:
    try:
        with db_session() as connection:
            row = connection.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (UI_DISPLAY_SETTINGS_KEY,),
            ).fetchone()
    except sqlite3.OperationalError:
        return {}
    return _json_loads(row["value_json"]) if row else {}


def _visible(settings: dict[str, Any], system_id: str) -> bool:
    visibility = settings.get("system_visibility")
    if isinstance(visibility, dict) and system_id in visibility:
        return bool(visibility[system_id])
    return True


def _module_state(module_name: str) -> dict[str, Any] | None:
    try:
        return get_module_state(module_name)
    except sqlite3.OperationalError:
        return None


def vpn_policy_requires_runtime(routing: dict[str, Any] | None = None) -> bool:
    """Whether durable or supplied policy depends on a VPN runtime adapter."""
    try:
        from fwrouter_api.services.subject_policy import (
            _load_active_user_overrides,
            resolve_effective_capture_mode,
        )

        if routing is not None:
            supplied_desired = str(routing.get("desired_mode") or "").strip().lower()
            supplied_applied = str(routing.get("applied_mode") or "").strip().lower()
            if supplied_desired != "direct" or supplied_applied not in {"", "direct"}:
                return True
        with db_session() as connection:
            routing_row = connection.execute(
                "SELECT desired_mode, applied_mode FROM routing_global_state WHERE id = 1"
            ).fetchone()
            persisted_routing = dict(routing_row) if routing_row is not None else None
            if persisted_routing is not None and (
                str(persisted_routing.get("desired_mode") or "").strip().lower() != "direct"
                or str(persisted_routing.get("applied_mode") or "").strip().lower() not in {"", "direct"}
            ):
                return True
            rows = connection.execute(
                """SELECT subject_id, subject_type, implementation_kind, desired_mode,
                          applied_mode, apply_state, is_active, is_deleted
                   FROM subjects WHERE is_deleted = 0"""
            ).fetchall()
        subjects = [dict(row) for row in rows]
        effective_routing = persisted_routing or {
            "desired_mode": "direct",
            "applied_mode": None,
            "selective_default": "direct",
            "server_mode": "auto",
        }
        overrides = _load_active_user_overrides(
            [str(subject.get("subject_id") or "") for subject in subjects]
        )
        for subject in subjects:
            for mode_key in ("desired_mode", "applied_mode"):
                raw_mode = str(subject.get(mode_key) or "").strip().lower()
                if not raw_mode:
                    if mode_key == "applied_mode":
                        continue
                    return True
                effective_mode, _source = resolve_effective_capture_mode(
                    {**subject, "desired_mode": raw_mode},
                    effective_routing,
                    user_override=(
                        overrides.get(str(subject.get("subject_id") or ""))
                        if mode_key == "desired_mode"
                        else None
                    ),
                )
                if str(effective_mode or "").strip().lower() not in {"direct", "disabled"}:
                    return True
        return False
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return True


def vpn_runtime_not_configured(routing: dict[str, Any] | None = None) -> bool:
    """Return true only when no persisted intent or runtime state needs VPN.

    This is read-model applicability, not runtime health. Any uncertainty keeps
    the existing Mihomo health/reconciliation path active.
    """
    try:
        return (
            get_module_state("vpn") is None
            and not vpn_policy_requires_runtime(routing)
            and _no_optional_vpn_owner_or_residue()
        )
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def vpn_runtime_owner_absent() -> bool:
    """Check ownership and residue only; callers must prove policy separately."""
    try:
        return get_module_state("vpn") is None and _no_optional_vpn_owner_or_residue()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _no_optional_vpn_owner_or_residue(*, independent_xray: bool = False) -> bool:
    from fwrouter_api.adapters import xray as xray_adapter_module
    from fwrouter_api.services.external_connections_registry import list_external_connections
    from fwrouter_api.services.mihomo_config_paths import (
        _resolved_base_config_path,
        _resolved_candidate_config_path,
        _resolved_contours_path,
        _resolved_debug_dir,
        _resolved_last_good_mihomo_dir,
    )
    from fwrouter_api.services.xray_runtime_state import (
        _load_xray_bindings_state,
        xray_runtime_not_configured,
    )

    # A custom registration may own VPN even when its resolver currently
    # returns no adapter. Inspect metadata only; never execute resolvers to
    # decide whether their own health check can be skipped.
    builtins = {
        (RUNTIME_ID_MIHOMO, _managed_mihomo_vpn_dataplane_adapter),
        (RUNTIME_ID_EXTERNAL_VPN, _external_vpn_dataplane_adapter),
    }
    for item in registered_runtime_adapters(RUNTIME_ROLE_VPN_DATAPLANE):
        if (item.adapter_id, item.resolver) not in builtins:
            return False

    # Persisted enabled external VPN modules are configuration even if the
    # built-in VPN module row is absent or not currently selected.
    if any(
        str(item.get("connection_type") or "").strip().lower() == RUNTIME_ID_EXTERNAL_VPN
        for item in list_external_connections(enabled_only=True)
    ):
        return False

    # A missing row is a valid first-boot state. Do not mistake the
    # read-model's synthesized DIRECT/pending fallback for stored intent.
    if not independent_xray and not xray_runtime_not_configured(
        module=get_module_state(RUNTIME_ID_XRAY),
        subjects=[],
        bindings=_load_xray_bindings_state(),
        adapter=xray_adapter_module.DEFAULT_XRAY_ADAPTER,
    ):
        return False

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
            return False
        return False

    last_good = _resolved_last_good_mihomo_dir()
    try:
        info = last_good.lstat()
    except FileNotFoundError:
        info = None
    except OSError:
        return False
    if info is not None:
        if not last_good.is_dir() or last_good.is_symlink():
            return False
        try:
            with os.scandir(last_good) as entries:
                if next(entries, None) is not None:
                    return False
        except OSError:
            return False

    debug_dir = _resolved_debug_dir()
    try:
        debug_info = debug_dir.lstat()
    except FileNotFoundError:
        debug_info = None
    except OSError:
        return False
    if debug_info is not None:
        if not debug_dir.is_dir() or debug_dir.is_symlink():
            return False
        try:
            with os.scandir(debug_dir) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        return False
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    candidate = Path(entry.path) / "mihomo-config.yaml"
                    try:
                        candidate.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return False
                    return False
        except OSError:
            return False
    return True


def _runtime_adapter(
    *,
    role: str,
    adapter_id: str,
    lifecycle_mode: str,
    ready: bool,
    source: dict[str, Any],
    contour: dict[str, Any] | None = None,
    reason: str = "",
) -> dict[str, Any]:
    return {
        "role": role,
        "adapter_id": adapter_id,
        "lifecycle_mode": lifecycle_mode,
        "ready": bool(ready),
        "source": source,
        "contour": contour,
        "reason": reason,
    }


def _managed_mihomo_vpn_dataplane_adapter() -> dict[str, Any] | None:
    vpn_module = _module_state("vpn")
    if vpn_module is not None and vpn_module.get("lifecycle_mode") != "managed":
        return None
    return _runtime_adapter(
        role=RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id=RUNTIME_ID_MIHOMO,
        lifecycle_mode=str((vpn_module or {}).get("lifecycle_mode") or "managed"),
        ready=bool(vpn_module and vpn_module.get("desired_state") == "enabled"),
        source={"kind": "managed", "module": RUNTIME_ID_MIHOMO},
        contour=None,
        reason=f"managed_{RUNTIME_ID_MIHOMO}_default",
    )


def _external_vpn_module_adapter_for_target(replacement_target: str) -> dict[str, Any] | None:
    module = active_external_vpn_module_for_replacement_target(replacement_target)
    if module is None:
        return None
    contour = build_external_vpn_contour(module)
    return _runtime_adapter(
        role=RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id=RUNTIME_ID_EXTERNAL_VPN,
        lifecycle_mode="external",
        ready=True,
        source=contour,
        contour=contour,
        reason="external_vpn_module_ready",
    )


def _external_vpn_dataplane_adapter() -> dict[str, Any] | None:
    return _external_vpn_module_adapter_for_target(RUNTIME_ID_MIHOMO)


def _external_explicit_client_runtime_adapter() -> dict[str, Any] | None:
    module = active_external_explicit_client_runtime()
    if module is None:
        return None
    return _runtime_adapter(
        role=RUNTIME_ROLE_EXPLICIT_CLIENT,
        adapter_id=RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT,
        lifecycle_mode="external",
        ready=True,
        source={
            "kind": "external",
            "connection_id": module["connection_id"],
            "system_id": module["system_id"],
            "label": module["label"],
            "runtime_type": module["runtime_type"],
            "location": module["location"],
            "address": module["address"],
        },
        contour=None,
        reason="external_explicit_client_runtime_configured",
    )


def _managed_xray_explicit_client_runtime_adapter() -> dict[str, Any] | None:
    xray_module = _module_state(RUNTIME_ID_XRAY)
    if xray_module is not None and xray_module.get("lifecycle_mode") != "managed":
        return None
    return _runtime_adapter(
        role=RUNTIME_ROLE_EXPLICIT_CLIENT,
        adapter_id=RUNTIME_ID_XRAY,
        lifecycle_mode=str((xray_module or {}).get("lifecycle_mode") or "managed"),
        ready=bool(
            xray_module
            and xray_module.get("desired_state") == "enabled"
            and xray_module.get("runtime_state") in {"running", "degraded"}
        ),
        source={"kind": "managed", "module": RUNTIME_ID_XRAY},
        contour=None,
        reason=f"managed_{RUNTIME_ID_XRAY}_default",
    )


def active_runtime_adapter_selection(
    role: str,
) -> tuple[dict[str, Any], RuntimeAdapterRegistration | None]:
    normalized_role = _normalize_token(role)
    registrations = registered_runtime_adapters(normalized_role)
    reason = "runtime_adapter_not_registered"
    for registration in registrations:
        try:
            adapter = registration.resolver()
        except Exception:
            # Optional runtimes and third-party resolvers must not make Core
            # unavailable. Fail closed at the registry boundary and expose
            # only a typed reason, without propagating adapter details.
            reason = "runtime_adapter_resolution_failed"
            continue
        current = registered_runtime_adapters(normalized_role)
        # A resolver can replace its own registration or introduce a new owner.
        # Do not publish or fall through using the obsolete selection snapshot.
        if len(current) != len(registrations) or any(
            before is not after for before, after in zip(registrations, current)
        ):
            reason = "runtime_adapter_registration_changed"
            break
        if adapter is None:
            continue
        if (not isinstance(adapter, dict) or registration.adapter_id == "none"
                or ("ready" in adapter and type(adapter["ready"]) is not bool)
                or ("role" in adapter and adapter["role"] != registration.role)
                or ("adapter_id" in adapter and adapter["adapter_id"] != registration.adapter_id)):
            reason = "runtime_adapter_descriptor_invalid"
            break
        if "contract_version" in adapter and (
            type(adapter["contract_version"]) is not int
            or adapter["contract_version"] != registration.contract_version
        ):
            reason = "runtime_adapter_contract_incompatible"
            break
        resolved = dict(adapter)
        resolved["role"] = normalized_role
        resolved["adapter_id"] = registration.adapter_id
        resolved["capabilities"] = sorted(registration.capabilities)
        resolved["registry_priority"] = registration.priority
        resolved["contract_version"] = registration.contract_version
        return resolved, registration
    return _runtime_adapter(
        role=normalized_role,
        adapter_id="none",
        lifecycle_mode="none",
        ready=False,
        source={"kind": "none"},
        reason=reason,
    ), None


def active_runtime_adapter(role: str) -> dict[str, Any]:
    return active_runtime_adapter_selection(role)[0]


def runtime_registration_is_current(registration: RuntimeAdapterRegistration) -> bool:
    """Check registration identity without resolving or probing a runtime again."""
    with _REGISTRY_LOCK:
        return any(item is registration for item in _RUNTIME_ADAPTER_REGISTRY)


def runtime_adapter_operations(
    adapter: dict[str, Any],
    *,
    registration: RuntimeAdapterRegistration | None = None,
    requires: tuple[str, ...] = (),
) -> Any | None:
    role = _normalize_token(adapter.get("role"))
    adapter_id = _normalize_token(adapter.get("adapter_id"))
    if not role or not adapter_id or adapter_id == "none":
        return None
    if registration is None:
        registration = next(
            (item for item in registered_runtime_adapters(role) if item.adapter_id == adapter_id), None
        )
    if registration is None or registration.role != role or registration.adapter_id != adapter_id:
        return None
    try:
        registration.manifest().require(requires)
    except AdapterContractError:
        return None
    # Legacy callers may supply only role and ID. Explicit descriptors must
    # agree with the registration rather than grant a different contract.
    if "contract_version" in adapter and (
        type(adapter["contract_version"]) is not int
        or adapter["contract_version"] != registration.contract_version
    ):
        return None
    if "capabilities" in adapter and declared_runtime_capabilities(adapter["capabilities"]) != registration.capabilities:
        return None
    # Re-registration can produce an equal record with a different owner.
    # A factory may itself replace its registration while creating operations.
    factory = registration.operations_factory
    if factory is None or not runtime_registration_is_current(registration):
        return None
    before = registered_runtime_adapters(role)
    if not any(item is registration for item in before):
        return None
    operations = factory(adapter)
    after = registered_runtime_adapters(role)
    if len(before) != len(after) or any(a is not b for a, b in zip(before, after)):
        return None
    return operations


def active_runtime_with_operations(role: str) -> tuple[dict[str, Any], Any | None]:
    """Resolve one adapter and obtain operations from that exact registration."""
    adapter, registration = active_runtime_adapter_selection(role)
    if registration is None:
        return adapter, None
    return adapter, runtime_adapter_operations(adapter, registration=registration)


def runtime_adapter_selection_is_current(
    role: str,
    adapter: dict[str, Any],
    registration: RuntimeAdapterRegistration,
    operations: Any | None = None,
) -> bool:
    """Check that an async observation still belongs to the selected registration."""
    try:
        current_adapter, current_registration = active_runtime_adapter_selection(role)
    except Exception:
        return False
    if current_registration is not registration or current_adapter != adapter:
        return False
    if operations is None:
        return True
    try:
        current_operations = runtime_adapter_operations(
            current_adapter,
            registration=current_registration,
        )
    except Exception:
        return False
    return current_operations is operations


def is_managed_mihomo_health_registration(
    registration: RuntimeAdapterRegistration | None,
) -> bool:
    return bool(
        registration is not None
        and registration.role == RUNTIME_ROLE_VPN_DATAPLANE
        and registration.adapter_id == RUNTIME_ID_MIHOMO
        and registration.resolver is _managed_mihomo_vpn_dataplane_adapter
        and registration.operations_factory is _managed_mihomo_operations
    )


def is_external_vpn_registration(registration: RuntimeAdapterRegistration | None) -> bool:
    return bool(
        registration is not None
        and registration.role == RUNTIME_ROLE_VPN_DATAPLANE
        and registration.adapter_id == RUNTIME_ID_EXTERNAL_VPN
        and registration.resolver is _external_vpn_dataplane_adapter
        and registration.operations_factory is _no_runtime_operations
    )


def default_health_cache_applicable(role: str) -> bool:
    """Reject ambiguous default evidence without resolving adapters or probing a replacement."""
    from fwrouter_api.services.external_connections_registry import list_external_connections

    if role == RUNTIME_ROLE_VPN_DATAPLANE:
        target, module_name = RUNTIME_ID_MIHOMO, "vpn"
        external_id, external_resolver = RUNTIME_ID_EXTERNAL_VPN, _external_vpn_dataplane_adapter
    elif role == RUNTIME_ROLE_EXPLICIT_CLIENT:
        target, module_name = RUNTIME_ID_XRAY, RUNTIME_ID_XRAY
        external_id, external_resolver = RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT, _external_explicit_client_runtime_adapter
    else:
        return False

    for registration in registered_runtime_adapters(role):
        if (registration.adapter_id == external_id and registration.resolver is external_resolver
                and registration.operations_factory is _no_runtime_operations):
            if any(_normalize_token(item.get("connection_type")) == RUNTIME_ID_EXTERNAL_VPN
                   and (_normalize_token(item.get("replacement_target")) or RUNTIME_ID_MIHOMO) == target
                   for item in list_external_connections(enabled_only=True)):
                return False
            if peek_live_probe_cache(external_selection_cache_key(target, role)) is not None:
                return False
            continue

        # An earlier custom registration might win, even under a built-in ID.
        if role == RUNTIME_ROLE_VPN_DATAPLANE:
            if not (is_managed_mihomo_health_registration(registration)
                    and RUNTIME_CAPABILITY_HEALTH in registration.capabilities):
                return False
        elif not (registration.adapter_id == RUNTIME_ID_XRAY
                  and registration.resolver is _managed_xray_explicit_client_runtime_adapter
                  and registration.operations_factory is _no_runtime_operations
                  and RUNTIME_CAPABILITY_EXPLICIT_CLIENTS in registration.capabilities):
            return False
        module = _module_state(module_name)
        return bool(module and module.get("lifecycle_mode") == "managed" and module.get("desired_state") == "enabled"
                    and (role == RUNTIME_ROLE_VPN_DATAPLANE or module.get("runtime_state") in {"running", "degraded"}))
    return False


def runtime_replacement_choices() -> list[dict[str, Any]]:
    """Expose registered role targets for configuration without activating a runtime."""
    choices = {
        (item.role, target)
        for item in registered_runtime_adapters()
        if item.role in {RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT}
        for target in item.replacement_targets
    }
    return [
        {"target": target, "role": role, "default": target == RUNTIME_ID_MIHOMO}
        for role, target in sorted(choices, key=lambda pair: (pair[0] != RUNTIME_ROLE_VPN_DATAPLANE, pair[1]))
    ]


def runtime_role_for_replacement_target(target: str) -> str | None:
    normalized = _normalize_token(target)
    if not normalized:
        return None
    for registration in registered_runtime_adapters():
        if normalized in registration.replacement_targets:
            return registration.role
    return None


def active_vpn_dataplane_adapter() -> dict[str, Any]:
    return active_runtime_adapter(RUNTIME_ROLE_VPN_DATAPLANE)


def _active_external_explicit_client_runtime_uncached(target: str = RUNTIME_ID_XRAY) -> dict[str, Any] | None:
    from fwrouter_api.services.external_connections_registry import list_external_connections_for_target

    settings = _load_display_settings()
    for item in list_external_connections_for_target(target, enabled_only=True):
        if not isinstance(item, dict):
            continue
        if str(item.get("connection_type") or "").strip().lower() != RUNTIME_ID_EXTERNAL_VPN:
            continue
        if str(item.get("replacement_target") or "").strip().lower() != target:
            continue
        connection_id = str(item.get("connection_id") or "").strip()
        if not connection_id:
            continue
        system_id = normalize_external_runtime_id(item.get("system_id") or item.get("connection_id"))
        connection_id = normalize_external_runtime_id(item.get("connection_id"))
        if not connection_id or not _visible(settings, connection_id):
            continue
        endpoints = item.get("endpoints") if isinstance(item.get("endpoints"), dict) else {}
        if not (endpoints.get("controller_url") or endpoints.get("healthcheck_url")):
            continue
        return {
            "connection_id": connection_id,
            "system_id": system_id,
            "label": str(item.get("label") or system_id).strip(),
            "runtime_type": str(item.get("runtime_type") or "generic").strip(),
            "location": str(item.get("location") or "manual").strip(),
            "address": str(item.get("address") or "").strip(),
            "endpoints": dict(endpoints),
        }
    return None


def active_external_explicit_client_runtime(target: str = RUNTIME_ID_XRAY) -> dict[str, Any] | None:
    target = _normalize_token(target)
    if runtime_role_for_replacement_target(target) != RUNTIME_ROLE_EXPLICIT_CLIENT:
        return None
    return get_live_probe_cache(
        external_selection_cache_key(target, RUNTIME_ROLE_EXPLICIT_CLIENT),
        ttl_seconds=2.0,
        loader=lambda: _active_external_explicit_client_runtime_uncached(target),
    )


def active_explicit_client_runtime_adapter() -> dict[str, Any]:
    return active_runtime_adapter(RUNTIME_ROLE_EXPLICIT_CLIENT)


def active_runtime_adapter_for_replacement_target(target: str) -> dict[str, Any] | None:
    role = runtime_role_for_replacement_target(target)
    if role is None:
        return None
    adapter, registration = active_runtime_adapter_selection(role)
    if registration is None or _normalize_token(target) not in registration.replacement_targets:
        return None
    return adapter


def _managed_mihomo_operations(adapter: dict[str, Any]) -> Any:
    return DEFAULT_MIHOMO_ADAPTER


def _no_runtime_operations(adapter: dict[str, Any]) -> None:
    return None


def _register_shipped_runtimes() -> None:
    items = registrations(
        external_vpn_dataplane_adapter=_external_vpn_dataplane_adapter,
        no_runtime_operations=_no_runtime_operations,
        managed_mihomo_vpn_dataplane_adapter=_managed_mihomo_vpn_dataplane_adapter,
        managed_mihomo_operations=_managed_mihomo_operations,
        external_explicit_client_runtime_adapter=_external_explicit_client_runtime_adapter,
        managed_xray_explicit_client_runtime_adapter=_managed_xray_explicit_client_runtime_adapter,
    )
    # The mutable API permits deliberate replacement. A shipped catalog must
    # never silently shadow another registration.
    AdapterRegistry(item.manifest() for item in items)
    for registration in items:
        register_runtime_adapter(registration)


_register_shipped_runtimes()

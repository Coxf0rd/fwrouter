from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fwrouter_api.adapters.dataplane import (
    # Test fixtures replace this established module-level adapter seam.
    DEFAULT_DATAPLANE_ADAPTER as DEFAULT_DATAPLANE_ADAPTER,
)
from fwrouter_api.adapters.managed_components import managed_component_available
from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER, MihomoHealth, MihomoRuntimeState
from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER
from fwrouter_api.adapters.xray import DEFAULT_XRAY_ADAPTER, XrayHealth, XrayRuntimeState
from fwrouter_api.core.config import get_settings
from fwrouter_api.services.database_schema_read_model import get_cached_schema_state
from fwrouter_api.db.schema_state import summarize_schema_state
from fwrouter_api.services.core_bypass import get_core_bypass_state
from fwrouter_api.services.dataplane_status import (
    ENFORCEMENT_LEVEL_BYPASS_DIRECT_SAFE,
    build_runtime_enforcement_state,
)
from fwrouter_api.services.dataplane_status import read_live_dataplane_payload
from fwrouter_api.services.modules import fetch_modules
from fwrouter_api.services.server_layout import get_server_root_layout
from fwrouter_api.services.scoped_egress import (
    build_scoped_egress_diagnostics,
    build_scoped_egress_readiness,
)
from fwrouter_api.services.servers import get_routing_global_state
from fwrouter_api.services.scoped_egress import summarize_scoped_subjects
from fwrouter_api.services.subject_policy import list_subjects_effective_summaries
from fwrouter_api.services.subscription import compact_subscription_metadata, get_subscription_state
from fwrouter_api.services.system_subjects import enrich_system_subject_summary
from fwrouter_api.services.external_ingress import probe_external_ingress_runtime
from fwrouter_api.services.external_connections_registry import list_external_connections
from fwrouter_api.services.traffic import get_traffic_accounting_state
from fwrouter_api.services.live_probe_cache import get_live_probe_cache, get_readonly_mihomo_health


def _cached_mihomo_health():
    from fwrouter_api.services.modules import get_module_state

    module = get_module_state("vpn")
    if module and module.get("lifecycle_mode") in {"external", "none"}:
        from fwrouter_api.services.state_snapshot import StateSnapshot

        return StateSnapshot().mihomo_health_model()
    if not managed_component_available("vpn"):
        from fwrouter_api.services.runtime_adapters import vpn_runtime_not_configured

        if vpn_runtime_not_configured():
            return MihomoHealth(MihomoRuntimeState.NOT_CONFIGURED, message="VPN is not configured.",
                                details={"adapter": "none"})
    return get_readonly_mihomo_health(DEFAULT_MIHOMO_ADAPTER)


def _cached_xray_health():
    from fwrouter_api.services.xray_runtime_state import (
        _load_xray_bindings_state, _module_state, xray_ownership_released, xray_runtime_not_configured,
    )

    module = _module_state("xray")
    if not managed_component_available("xray"):
        if xray_runtime_not_configured(
            module=module, subjects=[], bindings=_load_xray_bindings_state(),
            adapter=DEFAULT_XRAY_ADAPTER,
        ):
            return XrayHealth(XrayRuntimeState.NOT_CONFIGURED, message="Xray is not configured.",
                              details={"adapter": "none", "forced_vpn_ready": False, "traffic_available": False})
    health = get_live_probe_cache(
        "runtime.xray_health",
        ttl_seconds=2.0,
        loader=DEFAULT_XRAY_ADAPTER.health,
    )
    if xray_ownership_released(module):
        return XrayHealth(health.runtime_state, message=health.message,
                          details={**health.details, "forced_vpn_ready": False, "traffic_available": False})
    return health


def _legacy_tailscale_runtime_summary(
    external_ingress_probes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    probe = next(
        (
            item
            for item in external_ingress_probes.values()
            if str(item.get("provider") or "").strip().lower() == "tailscale"
        ),
        {},
    )
    return {
        "adapter": probe.get("adapter", "external_ingress"),
        "runtime_state": probe.get("runtime_state", "not_configured"),
        "message": probe.get("message"),
        "error_code": probe.get("error_code"),
        "error_message": probe.get("error_message"),
        "details": probe.get("details", {}),
    }


def _project_module_runtime(
    modules: list[dict[str, Any]],
    *,
    runtime_enforcement: dict[str, Any],
    bypass: dict[str, Any],
    mihomo_health: Any,
    xray_health: Any,
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    enforcement_level = str(runtime_enforcement.get("enforcement_level") or "")
    live_enforced = enforcement_level in {
        "global_direct_enforced",
        "global_selective_enforced",
        "global_vpn_enforced",
        "global_vpn_fail_closed",
    }
    vpn_active = enforcement_level in {"global_selective_enforced", "global_vpn_enforced"}

    for module in modules:
        item = dict(module)
        item["state_source"] = "database"
        name = str(item.get("module_name") or "")
        lifecycle_mode = str(item.get("lifecycle_mode") or "none")
        runtime_state = str(item.get("runtime_state") or "")
        # Observations never settle a pending or failed durable operation.
        # Managed probes have no authority over externally owned instances.
        if name == "core" and (live_enforced or bypass.get("enabled") is True):
            item["runtime_state"] = "paused" if bypass.get("enabled") is True else "running"
            if item.get("apply_state") == "clean":
                item["status_text"] = (
                    "FWRouter core bypass is active; host is in direct-safe contour."
                    if bypass.get("enabled") is True
                    else "FWRouter core runtime is projected from the live dataplane state."
                )
            item["state_source"] = "runtime_projection"
        elif name in {"vpn", "xray"} and lifecycle_mode == "managed":
            health = mihomo_health if name == "vpn" else xray_health
            observed = str(getattr(health.runtime_state, "value", health.runtime_state))
            if not managed_component_available(name) or observed in {"unknown", "failed", "degraded", "not_configured"}:
                if runtime_state == "running":
                    item["runtime_state"] = "degraded"
                    item["state_source"] = "runtime_projection"
                    if item.get("apply_state") == "clean":
                        item["status_text"] = "Current managed runtime health could not be verified."
            elif observed == "running" and (
                runtime_state == "not_configured"
                or (name == "vpn" and vpn_active and runtime_state not in {"running", "degraded"})
            ):
                item["runtime_state"] = "running"
                if item.get("apply_state") == "clean":
                    item["status_text"] = (
                        "VPN runtime is projected from live Mihomo/dataplane state."
                        if name == "vpn" else "Xray runtime is projected from the live adapter state."
                    )
                item["state_source"] = "runtime_projection"
        projected.append(item)
    return projected


def get_runtime_summary() -> dict[str, Any]:
    return get_live_probe_cache(
        "runtime.summary",
        ttl_seconds=2.0,
        loader=_build_runtime_summary,
    )


def _build_startup_automation_status(
    *,
    startup_recovery_enabled: bool,
    runtime_enforcement: dict[str, Any],
) -> dict[str, Any]:
    live_recovery_pending = startup_recovery_enabled and not bool(
        runtime_enforcement.get("traffic_enforcement_guaranteed")
    )
    startup_phase = "startup_live_recovery_pending" if live_recovery_pending else "steady_state"
    legacy_bootstrap_mode = (
        "temporary_direct_safe_bootstrap" if live_recovery_pending else "steady_state"
    )
    phase_message = (
        "Startup live recovery is enabled; until live enforcement is restored the host may still be in a temporary direct-safe contour."
        if live_recovery_pending
        else "Runtime appears to be in steady state."
    )
    recovery_status = "enabled" if startup_recovery_enabled else "disabled_by_config"

    live_recovery = {
        "enabled": startup_recovery_enabled,
        "status": recovery_status,
        "phase": startup_phase,
        "message": phase_message,
        "pending": live_recovery_pending,
    }
    apply_reconcile = {
        "enabled": startup_recovery_enabled,
        "status": recovery_status,
        "phase": "startup_apply_reconcile_available" if startup_recovery_enabled else "disabled_by_config",
        "message": (
            "Startup may run persisted-intent apply/reconcile steps when live state drifts."
            if startup_recovery_enabled
            else "Startup apply/reconcile steps are disabled by config."
        ),
    }
    dnsmasq_reconcile = {
        "enabled": startup_recovery_enabled,
        "status": recovery_status,
        "phase": (
            "startup_dnsmasq_reconcile"
            if startup_recovery_enabled
            else "disabled_by_config"
        ),
        "message": (
            "Startup keeps dnsmasq reconcile as a separate runtime convergence step."
            if startup_recovery_enabled
            else "Startup dnsmasq reconcile is disabled by config."
        ),
    }

    return {
        "startup_foundation": {
            "phase": "safe_startup_foundation",
            "message": "Startup foundation covers directories, database, and basic persistent state preparation.",
        },
        "startup_live_recovery": live_recovery,
        "startup_apply_reconcile": apply_reconcile,
        "startup_dnsmasq_reconcile": dnsmasq_reconcile,
        # Legacy compatibility shape retained for callers/tests that still read
        # the older aggregated startup_recovery bucket.
        "startup_recovery": {
            "enabled": startup_recovery_enabled,
            "status": recovery_status,
            "bootstrap_mode": legacy_bootstrap_mode,
            "phase": startup_phase,
            "message": (
                "Startup recovery is enabled; until live recovery and persisted-intent reconcile complete, the host may remain in a temporary direct-safe contour."
                if live_recovery_pending
                else "Startup recovery status reflects the steady-state runtime."
            ),
        },
    }


def _build_runtime_summary() -> dict[str, Any]:
    """Return runtime adapter status without changing live system state."""

    schema_state = get_cached_schema_state()
    database_summary = summarize_schema_state(schema_state)
    settings = get_settings()
    external_ingress_connections = [
        connection
        for connection in list_external_connections(enabled_only=True)
        if str(connection.get("connection_type") or "").strip().lower() == "external_network_source"
        and str(connection.get("runtime_type") or "").strip()
    ]
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="fwrouter-runtime") as pool:
        future_mihomo_health = pool.submit(_cached_mihomo_health)
        future_xray_health = pool.submit(_cached_xray_health)
        future_external_ingress = {
            str(connection["connection_id"]): pool.submit(
                probe_external_ingress_runtime,
                str(connection.get("runtime_type") or "").strip().lower(),
                connection_id=str(connection.get("connection_id") or "").strip(),
                collector_config=(
                    connection.get("collector_config")
                    if isinstance(connection.get("collector_config"), dict)
                    else {}
                ),
            )
            for connection in external_ingress_connections
            if str(connection.get("connection_id") or "").strip()
        }
        future_subscription_state = pool.submit(get_subscription_state)
        future_modules = pool.submit(fetch_modules)
        future_live_dataplane_payload = pool.submit(read_live_dataplane_payload)

        # A failed optional observation must not suppress the Core read model.
        try:
            mihomo_health = future_mihomo_health.result()
        except Exception:
            # Optional runtime adapters must never take down the Core read model.
            # Keep the error bounded and omit adapter-provided diagnostics.
            mihomo_health = MihomoHealth(
                MihomoRuntimeState.UNKNOWN, message="Mihomo health is unavailable.",
                details={"adapter": "mihomo", "error_code": "MIHOMO_HEALTH_PROBE_FAILED"},
            )
        try:
            xray_health = future_xray_health.result()
        except Exception:
            # Optional runtime adapters must never take down the Core read model.
            # Keep the error bounded and omit adapter-provided diagnostics.
            xray_health = XrayHealth(
                XrayRuntimeState.FAILED, message="Xray health is unavailable.",
                details={"adapter": "xray", "error_code": "XRAY_HEALTH_PROBE_FAILED"},
            )
        external_ingress_probes = {}
        for connection in external_ingress_connections:
            connection_id = str(connection.get("connection_id") or "")
            if connection_id not in future_external_ingress:
                continue
            try:
                observation = future_external_ingress[connection_id].result()
                if not isinstance(observation, dict) or observation.get("connection_id") != connection_id:
                    raise ValueError("Invalid ingress observation")
            except Exception:
                # A third-party ingress adapter is outside Core authority. A
                # broken probe is a degraded observation, never an API outage.
                observation = {
                    "ok": False, "connection_id": connection_id, "adapter": "external_ingress",
                    "provider": str(connection["runtime_type"]).strip().lower(),
                    "runtime_state": "degraded", "error_code": "EXTERNAL_INGRESS_PROBE_UNAVAILABLE",
                    "message": "External ingress status is unavailable.", "details": {},
                }
            external_ingress_probes[connection_id] = observation
        subscription_state = future_subscription_state.result()
        modules = future_modules.result()
        live_dataplane_payload = future_live_dataplane_payload.result()

    subscription_status = str(subscription_state.get("status") or "not_configured")
    subscription_error_code = subscription_state.get("error_code")
    subscription_error_message = subscription_state.get("error_message")
    subscription_message = (
        subscription_error_message
        or (
            "Subscription URL is configured."
            if subscription_state.get("url")
            else "Subscription URL is not configured."
        )
    )
    routing = get_routing_global_state(expire_ttl=False) or {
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
    runtime_enforcement = build_runtime_enforcement_state(
        live_payload=live_dataplane_payload,
        mihomo_health=mihomo_health,
    )
    bypass = get_core_bypass_state()
    modules = _project_module_runtime(
        modules,
        runtime_enforcement=runtime_enforcement,
        bypass=bypass,
        mihomo_health=mihomo_health,
        xray_health=xray_health,
    )
    subjects = list_subjects_effective_summaries(
        limit=500,
        runtime_enforcement=runtime_enforcement,
        bypass_state=bypass,
    )
    system_subjects = [
        enrich_system_subject_summary(subject)
        for subject in subjects
        if str(subject.get("subject_type") or "") in {"docker", "host", "fwrouter"}
    ][:200]
    scoped_egress = summarize_scoped_subjects(subjects)
    scoped_egress_diagnostics = build_scoped_egress_diagnostics(
        summary=scoped_egress,
        runtime_enforcement=runtime_enforcement,
        bypass=bypass,
    )
    scoped_egress_readiness = build_scoped_egress_readiness(
        diagnostics=scoped_egress_diagnostics,
        runtime_enforcement=runtime_enforcement,
        bypass=bypass,
    )
    routing_drift = {
        "detected": not bool(runtime_enforcement.get("active_mode_matches_intent", True)),
        "code": (
            "ACTIVE_DATAPLANE_MODE_MISMATCH"
            if not bool(runtime_enforcement.get("active_mode_matches_intent", True))
            else None
        ),
        "expected_global_mode": str(
            routing.get("applied_mode") or routing.get("desired_mode") or "direct"
        ).lower(),
        "expected_selective_default": str(
            routing.get("selective_default") or "direct"
        ).lower(),
        "live_global_mode": runtime_enforcement.get("live_global_mode"),
        "live_selective_default": runtime_enforcement.get("live_selective_default"),
        "message": (
            "Persisted routing state does not match live dataplane mode."
            if not bool(runtime_enforcement.get("active_mode_matches_intent", True))
            else None
        ),
    }
    startup_automation = _build_startup_automation_status(
        startup_recovery_enabled=bool(settings.startup_recovery_enabled),
        runtime_enforcement=runtime_enforcement,
    )

    subject_counts_by_type: dict[str, int] = {}
    active_subject_count = 0
    subject_sample: list[dict[str, Any]] = []
    for subject in subjects:
        subject_type = str(subject["subject_type"])
        subject_counts_by_type[subject_type] = subject_counts_by_type.get(subject_type, 0) + 1
        if subject["is_active"]:
            active_subject_count += 1
        if len(subject_sample) < 10:
            subject_sample.append(
                {
                    "subject_id": subject["subject_id"],
                    "subject_type": subject["subject_type"],
                    "effective_mode": subject["effective_state"]["effective_mode"],
                    "dataplane_path": subject["effective_state"]["dataplane_path"],
                    "scoped_runtime": subject["effective_state"].get("scoped_runtime"),
                }
            )

    system_subject_counts = {"docker": 0, "host": 0, "fwrouter": 0}
    system_subject_active_count = 0
    system_subject_sample: list[dict[str, Any]] = []
    for subject in system_subjects:
        subject_type = str(subject["subject_type"])
        if subject_type in system_subject_counts:
            system_subject_counts[subject_type] += 1
        if subject["is_active"]:
            system_subject_active_count += 1
        if len(system_subject_sample) < 10:
            system_subject_sample.append(
                {
                    "subject_id": subject["subject_id"],
                    "subject_type": subject["subject_type"],
                    "visibility": subject.get("visibility"),
                    "effective_mode": subject["effective_state"]["effective_mode"],
                    "dataplane_path": subject["effective_state"]["dataplane_path"],
                }
            )

    return {
        "backend": {
            "layout": get_server_root_layout(),
            "database": database_summary,
        },
        "core_bypass": bypass,
        "modules": modules,
        "routing": routing,
        "dataplane": {
            "adapter": "nft-owned-table",
            "check_ok": bool((live_dataplane_payload or {}).get("ok")),
            "state": runtime_enforcement["enforcement_level"],
            "message": str((live_dataplane_payload or {}).get("message") or "Dataplane runtime summary unavailable."),
            "details": live_dataplane_payload or {},
            "drift": routing_drift,
            "bypass": bypass,
            "scoped_egress": scoped_egress_diagnostics,
            "scoped_egress_readiness": scoped_egress_readiness,
            **runtime_enforcement,
        },
        "mihomo": {
            "adapter": mihomo_health.details.get("adapter", "unknown"),
            "runtime_state": mihomo_health.runtime_state.value,
            "active_server_id": mihomo_health.active_server_id,
            "message": mihomo_health.message,
            "details": mihomo_health.details,
        },
        "xray": {
            "adapter": xray_health.details.get("adapter", "xray"),
            "runtime_state": xray_health.runtime_state.value,
            "message": xray_health.message,
            "forced_vpn_ready": bool(xray_health.details.get("forced_vpn_ready", False)),
            "traffic_available": bool(xray_health.details.get("traffic_available", False)),
            "details": xray_health.details,
        },
        "external_ingress": external_ingress_probes,
        "tailscale": _legacy_tailscale_runtime_summary(external_ingress_probes),
        "subscription": {
            "adapter": "http" if subscription_state.get("url") else "noop",
            "refresh_available": bool(subscription_state.get("url")),
            "status": subscription_status,
            "error_code": subscription_error_code,
            "message": subscription_message,
            "state": {
                **subscription_state,
                "url_saved": bool(subscription_state.get("url")),
                "metadata": compact_subscription_metadata(subscription_state.get("metadata"), redact_urls=True),
            },
        },
        "automation": {
            **startup_automation,
            "maintenance_scheduler": {
                "enabled": bool(settings.maintenance_scheduler_enabled),
                "status": "enabled" if settings.maintenance_scheduler_enabled else "disabled_by_config",
            },
            "subject_inventory_scheduler": {
                "enabled": bool(settings.subject_inventory_scheduler_enabled),
                "status": (
                    "enabled"
                    if settings.subject_inventory_scheduler_enabled
                    else "disabled_by_config"
                ),
                "interval_seconds": settings.subject_inventory_interval_seconds,
            },
            "runtime_convergence_scheduler": {
                "enabled": bool(settings.runtime_convergence_scheduler_enabled),
                "status": (
                    "enabled"
                    if settings.runtime_convergence_scheduler_enabled
                    else "disabled_by_config"
                ),
                "interval_seconds": settings.runtime_convergence_interval_seconds,
            },
            "watchdog_scheduler": {
                "enabled": bool(settings.watchdog_scheduler_enabled),
                "status": "enabled" if settings.watchdog_scheduler_enabled else "disabled_by_config",
            },
        },
        "scripts": {
            "adapter": "allowlist",
            "allowlist": DEFAULT_SCRIPT_RUNNER.list_specs(),
        },
        "subjects": {
            "total_count": len(subjects),
            "active_count": active_subject_count,
            "by_type": subject_counts_by_type,
            "sample": subject_sample,
        },
        "system_subjects": {
            "total_count": len(system_subjects),
            "active_count": system_subject_active_count,
            "by_type": system_subject_counts,
            "sample": system_subject_sample,
        },
        "traffic_accounting": get_traffic_accounting_state(),
    }


_RUNTIME_SUMMARY_DATAPLANE_METADATA_KEYS = frozenset(
    {
        "adapter",
        "check_ok",
        "state",
        "message",
        "details",
        "drift",
        "bypass",
        "scoped_egress",
        "scoped_egress_readiness",
    }
)


def _runtime_enforcement_from_summary(runtime: dict[str, Any]) -> dict[str, Any] | None:
    """Project enforcement fields from the already-built runtime snapshot.

    `dataplane` also contains summary-only metadata. Only the known enforcement
    contract is copied, and a bypass payload is retained only when bypass is
    explicitly active in both canonical projections. This extraction is
    coupled to the literal `dataplane` metadata keys above and the
    `**runtime_enforcement` expansion in `_build_runtime_summary`; update the
    exclusion set if either source projection changes.
    """

    dataplane = runtime.get("dataplane")
    if not isinstance(dataplane, dict):
        return None
    enforcement = {
        key: value
        for key, value in dataplane.items()
        if key not in _RUNTIME_SUMMARY_DATAPLANE_METADATA_KEYS
    }
    required = {
        "dataplane_capability",
        "capability",
        "enforcement_level",
        "traffic_enforcement_guaranteed",
        "supported_modes",
        "missing_runtime_requirements",
        "profile",
    }
    if (
        not required.issubset(enforcement)
        or not isinstance(enforcement.get("dataplane_capability"), str)
        or not isinstance(enforcement.get("capability"), str)
        or not isinstance(enforcement.get("enforcement_level"), str)
        or not isinstance(enforcement.get("supported_modes"), dict)
        or not all(
            key in enforcement["supported_modes"]
            and isinstance(enforcement["supported_modes"].get(key), bool)
            for key in ("direct", "selective", "vpn")
        )
        or not isinstance(enforcement.get("missing_runtime_requirements"), list)
        or not isinstance(enforcement.get("profile"), dict)
        or not isinstance(enforcement.get("traffic_enforcement_guaranteed"), bool)
    ):
        return None

    core_bypass = runtime.get("core_bypass")
    if not isinstance(core_bypass, dict) or not isinstance(core_bypass.get("enabled"), bool):
        return None
    bypass_active = enforcement.get("bypass_active")
    if bypass_active is not None and not isinstance(bypass_active, bool):
        return None
    if core_bypass.get("enabled") is True:
        bypass = dataplane.get("bypass")
        if (
            enforcement.get("enforcement_level") != ENFORCEMENT_LEVEL_BYPASS_DIRECT_SAFE
            or bypass_active is not True
            or not isinstance(bypass, dict)
            or bypass.get("enabled") is not True
        ):
            return None
        enforcement["bypass"] = bypass
    elif (
        enforcement.get("enforcement_level") == ENFORCEMENT_LEVEL_BYPASS_DIRECT_SAFE
        or bypass_active is True
    ):
        return None
    else:
        # The dataplane summary's literal `bypass` field is always the core
        # bypass projection, but only the active enforcement branch owns this
        # optional field in the enforcement DTO.
        enforcement.pop("bypass", None)
    return enforcement


def get_scoped_egress_runtime_summary(
    *, include_runtime_enforcement: bool = False,
) -> dict[str, Any]:
    runtime = get_runtime_summary()
    dataplane = runtime.get("dataplane") if isinstance(runtime.get("dataplane"), dict) else {}
    result = {
        "diagnostics": dataplane.get("scoped_egress", {}),
        "readiness": dataplane.get("scoped_egress_readiness", {}),
        "core_bypass": runtime.get("core_bypass", {}),
        "routing": runtime.get("routing", {}),
    }
    if include_runtime_enforcement:
        enforcement = _runtime_enforcement_from_summary(runtime)
        if enforcement is not None:
            result["runtime_enforcement"] = enforcement
    return result

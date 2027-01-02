"""Base classes for FWRouter v2 backend jobs."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Only these public operation names may be echoed by the headless summary.
# This is a display policy, never a list of jobs a client may submit.
PUBLIC_JOB_TYPES = frozenset({
    "noop", "runtime_probe", "apply_dry_run", "apply_mutation", "apply_control_plane_dry_run",
    "core_bypass", "maintenance_cleanup", "jobs_retention_cleanup", "server_ping_sweep",
    "expire_subject_overrides", "traffic_accounting_collect", "subject_inventory_sync",
    "rules_full_update", "global_fixed_server_apply", "xray_vpn_auto_reconcile",
    "xray_client_create", "xray_client_delete", "xray_subscription_profile_delete",
    "subscription_refresh_prepare", "subscription_refresh", "subscription_source_delete",
    "subscription_provider_operation", "subscription_vpn_auto_exclusive",
})


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp for job state."""

    return datetime.now(UTC)

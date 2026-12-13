from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen
from urllib.parse import urlsplit

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.external_connections_registry import get_external_connection
from fwrouter_api.services.logs import write_technical_log
from fwrouter_api.services.traffic import (
    _EXTERNAL_ACCOUNTING_CAPABILITY,
    _traffic_owner_identity,
    get_external_traffic_accounting_owner,
    record_traffic_samples,
)
from fwrouter_api.services.ui_display_settings import (
    UI_DISPLAY_SETTINGS_KEY,
    _json_loads,
)
from fwrouter_api.services.worker_lifecycle import WorkerLifecycle

ALLOWED_FILE_ROOT = Path("/var/lib/fwrouter-v2/external-collectors").resolve()
MAX_COLLECTOR_RESPONSE_BYTES = 256 * 1024
MAX_ACCOUNTING_RESPONSE_BYTES = 2 * 1024 * 1024

_SCHEDULER_WORKER = WorkerLifecycle()
_LAST_RUN_AT: dict[str, float] = {}


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_json_loads(raw: str) -> dict[str, Any]:
    loaded = json.loads(raw)
    if isinstance(loaded, dict):
        return loaded
    if isinstance(loaded, list):
        return {"items": loaded}
    raise ValueError("Collector JSON must be an object or list.")


def _load_interval_external_systems() -> list[dict[str, Any]]:
    from fwrouter_api.services.external_connections_registry import list_external_connections

    try:
        with db_session() as connection:
            row = connection.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (UI_DISPLAY_SETTINGS_KEY,),
            ).fetchone()
    except sqlite3.OperationalError:
        return []
    settings = _json_loads(row["value_json"]) if row else {}
    settings = settings if isinstance(settings, dict) else {}
    visibility = settings.get("system_visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    systems = []
    for system in list_external_connections(enabled_only=True):
        connection_id = str(system.get("connection_id") or "")
        config = system.get("collector_config") if isinstance(system.get("collector_config"), dict) else {}
        # Display visibility must not disable the explicitly selected accounting owner.
        if visibility.get(connection_id) is False and config.get("accounting_source") is not True:
            continue
        if system.get("refresh_mode") != "interval":
            continue
        if system.get("integration_mode") == "api_push":
            continue
        systems.append(system)
    return systems


def _collector_config(system: dict[str, Any]) -> dict[str, Any]:
    config = system.get("collector_config")
    return config if isinstance(config, dict) else {}


def _read_http_json(url: str, timeout_seconds: int) -> dict[str, Any]:
    request = Request(url, headers={"accept": "application/json", "user-agent": "FWRouterExternalCollector/1.0"})
    with urlopen(request, timeout=timeout_seconds) as response:
        raw = response.read(MAX_COLLECTOR_RESPONSE_BYTES + 1)
        if len(raw) > MAX_COLLECTOR_RESPONSE_BYTES:
            raise ValueError("Collector response is too large.")
        if response.status >= 400:
            raise ValueError(f"Collector returned HTTP {response.status}.")
    return _safe_json_loads(raw.decode("utf-8"))


def _read_local_accounting_json(url: str, timeout_seconds: int) -> dict[str, Any]:
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not parsed.path.startswith("/") or parsed.path.startswith("//")
            or ".." in parsed.path or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 5):
        raise ValueError("Accounting endpoint must use bounded loopback HTTP.")
    request = Request(url, headers={"accept": "application/json", "user-agent": "FWRouterTraffic/1.0"})
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    with opener.open(request, timeout=timeout_seconds) as response:
        raw = response.read(MAX_ACCOUNTING_RESPONSE_BYTES + 1)
        if len(raw) > MAX_ACCOUNTING_RESPONSE_BYTES:
            raise ValueError("Accounting source response is too large.")
        if response.status >= 400:
            raise ValueError(f"Accounting source returned HTTP {response.status}.")
    return _safe_json_loads(raw.decode("utf-8"))


class _NoRedirectHandler(HTTPRedirectHandler):
    """Reject redirects for the fixed local accounting endpoint."""

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raise ValueError("Accounting source redirects are not allowed.")

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _read_file_json(path_value: str) -> dict[str, Any]:
    path = Path(path_value).expanduser().resolve()
    if not path.is_relative_to(ALLOWED_FILE_ROOT):
        raise ValueError(f"Collector file must be inside {ALLOWED_FILE_ROOT}.")
    raw = path.read_text(encoding="utf-8")[: MAX_COLLECTOR_RESPONSE_BYTES + 1]
    if len(raw) > MAX_COLLECTOR_RESPONSE_BYTES:
        raise ValueError("Collector file is too large.")
    return _safe_json_loads(raw)


def _run_command_json(script_id: str, *, extra_args: list[str], timeout_seconds: int) -> dict[str, Any]:
    result = DEFAULT_SCRIPT_RUNNER.run(
        script_id,
        extra_args=extra_args,
        timeout_seconds=timeout_seconds,
    )
    if not result.ok:
        raise ValueError(result.stderr.strip() or f"Collector script failed: {script_id}")
    return _safe_json_loads(result.stdout)


def _payload_samples(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_samples = payload.get("traffic_samples") or payload.get("samples") or []
    if not isinstance(raw_samples, list):
        return []
    return [item for item in raw_samples if isinstance(item, dict)]


def _validate_accounting_snapshot(system: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
    config = _collector_config(system)
    from fwrouter_api.adapters.metrics import select_metrics_adapter
    adapter = select_metrics_adapter(str(system.get("runtime_type") or ""))
    url = urlsplit(str(config.get("url") or ""))
    if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"}
            or url.username or url.password or url.path not in {"", "/", adapter.get("snapshot_path")} or url.query or url.fragment):
        raise ValueError("Accounting source must use a loopback HTTP base URL.")
    if payload.get("schema_version") != 1 or payload.get("source") != adapter["source"] or payload.get("source_complete") is not True:
        raise ValueError("Accounting source snapshot is incomplete or unsupported.")
    if str(payload.get("status") or "").lower() != "ok":
        raise ValueError("Accounting source reports an unhealthy snapshot.")
    if not str(payload.get("snapshot_id") or "").strip():
        raise ValueError("Accounting source snapshot_id is required.")
    try:
        inventory_revision = int(payload.get("inventory_revision"))
        sampled_at = datetime.fromisoformat(str(payload.get("sampled_at") or "").replace("Z", "+00:00"))
        if sampled_at.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Accounting source revision or sampled_at is invalid.")
    age = (datetime.now(timezone.utc) - sampled_at.astimezone(timezone.utc)).total_seconds()
    interval = max(30, int(config.get("interval_seconds") or 300))
    if inventory_revision < 0 or age > max(120, interval * 2) or age < -15:
        raise ValueError("Accounting source snapshot is stale or future-dated.")
    from fwrouter_api.services.native_traffic_export import native_traffic_bindings
    from fwrouter_api.services.subjects import list_subjects

    bindings_payload = native_traffic_bindings()
    if bindings_payload.get("complete") is not True or inventory_revision != bindings_payload.get("inventory_revision"):
        raise ValueError("Accounting source inventory is partial or changed during collection.")
    expected = {item["counter_key"]: item for item in bindings_payload.get("bindings", [])}
    xray_subjects = {
        str(subject.get("subject_id")) for subject in list_subjects(
            subject_type="explicit_external_client", is_active=True, include_deleted=False,
            include_detail=False, limit=500,
        )
    }
    samples = payload.get("traffic_samples")
    if not isinstance(samples, list) or len(samples) > 4096:
        raise ValueError("Accounting source traffic_samples is invalid.")
    validated = []
    seen: set[str] = set()
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("Accounting source contains a malformed sample.")
        key = str(sample.get("counter_key") or "")
        subject = str(sample.get("subject_id") or "")
        path = str(sample.get("path") or "")
        binding = expected.get(key)
        valid_binding = bool(binding) and binding.get("subject_id") == subject and binding.get("path") == path
        valid_xray = key == f"xray:subject:{subject}" and subject in xray_subjects and path == "vpn"
        direction_valid = (
            valid_xray
            or (valid_binding and binding.get("direction") == "rx" and sample.get("tx_bytes") == 0)
            or (valid_binding and binding.get("direction") == "tx" and sample.get("rx_bytes") == 0)
        )
        if (not (valid_binding or valid_xray) or not direction_valid or key in seen or not subject
                or path not in {"direct", "vpn", "blocked"}
                or type(sample.get("rx_bytes")) is not int or sample["rx_bytes"] < 0
                or type(sample.get("tx_bytes")) is not int or sample["tx_bytes"] < 0):
            raise ValueError("Accounting source contains invalid counter identity or values.")
        seen.add(key)
        item = dict(sample)
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        counter_epoch = metadata.get("counter_epoch")
        if not isinstance(counter_epoch, str) or not counter_epoch or len(counter_epoch) > 256:
            raise ValueError("Accounting source counter epoch is missing or invalid.")
        item["metadata"] = {"source": "nftables" if valid_binding else "xray_api",
                            "scope": "subject_policy_classified" if valid_binding else "client",
                            "counter_epoch": counter_epoch,
                            "inventory_revision": inventory_revision,
                            "sampled_at": sampled_at.astimezone(timezone.utc).isoformat(),
                            "accounting_epoch": str(payload.get("snapshot_id"))}
        validated.append(item)
    if set(expected) - seen:
        raise ValueError("Accounting source omitted one or more active native counters.")
    expected_xray = {f"xray:subject:{subject}" for subject in xray_subjects}
    if expected_xray - seen:
        raise ValueError("Accounting source omitted one or more active Xray counters.")
    return validated


def _payload_summary(payload: dict[str, Any]) -> dict[str, Any]:
    clients = payload.get("clients")
    items = payload.get("items")
    return {
        "status": str(payload.get("status") or payload.get("state") or "ok"),
        "clients_count": len(clients) if isinstance(clients, list) else None,
        "items_count": len(items) if isinstance(items, list) else None,
        "traffic_samples_count": len(_payload_samples(payload)),
        "details": payload.get("details") if isinstance(payload.get("details"), dict) else {},
    }


def run_external_connection_collector(
    connection_id: str,
    *,
    dry_run: bool = True,
    requested_by: str = "external_collector",
) -> dict[str, Any]:
    system = get_external_connection(connection_id)
    if not system:
        return {"ok": False, "error_code": "EXTERNAL_CONNECTION_NOT_FOUND"}

    integration_mode = str(system.get("integration_mode") or "api_push")
    refresh_mode = str(system.get("refresh_mode") or "on_change")
    config = _collector_config(system)
    identity = system.get("identity") if isinstance(system.get("identity"), dict) else {}
    resolved_connection_id = str(system.get("connection_id") or "")
    if not resolved_connection_id:
        return {"ok": False, "error_code": "EXTERNAL_CONNECTION_ID_REQUIRED"}
    collector_name = str(identity.get("collector") or f"external_connection:{resolved_connection_id}")

    if integration_mode == "api_push":
        return {
            "ok": True,
            "skipped": True,
            "reason": "api_push_waits_for_external_updates",
            "system_id": system.get("system_id"),
            "connection_id": resolved_connection_id,
            "integration_mode": integration_mode,
            "refresh_mode": refresh_mode,
            "collected_at": _utc_timestamp(),
        }

    captured_owner_identity = _traffic_owner_identity(system) if config.get("accounting_source") is True else None
    try:
        timeout_seconds = int(config.get("timeout_seconds") or 5)
        if integration_mode == "http_poll":
            if bool(config.get("accounting_source")):
                from fwrouter_api.adapters.metrics import select_metrics_adapter
                base = urlsplit(str(config.get("url") or ""))
                adapter = select_metrics_adapter(str(system.get("runtime_type") or ""))
                endpoint = base._replace(path=adapter["snapshot_path"])
                payload = _read_local_accounting_json(endpoint.geturl(), timeout_seconds)
            else:
                payload = _read_http_json(str(config.get("url") or ""), timeout_seconds)
        elif integration_mode == "file_read":
            payload = _read_file_json(str(config.get("path") or ""))
        elif integration_mode == "command_probe":
            extra_args = config.get("extra_args") if isinstance(config.get("extra_args"), list) else []
            payload = _run_command_json(
                str(config.get("script_id") or ""),
                extra_args=[str(item) for item in extra_args],
                timeout_seconds=timeout_seconds,
            )
        else:
            return {"ok": False, "error_code": "UNSUPPORTED_INTEGRATION_MODE", "integration_mode": integration_mode}
    except (OSError, URLError, ValueError, ScriptRunnerError, json.JSONDecodeError) as exc:
        failure = {
            "ok": False,
            "error_code": "EXTERNAL_COLLECTOR_FAILED",
            "error_message": str(exc),
            "system_id": system.get("system_id"),
            "connection_id": resolved_connection_id,
            "integration_mode": integration_mode,
            "refresh_mode": refresh_mode,
        }
        write_technical_log(
            component="external-collector",
            level="warning",
            event_type="external_collector_failed",
            message="External connection collector failed.",
            details=failure,
            dedupe_key=f"external_collector_failed:{resolved_connection_id}:{integration_mode}:{str(exc)[:120]}",
            cooldown_seconds=300,
        )
        return failure

    traffic_result = None
    samples = _payload_samples(payload)
    owner = get_external_traffic_accounting_owner()
    if captured_owner_identity is not None and _traffic_owner_identity(owner) != captured_owner_identity:
        return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED", "connection_id": resolved_connection_id}
    is_owner = bool(owner) and owner.get("connection_id") == resolved_connection_id
    if is_owner:
        try:
            samples = _validate_accounting_snapshot(system, payload)
        except ValueError as exc:
            return {"ok": False, "error_code": "EXTERNAL_ACCOUNTING_SNAPSHOT_INVALID", "error_message": str(exc),
                    "connection_id": resolved_connection_id}
    if samples and bool(config.get("apply_traffic")) and not dry_run:
        traffic_result = record_traffic_samples(
            samples,
            collector=collector_name,
            dry_run=False,
            _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY if is_owner else None,
            _expected_owner_identity=captured_owner_identity,
        )
        if is_owner and not traffic_result.get("ok"):
            return {"ok": False, "error_code": "EXTERNAL_ACCOUNTING_INGEST_FAILED", "connection_id": resolved_connection_id,
                    "traffic_result": traffic_result}

    if refresh_mode == "interval" and not dry_run and (not is_owner or (traffic_result is not None and traffic_result.get("ok"))):
        from fwrouter_api.services.external_connections_registry import mark_external_connection_seen

        # This timestamp records a successful collector execution only. Provider
        # payloads may contain sensitive or bulky data and are intentionally not persisted.
        mark_external_connection_seen(resolved_connection_id)

    return {
        "ok": True,
        "system_id": system.get("system_id"),
        "connection_id": resolved_connection_id,
        "integration_mode": integration_mode,
        "refresh_mode": refresh_mode,
        "dry_run": dry_run,
        "collected_at": _utc_timestamp(),
        "payload_summary": _payload_summary(payload),
        "traffic_result": traffic_result,
    }


def run_due_external_collectors_once(*, now: float | None = None) -> list[dict[str, Any]]:
    current = time.monotonic() if now is None else now
    results: list[dict[str, Any]] = []
    for system in _load_interval_external_systems():
        connection_id = str(system.get("connection_id") or "")
        if not connection_id:
            continue
        config = _collector_config(system)
        interval = max(30, int(config.get("interval_seconds") or 300))
        last_run = _LAST_RUN_AT.get(connection_id, 0.0)
        if current - last_run < interval:
            continue
        _LAST_RUN_AT[connection_id] = current
        results.append(
            run_external_connection_collector(
                connection_id,
                dry_run=False,
                requested_by="external_collector_scheduler",
            )
        )
    return results


def clear_external_connection_collector_state(connection_id: str) -> None:
    normalized = str(connection_id or "").strip()
    if normalized:
        _LAST_RUN_AT.pop(normalized, None)


def external_connection_collector_last_run(connection_id: str) -> float | None:
    normalized = str(connection_id or "").strip()
    return _LAST_RUN_AT.get(normalized) if normalized else None


def _external_collector_scheduler_loop() -> None:
    settings = get_settings()
    interval = settings.external_collector_check_interval_seconds
    while not _SCHEDULER_WORKER.stop_event.wait(interval):
        try:
            run_due_external_collectors_once()
        except Exception as exc:
            write_technical_log(
                component="external-collector",
                level="error",
                event_type="external_collector_scheduler_failed",
                message="External collector scheduler failed.",
                details={"error_message": str(exc)},
            )


def start_external_collector_scheduler() -> bool:
    settings = get_settings()
    if not settings.external_collector_scheduler_enabled:
        return False
    return _SCHEDULER_WORKER.start(
        _external_collector_scheduler_loop,
        name="fwrouter-external-collector-scheduler",
        thread_factory=threading.Thread,
    )


def stop_external_collector_scheduler(*, timeout_seconds: float = 2.0) -> bool:
    return _SCHEDULER_WORKER.stop(timeout_seconds=timeout_seconds)

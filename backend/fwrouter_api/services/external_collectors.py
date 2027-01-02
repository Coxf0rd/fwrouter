from __future__ import annotations

import inspect
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fwrouter_api.adapters.external_services.payloads import select_payload_adapter
from fwrouter_api.adapters.external_services.roles import ROLE_OPERATIONS, connection_role
from fwrouter_api.adapters.http_transport import read_json_bytes
from fwrouter_api.adapters.registry import AdapterContractError
from fwrouter_api.adapters.metrics import accounting_endpoint, read_metrics_response
from fwrouter_api.adapters.metrics_contract import MetricsAdapterError, decode_metrics_object, require_metrics_version
from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.external_connections_registry import collection_identity, get_external_connection
from fwrouter_api.services.external_provider_registry import external_ingress_provider_contracts
from fwrouter_api.services.logs import write_technical_log
from fwrouter_api.services.artifacts import ArtifactTooLarge, decode_artifact_json, read_regular_artifact
from fwrouter_api.adapters.dns_events import dns_endpoint
from fwrouter_api.adapters.dns_events_contract import (
    DnsEventsAdapterError, MAX_BATCH_BYTES, decode_dns_events_json,
)
from fwrouter_api.services.dns_events import ingest_dns_events
from fwrouter_api.services.traffic import (
    ExternalTrafficOwnerConflict,
    MAX_ACCOUNTING_SAMPLES,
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
    loaded = decode_artifact_json(raw)
    if isinstance(loaded, dict):
        return loaded
    if isinstance(loaded, list):
        return {"items": loaded}
    raise ValueError("Collector JSON must be an object or list.")


def _collection_role(system: dict[str, Any]) -> str:
    from fwrouter_api.services.runtime_adapters import runtime_role_for_replacement_target

    return connection_role(system, runtime_role_for_replacement_target)


def _collection_supported(system: dict[str, Any]) -> bool:
    return system.get("enabled") is not False and bool(ROLE_OPERATIONS[_collection_role(system)])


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
        # Hiding a configured source in the dashboard must not disable collection.
        if (visibility.get(connection_id) is False and config.get("accounting_source") is not True
                and config.get("dns_events_source") is not True):
            continue
        if system.get("refresh_mode") != "interval":
            continue
        if system.get("integration_mode") == "api_push" or not _collection_supported(system):
            continue
        systems.append(system)
    return systems


def _collector_config(system: dict[str, Any]) -> dict[str, Any]:
    config = system.get("collector_config")
    return config if isinstance(config, dict) else {}


def _read_http_json(url: str, timeout_seconds: int) -> dict[str, Any]:
    raw = read_json_bytes(url, timeout=timeout_seconds, limit=MAX_COLLECTOR_RESPONSE_BYTES)
    return _safe_json_loads(raw.decode("utf-8"))


def _read_local_accounting_json(url: str, timeout_seconds: int) -> dict[str, Any]:
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not parsed.path.startswith("/") or parsed.path.startswith("//")
            or ".." in parsed.path or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 5):
        raise ValueError("Accounting endpoint must use bounded loopback HTTP.")
    raw = read_metrics_response(url, timeout=timeout_seconds, limit=MAX_ACCOUNTING_RESPONSE_BYTES)
    return decode_metrics_object(raw)


def _read_file_json(path_value: str) -> dict[str, Any]:
    path = Path(path_value).expanduser().resolve()
    if not path.is_relative_to(ALLOWED_FILE_ROOT):
        raise ValueError(f"Collector file must be inside {ALLOWED_FILE_ROOT}.")
    try:
        raw = read_regular_artifact(path, maximum_bytes=MAX_COLLECTOR_RESPONSE_BYTES)
    except ArtifactTooLarge as exc:
        raise ValueError("Collector response is too large.") from exc
    return _safe_json_loads(raw.decode("utf-8"))


def _run_command_json(script_id: str, *, extra_args: list[str], timeout_seconds: int) -> dict[str, Any]:
    # A script allowed to the Core writer is not thereby a collector.
    if not script_id or not any(
        script_id == (contract.get("collector_config") or {}).get("script_id")
        for contract in external_ingress_provider_contracts()
    ):
        raise ScriptRunnerError("Command not registered for external collection.")
    result = DEFAULT_SCRIPT_RUNNER.run(
        script_id,
        extra_args=extra_args,
        timeout_seconds=timeout_seconds,
    )
    if not result.ok:
        raise ValueError("External collector command failed.")
    return _safe_json_loads(result.stdout)


def _payload_samples(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_samples = payload.get("traffic_samples") or payload.get("samples") or []
    if not isinstance(raw_samples, list):
        return []
    return [item for item in raw_samples if isinstance(item, dict)]


def _validate_accounting_snapshot(system: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
    config = _collector_config(system)
    adapter, _, _ = accounting_endpoint(str(system.get("runtime_type") or ""), config)
    require_metrics_version(payload)
    if payload.get("source") != adapter["source"] or payload.get("source_complete") is not True:
        raise ValueError("Accounting source snapshot is incomplete or unsupported.")
    if str(payload.get("status") or "").lower() != "ok":
        raise ValueError("Accounting source reports an unhealthy snapshot.")
    snapshot_id = payload.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id.isprintable() or not snapshot_id.strip() or len(snapshot_id) > 256:
        raise ValueError("Accounting source snapshot_id is required.")
    try:
        inventory_revision = payload.get("inventory_revision")
        if type(inventory_revision) is not int:
            raise ValueError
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

    bindings_payload = native_traffic_bindings(include_clients=True)
    if bindings_payload.get("complete") is not True or inventory_revision != bindings_payload.get("inventory_revision"):
        raise ValueError("Accounting source inventory is partial or changed during collection.")
    bindings = bindings_payload["bindings"]
    expected = {item["counter_key"]: item for item in bindings}
    client_counters = bindings_payload.get("client_counters")
    if len(expected) != len(bindings) or not isinstance(client_counters, dict) or expected.keys() & client_counters.keys():
        raise ValueError("Client counter inventory is incomplete or ambiguous.")
    samples = payload.get("traffic_samples")
    if not isinstance(samples, list) or len(samples) > MAX_ACCOUNTING_SAMPLES:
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
        client = client_counters.get(key)
        valid_client = bool(client) and client["subject_id"] == subject and client["path"] == path
        direction_valid = (
            valid_client
            or (valid_binding and binding.get("direction") == "rx" and sample.get("tx_bytes") == 0)
            or (valid_binding and binding.get("direction") == "tx" and sample.get("rx_bytes") == 0)
        )
        if (not (valid_binding or valid_client) or not direction_valid or key in seen or not subject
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
        item["metadata"] = {"source": "nftables" if valid_binding else client["source"],
                            "scope": "subject_policy_classified" if valid_binding else "client",
                            "counter_epoch": counter_epoch,
                            "inventory_revision": inventory_revision,
                            "sampled_at": sampled_at.astimezone(timezone.utc).isoformat(),
                            "accounting_epoch": str(payload.get("snapshot_id"))}
        validated.append(item)
    if set(expected) - seen:
        raise ValueError("Accounting source omitted one or more active native counters.")
    if client_counters.keys() - seen:
        raise ValueError("Accounting source omitted one or more active client counters.")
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
    resolved_connection_id = str(system.get("connection_id") or "")
    if not resolved_connection_id:
        return {"ok": False, "error_code": "EXTERNAL_CONNECTION_ID_REQUIRED"}
    collector_name = f"external_connection:{resolved_connection_id}"
    if config.get("accounting_source") and system.get("enabled") is False:
        return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED",
                "connection_id": resolved_connection_id}
    if not _collection_supported(system):
        return {"ok": False, "error_code": "EXTERNAL_COLLECTION_UNSUPPORTED",
                "connection_id": resolved_connection_id}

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

    captured_connection = collection_identity(system)
    role = _collection_role(system)
    captured_owner_identity = None
    if config.get("accounting_source"):
        try:
            selected_owner = get_external_traffic_accounting_owner()
        except ExternalTrafficOwnerConflict:
            return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_OWNER_CONFLICT",
                    "connection_id": resolved_connection_id}
        captured_owner_identity = _traffic_owner_identity(system)
        if (config["accounting_source"] is not True or system.get("enabled") is not True
                or integration_mode != "http_poll" or refresh_mode != "interval"
                or captured_owner_identity != _traffic_owner_identity(selected_owner)):
            return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED",
                    "connection_id": resolved_connection_id}
    try:
        decoder = None
        dns_source = dns_url = None
        if config.get("dns_events_source"):
            dns_source, dns_url = dns_endpoint(system)
        elif captured_owner_identity is None:
            decoder = select_payload_adapter(config, role)
        elif "payload_adapter" in config:
            raise AdapterContractError("EXTERNAL_ACCOUNTING_DECODER_FORBIDDEN")
        timeout_seconds = int(config.get("timeout_seconds") or 5)
        if integration_mode == "http_poll":
            if dns_url is not None:
                payload = decode_dns_events_json(
                    read_json_bytes(dns_url, timeout=timeout_seconds, limit=MAX_BATCH_BYTES)
                )
            elif captured_owner_identity is not None:
                adapter, base, timeout_seconds = accounting_endpoint(str(system.get("runtime_type") or ""), config)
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
        if decoder is not None:
            payload = decoder.normalize(payload, role)
    except (OSError, ValueError, ScriptRunnerError) as exc:
        failure = {
            "ok": False,
            "error_code": "EXTERNAL_COLLECTOR_FAILED",
            "error_message": "External collector request or payload validation failed.",
            "system_id": system.get("system_id"),
            "connection_id": resolved_connection_id,
            "integration_mode": integration_mode,
            "refresh_mode": refresh_mode,
        }
        if isinstance(exc, (MetricsAdapterError, AdapterContractError, DnsEventsAdapterError)):
            failure["adapter_error_code"] = exc.code
        write_technical_log(
            component="external-collector",
            level="warning",
            event_type="external_collector_failed",
            message="External connection collector failed.",
            details=failure,
            dedupe_key=f"external_collector_failed:{resolved_connection_id}:{integration_mode}:{failure.get('adapter_error_code', type(exc).__name__)}",
            cooldown_seconds=300,
        )
        return failure

    traffic_result = None
    dns_result = None
    samples = [] if dns_source is not None else _payload_samples(payload)
    try:
        owner = get_external_traffic_accounting_owner() if dns_source is None else None
    except ExternalTrafficOwnerConflict:
        return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_OWNER_CONFLICT",
                "connection_id": resolved_connection_id}
    if captured_owner_identity is not None and _traffic_owner_identity(owner) != captured_owner_identity:
        return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED", "connection_id": resolved_connection_id}
    if (collection_identity(get_external_connection(resolved_connection_id)) != captured_connection
            or _collection_role(system) != role):
        return {"ok": False, "error_code": "EXTERNAL_CONNECTION_CHANGED", "connection_id": resolved_connection_id}
    if dns_source is not None:
        try:
            dns_result = ingest_dns_events(
                payload, system=system, expected_source=dns_source, dry_run=dry_run,
            )
        except (ValueError, TypeError, OverflowError, OSError, sqlite3.Error) as exc:
            return {
                "ok": False, "error_code": "DNS_EVENTS_INGEST_FAILED",
                "error_message": "DNS observation batch could not be accepted.",
                "connection_id": resolved_connection_id,
                "adapter_error_code": exc.code if isinstance(exc, DnsEventsAdapterError) else "DNS_EVENTS_STORE",
            }
    is_owner = captured_owner_identity is not None
    if is_owner:
        try:
            samples = _validate_accounting_snapshot(system, payload)
        except ValueError as exc:
            return {"ok": False, "error_code": "EXTERNAL_ACCOUNTING_SNAPSHOT_INVALID", "error_message": str(exc),
                    "connection_id": resolved_connection_id,
                    **({"adapter_error_code": exc.code} if isinstance(exc, MetricsAdapterError) else {})}
    if samples and bool(config.get("apply_traffic")) and not dry_run:
        traffic_result = record_traffic_samples(
            samples,
            collector=collector_name,
            dry_run=False,
            _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY if is_owner else None,
            _expected_owner_identity=captured_owner_identity,
            _expected_connection_identity=captured_connection,
        )
        if not traffic_result.get("ok"):
            return {"ok": False, "error_code": "EXTERNAL_ACCOUNTING_INGEST_FAILED", "connection_id": resolved_connection_id,
                    "traffic_result": traffic_result}

    if refresh_mode == "interval" and not dry_run and (not is_owner or (traffic_result is not None and traffic_result.get("ok"))):
        from fwrouter_api.services.external_connections_registry import mark_external_connection_seen

        # This timestamp records a successful collector execution only. Provider
        # payloads may contain sensitive or bulky data and are intentionally not persisted.
        # Keep older registry hooks usable for downstream integrations that
        # still expose the one-argument heartbeat callback. The built-in
        # registry receives the identity fence whenever its signature supports it.
        try:
            parameters = inspect.signature(mark_external_connection_seen).parameters
            supports_identity = (
                "expected_identity" in parameters
                or any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
            )
        except (TypeError, ValueError):
            supports_identity = True
        marked = (
            mark_external_connection_seen(
                resolved_connection_id, expected_identity=captured_connection,
            )
            if supports_identity
            else mark_external_connection_seen(resolved_connection_id)
        )
        if marked is False:
            return {"ok": False, "error_code": "EXTERNAL_CONNECTION_CHANGED", "connection_id": resolved_connection_id}

    return {
        "ok": True,
        "system_id": system.get("system_id"),
        "connection_id": resolved_connection_id,
        "integration_mode": integration_mode,
        "refresh_mode": refresh_mode,
        **({"dns_events": dns_result} if dns_result is not None else {}),
        "dry_run": dry_run,
        "collected_at": _utc_timestamp(),
        "payload_summary": {"status": "ok"} if dns_result is not None else _payload_summary(payload),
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
        default_interval = 60 if config.get("dns_events_source") is True else 300
        interval = max(30, int(config.get("interval_seconds") or default_interval))
        last_run = _LAST_RUN_AT.get(connection_id)
        if last_run is not None and current - last_run < interval:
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

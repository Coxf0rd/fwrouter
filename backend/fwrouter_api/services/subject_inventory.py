from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptResult, ScriptRunnerError
from fwrouter_api.adapters.xray import DEFAULT_XRAY_ADAPTER
from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.artifacts import decode_artifact_json
from fwrouter_api.services.external_ingress import external_ingress_clients_from_script_result
from fwrouter_api.services.external_source_observations import (
    enabled_ingress_connections, external_subject_id, ingress_probe_enabled, provider_address,
)
from fwrouter_api.services.logs import write_operational_log, write_technical_log
from fwrouter_api.services.subject_taxonomy import (
    EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE,
    EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE,
    EXTERNAL_INGRESS_SUBJECT_TYPES,
    external_ingress_contract,
    normalize_subject_type,
    SUBJECT_ROLE_BY_TYPE,
    subject_slug,
    stored_subject_types_for_filter,
)


CLIENT_SUBJECT_TYPES = {"lan", EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE, EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE}
SYSTEM_SUBJECT_TYPES = {"docker", "host", "fwrouter"}
DEFAULT_DESIRED_MODE_BY_TYPE = {
    "lan": "global",
    EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE: "global",
    EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE: "enabled",
    "docker": "direct",
    "host": "direct",
    "fwrouter": "direct",
}
DETAIL_TABLE_BY_TYPE = {
    "lan": "subject_lan",
    "docker": "subject_docker",
    "host": "subject_host",
    "fwrouter": "subject_fwrouter",
}
INACTIVE_RUNTIME_BY_TYPE = {
    "lan": "inactive",
    EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE: "inactive",
    EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE: "inactive",
    "docker": "missing",
    "host": "missing",
    "fwrouter": "missing",
}


@dataclass(frozen=True)
class SubjectInventoryRecord:
    subject_id: str
    subject_type: str
    stable_key: str
    display_name: str
    desired_mode: str
    runtime_state: str
    is_active: bool
    alias: str | None
    metadata: dict[str, Any]
    detail: dict[str, Any]
    implementation_kind: str | None = None


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _sql_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def _subject_role(subject_type: str) -> str:
    return SUBJECT_ROLE_BY_TYPE.get(normalize_subject_type(subject_type), "unknown")


def _docker_snapshot(stdout: str) -> list[dict[str, Any]]:
    """Only a complete, unambiguous snapshot can retire a saved Docker subject."""
    items: list[dict[str, Any]] = []
    identities: set[str] = set()
    for line in stdout.splitlines():
        if not line.strip():
            continue
        item = decode_artifact_json(line)
        if not isinstance(item, dict):
            raise ValueError("Invalid Docker record")
        container_id = item.get("ID") or item.get("Id")
        inspect = item.get("Inspect")
        full_id = inspect.get("Id") if isinstance(inspect, dict) else None
        if (not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{12,64}", container_id)
                or not isinstance(full_id, str) or not re.fullmatch(r"[a-f0-9]{64}", full_id)
                or not full_id.startswith(container_id)):
            raise ValueError("Incomplete Docker inspect")
        identity = _docker_subject_id(item)
        if identity in identities:
            raise ValueError("Ambiguous Docker identity")
        identities.add(identity)
        items.append(item)
    return items


def _compose_identity(item: dict[str, Any]) -> tuple[str, str]:
    labels = item.get("Labels")
    if not isinstance(labels, dict):
        raise ValueError("Missing inspected Docker labels")
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    if not isinstance(project, str) or not isinstance(service, str):
        raise ValueError("Invalid Docker Compose labels")
    project, service = project.strip(), service.strip()
    if (project or service) and not (subject_slug(project) and subject_slug(service)):
        raise ValueError("Incomplete Docker Compose identity")
    return project, service


def _docker_subject_id(item: dict[str, Any]) -> str:
    project, service = _compose_identity(item)
    container_name = str(item.get("Names") or item.get("Name") or item.get("container_name") or "").strip()
    if project and service:
        return f"docker:{subject_slug(project)}:{subject_slug(service)}"
    stable = subject_slug(container_name) if container_name else item["Inspect"]["Id"]
    if not stable:
        raise ValueError("Invalid Docker container name")
    return f"docker:{stable}"


def _extract_docker_records(result: ScriptResult) -> tuple[list[SubjectInventoryRecord], dict[str, Any]]:
    rows = _docker_snapshot(result.stdout)
    records: list[SubjectInventoryRecord] = []

    for item in rows:
        if not isinstance(item, dict):
            continue
        project, service = _compose_identity(item)
        container_name = str(item.get("Names") or item.get("Name") or item.get("container_name") or "").strip()
        container_id = item["Inspect"]["Id"]
        image_name = str(item.get("Image") or item.get("ImageName") or "").strip()
        display_name = service or container_name or image_name or container_id or "docker-service"
        stable_key = _docker_subject_id(item)
        subject_id = stable_key
        metadata = {
            "source": result.script_id,
            "status": item.get("State") or item.get("Status"),
            "network_mode": item.get("NetworkMode"),
            "collected_at": _utc_timestamp(),
        }
        detail = {
            "compose_project": project or None,
            "compose_service": service or None,
            "container_name": container_name or None,
            "container_id": container_id or None,
            "image_name": image_name or None,
            "ip_address": item.get("IPAddress") or None,
            "network_name": item.get("NetworkName") or None,
            "source_json": item,
        }
        records.append(
            SubjectInventoryRecord(
                subject_id=subject_id,
                subject_type="docker",
                stable_key=stable_key,
                display_name=display_name,
                desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE["docker"],
                runtime_state="running",
                is_active=True,
                alias=container_name or None,
                metadata=metadata,
                detail=detail,
            )
        )

    return records, {"script_id": result.script_id, "rows_count": len(rows)}


def _discover_lan_records() -> tuple[list[SubjectInventoryRecord], bool]:
    """Read MAC-keyed DHCPv4 leases and report whether the snapshot can prove absence."""
    import re
    from ipaddress import IPv4Address

    hex_id = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2})*", re.IGNORECASE)
    hw_address = re.compile(
        r"(?:[0-9a-f]{2}(?::[0-9a-f]{2}){5}|[0-9a-f]{2}-[0-9a-f]{2}(?::[0-9a-f]{2})*)"
    )
    leases_path = Path("/var/lib/misc/dnsmasq.leases")
    records: list[SubjectInventoryRecord] = []
    complete = True
    try:
        content = leases_path.read_text(encoding="utf-8", errors="surrogateescape")
        complete = not content or content.endswith("\n") or not content.strip()
        for line in content.split("\n"):
            parts = line.split()
            if not parts:
                continue
            if len(parts) == 2 and parts[0] == "duid" and hex_id.fullmatch(parts[1]):
                continue  # Server DUID is metadata, not a lease.
            if len(parts) != 5:
                complete = False
                continue
            expiry, hardware_address, ip, hostname, client_id = parts
            mac = hardware_address.lower()
            if (
                not (expiry.isascii() and expiry.isdecimal())
                or not hw_address.fullmatch(mac)
                or not hostname.isprintable()
                or (client_id != "*" and not hex_id.fullmatch(client_id))
            ):
                complete = False
                continue
            try:
                IPv4Address(ip)
            except ValueError:
                complete = False
                continue
            if hostname == "*":
                hostname = ""

            subject_id = f"lan:{subject_slug(mac)}"
            records.append(
                SubjectInventoryRecord(
                    subject_id=subject_id,
                    subject_type="lan",
                    stable_key=subject_id,
                    display_name=hostname or ip or mac,
                    desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE["lan"],
                    runtime_state="active",
                    is_active=True,
                    alias=hostname or None,
                    metadata={"source": "dnsmasq_leases", "collected_at": _utc_timestamp()},
                    detail={
                        "mac_address": mac or None,
                        "ip_address": ip or None,
                        "hostname": hostname or None,
                        "dhcp_hostname": hostname or None,
                        "source_json": {"line": line},
                    },
                )
            )
    except (OSError, UnicodeError):
        complete = False
    return records, complete


def _structured_lan_records(items: list[dict[str, Any]]) -> list[SubjectInventoryRecord]:
    records: list[SubjectInventoryRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mac = str(item.get("mac_address") or item.get("mac") or "").strip().lower()
        ip = str(item.get("ip_address") or item.get("ip") or "").strip()
        hostname = str(item.get("hostname") or item.get("display_name") or ip or mac).strip()
        stable = mac or ip or hostname
        if not stable:
            continue
        subject_id = f"lan:{subject_slug(stable)}"
        records.append(
            SubjectInventoryRecord(
                subject_id=subject_id,
                subject_type="lan",
                stable_key=subject_id,
                display_name=hostname or stable,
                desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE["lan"],
                runtime_state="active",
                is_active=True,
                alias=hostname or None,
                metadata={"source": "structured_input", "collected_at": _utc_timestamp()},
                detail={
                    "mac_address": mac or None,
                    "ip_address": ip or None,
                    "hostname": hostname or None,
                    "dhcp_hostname": item.get("dhcp_hostname"),
                    "source_json": item,
                },
            )
        )
    return records


def _external_ingress_records(
    provider: str,
    items: list[dict[str, Any]],
    *,
    connection_id: str | None = None,
) -> list[SubjectInventoryRecord]:
    contract = external_ingress_contract(provider)
    if contract is None:
        return []

    subject_type = str(contract["subject_type"])
    implementation_kind = str(contract.get("implementation_kind") or provider)
    records: list[SubjectInventoryRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_connection_id = str(item.get("connection_id") or connection_id or "").strip()
        if not item_connection_id:
            continue
        node_id = str(item.get("provider_node_id") or item.get("node_id") or item.get("id") or "").strip()
        raw_ip = item.get("ip_address") or item.get(str(contract["identity_kind"])) or item.get("ip")
        try:
            provider_ip = provider_address(raw_ip) if raw_ip else ""
        except ValueError:
            continue
        hostname = str(item.get("hostname") or item.get("display_name") or item.get("name") or "").strip()
        stable = str(item.get("stable_key") or node_id or provider_ip or hostname).strip()
        if not stable:
            continue
        subject_id = external_subject_id(item_connection_id, stable)
        if not subject_id:
            continue
        online = item.get("online", True)
        if not isinstance(online, bool):
            continue
        records.append(
            SubjectInventoryRecord(
                subject_id=subject_id,
                subject_type=subject_type,
                stable_key=subject_id,
                display_name=hostname or provider_ip or node_id,
                desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE[subject_type],
                runtime_state="active" if online else "inactive",
                is_active=online,
                alias=hostname or None,
                metadata={
                    "source": item.get("source") or provider,
                    "provider": provider,
                    "connection_id": item_connection_id or None,
                    "routing_hint": item.get("routing_hint") is True,
                    "import_reason": item.get("import_reason"),
                    "collected_at": _utc_timestamp(),
                },
                detail={
                    "stable_key": stable,
                    "node_id": node_id or None,
                    "provider_node_id": node_id or None,
                    "provider_ip": provider_ip or None,
                    "ip_address": provider_ip or None,
                    "hostname": hostname or None,
                    "user_name": item.get("user_name"),
                    "online": online,
                    "source": item.get("source_json") or item,
                },
                implementation_kind=implementation_kind,
            )
        )
    return records


def _structured_host_records(items: list[dict[str, Any]]) -> list[SubjectInventoryRecord]:
    records: list[SubjectInventoryRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("systemd_unit") or "").strip()
        process_name = str(item.get("process_name") or item.get("display_name") or "").strip()
        stable = unit or process_name
        if not stable:
            continue
        slug = subject_slug(stable)
        if not slug or (slug == "ssh" and unit != "ssh.service"):
            # Process labels must not overwrite the built-in management service.
            continue
        subject_id = "host:ssh" if unit == "ssh.service" else f"host:{slug}"
        records.append(
            SubjectInventoryRecord(
                subject_id=subject_id,
                subject_type="host",
                stable_key=subject_id,
                display_name=process_name or unit,
                desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE["host"],
                runtime_state=str(item.get("runtime_state") or "running"),
                is_active=bool(item.get("is_active", True)),
                alias=process_name or None,
                metadata={"source": "structured_input", "collected_at": _utc_timestamp()},
                detail={
                    "systemd_unit": unit or None,
                    "listen_proto": item.get("listen_proto"),
                    "listen_port": item.get("listen_port"),
                    "executable": item.get("executable"),
                    "process_name": process_name or None,
                    "source_json": item,
                },
            )
        )
    return records


def _extract_host_records(
    result: ScriptResult,
    *,
    allow_empty_inventory: bool = False,
) -> tuple[list[SubjectInventoryRecord], dict[str, Any]]:
    payload = (
        []
        if allow_empty_inventory and not str(result.stdout or "").strip()
        else decode_artifact_json(result.stdout)
    )
    items = [payload] if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Invalid host inventory")
    records = _structured_host_records(items)
    if (len(records) != len(items) or len({record.subject_id for record in records}) != len(records)
            or any(type(item.get("is_active", True)) is not bool for item in items)):
        raise ValueError("Ambiguous host inventory")
    return records, {
        "source": "host_services",
        "services_count": len(records),
    }


def _xray_records() -> list[SubjectInventoryRecord]:
    records: list[SubjectInventoryRecord] = []
    clients = DEFAULT_XRAY_ADAPTER.list_clients()
    identities: set[str] = set()
    for client in clients:
        stable_identity = client.client_uuid
        slug = subject_slug(stable_identity) if isinstance(stable_identity, str) else ""
        if (not slug or slug in identities or type(client.enabled) is not bool
                or not isinstance(client.client_id, str) or not client.client_id.strip()):
            raise ValueError("Ambiguous Xray inventory")
        identities.add(slug)
        subject_id = f"xray:{slug}"
        records.append(
            SubjectInventoryRecord(
                subject_id=subject_id,
                subject_type=EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE,
                stable_key=subject_id,
                display_name=client.alias or client.email or stable_identity,
                desired_mode=DEFAULT_DESIRED_MODE_BY_TYPE[EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE],
                runtime_state="active" if client.enabled else "inactive",
                is_active=bool(client.enabled),
                alias=client.alias,
                metadata={
                    "source": "xray_adapter",
                    "provider": "xray",
                    "collected_at": _utc_timestamp(),
                },
                detail={
                    "client_id": client.client_id,
                    "client_uuid": client.client_uuid,
                    "email": client.email,
                    "subscription_path": f"/api/v2/xray/clients/{client.client_id}/subscription",
                    "last_subscription_at": None,
                    "enabled": bool(client.enabled),
                    "source": client.raw,
                },
                implementation_kind="xray",
            )
        )
    return records


class ExternalSubjectConnectionAssignmentError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@xray_writer_guarded
def assign_external_subject_connection(
    subject_id: str, connection_id: str, stable_key: str | None = None,
) -> dict[str, Any]:
    from fwrouter_api.services.external_connections_registry import _get_external_connection, ingress_owner_kind
    from fwrouter_api.services.ui_display_settings_common import _slugify_system_id
    from fwrouter_api.services.system_subject_migration import move_external_subject_identity
    from fwrouter_api.services.subscription import _subscription_inventory_checkpoint_write_gate

    if not connection_id or _slugify_system_id(connection_id) != connection_id:
        raise ExternalSubjectConnectionAssignmentError("EXTERNAL_CONNECTION_ID_INVALID")
    gate = _subscription_inventory_checkpoint_write_gate()
    if gate.get("ok") is not True:
        raise ExternalSubjectConnectionAssignmentError(str(gate.get("error_code") or "XRAY_GENERATION_RECOVERY_REQUIRED"))
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        owner = _get_external_connection(connection, connection_id)
        if not owner or owner.get("connection_type") != "external_network_source":
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_NETWORK_SOURCE_NOT_FOUND")
        row = connection.execute(
            """SELECT subject_type, implementation_kind, stable_key, metadata_json FROM subjects
               WHERE subject_id=? AND is_deleted=0""", (subject_id,),
        ).fetchone()
        if row is None:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_NOT_FOUND")
        if row["subject_type"] != EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_TYPE_UNSUPPORTED")
        if ingress_owner_kind(owner) != row["implementation_kind"]:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_IMPLEMENTATION_MISMATCH")
        try:
            metadata = decode_artifact_json(row["metadata_json"] or "{}")
        except ValueError as exc:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_METADATA_INVALID") from exc
        if not isinstance(metadata, dict):
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_METADATA_INVALID")
        current = _slugify_system_id(metadata.get("connection_id"))
        if current and current != connection_id:
            previous = _get_external_connection(connection, current)
            if ingress_owner_kind(previous) == row["implementation_kind"]:
                raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_CONNECTION_CONFLICT")
        provider = str(owner["runtime_type"]).strip().lower()
        detail = metadata.get("detail") if isinstance(metadata.get("detail"), dict) else {}
        source = detail.get("source") if isinstance(detail.get("source"), dict) else {}
        previous_provider = str(metadata.get("provider") or source.get("provider") or "").strip().lower()
        if previous_provider and previous_provider != provider:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_PROVIDER_MISMATCH")
        known = str(detail.get("stable_key") or source.get("stable_key")
                    or detail.get("provider_node_id") or detail.get("node_id") or "").strip()
        if not known and row["stable_key"] != subject_id:
            known = row["stable_key"]
        if stable_key and known and stable_key.strip() != known:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_STABLE_KEY_CONFLICT")
        key = known or (stable_key or "").strip()
        new_id = external_subject_id(connection_id, key)
        if not new_id:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_STABLE_KEY_REQUIRED")
        if current == connection_id and subject_id.startswith(connection_id + ":") and subject_id != new_id:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_STABLE_KEY_CONFLICT")
        metadata.update(connection_id=connection_id, provider=provider, detail={**detail, "stable_key": key})
        try:
            move_external_subject_identity(connection, subject_id, new_id)
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise ExternalSubjectConnectionAssignmentError("EXTERNAL_SUBJECT_IDENTITY_CONFLICT") from exc
        connection.execute(
            "UPDATE subjects SET metadata_json=json(?), updated_at=CURRENT_TIMESTAMP WHERE subject_id=?",
            (_json_dumps(metadata), new_id),
        )
    from fwrouter_api.services.subjects import get_subject

    return get_subject(new_id) or {}


def _upsert_subject(record: SubjectInventoryRecord, *, transaction: sqlite3.Connection | None = None) -> bool:
    with nullcontext(transaction) if transaction is not None else db_session() as connection:
        if transaction is None:
            connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT subject_type, implementation_kind, metadata_json FROM subjects WHERE subject_id = ?",
            (record.subject_id,),
        ).fetchone()
        if existing is not None:
            incoming_kind = record.implementation_kind or record.subject_type
            if (
                str(existing["subject_type"] or "") != record.subject_type
                or str(existing["implementation_kind"] or "") != incoming_kind
            ):
                return False
            if record.subject_type in EXTERNAL_INGRESS_SUBJECT_TYPES:
                try:
                    existing_metadata = decode_artifact_json(existing["metadata_json"] or "{}")
                except ValueError:
                    return False
                if not isinstance(existing_metadata, dict):
                    return False
                existing_connection_id = str(existing_metadata.get("connection_id") or "").strip()
                # Two raw node IDs can normalize to the same subject ID.
                detail = existing_metadata.get("detail")
                prior = detail.get("stable_key") if isinstance(detail, dict) else None
                if prior and prior != record.detail.get("stable_key"):
                    return False
                incoming_connection_id = str(record.metadata.get("connection_id") or "").strip()
                if not incoming_connection_id or existing_connection_id != incoming_connection_id:
                    return False
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                subject_role,
                implementation_kind,
                stable_key,
                display_name,
                alias,
                desired_mode,
                runtime_state,
                is_active,
                metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, json(?))
            ON CONFLICT(subject_id) DO UPDATE SET
                subject_type = excluded.subject_type,
                subject_role = excluded.subject_role,
                implementation_kind = excluded.implementation_kind,
                stable_key = excluded.stable_key,
                display_name = excluded.display_name,
                alias = COALESCE(subjects.alias, excluded.alias),
                runtime_state = excluded.runtime_state,
                is_active = excluded.is_active,
                is_deleted = 0,
                deleted_at = NULL,
                inactive_since = CASE WHEN excluded.is_active = 1 THEN NULL ELSE COALESCE(subjects.inactive_since, CURRENT_TIMESTAMP) END,
                last_seen_at = CASE
                    WHEN excluded.implementation_kind = 'xray'
                     AND excluded.subject_type = 'explicit_external_client'
                    THEN subjects.last_seen_at
                    ELSE CURRENT_TIMESTAMP
                END,
                updated_at = CURRENT_TIMESTAMP,
                metadata_json = excluded.metadata_json
            """,
            (
                record.subject_id,
                record.subject_type,
                _subject_role(record.subject_type),
                record.implementation_kind or record.subject_type,
                record.stable_key,
                record.display_name,
                record.alias,
                record.desired_mode,
                record.runtime_state,
                1 if record.is_active else 0,
                _json_dumps(
                    {
                        **record.metadata,
                        **(
                            {"detail": record.detail}
                            if record.subject_type not in DETAIL_TABLE_BY_TYPE
                            else {}
                        ),
                    }
                ),
            ),
        )

        table_name = DETAIL_TABLE_BY_TYPE.get(record.subject_type)
        if table_name is None:
            return True
        detail = dict(record.detail)
        detail["subject_id"] = record.subject_id
        columns = ", ".join(detail.keys())
        placeholders = ", ".join("?" for _ in detail)
        updates = ", ".join(
            f"{key} = excluded.{key}" for key in detail.keys() if key != "subject_id"
        )
        connection.execute(
            f"""
            INSERT INTO {table_name} ({columns})
            VALUES ({placeholders})
            ON CONFLICT(subject_id) DO UPDATE SET
                {updates},
                updated_at = CURRENT_TIMESTAMP
            """,
            tuple(_sql_value(value) for value in detail.values()),
        )
    return True


def _mark_missing_subjects(
    subject_type: str,
    seen_subject_ids: set[str],
    *,
    connection_id: str | None = None,
    transaction: sqlite3.Connection | None = None,
) -> int:
    runtime_state = INACTIVE_RUNTIME_BY_TYPE[subject_type]
    scoped_connection_id = str(connection_id or "").strip()
    if subject_type in EXTERNAL_INGRESS_SUBJECT_TYPES and not scoped_connection_id:
        return 0
    subject_types = stored_subject_types_for_filter(subject_type)
    subject_type_placeholders = ", ".join("?" for _ in subject_types)
    with nullcontext(transaction) if transaction is not None else db_session() as connection:
        if seen_subject_ids:
            placeholders = ", ".join("?" for _ in seen_subject_ids)
            query = f"""
                UPDATE subjects
                SET
                    is_active = 0,
                    runtime_state = ?,
                    inactive_since = COALESCE(inactive_since, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE subject_type IN ({subject_type_placeholders})
                  AND is_deleted = 0
                  AND subject_id != 'host:ssh'
                  AND subject_id NOT IN ({placeholders})
            """
            params: list[Any] = [
                runtime_state,
                *subject_types,
                *seen_subject_ids,
            ]
        else:
            query = f"""
                UPDATE subjects
                SET
                    is_active = 0,
                    runtime_state = ?,
                    inactive_since = COALESCE(inactive_since, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE subject_type IN ({subject_type_placeholders})
                  AND is_deleted = 0
                  AND subject_id != 'host:ssh'
            """
            params = [runtime_state, *subject_types]

        if subject_type == "lan":
            # Structured observations are not an exhaustive lease snapshot.
            query += " AND json_extract(metadata_json, '$.source') = 'dnsmasq_leases'"
        if scoped_connection_id:
            query += " AND json_extract(metadata_json, '$.connection_id') = ?"
            params.append(scoped_connection_id)

        return connection.execute(query, tuple(params)).rowcount


def _tombstone_missing_system_subjects(subject_type: str, grace_seconds: int) -> int:
    if subject_type not in {"docker", "host"}:
        return 0

    with db_session() as connection:
        return connection.execute(
            """
            UPDATE subjects
            SET
                is_deleted = 1,
                deleted_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_type = ?
              AND is_deleted = 0
              AND is_active = 0
              AND runtime_state = 'missing'
              AND subject_id != 'host:ssh'
              AND inactive_since IS NOT NULL
              AND inactive_since <= datetime('now', ?)
            """,
            (subject_type, f"-{int(grace_seconds)} seconds"),
        ).rowcount


def _run_script(script_id: str, extra_args: list[str] | None = None) -> ScriptResult:
    return DEFAULT_SCRIPT_RUNNER.run(script_id, extra_args=extra_args)


def _verified_external_inventory_records(
    provider: str,
    result: ScriptResult,
    contract: dict[str, Any],
    clients: list[dict[str, Any]],
    connection_id: str,
    *,
    include_all_peers: bool,
) -> tuple[list[SubjectInventoryRecord], bool]:
    from collections import Counter

    from fwrouter_api.services.external_ingress import external_ingress_clients_from_payload
    from fwrouter_api.services.external_source_observations import external_peer_collection

    payload = decode_artifact_json(result.stdout)
    if not isinstance(payload, dict) or not connection_id or payload.get("ok", True) is not True:
        return [], False

    mapping = contract.get("status_mapping") or {}
    peers, complete = external_peer_collection(payload, mapping)
    candidates = _external_ingress_records(provider, clients, connection_id=connection_id)
    all_candidates = candidates
    if candidates and not include_all_peers and len(peers) > len(clients):
        # An offline row filtered out by the admission policy can still repeat a scoped ID.
        all_clients = external_ingress_clients_from_payload(
            provider, payload, connection_id=connection_id, include_all_peers=True,
        )
        all_candidates = _external_ingress_records(provider, all_clients, connection_id=connection_id)

    occurrences = Counter(record.subject_id for record in all_candidates)
    online_field = str(mapping.get("peer_online_field") or "online")
    records = [
        record for record in candidates
        if record.metadata.get("connection_id") == connection_id
        and occurrences[record.subject_id] == 1
        and isinstance((raw := record.detail.get("source")), dict)
        and isinstance(raw.get(online_field), bool)
    ]
    return records, complete and len(peers) == len(records)


def sync_subject_inventory(
    *,
    requested_by: str = "api",
    discover_docker: bool = True,
    discover_host: bool = False,
    discover_external_ingress: bool = False,
    discover_external_ingress_providers: list[str] | None = None,
    discover_xray: bool = False,
    include_all_external_ingress_peers: bool = False,
    lan_clients: list[dict[str, Any]] | None = None,
    external_ingress_nodes: list[dict[str, Any]] | None = None,
    host_services: list[dict[str, Any]] | None = None,
    allow_empty_host_inventory: bool = False,
) -> dict[str, Any]:
    records_by_type: dict[str, list[SubjectInventoryRecord]] = {
        "lan": _structured_lan_records(lan_clients or []),
        "host": _structured_host_records(host_services or []),
        "docker": [],
        EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE: [],
    }
    for subject_type in EXTERNAL_INGRESS_SUBJECT_TYPES:
        records_by_type.setdefault(subject_type, [])
    sources: dict[str, Any] = {}
    warnings: list[dict[str, Any]] = []
    requested_external_ingress_providers = {
        str(provider).strip().lower()
        for provider in (discover_external_ingress_providers or [])
        if str(provider).strip()
    }
    # Bind both direct observations and probes to one snapshot of enabled connections.
    connections = (
        enabled_ingress_connections()
        if external_ingress_nodes or discover_external_ingress or requested_external_ingress_providers
        else {}
    )
    providers_by_connection = {
        key: str(item["runtime_type"]).strip().lower() for key, item in connections.items()
    }
    probes = {key: provider for key, provider in providers_by_connection.items()
              if ingress_probe_enabled(connections[key])}
    if discover_external_ingress and not requested_external_ingress_providers:
        requested_external_ingress_providers.update(probes.values())
    external_ingress_connections = [
        connections[key] for key in sorted(probes) if probes[key] in requested_external_ingress_providers
    ]
    missing_provider_connections = requested_external_ingress_providers.difference(probes.values())

    nodes_by_provider: dict[str, list[dict[str, Any]]] = {}
    rejected_external_nodes = False
    for item in external_ingress_nodes or ():
        key = str(item.get("connection_id") or "").strip() if isinstance(item, dict) else ""
        provider = providers_by_connection.get(key)
        if not provider or external_ingress_contract(provider) is None:
            rejected_external_nodes = True
            continue
        nodes_by_provider.setdefault(provider, []).append(item)
    if rejected_external_nodes:
        warnings.append({
            "source": "external_ingress_nodes",
            "error_code": "EXTERNAL_INGRESS_CONNECTION_REQUIRED",
            "message": "External nodes require an enabled connection with a registered ingress provider.",
        })
    for provider, items in nodes_by_provider.items():
        records_by_type.setdefault(EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE, []).extend(
            _external_ingress_records(provider, items)
        )

    # Explicit rows are positive observations, not permission to retire other rows.
    leases, leases_complete = _discover_lan_records()
    records_by_type["lan"].extend(leases)
    sources["lan"] = {"source": "dnsmasq_leases", "complete": leases_complete}
    # External connection IDs can coincide with built-in source names.
    # Authorize missing-row updates at the successful read, not from a label.
    refreshed_subject_types: set[str] = {"lan"} if leases_complete else set()

    if discover_docker:
        try:
            # A bare docker ps after a failed inspect has no address or
            # process evidence and cannot replace the last complete snapshot.
            docker_result = _run_script("docker_inventory")
            if docker_result.ok:
                docker_records, docker_source = _extract_docker_records(docker_result)
                records_by_type["docker"].extend(docker_records)
                sources["docker"] = docker_source
                refreshed_subject_types.add("docker")
            else:
                warnings.append(
                    {
                        "source": "docker_inventory",
                        "error_code": "DOCKER_INVENTORY_FAILED",
                        "message": "Docker inventory unavailable. Previous observations retained.",
                    }
                )
        except (ScriptRunnerError, OSError, ValueError, RecursionError, subprocess.SubprocessError):
            warnings.append(
                {
                    "source": "docker_inventory",
                    "error_code": "DOCKER_DISCOVERY_ERROR",
                    "message": "Docker inventory could not be verified.",
                }
            )

    if discover_host:
        try:
            host_result = _run_script("host_services")
            if host_result.ok:
                host_records, host_source = _extract_host_records(host_result, allow_empty_inventory=allow_empty_host_inventory)
                records_by_type["host"].extend(host_records)
                sources["host"] = host_source
                refreshed_subject_types.add("host")
            else:
                warnings.append(
                    {
                        "source": "host_services",
                        "error_code": "HOST_DISCOVERY_FAILED",
                        "message": "Host services unavailable.",
                    }
                )
        except (ScriptRunnerError, OSError, ValueError, subprocess.SubprocessError):
            warnings.append(
                {
                    "source": "host_services",
                    "error_code": "HOST_DISCOVERY_ERROR",
                    "message": "Host inventory could not be verified.",
                }
            )

    include_all_provider_peers = include_all_external_ingress_peers
    for provider in sorted(missing_provider_connections):
        warnings.append(
            {
                "source": provider,
                "error_code": "EXTERNAL_INGRESS_CONNECTION_REQUIRED",
                "message": f"External ingress provider has no registered enabled connection: {provider}",
            }
        )

    refreshed_external_connections_by_type: dict[str, set[str]] = {}
    for source_connection in external_ingress_connections:
        connection_id = str(source_connection.get("connection_id") or "").strip()
        provider = str(source_connection.get("runtime_type") or "").strip().lower()
        contract = external_ingress_contract(provider)
        if contract is None:
            warnings.append(
                {
                    "source": connection_id or provider,
                    "error_code": "EXTERNAL_INGRESS_PROVIDER_UNKNOWN",
                    "message": f"External ingress provider is not registered: {provider}",
                }
            )
            continue
        subject_type = str(contract.get("subject_type") or "")
        collector_config = (
            source_connection.get("collector_config")
            if isinstance(source_connection.get("collector_config"), dict)
            else {}
        )
        contract_collector_config = (
            contract.get("collector_config") if isinstance(contract.get("collector_config"), dict) else {}
        )
        script_id = str(contract_collector_config.get("script_id") or "").strip()
        if collector_config.get("script_id") and collector_config["script_id"] != script_id:
            script_id = ""
        if not script_id:
            warnings.append(
                {
                    "source": connection_id or provider,
                    "error_code": "EXTERNAL_INGRESS_COLLECTOR_NOT_CONFIGURED",
                    "message": f"External ingress connection has no command probe script: {connection_id}",
                }
            )
            continue
        extra_args = collector_config.get("extra_args") if isinstance(collector_config.get("extra_args"), list) else []
        try:
            probe_result = _run_script(script_id, extra_args=[str(item) for item in extra_args])
            if probe_result.ok:
                provider_clients, provider_source = external_ingress_clients_from_script_result(
                    provider,
                    probe_result,
                    connection_id=connection_id,
                    include_all_peers=include_all_provider_peers,
                )
                provider_records, complete = _verified_external_inventory_records(
                    provider, probe_result, contract, provider_clients, connection_id,
                    include_all_peers=include_all_provider_peers,
                )
                records_by_type.setdefault(subject_type, []).extend(provider_records)
                sources[connection_id] = {
                    **provider_source,
                    "provider": provider,
                    "connection_id": connection_id,
                    "peers_imported_count": len(provider_records),
                    "complete": complete,
                }
                if complete:
                    refreshed_external_connections_by_type.setdefault(subject_type, set()).add(connection_id)
            else:
                warnings.append(
                    {
                        "source": script_id,
                        "error_code": f"{provider.upper()}_STATUS_FAILED",
                        "message": "External inventory unavailable.",
                    }
                )
        except (ScriptRunnerError, OSError, ValueError, subprocess.SubprocessError):
            warnings.append(
                {
                    "source": script_id,
                    "error_code": f"{provider.upper()}_DISCOVERY_ERROR",
                    "message": "Inventory could not be verified. Previous observations retained.",
                }
            )

    if discover_xray:
        try:
            records_by_type[EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE].extend(_xray_records())
            refreshed_subject_types.add(EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE)
            sources["xray"] = {
                "adapter": "xray",
                "clients_count": len(records_by_type[EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE]),
            }
        except Exception:
            warnings.append(
                {
                    "source": "xray_adapter",
                    "error_code": "XRAY_DISCOVERY_ERROR",
                    "message": "Inventory could not be verified. Previous observations retained.",
                }
            )

    synced_counts: dict[str, int] = {}
    stale_counts: dict[str, int] = {}
    tombstoned_counts: dict[str, int] = {}
    settings = get_settings()
    for subject_type, records in records_by_type.items():
        external = subject_type in EXTERNAL_INGRESS_SUBJECT_TYPES
        complete_ids = refreshed_external_connections_by_type.get(subject_type, set())
        groups: dict[str, list[SubjectInventoryRecord]] = {key: [] for key in sorted(complete_ids)}
        for record in records:
            key = str(record.metadata.get("connection_id") or "") if external else ""
            groups.setdefault(key, []).append(record)

        accepted = 0
        seen: set[str] = set()
        for key, batch in groups.items():
            # Only hold the lock during persistence. Even a verified empty response
            # must still belong to the same enabled instance before retiring peers.
            with db_session() if external else nullcontext() as transaction:
                if external:
                    from fwrouter_api.services.external_connections_registry import (
                        _get_external_connection, collection_identity,
                    )

                    transaction.execute("BEGIN IMMEDIATE")
                    if key not in connections or (
                        collection_identity(_get_external_connection(transaction, key))
                        != collection_identity(connections[key])
                    ):
                        warnings.append({
                            "source": key,
                            "error_code": "EXTERNAL_INGRESS_SOURCE_CONFLICT",
                            "message": "Connection changed during inventory. Previous observations retained.",
                        })
                        if key in sources and sources[key].get("connection_id") == key:
                            sources[key].update(complete=False, peers_imported_count=0)
                        continue

                seen.clear()
                for record in batch:
                    # A conflicting identity is not evidence that the stored peer disappeared.
                    seen.add(record.subject_id)
                    if not _upsert_subject(record, transaction=transaction):
                        warnings.append({
                            "source": "subject_inventory",
                            "error_code": "SUBJECT_IDENTITY_CONFLICT",
                            "message": "A subject identity collides with an existing subject owner.",
                        })
                        continue
                    accepted += 1
                if key in complete_ids:
                    stale_counts.setdefault(subject_type, 0)
                    stale_counts[subject_type] += _mark_missing_subjects(
                        subject_type, seen, connection_id=key, transaction=transaction,
                    )

        if subject_type in refreshed_subject_types:
            stale_counts[subject_type] = _mark_missing_subjects(subject_type, seen)
            if settings.subject_inventory_tombstone_missing_system_subjects:
                tombstoned = _tombstone_missing_system_subjects(
                    subject_type,
                    settings.subject_inventory_missing_tombstone_grace_seconds,
                )
                if tombstoned:
                    tombstoned_counts[subject_type] = tombstoned
        synced_counts[subject_type] = accepted

    result = {
        "ok": not any(
            str(item["error_code"]).endswith(("_ERROR", "_CONFLICT"))
            for item in warnings if "error_code" in item
        ),
        "requested_by": requested_by,
        "synced_counts": synced_counts,
        "stale_counts": stale_counts,
        "tombstoned_counts": tombstoned_counts,
        "sources": sources,
        "warnings": warnings,
        "external_ingress_policy": {
            "providers": sorted(requested_external_ingress_providers),
            "connections": [
                str(item.get("connection_id") or "")
                for item in external_ingress_connections
                if str(item.get("connection_id") or "")
            ],
            "include_all_peers": include_all_provider_peers,
            "note": (
                "Provider discovery is scoped by registered connection and requires a non-empty inventory key. "
                "By default, peers also need a routing hint or both an online flag and a non-empty mapped provider address. "
                "include_all_peers relaxes this extra filter. Listing a peer neither verifies connectivity nor applies policy."
            ),
        },
    }

    if warnings:
        write_operational_log(
            event_type="subject_inventory_synced",
            level="warning",
            message="Subject inventory sync completed with warnings.",
            details=result,
            dedupe_key=json.dumps(
                {
                    "synced_counts": synced_counts,
                    "stale_counts": stale_counts,
                    "warnings_count": len(warnings),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            cooldown_seconds=1800,
        )
        write_technical_log(
            component="subject-inventory",
            level="warning",
            event_type="subject_inventory_sync_warning",
            message="Subject inventory sync completed with warnings.",
            details=result,
            dedupe_key=json.dumps(
                {
                    "synced_counts": synced_counts,
                    "stale_counts": stale_counts,
                    "warnings": warnings,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            cooldown_seconds=1800,
        )

    return result

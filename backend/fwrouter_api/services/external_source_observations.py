from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from ipaddress import ip_address, ip_network
from typing import Any

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.services.artifacts import decode_artifact_json
from fwrouter_api.services.live_probe_cache import get_live_probe_cache, peek_live_probe_cache
from fwrouter_api.services.subject_taxonomy import external_ingress_contract


def _utc_timestamp() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def external_source_observation_cache_key(
    provider: str, connection_id: str | None = None, collector_config: dict[str, Any] | None = None,
) -> str:
    normalized_provider = str(provider or "").strip().lower()
    normalized_connection_id = str(connection_id or "").strip()
    if collector_config:
        scope = hashlib.sha256(json.dumps(collector_config, sort_keys=True).encode()).hexdigest()
        normalized_provider = f"{normalized_provider}:{scope}"
    if normalized_connection_id:
        # Keep the trailing ID for per-connection invalidation, including
        # a real connection literally named "default".
        normalized_connection_id = "connection:" + normalized_connection_id
    else:
        normalized_connection_id = "default"
    return f"state_snapshot.external_source_observations:{normalized_provider}:{normalized_connection_id}"


def _provider_contract(provider: str) -> dict[str, Any]:
    contract = external_ingress_contract(provider)
    if contract is None:
        raise ValueError(f"External ingress provider not found: {provider}")
    return contract


def _first_mapping_value(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> Any:
    for field in fields:
        if field in item and item[field] not in (None, ""):
            return item[field]
    return None


def mapped_string(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> str:
    value = _first_mapping_value(item, fields)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def provider_address(value: Any) -> str:
    if not isinstance(value, str) or "%" in value:
        raise ValueError("Invalid provider IP")
    return str(ip_address(value.strip()))


def mapped_addresses(
    item: dict[str, Any], fields: list[str] | tuple[str, ...], mapping: dict[str, Any],
) -> list[str] | None:
    """Distinguish a missing address from a malformed row that cannot replace evidence."""
    value = _first_mapping_value(item, fields)
    if value is None:
        return []
    entries = value if isinstance(value, list) else [value]
    try:
        addresses = [provider_address(entry) for entry in entries]
        if preferred := mapping.get("preferred_address_network"):
            network = ip_network(preferred)
            addresses.sort(key=lambda address: ip_address(address) not in network)
        return addresses
    except ValueError:
        return None


def _peer_payload_reports_complete(payload: dict[str, Any]) -> bool:
    return all(payload.get(key, True) is True for key in ("ok", "complete", "source_complete")) and not any(
        payload.get(key) for key in ("partial", "truncated", "has_more", "next_cursor")
    )


def external_peer_collection(
    payload: dict[str, Any], mapping: dict[str, Any],
) -> tuple[dict[str, Any] | list[Any], bool]:
    """Keep raw row counts and distinguish missing collections from valid empty ones."""
    fields = [key for key in mapping.get("peer_collection_fields") or () if key in payload]
    if len(fields) != 1 or not isinstance(payload[fields[0]], (dict, list)):
        return [], False

    # An explicitly disconnected source cannot authorize inventory changes.
    self_key = mapping.get("self_field") or "self"
    local = payload.get(self_key, {})
    if not isinstance(local, dict):
        return [], False
    online = mapping.get("self_online_field") or "online"
    if online and online in local and local[online] is not True:
        return [], False
    state_key, running = mapping.get("self_state_field"), mapping.get("running_state")
    if state_key and running and any(
        item[state_key] != running for item in (payload, local) if state_key in item
    ):
        return [], False
    return payload[fields[0]], _peer_payload_reports_complete(payload)


def enabled_ingress_connections() -> dict[str, dict[str, Any]]:
    from fwrouter_api.services.external_connections_registry import list_external_connections

    connections = {}
    for item in list_external_connections(enabled_only=True):
        if item.get("connection_type") != "external_network_source":
            continue
        config = item.get("collector_config") or {}
        if config.get("accounting_source") is True or config.get("dns_events_source") is True:
            continue
        provider = str(item.get("runtime_type") or "").strip().lower()
        if external_ingress_contract(provider):
            connections[item["connection_id"]] = item
    return connections


def ingress_probe_enabled(connection: dict[str, Any]) -> bool:
    """A registered source can accept pushed inventory without authorizing a command."""
    return connection.get("integration_mode") == "command_probe"


def external_subject_id(connection_id: str | None, stable_key: str) -> str | None:
    scope = str(connection_id or "").strip()
    slug = "".join(char.lower() if char.isalnum() else "-" for char in stable_key).strip("-")
    return f"{scope}:{slug}" if scope and slug else None


def external_subject_states(
    bindings: Iterable[tuple[str, str | None]], *, snapshot: Any = None, live: bool = True,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Only observe a registered instance that owns the subject's implementation."""
    requested = {(kind, key) for kind, key in bindings if isinstance(key, str) and key.strip()}
    if not requested:
        return {}
    connections = enabled_ingress_connections()
    states = {}
    for kind, key in sorted(requested):
        connection = connections.get(key)
        if not connection or not ingress_probe_enabled(connection):
            continue
        provider = str(connection["runtime_type"]).strip().lower()
        contract = external_ingress_contract(provider)
        if not contract or (contract.get("implementation_kind") or provider) != kind:
            continue
        config = connection.get("collector_config") or {}
        if not live:
            state = peek_live_probe_cache(external_source_observation_cache_key(provider, key, config))
        elif snapshot is not None:
            state = snapshot.external_source_observations(provider, connection_id=key, collector_config=config)
        else:
            state = cached_external_source_observations(provider, connection_id=key, collector_config=config)
        if isinstance(state, dict) and state.get("provider") == provider:
            states[kind, key] = state
    return states


def _observation_from_item(
    provider: str,
    item: dict[str, Any],
    *,
    mapping: dict[str, Any],
    connection_id: str | None,
    observed_at: str,
    is_local_identity: bool,
) -> dict[str, Any] | None:
    identity_fields = tuple(
        mapping.get("self_identity_fields" if is_local_identity else "peer_identity_fields") or ()
    )
    name_fields = tuple(
        mapping.get("self_hostname_fields" if is_local_identity else "peer_name_fields") or ()
    )
    address_fields = tuple(
        mapping.get("self_address_fields" if is_local_identity else "peer_address_fields") or ()
    )
    online_field = str(
        mapping.get("self_online_field" if is_local_identity else "peer_online_field") or "online"
    )
    external_id = mapped_string(item, identity_fields)
    addresses = mapped_addresses(item, address_fields, mapping)
    if addresses is None:
        return None
    display_name = mapped_string(item, name_fields)
    if not external_id and not addresses and not display_name:
        return None
    online_value = item.get(online_field)
    presence = "online" if online_value is True else "offline" if online_value is False else "unknown"
    stable_key = external_id or (addresses[0] if addresses else "")
    subject_id = None if is_local_identity else external_subject_id(connection_id, stable_key)
    return {
        "provider": provider,
        "provider_connection_id": connection_id,
        "external_id": stable_key or display_name,
        "subject_id": subject_id,
        "presence": presence,
        "runtime_state": presence,
        "observed_at": observed_at,
        "is_local_identity": is_local_identity,
        "display_name": display_name or (addresses[0] if addresses else external_id),
        "ip_address": addresses[0] if addresses else None,
        "addresses": addresses,
        "metadata": {
            "raw": item,
            "connection_id": connection_id,
        },
    }


def external_source_observations_from_payload(
    provider: str,
    payload: dict[str, Any],
    *,
    connection_id: str | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    contract = _provider_contract(provider)
    mapping = dict(contract.get("status_mapping") or {})
    checked_at = observed_at or _utc_timestamp()
    if payload.get("ok", True) is not True:
        return {
            **_error_payload(
                provider, connection_id, checked_at, "EXTERNAL_SOURCE_PROBE_FAILED",
                "External source payload did not confirm a successful read.",
            ),
            "complete": False,
        }
    self_field = str(mapping.get("self_field") or "self")
    self_info = payload.get(self_field) if self_field and isinstance(payload.get(self_field), dict) else {}
    observations: list[dict[str, Any]] = []
    local_identity = (
        _observation_from_item(
            provider,
            self_info,
            mapping=mapping,
            connection_id=connection_id,
            observed_at=checked_at,
            is_local_identity=True,
        )
        if self_info
        else None
    )
    if local_identity:
        observations.append(local_identity)
    peers, complete = external_peer_collection(payload, mapping)
    for item in peers.values() if isinstance(peers, dict) else peers:
        if not isinstance(item, dict):
            continue
        observation = _observation_from_item(
            provider,
            item,
            mapping=mapping,
            connection_id=connection_id,
            observed_at=checked_at,
            is_local_identity=False,
        )
        if observation:
            observations.append(observation)
    by_subject_id: dict[str, dict[str, Any]] = {}
    ambiguous_ids: set[str] = set()
    for item in observations:
        subject_id = str(item.get("subject_id") or "")
        if not subject_id or item.get("is_local_identity"):
            continue
        if subject_id in by_subject_id or subject_id in ambiguous_ids:
            ambiguous_ids.add(subject_id)
            by_subject_id.pop(subject_id, None)
        else:
            by_subject_id[subject_id] = item
    if ambiguous_ids:
        observations = [
            item for item in observations
            if item.get("is_local_identity") or str(item.get("subject_id") or "") not in ambiguous_ids
        ]
    return {
        "ok": True,
        "complete": complete and len(peers) == len(by_subject_id),
        "provider": provider,
        "provider_connection_id": connection_id,
        "observed_at": checked_at,
        "items": observations,
        "local_identities": [item for item in observations if item.get("is_local_identity")],
        "by_subject_id": by_subject_id,
    }


def resolve_subject_observation(
    subject_id: str,
    subject_connection_id: Any,
    state: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(subject_connection_id, str) or not subject_connection_id.strip():
        return None, "unconfirmed"
    if not isinstance(state, dict):
        return None, "unavailable"
    provider = state.get("provider")
    if not provider or state.get("provider_connection_id") != subject_connection_id:
        return None, "unconfirmed"
    if not subject_id.startswith(f"{subject_connection_id}:"):
        return None, "unconfirmed"
    if state.get("ok") is False:
        return None, "unavailable"
    observations = state.get("by_subject_id")
    if state.get("ok") is not True or not isinstance(observations, dict):
        return None, "unconfirmed"
    if subject_id not in observations:
        if state.get("complete") is True and _peer_payload_reports_complete(state):
            return None, "missing"
        return None, "unconfirmed"

    observation = observations[subject_id]
    if not isinstance(observation, dict):
        return None, "unconfirmed"
    metadata = observation.get("metadata")
    if (
        observation.get("provider") != provider
        or observation.get("subject_id") != subject_id
        or observation.get("provider_connection_id") != subject_connection_id
        or (isinstance(metadata, dict) and metadata.get("connection_id", subject_connection_id) != subject_connection_id)
        or observation.get("is_local_identity") is True
    ):
        return None, "unconfirmed"
    return observation, "matched"


def read_external_source_observations(
    provider: str,
    *,
    connection_id: str | None = None,
    collector_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    observed_at = _utc_timestamp()
    try:
        contract = _provider_contract(provider)
    except ValueError as exc:
        return _error_payload(provider, connection_id, observed_at, "EXTERNAL_SOURCE_PROVIDER_UNKNOWN", str(exc))
    probe_config = dict(contract.get("runtime_probe") or {})
    script_id = str(probe_config.get("script_id") or "").strip()
    if collector_config:
        if collector_config.get("script_id") and collector_config["script_id"] != script_id:
            script_id = ""
        if "extra_args" in collector_config:
            probe_config["extra_args"] = collector_config["extra_args"]
    if not script_id:
        return _error_payload(
            provider,
            connection_id,
            observed_at,
            "EXTERNAL_SOURCE_PROBE_NOT_CONFIGURED",
            f"External provider {provider} has no runtime probe script.",
        )
    try:
        result = DEFAULT_SCRIPT_RUNNER.run(
            script_id,
            extra_args=[
                str(item)
                for item in (
                    probe_config.get("extra_args")
                    if isinstance(probe_config.get("extra_args"), list)
                    else []
                )
            ],
        )
    except (ScriptRunnerError, OSError, UnicodeError, subprocess.SubprocessError):
        return _error_payload(provider, connection_id, observed_at, "EXTERNAL_SOURCE_PROBE_UNAVAILABLE",
                              "External source probe unavailable.")
    if not result.ok:
        return _error_payload(
            provider,
            connection_id,
            observed_at,
            "EXTERNAL_SOURCE_PROBE_FAILED",
            "External source probe failed.",
        )
    try:
        payload = decode_artifact_json(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Invalid observation")
    except ValueError:
        return _error_payload(provider, connection_id, observed_at, "EXTERNAL_SOURCE_PROBE_INVALID_JSON",
                              "Invalid external source response.")
    return external_source_observations_from_payload(
        provider,
        payload if isinstance(payload, dict) else {},
        connection_id=connection_id,
        observed_at=observed_at,
    )


def _error_payload(
    provider: str,
    connection_id: str | None,
    observed_at: str,
    error_code: str,
    message: str,
) -> dict[str, Any]:
    return {
        "ok": False,
        "provider": provider,
        "provider_connection_id": connection_id,
        "observed_at": observed_at,
        "error_code": error_code,
        "error_message": message,
        "items": [],
        "local_identities": [],
        "by_subject_id": {},
    }


def observation_ttl(provider: str) -> float:
    contract = external_ingress_contract(provider) or {}
    return float((contract.get("runtime_probe") or {}).get("ttl_seconds") or 5.0)


def cached_external_source_observations(
    provider: str,
    *,
    connection_id: str | None = None,
    collector_config: dict[str, Any] | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    cache_key = external_source_observation_cache_key(provider, connection_id, collector_config)
    return get_live_probe_cache(
        cache_key,
        ttl_seconds=observation_ttl(provider),
        loader=lambda: read_external_source_observations(
            provider,
            connection_id=connection_id,
            collector_config=collector_config,
        ),
        force_refresh=force_refresh,
    )


__all__ = [
    "cached_external_source_observations",
    "enabled_ingress_connections",
    "external_peer_collection",
    "external_subject_id",
    "external_subject_states",
    "ingress_probe_enabled",
    "mapped_addresses",
    "mapped_string",
    "observation_ttl",
    "resolve_subject_observation",
    "external_source_observation_cache_key",
    "external_source_observations_from_payload",
    "read_external_source_observations",
]

"""Field owner and conditional persistence for client-list visibility."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from typing import Any

from fwrouter_api.db.connection import connect


SETTINGS_KEY = "ui.admin_client_display.v1"
CONTRACT_KEY = "_show_inactive_contract"
CONTRACT_VERSION = 1
MAX_REVISION = (1 << 63) - 1
SQLITE_BUSY_TIMEOUT_MS = 3000
_INCARNATION_RE = re.compile(r"^[0-9a-f]{32}$")


class ClientListSettingsError(RuntimeError):
    def __init__(self, code: str, status_code: int, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.denial_recorded = False


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_display_row(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        value = json.loads(raw, object_pairs_hook=_strict_object)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ClientListSettingsError("CLIENT_LIST_CONFIGURATION_CONFLICT", 409) from exc
    if not isinstance(value, dict):
        raise ClientListSettingsError("CLIENT_LIST_CONFIGURATION_CONFLICT", 409)
    return value


def _validated_contract(value: object) -> tuple[str, int] | None:
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {"version", "incarnation", "revision"}
            or type(value.get("version")) is not int or value["version"] != CONTRACT_VERSION
            or not isinstance(value.get("incarnation"), str)
            or not _INCARNATION_RE.fullmatch(value["incarnation"])
            or type(value.get("revision")) is not int or not 1 <= value["revision"] <= MAX_REVISION):
        raise ClientListSettingsError("CLIENT_LIST_CONFIGURATION_CONFLICT", 409)
    return value["incarnation"], value["revision"]


def _etag(*, raw: str | None, contract: tuple[str, int] | None, effective: bool) -> str:
    if contract is None:
        state = "absent" if raw is None else "legacy:" + raw
    else:
        state = f"managed:{contract[0]}:{contract[1]}:{int(effective)}"
    digest = hashlib.sha256(("fwrouter-client-list-v1\0" + state).encode("utf-8")).hexdigest()
    return f'"cli1-{digest}"'


def _decode(raw: str | None) -> dict[str, Any]:
    row = parse_display_row(raw)
    if CONTRACT_KEY in row and row[CONTRACT_KEY] is None:
        raise ClientListSettingsError("CLIENT_LIST_CONFIGURATION_CONFLICT", 409)
    contract = _validated_contract(row.get(CONTRACT_KEY))
    value = row.get("show_inactive", False)
    if contract is not None and type(value) is not bool:
        raise ClientListSettingsError("CLIENT_LIST_CONFIGURATION_CONFLICT", 409)
    effective = value if type(value) is bool else bool(value)
    if contract is not None:
        status, provenance = "current", "managed"
    elif "show_inactive" not in row:
        status, provenance = "current", "default"
    elif type(value) is bool:
        status, provenance = "adoption_required", "legacy"
    else:
        status, provenance = "adoption_required", "legacy_coercion"
    return {
        "row": row,
        "show_inactive": effective,
        "etag": _etag(raw=raw, contract=contract, effective=effective),
        "compatibility_status": status,
        "provenance": provenance,
        "incarnation": contract[0] if contract else None,
        "revision": contract[1] if contract else None,
    }


def _read_raw(connection: sqlite3.Connection) -> str | None:
    row = connection.execute("SELECT value_json FROM settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
    return None if row is None else str(row["value_json"])


def read_client_list_settings() -> dict[str, Any]:
    connection = connect()
    try:
        return _decode(_read_raw(connection))
    finally:
        connection.close()


def _write_row(connection: sqlite3.Connection, row: dict[str, Any]) -> None:
    connection.execute(
        """INSERT INTO settings(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)
           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at""",
        (SETTINGS_KEY, json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )


def _is_traffic_pair(value: object) -> bool:
    from fwrouter_api.services.ui_state_common import TRAFFIC_METRIC_KEYS

    return (isinstance(value, list) and len(value) == 2
            and all(isinstance(key, str) and key in TRAFFIC_METRIC_KEYS for key in value) and value[0] != value[1])


def save_subject_traffic_pair(update: object) -> dict[str, Any]:
    if not isinstance(update, dict) or set(update) != {"subject_id", "expected", "selected"}:
        raise ClientListSettingsError("UI_TRAFFIC_PAIR_INVALID", 422)
    subject_id = update["subject_id"]
    if (not isinstance(subject_id, str) or not subject_id or subject_id.strip() != subject_id or not subject_id.isprintable()
            or not _is_traffic_pair(update["expected"]) or not _is_traffic_pair(update["selected"])):
        raise ClientListSettingsError("UI_TRAFFIC_PAIR_INVALID", 422)
    return _run_write({}, traffic_pair=update)


def save_visibility_update(field: str, update: object, custom_ids: set[str]) -> dict[str, Any]:
    from fwrouter_api.services.ui_display_settings_common import _slugify_system_id
    from fwrouter_api.services.ui_display_settings_store import _normalize_system_visibility

    if field == "hidden_subject_ids":
        identity, flag = "subject_id", "hidden"
    elif field == "system_visibility":
        identity, flag = "system_id", "visible"
    else:
        raise ClientListSettingsError("UI_VISIBILITY_INVALID", 422)
    if not isinstance(update, dict) or set(update) != {identity, flag} or type(update[flag]) is not bool:
        raise ClientListSettingsError("UI_VISIBILITY_INVALID", 422)
    key = update[identity]
    if not isinstance(key, str) or not key or key.strip() != key or not key.isprintable():
        raise ClientListSettingsError("UI_VISIBILITY_INVALID", 422)
    if field == "system_visibility" and (
        _slugify_system_id(key) != key
        or key not in _normalize_system_visibility({field: {key: update[flag]}}, custom_ids)
    ):
        raise ClientListSettingsError("UI_VISIBILITY_INVALID", 422)
    return _run_write({}, visibility=update)


def _apply_visibility_update(row: dict[str, Any], update: dict[str, Any]) -> None:
    from fwrouter_api.services.ui_display_settings_common import UI_SYSTEM_VISIBILITY_DEFAULTS, _slugify_system_id

    if "subject_id" in update:
        subject_id = update["subject_id"]
        hidden = row.get("hidden_subject_ids", [])
        if not isinstance(hidden, list) or any(
            item != subject_id and str(item).strip() == subject_id for item in hidden
        ):
            raise ClientListSettingsError("UI_VISIBILITY_CONFLICT", 409)
        if (subject_id in hidden) != update["hidden"]:
            row["hidden_subject_ids"] = (
                [*hidden, subject_id] if update["hidden"] else [item for item in hidden if item != subject_id]
            )
        return

    system_id = update["system_id"]
    systems = row.get("system_visibility", {})
    if not isinstance(systems, dict) or any(
        key != system_id and _slugify_system_id(key) == system_id for key in systems
    ):
        raise ClientListSettingsError("UI_VISIBILITY_CONFLICT", 409)
    current = systems.get(system_id, UI_SYSTEM_VISIBILITY_DEFAULTS.get(system_id, True))
    if type(current) is not bool:
        raise ClientListSettingsError("UI_VISIBILITY_CONFLICT", 409)
    if current != update["visible"]:
        row["system_visibility"] = {**systems, system_id: update["visible"]}


def _commit_display_delta(
    connection: sqlite3.Connection,
    delta: dict[str, Any],
    *,
    protected_value: bool | None = None,
    expected_etag: str | None = None,
    traffic_pair: dict[str, Any] | None = None,
    visibility: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], set[str]]:
    from fwrouter_api.services.external_connections_registry import (
        _selection_cache_keys_for_visibility,
    )

    raw = _read_raw(connection)
    current = _decode(raw)
    if protected_value is not None:
        if expected_etag is None:
            raise ClientListSettingsError("CLIENT_LIST_PRECONDITION_REQUIRED", 428)
        if not hmac.compare_digest(current["etag"], expected_etag):
            raise ClientListSettingsError("CLIENT_LIST_REVISION_STALE", 412)
    row = dict(current["row"])
    row.update(delta)
    if traffic_pair is not None:
        from fwrouter_api.services.ui_state_common import DEFAULT_TRAFFIC_PANEL_KEYS

        subject_id = traffic_pair["subject_id"]
        preferences = row.get("subject_traffic_preferences", {})
        if not isinstance(preferences, dict) or any(
            key != subject_id and key.strip() == subject_id for key in preferences
        ):
            raise ClientListSettingsError("UI_TRAFFIC_PAIR_CONFLICT", 409)
        previous = preferences.get(subject_id, DEFAULT_TRAFFIC_PANEL_KEYS)
        if not _is_traffic_pair(previous):
            raise ClientListSettingsError("UI_TRAFFIC_PAIR_CONFLICT", 409)
        if set(previous) != set(traffic_pair["selected"]):
            if set(previous) != set(traffic_pair["expected"]):
                raise ClientListSettingsError("UI_TRAFFIC_PAIR_CONFLICT", 409)
            row["subject_traffic_preferences"] = {**preferences, subject_id: traffic_pair["selected"]}
    if visibility is not None:
        _apply_visibility_update(row, visibility)
    protected_changed = False
    if protected_value is not None:
        old_contract = _validated_contract(row.get(CONTRACT_KEY))
        old_value = current["show_inactive"]
        if old_contract is None:
            protected_changed = True
            row[CONTRACT_KEY] = {"version": CONTRACT_VERSION, "incarnation": secrets.token_hex(16), "revision": 1}
        elif protected_value != old_value:
            protected_changed = True
            if old_contract[1] == MAX_REVISION:
                raise ClientListSettingsError("CLIENT_LIST_REVISION_EXHAUSTED", 409)
            row[CONTRACT_KEY] = {"version": CONTRACT_VERSION, "incarnation": old_contract[0],
                                 "revision": old_contract[1] + 1}
        row["show_inactive"] = protected_value
    else:
        protected_changed = False
    changed = row != current["row"]
    selection_cache_keys: set[str] = set()
    if changed:
        selection_cache_keys = _selection_cache_keys_for_visibility(
            connection, current["row"].get("system_visibility"), row.get("system_visibility"),
        )
        _write_row(connection, row)
    raw_written = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        **_decode(raw_written),
        "changed": changed,
        "protected_changed": protected_changed,
        "previous_value": current["show_inactive"],
    }, selection_cache_keys


def _require_grant() -> None:
    from fwrouter_api.services.presentation_client_list_admission import (
        PresentationAdmissionError, require_presentation_write_grant,
    )
    try:
        require_presentation_write_grant()
    except PresentationAdmissionError as exc:
        raise ClientListSettingsError(exc.code, exc.status_code) from exc


def _record_client_list_denial(
    code: str,
    *,
    conflict: bool = False,
    error: Exception | None = None,
) -> None:
    """Emit a bounded, fixed-code aggregate for rejected write attempts."""
    if error is not None:
        error.denial_recorded = True
    try:
        from fwrouter_api.services.api_client_attribution import (
            current_attribution_snapshot, prepare_denial_event,
        )
        from fwrouter_api.services.logs import write_operational_log
        snapshot = current_attribution_snapshot()
        aggregation = prepare_denial_event(code, snapshot=snapshot)
        if aggregation is None:
            return
        event_type = "client_list_mutation_conflict" if conflict else "client_list_mutation_denied"
        event_code = "client_list.mutation_conflict" if conflict else "client_list.mutation_denied"
        write_operational_log(
            event_type=event_type,
            message="Client-list visibility mutation was not committed.",
            level="warning",
            event_category="operational",
            event_code=event_code,
            operation="show_inactive_mutation",
            outcome="conflict" if conflict else "denied",
            details={
                "field": "show_inactive",
                "error_code": code[:96],
                "route": "/api/v2/ui/settings/client-list",
                **aggregation,
            },
        )
    except Exception:
        # Denial telemetry is best effort; it must not replace the real 4xx.
        return


def _run_write(delta: dict[str, Any], *, protected_value: bool | None = None,
               expected_etag: str | None = None,
               traffic_pair: dict[str, Any] | None = None,
               visibility: dict[str, Any] | None = None) -> dict[str, Any]:
    from fwrouter_api.services.external_connections_registry import _clear_changed_selection_cache

    connection = connect()
    try:
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        # A copied request context can queue behind another writer after its
        # owning request has completed. Revalidate the revocable grant only
        # after acquiring SQLite's writer reservation and before touching the
        # row, so queued work cannot outlive request admission.
        if protected_value is not None:
            _require_grant()
        result, selection_cache_keys = _commit_display_delta(
            connection, delta, protected_value=protected_value,
            expected_etag=expected_etag, traffic_pair=traffic_pair, visibility=visibility,
        )
        if result["protected_changed"]:
            from fwrouter_api.services.api_client_attribution import current_attribution_snapshot
            from fwrouter_api.services.events import write_audit_event
            attribution = current_attribution_snapshot() or {}
            assurance = attribution.get("assurance")
            try:
                write_audit_event(
                    actor="api-client" if assurance == "credential_bound" else "presentation-operator",
                    actor_attribution=(
                        "credential_bound_client" if assurance == "credential_bound"
                        else "legacy_capability_unverified"
                    ),
                    source="presentation_api",
                    action="client_list.show_inactive",
                    event_code="client_list.show_inactive_changed",
                    legacy_event_type="ui_client_list_visibility_updated",
                    result="success",
                    previous_value=result["previous_value"],
                    new_value=result["show_inactive"],
                    details={
                        "field": "show_inactive",
                        "incarnation": result["incarnation"],
                        "revision": result["revision"],
                        "outcome": "intent_committed",
                    },
                    connection=connection,
                )
            except Exception as exc:
                raise ClientListSettingsError("CLIENT_LIST_AUDIT_WRITE_FAILED", 503) from exc
        connection.commit()
    except sqlite3.OperationalError as exc:
        connection.rollback()
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise ClientListSettingsError("CLIENT_LIST_WRITER_BUSY", 503, retryable=True) from exc
        raise
    except Exception as exc:
        connection.rollback()
        if isinstance(exc, ClientListSettingsError) and traffic_pair is None and visibility is None:
            _record_client_list_denial(
                exc.code,
                conflict=exc.status_code in {409, 412, 428},
                error=exc,
            )
        raise
    finally:
        connection.close()
    _clear_changed_selection_cache(selection_cache_keys)
    if result["changed"]:
        from fwrouter_api.services.live_probe_cache import clear_live_probe_cache_matching
        clear_live_probe_cache_matching(
            lambda key: key == "ui_state.settings_workspace"
            or key.startswith("ui_state.settings_workspace.")
        )
    result["persistence_status"] = "persisted" if result["changed"] else "unchanged"
    # The setting and typed audit row committed in the same SQLite transaction.
    # Preserve the existing response vocabulary consumed by the API-first CLI.
    result["audit_delivery_status"] = "delivered" if result["protected_changed"] else "not_attempted"
    return result


def patch_show_inactive(value: object, expected_etag: str | None) -> dict[str, Any]:
    if type(value) is not bool:
        raise ClientListSettingsError("CLIENT_LIST_BOOLEAN_REQUIRED", 422)
    _require_grant()
    return _run_write({}, protected_value=value, expected_etag=expected_etag)


def save_display_settings_delta(
    incoming: dict[str, Any],
    *,
    update_fields: set[str],
    protected_value: bool | None = None,
    expected_etag: str | None = None,
) -> dict[str, Any]:
    """Merge only fields supplied by an admitted display writer into the latest row."""
    if protected_value is not None:
        if type(protected_value) is not bool:
            raise ClientListSettingsError("CLIENT_LIST_BOOLEAN_REQUIRED", 422)
        _require_grant()
    delta = {key: incoming[key] for key in update_fields if key in incoming
             and key not in {"show_inactive", CONTRACT_KEY}}
    return _run_write(delta, protected_value=protected_value, expected_etag=expected_etag)


def merge_external_visibility_delta(delta: dict[str, bool | None]) -> None:
    from fwrouter_api.services.external_connections_registry import (
        _clear_changed_selection_cache,
        _selection_cache_keys_for_visibility,
    )

    connection = connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        current = _decode(_read_raw(connection))
        row = dict(current["row"])
        visibility = row.get("system_visibility")
        visibility = dict(visibility) if isinstance(visibility, dict) else {}
        for key, value in delta.items():
            if value is None:
                visibility.pop(key, None)
            elif type(value) is bool:
                visibility.setdefault(key, value)
        if visibility:
            row["system_visibility"] = visibility
        else:
            row.pop("system_visibility", None)
        selection_cache_keys = _selection_cache_keys_for_visibility(
            connection, current["row"].get("system_visibility"), row.get("system_visibility"),
        )
        _write_row(connection, row)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _clear_changed_selection_cache(selection_cache_keys)
    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache_matching
    clear_live_probe_cache_matching(
        lambda key: key == "ui_state.settings_workspace"
        or key.startswith("ui_state.settings_workspace.")
    )


def validate_imported_display_settings(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """Validate the selected field and discard imported authority before side effects."""
    selected: dict[str, Any] | None = None
    selected_count = 0
    output: list[dict[str, Any]] = []
    for raw_row in rows:
        row = dict(raw_row)
        if str(row.get("key") or "") != SETTINGS_KEY:
            output.append(row)
            continue
        selected_count += 1
        if selected_count > 1:
            raise ClientListSettingsError("CLIENT_LIST_IMPORT_SETTINGS_DUPLICATE", 422)
        value = row.get("value")
        if "value" not in row or not isinstance(value, dict):
            raise ClientListSettingsError("CLIENT_LIST_IMPORT_SETTINGS_INVALID", 422)
        selected = dict(value)
        if CONTRACT_KEY in selected:
            imported_contract = selected.pop(CONTRACT_KEY)
            if imported_contract is None or _validated_contract(imported_contract) is None:
                raise ClientListSettingsError("CLIENT_LIST_IMPORT_METADATA_INVALID", 422)
        if type(selected.get("show_inactive", False)) is not bool:
            raise ClientListSettingsError("CLIENT_LIST_IMPORT_BOOLEAN_INVALID", 422)
        row["value"] = selected
        output.append(row)
    if selected is None:
        selected = {"show_inactive": False}
    return output, json.dumps(selected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def rebase_imported_display_settings(connection: sqlite3.Connection, value_json: str | None) -> None:
    """Install a fresh local incarnation inside the importer's existing transaction."""
    if value_json is None:
        value = {"show_inactive": False}
    else:
        value = parse_display_row(value_json)
        if CONTRACT_KEY in value:
            imported_contract = value.pop(CONTRACT_KEY)
            if imported_contract is None or _validated_contract(imported_contract) is None:
                raise ClientListSettingsError("CLIENT_LIST_IMPORT_METADATA_INVALID", 422)
        if type(value.get("show_inactive", False)) is not bool:
            raise ClientListSettingsError("CLIENT_LIST_IMPORT_BOOLEAN_INVALID", 422)
    value[CONTRACT_KEY] = {"version": CONTRACT_VERSION, "incarnation": secrets.token_hex(16), "revision": 1}
    _write_row(connection, value)

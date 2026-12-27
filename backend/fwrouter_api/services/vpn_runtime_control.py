from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from enum import Enum
from http.client import HTTPException
from typing import Any
from urllib.request import Request, urlopen

from fwrouter_api.adapters.runtimes.base import RUNTIME_ID_EXTERNAL_VPN, RUNTIME_ID_MIHOMO
from fwrouter_api.services.selector import (
    _active_selector_runtime,
    _runtime_health_or_error,
    get_vpn_auto_state,
    select_vpn_auto_server,
)
from fwrouter_api.services.logical_topology import (
    _utc_timestamp,
    capture_provider_observation_scopes,
    get_logical_runtime_name,
    get_logical_topology,
    import_runtime_health_snapshot,
    list_recovery_vpn_auto_targets,
)
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH,
    RUNTIME_CAPABILITY_MEMBER_RESELECT,
    RuntimeAdapterRegistration,
    declared_runtime_capabilities,
    runtime_adapter_operations,
    RUNTIME_ROLE_VPN_DATAPLANE,
    runtime_adapter_selection_is_current,
    runtime_registration_is_current,
)
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.server_ping import check_server_delay

MAX_SELECTOR_RESPONSE_BYTES = 64 * 1024


class _LegacyBinding(Enum):
    # Direct descriptor-only callers predate registration binding. Watchdog
    # supplies an explicit None when no registration was selected.
    UNBOUND = "unbound"


_Registration = RuntimeAdapterRegistration | None | _LegacyBinding


@dataclass
class VpnRuntimeController:
    vpn_adapter: dict[str, Any]
    routing: dict[str, Any] | None = None
    selection_revision_snapshot: int | None = None
    selection_active_snapshot: str | None = None
    selection_runtime_target_snapshot: str | None = None
    selection_runtime_target_snapshot_valid: bool | None = None

    registration: _Registration = field(
        default=_LegacyBinding.UNBOUND, kw_only=True, repr=False, compare=False,
    )

    def _recovery_owner_current(self, operations: Any | None = None) -> bool:
        return self.registration is _LegacyBinding.UNBOUND or (
            isinstance(self.registration, RuntimeAdapterRegistration)
            and runtime_registration_is_current(self.registration)
            and runtime_adapter_selection_is_current(
                RUNTIME_ROLE_VPN_DATAPLANE, self.vpn_adapter, self.registration, operations,
            )
        )

    def capture_selection_fence(self) -> None:
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        with db_session() as connection:
            fence = read_selection_fence(connection)
        self.selection_revision_snapshot = int(fence["revision"])
        self.selection_active_snapshot = fence.get("active_server_id")

    def selection_fence_args(self) -> dict[str, Any]:
        if self.selection_revision_snapshot is not None:
            return {
                "expected_selection_revision": self.selection_revision_snapshot,
                "expected_active_server_id": self.selection_active_snapshot,
                **({
                    "expected_runtime_target": self.selection_runtime_target_snapshot,
                    "expected_runtime_target_valid": self.selection_runtime_target_snapshot_valid,
                } if self.selection_runtime_target_snapshot_valid is not None else {}),
            }
        # A recovery request without evidence-time context must never bind
        # itself to whatever state happens to be current at apply time.
        return {"expected_selection_revision": -1, "expected_active_server_id": None}

    def get_state(self) -> dict[str, Any]:
        source = self.vpn_adapter.get("source") if isinstance(self.vpn_adapter.get("source"), dict) else {}
        active_target_id = str(source.get("system_id") or source.get("module") or "").strip() or None
        return {
            "path_key": self._path_key(active_target_id=active_target_id),
            "ready": bool(self.vpn_adapter.get("ready")),
            "selection_mode": "unknown",
            "active_target_id": active_target_id,
            "active_target_valid": bool(active_target_id),
            "failover_supported": False,
            "initial_select_supported": False,
            "probe_supported": False,
            "adapter": self.vpn_adapter,
        }

    def probe(
        self,
        *,
        update_ping_state: bool,
        timeout_ms: int,
        reason: str,
    ) -> dict[str, Any] | None:
        return None

    def failover(
        self,
        *,
        apply: bool,
        reason: str,
        update_ping_state: bool,
        candidate_limit: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        state = self.get_state()
        return {
            "ok": False,
            "applied": False,
            "action": "none",
            "reason": "failover_unavailable",
            "error_code": "WATCHDOG_FAILOVER_UNAVAILABLE",
            "error_message": "Active VPN runtime does not expose automatic failover.",
            "runtime_state": state,
        }

    def refresh_current(
        self,
        *,
        update_ping_state: bool,
        timeout_ms: int,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "supported": False,
            "recovered": False,
            "member_changed": False,
            "active_target_id": self.get_state().get("active_target_id"),
            "probe": None,
        }

    def _recovery_operation(self, capability: str, method: str) -> tuple[Any, Any] | None:
        if not self._recovery_owner_current():
            return None
        if "capabilities" in self.vpn_adapter:
            declared = declared_runtime_capabilities(self.vpn_adapter["capabilities"])
            if declared is None or capability not in declared:
                return None
        elif (
            str(self.vpn_adapter.get("lifecycle_mode") or "").strip().lower() == "managed"
            or str(self.vpn_adapter.get("adapter_id") or "").strip().lower() == RUNTIME_ID_MIHOMO
        ):
            return None
        if self.registration is _LegacyBinding.UNBOUND:
            operations = runtime_adapter_operations(self.vpn_adapter)
        elif isinstance(self.registration, RuntimeAdapterRegistration):
            operations = runtime_adapter_operations(self.vpn_adapter, registration=self.registration)
        else:
            return None
        operation = getattr(operations, method, None)
        return (operations, operation) if callable(operation) else None

    def request_member_reselection(
        self,
        *,
        logical_server_id: str | None = None,
        exclude_member_runtime_identity: str | None = None,
        reason: str = "watchdog_recovery",
    ) -> dict[str, Any]:
        unsupported = {"ok": False, "supported": False, "error_code": "RUNTIME_MEMBER_RESELECT_UNSUPPORTED", "reason": reason}
        binding = self._recovery_operation(RUNTIME_CAPABILITY_MEMBER_RESELECT, "request_member_reselection")
        if binding is None:
            return unsupported
        operations, operation = binding
        target = str(logical_server_id or self.get_state().get("active_target_id") or "").strip()
        if not target:
            return unsupported
        runtime_target = get_logical_runtime_name(target)
        owned = {"supported": True, "logical_server_id": target, "logical_runtime_target": runtime_target}
        failed = {"ok": False, "error_code": "RUNTIME_MEMBER_RESELECT_FAILED", **owned}
        if not self._recovery_owner_current(operations):
            return unsupported
        try:
            result = operation(runtime_target, exclude_member_runtime_identity=exclude_member_runtime_identity)
        except Exception as exc:
            return {**failed, "error_message": str(exc)}
        if not self._recovery_owner_current(operations) or not isinstance(result, dict) or type(result.get("ok")) is not bool:
            return failed
        if result["ok"]:
            active = result.get("active_member_runtime_identity")
            previous = result.get("previous_member_runtime_identity")
            if (
                result.get("logical_runtime_target") != runtime_target
                or not isinstance(active, str) or not active.strip() or active == exclude_member_runtime_identity
                or (previous is not None and (not isinstance(previous, str) or not previous.strip() or previous == active))
            ):
                return failed
        return {**result, **owned}

    def full_health_refresh(self, *, timeout_ms: int, reason: str = "watchdog_recovery") -> dict[str, Any]:
        binding = self._recovery_operation(RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH, "request_group_health_refresh")
        if binding is None:
            return {"ok": False, "supported": False, "error_code": "RUNTIME_GROUP_HEALTH_REFRESH_UNSUPPORTED", "reason": reason}
        operations, operation = binding
        results: list[dict[str, Any]] = []
        targets = list_recovery_vpn_auto_targets()
        try:
            provider_scopes = capture_provider_observation_scopes([server_id for server_id, target in targets if target is not None])
        except (OSError, sqlite3.Error):
            provider_scopes = {}
        for logical_server_id, runtime_target in targets:
            invalid = {"ok": False, "error_code": "RUNTIME_INVALID_HEALTH_REFRESH"}
            if runtime_target is None:
                results.append({**invalid, "logical_server_id": logical_server_id})
                continue
            if not self._recovery_owner_current(operations):
                results.append({**invalid, "logical_server_id": logical_server_id})
                break
            try:
                provider_started_at = _utc_timestamp()
                snapshot = operation(runtime_target, timeout_ms=timeout_ms)
                if not self._recovery_owner_current(operations):
                    results.append({**invalid, "logical_server_id": logical_server_id})
                    break
                imported = import_runtime_health_snapshot(
                    logical_server_id, snapshot, adapter=self.vpn_adapter,
                    probe_reason=reason, probe_lane="recovery_full_refresh", expected_runtime_target=runtime_target,
                    provider_scope=provider_scopes.get(logical_server_id), provider_started_at=provider_started_at,
                ) if isinstance(snapshot, dict) else invalid
                results.append({**imported, "logical_server_id": logical_server_id})
            except Exception as exc:
                results.append({"logical_server_id": logical_server_id, "ok": False, "error_code": "RUNTIME_GROUP_HEALTH_REFRESH_FAILED", "error_message": str(exc)})
        return {
            "ok": bool(results) and all(bool(item.get("ok")) for item in results),
            "supported": True,
            "logical_servers": len(results),
            "results": results,
            "reason": reason,
        }

    def initial_select(
        self,
        *,
        apply: bool,
        reason: str,
        update_ping_state: bool,
        candidate_limit: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        state = self.get_state()
        return {
            "ok": False,
            "applied": False,
            "action": "none",
            "reason": "initial_select_unavailable",
            "error_code": "WATCHDOG_INITIAL_SELECTION_UNAVAILABLE",
            "error_message": "Active VPN runtime does not expose automatic initial selection.",
            "runtime_state": state,
        }

    def _path_key(self, *, active_target_id: str | None) -> str:
        source = self.vpn_adapter.get("source") if isinstance(self.vpn_adapter.get("source"), dict) else {}
        adapter_id = str(self.vpn_adapter.get("adapter_id") or "unknown").strip() or "unknown"
        lifecycle = str(self.vpn_adapter.get("lifecycle_mode") or "unknown").strip() or "unknown"
        source_key = str(source.get("system_id") or source.get("module") or source.get("kind") or "unknown").strip() or "unknown"
        target = str(active_target_id or "none").strip() or "none"
        return f"{adapter_id}:{lifecycle}:{source_key}:{target}"


class MihomoVpnRuntimeController(VpnRuntimeController):
    def capture_selection_fence(self) -> None:
        super().capture_selection_fence()
        self.selection_runtime_target_snapshot = None
        self.selection_runtime_target_snapshot_valid = False
        # Watchdog evidence must be bound to the concrete runtime target too.
        # DB active state can lag a successful runtime PUT whose DB CAS failed.
        try:
            adapter, operations = _active_selector_runtime()
            health, _error = _runtime_health_or_error(adapter, operations)
            if health is None:
                return
            details = health.details if isinstance(getattr(health, "details", None), dict) else {}
            selectors = details.get("selectors") if isinstance(details.get("selectors"), dict) else {}
            target = selectors.get("vpn_auto_now")
            if "vpn_auto_now" not in selectors:
                target = getattr(health, "active_server_id", None)
            self.selection_runtime_target_snapshot = str(target or "").strip() or None
            self.selection_runtime_target_snapshot_valid = True
        except Exception:
            return

    def get_state(self) -> dict[str, Any]:
        routing = self.routing or {}
        selector_state = get_vpn_auto_state()
        server_mode = str(routing.get("server_mode") or selector_state.get("server_mode") or "auto").strip().lower()
        selection_mode = "auto" if server_mode == "auto" else "manual"
        active_target_id = str(selector_state.get("active_auto_server_id") or routing.get("active_auto_server_id") or "").strip() or None
        ready = bool(self.vpn_adapter.get("ready")) and str(selector_state.get("runtime_state") or selector_state.get("mihomo_runtime_state") or "running") == "running"
        return {
            "path_key": self._path_key(active_target_id=active_target_id),
            "ready": ready,
            "selection_mode": selection_mode,
            "active_target_id": active_target_id,
            "active_target_valid": bool(selector_state.get("active_auto_target_valid")),
            "failover_supported": True,
            "initial_select_supported": True,
            "probe_supported": True,
            "adapter": self.vpn_adapter,
            "selector_state": selector_state,
        }

    def probe(
        self,
        *,
        update_ping_state: bool,
        timeout_ms: int,
        reason: str,
    ) -> dict[str, Any] | None:
        state = self.get_state()
        active_target_id = state.get("active_target_id")
        if not active_target_id:
            return None
        return check_server_delay(
            server_id=str(active_target_id),
            update_state=update_ping_state,
            checked_by=f"watchdog_active_check:{reason}",
            source="watchdog",
            timeout_ms=timeout_ms,
        )

    def refresh_current(
        self,
        *,
        update_ping_state: bool,
        timeout_ms: int,
        reason: str,
    ) -> dict[str, Any]:
        state = self.get_state()
        active_target_id = str(state.get("active_target_id") or "").strip() or None
        before = get_logical_topology(active_target_id) if active_target_id else None
        before_member_id = (before or {}).get("active_member_id")
        probe = self.probe(
            update_ping_state=update_ping_state,
            timeout_ms=timeout_ms,
            reason=f"recovery:{reason}",
        )
        after = get_logical_topology(active_target_id) if active_target_id else None
        after_member_id = (after or {}).get("active_member_id")
        recovered = bool(probe and probe.get("ok"))
        return {
            "ok": recovered,
            "supported": True,
            "recovered": recovered,
            "member_changed": bool(
                recovered
                and before_member_id
                and after_member_id
                and str(before_member_id) != str(after_member_id)
            ),
            "active_target_id": active_target_id,
            "previous_member_id": before_member_id,
            "effective_member_id": after_member_id,
            "probe": probe,
        }

    def failover(
        self,
        *,
        apply: bool,
        reason: str,
        update_ping_state: bool,
        candidate_limit: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        state_before = self.get_state()
        if not self._recovery_owner_current():
            return self._stale_selection()
        selector = select_vpn_auto_server(
            apply=apply,
            reason=f"watchdog_failover:{reason}",
            check_on_demand=True,
            update_ping_state=update_ping_state,
            on_demand_limit=candidate_limit,
            timeout_ms=timeout_ms,
            exclude_active=True,
            post_check=True,
            origin="watchdog",
            **self.selection_fence_args(),
        )
        return self._selection_result(
            selector=selector, state_before=state_before, apply=apply, reason=reason,
        )

    @staticmethod
    def _stale_selection() -> dict[str, Any]:
        return {"ok": False, "deferred": True, "applied": False, "action": "deferred",
                "selection_outcome": "deferred", "error_code": "VPN_RUNTIME_SELECTION_CHANGED"}

    def _selection_result(
        self,
        *,
        selector: dict[str, Any],
        state_before: dict[str, Any],
        apply: bool,
        reason: str,
    ) -> dict[str, Any]:
        if not self._recovery_owner_current():
            return self._stale_selection()
        selection_outcome = str(selector.get("selection_outcome") or "").strip().lower()
        if selection_outcome == "deferred":
            return {"ok": False, "deferred": True, "applied": False, "action": "deferred",
                    "selection_outcome": "deferred", "error_code": selector.get("error_code"),
                    "selector": selector, "runtime_state": state_before}
        if apply:
            outcome_ok = bool(selector.get("ok")) and (
                (selection_outcome == "selected" and selector.get("applied") is True)
                or (selection_outcome == "noop" and selector.get("applied") is False)
            )
        else:
            outcome_ok = bool(selector.get("ok"))
        previous_target_id = selector.get("active_before") or state_before.get("active_target_id")
        selected_target_id = selector.get("active_after") or selector.get("selected_server_id")
        if (
            not apply and outcome_ok and selector.get("applied") is False
            and not selector.get("noop") and selection_outcome != "noop"
        ):
            # A preview leaves active_after unchanged; it is not the proposed target.
            selected_target_id = selector.get("selected_server_id") or selected_target_id
        noop = (outcome_ok and selection_outcome == "noop") if apply else (bool(selector.get("noop")) or (
            bool(selector.get("ok"))
            and selected_target_id is not None
            and previous_target_id is not None
            and str(selected_target_id) == str(previous_target_id)
            and not bool(selector.get("applied"))
        ))
        return {
            "ok": outcome_ok,
            "applied": False if noop or not outcome_ok else bool(selector.get("applied")),
            "action": "noop" if noop else ("switch_vpn_auto" if apply and outcome_ok else ("none" if apply else "dry_run_only")),
            "selection_outcome": selection_outcome or ("noop" if noop else None),
            "noop": noop,
            "noop_reason": selector.get("noop_reason") if noop else None,
            "reason": reason,
            "previous_target_id": previous_target_id,
            "selected_target_id": selected_target_id,
            "selector": selector,
            "runtime_state": self.get_state(),
        }

    def initial_select(
        self,
        *,
        apply: bool,
        reason: str,
        update_ping_state: bool,
        candidate_limit: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        state = self.get_state()
        if not self._recovery_owner_current():
            return self._stale_selection()
        selector = select_vpn_auto_server(
            apply=apply,
            reason=f"watchdog_initial_select:{reason}",
            check_on_demand=True,
            update_ping_state=update_ping_state,
            on_demand_limit=candidate_limit,
            timeout_ms=timeout_ms,
            exclude_active=bool(state.get("active_target_id")),
            post_check=True,
            origin="watchdog",
            **self.selection_fence_args(),
        )
        return self._selection_result(
            selector=selector, state_before=state, apply=apply, reason=reason,
        )


def _selector_alias(
    payload: dict[str, Any], *keys: str, fold_case: bool = False, allow_null: bool = False,
) -> str | None:
    result = None
    for key in keys:
        if key not in payload or (allow_null and payload[key] is None):
            continue
        value = payload[key]
        if not isinstance(value, str) or not (value := value.strip()):
            raise ValueError("Invalid selector field.")
        if fold_case:
            value = value.lower()
        if result is not None and value != result:
            raise ValueError("Conflicting selector fields.")
        result = value
    return result


class ExternalVpnRuntimeController(VpnRuntimeController):
    def _source(self) -> dict[str, Any]:
        source = self.vpn_adapter.get("source") if isinstance(self.vpn_adapter.get("source"), dict) else {}
        return source

    def _capabilities(self) -> dict[str, Any]:
        source = self._source()
        capabilities = source.get("capabilities") if isinstance(source.get("capabilities"), dict) else {}
        return capabilities

    def _endpoints(self) -> dict[str, Any]:
        source = self._source()
        endpoints = source.get("endpoints") if isinstance(source.get("endpoints"), dict) else {}
        return endpoints

    def _selector_supported(self) -> bool:
        endpoints = self._endpoints()
        return (
            bool(self._capabilities().get("supports_selector_api"))
            and bool(str(endpoints.get("selector_state_url") or "").strip())
            and bool(str(endpoints.get("selector_failover_url") or "").strip())
        )

    def _read_selector_state(self) -> dict[str, Any] | None:
        url = str(self._endpoints().get("selector_state_url") or "").strip()
        if not url:
            return None
        request = Request(url, headers={"accept": "application/json", "user-agent": "FWRouterWatchdog/1.0"})
        with urlopen(request, timeout=2.0) as response:
            raw = response.read(MAX_SELECTOR_RESPONSE_BYTES + 1)
            if len(raw) > MAX_SELECTOR_RESPONSE_BYTES:
                raise ValueError("External selector state response is too large.")
            if response.status >= 400:
                raise ValueError(f"External selector state returned HTTP {response.status}.")
        payload = json.loads(raw.decode("utf-8"))
        return payload if isinstance(payload, dict) else None

    def _post_selector_failover(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = str(self._endpoints().get("selector_failover_url") or "").strip()
        if not url:
            raise ValueError("External selector failover URL is not configured.")
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(
            url,
            data=raw_body,
            headers={
                "accept": "application/json",
                "content-type": "application/json",
                "user-agent": "FWRouterWatchdog/1.0",
            },
            method="POST",
        )
        with urlopen(request, timeout=5.0) as response:
            raw = response.read(MAX_SELECTOR_RESPONSE_BYTES + 1)
            if len(raw) > MAX_SELECTOR_RESPONSE_BYTES:
                raise ValueError("External selector failover response is too large.")
            if response.status >= 400:
                raise ValueError(f"External selector failover returned HTTP {response.status}.")
        loaded = json.loads(raw.decode("utf-8") or "{}")
        return loaded if isinstance(loaded, dict) else {}

    def get_state(self) -> dict[str, Any]:
        active_target_id = None
        selection_mode = "unknown"
        selector_state = None
        error_message = None
        supported = self._selector_supported()
        if supported and self._recovery_owner_current():
            try:
                payload = self._read_selector_state()
                if payload is None or ("ok" in payload and payload["ok"] is not True):
                    raise ValueError("Invalid selector state.")
                mode = _selector_alias(payload, "selection_mode", "mode", fold_case=True)
                target = _selector_alias(
                    payload, "active_target_id", "active_server_id", "active", allow_null=mode == "none",
                )
                if mode not in {"auto", "manual", "none"} or (target is None) != (mode == "none"):
                    raise ValueError("Incomplete selector state.")
                selection_mode, active_target_id = mode, target
                selector_state = {"selection_mode": mode, "active_target_id": target}
            except (OSError, ValueError, HTTPException, RecursionError):
                error_message = "External selector state is unavailable or invalid."
        current = self._recovery_owner_current()
        if not current:
            selection_mode, active_target_id, selector_state = "unknown", None, None
            error_message = "External selector registration is unavailable."
        return {
            "path_key": self._path_key(active_target_id=active_target_id),
            "ready": current and bool(self.vpn_adapter.get("ready")) and (not supported or selection_mode in {"auto", "manual"}),
            "selection_mode": selection_mode,
            "active_target_id": active_target_id,
            "active_target_valid": active_target_id is not None,
            "failover_supported": supported,
            "initial_select_supported": False,
            "probe_supported": False,
            "adapter": self.vpn_adapter,
            "selector_state": selector_state,
            "error_message": error_message,
        }

    def failover(
        self,
        *,
        apply: bool,
        reason: str,
        update_ping_state: bool,
        candidate_limit: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        state = self.get_state()
        if not state["failover_supported"]:
            return super().failover(
                apply=apply,
                reason=reason,
                update_ping_state=update_ping_state,
                candidate_limit=candidate_limit,
                timeout_ms=timeout_ms,
            )

        def unconfirmed(runtime_state: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": False,
                "applied": False,
                "action": "none",
                "reason": reason,
                "error_code": "WATCHDOG_EXTERNAL_FAILOVER_FAILED",
                "error_message": "External selector did not confirm failover.",
                "runtime_state": runtime_state,
            }

        if not state["ready"] or state["selection_mode"] != "auto":
            return unconfirmed(state)
        before = state["active_target_id"]
        payload = {
            "apply": bool(apply),
            "reason": f"watchdog_failover:{reason}",
            "requested_by": "fwrouter_watchdog",
            "exclude_target_id": before,
            "candidate_limit": candidate_limit,
            "timeout_ms": timeout_ms,
        }
        try:
            if not self._recovery_owner_current():
                return unconfirmed(self.get_state())
            response = self._post_selector_failover(payload)
            if not self._recovery_owner_current():
                return unconfirmed(self.get_state())
            applied, explicit_noop = response.get("applied"), response.get("noop", False)
            if response.get("ok") is not True or type(applied) is not bool or type(explicit_noop) is not bool:
                return unconfirmed(state)
            candidate = _selector_alias(response, "selected_target_id", "target_id")
            acknowledged_after = _selector_alias(response, "active_after")
            selected = candidate or acknowledged_after
            if selected is None:
                return unconfirmed(state)
            if apply:
                if acknowledged_after is not None and acknowledged_after != selected:
                    return unconfirmed(state)
                noop = explicit_noop or ("noop" not in response and not applied and selected == before)
                if (noop and (applied or selected != before)) or (not noop and (not applied or selected == before)):
                    return unconfirmed(state)
            else:
                # A preview reports a candidate, not an applied change or no-op.
                if (
                    applied or (explicit_noop and selected != before)
                    or (candidate is not None and acknowledged_after is not None and acknowledged_after != before)
                ):
                    return unconfirmed(state)
                noop = False
        except (OSError, ValueError, HTTPException, RecursionError):
            return unconfirmed(state if self._recovery_owner_current() else self.get_state())

        after = self.get_state()
        expected = selected if apply else before
        if not after["ready"] or after["selection_mode"] != "auto" or after["active_target_id"] != expected:
            return unconfirmed(after)

        return {
            "ok": True,
            "applied": applied,
            "action": "noop" if noop else ("external_vpn_failover" if apply else "dry_run_only"),
            "noop": noop,
            "noop_reason": "selected_target_already_active" if noop else None,
            "reason": reason,
            "previous_target_id": before,
            "selected_target_id": selected,
            "selector": {"ok": True, "applied": applied, "noop": noop, "selected_target_id": selected},
            "runtime_state": after,
        }


def get_vpn_runtime_controller(
    vpn_adapter: dict[str, Any],
    *,
    routing: dict[str, Any] | None = None,
    registration: _Registration = _LegacyBinding.UNBOUND,
) -> VpnRuntimeController:
    adapter_id = str(vpn_adapter.get("adapter_id") or "").strip()
    if registration is _LegacyBinding.UNBOUND:
        # Only descriptor-only callers use the historical controller mapping.
        if adapter_id == RUNTIME_ID_MIHOMO:
            return MihomoVpnRuntimeController(vpn_adapter=vpn_adapter, routing=routing, registration=registration)
        if adapter_id == RUNTIME_ID_EXTERNAL_VPN:
            return ExternalVpnRuntimeController(vpn_adapter=vpn_adapter, routing=routing, registration=registration)
    elif (
        isinstance(registration, RuntimeAdapterRegistration)
        and registration.role == RUNTIME_ROLE_VPN_DATAPLANE
        and registration.adapter_id == adapter_id
        and registration.controller_factory is not None
        and runtime_registration_is_current(registration)
    ):
        controller = registration.controller_factory(
            vpn_adapter=vpn_adapter, routing=routing, registration=registration,
        )
        if runtime_registration_is_current(registration) and isinstance(controller, VpnRuntimeController):
            return controller
    return VpnRuntimeController(vpn_adapter=vpn_adapter, routing=routing, registration=registration)

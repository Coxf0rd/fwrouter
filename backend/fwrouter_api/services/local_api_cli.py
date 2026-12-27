"""Read-only management commands for the existing trusted-host API."""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from fwrouter_api.jobs.base import PUBLIC_JOB_TYPES, JobStatus
from fwrouter_api.services.health_contract import USER_HEALTH_STATES
from fwrouter_api.services.subject_taxonomy import (
    CLIENT_PLANE_SUBJECT_TYPES,
    CONTROL_PLANE_DIRECT_SAFE_SUBJECT_TYPES,
    normalize_subject_type,
)


_HEALTH_URL = "http://127.0.0.1:5000/api/v2/health"
_DIAGNOSTICS_URL = "http://127.0.0.1:5000/api/v2/diagnose?view=summary"
_DIAGNOSTIC_SECTIONS = frozenset({"database", "subjects", "routing", "vpn", "connections", "watchdog"})
_MODULES_URL = "http://127.0.0.1:5000/api/v2/modules"
_ROUTING_URL = "http://127.0.0.1:5000/api/v2/state/routing"
_JOBS_LIMIT = 20
_JOBS_URL = f"http://127.0.0.1:5000/api/v2/jobs?view=summary&limit={_JOBS_LIMIT}"
_JOB_STATES = {state.value for state in JobStatus}
_JOB_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_EVENTS_SAMPLE_LIMIT = 10
_EVENTS_URL = f"http://127.0.0.1:5000/api/v2/events/recent?type=operational&limit={_EVENTS_SAMPLE_LIMIT}&view=summary"
_RULES_URL = "http://127.0.0.1:5000/api/v2/state/rules"
_SUBJECT_SAMPLE_LIMIT = 10
_SUBJECTS_URL = f"http://127.0.0.1:5000/api/v2/state/subjects?limit={_SUBJECT_SAMPLE_LIMIT}&include_legacy=false"
_RESPONSE_LIMIT = 64 * 1024
_SOCKET_TIMEOUT = 5.0
_MODULE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_DESIRED_STATES = {"enabled", "disabled"}
_LIFECYCLE_MODES = {"none", "managed", "external"}
_RUNTIME_STATES = {"not_configured", "running", "stopped", "failed", "degraded", "paused"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _build_local_opener() -> OpenerDirector:
    return build_opener(ProxyHandler({}), _NoRedirect())


def _project_status(document: dict[str, object]) -> dict[str, object] | None:
    data = document.get("data")
    if not isinstance(data, dict) or data.get("service") != "fwrouter-api":
        return None
    database = data.get("database")
    if not isinstance(database, dict) or "schema" not in database:
        return None
    schema = database["schema"]
    error = document.get("error")
    if (
        document.get("ok") is True
        and "error" in document
        and error is None
        and data.get("status") == database.get("status") == "healthy"
        and isinstance(schema, dict)
        and schema.get("ok") is True
    ):
        return {"ok": True, "status": "healthy", "database": {"status": "healthy"}}
    if (
        document.get("ok") is False
        and data.get("status") == database.get("status") == "failed"
        and isinstance(error, dict)
    ):
        code = error.get("code")
        if code == "DATABASE_UNAVAILABLE" and schema is None:
            return {"ok": False, "error_code": "DATABASE_UNAVAILABLE"}
        if (
            code == "DATABASE_SCHEMA_MISMATCH"
            and isinstance(schema, dict)
            and schema.get("ok") is False
        ):
            return {"ok": False, "error_code": "DATABASE_SCHEMA_MISMATCH"}
    return None


def _project_modules(document: dict[str, object]) -> dict[str, object] | None:
    if document.get("ok") is not True or "error" not in document or document["error"] is not None:
        return None
    data = document.get("data")
    modules = data.get("modules") if isinstance(data, dict) else None
    if not isinstance(modules, list):
        return None
    seen: set[str] = set()
    rows: list[dict[str, object]] = []
    for item in modules:
        if not isinstance(item, dict):
            return None
        name = item.get("module_name")
        desired = item.get("desired_state")
        lifecycle = item.get("lifecycle_mode")
        runtime = item.get("runtime_state")
        installed = item.get("installed")
        if (
            not isinstance(name, str) or not _MODULE_NAME.fullmatch(name) or name in seen
            or not isinstance(desired, str) or desired not in _DESIRED_STATES
            or not isinstance(lifecycle, str) or lifecycle not in _LIFECYCLE_MODES
            or not isinstance(runtime, str) or runtime not in _RUNTIME_STATES
            or type(installed) is not bool
        ):
            return None
        seen.add(name)
        rows.append({
            "module_name": name,
            "desired_state": desired,
            "lifecycle_mode": lifecycle,
            "runtime_state": runtime,
            "installed": installed,
        })
    return {"ok": True, "modules": rows}


def _state_token(value: object, allowed: set[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _project_diagnostics(document: dict[str, object]) -> dict[str, object] | None:
    overall_status = document.get("status")
    sections = document.get("sections")
    if (
        not _state_token(overall_status, USER_HEALTH_STATES)
        or not isinstance(sections, dict)
        or sections.keys() != _DIAGNOSTIC_SECTIONS
    ):
        return None

    statuses: dict[str, str] = {}
    ok = overall_status == "healthy"
    for name in _DIAGNOSTIC_SECTIONS:
        section = sections[name]
        if not isinstance(section, dict):
            return None
        status = section.get("status")
        if not _state_token(status, USER_HEALTH_STATES):
            return None
        statuses[name] = status
        if status in {"failed", "degraded", "unknown"} or (
            status == "warning" and section.get("overall_impact") is not False
        ):
            ok = False
    return {"ok": ok, "status": overall_status, "sections": statuses}


def _project_routing(document: dict[str, object]) -> dict[str, object] | None:
    if document.get("ok") is not True or "error" not in document or document["error"] is not None:
        return None
    data = document.get("data")
    routing = data.get("routing") if isinstance(data, dict) else None
    if not isinstance(routing, dict):
        return None
    intent, execution, observation, reconcile, effective = (
        routing.get(key) for key in ("intent", "execution", "observation", "reconcile", "effective")
    )
    if not all(isinstance(part, dict) for part in (intent, execution, observation, reconcile, effective)):
        return None
    try:
        desired = intent["mode"]
        applied = execution["applied_mode"]
        execution_state = execution["state"]
        legacy_apply_state = execution["legacy_apply_state"]
        error_code, error_message = execution["error_code"], execution["error_message"]
        observation_state = observation["state"]
        reconcile_state = reconcile["state"]
        live = effective["global_mode"]
        override = effective["effective_override"]
    except KeyError:
        return None

    modes = {"direct", "selective", "vpn"}
    if (
        not _state_token(desired, modes)
        or (applied is not None and not _state_token(applied, modes))
        or (live is not None and not _state_token(live, modes | {"core_bypass", "unknown"}))
        or (legacy_apply_state is not None and not _state_token(
            legacy_apply_state, {"clean", "pending", "applying", "failed"},
        ))
        or not _state_token(execution_state, {"pending", "running", "failed", "idle", "unknown"})
        or not _state_token(observation_state, {"running", "degraded", "missing"})
        or not _state_token(
            reconcile_state, {"in_sync", "runtime_drift", "intent_newer_than_runtime", "unknown"},
        )
        or (override is not None and not _state_token(override, {"emergency_direct"}))
        or (error_code is not None and not isinstance(error_code, str))
        or (error_message is not None and not isinstance(error_message, str))
    ):
        return None
    return {"ok": True, "routing": {
        # The API projects a DIRECT default even when the intent row is absent.
        "desired_mode": desired if legacy_apply_state is not None else None,
        "applied_mode": applied,
        "live_mode": live,
        "execution_state": execution_state,
        "observation_state": observation_state,
        "reconcile_state": reconcile_state,
        "effective_override": override,
        "has_error": bool(error_code or error_message),
    }}


def _project_jobs(document: dict[str, object], *, status: str | None = None) -> dict[str, object] | None:
    data = document.get("data")
    if (document.get("ok") is not True or "error" not in document or document["error"] is not None
            or not isinstance(data, dict) or data.get("view") != "summary"):
        return None
    rows = data.get("jobs")
    if not isinstance(rows, list) or len(rows) > _JOBS_LIMIT:
        return None
    jobs = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        identifier, operation = row.get("job_id"), row.get("job_type")
        state, created = row.get("status"), row.get("created_at")
        if (not isinstance(identifier, str) or not _JOB_ID.fullmatch(identifier) or identifier in seen
                or not isinstance(operation, str) or (operation != "other" and operation not in PUBLIC_JOB_TYPES)
                or not _state_token(state, _JOB_STATES) or (status is not None and state != status)
                or not isinstance(created, str) or len(created) != 19):
            return None
        try:
            if datetime.strptime(created, "%Y-%m-%d %H:%M:%S").isoformat(" ") != created:
                return None
        except ValueError:
            return None
        seen.add(identifier)
        jobs.append({"job_id": identifier, "job_type": operation, "status": state, "created_at": created})
    return {"ok": True, "jobs": jobs}


def _project_events(document: dict[str, object]) -> dict[str, object] | None:
    if document.keys() != {"audit", "operational", "diagnostic"} or document["audit"] != [] or document["diagnostic"] != []:
        return None
    rows = document["operational"]
    if not isinstance(rows, list) or len(rows) > _EVENTS_SAMPLE_LIMIT:
        return None
    counts = dict.fromkeys(("debug", "info", "warning", "error"), 0)
    for row in rows:
        severity = row.get("severity") if isinstance(row, dict) else None
        if not isinstance(severity, str) or severity not in counts:
            return None
        counts[severity] += 1
    return {"ok": True, "sampled_count": len(rows), "severity_counts": counts}


def _project_rules(document: dict[str, object]) -> dict[str, object] | None:
    if document.get("ok") is not True or "error" not in document or document["error"] is not None:
        return None
    data = document.get("data")
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, dict):
        return None
    intent, execution, observation, reconcile = (rules.get(key) for key in ("intent", "execution", "observation", "reconcile"))
    if not all(isinstance(part, dict) for part in (intent, execution, observation, reconcile)):
        return None
    intent_state, mode = intent.get("state"), intent.get("mode")
    execution_state = execution.get("state")
    observation_state = observation.get("state")
    reconcile_state = reconcile.get("state")
    if (
        not _state_token(intent_state, {"configured", "not_configured"})
        or not _state_token(mode, {"direct", "vpn"})
        or not _state_token(execution_state, {"pending", "running", "failed", "idle", "unknown"})
        or not _state_token(observation_state, {"running", "missing", "unknown"})
        or not _state_token(reconcile_state, {"runtime_drift", "observation_stale", "in_sync", "intent_newer_than_runtime"})
    ):
        return None
    return {"ok": True, "rules": {
        "intent_state": intent_state,
        "selective_default": mode if intent_state == "configured" else None,
        "execution_state": execution_state,
        "observation_state": observation_state,
        "reconcile_state": reconcile_state,
    }}


def _project_clients(document: dict[str, object]) -> dict[str, object] | None:
    if document.get("ok") is not True or "error" not in document or document["error"] is not None:
        return None
    data = document.get("data")
    subjects = data.get("subjects") if isinstance(data, dict) else None
    if not isinstance(subjects, dict):
        return None
    items, summary = subjects.get("items"), subjects.get("summary")
    total = summary.get("total_count") if isinstance(summary, dict) else None
    if not isinstance(items, list) or type(total) is not int or total != len(items) or total > _SUBJECT_SAMPLE_LIMIT:
        return None

    counts = dict.fromkeys(USER_HEALTH_STATES, 0)
    unclassified = 0
    for item in items:
        if not isinstance(item, dict):
            return None
        intent, projection = item.get("intent"), item.get("projection")
        details = intent.get("details") if isinstance(intent, dict) else None
        subject_type = details.get("subject_type") if isinstance(details, dict) else None
        state = projection.get("state") if isinstance(projection, dict) else None
        if not isinstance(subject_type, str) or not subject_type.strip() or not _state_token(state, USER_HEALTH_STATES):
            return None
        kind = normalize_subject_type(subject_type)
        if kind in CLIENT_PLANE_SUBJECT_TYPES:
            counts[state] += 1
        elif kind not in CONTROL_PLANE_DIRECT_SAFE_SUBJECT_TYPES:
            unclassified += 1

    return {
        "ok": True,
        "sampled_subject_count": total,
        "sampled_client_count": sum(counts.values()),
        "unclassified_subject_count": unclassified,
        "client_projection_counts": counts,
    }


def _failure(code: str) -> int:
    print(json.dumps({"ok": False, "error_code": code}, sort_keys=True))
    return 1


def main(command: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"fwrouter {command}", allow_abbrev=False)
    if command == "modules":
        parser.add_argument("action", choices=("list",))
        url, project = _MODULES_URL, _project_modules
    elif command == "routing":
        parser.add_argument("action", choices=("show",))
        url, project = _ROUTING_URL, _project_routing
    elif command == "jobs":
        parser.description = (
            "Read up to 20 recent persisted job statuses on the local API. "
            "The API must support view=summary. A successful read does not imply job success."
        )
        parser.add_argument("action", choices=("list",))
        parser.add_argument("--status", choices=sorted(_JOB_STATES))
        url, project = _JOBS_URL, _project_jobs
    elif command == "events":
        parser.add_argument("action", choices=("summary",))
        url, project = _EVENTS_URL, _project_events
    elif command == "rules":
        parser.add_argument("action", choices=("show",))
        url, project = _RULES_URL, _project_rules
    elif command == "clients":
        parser.description = (
            "One sample of up to 10 non-deleted subjects, filtered to client types after sampling. "
            "Not a complete client list or a network diagnosis. Not fully passive: on a cache miss the API "
            "may run its usual Tailscale, Mihomo, and dataplane probes, including active DNS queries "
            "for configured rules that can populate runtime sets. Use once, not for polling."
        )
        parser.add_argument("action", choices=("summary",))
        url, project = _SUBJECTS_URL, _project_clients
    elif command == "status":
        parser.add_argument("--diagnostics", action="store_true", help="Read the diagnostic status summary.")
        url, project = _HEALTH_URL, _project_status
    else:
        raise ValueError("Unsupported local API command.")
    args = parser.parse_args(argv)
    if command == "jobs" and args.status:
        url += f"&status={args.status}"
    if command == "status" and args.diagnostics:
        url, project = _DIAGNOSTICS_URL, _project_diagnostics
    request = Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with _build_local_opener().open(request, timeout=_SOCKET_TIMEOUT) as response:
            if response.status != 200:
                return _failure("LOCAL_API_REQUEST_FAILED")
            if response.headers.get_content_type() != "application/json":
                return _failure("LOCAL_API_RESPONSE_INVALID")
            raw = response.read(_RESPONSE_LIMIT + 1)
        if len(raw) > _RESPONSE_LIMIT:
            return _failure("LOCAL_API_RESPONSE_INVALID")
        document = json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        exc.close()
        return _failure("LOCAL_API_REQUEST_FAILED")
    except (OSError, HTTPException):
        return _failure("LOCAL_API_UNAVAILABLE")
    except (ValueError, RecursionError):
        return _failure("LOCAL_API_RESPONSE_INVALID")
    if not isinstance(document, dict):
        return _failure("LOCAL_API_RESPONSE_INVALID")
    output = _project_jobs(document, status=args.status) if command == "jobs" else project(document)
    if output is None:
        return _failure("LOCAL_API_RESPONSE_INVALID")
    print(json.dumps(output, sort_keys=True))
    return 0 if output["ok"] is True else 1

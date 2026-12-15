"""Read-only management commands for the existing trusted-host API."""
from __future__ import annotations

import argparse
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)


_HEALTH_URL = "http://127.0.0.1:5000/api/v2/health"
_MODULES_URL = "http://127.0.0.1:5000/api/v2/modules"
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


def _failure(code: str) -> int:
    print(json.dumps({"ok": False, "error_code": code}, sort_keys=True))
    return 1


def main(command: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"fwrouter {command}", allow_abbrev=False)
    if command == "modules":
        parser.add_argument("action", choices=("list",))
        url, project = _MODULES_URL, _project_modules
    elif command == "status":
        url, project = _HEALTH_URL, _project_status
    else:
        raise ValueError("Unsupported local API command.")
    parser.parse_args(argv)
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
    output = project(document) if isinstance(document, dict) else None
    if output is None:
        return _failure("LOCAL_API_RESPONSE_INVALID")
    print(json.dumps(output, sort_keys=True))
    return 0 if output["ok"] is True else 1

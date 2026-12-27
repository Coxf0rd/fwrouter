from __future__ import annotations

import json
from email.message import Message
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.request import HTTPHandler
from urllib.response import addinfourl

import pytest

from fwrouter_api.services import config_cli


def test_credential_file_accepts_private_file_under_sticky_tmp(tmp_path: Path):
    token = "a" * 64
    credential_dir = tmp_path / "owned"
    credential_dir.mkdir(mode=0o700)
    credential = credential_dir / "credential"
    credential.write_text(token, encoding="ascii")
    credential.chmod(0o600)

    assert config_cli._read_credential(str(credential)) == token


def test_credential_file_rejects_symlink_and_unsafe_parent(tmp_path: Path):
    token = "b" * 64
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "credential"
    target.write_text(token, encoding="ascii")
    target.chmod(0o600)
    link = private / "link"
    link.symlink_to(target)
    with pytest.raises((ValueError, OSError)):
        config_cli._read_credential(str(link))

    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o777)
    unsafe.chmod(0o777)
    exposed = unsafe / "credential"
    exposed.write_text(token, encoding="ascii")
    exposed.chmod(0o600)
    with pytest.raises(ValueError, match="CREDENTIAL_PATH_NOT_PRIVATE"):
        config_cli._read_credential(str(exposed))


def test_cli_response_validation_is_typed_and_binds_etag():
    document = {"ok": True, "data": {"client_list": {
        "show_inactive": False,
        "etag": '"cli1-' + "a" * 64 + '"',
        "compatibility_status": "current",
        "provenance": "default",
        "incarnation": None,
        "revision": None,
    }}}
    validated = config_cli._validated_resource(document, document["data"]["client_list"]["etag"])
    assert validated["show_inactive"] is False
    assert validated["resource"] == "ui-client-list"

    document["data"]["client_list"]["show_inactive"] = "false"
    with pytest.raises(ValueError, match="API_RESPONSE_INVALID"):
        config_cli._validated_resource(document, document["data"]["client_list"]["etag"])

    document["data"]["client_list"]["show_inactive"] = False
    with pytest.raises(ValueError, match="API_RESPONSE_INVALID"):
        config_cli._validated_resource(document, '"cli1-' + "b" * 64 + '"')


def test_cli_does_not_echo_unrecognized_api_error_text():
    assert config_cli._safe_error({"error": {"code": "TOKEN_" + "c" * 64}}) == "API_REQUEST_FAILED"
    assert config_cli._safe_error({"error": {"code": ["arbitrary"]}}) == "API_REQUEST_FAILED"


def test_global_help_exposes_configuration_client_without_running_operation(capsys):
    from fwrouter_api.cli import main

    with pytest.raises(SystemExit) as stopped:
        main(["--help"])
    assert stopped.value.code == 0
    help_text = capsys.readouterr().out
    assert "config" in help_text
    assert "status" in help_text
    assert "modules" in help_text
    assert "routing" in help_text
    assert "events" in help_text
    assert "rules" in help_text
    assert "clients" in help_text


class _ResponseBody(BytesIO):
    def __init__(self, value: bytes, *, read_error: IncompleteRead | None = None):
        super().__init__(value)
        self.read_sizes: list[int] = []
        self.read_error = read_error

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if self.read_error is not None:
            raise self.read_error
        return super().read(size)


def _fake_read_api(monkeypatch, payload: bytes | Exception, *, status: int = 200):
    read_error = payload if isinstance(payload, IncompleteRead) else None
    body = _ResponseBody(payload if isinstance(payload, bytes) else b"", read_error=read_error)
    requests = []

    def fake_open(_handler, request):
        requests.append(request)
        if isinstance(payload, Exception) and read_error is None:
            raise payload
        headers = Message()
        headers["Content-Type"] = "application/json"
        if status == 302:
            headers["Location"] = "http://127.0.0.1:5000/api/v2/system/summary"
        response = addinfourl(body, headers, request.full_url, status)
        response.msg = "synthetic-private-message"
        return response

    monkeypatch.setattr(HTTPHandler, "http_open", fake_open)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:65534")
    monkeypatch.setenv("no_proxy", "")
    return requests, body


def _assert_read_request(requests, path: str) -> None:
    assert len(requests) == 1
    request = requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == f"http://127.0.0.1:5000/api/v2/{path}"
    assert request.host == "127.0.0.1:5000"
    assert not request.has_proxy()
    assert request.data is None
    assert request.timeout == 5.0
    assert request.get_header("Accept") == "application/json"
    assert request.get_header("Authorization") is None
    assert request.get_header("Proxy-authorization") is None
    assert request.get_header("Cookie") is None


def _module(name: str, *, runtime: str) -> dict[str, object]:
    return {
        "module_name": name,
        "desired_state": "enabled",
        "lifecycle_mode": "managed",
        "runtime_state": runtime,
        "installed": True,
    }


@pytest.mark.no_database_autoinit
def test_modules_list_projects_only_safe_fields(monkeypatch, capsys):
    from fwrouter_api.cli import main
    from fwrouter_api.routes import modules as modules_routes

    modules = [_module("core", runtime="paused"), _module("vpn", runtime="not_configured")]
    private_fields = {
        "status_text": "synthetic-private-module-status",
        "error_message": "synthetic-private-module-error",
        "updated_at": "2099-01-01T00:00:00Z",
    }
    monkeypatch.setattr(
        modules_routes, "fetch_modules", lambda: [{**module, **private_fields} for module in modules],
    )
    payload = modules_routes.list_modules().model_dump(mode="json")
    assert len(payload["data"]["modules"]) == 2
    for row in payload["data"]["modules"]:
        assert {key: row[key] for key in private_fields} == private_fields
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["modules", "list"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {"ok": True, "modules": modules}
    _assert_read_request(requests, "modules")
    assert body.read_sizes == [64 * 1024 + 1]
    assert body.closed


@pytest.mark.parametrize("invalid", [
    {"module_name": "core"},
    {"module_name": "vpn\nprivate"},
    {"desired_state": []},
    {"lifecycle_mode": []},
    {"runtime_state": []},
    {"installed": 1},
], ids=[
    "duplicate-id", "unsafe-id", "desired-type", "lifecycle-type", "runtime-type", "installed-type",
])
def test_modules_list_rejects_bad_rows_without_partial_output(monkeypatch, capsys, invalid):
    from fwrouter_api.cli import main

    payload = {"ok": True, "error": None, "data": {"modules": [
        _module("core", runtime="paused"),
        {**_module("vpn", runtime="not_configured"), **invalid},
    ]}}
    _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["modules", "list"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID",
    }


@pytest.mark.parametrize(("ok", "status", "schema", "code", "expected"), [
    (True, "healthy", {"ok": True}, None, None),
    (False, "failed", None, "DATABASE_UNAVAILABLE", "DATABASE_UNAVAILABLE"),
    (False, "failed", {"ok": False}, "DATABASE_SCHEMA_MISMATCH", "DATABASE_SCHEMA_MISMATCH"),
    (False, "failed", {"ok": True}, "DATABASE_SCHEMA_MISMATCH", "LOCAL_API_RESPONSE_INVALID"),
    (False, "failed", None, "PRIVATE_SERVER_CODE", "LOCAL_API_RESPONSE_INVALID"),
    (1, "healthy", {"ok": True}, None, "LOCAL_API_RESPONSE_INVALID"),
], ids=[
    "healthy", "database-unavailable", "schema-mismatch", "inconsistent", "unknown-code", "not-bool",
])
def test_status_validates_health_contract(monkeypatch, capsys, ok, status, schema, code, expected):
    from fwrouter_api.cli import main

    payload = {
        "ok": ok,
        "data": {
            "service": "fwrouter-api",
            "status": status,
            "database": {"status": status, "schema": schema},
            "environment": "private", "version": "private",
        },
        "error": None if code is None else {"code": code, "message": "private"},
    }
    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["status"]) == (0 if expected is None else 1)
    output = json.loads(capsys.readouterr().out)
    if expected is None:
        assert output == {"ok": True, "status": "healthy", "database": {"status": "healthy"}}
    else:
        assert output == {"ok": False, "error_code": expected}
    _assert_read_request(requests, "health")


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("compatible", [True, False], ids=["accepted-legacy", "schema-mismatch"])
def test_status_reads_serialized_schema_compatibility(monkeypatch, capsys, compatible):
    from fwrouter_api.cli import main
    from fwrouter_api.routes import system

    profile = "legacy_migrated_schema27_manual_ping_additive"
    notes = ["synthetic-private-compatibility-note"]
    raw_schema = {
        "ok": compatible,
        "status": "ok" if compatible else "drift",
        "expected_schema_version": "27",
        "actual_schema_version": "27",
        "rebuild_required": not compatible,
        "problems": [],
        "tables": {},
    }
    if compatible:
        raw_schema.update(compatibility_profile=profile, compatibility_notes=notes)
    else:
        raw_schema["problems"] = [{
            "code": "SCHEMA_OBJECT_SET_MISMATCH",
            "object_type": "table",
            "missing": ["subjects"],
            "unexpected": [],
        }]
        raw_schema["tables"] = {"subjects": {"ok": False}}
    settings = SimpleNamespace(app_version="synthetic-private-version", environment="synthetic-private-environment")
    monkeypatch.setattr(system, "get_settings", lambda: settings)
    monkeypatch.setattr(system, "get_cached_schema_state", lambda: raw_schema)

    payload = system.health().model_dump(mode="json")
    data = payload["data"]
    database = data["database"]
    schema = database["schema"]
    assert payload["ok"] is compatible
    assert data["status"] == database["status"] == ("healthy" if compatible else "failed")
    assert data["version"] == settings.app_version and data["environment"] == settings.environment
    assert schema["expected_schema_version"] == schema["actual_schema_version"] == "27"
    assert schema["ok"] is compatible
    assert schema["rebuild_required"] is not compatible
    if compatible:
        assert payload["error"] is None
        assert schema["status"] == "ok" and schema["problem_count"] == 0
        assert schema["compatibility_profile"] == profile and schema["compatibility_notes"] == notes
        expected = {"ok": True, "status": "healthy", "database": {"status": "healthy"}}
    else:
        assert payload["error"]["code"] == "DATABASE_SCHEMA_MISMATCH"
        assert schema["status"] == "drift" and schema["problem_count"] == 1
        assert schema["drifted_tables"] == ["subjects"]
        assert "compatibility_profile" not in schema and "compatibility_notes" not in schema
        expected = {"ok": False, "error_code": "DATABASE_SCHEMA_MISMATCH"}
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["status"]) == (0 if compatible else 1)
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == expected
    _assert_read_request(requests, "health")
    assert body.read_sizes == [64 * 1024 + 1]
    assert body.closed


def test_status_requires_explicit_null_schema_for_unavailable_database(monkeypatch, capsys):
    from fwrouter_api.cli import main

    payload = {
        "ok": False,
        "data": {"service": "fwrouter-api", "status": "failed", "database": {"status": "failed"}},
        "error": {"code": "DATABASE_UNAVAILABLE"},
    }
    _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["status"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID",
    }


@pytest.mark.parametrize(("argv", "path"), [
    (["status"], "health"),
    (["modules", "list"], "modules"),
    (["routing", "show"], "state/routing"),
], ids=["status", "modules", "routing"])
@pytest.mark.parametrize(("payload", "http_status", "code"), [
    (b"private", 302, "LOCAL_API_REQUEST_FAILED"),
    (b"private", 403, "LOCAL_API_REQUEST_FAILED"),
    (TimeoutError("private"), 200, "LOCAL_API_UNAVAILABLE"),
    (IncompleteRead(b"private"), 200, "LOCAL_API_UNAVAILABLE"),
    (b"x" * (64 * 1024 + 1), 200, "LOCAL_API_RESPONSE_INVALID"),
    (b"not-json-private", 200, "LOCAL_API_RESPONSE_INVALID"),
    (b"[" * 2000 + b"]" * 2000, 200, "LOCAL_API_RESPONSE_INVALID"),
], ids=["redirect", "forbidden", "timeout", "truncated", "oversized", "invalid-json", "deep-json"])
def test_read_cli_rejects_bad_transport_or_payload(
    monkeypatch, capsys, argv, path, payload, http_status, code,
):
    from fwrouter_api.cli import main

    requests, body = _fake_read_api(monkeypatch, payload, status=http_status)

    assert main(argv) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {"ok": False, "error_code": code}
    _assert_read_request(requests, path)
    if http_status in {302, 403}:
        assert body.read_sizes == []
        assert body.closed
    elif isinstance(payload, IncompleteRead):
        assert body.read_sizes == [64 * 1024 + 1]
        assert body.closed


@pytest.mark.parametrize(
    ("apply_state", "live", "emergency", "expected_execution", "expected_observation", "expected_reconcile"),
    [
        ("clean", None, False, "idle", "missing", "runtime_drift"),
        (None, None, False, "unknown", "missing", "unknown"),
        ("clean", "direct", True, "idle", "running", "in_sync"),
        (None, "direct", True, "unknown", "running", "in_sync"),
        ("failed", "unknown", False, "failed", "degraded", "runtime_drift"),
        ("clean", "core_bypass", False, "idle", "degraded", "runtime_drift"),
    ],
    ids=[
        "clean-without-live", "missing-intent", "emergency-direct",
        "emergency-without-intent", "failed-with-unknown-live", "core-bypass-readback",
    ],
)
def test_routing_show_reads_serialized_state(
    monkeypatch, capsys, apply_state, live, emergency,
    expected_execution, expected_observation, expected_reconcile,
):
    from fwrouter_api.cli import main
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.routes.state import get_state_routing_endpoint
    from fwrouter_api.services import state_projection

    with db_session() as connection:
        connection.execute("DELETE FROM routing_global_state WHERE id = 1")
        if apply_state is not None:
            connection.execute(
                "INSERT INTO routing_global_state (id, desired_mode, applied_mode, apply_state, error_message) "
                "VALUES (1, 'vpn', 'selective', ?, ?)",
                (apply_state, "synthetic-private-apply-error" if apply_state == "failed" else None),
            )

    monkeypatch.setattr(state_projection, "read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr(state_projection, "read_applied_manifest", lambda: None)
    monkeypatch.setattr(
        state_projection, "emergency_override",
        lambda: {"provider_managed": True, "emergency_direct": True} if emergency else None,
    )
    monkeypatch.setattr(state_projection, "build_runtime_enforcement_state", lambda: {
        "live_global_mode": live,
        "enforcement_level": "owned_table_missing" if live is None else "global_direct_only",
        "traffic_enforcement_guaranteed": emergency and live == "direct",
    })

    payload = get_state_routing_endpoint().model_dump(mode="json")
    assert payload["error"] is None
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["routing", "show"]) == 0
    rendered = json.loads(capsys.readouterr().out)
    assert rendered["routing"]["has_error"] is (apply_state == "failed")
    assert rendered == {"ok": True, "routing": {
        "desired_mode": "vpn" if apply_state is not None else None,
        "applied_mode": "selective" if apply_state is not None else None,
        "live_mode": live,
        "execution_state": expected_execution,
        "observation_state": expected_observation,
        "reconcile_state": expected_reconcile,
        "effective_override": "emergency_direct" if emergency else None,
        "has_error": apply_state == "failed",
    }}
    _assert_read_request(requests, "state/routing")
    assert body.read_sizes == [64 * 1024 + 1]
    assert body.closed


@pytest.mark.parametrize(("block", "field", "value"), [
    ("execution", "legacy_apply_state", None),
    ("effective", "effective_override", None),
    ("effective", "global_mode", []),
    ("execution", "error_code", True),
    ("observation", "state", "unrecognized-private-observation"),
], ids=["missing-intent-marker", "missing-override", "mode-type", "error-type", "unknown-enum"])
def test_routing_show_rejects_missing_or_invalid_fields(monkeypatch, capsys, block, field, value):
    from fwrouter_api.cli import main

    routing = {
        "intent": {"mode": "direct"},
        "execution": {
            "applied_mode": None, "state": "unknown", "legacy_apply_state": None,
            "error_code": None, "error_message": None,
        },
        "observation": {"state": "missing"},
        "reconcile": {"state": "unknown"},
        "effective": {"global_mode": None, "effective_override": None},
    }
    if value is None:
        del routing[block][field]
    else:
        routing[block][field] = value
    payload = {"ok": True, "error": None, "data": {"routing": routing}}
    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["routing", "show"]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID"}
    _assert_read_request(requests, "state/routing")


_EVENTS_SAMPLE_PATH = "events/recent?type=operational&limit=10&view=summary"


@pytest.mark.parametrize("levels", [("debug", "info", "info", "warning", "error"), ()], ids=["mixed", "empty"])
def test_events_summary_counts_serialized_operational_sample(monkeypatch, capsys, levels):
    from fwrouter_api.cli import main
    from fwrouter_api.routes import events

    def fake_list(**kwargs):
        assert kwargs == {"limit": 10, "event_category": "operational", "severity": None, "entity_id": None, "since": None}
        return {"audit": [], "diagnostic": [], "operational": [
            {
                "event_id": f"synthetic-private-id-{index}", "severity": severity, "message": "synthetic-private-event",
                "timestamp": "2099-01-01T00:00:00Z", "details": {"error_code": "synthetic-private-error"},
            }
            for index, severity in enumerate(levels)
        ]}

    monkeypatch.setattr(events, "list_recent_events", fake_list)
    payload = events.list_recent_events_endpoint(type="operational", limit=10, view="summary")
    if levels:
        assert payload["operational"][0]["message"] == "synthetic-private-event"
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["events", "summary"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "sampled_count": len(levels), "severity_counts": {
        "debug": int(bool(levels)), "info": 2 if levels else 0,
        "warning": int(bool(levels)), "error": int(bool(levels)),
    }}
    _assert_read_request(requests, _EVENTS_SAMPLE_PATH)
    assert body.read_sizes == [64 * 1024 + 1] and body.closed


@pytest.mark.parametrize(("field", "value"), [
    ("audit", [{"severity": "info"}]),
    ("diagnostic", None),
    ("operational", [{"severity": "info"}] * 11),
    ("operational", [{"severity": "info"}, {"severity": []}]),
    ("operational", [{"severity": "info"}, {"severity": "synthetic-private-unknown"}]),
], ids=["foreign-category", "invalid-array", "over-limit", "severity-type", "severity-enum"])
def test_events_summary_rejects_malformed_sample_without_partial_counts(monkeypatch, capsys, field, value):
    from fwrouter_api.cli import main

    payload = {"audit": [], "operational": [{"severity": "info"}], "diagnostic": []}
    payload[field] = value
    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["events", "summary"]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID"}
    _assert_read_request(requests, _EVENTS_SAMPLE_PATH)


@pytest.mark.parametrize(("status", "exists", "mode", "execution", "observation", "reconcile"), [
    ("clean", True, "vpn", "idle", "running", "in_sync"),
    ("clean", False, "vpn", "idle", "missing", "observation_stale"),
    ("not_configured", False, None, "unknown", "missing", "observation_stale"),
    ("failed", True, "vpn", "failed", "unknown", "runtime_drift"),
], ids=["configured-clean", "missing-artifact", "not-configured", "failed"])
def test_rules_show_reads_serialized_rules_without_private_fields(
    monkeypatch, capsys, tmp_path, status, exists, mode, execution, observation, reconcile,
):
    from fwrouter_api.cli import main
    from fwrouter_api.routes.state import get_state_rules_endpoint
    from fwrouter_api.services import state_projection

    path = tmp_path / "synthetic-private-artifact"
    if exists:
        path.touch()
    monkeypatch.setattr(state_projection, "get_rules_state", lambda: {
        "status": status, "selective_default": "direct" if mode is None else mode,
        "manual_active_path": str(path),
        "error_code": "synthetic-private-code" if status == "failed" else None,
        "error_message": "synthetic-private-text" if status == "failed" else None,
    })
    monkeypatch.setattr(state_projection, "list_rules_metadata", lambda: [{"version_name": "synthetic-private-version"}])
    payload = get_state_rules_endpoint().model_dump(mode="json")
    assert payload["data"]["rules"]["legacy"]["raw"]["state"]["manual_active_path"] == str(path)
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["rules", "show"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "rules": {
        "intent_state": "not_configured" if mode is None else "configured",
        "selective_default": mode, "execution_state": execution,
        "observation_state": observation, "reconcile_state": reconcile,
    }}
    _assert_read_request(requests, "state/rules")
    assert body.read_sizes == [64 * 1024 + 1] and body.closed


@pytest.mark.parametrize(("block", "patch"), [
    ("intent", {"mode": False}),
    ("reconcile", {"state": "synthetic-private-unknown"}),
    ("observation", None),
], ids=["mode-type", "unknown-enum", "missing-block"])
def test_rules_show_rejects_malformed_state(monkeypatch, capsys, block, patch):
    from fwrouter_api.cli import main

    rules = {
        "intent": {"state": "configured", "mode": "vpn"}, "execution": {"state": "idle"},
        "observation": {"state": "running"}, "reconcile": {"state": "in_sync"},
    }
    if patch is None:
        del rules[block]
    else:
        rules[block].update(patch)
    payload = {"ok": True, "error": None, "data": {"rules": rules}}
    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["rules", "show"]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID"}
    _assert_read_request(requests, "state/rules")


_DIAGNOSTICS_SUMMARY_PATH = "diagnose?view=summary"
_DIAGNOSTIC_SECTION_NAMES = ("database", "subjects", "routing", "vpn", "connections", "watchdog")


@pytest.mark.parametrize(("overall", "updates", "ok"), [
    ("healthy", {"vpn": {"status": "inactive"}, "watchdog": {"status": "disabled"}}, True),
    ("healthy", {"connections": {"status": "warning", "overall_impact": False}}, True),
    ("healthy", {"connections": {"status": "warning", "overall_impact": True}}, False),
    ("healthy", {"connections": {"status": "warning"}}, False),
    ("healthy", {"connections": {"status": "warning", "overall_impact": 0}}, False),
    ("failed", {}, False),
    ("unknown", {}, False),
    ("healthy", {"vpn": {"status": "unknown"}}, False),
    ("healthy", {"vpn": {"status": "failed"}}, False),
    ("healthy", {"vpn": {"status": "degraded"}}, False),
], ids=[
    "healthy-with-inactive-disabled", "optional-warning", "impactful-warning", "unclassified-warning",
    "nonboolean-impact", "hidden-failure", "unknown-overall", "unknown-section", "failed-section", "degraded-section",
])
def test_status_diagnostics_projects_serialized_health_sections(monkeypatch, capsys, overall, updates, ok):
    from fwrouter_api.cli import main
    from fwrouter_api.routes import diagnose
    from fwrouter_api.services import diagnostics

    sections = {name: {"status": "healthy", **updates.get(name, {})} for name in _DIAGNOSTIC_SECTION_NAMES}
    sections["subjects"].update(
        reason="synthetic-private-diagnostics-reason",
        reason_code="SYNTHETIC_PRIVATE_DIAGNOSTICS_CODE",
        affected_entities=[{"display_name": "Synthetic Private Diagnostics Label"}],
        affected_entity_count=3,
        last_observation="2099-12-01T00:00:00Z",
    )

    def build_report(*, include_history):
        assert include_history is False
        return diagnostics.DiagnosticReport(
            status=overall, summary={"hidden_sections": {"modules": {"status": overall}}},
            sections=sections, generated_at="2099-12-02T00:00:00Z",
        )

    monkeypatch.setattr(diagnostics, "build_diagnostic_report", build_report)
    payload = diagnose.get_diagnose_endpoint(view="summary")
    assert payload["sections"]["subjects"]["affected_entities"] == [
        {"display_name": "Synthetic Private Diagnostics Label"},
    ]
    requests, body = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["status", "--diagnostics"]) == (0 if ok else 1)
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": ok, "status": overall,
        "sections": {name: section["status"] for name, section in sections.items()},
    }
    _assert_read_request(requests, _DIAGNOSTICS_SUMMARY_PATH)
    assert body.read_sizes == [64 * 1024 + 1] and body.closed


def test_status_diagnostics_preserves_database_failure_and_unknown_sections(monkeypatch, capsys):
    from fwrouter_api.cli import main
    from fwrouter_api.routes import diagnose
    from fwrouter_api.services import diagnostics

    monkeypatch.setattr(diagnostics, "_check_database", lambda: (
        {"status": "failed", "reason_code": "DATABASE_UNAVAILABLE"}, [],
    ))
    monkeypatch.setattr(diagnostics, "build_reconcile_response", lambda: pytest.fail("database admission failed"))
    payload = diagnose.get_diagnose_endpoint(view="summary")
    assert payload["sections"]["routing"]["reason_code"] == "NOT_RUN_DATABASE_ADMISSION_FAILED"
    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())

    assert main(["status", "--diagnostics"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "status": "failed",
        "sections": {name: "failed" if name == "database" else "unknown" for name in _DIAGNOSTIC_SECTION_NAMES},
    }
    _assert_read_request(requests, _DIAGNOSTICS_SUMMARY_PATH)


@pytest.mark.parametrize("case", [
    "missing-section", "extra-section", "overall-type", "section-not-object", "status-enum",
])
def test_status_diagnostics_rejects_incomplete_or_invalid_status(monkeypatch, capsys, case):
    from fwrouter_api.cli import main

    sections = {name: {"status": "healthy"} for name in _DIAGNOSTIC_SECTION_NAMES}
    payload = {"status": "healthy", "sections": sections}
    if case == "missing-section":
        del sections["watchdog"]
    elif case == "extra-section":
        sections["synthetic-extra-section"] = {"status": "healthy"}
    elif case == "overall-type":
        payload["status"] = ["healthy"]
    elif case == "section-not-object":
        sections["vpn"] = "healthy"
    else:
        sections["watchdog"]["status"] = "synthetic-private-status"

    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["status", "--diagnostics"]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID"}
    _assert_read_request(requests, _DIAGNOSTICS_SUMMARY_PATH)


_CLIENTS_SAMPLE_PATH = "state/subjects?limit=10&include_legacy=false"


def test_clients_summary_reads_serialized_subject_sample(monkeypatch, capsys, tmp_path: Path):
    from fwrouter_api.cli import main
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import db_session, readonly_db_session_scope
    from fwrouter_api.routes.state import get_state_subjects_endpoint
    from fwrouter_api.services import provider_recovery, state_projection

    assert get_settings().paths.db_path.is_relative_to(tmp_path)
    monkeypatch.setattr(provider_recovery, "emergency_override", lambda: None)
    monkeypatch.setattr(state_projection, "build_runtime_enforcement_state", lambda: {
        "supported_modes": {"direct": True, "vpn": False, "selective": False},
    })
    monkeypatch.setattr(
        state_projection, "cached_external_source_observations",
        lambda provider: {"ok": True, "provider": provider, "provider_connection_id": None, "by_subject_id": {}},
    )

    fixtures = [
        # Highest priority but deleted, therefore not part of the ten-row window.
        ("lan", "lan_client", "native", "direct", "clean", 1, 1),
        ("lan", "lan_client", "native", "direct", "failed", 1, 0),
        ("tailscale", "external_network_source", "tailscale", "direct", "clean", 1, 0),
        ("xray", "vless_client", "xray", "disabled", "clean", 1, 0),
        ("host", "host_runtime", "native", "direct", "clean", 1, 0),
        ("docker", "docker_runtime", "native", "direct", "clean", 1, 0),
        ("fwrouter", "router_core", "native", "direct", "clean", 1, 0),
        ("future-kind", "unknown", "unknown", "direct", "clean", 1, 0),
        ("host", "host_runtime", "native", "direct", "clean", 1, 0),
        ("host", "host_runtime", "native", "direct", "clean", 1, 0),
        ("lan", "lan_client", "native", "direct", "clean", 0, 0),
        ("lan", "lan_client", "native", "direct", "clean", 0, 0),  # Outside the window.
    ]
    with db_session() as connection:
        connection.executemany(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, desired_mode, apply_state,
                is_active, is_deleted, applied_mode, runtime_state, stable_key, alias, last_seen_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'direct', 'active', ?, ?, ?, ?)
            """,
            [
                (f"private-subject-{index}", *row, f"private-key-{index}", f"private-alias-{index}",
                 f"2026-01-{31 - index:02d}T00:00:00Z",
                 json.dumps({"connection_id": "private-connection"}) if index == 2 else None)
                for index, row in enumerate(fixtures)
            ],
        )

    with readonly_db_session_scope():
        payload = get_state_subjects_endpoint(include_deleted=False, limit=10, include_legacy=False).model_dump(mode="json")
    items = payload["data"]["subjects"]["items"]
    assert {item["entity"]["id"] for item in items} == {f"private-subject-{index}" for index in range(1, 11)}
    assert all("legacy" not in item for item in items)
    data = json.dumps(payload).encode()
    assert b"private-subject-2" in data and b"private-alias-2" in data
    requests, body = _fake_read_api(monkeypatch, data)

    assert main(["clients", "summary"]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert json.loads(captured.out) == {
        "ok": True, "sampled_subject_count": 10, "sampled_client_count": 4, "unclassified_subject_count": 1,
        "client_projection_counts": {
            "healthy": 0, "warning": 0, "degraded": 0, "failed": 1, "inactive": 1, "disabled": 1, "unknown": 1,
        },
    }
    _assert_read_request(requests, _CLIENTS_SAMPLE_PATH)
    assert body.read_sizes == [64 * 1024 + 1] and body.closed


@pytest.mark.parametrize("case", ["missing-intent", "type-nonstring", "state-enum", "total-type", "oversized", "api-refused"])
def test_clients_summary_rejects_invalid_sample_without_partial_output(monkeypatch, capsys, case):
    from fwrouter_api.cli import main

    row = {
        "intent": {"details": {"subject_type": "lan"}},
        "projection": {"state": "healthy"},
        "entity": {"label": "synthetic-private-label"},
    }
    subjects = {"items": [row], "summary": {"total_count": 1}}
    payload = {"ok": True, "error": None, "data": {"subjects": subjects}}
    if case == "missing-intent":
        del row["intent"]
    elif case == "type-nonstring":
        row["intent"]["details"]["subject_type"] = []
    elif case == "state-enum":
        row["projection"]["state"] = "synthetic-private-state"
    elif case == "total-type":
        subjects["summary"]["total_count"] = True
    elif case == "oversized":
        subjects["items"] *= 11
        subjects["summary"]["total_count"] = 11
    else:
        payload.update(ok=False, error={"message": "synthetic-private-error"})

    requests, _ = _fake_read_api(monkeypatch, json.dumps(payload).encode())
    assert main(["clients", "summary"]) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert json.loads(captured.out) == {"ok": False, "error_code": "LOCAL_API_RESPONSE_INVALID"}
    _assert_read_request(requests, _CLIENTS_SAMPLE_PATH)


@pytest.mark.parametrize(("argv", "path"), [
    (["events", "summary"], _EVENTS_SAMPLE_PATH),
    (["rules", "show"], "state/rules"),
    (["status", "--diagnostics"], _DIAGNOSTICS_SUMMARY_PATH),
    (["clients", "summary"], _CLIENTS_SAMPLE_PATH),
], ids=["events", "rules", "status-diagnostics", "clients"])
@pytest.mark.parametrize(("status", "payload", "code", "reads"), [
    (302, b"synthetic-private-redirect", "LOCAL_API_REQUEST_FAILED", []),
    (403, b"synthetic-private-denial", "LOCAL_API_REQUEST_FAILED", []),
    (200, b"x" * (64 * 1024 + 1), "LOCAL_API_RESPONSE_INVALID", [64 * 1024 + 1]),
], ids=["redirect", "forbidden", "oversized"])
def test_summary_cli_preserves_bounded_trusted_transport(monkeypatch, capsys, argv, path, status, payload, code, reads):
    from fwrouter_api.cli import main

    requests, body = _fake_read_api(monkeypatch, payload, status=status)
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": code}
    _assert_read_request(requests, path)
    assert body.read_sizes == reads and body.closed


@pytest.mark.parametrize("argv", [
    ["events", "summary", "--limit", "11"],
    ["rules", "show", "--url", "http://invalid.example"],
    ["status", "--diag"],
    ["status", "--diagnostics", "--url", "http://invalid.example"],
    ["clients", "list"],
    ["clients", "summary", "--limit", "11"],
], ids=["events", "rules", "status-diagnostics-abbreviated", "status-diagnostics-extra", "clients-list", "clients-extra"])
def test_summary_cli_rejects_extra_arguments_before_transport(monkeypatch, argv):
    from fwrouter_api.cli import main

    requests, _ = _fake_read_api(monkeypatch, b"{}")
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == 2
    assert requests == []


@pytest.mark.parametrize("module_name", ["vpn", "xray"])
def test_split_headless_external_module_api_and_cli_preserve_ownership(monkeypatch, capsys, module_name):
    from fastapi.testclient import TestClient
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.cli import main
    from fwrouter_api.main import create_app
    from fwrouter_api.services import modules, runtime_adapters
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.db.connection import db_session

    monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", False)
    monkeypatch.setattr(managed_components, "XRAY_AVAILABLE", False)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(modules, "get_default_job_manager", lambda: pytest.fail("unexpected managed job"))
    client = TestClient(create_app(enable_startup_tasks=False))
    with db_session() as connection:
        revision = read_core_intent_revision(connection)
    endpoint = f"/api/v2/modules/{module_name}"
    assert client.post(endpoint + "/lifecycle-mode", json={"lifecycle_mode": "external"}).json()["ok"]
    for desired in ("enabled", "disabled"):
        response = client.post(endpoint + "/desired-state", json={"desired_state": desired})
        payload = response.json()
        assert response.status_code == 200 and payload["ok"] and payload["data"]["job"] is None
        module = payload["data"]["module"]
        assert module["apply_state"] == "clean" and module["lifecycle_mode"] == "external"
        assert module["desired_state"] == desired
        listing = client.get("/api/v2/modules")
        assert listing.status_code == 200
        requests, _ = _fake_read_api(monkeypatch, listing.content)
        assert main(["modules", "list"]) == 0
        output = json.loads(capsys.readouterr().out)
        by_name = {item["module_name"]: item for item in output["modules"]}
        assert by_name[module_name]["desired_state"] == desired
        assert by_name[module_name]["lifecycle_mode"] == "external"
        assert by_name["core"]["desired_state"] == "enabled"
        _assert_read_request(requests, "modules")
        role = (runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE if module_name == "vpn"
                else runtime_adapters.RUNTIME_ROLE_EXPLICIT_CLIENT)
        assert runtime_adapters.active_runtime_adapter(role)["adapter_id"] == "none"
    with db_session() as connection:
        assert read_core_intent_revision(connection) == revision
    failed = client.post(endpoint + "/lifecycle-mode", json={"lifecycle_mode": "managed"}).json()
    assert not failed["ok"] and failed["error"]["code"] == "MODULE_STATE_INVALID"
    assert client.get(endpoint).json()["data"]["module"]["lifecycle_mode"] == "external"

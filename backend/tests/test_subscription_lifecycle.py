from __future__ import annotations
from _test_support import configure_test_state_dir_without_schedulers as _configure_env
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import get_db_path, initialize_database


import json
import hashlib
import sqlite3
import socket
import ssl
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
from _example_provider import provider_catalog as provider_catalog

import fwrouter_api.adapters.subscription as subscription_adapter_module
import fwrouter_api.adapters.protocol_integration as protocol_integration_module
import fwrouter_api.routes.subscription as subscription_route
import fwrouter_api.services.subscription_refresh_job as subscription_refresh_job
from fwrouter_api.adapters.subscription import (
    CLIENT_COMPATIBLE_PROFILE,
    SubscriptionRequestProfile,
    HttpMihomoSubscriptionAdapter,
    SubscriptionRefreshResult,
    SubscriptionRefreshStatus,
    SubscriptionServer,
    detect_subscription_payload,
    parse_subscription_payload,
)
from fwrouter_api.adapters.protocol_integration import (
    ProtocolHookResult,
    ProtocolIntegration,
    ProtocolIntegrationCapabilities,
)
from fwrouter_api.jobs.manager import JobManager
from fwrouter_api.main import create_app
from fwrouter_api.services.jobs import JobLockConflictError, get_job, mark_job_running
from fwrouter_api.services import subscription as subscription_service
from fwrouter_api.services import subscription_pipeline as pipeline_service
from fwrouter_api.services.subscription import (
    get_subscription_state,
    normalize_subscription_urls,
    refresh_subscription_inventory_batch,
    refresh_subscription_inventory,
    save_subscription_url,
    upgrade_subscription_registry,
    validate_subscription_url,
)
from fwrouter_api.services.server_state import ensure_routing_global_state
from fwrouter_api.services.subscription_profiles import (
    list_desired_subscription_xray_clients,
    resolve_subscription_client,
    set_xray_subscription_group_mode_intent,
)
from fwrouter_api.services.subjects import list_subjects




class _FakeSubscriptionAdapter:
    def __init__(self, result: SubscriptionRefreshResult) -> None:
        self.result = result
        self.calls: list[str] = []

    def refresh(self, url: str) -> SubscriptionRefreshResult:
        self.calls.append(url)
        return self.result


class _FakeSubscriptionAdapterByUrl:
    def __init__(self, results: dict[str, SubscriptionRefreshResult]) -> None:
        self.results = results
        self.calls: list[str] = []

    def refresh(self, url: str) -> SubscriptionRefreshResult:
        self.calls.append(url)
        return self.results[url]


class _FakeHttpClient:
    calls: list[dict[str, object]] = []
    responses: list[httpx.Response] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.kwargs = kwargs

    def __enter__(self) -> "_FakeHttpClient":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, url: str) -> httpx.Response:
        self.__class__.calls.append(
            {
                "url": url,
                "headers": dict(self.kwargs.get("headers") or {}),
            }
        )
        response = self.__class__.responses.pop(0)
        if response.request is None:
            response._request = httpx.Request("GET", url)
        return response


def _fake_response(
    body: str,
    *,
    content_type: str = "text/plain; charset=utf-8",
    url: str = "https://example.test/sub",
) -> httpx.Response:
    return httpx.Response(
        200,
        content=body.encode("utf-8"),
        headers={"content-type": content_type},
        request=httpx.Request("GET", url),
    )


def _install_fake_http(monkeypatch, *responses: httpx.Response) -> None:
    _FakeHttpClient.calls = []
    _FakeHttpClient.responses = list(responses)
    monkeypatch.setattr(subscription_adapter_module.httpx, "Client", _FakeHttpClient)


def _success_refresh_result(*names: str) -> SubscriptionRefreshResult:
    servers = [
        SubscriptionServer(
            server_id=name,
            server_name=name,
            provider_name="subscription",
            raw={"name": name, "type": "vless"},
        )
        for name in names
    ]
    return SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=servers,
        message="refresh ok",
        metadata={"url": "https://example.test/sub", "servers_count": len(servers)},
    )


def _failed_refresh_result() -> SubscriptionRefreshResult:
    return SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.FAILED,
        message="download failed",
        error_code="SUBSCRIPTION_DOWNLOAD_FAILED",
        error_message="download failed",
        metadata={"url": "https://example.test/sub"},
    )


def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


class _FakeRefreshJobManager:
    def __init__(self, job: dict[str, object] | None = None) -> None:
        self.created: list[dict[str, object]] = []
        self.started: list[str] = []
        self.job = job or {
            "job_id": "job-refresh-1",
            "job_type": "subscription_refresh",
            "status": "running",
            "lock_key": "subscription_refresh",
        }

    def create(self, job_type: str, **kwargs: object) -> dict[str, object]:
        self.created.append({"job_type": job_type, **kwargs})
        return dict(self.job)

    def register_handler(self, job_type: str, handler: object) -> None:
        return None

    def start_job(self, job_id: str) -> dict[str, object]:
        self.started.append(job_id)
        return dict(self.job)


def test_subscription_detection_identifies_clash_yaml() -> None:
    detection = detect_subscription_payload(
        "proxies:\n  - name: alpha\n    type: vless\n    server: one.example\n",
        content_type="text/yaml",
    )

    assert detection.detected_format == "clash_yaml"
    assert detection.raw_entry_count == 1
    assert detection.parseable_by_current_parser is True
    assert detection.provider_placeholder is False


def test_subscription_detection_identifies_base64_uri_subscription() -> None:
    payload = "dmxlc3M6Ly91dWlkQG9uZS5leGFtcGxlOjQ0Mz9zZWN1cml0eT1yZWFsaXR5I2FscGhhCg=="

    detection = detect_subscription_payload(payload)

    assert detection.detected_format == "base64_subscription"
    assert detection.raw_entry_count == 1
    assert detection.parseable_by_current_parser is True
    assert detection.unsupported_reason is None


def test_subscription_detection_identifies_plain_uri_lines() -> None:
    detection = detect_subscription_payload(
        "vless://uuid@one.example:443?security=reality#alpha\n"
        "trojan://secret@two.example:443#beta\n"
    )

    assert detection.detected_format == "plain_uri_lines"
    assert detection.raw_entry_count == 2
    assert detection.parseable_by_current_parser is True
    assert detection.unsupported_reason is None


def test_subscription_detection_identifies_json_profile() -> None:
    detection = detect_subscription_payload(
        json.dumps({"outbounds": [{"protocol": "vless"}, {"protocol": "freedom"}]})
    )

    assert detection.detected_format == "json_profile"
    assert detection.raw_entry_count == 2
    assert detection.parseable_by_current_parser is True
    assert detection.unsupported_reason is None


def test_subscription_detection_marks_provider_placeholder() -> None:
    detection = detect_subscription_payload(
        "proxies:\n"
        "  - name: Ваше приложение не поддерживается.\n"
        "    type: direct\n"
    )

    assert detection.detected_format == "clash_yaml"
    assert detection.provider_placeholder is True
    assert detection.parseable_by_current_parser is False
    assert detection.unsupported_reason == "provider_placeholder"


def test_subscription_fetch_profiles_preserve_device_headers(monkeypatch) -> None:
    _install_fake_http(monkeypatch, _fake_response("proxies: []"))
    monkeypatch.setattr(subscription_adapter_module, "private_setting", lambda name, default: {
        "x-device-model": "example-device", "x-hwid": "fixture-id", "invalid": 123,
    })
    profile = SubscriptionRequestProfile(
        name="custom", user_agent="fixture/1", headers=subscription_adapter_module._private_device_headers(),
    )
    result = HttpMihomoSubscriptionAdapter().fetch_with_profile("https://example.test/sub", request_profile=profile)
    assert result.ok is True
    assert _FakeHttpClient.calls[0]["headers"] == {
        "User-Agent": "fixture/1", "x-device-model": "example-device", "x-hwid": "fixture-id",
    }


@pytest.fixture
def request_profiles(monkeypatch):
    first = SubscriptionRequestProfile(name="example", user_agent="fixture/1", accept="text/yaml")
    monkeypatch.setattr(subscription_adapter_module, "SUBSCRIPTION_REQUEST_PROFILES", {
        first.name: first, CLIENT_COMPATIBLE_PROFILE.name: CLIENT_COMPATIBLE_PROFILE,
    })
    return first, CLIENT_COMPATIBLE_PROFILE


def test_subscription_request_profiles_have_independent_headers(monkeypatch, request_profiles) -> None:
    _install_fake_http(monkeypatch, _fake_response("proxies: []"), _fake_response("proxies: []"))
    HttpMihomoSubscriptionAdapter().inspect_request_profiles("https://example.test/full")
    first, second = [call["headers"] for call in _FakeHttpClient.calls]
    assert first == request_profiles[0].request_headers()
    assert second == request_profiles[1].request_headers()
    assert first["Accept"] != second["Accept"]
    assert first["User-Agent"] != second["User-Agent"]


def test_subscription_full_payload_detected_and_refresh_parses_uri(monkeypatch) -> None:
    _install_fake_http(
        monkeypatch,
        _fake_response("vless://uuid@one.example:443#alpha"),
        _fake_response("vless://uuid@one.example:443#alpha"),
        _fake_response("vless://uuid@one.example:443#alpha"),
    )
    adapter = HttpMihomoSubscriptionAdapter()

    fetched = adapter.fetch_with_profile(
        "https://example.test/full",
        request_profile=CLIENT_COMPATIBLE_PROFILE,
    )
    refreshed = adapter.refresh("https://example.test/full")

    assert fetched.ok is True
    assert fetched.metadata["detected_format"] == "plain_uri_lines"
    assert fetched.metadata["parseable_by_current_parser"] is True
    assert refreshed.ok is True
    assert refreshed.servers[0].server_name == "alpha"


def test_subscription_refresh_prefers_parseable_profile_over_higher_ranked_json(monkeypatch, request_profiles) -> None:
    json_profile = json.dumps({
        "remarks": "profile",
        "outbounds": [{"protocol": "hysteria2", "settings": {}}],
    })
    yaml_profile = (
        "proxies:\n"
        "  - name: alpha\n"
        "    type: hysteria2\n"
        "    server: one.example\n"
        "    port: 443\n"
        "    password: fixture-secret\n"
    )
    _install_fake_http(
        monkeypatch,
        _fake_response(yaml_profile, content_type="text/yaml"),
        _fake_response(json_profile, content_type="application/json"),
    )

    result = HttpMihomoSubscriptionAdapter().refresh("https://example.test/sub")

    assert result.ok is True
    assert result.servers[0].server_name == "alpha"
    assert result.metadata["request_profile"] == "example"
    assert result.metadata["detected_format"] == "clash_yaml"


def test_subscription_refresh_preserves_parseable_uri_preference(monkeypatch, request_profiles) -> None:
    yaml_profile = "proxies:\n  - name: alpha\n    type: vless\n    server: one.example\n    port: 443\n    uuid: fixture-id\n"
    uri_profile = "hysteria2://fixture-secret@hy2.example:443/?sni=edge.example#beta"
    _install_fake_http(
        monkeypatch,
        _fake_response(yaml_profile, content_type="text/yaml"),
        _fake_response(uri_profile, content_type="text/plain"),
    )

    result = HttpMihomoSubscriptionAdapter().refresh("https://example.test/sub")

    assert result.ok is True
    assert result.servers[0].server_name == "beta"
    assert result.metadata["request_profile"] == "client_compatible"
    assert result.metadata["detected_format"] == "plain_uri_lines"


def test_subscription_refresh_keeps_best_failed_candidate_diagnostics(monkeypatch, request_profiles) -> None:
    yaml_profile = "proxies:\n  - name: unusable\n    type: hysteria2\n    server: one.example\n    port: 443\n"
    json_profile = json.dumps({
        "remarks": "unsupported profile",
        "outbounds": [{"protocol": "hysteria2", "settings": {}}],
    })
    _install_fake_http(
        monkeypatch,
        _fake_response(yaml_profile, content_type="text/yaml"),
        _fake_response(json_profile, content_type="application/json"),
    )

    result = HttpMihomoSubscriptionAdapter().refresh("https://example.test/sub")

    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_SERVERS_EMPTY"
    assert result.error_message == "No supported entries were parsed."
    assert result.metadata["request_profile"] == "client_compatible"
    assert result.metadata["detected_format"] == "json_profile"


def test_subscription_fetch_diagnostics_do_not_include_credentials(monkeypatch) -> None:
    # Stable parser fixture identity; reserved .test name keeps it synthetic.
    secret_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "subscription-fixture.fwrouter.test"))
    secret_key = "very-secret-public-key"
    _install_fake_http(
        monkeypatch,
        _fake_response(
            f"vless://{secret_uuid}@one.example:443?pbk={secret_key}&sid=abc#alpha"
        ),
    )
    adapter = HttpMihomoSubscriptionAdapter()

    result = adapter.fetch_with_profile(
        "https://example.test/sub",
        request_profile=CLIENT_COMPATIBLE_PROFILE,
    )

    diagnostics = json.dumps(result.metadata, ensure_ascii=False)
    assert result.ok is True
    assert secret_uuid not in diagnostics
    assert secret_key not in diagnostics


def test_subscription_connection_reset_has_typed_redacted_error(monkeypatch) -> None:
    token = "private-query-token"

    class _ResetClient(_FakeHttpClient):
        def get(self, url: str) -> httpx.Response:
            error = httpx.ConnectError(
                f"connection reset while requesting https://user:password@example.test/sub?token={token}"
            )
            error.__cause__ = OSError(104, "Connection reset by peer")
            raise error

    monkeypatch.setattr(subscription_adapter_module.httpx, "Client", _ResetClient)
    result = HttpMihomoSubscriptionAdapter().fetch_with_profile(
        f"https://user:password@example.test/sub?token={token}"
    )

    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_DOWNLOAD_FAILED"
    assert result.error_message == "Subscription download failed (connection_reset)."
    assert result.metadata["transport_kind"] == "connection_reset"
    assert result.metadata["transport_errno"] == 104
    diagnostics = json.dumps({"message": result.error_message, "metadata": result.metadata})
    assert token not in diagnostics
    assert "password" not in diagnostics
    assert "user:" not in diagnostics


def test_subscription_timeout_tls_and_http_status_failures_are_redacted_without_retry(monkeypatch) -> None:
    request_url = "https://user:password@example.test/sub?token=private-token"
    request = httpx.Request("GET", request_url)
    cases = [
        (httpx.ConnectTimeout(f"timeout for {request_url}", request=request), "timeout", {}),
        (httpx.ConnectError(f"TLS failure for {request_url}", request=request), "transport_error", {}),
        (
            httpx.HTTPStatusError(
                f"429 for {request_url}", request=request,
                response=httpx.Response(429, request=request),
            ),
            "http_status",
            {"http_status": 429},
        ),
    ]

    for error, expected_kind, expected_details in cases:
        calls: list[str] = []

        class _FailingClient(_FakeHttpClient):
            def get(self, url: str) -> httpx.Response:
                calls.append(url)
                raise error

        monkeypatch.setattr(subscription_adapter_module.httpx, "Client", _FailingClient)
        result = HttpMihomoSubscriptionAdapter().fetch_with_profile(request_url)
        diagnostics = json.dumps({"message": result.error_message, "metadata": result.metadata})

        assert result.ok is False
        assert result.error_code == "SUBSCRIPTION_DOWNLOAD_FAILED"
        assert result.error_message == f"Subscription download failed ({expected_kind})."
        assert result.metadata["transport_kind"] == expected_kind
        for key, value in expected_details.items():
            assert result.metadata[key] == value
        assert calls == [request_url]
        assert "private-token" not in diagnostics
        assert "password" not in diagnostics
        assert "user:" not in diagnostics


@pytest.mark.parametrize(
    ("error", "expected_kind", "expected_details"),
    [
        (
            httpx.ConnectError("private host and token", request=httpx.Request("GET", "https://user:pass@example.test/?token=x")),
            "dns_resolution_failed",
            {"transport_errno": socket.EAI_NONAME},
        ),
        (
            httpx.ConnectError("private host and token", request=httpx.Request("GET", "https://user:pass@example.test/?token=x")),
            "dns_resolution_temporary",
            {"transport_errno": socket.EAI_AGAIN},
        ),
        (
            httpx.ConnectError("private host and token", request=httpx.Request("GET", "https://user:pass@example.test/?token=x")),
            "tls_certificate_verification_failed",
            {},
        ),
        (
            httpx.ProxyError("proxy user:secret@proxy.example token=private", request=httpx.Request("GET", "https://example.test/")),
            "proxy_error",
            {},
        ),
    ],
)
def test_subscription_transport_failures_have_safe_specific_classification(
    monkeypatch, error, expected_kind: str, expected_details: dict[str, int]
) -> None:
    if expected_kind.startswith("dns_resolution"):
        cause: BaseException = socket.gaierror(expected_details["transport_errno"], "private-dns-response")
    elif expected_kind == "tls_certificate_verification_failed":
        cause = ssl.SSLCertVerificationError(1, "private certificate detail")
    else:
        cause = error
    if cause is not error:
        error.__cause__ = OSError("private wrapper detail")
        error.__cause__.__cause__ = cause

    class _ClassifiedFailureClient(_FakeHttpClient):
        def get(self, url: str) -> httpx.Response:
            raise error

    monkeypatch.setattr(subscription_adapter_module.httpx, "Client", _ClassifiedFailureClient)
    result = HttpMihomoSubscriptionAdapter().fetch_with_profile(
        "https://user:pass@example.test/sub?token=private"
    )
    diagnostics = json.dumps({"message": result.error_message, "metadata": result.metadata})

    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_DOWNLOAD_FAILED"
    assert result.metadata["transport_kind"] == expected_kind
    assert result.error_message == f"Subscription download failed ({expected_kind})."
    for key, value in expected_details.items():
        assert result.metadata[key] == value
    for secret in ("private", "pass", "user:", "proxy.example", "private-dns-response"):
        assert secret not in diagnostics


def test_subscription_transport_error_cause_cycle_is_bounded_and_generic() -> None:
    error = httpx.ConnectError("private token", request=httpx.Request("GET", "https://example.test/"))
    wrapper = OSError("private wrapper")
    error.__cause__ = wrapper
    wrapper.__cause__ = wrapper

    kind, details = subscription_adapter_module._safe_http_error_details(error)

    assert (kind, details) == ("transport_error", {})


def test_subscription_parse_base64_uri_subscription() -> None:
    uri = "vless://uuid-a@one.example:443?type=tcp&security=reality#alpha"
    import base64

    result = parse_subscription_payload(base64.b64encode(f"{uri}\n".encode()).decode())

    assert result.ok is True
    assert result.metadata["detected_format"] == "base64_subscription"
    assert result.servers[0].server_id.startswith("sub:")
    assert result.servers[0].server_name == "alpha"
    assert result.servers[0].host == "one.example"


def test_subscription_parse_plain_uri_subscription() -> None:
    result = parse_subscription_payload(
        "vless://uuid-a@one.example:443?type=tcp&security=reality#alpha\n"
    )

    assert result.ok is True
    assert result.metadata["detected_format"] == "plain_uri_lines"
    assert result.servers[0].protocol == "vless"


def test_subscription_parse_vless_reality_xhttp_regression() -> None:
    uri = (
        "vless://uuid-a@parser-fixture.fwrouter.test:443?"
        "encryption=none&type=xhttp&path=%2Fb9ecd35b28fe&mode=stream-one"
        "&security=reality&sni=parser-fixture.fwrouter.test&fp=random&pbk=public-key&sid=a1b2c3d4"
        "#🇩🇪Auto%20Server🔋%20-%20NEW"
    )

    result = parse_subscription_payload(uri)
    server = result.servers[0]

    assert result.ok is True
    assert server.server_name == "🇩🇪Auto Server🔋 - NEW"
    assert server.protocol == "vless"
    assert server.host == "parser-fixture.fwrouter.test"
    assert server.port == 443
    assert server.transport == "xhttp"
    assert server.raw["security"] == "reality"
    assert server.raw["encryption"] == "none"
    assert server.raw["xhttp-opts"]["mode"] == "stream-one"
    capabilities = result.metadata["protocol_integrations"][0]
    assert capabilities["mihomo_native_validation_required"] is True
    assert capabilities["native_xray_egress_projection"] == "per_entry"
    assert capabilities["health_latency"] == "canonical_after_apply_via_active_runtime_adapter"


def test_subscription_reality_scientific_looking_short_id_is_preserved_for_native_yaml_quote() -> None:
    uri = "vless://uuid-a@one.example:443?security=reality&pbk=public-key&sid=123e4567#reality"
    result = parse_subscription_payload(uri)

    assert result.ok is True
    assert result.servers[0].raw["reality-opts"]["short-id"] == "123e4567"


def test_subscription_reality_invalid_short_id_fails_mixed_plain_uri_provider() -> None:
    result = parse_subscription_payload(
        "vless://uuid-good@one.example:443?type=tcp#good\n"
        "vless://uuid-bad@two.example:443?security=reality&pbk=public-key&sid=not-hex#bad\n"
    )

    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert result.metadata["parsed_count"] == 1
    assert result.metadata["protocol_validation_failure_count"] == 1
    failure = next(
        item for item in result.metadata["entry_diagnostics"]
        if item.get("category") == "protocol_validation_failure"
    )
    assert failure["field"] == "reality-opts.short-id"
    assert "not-hex" not in json.dumps(result.metadata)


def test_subscription_malformed_reality_uri_fails_without_exposing_credentials() -> None:
    secret = "private-user-token"
    result = parse_subscription_payload(
        f"vless://{secret}@one.example:not-a-port?security=reality&sid=xyz#bad"
    )

    diagnostic_text = json.dumps(result.metadata)
    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert result.metadata["protocol_validation_failure_count"] == 1
    assert result.metadata["entry_diagnostics"][0]["field"] == "uri"
    assert secret not in diagnostic_text


def test_subscription_json_validation_failure_is_not_hidden_by_valid_endpoint() -> None:
    secret_uuid = "private-user-token"
    secret_key = "private-public-key-value"
    result = parse_subscription_payload(json.dumps({
        "remarks": "profile",
        "outbounds": [
            {
                "tag": "valid",
                "protocol": "vless",
                "settings": {"vnext": [{"address": "one.example", "port": 443, "users": [{"id": "valid-uuid"}]}]},
                "streamSettings": {"network": "tcp", "security": "tls"},
            },
            {
                "tag": "invalid-reality",
                "protocol": "vless",
                "settings": {"vnext": [{"address": "two.example", "port": 443, "users": [{"id": secret_uuid}]}]},
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {"publicKey": secret_key, "shortId": "not-hex"},
                },
            },
        ],
    }))

    diagnostic_text = json.dumps(result.metadata)
    assert result.ok is False
    assert result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert result.metadata["parsed_count"] == 1
    assert result.metadata["protocol_validation_failure_count"] == 1
    failure = next(
        item for item in result.metadata["entry_diagnostics"]
        if item.get("category") == "protocol_validation_failure"
    )
    assert failure["field"] == "reality-opts.short-id"
    assert secret_uuid not in diagnostic_text
    assert secret_key not in diagnostic_text


def test_subscription_payload_uses_local_protocol_hooks_for_uri_and_xray_json(monkeypatch) -> None:
    def parse_uri(uri: str) -> ProtocolHookResult:
        if not uri.startswith("custom-test://"):
            return ProtocolHookResult(handled=False)
        return ProtocolHookResult(
            handled=True,
            proxy={"type": "custom-test", "name": "URI endpoint", "server": "uri.example", "port": 443},
        )

    def parse_xray(outbound: dict) -> ProtocolHookResult:
        if outbound.get("protocol") != "custom-test":
            return ProtocolHookResult(handled=False)
        return ProtocolHookResult(
            handled=True,
            proxy={"type": "custom-test", "name": "JSON endpoint", "server": "json.example", "port": 8443},
        )

    integration = ProtocolIntegration(
        capabilities=ProtocolIntegrationCapabilities(
            protocol="custom-test",
            security="custom",
            source_import_formats=("plain_uri_lines", "json_profile"),
            mihomo_projection="supported",
            mihomo_native_validation_required=True,
            native_xray_egress_projection="not_implemented",
            public_profile_export_formats=(),
            public_profile_export_scope="not_applicable",
            health_latency="delegated_to_active_runtime_adapter",
            transport_support="per-entry native validation required",
        ),
        matcher=lambda proxy: proxy.get("type") == "custom-test",
        normalizer=lambda proxy: dict(proxy),
        validator=lambda _proxy: (),
        parse_uri=parse_uri,
        parse_xray_outbound=parse_xray,
        project_mihomo=lambda proxy: ProtocolHookResult(
            handled=True, proxy={**proxy, "projection_marker": "mihomo"}
        ),
    )
    monkeypatch.setattr(protocol_integration_module, "PROTOCOL_INTEGRATIONS", (integration,))

    uri_result = parse_subscription_payload("custom-test://endpoint")
    json_result = parse_subscription_payload(json.dumps({
        "remarks": "custom profile",
        "outbounds": [{"tag": "custom", "protocol": "custom-test"}],
    }))

    assert uri_result.ok is True
    assert uri_result.servers[0].raw["projection_marker"] == "mihomo"
    assert json_result.ok is True
    endpoint = json_result.servers[0].raw["_fwrouter_topology"]["endpoints"][0]
    assert endpoint["protocol"] == "custom-test"
    assert endpoint["runtime"]["projection_marker"] == "mihomo"


def test_subscription_reality_invalid_short_id_fails_yaml_and_json_imports() -> None:
    yaml_result = parse_subscription_payload(
        "proxies:\n"
        "  - name: good\n"
        "    type: vless\n"
        "    server: one.example\n"
        "    port: 443\n"
        "    uuid: uuid-good\n"
        "  - name: bad\n"
        "    type: vless\n"
        "    server: two.example\n"
        "    port: 443\n"
        "    uuid: uuid-bad\n"
        "    security: reality\n"
        "    reality-opts:\n"
        "      short-id: 'null'\n"
    )
    json_result = parse_subscription_payload(
        json.dumps([{
            "remarks": "profile",
            "outbounds": [{
                "tag": "proxy",
                "protocol": "vless",
                "settings": {"vnext": [{"address": "one.example", "port": 443, "users": [{"id": "uuid"}]}]},
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {"publicKey": "public-key", "shortId": "not-hex"},
                },
            }],
        }])
    )

    assert yaml_result.ok is False
    assert yaml_result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"
    assert json_result.ok is False
    assert json_result.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"


def test_subscription_reality_null_optional_short_id_is_omitted_but_literal_null_is_rejected() -> None:
    null_value = parse_subscription_payload(
        "proxies:\n  - name: reality\n    type: vless\n    server: one.example\n"
        "    port: 443\n    uuid: uuid\n    security: reality\n"
        "    reality-opts:\n      short-id: null\n"
    )
    literal_value = parse_subscription_payload(
        "proxies:\n  - name: reality\n    type: vless\n    server: one.example\n"
        "    port: 443\n    uuid: uuid\n    security: reality\n"
        "    reality-opts:\n      short-id: 'null'\n"
    )

    assert null_value.ok is True
    assert "short-id" not in null_value.servers[0].raw["reality-opts"]
    assert literal_value.ok is False
    assert literal_value.error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"


def test_subscription_same_display_name_different_links_are_two_servers() -> None:
    result = parse_subscription_payload(
        "vless://uuid-a@one.example:443?type=tcp#same\n"
        "vless://uuid-b@two.example:443?type=tcp#same\n"
    )

    assert result.ok is True
    assert len(result.servers) == 2
    assert len({server.server_id for server in result.servers}) == 2
    assert {server.server_name for server in result.servers} == {"same"}


def test_subscription_same_endpoint_different_link_identity_are_two_servers() -> None:
    result = parse_subscription_payload(
        "vless://uuid-a@one.example:443?type=tcp&security=reality#one\n"
        "vless://uuid-a@one.example:443?security=reality&type=tcp#one\n"
    )

    assert result.ok is True
    assert len(result.servers) == 2
    assert len({server.server_id for server in result.servers}) == 2


def test_subscription_exact_same_link_twice_is_one_server() -> None:
    uri = "vless://uuid-a@one.example:443?type=tcp#same"
    result = parse_subscription_payload(f"{uri}\n{uri}\n")

    assert result.ok is True
    assert len(result.servers) == 1
    assert result.metadata["exact_duplicate_count"] == 1


def test_subscription_yaml_uses_stable_identity_not_name() -> None:
    result = parse_subscription_payload(
        "proxies:\n"
        "  - name: same\n"
        "    type: vless\n"
        "    server: one.example\n"
        "    port: 443\n"
        "    uuid: uuid-a\n"
        "  - name: same\n"
        "    type: vless\n"
        "    server: two.example\n"
        "    port: 443\n"
        "    uuid: uuid-b\n"
    )

    assert result.ok is True
    assert len(result.servers) == 2
    assert all(server.server_id.startswith("sub:") for server in result.servers)


def test_subscription_json_profile_parses_vless_outbounds() -> None:
    result = parse_subscription_payload(
        json.dumps(
            [
                {
                    "remarks": "profile",
                    "outbounds": [
                        {
                            "tag": "proxy",
                            "protocol": "vless",
                            "settings": {
                                "vnext": [
                                    {
                                        "address": "one.example",
                                        "port": 443,
                                        "users": [{"id": "uuid-a", "flow": "xtls-rprx-vision"}],
                                    }
                                ]
                            },
                            "streamSettings": {
                                "network": "tcp",
                                "security": "reality",
                                "realitySettings": {
                                    "serverName": "one.example",
                                    "publicKey": "public-key",
                                    "shortId": "a1b2c3d4",
                                    "fingerprint": "chrome",
                                },
                            },
                        },
                        {"tag": "direct", "protocol": "freedom"},
                    ],
                }
            ]
        )
    )

    assert result.ok is True
    assert result.metadata["detected_format"] == "json_profile"
    assert len(result.servers) == 1
    assert result.servers[0].server_name == "profile"
    assert result.servers[0].host == "one.example"
    assert result.metadata["internal_endpoint_count"] == 1
    assert result.metadata["service_outbound_count"] == 1
    assert result.servers[0].raw["_fwrouter_topology"]["endpoints"][0]["host"] == "one.example"


def test_subscription_json_profile_internal_outbounds_are_not_user_servers() -> None:
    outbounds = []
    for index in range(1, 106):
        outbounds.append(
            {
                "tag": f"proxy-{index}",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": f"node-{index}.example",
                            "port": 443,
                            "users": [{"id": f"uuid-{index}"}],
                        }
                    ]
                },
                "streamSettings": {"network": "tcp", "security": "reality"},
            }
        )
    outbounds.extend([
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ])

    result = parse_subscription_payload(
        json.dumps(
            [
                {
                    "remarks": "logical auto profile",
                    "routing": {
                        "balancers": [
                            {"tag": "balancer", "selector": ["proxy-1", "proxy-2"]}
                        ],
                        "rules": [{"type": "field", "balancerTag": "balancer"}],
                    },
                    "outbounds": outbounds,
                }
            ]
        )
    )

    assert result.ok is True
    assert len(result.servers) == 1
    assert result.servers[0].server_name == "logical auto profile"
    assert result.metadata["internal_endpoint_count"] == 105
    assert result.metadata["service_outbound_count"] == 2
    topology = result.servers[0].raw["_fwrouter_topology"]
    assert len(topology["endpoints"]) == 105
    assert topology["balancers"][0]["tag"] == "balancer"


def test_subscription_json_two_logical_profiles_can_share_endpoint_without_physical_duplicates() -> None:
    outbound = {
        "tag": "proxy",
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": "shared.example",
                    "port": 443,
                    "users": [{"id": "uuid-shared"}],
                }
            ]
        },
        "streamSettings": {"network": "tcp", "security": "reality"},
    }

    result = parse_subscription_payload(
        json.dumps(
            [
                {"remarks": "profile a", "outbounds": [outbound, {"tag": "direct", "protocol": "freedom"}]},
                {"remarks": "profile b", "outbounds": [outbound, {"tag": "block", "protocol": "blackhole"}]},
            ]
        )
    )

    assert result.ok is True
    assert [server.server_name for server in result.servers] == ["profile a", "profile b"]
    assert result.metadata["internal_endpoint_count"] == 2
    assert all(len(server.raw["_fwrouter_topology"]["endpoints"]) == 1 for server in result.servers)


def test_subscription_membership_same_server_in_two_sources_survives_one_removal(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    uri = "vless://uuid-a@one.example:443?type=tcp#alpha"
    result = parse_subscription_payload(uri)
    empty = SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=[],
        metadata={"servers_count": 0},
    )
    adapter = _FakeSubscriptionAdapterByUrl(
        {
            "https://one.example/sub": result,
            "https://two.example/sub": result,
        }
    )
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    first = refresh_subscription_inventory_batch(["https://one.example/sub", "https://two.example/sub"])
    adapter.results["https://two.example/sub"] = empty
    second = refresh_subscription_inventory_batch(["https://one.example/sub", "https://two.example/sub"])

    server_id = result.servers[0].server_id
    with subscription_service.db_session() as connection:
        server = connection.execute(
            "SELECT inventory_state FROM servers WHERE server_id = ?",
            (server_id,),
        ).fetchone()
        memberships = connection.execute(
            """
            SELECT source_url, is_active
            FROM subscription_server_memberships
            WHERE server_id = ?
            ORDER BY source_url
            """,
            (server_id,),
        ).fetchall()

    assert first["ok"] is True
    assert second["ok"] is True
    assert server["inventory_state"] == "active"
    assert [(row["source_url"], row["is_active"]) for row in memberships] == [
        ("https://one.example/sub", 1),
        ("https://two.example/sub", 0),
    ]


def test_subscription_source_removal_preserves_server_level_vpn_auto_preferences(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    uri = "vless://uuid-a@one.example:443?type=tcp#alpha"
    result = parse_subscription_payload(uri)
    empty = SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=[],
        metadata={"servers_count": 0},
    )
    adapter = _FakeSubscriptionAdapterByUrl(
        {
            "https://one.example/sub": result,
            "https://two.example/sub": result,
        }
    )
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh_subscription_inventory_batch(["https://one.example/sub", "https://two.example/sub"])
    server_id = result.servers[0].server_id
    with subscription_service.db_session() as connection:
        connection.execute(
            """
            UPDATE server_preferences
            SET vpn_auto = 1,
                vpn_auto_priority = 4,
                vpn_auto_priority_origin = 'manual',
                updated_at = CURRENT_TIMESTAMP
            WHERE server_id = ?
            """,
            (server_id,),
        )

    adapter.results["https://two.example/sub"] = empty
    refreshed = refresh_subscription_inventory_batch(["https://one.example/sub", "https://two.example/sub"])

    with subscription_service.db_session() as connection:
        row = connection.execute(
            """
            SELECT s.inventory_state, p.vpn_auto, p.vpn_auto_priority, p.vpn_auto_priority_origin
            FROM servers AS s
            JOIN server_preferences AS p ON p.server_id = s.server_id
            WHERE s.server_id = ?
            """,
            (server_id,),
        ).fetchone()

    assert refreshed["ok"] is True
    assert row["inventory_state"] == "active"
    assert row["vpn_auto"] == 1
    assert row["vpn_auto_priority"] == 4
    assert row["vpn_auto_priority_origin"] == "manual"


def test_subscription_identity_churn_carries_forward_server_preferences(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    old_result = parse_subscription_payload("vless://uuid-a@one.example:443?type=tcp#alpha")
    new_result = parse_subscription_payload("vless://uuid-b@one.example:443?type=tcp#alpha")
    adapter = _FakeSubscriptionAdapterByUrl({"https://one.example/sub": old_result})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh_subscription_inventory_batch(["https://one.example/sub"])
    old_id = old_result.servers[0].server_id
    with subscription_service.db_session() as connection:
        connection.execute(
            """
            UPDATE server_preferences
            SET vpn_auto = 1,
                vpn_auto_priority = 4,
                vpn_auto_priority_origin = 'manual',
                updated_at = CURRENT_TIMESTAMP
            WHERE server_id = ?
            """,
            (old_id,),
        )

    adapter.results["https://one.example/sub"] = new_result
    refreshed = refresh_subscription_inventory_batch(["https://one.example/sub"])
    new_id = new_result.servers[0].server_id

    with subscription_service.db_session() as connection:
        rows = connection.execute(
            """
            SELECT s.server_id, s.inventory_state, p.vpn_auto, p.vpn_auto_priority, p.vpn_auto_priority_origin
            FROM servers AS s
            JOIN server_preferences AS p ON p.server_id = s.server_id
            WHERE s.server_id IN (?, ?)
            ORDER BY s.server_id
            """,
            (old_id, new_id),
        ).fetchall()

    by_id = {row["server_id"]: row for row in rows}
    assert refreshed["ok"] is True
    assert refreshed["inventory"]["preference_transfer_count"] == 1
    assert by_id[old_id]["inventory_state"] == "missing"
    assert by_id[new_id]["inventory_state"] == "active"
    assert by_id[new_id]["vpn_auto"] == 1
    assert by_id[new_id]["vpn_auto_priority"] == 4
    assert by_id[new_id]["vpn_auto_priority_origin"] == "manual"


def test_subscription_remove_final_membership_marks_server_missing(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    uri = "vless://uuid-a@one.example:443?type=tcp#alpha"
    result = parse_subscription_payload(uri)
    empty = SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=[],
        metadata={"servers_count": 0},
    )
    adapter = _FakeSubscriptionAdapterByUrl({"https://one.example/sub": result})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh_subscription_inventory_batch(["https://one.example/sub"])
    adapter.results["https://one.example/sub"] = empty
    refresh_subscription_inventory_batch(["https://one.example/sub"])

    with subscription_service.db_session() as connection:
        row = connection.execute(
            "SELECT inventory_state FROM servers WHERE server_id = ?",
            (result.servers[0].server_id,),
        ).fetchone()

    assert row["inventory_state"] == "missing"


def test_subscription_refresh_clears_missing_active_auto_server(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    uri = "vless://uuid-a@one.example:443?type=tcp#alpha"
    result = parse_subscription_payload(uri)
    empty = SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=[],
        metadata={"servers_count": 0},
    )
    adapter = _FakeSubscriptionAdapterByUrl({"https://one.example/sub": result})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh_subscription_inventory_batch(["https://one.example/sub"])
    active_id = result.servers[0].server_id
    ensure_routing_global_state()
    with subscription_service.db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET server_mode = 'auto',
                active_auto_server_id = ?
            WHERE id = 1
            """,
            (active_id,),
        )

    adapter.results["https://one.example/sub"] = empty
    removed = refresh_subscription_inventory_batch(["https://one.example/sub"])

    with subscription_service.db_session() as connection:
        routing = connection.execute(
            "SELECT active_auto_server_id FROM routing_global_state WHERE id = 1"
        ).fetchone()

    assert removed["inventory"]["stale_active_auto_cleared_count"] == 0
    assert routing["active_auto_server_id"] == active_id


def test_subscription_duplicate_display_names_persist_in_db(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    result = parse_subscription_payload(
        "vless://uuid-a@one.example:443?type=tcp#same\n"
        "vless://uuid-b@two.example:443?type=tcp#same\n"
    )
    monkeypatch.setattr(
        subscription_adapter_module,
        "DEFAULT_SUBSCRIPTION_ADAPTER",
        _FakeSubscriptionAdapter(result),
    )

    refresh_subscription_inventory("https://one.example/sub")

    with subscription_service.db_session() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM servers WHERE server_name = 'same'"
        ).fetchone()[0]

    assert count == 2


def test_subscription_mihomo_runtime_names_are_unique() -> None:
    result = parse_subscription_payload(
        "vless://uuid-a@one.example:443?type=tcp#same\n"
        "vless://uuid-b@two.example:443?type=tcp#same\n"
    )

    runtime_names = [server.raw["name"] for server in result.servers]
    assert len(runtime_names) == len(set(runtime_names))
    assert all(name.startswith("same [") for name in runtime_names)


def test_validate_subscription_url_rejects_empty(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    validation = validate_subscription_url("")
    assert validation["valid"] is False
    assert validation["error"]["code"] == "SUBSCRIPTION_URL_EMPTY"


def test_validate_subscription_url_rejects_invalid_scheme(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    validation = validate_subscription_url("ftp://example.test/sub")
    assert validation["valid"] is False
    assert validation["error"]["code"] == "SUBSCRIPTION_URL_INVALID_SCHEME"


def test_validate_subscription_url_accepts_https(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    validation = validate_subscription_url("https://example.test/sub")
    assert validation["valid"] is True
    assert validation["normalized_url"] == "https://example.test/sub"


def test_validate_subscription_url_rejects_placeholder_host(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    validation = validate_subscription_url("https://subscription.example/profile")
    assert validation["valid"] is False
    assert validation["error"]["code"] == "SUBSCRIPTION_URL_PLACEHOLDER_HOST"


def test_save_subscription_url_sets_idle_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = save_subscription_url("https://example.test/sub", metadata={"name": "test"})
    state = get_subscription_state()

    assert result["saved"] is True
    assert state["status"] == "idle"
    assert state["url"] == "https://example.test/sub"
    assert state["metadata"]["name"] == "test"
    sources = state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in sources] == ["https://example.test/sub"]
    assert sources[0]["enabled"] is True
    assert sources[0]["status"] == "idle"
    assert sources[0]["servers_count"] == 0


def test_save_subscription_url_preserves_existing_backend_registry(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    first = save_subscription_url("https://one.example/sub")
    second = save_subscription_url("https://two.example/sub")
    repeat = save_subscription_url("https://one.example/sub")
    state = get_subscription_state()

    assert first["saved"] is True
    assert second["saved"] is True
    assert repeat["saved"] is True
    sources = state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in sources] == [
        "https://one.example/sub",
        "https://two.example/sub",
    ]
    assert len(sources) == 2


def test_save_subscription_url_invalid_keeps_not_configured(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = save_subscription_url("bad-url")
    state = get_subscription_state()

    assert result["saved"] is False
    assert state["status"] == "not_configured"


def test_subscription_account_delete_cascades_clients(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with subscription_service.db_session() as connection:
        connection.execute(
            """
            INSERT INTO subscription_accounts (account_id, slug, display_name, enabled)
            VALUES (100, 'cascade', 'Cascade', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name)
            VALUES (101, 100, 'cascade-token', 'auto', 1, 'Cascade token')
            """
        )
        connection.execute("DELETE FROM subscription_accounts WHERE account_id = 100")

    with subscription_service.db_session() as connection:
        row = connection.execute(
            "SELECT client_id FROM subscription_clients WHERE client_id = 101"
        ).fetchone()
        fk_errors = connection.execute("PRAGMA foreign_key_check").fetchall()

    assert row is None
    assert fk_errors == []


def test_group_mode_rejects_foreign_subject_before_any_intent_write(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.subscription_profiles import _subscription_email

    with db_session() as connection:
        for account_id, slug, token in ((201, "first-slug", "first-token"), (202, "second-slug", "second-token")):
            connection.execute(
                "INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (?, ?, ?, 1)",
                (account_id, slug, slug),
            )
            connection.execute(
                "INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name) VALUES (?, ?, ?, 'auto', 1, ?)",
                (account_id + 1000, account_id, token, slug),
            )
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode, is_active, metadata_json) VALUES ('xray:foreign', 'explicit_external_client', 'vless_client', 'xray', 'xray:foreign', 'Foreign', 'direct', 1, json(?))",
            (json.dumps({"provider": "xray", "detail": {"email": _subscription_email("second-token", "node")}}),),
        )

    result = set_xray_subscription_group_mode_intent(
        account_id=201,
        slug="first-slug",
        subject_ids=["xray:foreign"],
        mode="disabled",
        requested_by="pytest",
    )
    with db_session() as connection:
        account = connection.execute("SELECT enabled FROM subscription_accounts WHERE account_id = 201").fetchone()
        client = connection.execute("SELECT enabled FROM subscription_clients WHERE account_id = 201").fetchone()
        subject = connection.execute("SELECT desired_mode, is_active FROM subjects WHERE subject_id = 'xray:foreign'").fetchone()

    assert result["ok"] is False
    assert account["enabled"] == 1
    assert client["enabled"] == 1
    assert subject["desired_mode"] == "direct"
    assert subject["is_active"] == 1


def test_group_mode_resolves_token_identity_when_slug_differs(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.subscription_profiles import _subscription_email

    token = "private-link-token"
    email = _subscription_email(token, "node-one")
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (301, 'readable-name', 'Readable', 1)")
        connection.execute("INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name) VALUES (1301, 301, ?, 'auto', 1, 'Readable')", (token,))
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode, is_active, metadata_json) VALUES ('xray:profile', 'explicit_external_client', 'vless_client', 'xray', 'xray:profile', 'Profile member', 'direct', 1, json(?))",
            (json.dumps({"provider": "xray", "detail": {"email": email}}),),
        )

    result = set_xray_subscription_group_mode_intent(
        account_id=301,
        slug="readable-name",
        subject_ids=["xray:profile"],
        mode="disabled",
        requested_by="pytest",
    )
    with db_session() as connection:
        account = connection.execute("SELECT enabled FROM subscription_accounts WHERE account_id = 301").fetchone()
        client = connection.execute("SELECT enabled FROM subscription_clients WHERE account_id = 301").fetchone()
        subject = connection.execute("SELECT desired_mode, is_active, runtime_state FROM subjects WHERE subject_id = 'xray:profile'").fetchone()

    assert result["ok"] is True
    assert account["enabled"] == 0
    assert client["enabled"] == 0
    assert subject["desired_mode"] == "direct"
    assert subject["is_active"] == 0
    assert subject["runtime_state"] == "inactive"


def test_group_mode_reconcile_preserves_valid_member_target_override(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.xray_subscription_service import _batch_materialize_xray_subject_bindings

    with db_session() as connection:
        connection.execute("INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('profile-node', 'Profile Node', 'active')")
        connection.execute("INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('manual-target', 'Manual Target', 'active')")
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias, desired_mode, is_active, metadata_json) VALUES ('xray:member', 'explicit_external_client', 'vless_client', 'xray', 'xray:member', 'Member', NULL, 'vpn', 1, json(?))",
            (json.dumps({"provider": "xray", "detail": {"client_id": "member-id", "client_uuid": "member-id", "email": "sub-member@fwrouter.local"}}),),
        )
        connection.execute(
            "INSERT INTO subject_server_overrides (subject_id, selected_server_id, selected_until, apply_state) VALUES ('xray:member', 'manual-target', datetime('now', '+1 day'), 'clean')"
        )

    result = _batch_materialize_xray_subject_bindings(
        [{"server_id": "profile-node", "client_id": "member-id", "client_uuid": "member-id", "client_email": "sub-member@fwrouter.local", "xray_alias": "Member"}],
        requested_by="pytest",
        preserve_existing_overrides=True,
    )
    with db_session() as connection:
        override = connection.execute("SELECT selected_server_id FROM subject_server_overrides WHERE subject_id = 'xray:member'").fetchone()

    assert result["ok"] is True
    assert override["selected_server_id"] == "manual-target"

    with db_session() as connection:
        connection.execute(
            "UPDATE subject_server_overrides SET selected_server_id = NULL, selected_until = datetime('now', '-1 day') WHERE subject_id = 'xray:member'"
        )
        expired_before = connection.execute("SELECT selected_until FROM subject_server_overrides WHERE subject_id = 'xray:member'").fetchone()["selected_until"]
    _batch_materialize_xray_subject_bindings(
        [{"server_id": "profile-node", "client_id": "member-id", "client_uuid": "member-id", "client_email": "sub-member@fwrouter.local", "xray_alias": "Member"}],
        requested_by="pytest",
        preserve_existing_overrides=True,
    )
    with db_session() as connection:
        override = connection.execute("SELECT selected_server_id, selected_until FROM subject_server_overrides WHERE subject_id = 'xray:member'").fetchone()
    assert override["selected_server_id"] is None
    assert override["selected_until"] == expired_before


def test_group_mode_handler_disables_and_explicit_vpn_reenables_exact_profile(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.apply_orchestrator_subject_handlers import _execute_set_subject_admin_mode
    from fwrouter_api.services.subscription_profiles import _subscription_email

    token = "profile-token-not-slug"
    subject_id = "xray:group-member"
    group_id = f"xray-subscription:sub-{hashlib.sha1(token.encode()).hexdigest()[:10]}"
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (401, 'profile-slug', 'Profile', 1)")
        connection.execute("INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name) VALUES (1401, 401, ?, 'auto', 1, 'Profile')", (token,))
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode, applied_mode, is_active, runtime_state, metadata_json) VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'Member', 'direct', 'direct', 1, 'active', json(?))",
            (subject_id, subject_id, json.dumps({"provider": "xray", "detail": {"email": _subscription_email(token, "node")}})),
        )
    reconcile_calls: list[dict[str, object]] = []

    def fake_reconcile(**kwargs):
        reconcile_calls.append(kwargs)
        return {"ok": True, "status": "success", "materialize": {"ok": True}}

    monkeypatch.setattr("fwrouter_api.services.xray_subscription_service.reconcile_xray_subscription_profile_nodes", fake_reconcile)

    disabled = _execute_set_subject_admin_mode(
        {"job_id": "group-disable", "requested_by": "pytest"},
        {"subject_id": group_id, "subject_ids": [subject_id], "mode": "disabled"},
    )
    with db_session() as connection:
        after_disable = connection.execute(
            "SELECT sa.enabled AS account_enabled, sc.enabled AS client_enabled, s.desired_mode, s.applied_mode, s.is_active, s.runtime_state, s.apply_state FROM subscription_accounts sa JOIN subscription_clients sc ON sc.account_id = sa.account_id JOIN subjects s ON s.subject_id = ? WHERE sa.account_id = 401",
            (subject_id,),
        ).fetchone()

    assert disabled["ok"] is True
    assert after_disable["account_enabled"] == 0
    assert after_disable["client_enabled"] == 0
    assert after_disable["desired_mode"] == "direct"
    assert after_disable["applied_mode"] == "direct"
    assert after_disable["is_active"] == 0
    assert after_disable["runtime_state"] == "inactive"
    assert after_disable["apply_state"] == "clean"
    assert reconcile_calls[-1]["token_or_slug"] == token
    assert reconcile_calls[-1]["cleanup_deleted_projections"] is False
    assert reconcile_calls[-1]["preserve_existing_overrides"] is True

    enabled = _execute_set_subject_admin_mode(
        {"job_id": "group-vpn", "requested_by": "pytest"},
        {"subject_id": group_id, "subject_ids": [subject_id], "mode": "vpn"},
    )
    with db_session() as connection:
        after_enable = connection.execute(
            "SELECT sa.enabled AS account_enabled, sc.enabled AS client_enabled, s.desired_mode, s.applied_mode, s.is_active, s.runtime_state, s.apply_state FROM subscription_accounts sa JOIN subscription_clients sc ON sc.account_id = sa.account_id JOIN subjects s ON s.subject_id = ? WHERE sa.account_id = 401",
            (subject_id,),
        ).fetchone()

    assert enabled["ok"] is True
    assert after_enable["account_enabled"] == 1
    assert after_enable["client_enabled"] == 1
    assert after_enable["desired_mode"] == "vpn"
    assert after_enable["applied_mode"] == "vpn"
    assert after_enable["is_active"] == 1
    assert after_enable["runtime_state"] == "active"
    assert after_enable["apply_state"] == "clean"


def test_rejected_explicit_xray_mode_does_not_change_existing_apply_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.apply_orchestrator_subject_handlers import _execute_set_subject_admin_mode

    subject_id = "xray:healthy"
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode, applied_mode, apply_state, is_active, runtime_state, metadata_json) VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'Healthy', 'vpn', 'vpn', 'clean', 1, 'active', json(?))",
            (subject_id, subject_id, json.dumps({"provider": "xray", "detail": {"email": "healthy@example.test"}})),
        )

    result = _execute_set_subject_admin_mode(
        {"job_id": "reject-unsupported", "requested_by": "pytest"},
        {"subject_id": subject_id, "mode": "selective"},
    )
    with db_session() as connection:
        subject = connection.execute(
            "SELECT desired_mode, applied_mode, apply_state, is_active, runtime_state FROM subjects WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()
        audit_count = connection.execute(
            "SELECT COUNT(*) AS count FROM operational_logs WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()["count"]

    assert result["ok"] is False
    assert result["code"] == "SUBJECT_MODE_UNSUPPORTED"
    assert dict(subject) == {
        "desired_mode": "vpn",
        "applied_mode": "vpn",
        "apply_state": "clean",
        "is_active": 1,
        "runtime_state": "active",
    }
    assert audit_count == 0


def test_legacy_orphan_subscription_client_is_ignored_by_profiles(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    raw = sqlite3.connect(get_db_path())
    try:
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.execute(
            """
            INSERT INTO subscription_clients (
                client_id,
                account_id,
                token,
                app_type,
                enabled,
                display_name
            )
            VALUES (5, 5, 'sveta', 'auto', 1, 'Sveta')
            """
        )
        raw.commit()
    finally:
        raw.close()

    resolved = resolve_subscription_client("sveta", None, "auto")
    desired_clients = list_desired_subscription_xray_clients("sveta")

    assert resolved["ok"] is False
    assert resolved["error_code"] == "SUBSCRIPTION_CLIENT_NOT_FOUND"
    assert desired_clients == []


def test_refresh_subscription_inventory_rejects_invalid_saved_url(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = refresh_subscription_inventory("ftp://bad")
    state = get_subscription_state()

    assert result["ok"] is False
    assert result["stage"] == "validate"
    assert state["status"] == "failed"
    assert state["error_code"] == "SUBSCRIPTION_URL_INVALID_SCHEME"


def test_refresh_subscription_inventory_reports_saved_placeholder_url(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with subscription_service.db_session() as connection:
        connection.execute(
            """
            INSERT INTO subscription_state (id, url, status)
            VALUES (1, 'https://subscription.example/profile', 'idle')
            """
        )

    upgrade_subscription_registry()
    result = refresh_subscription_inventory()
    assert result["ok"] is False
    assert result["diagnostics"]["saved_url_invalid"] is True
    assert result["error"]["code"] == "SUBSCRIPTION_URL_PLACEHOLDER_HOST"


def test_refresh_subscription_inventory_records_adapter_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    adapter = _FakeSubscriptionAdapter(_failed_refresh_result())
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    result = refresh_subscription_inventory()
    state = get_subscription_state()

    assert result["ok"] is False
    assert result["stage"] == "download_parse"
    assert adapter.calls == ["https://example.test/sub"]
    assert state["status"] == "failed"
    assert state["error_code"] == "SUBSCRIPTION_DOWNLOAD_FAILED"


def test_refresh_subscription_inventory_syncs_servers(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    adapter = _FakeSubscriptionAdapter(_success_refresh_result("alpha", "beta"))
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    result = refresh_subscription_inventory()
    state = get_subscription_state()

    assert result["ok"] is True
    assert result["inventory"]["active_count"] == 2
    assert state["status"] == "success"
    assert state["last_success_at"] is not None


def test_refresh_subscription_inventory_marks_missing_servers(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_success_refresh_result("alpha", "beta")))
    refresh_subscription_inventory()

    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_success_refresh_result("beta")))
    result = refresh_subscription_inventory()

    assert result["inventory"]["active_count"] == 1
    assert result["inventory"]["missing_count"] == 1


def test_normalize_subscription_urls_trims_ignores_empty_and_dedupes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = normalize_subscription_urls([
        "  https://one.example/sub  ",
        "",
        "https://one.example/sub",
        " https://two.example/sub ",
    ])

    assert result["urls"] == ["https://one.example/sub", "https://two.example/sub"]
    assert result["empty_count"] == 1
    assert result["duplicate_count"] == 1


def test_refresh_subscription_inventory_batch_syncs_union_once(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha", "beta"),
        "https://two.example/sub": _success_refresh_result("beta", "gamma"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    result = refresh_subscription_inventory_batch([
        " https://one.example/sub ",
        "https://two.example/sub",
        "https://one.example/sub",
    ])

    assert result["ok"] is True
    assert sorted(adapter.calls) == ["https://one.example/sub", "https://two.example/sub"]
    assert [item["url"] for item in result["batch"]["items"]] == [
        "https://one.example/sub", "https://two.example/sub",
    ]
    assert result["batch"]["added_subscriptions"] == 2
    assert result["batch"]["imported_servers"] == 3
    assert result["batch"]["duplicate_urls"] == 1
    assert result["batch"]["already_existing"] == 2
    assert result["inventory"]["seen_count"] == 3
    with subscription_service.db_session() as connection:
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    assert states == {"alpha": "active", "beta": "active", "gamma": "active"}


def test_ordinary_refresh_snapshot_change_during_fetch_rejects_inventory_commit(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    result = _success_refresh_result("stale-fetch-server")
    class RacingAdapter:
        def refresh(self, _url):
            # Simulate a Core intent/eligibility commit while the source GET is in flight.
            with subscription_service.db_session() as connection:
                advance_selection_revision(connection)
            return result
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", RacingAdapter())

    with pytest.raises(RuntimeError, match="VPN_AUTO_SELECTION_SNAPSHOT_STALE"):
        refresh_subscription_inventory_batch(["https://one.example/sub"])

    with subscription_service.db_session() as connection:
        assert connection.execute("SELECT 1 FROM servers WHERE server_id='stale-fetch-server'").fetchone() is None
        assert connection.execute("SELECT 1 FROM subscription_state WHERE id=1").fetchone() is None


def test_refresh_holds_snapshot_guard_from_inventory_commit_through_metadata_publication(monkeypatch, tmp_path: Path) -> None:
    from threading import Event, Thread

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        subscription_adapter_module,
        "DEFAULT_SUBSCRIPTION_ADAPTER",
        _FakeSubscriptionAdapter(_success_refresh_result("snapshot-server")),
    )

    inventory_committed = Event()
    allow_refresh_to_publish = Event()
    mutation_started = Event()
    mutation_acquired_guard = Event()
    errors: list[BaseException] = []
    original_upsert = subscription_service._upsert_subscription_servers

    def pause_after_inventory(*args, **kwargs):
        result = original_upsert(*args, **kwargs)
        inventory_committed.set()
        if not allow_refresh_to_publish.wait(timeout=3):
            raise AssertionError("test did not release inventory barrier")
        return result

    monkeypatch.setattr(subscription_service, "_upsert_subscription_servers", pause_after_inventory)

    def refresh() -> None:
        try:
            refresh_subscription_inventory_batch(["https://one.example/sub"])
        except BaseException as exc:  # propagate worker failure to the test thread
            errors.append(exc)

    def newer_source_edit() -> None:
        try:
            mutation_started.set()
            with xray_writer_guard():
                mutation_acquired_guard.set()
                with subscription_service.db_session() as connection:
                    advance_selection_revision(connection)
                    connection.execute(
                        "UPDATE subscription_state SET metadata_json = ? WHERE id = 1",
                        (json.dumps({"winner": "newer-source-edit"}),),
                    )
        except BaseException as exc:
            errors.append(exc)

    refresh_thread = Thread(target=refresh, daemon=True)
    refresh_thread.start()
    assert inventory_committed.wait(timeout=3)
    writer_thread = Thread(target=newer_source_edit, daemon=True)
    writer_thread.start()
    assert mutation_started.wait(timeout=3)
    # OP2 has started but cannot enter between OP1 inventory and metadata commit.
    assert not mutation_acquired_guard.wait(timeout=0.1)
    allow_refresh_to_publish.set()
    refresh_thread.join(timeout=3)
    writer_thread.join(timeout=3)

    assert not refresh_thread.is_alive()
    assert not writer_thread.is_alive()
    assert errors == []
    assert mutation_acquired_guard.is_set()
    state = get_subscription_state()
    assert state["metadata"] == {"winner": "newer-source-edit"}
    with subscription_service.db_session() as connection:
        assert connection.execute("SELECT 1 FROM servers WHERE server_id='snapshot-server'").fetchone()


@pytest.mark.usefixtures("provider_catalog")
def test_provider_get_handoff_is_persisted_with_inventory_without_secret_handoff_payload(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.db import provider_managed as provider_store
    from fwrouter_api.services import provider_managed

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    source_url = "https://provider.example/subscription"
    save_subscription_url(source_url)
    source_ref = subscription_service._source_id(source_url)
    config = {
        "id": 1234,
        "server_id": 901,
        "location_id": 6,
        "protocol": "hysteria2",
        "connection_url": "hysteria2://fixture-password@vpn.example.test:443?sni=example.test#fixture",
    }
    with subscription_service.db_session() as connection:
        provider_store.save_binding(connection, source_ref, "example", 1234, "logical-provider-vpn", "hysteria2", True)

    class FixtureProviderAdapter:
        provider_id = "example"
        supported_protocols = ("hysteria2",)
        def get_configs(self, *_args, **_kwargs):
            return [config]
        def close(self):
            pass

    monkeypatch.setattr(provider_managed, "provider_adapter", lambda *_args, **_kwargs: FixtureProviderAdapter())
    result = refresh_subscription_inventory_batch([source_url])

    assert result["ok"] is True
    assert result["inventory"]["active_count"] >= 1
    with subscription_service.db_session() as connection:
        binding = provider_store.get_binding(connection, source_ref)
        member = connection.execute("SELECT 1 FROM servers WHERE server_id='logical-provider-vpn'").fetchone()
    assert binding["current_member_id"] == "901"
    assert binding["observed_at"] is not None
    assert member is not None
    serialized_refresh_metadata = repr(result["batch"]["items"][0]["refresh"]["metadata"])
    assert "fixture-password" not in serialized_refresh_metadata
    assert "_fwrouter_provider_handoff" not in serialized_refresh_metadata


@pytest.mark.usefixtures("provider_catalog")
def test_provider_get_handoff_rejects_superseded_receipt_before_inventory(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.db import provider_managed as provider_store
    from fwrouter_api.services import provider_managed
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    source_url = "https://provider.example/subscription"
    save_subscription_url(source_url)
    source_ref = subscription_service._source_id(source_url)
    config = {
        "id": 1234,
        "server_id": 901,
        "location_id": 6,
        "protocol": "hysteria2",
        "connection_url": "hysteria2://fixture-password@vpn.example.test:443?sni=example.test#fixture",
    }
    with subscription_service.db_session() as connection:
        provider_store.save_binding(connection, source_ref, "example", 1234, "logical-provider-vpn", "hysteria2", True)

    class RacingProviderAdapter:
        provider_id = "example"
        supported_protocols = ("hysteria2",)
        def get_configs(self, *_args, **_kwargs):
            # OP2 wins after OP1's GET snapshot but before its local inventory A-phase.
            with subscription_service.db_session() as connection:
                provider_store.record_config(
                    connection, source_ref, 1,
                    {"server_id": 902, "location_id": 6, "protocol": "hysteria2"},
                    observed_at=1234567890.0, expected_binding_revision=1,
                )
                advance_selection_revision(connection)
            return [config]
        def close(self):
            pass

    monkeypatch.setattr(provider_managed, "provider_adapter", lambda *_args, **_kwargs: RacingProviderAdapter())
    with pytest.raises(Exception, match="PROVIDER_MATERIAL_HANDOFF_STALE"):
        refresh_subscription_inventory_batch([source_url])

    with subscription_service.db_session() as connection:
        binding = provider_store.get_binding(connection, source_ref)
        assert connection.execute("SELECT 1 FROM servers WHERE server_id='logical-provider-vpn'").fetchone() is None
    assert binding["current_member_id"] == "902"


def test_refresh_subscription_inventory_batch_persists_authoritative_sources(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    result = refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    assert result["ok"] is True
    state = get_subscription_state()
    sources = state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in sources] == [
        "https://one.example/sub",
        "https://two.example/sub",
    ]
    assert [source["servers_count"] for source in sources] == [1, 1]


def test_registry_upgrade_retires_placeholder_before_authoritative_refresh(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    result = parse_subscription_payload("vless://uuid-a@one.example:443?type=tcp#alpha")
    server_id = result.servers[0].server_id
    with subscription_service.db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (server_id, server_name, provider_name, inventory_state)
            VALUES (?, 'alpha', 'subscription', 'active')
            """,
            (server_id,),
        )
        connection.execute(
            """
            INSERT INTO subscription_server_memberships (
                source_id, server_id, source_url, entry_identity_hash, parser_format,
                display_name, is_active
            )
            VALUES ('legacy:unknown', ?, 'legacy:unknown', 'legacy', 'legacy', 'alpha', 1)
            """,
            (server_id,),
        )
    monkeypatch.setattr(
        subscription_adapter_module,
        "DEFAULT_SUBSCRIPTION_ADAPTER",
        _FakeSubscriptionAdapterByUrl({"https://one.example/sub": result}),
    )

    with monkeypatch.context() as blocked:
        blocked.setattr(subscription_service, "_subscription_inventory_checkpoint_write_gate", lambda: {"ok": False})
        assert upgrade_subscription_registry()["membership_upgrade_deferred"] is True
    assert upgrade_subscription_registry()["retired_placeholders"] == 1
    assert upgrade_subscription_registry()["changed"] is False
    assert subscription_service.get_subscription_native_generation_state()["status"] == "pending"
    refreshed = refresh_subscription_inventory_batch(["https://one.example/sub"])
    assert refreshed["ok"] is True

    with subscription_service.db_session() as connection:
        memberships = connection.execute(
            """
            SELECT source_url, is_active
            FROM subscription_server_memberships
            WHERE server_id = ?
            ORDER BY source_url
            """,
            (server_id,),
        ).fetchall()

    assert [(row["source_url"], row["is_active"]) for row in memberships] == [
        ("https://one.example/sub", 1),
    ]


def test_subscription_batch_preserves_existing_sources_and_dedupes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh_subscription_inventory_batch(["https://one.example/sub"])
    adapter.calls.clear()
    result = refresh_subscription_inventory_batch([
        "https://two.example/sub",
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    assert result["ok"] is True
    assert sorted(adapter.calls) == ["https://one.example/sub", "https://two.example/sub"]
    assert [item["url"] for item in result["batch"]["items"]] == [
        "https://one.example/sub", "https://two.example/sub",
    ]
    assert result["batch"]["duplicate_urls"] == 1
    state = get_subscription_state()
    sources = state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in sources] == [
        "https://one.example/sub",
        "https://two.example/sub",
    ]
    assert len(sources) == 2


def test_refresh_subscription_inventory_uses_all_persistent_sources(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    adapter.calls.clear()
    result = refresh_subscription_inventory()

    assert result["ok"] is True
    assert sorted(adapter.calls) == ["https://one.example/sub", "https://two.example/sub"]
    assert [item["url"] for item in result["batch"]["items"]] == [
        "https://one.example/sub", "https://two.example/sub",
    ]
    with subscription_service.db_session() as connection:
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    assert states == {"alpha": "active", "beta": "active"}


def test_subscription_registry_upgrade_is_explicit_and_idempotent(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    url = "https://one.example/sub"
    metadata = {"batch": {"submitted_count": 1}}
    with subscription_service.db_session() as connection:
        connection.execute(
            """INSERT INTO subscription_state (id, url, status, last_success_at, metadata_json)
               VALUES (1, ?, 'success', '2026-01-02 03:04:05', ?)""",
            (url, json.dumps(metadata)),
        )
    adapter = _FakeSubscriptionAdapterByUrl({url: _success_refresh_result("alpha")})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    state = get_subscription_state()
    assert subscription_service._saved_subscription_urls(state) == []
    assert subscription_service._subscription_url_for_source_ref(subscription_service._source_id(url), state) is None
    assert get_subscription_state()["metadata"] == metadata
    assert upgrade_subscription_registry() == {"changed": True, "sources_count": 1}
    migrated = get_subscription_state()
    assert migrated["metadata"]["batch"] == metadata["batch"]
    source = migrated["metadata"]["subscriptions"]["items"][0]
    assert source["url"] == url
    assert source["status"] == "success"
    assert source["last_success_at"] == "2026-01-02 03:04:05"
    assert upgrade_subscription_registry() == {"changed": False, "sources_count": 1}
    assert get_subscription_state() == migrated
    assert adapter.calls == []

    assert refresh_subscription_inventory()["ok"] is True
    assert adapter.calls == [url]
    assert get_subscription_state()["metadata"]["subscriptions"]["items"][0]["servers_count"] == 1


@pytest.mark.parametrize("disabled", [False, True])
def test_subscription_registry_never_revives_stale_primary(monkeypatch, tmp_path: Path, disabled: bool) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    url = "https://one.example/sub"
    items = [{"url": url, "enabled": False}] if disabled else []
    metadata = {"subscriptions": {"version": 1, "items": items}}
    with subscription_service.db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_state (id, url, status, metadata_json) VALUES (1, ?, 'idle', ?)",
            (url, json.dumps(metadata)),
        )
    adapter = _FakeSubscriptionAdapterByUrl({url: _success_refresh_result("alpha")})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    assert refresh_subscription_inventory()["ok"] is False
    assert subscription_service._subscription_url_for_source_ref(subscription_service._source_id(url)) is None
    assert upgrade_subscription_registry() == {"changed": True, "sources_count": len(items)}
    assert upgrade_subscription_registry()["changed"] is False
    assert get_subscription_state()["url"] is None
    assert subscription_service.refresh_all_subscriptions()["ok"] is False
    assert get_subscription_state()["metadata"] == metadata
    assert adapter.calls == []
    if disabled:
        save_subscription_url("https://two.example/sub")
        assert items[0] in get_subscription_state()["metadata"]["subscriptions"]["items"]


def test_refresh_subscription_inventory_preserves_other_source_servers(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    with subscription_service.db_session() as connection:
        connection.execute("UPDATE servers SET last_seen_at = '2026-01-02 03:04:05' WHERE server_id = 'beta'")

    adapter.results = {
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _failed_refresh_result(),
    }
    result = refresh_subscription_inventory()

    assert result["ok"] is True
    with subscription_service.db_session() as connection:
        assert connection.execute(
            "SELECT last_seen_at FROM servers WHERE server_id = 'beta'"
        ).fetchone()[0] == "2026-01-02 03:04:05"
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    assert states == {"alpha": "active", "beta": "active"}
    state = get_subscription_state()
    sources = {source["url"]: source for source in state["metadata"]["subscriptions"]["items"]}
    assert sources["https://two.example/sub"]["used_last_good"] is True


def test_invalid_reality_provider_retains_its_prior_server_membership(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    adapter.results["https://two.example/sub"] = parse_subscription_payload(
        "vless://uuid-good@one.example:443?type=tcp#good\n"
        "vless://uuid-bad@two.example:443?security=reality&pbk=public-key&sid=not-hex#bad\n"
    )
    refresh_subscription_inventory()

    with subscription_service.db_session() as connection:
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    state = get_subscription_state()
    sources = {source["url"]: source for source in state["metadata"]["subscriptions"]["items"]}

    assert states == {"alpha": "active", "beta": "active"}
    assert sources["https://two.example/sub"]["used_last_good"] is True


def test_invalid_reality_json_provider_retains_last_good_membership(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch(["https://one.example/sub", "https://two.example/sub"])

    adapter.results["https://two.example/sub"] = parse_subscription_payload(json.dumps({
        "remarks": "profile",
        "outbounds": [
            {
                "tag": "valid",
                "protocol": "vless",
                "settings": {"vnext": [{"address": "one.example", "port": 443, "users": [{"id": "uuid-good"}]}]},
                "streamSettings": {"network": "tcp", "security": "tls"},
            },
            {
                "tag": "bad-reality",
                "protocol": "vless",
                "settings": {"vnext": [{"address": "two.example", "port": 443, "users": [{"id": "secret-user"}]}]},
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {"publicKey": "secret-key", "shortId": "invalid"},
                },
            },
        ],
    }))
    assert adapter.results["https://two.example/sub"].error_code == "SUBSCRIPTION_PROTOCOL_ENTRY_INVALID"

    result = refresh_subscription_inventory()

    with subscription_service.db_session() as connection:
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    sources = {source["url"]: source for source in get_subscription_state()["metadata"]["subscriptions"]["items"]}
    assert result["ok"] is True
    assert states == {"alpha": "active", "beta": "active"}
    assert sources["https://two.example/sub"]["used_last_good"] is True


def test_refresh_subscription_inventory_all_failures_keep_last_good_inventory(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha"),
        "https://two.example/sub": _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    with subscription_service.db_session() as connection:
        connection.execute("UPDATE servers SET last_seen_at = '2026-01-02 03:04:05' WHERE server_id = 'beta'")

    adapter.results = {
        "https://one.example/sub": _failed_refresh_result(),
        "https://two.example/sub": _failed_refresh_result(),
    }
    result = refresh_subscription_inventory()

    assert result["ok"] is False
    assert result["inventory"] is None
    with subscription_service.db_session() as connection:
        assert connection.execute(
            "SELECT last_seen_at FROM servers WHERE server_id = 'beta'"
        ).fetchone()[0] == "2026-01-02 03:04:05"
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    assert states == {"alpha": "active", "beta": "active"}


def test_refresh_subscription_inventory_shared_server_survives_source_removal(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://one.example/sub": _success_refresh_result("alpha", "shared"),
        "https://two.example/sub": _success_refresh_result("shared", "beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    refresh_subscription_inventory_batch([
        "https://one.example/sub",
        "https://two.example/sub",
    ])

    adapter.results = {
        "https://one.example/sub": _success_refresh_result(),
        "https://two.example/sub": _success_refresh_result("shared", "beta"),
    }
    result = refresh_subscription_inventory()

    assert result["ok"] is True
    with subscription_service.db_session() as connection:
        states = {
            row["server_id"]: row["inventory_state"]
            for row in connection.execute("SELECT server_id, inventory_state FROM servers")
        }
    assert states == {"alpha": "missing", "shared": "active", "beta": "active"}


def test_subscription_batch_endpoint_continues_after_one_url_error(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _FakeSubscriptionAdapterByUrl({
        "https://ok.example/sub": _success_refresh_result("alpha"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    apply_calls: list[dict[str, object]] = []

    def _fake_apply_import(refresh_result):
        apply_calls.append(refresh_result)
        return {
            "ok": bool(refresh_result.get("ok")),
            "stage": "already_current",
            "refresh": refresh_result,
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "applied": False,
            "auto_select": {"ok": True, "triggered": False},
            "error": None,
        }

    monkeypatch.setattr(subscription_route, "apply_subscription_import_result", _fake_apply_import)

    response = _client().post(
        "/api/v2/subscription",
        json={
            "urls": [
                "https://ok.example/sub",
                "ftp://bad",
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["batch"]["added_subscriptions"] == 1
    assert body["data"]["batch"]["errors"] == 1
    assert body["data"]["batch"]["items"][0]["url_saved"] is True
    assert "url" not in body["data"]["batch"]["items"][0]
    assert body["data"]["applied"] is False
    assert body["data"]["container_restarted"] is False
    assert len(apply_calls) == 1


@pytest.mark.parametrize(
    ("failure_code", "failure_message", "reconcile_stage"),
    [
        ("XRAY_VPN_AUTO_RECONCILE_EXCEPTION", "IDENTITY_MIGRATION_REQUIRED", "vpn_auto_reconcile"),
        ("ACCEPTANCE_PRE_NATIVE_STAGE_FAILURE", "Synthetic candidate staging failed", "native_candidate_validation"),
    ],
)
def test_subscription_batch_apply_failure_preserves_diagnostic_dto_paths(
    monkeypatch, tmp_path: Path, failure_code: str, failure_message: str, reconcile_stage: str,
) -> None:
    """Both lifecycle refusals remain visible at their established API DTO paths."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    import_result = {
        "ok": True,
        "state": None,
        "batch": {"items": [], "added_subscriptions": 1, "errors": 0},
    }
    failure = {"code": failure_code, "message": failure_message}
    monkeypatch.setattr(
        subscription_route,
        "refresh_subscription_inventory_batch",
        lambda *_args, **_kwargs: import_result,
    )

    def _failed_apply(result):
        assert result is import_result
        return {
            "ok": False,
            "stage": "xray_generation",
            "refresh": import_result,
            "candidate": None,
            "config_validation": None,
            "promoted": False,
            "container_restarted": False,
            "applied": False,
            "auto_select": None,
            "error": failure,
            "reconcile": {
                "ok": False,
                "stage": reconcile_stage,
                "error_code": failure_code,
                "error_message": failure_message,
            },
        }

    monkeypatch.setattr(subscription_route, "apply_subscription_import_result", _failed_apply)
    response = subscription_route.save_subscription_endpoint(
        subscription_route.SubscriptionUrlRequest(urls=["https://synthetic.acceptance.invalid/profile"])
    )
    body = response.model_dump()

    assert body["ok"] is False
    assert body["error"] == failure
    assert body["data"]["applied"] is False
    assert "error" not in body["data"]
    apply_diagnostics = body["data"]["refresh"]
    assert apply_diagnostics["error"] == failure
    assert apply_diagnostics["reconcile"]["stage"] == reconcile_stage
    assert apply_diagnostics["reconcile"]["error_code"] == failure_code


def test_subscription_batch_native_apply_runs_outside_outer_writer_guard(monkeypatch, tmp_path: Path) -> None:
    """Route orchestration must not keep the Xray writer lock across selector probes."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    import_result = {
        "ok": True,
        "state": None,
        "batch": {"items": [], "added_subscriptions": 0, "errors": 0},
    }
    monkeypatch.setattr(
        subscription_route,
        "refresh_subscription_inventory_batch",
        lambda *args, **kwargs: import_result,
    )
    apply_guard_states: list[bool] = []

    def _fake_apply(result):
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held

        assert result is import_result
        apply_guard_states.append(xray_writer_guard_is_held())
        return {
            "ok": True,
            "refresh": import_result,
            "candidate": None,
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "applied": True,
            "auto_select": None,
            "error": None,
        }

    monkeypatch.setattr(subscription_route, "apply_subscription_import_result", _fake_apply)

    response = _client().post("/api/v2/subscription", json={"urls": ["https://example.test/sub"]})

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert apply_guard_states == [False]


def test_apply_subscription_import_result_reuses_existing_batch_import(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    calls: list[str] = []
    monkeypatch.setattr(
        pipeline_service,
        "write_mihomo_candidate_config",
        lambda **_kwargs: calls.append("candidate") or {"candidate_path": str(tmp_path / "candidate.yaml")},
    )
    monkeypatch.setattr(
        pipeline_service,
        "validate_mihomo_candidate_config",
        lambda: calls.append("validate") or {"ok": True, "returncode": 0, "stdout_tail": "", "stderr_tail": ""},
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: calls.append("reconcile") or {
            "ok": True,
            "reconcile_action": "none",
            "reconcile_reason": "unchanged_config",
            "promoted": {"ok": True, "promoted": False},
            "container": {"ok": True, "action": "none"},
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_routing_global_state",
        lambda: {"server_mode": "fixed"},
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_vpn_auto_state",
        lambda: {"server_mode": "fixed"},
    )

    result = pipeline_service.apply_subscription_import_result({
        "ok": True,
        "stage": "inventory_synced",
        "state": get_subscription_state(),
        "batch": {"items": [], "added_subscriptions": 1, "errors": 0},
        "inventory": {"seen_count": 1},
    })

    assert result["ok"] is True
    assert result["stage"] == "already_current"
    assert calls == ["candidate", "validate", "reconcile"]


def test_prepare_subscription_refresh_stops_on_refresh_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_failed_refresh_result()))

    result = pipeline_service.prepare_subscription_refresh()

    assert result["ok"] is False
    assert result["stage"] == "download_parse"
    assert result["candidate"] is None
    assert result["promoted"] is False
    assert result["container_restarted"] is False


def test_prepare_subscription_refresh_stops_on_config_validation_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_success_refresh_result("alpha")))
    monkeypatch.setattr(
        pipeline_service,
        "write_mihomo_candidate_config",
        lambda **_kwargs: {"candidate_path": str(tmp_path / "candidate.yaml")},
    )
    monkeypatch.setattr(
        pipeline_service,
        "validate_mihomo_candidate_config",
        lambda: {"ok": False, "returncode": 1, "stdout_tail": "", "stderr_tail": "bad"},
    )

    result = pipeline_service.prepare_subscription_refresh()

    assert result["ok"] is False
    assert result["stage"] == "config_validation"
    assert result["promoted"] is False
    assert result["container_restarted"] is False


def test_prepare_subscription_refresh_success_keeps_candidate_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_success_refresh_result("alpha")))
    monkeypatch.setattr(
        pipeline_service,
        "write_mihomo_candidate_config",
        lambda **_kwargs: {"candidate_path": str(tmp_path / "candidate.yaml"), "active_path": str(tmp_path / "active.yaml")},
    )
    monkeypatch.setattr(
        pipeline_service,
        "validate_mihomo_candidate_config",
        lambda: {"ok": True, "returncode": 0, "stdout_tail": "ok", "stderr_tail": ""},
    )

    result = pipeline_service.prepare_subscription_refresh()

    assert result["ok"] is True
    assert result["stage"] == "candidate_validated"
    assert result["promoted"] is False
    assert result["container_restarted"] is False


def test_apply_subscription_refresh_skips_runtime_when_config_is_unchanged(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": True,
            "reconcile_action": "none",
            "reconcile_reason": "unchanged_config",
            "promoted": {"ok": True, "promoted": False, "reason": "unchanged_config"},
            "container": {"ok": True, "action": "none", "reason": "unchanged_config"},
        },
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is True
    assert result["stage"] == "already_current"
    assert result["applied"] is False
    assert result["promoted"] is False
    assert result["container_restarted"] is False


def test_apply_subscription_refresh_promotes_and_restarts_when_config_changed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": True,
            "reconcile_action": "restart",
            "reconcile_reason": "config_reload_required",
            "promoted": {"ok": True, "promoted": True},
            "container": {"ok": True, "action": "restart"},
        },
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is True
    assert result["stage"] == "applied"
    assert result["applied"] is True
    assert result["promoted"] is True
    assert result["container_restarted"] is True


def test_apply_subscription_refresh_reports_runtime_reconcile_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": False,
            "reconcile_action": "restart",
            "reconcile_reason": "config_reload_required",
            "promoted": {"ok": True, "promoted": True},
            "container": {"ok": False, "action": "restart", "error_code": "MIHOMO_RESTART_FAILED", "error_message": "restart failed"},
        },
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is False
    assert result["stage"] == "apply_runtime"
    assert result["error"]["code"] == "MIHOMO_RESTART_FAILED"


def test_subscription_refresh_selects_active_auto_when_empty(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": True,
            "reconcile_action": "none",
            "reconcile_reason": "unchanged_config",
            "promoted": {"ok": True, "promoted": False},
            "container": {"ok": True, "action": "none"},
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_routing_global_state",
        lambda: {"server_mode": "auto"},
    )
    state_calls = {"count": 0}

    def _fake_state(**_kwargs):
        state_calls["count"] += 1
        if state_calls["count"] == 1:
            return {
                "server_mode": "auto",
                "enabled_candidates_count": 2,
                "auto_selectable_candidates_count": 2,
                "active_auto_server_id": None,
                "active_auto_server_valid": False,
            }
        return {
            "server_mode": "auto",
            "enabled_candidates_count": 2,
            "auto_selectable_candidates_count": 2,
            "auto_selectable_candidate_ids": ["alpha", "beta"],
            "auto_selectable_candidate_target_names": ["alpha-runtime", "beta-runtime"],
            "selector_runtime": {"vpn_auto_now": "alpha-runtime"},
            "active_auto_server_id": "alpha",
            "active_auto_server_valid": True,
        }

    selector_calls: list[dict[str, object]] = []
    monkeypatch.setattr(pipeline_service, "get_vpn_auto_state", _fake_state)
    monkeypatch.setattr(
        pipeline_service,
        "select_vpn_auto_server",
        lambda **kwargs: selector_calls.append(kwargs) or {"ok": True, "selected_server_id": "alpha", "active_after": "alpha", "auto_transition": {"changed": True}},
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is True
    assert result["auto_select"]["triggered"] is True
    assert selector_calls


def test_subscription_refresh_reselects_when_active_server_removed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": True,
            "reconcile_action": "restart",
            "reconcile_reason": "config_reload_required",
            "promoted": {"ok": True, "promoted": True},
            "container": {"ok": True, "action": "restart"},
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_routing_global_state",
        lambda: {"server_mode": "auto"},
    )
    state_calls = {"count": 0}

    def _fake_state(**_kwargs):
        state_calls["count"] += 1
        if state_calls["count"] == 1:
            return {
                "server_mode": "auto",
                "enabled_candidates_count": 1,
                "auto_selectable_candidates_count": 1,
                "active_auto_server_id": "removed",
                "active_auto_server_valid": False,
            }
        return {
            "server_mode": "auto",
            "enabled_candidates_count": 1,
            "auto_selectable_candidates_count": 1,
            "auto_selectable_candidate_ids": ["beta"],
            "auto_selectable_candidate_target_names": ["beta-runtime"],
            "selector_runtime": {"vpn_auto_now": "beta-runtime"},
            "active_auto_server_id": "beta",
            "active_auto_server_valid": True,
        }

    selector_calls: list[dict[str, object]] = []
    monkeypatch.setattr(pipeline_service, "get_vpn_auto_state", _fake_state)
    monkeypatch.setattr(
        pipeline_service,
        "select_vpn_auto_server",
        lambda **kwargs: selector_calls.append(kwargs) or {"ok": True, "selected_server_id": "beta", "active_after": "beta", "auto_transition": {"changed": True}},
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is True
    assert result["auto_select"]["status"] == "auto_selected"
    assert result["applied"] is True
    assert result["outcome"] == "success"
    assert selector_calls


def test_vpn_auto_selection_fails_when_readback_target_is_outside_applied_group(monkeypatch) -> None:
    import fwrouter_api.services.subscription_pipeline as pipeline_service

    states = iter([
        {"server_mode": "auto", "auto_selectable_candidates_count": 1, "active_auto_server_id": None, "active_auto_server_valid": False},
        {"server_mode": "auto", "auto_selectable_candidate_ids": ["eligible-other"], "active_auto_server_id": "selected", "active_auto_server_valid": True},
    ])
    monkeypatch.setattr(pipeline_service, "get_routing_global_state", lambda: {"server_mode": "auto"})
    monkeypatch.setattr(pipeline_service, "get_vpn_auto_state", lambda: next(states))
    monkeypatch.setattr(
        pipeline_service,
        "select_vpn_auto_server",
        lambda **_kwargs: {"ok": True, "selected_server_id": "selected", "active_after": "selected"},
    )

    result = pipeline_service._maybe_select_vpn_auto_after_refresh()

    assert result["ok"] is False
    assert result["status"] == "pending_auto_select"
    assert result["error_code"] == "VPN_AUTO_SELECTED_TARGET_NOT_APPLIED"


def test_subscription_refresh_does_not_select_when_server_mode_fixed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        pipeline_service,
        "prepare_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "candidate_validated",
            "refresh": {"ok": True},
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": False,
            "container_restarted": False,
            "error": None,
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "reconcile_mihomo_runtime",
        lambda **_kwargs: {
            "ok": True,
            "reconcile_action": "none",
            "reconcile_reason": "unchanged_config",
            "promoted": {"ok": True, "promoted": False},
            "container": {"ok": True, "action": "none"},
        },
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_routing_global_state",
        lambda: {"server_mode": "fixed"},
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_vpn_auto_state",
        lambda: {"server_mode": "fixed"},
    )

    called = {"value": False}
    monkeypatch.setattr(
        pipeline_service,
        "select_vpn_auto_server",
        lambda **kwargs: called.__setitem__("value", True) or {"ok": True},
    )

    result = pipeline_service.apply_subscription_refresh()

    assert result["ok"] is True
    assert result["auto_select"]["triggered"] is False
    assert called["value"] is False


def test_subscription_delete_http_resumes_failed_generation_in_new_job(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _configure_env(monkeypatch, tmp_path)
    root = (tmp_path / "state").resolve()
    assert get_settings().paths.state_dir.resolve() == root
    assert get_settings().paths.run_dir.resolve().is_relative_to(root)
    assert get_db_path().resolve().is_relative_to(root)
    initialize_database()
    ensure_routing_global_state()
    url, other = "https://one.example/sub", "https://two.example/sub"
    adapter = _FakeSubscriptionAdapterByUrl({
        url: _success_refresh_result("alpha"),
        other: _success_refresh_result("beta"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    assert refresh_subscription_inventory_batch([url, other])["ok"] is True
    imported = list(adapter.calls)
    with subscription_service.db_session() as connection:
        assert connection.execute(
            "SELECT active_auto_server_id FROM routing_global_state WHERE id=1"
        ).fetchone()[0] is None

    # Keep route registration, SQLite job lifecycle and owner transfer real, without a worker thread.
    manager = JobManager()
    started = []
    monkeypatch.setattr(subscription_route, "get_default_job_manager", lambda: manager)
    monkeypatch.setattr(manager, "start_job", started.append)
    attempts = []

    def simulate_apply(refresh):
        attempts.append((refresh["_delete_job_id"], refresh["_delete_generation"]))
        if len(attempts) == 1:
            return {"ok": False, "stage": "apply_runtime"}
        assert attempts == [(first, generation), (second, generation)]
        # Simulate the runtime receipt only; promote the saved generation in the isolated DB.
        with xray_writer_guard():
            admission = subscription_service._claim_subscription_inventory_admission()
            admission = subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": refresh})
            promotion = subscription_service._commit_inventory_promotion(admission, None)
        return {"ok": True, "runtime_verified": True, "inventory_generation_promotion": promotion}

    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_import_result", simulate_apply)
    client = _client()

    def response_data(response):
        assert response.status_code == 200
        assert url not in response.text and other not in response.text
        body = response.json()
        assert body["ok"] is True
        return body["data"]

    def registry_refs():
        state = response_data(client.get("/api/v2/subscription"))["subscription"]
        assert state["url_saved"] is True and "url" not in state
        items = state["metadata"]["subscriptions"]["items"]
        assert all("url" not in item for item in items)
        return [item["source_ref"] for item in items]

    ref, remaining = registry_refs()
    assert (ref, remaining) == (subscription_service._source_id(url), subscription_service._source_id(other))
    endpoint = f"/api/v2/subscription/sources/{ref}"
    source = {"source_ref": ref, "deleted": True}
    queued = response_data(client.delete(endpoint))
    first = queued["job_id"]
    assert queued["accepted"] is True and started == [first]
    manager.run_job(first)
    failed = response_data(client.get(f"/api/v2/jobs/{first}"))
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "SUBSCRIPTION_SOURCE_DELETE_APPLY_FAILED"
    assert failed["job"]["input"] == {"source_ref": ref}
    result = failed["job"]["result"]
    assert result["source"] == source and result["stage"] == "apply_runtime"
    assert result["reconcile_pending"] is True and result["runtime_verified"] is False
    assert registry_refs() == [remaining]
    with subscription_service.db_session() as connection:
        pending = subscription_service._read_subscription_native_generation(connection)
    assert pending["status"] == "pending" and pending["delete_owner"]["job_id"] == first
    generation = (pending["candidate_digest"], pending["candidate_revision"])
    assert attempts == [(first, generation)]

    operation = subscription_refresh_job.SUBSCRIPTION_SOURCE_DELETE_OPERATION
    assert [job["job_id"] for job in manager.list_jobs(job_type=operation)] == [first]
    duplicate = client.delete(endpoint, params=[("resume_job_id", first)] * 2)
    assert duplicate.status_code == 200
    assert url not in duplicate.text and other not in duplicate.text
    rejected = duplicate.json()
    assert rejected["ok"] is False and rejected["data"]["accepted"] is False
    assert rejected["error"]["code"] == "SUBSCRIPTION_DELETE_RESUME_INVALID"
    assert started == [first]
    assert [job["job_id"] for job in manager.list_jobs(job_type=operation)] == [first]

    resumed = response_data(client.delete(endpoint, params={"resume_job_id": first}))
    second = resumed["job_id"]
    assert resumed["accepted"] is True and second != first and started == [first, second]
    manager.run_job(second)
    done = response_data(client.get(f"/api/v2/jobs/{second}"))
    assert done["status"] == "success" and done["error"] is None
    assert done["job"]["input"] == {"source_ref": ref, "resume_job_id": first}
    result = done["job"]["result"]
    assert result["source"] == source and result["stage"] == "verify"
    assert result["reconcile_pending"] is False and result["runtime_verified"] is True
    assert result["selection"] is None
    assert attempts == [(first, generation), (second, generation)]
    assert registry_refs() == [remaining] and adapter.calls == imported
    assert response_data(client.get(f"/api/v2/jobs/{first}")) == failed
    with subscription_service.db_session() as connection:
        final = subscription_service._read_subscription_native_generation(connection)
        assert connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_type='subscription.source_delete_requested'"
        ).fetchone()[0] == 1
    assert final["status"] == "verified" and "delete_owner" not in final
    assert (final["verified_digest"], final["verified_revision"]) == generation


def test_subscription_get_endpoint_redacts_url(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")

    response = _client().get("/api/v2/subscription")

    assert response.status_code == 200
    payload = response.json()["data"]["subscription"]
    assert payload["url_saved"] is True
    assert "url" not in payload


def test_subscription_validate_endpoint_returns_error(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    response = _client().post("/api/v2/subscription/validate", json={"url": "ftp://bad"})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "SUBSCRIPTION_URL_INVALID_SCHEME"


def test_subscription_save_endpoint_redacts_url(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    response = _client().post("/api/v2/subscription", json={"url": "https://example.test/sub", "metadata": {"source": "pytest"}})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["subscription"]["url_saved"] is True
    assert "url" not in body["data"]["subscription"]


def test_subscription_refresh_endpoint_returns_accepted_job_without_inline_work(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    manager = _FakeRefreshJobManager()
    monkeypatch.setattr(subscription_route, "get_default_job_manager", lambda: manager)
    monkeypatch.setattr(
        subscription_refresh_job,
        "apply_subscription_refresh",
        lambda: (_ for _ in ()).throw(AssertionError("refresh must not run inline in HTTP request")),
    )

    response = _client().post("/api/v2/subscription/refresh")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["accepted"] is True
    assert body["data"]["job_id"] == "job-refresh-1"
    assert body["data"]["job"]["job_type"] == "subscription_refresh"
    assert manager.created[0]["lock_key"] == "subscription_refresh"
    assert manager.started == ["job-refresh-1"]


def test_subscription_refresh_endpoint_returns_existing_job_when_already_running(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    existing = {
        "job_id": "job-refresh-existing",
        "job_type": "subscription_refresh",
        "status": "running",
        "lock_key": "subscription_refresh",
    }

    class _ConflictManager(_FakeRefreshJobManager):
        def create(self, job_type: str, **kwargs: object) -> dict[str, object]:
            raise JobLockConflictError("subscription_refresh", existing)

    monkeypatch.setattr(subscription_route, "get_default_job_manager", lambda: _ConflictManager())
    response = _client().post("/api/v2/subscription/refresh")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["accepted"] is False
    assert body["data"]["already_running"] is True
    assert body["data"]["job_id"] == "job-refresh-existing"


def test_generic_jobs_api_rejects_persistence_only_subscription_prepare(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    response = _client().post(
        "/api/v2/jobs",
        json={"job_type": "subscription_refresh_prepare", "run_now": True},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "JOB_TYPE_NOT_ALLOWED"


def test_subscription_refresh_job_success_finishes_after_verify(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    manager = JobManager()
    subscription_refresh_job.register_subscription_refresh_handler(manager)
    monkeypatch.setattr(
        subscription_refresh_job,
        "apply_subscription_refresh",
        lambda: {
            "ok": True,
            "stage": "applied",
            "refresh": {
                "validation": {"valid": True, "normalized_url": "https://example.test/sub", "error": None},
                "state": get_subscription_state(),
                "refresh": _success_refresh_result("alpha").to_dict(),
            },
            "candidate": {"candidate_path": str(tmp_path / "candidate.yaml")},
            "config_validation": {"ok": True},
            "promoted": True,
            "container_restarted": True,
            "applied": True,
            "reconcile_action": "force_recreate",
            "reconcile_reason": "structural_change",
        },
    )

    job = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
    final = manager.run_job(job["job_id"])

    assert final is not None
    assert final["status"] == "success"
    assert final["result"]["stage"] == "verify"
    assert final["result"]["runtime_verified"] is True
    assert final["result"]["operation"] == "subscription_refresh"


def test_subscription_refresh_job_download_failure_reports_stage(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    manager = JobManager()
    subscription_refresh_job.register_subscription_refresh_handler(manager)
    monkeypatch.setattr(
        subscription_refresh_job,
        "apply_subscription_refresh",
        lambda: {
            "ok": False,
            "stage": "download_parse",
            "refresh": {"validation": {"valid": True, "normalized_url": "https://example.test/sub"}},
            "error": {"code": "SUBSCRIPTION_DOWNLOAD_FAILED", "message": "download failed"},
        },
    )

    job = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
    final = manager.run_job(job["job_id"])

    assert final is not None
    assert final["status"] == "failed"
    assert final["error_code"] == "SUBSCRIPTION_DOWNLOAD_FAILED"
    assert final["result"]["stage"] == "download"
    assert final["result"]["job_id"] == job["job_id"]
    assert final["result"]["operation"] == "subscription_refresh"


def test_subscription_refresh_job_parse_failure_reports_stage(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    manager = JobManager()
    subscription_refresh_job.register_subscription_refresh_handler(manager)
    monkeypatch.setattr(
        subscription_refresh_job,
        "apply_subscription_refresh",
        lambda: {
            "ok": False,
            "stage": "download_parse",
            "refresh": {"validation": {"valid": True, "normalized_url": "https://example.test/sub"}},
            "error": {"code": "SUBSCRIPTION_PARSE_FAILED", "message": "parse failed"},
        },
    )

    job = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
    final = manager.run_job(job["job_id"])

    assert final is not None
    assert final["status"] == "failed"
    assert final["error_code"] == "SUBSCRIPTION_PARSE_FAILED"
    assert final["result"]["stage"] == "parse"


def test_subscription_refresh_job_apply_and_verify_failures_do_not_succeed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    manager = JobManager()
    subscription_refresh_job.register_subscription_refresh_handler(manager)

    failures = [
        ("apply_runtime", "SUBSCRIPTION_RUNTIME_RECONCILE_FAILED"),
        ("applied", "VPN_AUTO_AUTOSELECT_FAILED"),
    ]
    for stage, code in failures:
        monkeypatch.setattr(
            subscription_refresh_job,
            "apply_subscription_refresh",
            lambda stage=stage, code=code: {
                "ok": False,
                "stage": stage,
                "refresh": {"validation": {"valid": True, "normalized_url": "https://example.test/sub"}},
                "error": {"code": code, "message": f"{stage} failed"},
            },
        )
        job = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
        final = manager.run_job(job["job_id"])

        assert final is not None
        assert final["status"] == "failed"
        assert final["error_code"] == code
        assert final["result"]["stage"] == ("verify" if stage == "applied" else "apply_runtime")


def test_subscription_refresh_stale_job_releases_lock(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_JOB_STALE_TIMEOUT_SECONDS", "5")
    get_settings.cache_clear()
    initialize_database()
    manager = JobManager()

    stale = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
    mark_job_running(stale["job_id"])
    with subscription_service.db_session() as connection:
        connection.execute(
            """
            UPDATE jobs
            SET started_at = datetime('now', '-5 minutes'),
                updated_at = datetime('now', '-5 minutes')
            WHERE job_id = ?
            """,
            (stale["job_id"],),
        )

    fresh = manager.create("subscription_refresh", lock_key="subscription_refresh", requested_by="pytest")
    stale_after = get_job(stale["job_id"])

    assert stale_after is not None
    assert stale_after["status"] == "failed"
    assert stale_after["error_code"] == "JOB_STALE_TIMEOUT"
    assert fresh["job_id"] != stale["job_id"]


def test_subscription_refresh_success_does_not_mutate_subject_inventory(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://example.test/sub")
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _FakeSubscriptionAdapter(_success_refresh_result("alpha")))

    refresh_subscription_inventory()
    subjects = list_subjects(limit=100)

    assert subjects == []


def test_fixed_manual_only_target_verifies_by_effective_runtime_not_auto_eligibility(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_service,
        "get_routing_global_state",
        lambda: {"server_mode": "fixed", "desired_fixed_server_id": "manual-only"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.logical_topology.get_logical_runtime_name",
        lambda _server_id: "manual-only-runtime",
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_vpn_auto_state",
        lambda **_kwargs: {"selector_runtime": {"vpn_global_now": "manual-only-runtime"}},
    )

    result = pipeline_service._maybe_select_vpn_auto_after_refresh()

    assert result["ok"] is True
    assert result["status"] == "verified_fixed_target"
    assert result["expected_effective_target"] == "manual-only-runtime"

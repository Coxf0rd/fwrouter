from __future__ import annotations

import pytest

from fwrouter_api.adapters.metrics.sinks import send_to_metrics_sink
from fwrouter_api.adapters.registry import AdapterContractError
from fwrouter_api.adapters.metrics.transport import (
    MetricsSinkError,
    _endpoint,
)
from fwrouter_api.services.adapter_catalog import discover_adapter_registry


def test_external_and_metrics_extension_points_are_registered(mesh_ingress) -> None:
    registry = discover_adapter_registry()
    assert registry.select("external.ingress", "mesh", requires=("observe",)).adapter_id == "mesh"
    assert registry.select("external.management", "api_v2", requires=("jobs",)).adapter_id == "api_v2"
    assert registry.select(
        "metrics.sink", "standard_http_push_v1", requires=("push",)
    ).adapter_id == "standard_http_push_v1"


def test_metrics_sink_is_loopback_and_path_bounded() -> None:
    endpoint, timeout = _endpoint(
        {"url": "http://127.0.0.1:8080", "push_path": "/metrics/push"}
    )
    assert endpoint == "http://127.0.0.1:8080/metrics/push"
    assert timeout == 5

    with pytest.raises(MetricsSinkError):
        _endpoint({"url": "https://127.0.0.1:8080"})
    with pytest.raises(MetricsSinkError):
        _endpoint({"url": "http://127.0.0.1:8080", "push_path": "/../escape"})

@pytest.mark.parametrize(("adapter", "version", "error"), [
    ("standard_http_push_v1", 2, "ADAPTER_VERSION_UNSUPPORTED"),
    ("unknown", 1, "ADAPTER_NOT_REGISTERED"),
])
def test_sink_rejects_incompatible_registration_before_transport(adapter, version, error):
    with pytest.raises(AdapterContractError, match=error):
        send_to_metrics_sink(adapter, {}, {}, version=version)


def test_registry_snapshot_is_metadata_only_and_has_no_execution_handles() -> None:
    registry = discover_adapter_registry()
    entries = registry.discover()
    assert entries
    for manifest in entries:
        payload = manifest.to_dict()
        assert set(payload) == {"family", "adapter_id", "contract_version", "required", "optional"}
        assert all(not callable(value) for value in payload.values())
        assert not any(key in payload for key in {"factory", "endpoint", "credentials", "resolver"})


def test_push_is_bounded_and_retry_has_stable_identity(monkeypatch):
    from contextlib import asynccontextmanager
    from threading import BoundedSemaphore
    from fwrouter_api.adapters.metrics import transport

    seen = []
    slots = BoundedSemaphore(1)

    class Client:
        def __init__(self, **options):
            assert not options["trust_env"] and not options["follow_redirects"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def stream(self, method, url, *, content, headers):
            seen.append(headers["idempotency-key"])
            if code == 0:
                raise TimeoutError
            yield transport.httpx.Response(code, request=transport.httpx.Request(method, url))

    monkeypatch.setattr(transport.httpx, "AsyncClient", Client)
    monkeypatch.setattr(transport, "_PUSH_SLOTS", slots)
    config = {"url": "http://127.0.0.1:8080/metrics"}
    payload = {"snapshot_id": "batch-1", "count": 12}
    with slots, pytest.raises(MetricsSinkError, match="capacity"):
        transport.send_metrics_payload(config, payload)
    assert not seen
    for code in (429, 503, 0):
        with pytest.raises(MetricsSinkError):
            transport.send_metrics_payload(config, payload)
    code = 204
    assert transport.send_metrics_payload(config, dict(reversed(list(payload.items())))) == 204
    assert len(seen) == 4 and len(set(seen)) == 1

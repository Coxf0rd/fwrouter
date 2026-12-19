from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.adapters.mihomo import MihomoDelayResult
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.main import create_app
from fwrouter_api.services import server_ping




def _seed_server(
    server_id: str,
    *,
    server_name: str | None = None,
    raw_json: dict[str, object] | None = None,
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state,
                raw_json
            )
            VALUES (?, ?, 'pytest', 'active', ?)
            """,
            (
                server_id,
                server_name or server_id,
                json.dumps(raw_json, ensure_ascii=False, sort_keys=True) if raw_json else None,
            ),
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                global_list
            )
            VALUES (?, 1, 1)
            """,
            (server_id,),
        )


class _FakeMihomoAdapter:
    def __init__(self, *, ok: bool = True, delay_ms: int | None = 42) -> None:
        self.checked_targets: list[str] = []
        self.ok = ok
        self.delay_ms = delay_ms

    def check_delay(self, server_id: str, *, test_url: str, timeout_ms: int) -> MihomoDelayResult:
        self.checked_targets.append(server_id)
        return MihomoDelayResult(
            ok=self.ok,
            server_id=server_id,
            delay_ms=self.delay_ms,
            test_url=test_url,
            timeout_ms=timeout_ms,
            error_code=None if self.ok else "PING_FAILED",
            error_message=None if self.ok else "Synthetic ping failure.",
        )


def test_server_ping_update_is_visible_through_canonical_servers_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _FakeMihomoAdapter())

    measured = server_ping.check_server_delay(
        "server-a",
        update_state=True,
        checked_by="pytest-user",
    )
    assert measured["ok"] is True
    assert measured["last_ping_ms"] == 42
    assert measured["latency_ms"] == 42
    assert measured["runtime_target"] == "server-a"
    assert measured["source"] == "manual"

    client = TestClient(create_app(enable_startup_tasks=False))
    payload = client.get("/api/v2/servers?inventory_state=active&limit=1000").json()

    assert payload["ok"] is True
    [server] = payload["data"]["servers"]
    assert server["server_id"] == "server-a"
    assert server["ping"]["status"] == "success"
    assert server["ping"]["last_ping_ms"] == 42
    assert server["ping"]["checked_by"] == "pytest-user"


def test_server_ping_uses_runtime_name_for_subscription_server(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server(
        "sub:abc123",
        server_name="Duplicate Display",
        raw_json={
            "name": "Duplicate Display [abc123]",
            "_fwrouter_runtime_name": "Duplicate Display [abc123]",
        },
    )
    adapter = _FakeMihomoAdapter()
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    measured = server_ping.check_server_delay(
        "sub:abc123",
        update_state=True,
        checked_by="pytest-user",
    )

    assert measured["ok"] is True
    assert measured["server_id"] == "sub:abc123"
    assert measured["mihomo_target"] == "Duplicate Display [abc123]"
    assert adapter.checked_targets == ["Duplicate Display [abc123]"]

    with db_session() as connection:
        row = connection.execute(
            "SELECT status, metadata_json FROM server_ping_state WHERE server_id = ?",
            ("sub:abc123",),
        ).fetchone()
    assert row is not None
    assert row["status"] == "success"
    assert json.loads(row["metadata_json"])["mihomo_target"] == "Duplicate Display [abc123]"


def test_server_ping_resolves_custom_server_by_stable_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server(
        "custom-https:proxy:test",
        server_name="Proxy не заходить",
        raw_json={
            "name": "Proxy не заходить",
            "type": "socks5",
            "server": "proxy.example",
            "port": 1080,
        },
    )
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port)
            VALUES ('custom-https:proxy:test', 'socks5', 'proxy.example', 1080)
            """
        )
    adapter = _FakeMihomoAdapter()
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", adapter)

    target = server_ping.resolve_server_runtime_target("custom-https:proxy:test")
    measured = server_ping.check_server_delay(
        "custom-https:proxy:test",
        update_state=True,
        checked_by="pytest-user",
    )

    assert target["ok"] is True
    assert target["runtime_target"] == "Proxy не заходить"
    assert measured["runtime_target"] == "Proxy не заходить"
    assert adapter.checked_targets == ["Proxy не заходить"]


def _active_ping_state_rows():
    with db_session() as connection:
        return [tuple(row) for row in connection.execute("SELECT * FROM server_ping_state ORDER BY server_id")]


def _assert_active_ping_refusal(response, code: str, *, checked_by: str, timeout_ms: int) -> None:
    assert response.ok is False and response.error is None
    ping = response.data["ping"]
    assert ping == {
        "ok": False,
        "server_id": None,
        "status": "failed",
        "last_ping_ms": None,
        "latency_label": "n/a",
        "checked_by": checked_by,
        "test_url": server_ping.DEFAULT_TEST_URL,
        "timeout_ms": timeout_ms,
        "error_code": code,
        "error_message": ping["error_message"],
        "updated_state": False,
    }
    assert ping["error_message"]


@pytest.mark.parametrize("case", [
    "undeclared", "missing-method", "noncallable", "declared",
    "lookup-error", "read-error", "none-model", "missing-field", "malformed-target", "no-target",
])
def test_active_ping_requires_declared_runtime_health(monkeypatch, tmp_path: Path, case: str) -> None:
    from types import SimpleNamespace

    from fwrouter_api.routes import server_ping as ping_routes
    from fwrouter_api.services import runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_id, alias = "active-ping-server", "active-ping-runtime-alias"
    _seed_server(server_id, raw_json={"_fwrouter_runtime_name": alias})
    server_ping.record_ping_result(
        server_id=server_id, status="success", latency_ms=19,
        runtime_target=alias, checked_by="earlier-manual-ping",
        error_code=None, error_message=None,
    )

    before = _active_ping_state_rows()
    factory_calls: list[str] = []
    health_lookups: list[str] = []
    health_calls: list[str] = []
    private_marker = "synthetic-private-health-error"

    def health():
        health_calls.append(alias)
        if case == "read-error":
            raise RuntimeError(private_marker)
        if case == "none-model":
            return None
        if case == "missing-field":
            return SimpleNamespace(runtime_state="running")
        if case == "malformed-target":
            return SimpleNamespace(active_server_id={"target": private_marker})
        if case == "no-target":
            return SimpleNamespace(active_server_id=None if len(health_calls) == 1 else " \t")
        return SimpleNamespace(active_server_id=alias)

    class Runtime(_FakeMihomoAdapter):
        def __getattr__(self, name: str):
            if name != "health":
                raise AttributeError(name)
            health_lookups.append(name)
            if case == "lookup-error":
                raise RuntimeError(private_marker)
            if case == "missing-method":
                raise AttributeError(name)
            if case == "noncallable":
                return object()
            return health

    runtime = Runtime()
    role = runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE
    adapter_id = "synthetic-active-ping"
    capabilities = frozenset() if case == "undeclared" else frozenset({runtime_adapters.RUNTIME_CAPABILITY_HEALTH})

    def operations_factory(adapter):
        factory_calls.append(adapter["adapter_id"])
        return runtime

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    runtime_adapters.register_runtime_adapter(
        runtime_adapters.RuntimeAdapterRegistration(
            role=role,
            adapter_id=adapter_id,
            capabilities=capabilities,
            priority=100,
            replacement_targets=frozenset({adapter_id}),
            resolver=lambda: {"lifecycle_mode": "external", "ready": False},
            operations_factory=operations_factory,
        )
    )
    if case != "declared":
        monkeypatch.setattr(
            server_ping, "_confirmed_active_ping_server_id",
            lambda *args, **kwargs: pytest.fail("unverified health reached active inventory resolution"),
        )

    response = ping_routes.get_active_server_ping_endpoint()
    if case == "declared":
        ping = response.data["ping"]
        assert response.ok is True and response.error is None
        assert ping["ok"] is True and ping["updated_state"] is False
        assert ping["server_id"] == server_id
        assert ping["runtime_target"] == alias
        assert ping["probe_backend"] == "local_fallback"
        assert ping["last_ping_ms"] == 42
        assert health_lookups == ["health"] and health_calls == [alias]
        assert runtime.checked_targets == [alias]
    else:
        posted = ping_routes.update_active_server_ping_endpoint(ping_routes.CheckActiveServerPingRequest())
        code = "MIHOMO_ACTIVE_SERVER_MISSING" if case == "no-target" else "RUNTIME_HEALTH_UNAVAILABLE"
        _assert_active_ping_refusal(
            response, code, checked_by="api_dry_run", timeout_ms=server_ping.DEFAULT_TIMEOUT_MS,
        )
        _assert_active_ping_refusal(posted, code, checked_by="api", timeout_ms=server_ping.DEFAULT_TIMEOUT_MS)
        assert private_marker not in str(response.data) and private_marker not in str(posted.data)
        assert factory_calls == ([] if case == "undeclared" else [adapter_id, adapter_id])
        assert health_lookups == ([] if case == "undeclared" else ["health", "health"])
        expected_calls = [] if case in {"undeclared", "missing-method", "noncallable", "lookup-error"} else [alias, alias]
        assert health_calls == expected_calls
        assert runtime.checked_targets == []
    assert _active_ping_state_rows() == before


@pytest.mark.parametrize("case", [
    "builtin-custom-name", "custom-canonical", "custom-id-and-alias-same-row",
    "duplicate-alias", "custom-id-alias-conflict", "builtin-id-only",
    "builtin-obsolete-custom-alias", "inventory-read-error",
])
def test_active_ping_confirms_unique_server_identity(monkeypatch, tmp_path: Path, case: str) -> None:
    from types import SimpleNamespace

    from fwrouter_api.routes import server_ping as ping_routes
    from fwrouter_api.services import runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_id, alias = "ping-inventory-owner", "Inventory Owner Runtime"
    if case == "custom-id-and-alias-same-row":
        alias = server_id
    obsolete_alias = "Former Inventory Owner Alias"
    custom_https = case in {"builtin-custom-name", "builtin-obsolete-custom-alias"}
    _seed_server(
        server_id,
        server_name=alias,
        raw_json={"_fwrouter_runtime_name": obsolete_alias if custom_https else alias},
    )
    if custom_https:
        with db_session() as connection:
            connection.execute(
                "INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port) VALUES (?, ?, ?, ?)",
                (server_id, "socks5", "active-ping-fixture.invalid", 1080),
            )

    observed = alias
    if case in {"custom-canonical", "custom-id-alias-conflict", "builtin-id-only"}:
        observed = server_id
    if case == "builtin-obsolete-custom-alias":
        observed = obsolete_alias
    if case in {"duplicate-alias", "custom-id-alias-conflict"}:
        _seed_server("newer-ping-inventory-sibling", raw_json={"_fwrouter_runtime_name": observed})
        with db_session() as connection:
            connection.execute(
                "UPDATE servers SET updated_at='2099-01-01' WHERE server_id='newer-ping-inventory-sibling'",
            )
    if case == "inventory-read-error":
        # The real SQLite json_extract fails before a target can be confirmed.
        with db_session() as connection:
            connection.execute("UPDATE servers SET raw_json = ? WHERE server_id = ?", ("not-json", server_id))

    server_ping.record_ping_result(
        server_id=server_id, status="success", latency_ms=19,
        runtime_target=alias, checked_by="earlier-manual-ping",
        error_code=None, error_message=None,
    )
    before = _active_ping_state_rows()
    health_calls: list[str] = []

    class Runtime(_FakeMihomoAdapter):
        def health(self):
            health_calls.append(observed)
            return SimpleNamespace(active_server_id=observed)

    runtime = Runtime()
    role = runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE
    builtin = next(
        item for item in runtime_adapters.registered_runtime_adapters(role)
        if runtime_adapters.is_managed_mihomo_health_registration(item)
    )
    if case.startswith("custom-"):
        monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
        runtime_adapters.register_runtime_adapter(
            runtime_adapters.RuntimeAdapterRegistration(
                role=role,
                adapter_id=builtin.adapter_id,
                capabilities=frozenset({runtime_adapters.RUNTIME_CAPABILITY_HEALTH}),
                priority=100,
                replacement_targets=builtin.replacement_targets,
                resolver=lambda: {"lifecycle_mode": "external", "ready": False},
                operations_factory=lambda _adapter: runtime,
            )
        )
    else:
        monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [builtin])
        monkeypatch.setattr(runtime_adapters, "_module_state", lambda _name: None)
        monkeypatch.setattr(runtime_adapters, "DEFAULT_MIHOMO_ADAPTER", runtime)

    confirmed = case in {"builtin-custom-name", "custom-canonical", "custom-id-and-alias-same-row"}
    if not confirmed:
        monkeypatch.setattr(
            server_ping, "check_server_delay",
            lambda *args, **kwargs: pytest.fail("unconfirmed active inventory reached a ping"),
        )

    read = ping_routes.get_active_server_ping_endpoint()
    assert _active_ping_state_rows() == before
    checked_by, timeout_ms = "fixture-active-ping", 1700
    written = ping_routes.update_active_server_ping_endpoint(
        ping_routes.CheckActiveServerPingRequest(checked_by=checked_by, timeout_ms=timeout_ms),
    )
    assert health_calls == [observed, observed]
    if confirmed:
        for response, update in ((read, False), (written, True)):
            assert response.ok is True and response.error is None
            ping = response.data["ping"]
            assert ping["ok"] is True and ping["updated_state"] is update
            assert ping["server_id"] == server_id and ping["runtime_target"] == alias
            assert ping["last_ping_ms"] == 42
        assert runtime.checked_targets == [alias, alias]
        with db_session() as connection:
            rows = connection.execute(
                "SELECT server_id, last_ping_ms, manual_ping_ms, checked_by FROM server_ping_state",
            ).fetchall()
        assert [tuple(row) for row in rows] == [(server_id, 42, 42, checked_by)]
    else:
        code = "RUNTIME_HEALTH_UNAVAILABLE" if case == "inventory-read-error" else "MIHOMO_ACTIVE_SERVER_MISSING"
        _assert_active_ping_refusal(read, code, checked_by="api_dry_run", timeout_ms=server_ping.DEFAULT_TIMEOUT_MS)
        _assert_active_ping_refusal(written, code, checked_by=checked_by, timeout_ms=timeout_ms)
        assert observed not in str(read.data) and observed not in str(written.data)
        if case == "inventory-read-error":
            assert written.data["ping"]["error_message"] == "Active server inventory could not be verified."
        assert runtime.checked_targets == []
        assert _active_ping_state_rows() == before


def test_manual_ping_state_survives_background_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _FakeMihomoAdapter(ok=True, delay_ms=42))

    manual = server_ping.check_server_delay(
        "server-a",
        update_state=True,
        checked_by="pytest-user",
        source="manual",
    )
    server_ping.record_ping_result(
        server_id="server-a",
        runtime_target="server-a",
        source="background",
        status="failed",
        latency_ms=None,
        checked_by="background_sweep",
        error_code="BACKGROUND_TIMEOUT",
        error_message="Background timeout.",
        metadata={"test": "background"},
    )
    state = server_ping.get_server_ping_state("server-a")

    assert manual["latency_ms"] == 42
    assert state["manual"]["status"] == "success"
    assert state["manual"]["latency_ms"] == 42
    assert state["manual"]["checked_by"] == "pytest-user"
    assert state["background"]["status"] == "failed"
    assert state["background"]["error_code"] == "BACKGROUND_TIMEOUT"
    assert state["status"] == "success"
    assert state["latency_ms"] == 42

    client = TestClient(create_app(enable_startup_tasks=False))
    [projected] = client.get("/api/v2/servers?inventory_state=active&limit=1000").json()["data"]["servers"]
    assert projected["ping"]["status"] == "success"
    assert projected["ping"]["last_ping_ms"] == 42
    assert projected["ping"]["source"] == "manual"
    assert projected["ping"]["manual"]["latency_ms"] == 42
    assert projected["ping"]["background"]["status"] == "failed"
    assert projected["ping"]["background"]["source"] == "background"


def test_manual_ping_failure_replaces_manual_observation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _FakeMihomoAdapter(ok=True, delay_ms=42))
    server_ping.check_server_delay(
        "server-a",
        update_state=True,
        checked_by="pytest-user",
        source="manual",
    )
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _FakeMihomoAdapter(ok=False, delay_ms=None))

    failed = server_ping.check_server_delay(
        "server-a",
        update_state=True,
        checked_by="pytest-user",
        source="manual",
    )
    state = server_ping.get_server_ping_state("server-a")

    assert failed["ok"] is False
    assert state["manual"]["status"] == "failed"
    assert state["manual"]["latency_ms"] is None
    assert state["manual"]["error_code"] == "PING_FAILED"


def test_ping_sources_coexist_without_overwriting_manual(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")

    server_ping.record_ping_result(
        server_id="server-a",
        runtime_target="server-a",
        source="manual",
        status="success",
        latency_ms=42,
        checked_by="ui",
        error_code=None,
        error_message=None,
        metadata={},
    )
    server_ping.record_ping_result(
        server_id="server-a",
        runtime_target="server-a",
        source="watchdog",
        status="failed",
        latency_ms=None,
        checked_by="watchdog_active_check:pytest",
        error_code="WATCHDOG_TIMEOUT",
        error_message="Watchdog timeout.",
        metadata={},
    )
    state = server_ping.get_server_ping_state("server-a")

    assert state["manual"]["status"] == "success"
    assert state["manual"]["latency_ms"] == 42
    assert state["runtime"]["source"] == "watchdog"
    assert state["runtime"]["status"] == "failed"


def test_arbitrary_checked_by_does_not_create_semantic_source(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", _FakeMihomoAdapter(ok=True, delay_ms=42))

    measured = server_ping.check_server_delay(
        "server-a",
        update_state=True,
        checked_by="phase5a_manual",
    )
    state = server_ping.get_server_ping_state("server-a")

    assert measured["source"] == "manual"
    assert state["source"] == "manual"
    assert state["manual"]["checked_by"] == "phase5a_manual"


@pytest.mark.parametrize(("checked_at", "fresh"), [
    pytest.param("2026-04-04T11:59:59+00:00", False, id="stale-iso-same-day"),
    pytest.param("2026-04-04T12:00:01+00:00", True, id="fresh-iso"),
    pytest.param("2026-04-04 12:00:01", True, id="fresh-legacy-space"),
    pytest.param("2026-04-04T12:00:00+00:00", True, id="at-cutoff"),
    pytest.param("not-a-timestamp", False, id="invalid"),
])
def test_recent_runtime_ping_success_requires_fresh_checked_at(
    monkeypatch, tmp_path: Path, checked_at: str, fresh: bool,
) -> None:
    from contextlib import nullcontext

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")

    def fixed_cutoff(now, modifier):
        assert (now, modifier) == ("now", "-60 seconds")
        return "2026-04-04 12:00:00"

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO server_ping_state (server_id, status, last_ping_ms, checked_at, checked_by, metadata_json)
            VALUES ('server-a', 'success', 42, ?, 'watchdog', '{}')
            """,
            (checked_at,),
        )
        # Freeze the cutoff only; checked_at still goes through SQLite's real parser.
        connection.create_function("datetime", 2, fixed_cutoff)
        with monkeypatch.context() as clock:
            clock.setattr(server_ping, "db_session", lambda: nullcontext(connection))
            result = server_ping.get_recent_runtime_ping_success("server-a", ttl_seconds=60)

    if fresh:
        assert result is not None
        assert result["status"] == "success" and result["latency_ms"] == 42
        assert result["checked_at"] == checked_at
    else:
        assert result is None


def test_ping_sweep_uses_selected_probe_backend_for_each_logical_server(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-a")
    _seed_server("server-b")
    calls: list[tuple[str, str | None]] = []

    def _check(server_id: str, **kwargs):
        calls.append((server_id, kwargs.get("source")))
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 40,
            "latency_ms": 40,
            "probe_backend": "runtime_native",
        }

    monkeypatch.setattr(server_ping, "check_server_delay", _check)

    result = server_ping.check_server_delay_sweep(
        update_state=True,
        checked_by="api_sweep",
        limit=20,
    )

    assert result["checked_count"] == 2
    assert result["success_count"] == 2
    assert calls == [("server-a", None), ("server-b", None)]


def _register_ping_runtime(monkeypatch, adapter_id, operations):
    from fwrouter_api.services import runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    runtime_adapters.register_runtime_adapter(
        runtime_adapters.RuntimeAdapterRegistration(
            role=runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE, adapter_id=adapter_id,
            capabilities=frozenset({runtime_adapters.RUNTIME_CAPABILITY_HEALTH}),
            priority=100, replacement_targets=frozenset({adapter_id}),
            resolver=lambda: {"lifecycle_mode": "external", "ready": True},
            operations_factory=lambda _adapter: operations,
        )
    )


def test_selector_ping_batch_reuses_short_lived_shared_probe_result(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-b1-cache")
    clear_live_probe_cache()
    calls: list[list[str]] = []
    operations = SimpleNamespace(runtime_incarnation=lambda: "runtime-b1-cache")
    _register_ping_runtime(monkeypatch, "b1-cache", operations)
    monkeypatch.setattr(
        server_ping,
        "check_logical_server_delays",
        lambda ids, **_kwargs: calls.append(list(ids)) or [{
            "ok": True,
            "latency_ms": 24,
            "error_code": None,
            "error_message": None,
            "member_id": "member-b1-cache",
            "member_runtime_name": "member-b1-cache",
            "probe_backend": "test",
            "runtime_adapter_id": "b1-cache",
        } for _ in ids],
    )

    first = server_ping.check_server_delays(["server-b1-cache"], source="selector", checked_by="selector:first")
    second = server_ping.check_server_delays(
        ["server-b1-cache"], source="selector", checked_by="watchdog:second", update_state=True,
    )

    assert calls == [["server-b1-cache"]]
    assert first[0]["updated_state"] is False
    assert second[0]["updated_state"] is True
    assert second[0]["checked_by"] == "selector:first"
    assert server_ping.get_server_ping_state("server-b1-cache")["runtime"]["status"] == "success"


def test_automatic_probe_failure_backoff_is_bounded_and_unknown_does_not_extend(monkeypatch) -> None:
    key = "b1-backoff-test"
    now = [100.0]
    monkeypatch.setattr(server_ping, "monotonic", lambda: now[0])
    with server_ping._AUTOMATIC_PROBE_FAILURES_LOCK:
        server_ping._AUTOMATIC_PROBE_FAILURES.pop(key, None)
    server_ping._record_probe_outcome(key, "failed")
    assert server_ping._probe_backoff_active(key)
    first_until = server_ping._AUTOMATIC_PROBE_FAILURES[key][1]
    server_ping._record_probe_outcome(key, "unknown")
    assert server_ping._AUTOMATIC_PROBE_FAILURES[key][1] == first_until
    now[0] = first_until + 0.01
    assert not server_ping._probe_backoff_active(key)


def test_automatic_batch_discards_probe_when_selection_revision_changed(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-b1-stale")
    before = server_ping.get_server_ping_state("server-b1-stale")
    operations = SimpleNamespace(runtime_incarnation=lambda: "stable-runtime")
    _register_ping_runtime(monkeypatch, "b1-stale", operations)
    monkeypatch.setattr(server_ping, "check_logical_server_delays", lambda ids, **_kwargs: [{
        "ok": True, "latency_ms": 12, "member_id": "m", "member_runtime_name": "m",
        "runtime_adapter_id": "b1-stale", "probe_backend": "test",
    } for _ in ids])

    result = server_ping.check_server_delays(
        ["server-b1-stale"], source="watchdog", checked_by="watchdog:test",
        expected_selection_revision=999,
    )

    assert result[0]["status"] == "unknown"
    assert result[0]["stale_observation"] is True
    assert result[0]["updated_state"] is False
    assert server_ping.get_server_ping_state("server-b1-stale") == before


def test_automatic_batch_discards_probe_when_runtime_incarnation_changes(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-b1-incarnation")
    before = server_ping.get_server_ping_state("server-b1-incarnation")
    incarnation = ["before"]
    _register_ping_runtime(
        monkeypatch, "b1-fence", SimpleNamespace(runtime_incarnation=lambda: incarnation[0]),
    )

    def probe(ids, **kwargs):
        assert kwargs["persist_observation"] is False
        incarnation[0] = "after"
        return [{"ok": True, "latency_ms": 12, "runtime_adapter_id": "b1-fence"} for _ in ids]

    monkeypatch.setattr(server_ping, "check_logical_server_delays", probe)
    result = server_ping.check_server_delays(["server-b1-incarnation"], source="selector", update_state=True)

    assert result[0]["status"] == "unknown"
    assert result[0]["stale_observation"] is True
    assert server_ping.get_server_ping_state("server-b1-incarnation") == before


@pytest.fixture
def ping_group(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from test_logical_topology import _NativeRuntime, _register_native_runtime, _seed_servers, _server, _snapshot
    from fwrouter_api.services import logical_topology

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    group = _server("ping-owner", "Profile", [("member-a", 1001), ("member-b", 1002)])
    _seed_servers(group)
    with db_session() as conn:
        logical_topology.sync_logical_topology(conn, [group])
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
    member = "Profile :: member-b"
    snapshot = _snapshot("Profile", member, [(member, "healthy", 37, stamp)])
    snapshot["observed_at"] = stamp
    runtime = _NativeRuntime({"Profile": snapshot})
    runtime.runtime_incarnation = lambda: "first"
    runtime.health = lambda: SimpleNamespace(active_server_id="Profile")
    _register_native_runtime(monkeypatch, runtime, bulk=True)
    return runtime


@pytest.mark.parametrize("lane", ["single", "bulk"])
@pytest.mark.parametrize("case", [
    "read-error", "invalid-revision", "late-error", "revision", "registration", "operations",
    "incarnation", "zero",
])
def test_ping_admits_only_the_original_observation(monkeypatch, ping_group, lane, case):
    from dataclasses import replace
    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.services import runtime_adapters
    from fwrouter_api.services.vpn_auto_selection_state import (
        SELECTION_REVISION_KEY, advance_selection_revision, read_selection_fence,
    )

    with db_session() as conn:
        assert conn.execute("SELECT 1 FROM settings WHERE key=?", (SELECTION_REVISION_KEY,)).fetchone() is None
        assert read_selection_fence(conn)["revision"] == 0
    before = _native_bulk_rows()
    owner = [ping_group]
    [original] = runtime_adapters.registered_runtime_adapters()
    registration = replace(original, operations_factory=lambda _adapter: owner[0])
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [registration])
    method = "probe_logical_groups" if lane == "bulk" else "probe_logical_group"
    probe = getattr(ping_group, method)
    calls = []

    def read(connection):
        if case == "read-error" or (case == "late-error" and calls):
            raise RuntimeError("private revision error")
        if case == "invalid-revision":
            return {"revision": False}
        return read_selection_fence(connection)

    def measure(*args, **kwargs):
        calls.append(method)
        sample = probe(*args, **kwargs)
        if case == "revision":
            with db_session() as conn:
                advance_selection_revision(conn, expected_revision=0)
        elif case == "registration":
            runtime_adapters.register_runtime_adapter(registration)  # same fields and operations, new owner
        elif case == "operations":
            owner[0] = object()
        elif case == "incarnation":
            ping_group.runtime_incarnation = lambda: "replacement"
        return sample

    monkeypatch.setattr(server_ping, "read_selection_fence", read)
    monkeypatch.setattr(ping_group, method, measure)
    if lane == "bulk":
        [result] = server_ping.check_server_delays(["ping-owner"], source="selector", update_state=True)
    else:
        result = server_ping.check_server_delay("ping-owner", source="selector", update_state=True)
    assert calls == ([] if case in {"read-error", "invalid-revision"} else [method])
    assert "private revision error" not in str(result) and "pending_observation" not in result
    if case == "zero":
        assert result["ok"] is True and result["updated_state"] is True and result["latency_ms"] == 37
        rows = _native_bulk_rows()
        assert rows["health"][0]["member_id"] == rows["topology"][0]["active_member_id"] == "member-b"
        assert rows["ping"][0]["last_ping_ms"] == 37 and len(rows["groups"]) == 1
    else:
        assert result["ok"] is False and result["status"] == "unknown" and result["stale_observation"]
        assert result["checked_at"] is result["latency_ms"] is None and not result["updated_state"]
        assert _native_bulk_rows() == before
        if case == "late-error":
            monkeypatch.setattr(server_ping, "read_selection_fence", read_selection_fence)
            if lane == "bulk":
                [retry] = server_ping.check_server_delays(["ping-owner"], source="selector")
            else:
                retry = server_ping.check_server_delay("ping-owner", source="selector")
            assert retry["ok"] and not retry["probe_cache_reused"] and calls == [method, method]
            assert _native_bulk_rows() == before


@pytest.mark.parametrize("change", ["none", "registration", "incarnation", "broken-reader"])
def test_active_ping_preserves_observation_ownership(monkeypatch, ping_group, change):
    from types import SimpleNamespace
    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.routes import server_ping as routes
    from fwrouter_api.services import runtime_adapters

    def health():
        if change == "registration":
            [registration] = runtime_adapters.registered_runtime_adapters()
            runtime_adapters.register_runtime_adapter(registration)
        elif change == "incarnation":
            ping_group.runtime_incarnation = lambda: "new"
        elif change == "broken-reader":
            ping_group.runtime_incarnation = lambda: None
        return SimpleNamespace(active_server_id="Profile")

    monkeypatch.setattr(ping_group, "health", health)
    before = _native_bulk_rows()
    if change == "none":
        response = routes.get_active_server_ping_endpoint()
        assert response.ok is True and response.data["ping"]["latency_ms"] == 37
        assert response.data["ping"]["pending_observation"] is None
        assert ping_group.group_probes == ["Profile"]
    else:
        response = routes.update_active_server_ping_endpoint(routes.CheckActiveServerPingRequest())
        assert response.ok is False and response.data["ping"]["status"] == "unknown"
        assert ping_group.group_probes == []
    assert response.data["ping"]["updated_state"] is False
    assert _native_bulk_rows() == before


@pytest.mark.parametrize("case", [
    "fresh", "measured-failure", "transport-failure", "old", "missing-time", "bad-time", "future-time",
    "wrong-target", "duplicate-effective", "invalid-latency", "unknown-effective",
])
def test_manual_ping_publishes_only_fresh_effective_latency(ping_group, case):
    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.routes import server_ping as routes

    snapshot = ping_group.probe_snapshots["Profile"]
    sample = snapshot["members"][0]
    if case == "old":
        sample["checked_at"] = "2000-01-01T00:00:00+00:00"
    elif case == "missing-time":
        del sample["checked_at"]
    elif case == "bad-time":
        sample["checked_at"] = "not a timestamp"
    elif case == "future-time":
        sample["checked_at"] = "2099-01-01T00:00:00+00:00"
    elif case == "wrong-target":
        snapshot["logical_runtime_target"] = "Different Profile"
    elif case == "duplicate-effective":
        snapshot["members"].append(dict(sample))
    elif case == "invalid-latency":
        sample["latency_ms"] = True
    elif case == "unknown-effective":
        sample.update(status="unknown", latency_ms=None)
    elif case == "measured-failure":
        sample.update(status="failed", latency_ms=None, error_code="TEST_UNAVAILABLE")
    elif case == "transport-failure":
        snapshot.update(ok=False, effective_member_runtime_identity=None, members=[], error_code="TEST_TRANSPORT")
    fresh = case == "fresh"
    confirmed = fresh or case in {"measured-failure", "transport-failure"}
    stamp = snapshot["observed_at"] if case == "transport-failure" else sample.get("checked_at")
    before = _native_bulk_rows()

    read = routes.get_active_server_ping_endpoint()
    assert read.ok is fresh
    assert read.data["ping"]["updated_state"] is False
    assert _native_bulk_rows() == before

    written = routes.update_active_server_ping_endpoint(routes.CheckActiveServerPingRequest())
    assert ping_group.group_probes == ["Profile", "Profile"]
    assert written.ok is fresh and written.data["ping"]["updated_state"] is confirmed
    for response in (read, written):
        ping = response.data["ping"]
        assert ping["status"] == ("success" if fresh else "failed" if confirmed else "unknown")
        assert ping["checked_at"] == (stamp if confirmed else None)
        assert ping["latency_ms"] == (37 if fresh else None)
    after = _native_bulk_rows()
    if confirmed:
        assert after["ping"][0]["last_ping_ms"] == (37 if fresh else None)
        assert after["ping"][0]["checked_at"] == stamp and len(after["groups"]) == 1
        assert [member["member_id"] for member in after["health"]] == (
            [] if case == "transport-failure" else ["member-b"]
        )
    else:
        assert after == before


@pytest.mark.parametrize("case", [
    "duplicate", "duplicate-failed", "same-instant-zone", "older-reused", "older-imported",
    "changed-id", "changed-name", "changed-status", "changed-failure-latency",
])
def test_active_manual_ping_readback_requires_the_same_native_sample(monkeypatch, ping_group, case):
    from datetime import datetime, timedelta

    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.routes import server_ping as routes

    snapshot = ping_group.probe_snapshots["Profile"]
    sample = snapshot["members"][0]
    stamp = sample["checked_at"]
    previous = datetime.fromisoformat(stamp)
    failed = case in {"duplicate-failed", "changed-failure-latency"}
    if failed:
        sample.update(status="failed", error_code="TEST_UNAVAILABLE")
    request = routes.CheckActiveServerPingRequest()
    first = routes.update_active_server_ping_endpoint(request)
    assert first.ok is (not failed) and first.data["ping"]["updated_state"] is True
    before = _native_bulk_rows()

    if case in {"older-reused", "older-imported"}:
        sample["checked_at"] = (previous - timedelta(seconds=5)).isoformat()
    if case == "older-imported":
        # The group read is new, but SQLite retains the newer member sample.
        snapshot["observed_at"] = (previous + timedelta(seconds=1)).isoformat()
    if case in {"changed-id", "changed-name"}:
        read_topology = server_ping._read_logical_topology

        def readback(connection, logical_id):
            assert connection.in_transaction
            state = read_topology(connection, logical_id)
            [member] = [m for m in state["members"] if m["is_effective_active"]]
            if case == "changed-id":
                member["member_id"] = state["active_member_id"] = "replacement-member"
            else:
                member["runtime_name"] = "renamed-member"
            return state

        monkeypatch.setattr(server_ping, "_read_logical_topology", readback)
    if case == "changed-status":
        sample.update(status="failed", error_code="TEST_UNAVAILABLE")
    if case == "changed-failure-latency":
        sample["latency_ms"] = 38
    if case == "same-instant-zone":
        sample["checked_at"] = stamp.replace("+00:00", "Z")

    second = routes.update_active_server_ping_endpoint(request)
    ping = second.data["ping"]
    assert ping_group.group_probes == ["Profile", "Profile"]
    if case in {"duplicate", "duplicate-failed", "same-instant-zone"}:
        assert second.ok is (not failed) and ping["status"] == ("failed" if failed else "success")
        assert datetime.fromisoformat(ping["checked_at"]) == previous
        assert ping["latency_ms"] == (None if failed else 37)
    else:
        assert second.ok is False and ping["status"] == "unknown" and ping["stale_observation"]
        assert ping["checked_at"] is ping["latency_ms"] is None and ping["updated_state"] is False

    after = _native_bulk_rows()
    assert after["health"] == before["health"] and after["events"] == before["events"]
    if case == "same-instant-zone":
        assert datetime.fromisoformat(after["ping"][0]["manual_checked_at"]) == previous
    else:
        assert after["ping"] == before["ping"]
    if case == "older-imported":
        assert after["groups"][0]["checked_at"] > before["groups"][0]["checked_at"]
        assert after["topology"][0]["active_member_id"] == before["topology"][0]["active_member_id"]
    else:
        assert after["topology"] == before["topology"] and after["groups"] == before["groups"]


@pytest.mark.parametrize("case", [
    "newer-member", "newer-member-after-failed-member", "newer-member-after-transport",
    "newer-transport", "same-millisecond", "same-microsecond",
])
def test_active_native_ping_does_not_replace_a_newer_manual_write(monkeypatch, ping_group, case):
    from copy import deepcopy
    from datetime import datetime, timedelta

    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.routes import server_ping as routes
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    current = ping_group.probe_snapshots["Profile"]
    old_time = datetime.fromisoformat(current["observed_at"]).replace(microsecond=100)
    new_time = old_time + (timedelta(microseconds=200) if case == "same-millisecond" else timedelta(seconds=1))
    old_stamp, new_stamp = old_time.isoformat(), new_time.isoformat()
    if case == "same-microsecond":
        old_stamp = old_stamp.replace(".000100", ".000100100")
        new_stamp = old_time.isoformat().replace(".000100", ".000100200")
    current["members"][0]["checked_at"] = current["observed_at"] = old_stamp
    newer = deepcopy(current)
    newer["members"][0]["checked_at"] = newer["observed_at"] = new_stamp

    def fail_transport(snapshot):
        snapshot.update(ok=False, effective_member_runtime_identity=None, members=[], error_code="TEST_TRANSPORT")

    if case == "newer-member-after-failed-member":
        current["members"][0].update(status="failed", error_code="TEST_UNAVAILABLE")
    if case == "newer-member-after-transport":
        fail_transport(current)
    if case == "newer-transport":
        fail_transport(newer)

    request = routes.CheckActiveServerPingRequest()
    record = server_ping.record_ping_result
    calls, after_b = [], []

    def interleave(**kwargs):
        calls.append(kwargs["checked_at"])
        if len(calls) == 1:
            # A's logical receipt has committed, but its final writer has not begun.
            assert len(_native_bulk_rows()["groups"]) == 1
            ping_group.probe_snapshots["Profile"] = newer
            result_b = routes.update_active_server_ping_endpoint(request)
            assert result_b.ok is (case != "newer-transport")
            assert result_b.data["ping"]["checked_at"] == new_stamp
            assert result_b.data["ping"]["updated_state"] is True
            after_b.append(_native_bulk_rows())
        return record(**kwargs)

    monkeypatch.setattr(server_ping, "record_ping_result", interleave)
    result_a = routes.update_active_server_ping_endpoint(request)
    ping = result_a.data["ping"]
    assert calls == [old_stamp, new_stamp] and ping_group.group_probes == ["Profile", "Profile"]
    assert result_a.ok is False and ping["status"] == "unknown" and ping["stale_observation"]
    assert ping["checked_at"] is ping["latency_ms"] is None and ping["updated_state"] is False
    [winner] = after_b
    assert winner["ping"][0]["manual_checked_at"] == new_stamp and _native_bulk_rows() == winner
    with db_session() as connection:
        assert read_selection_fence(connection)["revision"] == 0


@pytest.mark.parametrize("update_state", [False, True])
@pytest.mark.parametrize("case", ["initial-error", "change-in-health", "change-in-probe", "late-error"])
def test_active_manual_ping_requires_the_original_selection(monkeypatch, ping_group, update_state, case):
    from types import SimpleNamespace

    from test_logical_topology import _native_bulk_rows
    from fwrouter_api.routes import server_ping as routes
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_fence

    before = _native_bulk_rows()
    selected = ["Profile"]
    health_reads = []
    probe = ping_group.probe_logical_group

    def advance():
        selected[0] = "New Active Profile"
        with db_session() as connection:
            assert advance_selection_revision(connection, expected_revision=0) == 1

    def health():
        observed = selected[0]
        health_reads.append(observed)
        if case == "change-in-health":
            advance()
        return SimpleNamespace(active_server_id=observed)

    def measure(*args, **kwargs):
        result = probe(*args, **kwargs)
        if case == "change-in-probe":
            advance()
        return result

    def read(connection):
        if case == "initial-error" or (case == "late-error" and ping_group.group_probes):
            raise RuntimeError("synthetic private fence error")
        return read_selection_fence(connection)

    monkeypatch.setattr(ping_group, "health", health)
    monkeypatch.setattr(ping_group, "probe_logical_group", measure)
    monkeypatch.setattr(server_ping, "read_selection_fence", read)

    response = (
        routes.update_active_server_ping_endpoint(routes.CheckActiveServerPingRequest())
        if update_state else routes.get_active_server_ping_endpoint()
    )
    ping = response.data["ping"]
    assert response.ok is False and ping["status"] == "unknown" and ping["stale_observation"]
    assert ping["checked_at"] is ping["latency_ms"] is None and ping["updated_state"] is False
    assert "private fence error" not in str(ping)
    assert health_reads == ([] if case == "initial-error" else ["Profile"])
    assert ping_group.group_probes == (["Profile"] if case in {"change-in-probe", "late-error"} else [])
    assert _native_bulk_rows() == before


@pytest.mark.parametrize("expected_revision", [None, 0])
def test_explicit_manual_ping_keeps_its_publication_lane(monkeypatch, ping_group, expected_revision):
    from test_logical_topology import _native_bulk_rows

    if expected_revision is None:
        def unexpected_read(_connection):
            pytest.fail("manual ping by explicit ID must not read the selection fence")

        monkeypatch.setattr(server_ping, "read_selection_fence", unexpected_read)
    before = _native_bulk_rows()
    ping = server_ping.check_server_delay(
        "ping-owner", update_state=True, expected_selection_revision=expected_revision,
    )
    after = _native_bulk_rows()
    assert ping["ok"] and ping["updated_state"] and ping["source"] == "manual"
    assert ping_group.group_probes == ["Profile"]
    assert after["ping"][0]["manual_ping_ms"] == 37
    for key in ("topology", "groups", "health"):
        assert (after[key] != before[key]) is (expected_revision is None)


@pytest.mark.parametrize("fresh", [False, True])
def test_manual_batch_reads_the_effective_sample_without_writing(ping_group, fresh):
    from test_logical_topology import _native_bulk_rows

    sample = ping_group.probe_snapshots["Profile"]["members"][0]
    if not fresh:
        sample["checked_at"] = "2000-01-01T00:00:00+00:00"
    before = _native_bulk_rows()
    [result] = server_ping.check_server_delays(["ping-owner"])
    assert ping_group.bulk_probes == [["Profile"]] and ping_group.group_probes == []
    assert result["ok"] is fresh and result["status"] == ("success" if fresh else "unknown")
    assert result["checked_at"] == (sample["checked_at"] if fresh else None)
    assert result["updated_state"] is False and _native_bulk_rows() == before


def test_cached_native_ping_cannot_outlive_the_member_sample(monkeypatch, ping_group):
    from datetime import datetime, timedelta, timezone

    initial = datetime.now(timezone.utc)

    class SampleClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (initial + timedelta(hours=1)).astimezone(tz)

    first = server_ping.check_server_delay("ping-owner", source="selector")
    assert first["ok"] and ping_group.group_probes == ["Profile"]
    with monkeypatch.context() as time_shift:
        time_shift.setattr(server_ping, "datetime", SampleClock)
        stale = server_ping.check_server_delay("ping-owner", source="selector")
    assert stale["status"] == "unknown" and stale["checked_at"] is None
    assert ping_group.group_probes == ["Profile"]

    retry = server_ping.check_server_delay("ping-owner", source="selector")
    assert retry["ok"] and not retry["probe_cache_reused"] and ping_group.group_probes == ["Profile", "Profile"]


def test_manual_local_read_uses_bound_operations_without_writing(monkeypatch, ping_group):
    from test_logical_topology import _FakeDelayAdapter, _native_bulk_rows
    from fwrouter_api.services import runtime_adapters

    original, other = _FakeDelayAdapter(), _FakeDelayAdapter()
    original.now = "Profile :: member-b"
    _register_ping_runtime(monkeypatch, "local-reader", original)
    registry = runtime_adapters._RUNTIME_ADAPTER_REGISTRY
    [selected] = registry
    check = original.check_delay
    read = original.get_proxy_state
    calls = []

    def delay(target, **kwargs):
        calls.append(target)
        if target == "Profile":
            from dataclasses import replace
            registry[:] = [replace(selected, operations_factory=lambda _: other)]
        return check(target, **kwargs)

    def observe(target):
        registry[:] = [selected]
        return read(target)

    monkeypatch.setattr(original, "check_delay", delay)
    monkeypatch.setattr(original, "get_proxy_state", observe)
    monkeypatch.setattr(other, "get_proxy_state", lambda _: pytest.fail("mixed runtime observation"))
    before = _native_bulk_rows()
    result = server_ping.check_server_delay("ping-owner", update_state=False)
    assert calls == ["Profile", "Profile :: member-b"] and result["latency_ms"] == 140
    assert result["ok"] is True and result["pending_observation"] is None
    assert result["updated_state"] is False and _native_bulk_rows() == before


def test_ping_cache_does_not_cross_same_name_replacement(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("same-name")
    first, second = _FakeMihomoAdapter(delay_ms=17), _FakeMihomoAdapter(delay_ms=29)
    _register_ping_runtime(monkeypatch, "same-id", first)
    assert server_ping.check_server_delay("same-name", source="selector")["latency_ms"] == 17
    _register_ping_runtime(monkeypatch, "same-id", second)
    [result] = server_ping.check_server_delays(["same-name"], source="watchdog", update_state=True)
    assert result["latency_ms"] == 29 and result["probe_cache_reused"] is False
    assert first.checked_targets == second.checked_targets == ["same-name"]
    assert server_ping.get_server_ping_state("same-name")["runtime"]["last_ping_ms"] == 29

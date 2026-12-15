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


def test_selector_ping_batch_reuses_short_lived_shared_probe_result(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-b1-cache")
    clear_live_probe_cache()
    calls: list[list[str]] = []
    operations = SimpleNamespace(runtime_incarnation=lambda: "runtime-b1-cache")
    monkeypatch.setattr(server_ping, "active_runtime_adapter", lambda _role: {"adapter_id": "b1-cache"})
    monkeypatch.setattr(server_ping, "runtime_adapter_operations", lambda _adapter: operations)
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
    monkeypatch.setattr(server_ping, "active_runtime_adapter", lambda _role: {"adapter_id": "b1-stale"})
    monkeypatch.setattr(server_ping, "runtime_adapter_operations", lambda _adapter: operations)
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
    monkeypatch.setattr(server_ping, "active_runtime_adapter", lambda _role: {"adapter_id": "b1-fence"})
    monkeypatch.setattr(
        server_ping, "runtime_adapter_operations",
        lambda _adapter: SimpleNamespace(runtime_incarnation=lambda: incarnation[0]),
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

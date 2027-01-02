from __future__ import annotations

from fwrouter_api.services import external_collectors
import json
from datetime import datetime, timedelta, timezone
import pytest
from fwrouter_api.adapters.metrics import MetricsAdapterError, discover_metrics_adapters, select_metrics_adapter
from _test_support import configure_test_state_dir
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
from fwrouter_api.services.traffic import (
    ExternalTrafficSourceUnavailable,
    _EXTERNAL_ACCOUNTING_CAPABILITY,
    refresh_traffic_projection,
    list_monthly_traffic,
    get_traffic_accounting_state,
    record_traffic_samples,
)


def _connection(*, refresh_mode: str = "interval") -> dict[str, object]:
    return {
        "connection_id": "mesh-test",
        "connection_type": "external_network_source",
        "system_id": "mesh-test",
        "enabled": True,
        "integration_mode": "command_probe",
        "refresh_mode": refresh_mode,
        "identity": {"collector": "mesh-test"},
        "collector_config": {"script_id": "mesh_status", "timeout_seconds": 5},
    }


def test_successful_non_dry_interval_collector_records_success_only(monkeypatch) -> None:
    marked: list[tuple[str, dict[str, object] | None]] = []
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _connection_id: _connection())
    monkeypatch.setattr(external_collectors, "_run_command_json", lambda *_args, **_kwargs: {"status": "ok", "secret": "must-not-persist"})
    monkeypatch.setattr(
        "fwrouter_api.services.external_connections_registry.mark_external_connection_seen",
        lambda connection_id, *, details=None, expected_identity=None: marked.append((connection_id, details)) or True,
    )

    result = external_collectors.run_external_connection_collector("mesh-test", dry_run=False)

    assert result["ok"] is True
    assert marked == [("mesh-test", None)]
    assert "secret" not in str(result)


def test_dry_run_failed_and_non_interval_collectors_do_not_mark_seen(monkeypatch) -> None:
    marked: list[str] = []
    system = _connection()
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _connection_id: system)
    monkeypatch.setattr(external_collectors, "_run_command_json", lambda *_args, **_kwargs: {"status": "ok"})
    monkeypatch.setattr(
        "fwrouter_api.services.external_connections_registry.mark_external_connection_seen",
        lambda connection_id, **_kwargs: marked.append(connection_id),
    )

    dry_run = external_collectors.run_external_connection_collector("mesh-test", dry_run=True)
    assert dry_run["ok"] is True
    assert marked == []

    system["refresh_mode"] = "on_change"
    non_interval = external_collectors.run_external_connection_collector("mesh-test", dry_run=False)
    assert non_interval["ok"] is True
    assert marked == []

    system["refresh_mode"] = "interval"
    monkeypatch.setattr(external_collectors, "_run_command_json", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("probe failed")))
    failed = external_collectors.run_external_connection_collector("mesh-test", dry_run=False)
    assert failed["ok"] is False
    assert marked == []


def test_skipped_push_collector_does_not_mark_seen(monkeypatch) -> None:
    marked: list[str] = []
    system = _connection()
    system["integration_mode"] = "api_push"
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _connection_id: system)
    monkeypatch.setattr(
        "fwrouter_api.services.external_connections_registry.mark_external_connection_seen",
        lambda connection_id, **_kwargs: marked.append(connection_id),
    )

    result = external_collectors.run_external_connection_collector("mesh-test", dry_run=False)

    assert result["ok"] is True
    assert result["skipped"] is True
    assert marked == []


def test_source_installed_descriptor_selects_without_core_registry_edit(monkeypatch, tmp_path):
    descriptor = tmp_path / "custom_metrics.json"
    descriptor.write_text(json.dumps({
        "schema_version": 1, "source": "custom_metrics", "runtime_type": "custom_metrics",
        "monthly_path": "/v1/monthly", "snapshot_path": "/v1/snapshot", "monthly_format": "standard_monthly_v1",
    }))
    monkeypatch.setattr("fwrouter_api.adapters.metrics.DESCRIPTOR_DIR", tmp_path)
    assert select_metrics_adapter("custom_metrics")["source"] == "custom_metrics"
    from fwrouter_api.services import traffic
    payload = _healthy_monthly(source="custom_metrics")
    _serve_monthly(monkeypatch, payload)
    result = traffic._load_external_traffic_monthly({"connection_id": "custom", "runtime_type": "custom_metrics",
                "collector_config": {"url": "http://127.0.0.1:9394", "timeout_seconds": 5}})
    assert result["source"] == "custom_metrics"


def test_descriptor_rejects_bad_path_and_duplicate_selection(monkeypatch, tmp_path):
    monkeypatch.setattr("fwrouter_api.adapters.metrics.DESCRIPTOR_DIR", tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 1, "source": "bad", "runtime_type": "bad",
                               "monthly_path": "http://example.test/x", "monthly_format": "standard_monthly_v1"}))
    with pytest.raises(MetricsAdapterError):
        discover_metrics_adapters()
    bad.unlink()
    base = {"schema_version": 1, "monthly_path": "/monthly", "snapshot_path": "/snapshot", "monthly_format": "standard_monthly_v1"}
    for i, source in enumerate(("one", "two")):
        (tmp_path / f"{i}.json").write_text(json.dumps({**base, "source": source, "runtime_type": "same"}))
    with pytest.raises(MetricsAdapterError):
        select_metrics_adapter("same")


def test_unknown_adapter_fails_closed():
    with pytest.raises(MetricsAdapterError):
        select_metrics_adapter("unregistered")


def test_generic_monthly_reader_paginates_variable_pages_and_preserves_nulls(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from fwrouter_api.services import traffic

    calls = []
    sampled_at = datetime.now(timezone.utc).isoformat()
    pages = [
        {"schema_version": 1, "source": "fw_metrics", "period_timezone": "UTC",
         "accounting_epoch": "epoch-1", "snapshot_id": "snap-1", "sampled_at": sampled_at,
         "coverage_started_at": "2026-12-01T00:00:00+00:00", "source_complete": True,
         "status": "ok", "page_complete": False, "next_offset": 1,
         "traffic_monthly": [{"subject_id": "lan:1", "period_month": "2026-12", "total_direct_bytes": None,
                               "total_vpn_bytes": 0, "total_blocked_bytes": None}]},
        {"schema_version": 1, "source": "fw_metrics", "period_timezone": "UTC",
         "accounting_epoch": "epoch-1", "snapshot_id": "snap-1", "sampled_at": sampled_at,
         "coverage_started_at": "2026-12-01T00:00:00+00:00", "source_complete": True,
         "status": "ok", "page_complete": True, "next_offset": None,
         "traffic_monthly": [{"subject_id": "lan:2", "period_month": "2026-12", "total_direct_bytes": 0,
                               "total_vpn_bytes": 0, "total_blocked_bytes": 0}]},
    ]

    def read_page(url, *, timeout, limit):
        calls.append((url, timeout))
        assert 0 < timeout <= 5 and 0 < limit <= 5 * 1024 * 1024
        return json.dumps(pages.pop(0)).encode()

    monkeypatch.setattr(traffic, "read_metrics_response", read_page)
    owner = {"connection_id": "conn", "runtime_type": "fw_metrics", "collector_config": {
        "url": "http://127.0.0.1:9393", "timeout_seconds": 5}}
    payload = traffic._load_external_traffic_monthly(owner)
    assert len(payload["traffic_monthly"]) == 2
    assert payload["traffic_monthly"][0]["total_direct_bytes"] is None
    assert parse_qs(urlsplit(calls[0][0]).query) == {"limit": ["500"], "offset": ["0"]}
    assert parse_qs(urlsplit(calls[1][0]).query)["offset"] == ["1"]
    assert parse_qs(urlsplit(calls[1][0]).query)["snapshot_id"] == ["snap-1"]


def test_generic_monthly_reader_rejects_mixed_snapshot_pages(monkeypatch):
    from fwrouter_api.services import traffic

    pages = []
    sampled_at = datetime.now(timezone.utc).isoformat()
    for snapshot in ("snap-1", "snap-2"):
        pages.append({"schema_version": 1, "source": "fw_metrics", "period_timezone": "UTC",
                      "accounting_epoch": "epoch-1", "snapshot_id": snapshot,
                      "sampled_at": sampled_at, "coverage_started_at": "2026-12-01T00:00:00+00:00",
                      "source_complete": True, "status": "ok", "page_complete": snapshot == "snap-2",
                      "next_offset": 1 if snapshot == "snap-1" else None,
                      "traffic_monthly": [{"subject_id": snapshot, "period_month": "2026-12"}]})

    monkeypatch.setattr(traffic, "read_metrics_response", lambda *a, **k: json.dumps(pages.pop(0)).encode())
    with pytest.raises(ValueError, match="mixed snapshots"):
        traffic._load_external_traffic_monthly({"connection_id": "conn", "runtime_type": "fw_metrics",
            "collector_config": {"url": "http://127.0.0.1:9393", "timeout_seconds": 5}})


def _healthy_monthly(*, source="fw_metrics"):
    now = datetime.now(timezone.utc).isoformat()
    return {"schema_version": 1, "source": source, "period_timezone": "UTC", "accounting_epoch": "epoch",
            "coverage_started_at": now, "sampled_at": now, "snapshot_id": "snapshot", "source_complete": True,
            "status": "ok", "page_complete": True, "next_offset": None, "traffic_monthly": []}


def test_readonly_monthly_snapshot_keeps_one_owner_without_refresh(monkeypatch):
    from types import SimpleNamespace
    from fwrouter_api.services import traffic

    owner = {"connection_id": "first", "runtime_type": "fw_metrics", "collector_config": {"interval_seconds": 60}}
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: owner)
    monkeypatch.setattr(traffic, "get_live_probe_cache", lambda *a, **k: pytest.fail("unexpected refresh"))
    monkeypatch.setattr(traffic, "read_metrics_response", lambda *a, **k: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr(traffic, "list_monthly_traffic", lambda **k: pytest.fail("unexpected local fallback"))
    now = [1000.0]
    monkeypatch.setattr(traffic, "time", SimpleNamespace(monotonic=lambda: now[0]))
    cache = {}
    monkeypatch.setattr(traffic, "peek_live_probe_cache", cache.get)
    with pytest.raises(ExternalTrafficSourceUnavailable), traffic.readonly_monthly_snapshot():
        pytest.fail("cold cache exposed a snapshot")

    payload = _healthy_monthly()
    rows = [{"subject_id": str(i), "period_month": "2026-12", "direct_rx_bytes": 0, "vpn_tx_bytes": None}
            for i in range(501)]
    payload["traffic_monthly"] = rows
    key = "traffic.external_monthly." + traffic._traffic_owner_identity(owner)
    cache[key] = (now[0], payload)

    for count in (499, 500):
        complete_rows = rows[:count]
        payload["traffic_monthly"] = complete_rows
        with traffic.readonly_monthly_snapshot() as snapshot:
            assert snapshot["rows"] == complete_rows and snapshot["complete"] is True
        for flag in ("source_complete", "page_complete"):
            payload[flag] = False
            with pytest.raises(ExternalTrafficSourceUnavailable, match="Monthly snapshot is invalid"):
                with traffic.readonly_monthly_snapshot():
                    pytest.fail(f"{flag} must be true even for {count} cached rows")
            payload[flag] = True
    payload["traffic_monthly"] = rows

    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["rows"] == rows[:500] and snapshot["complete"] is False
        assert snapshot["source"] == "fw_metrics" and snapshot["period_timezone"] == "UTC"
        assert snapshot["sampled_at"] == snapshot["coverage_started_at"] == payload["sampled_at"]
        assert snapshot["freshness"] == "unknown"
        first_epoch = snapshot["epoch_key"]

    now[0] += 15
    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["freshness"] == "stale"
    now[0] += 105
    with pytest.raises(ExternalTrafficSourceUnavailable), traffic.readonly_monthly_snapshot():
        pytest.fail("expired cache exposed a snapshot")

    cache[key] = (now[0], payload)
    payload["sampled_at"] = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    with pytest.raises(ExternalTrafficSourceUnavailable, match="changed"), traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["freshness"] == "stale" and snapshot["coverage_started_at"] is None
        owner = {**owner, "connection_id": "second"}
    cache["traffic.external_monthly." + traffic._traffic_owner_identity(owner)] = (now[0], payload)
    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["epoch_key"] != first_epoch
    payload["source_complete"] = False
    with pytest.raises(ExternalTrafficSourceUnavailable), traffic.readonly_monthly_snapshot():
        pytest.fail("incomplete source exposed a snapshot")

    owner = None

    def native(*, source, limit):
        assert source == "selected" and limit == 500
        return rows[:limit]

    monkeypatch.setattr(traffic, "list_monthly_traffic", native)
    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["source"] == "fwrouter" and snapshot["period_timezone"] == "UTC"
        assert snapshot["complete"] is False and snapshot["freshness"] == "unknown"
        assert snapshot["sampled_at"] is snapshot["coverage_started_at"] is snapshot["epoch_key"] is None

    def conflict():
        raise traffic.ExternalTrafficOwnerConflict()

    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", conflict)
    with pytest.raises(traffic.ExternalTrafficOwnerConflict), traffic.readonly_monthly_snapshot():
        pytest.fail("conflicting owners exposed a snapshot")


def _serve_monthly(monkeypatch, payload):
    from fwrouter_api.services import traffic
    monkeypatch.setattr(traffic, "read_metrics_response", lambda *a, **k: json.dumps(payload).encode())


@pytest.mark.parametrize("kind", ["oversize", "count", "symlink", "unsupported_format"])
def test_descriptor_catalog_resource_and_format_bounds(monkeypatch, tmp_path, kind):
    from fwrouter_api.adapters import metrics
    monkeypatch.setattr(metrics, "DESCRIPTOR_DIR", tmp_path)
    if kind == "oversize":
        (tmp_path / "big.json").write_bytes(b" " * (metrics.MAX_DESCRIPTOR_BYTES + 1))
    elif kind == "count":
        for index in range(metrics.MAX_DESCRIPTOR_FILES + 1):
            (tmp_path / f"{index}.json").write_text("{}")
    elif kind == "symlink":
        (tmp_path / "descriptor.txt").write_text("{}")
        (tmp_path / "linked.json").symlink_to(tmp_path / "descriptor.txt")
    else:
        (tmp_path / "external.json").write_text(json.dumps({"schema_version": 1, "source": "external",
            "runtime_type": "external", "monthly_format": "external_http", "monthly_path": "/monthly"}))
    with pytest.raises(MetricsAdapterError):
        discover_metrics_adapters()


@pytest.mark.parametrize("sampled_at", ["old", "future", "invalid", "naive"])
def test_monthly_reader_rejects_noncurrent_timestamps(monkeypatch, sampled_at):
    from fwrouter_api.services import traffic
    payload = _healthy_monthly()
    now = datetime.now(timezone.utc)
    payload["sampled_at"] = {"old": (now - timedelta(days=1)).isoformat(),
                             "future": (now + timedelta(days=1)).isoformat(),
                             "invalid": "not-a-date", "naive": now.replace(tzinfo=None).isoformat()}[sampled_at]
    _serve_monthly(monkeypatch, payload)
    with pytest.raises(ValueError, match="timestamp"):
        traffic._load_external_traffic_monthly({"connection_id": "conn", "runtime_type": "fw_metrics",
            "collector_config": {"url": "http://127.0.0.1:9393", "timeout_seconds": 5}})


@pytest.mark.parametrize("failed", [False, True])
def test_source_switch_never_returns_previous_source_cache(monkeypatch, failed):
    from fwrouter_api.services import traffic
    owner = [{"connection_id": "one", "runtime_type": "fw_metrics", "collector_config": {"url": "http://127.0.0.1:9393"}}]
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: owner[0])
    monkeypatch.setattr(traffic, "get_live_probe_cache", lambda key, *, loader, **kw: loader())
    monkeypatch.setattr(traffic, "peek_live_probe_cache", lambda key: (0, _healthy_monthly()))
    def change(_previous):
        owner[0] = {"connection_id": "two", "runtime_type": "standard_http_v1", "collector_config": {"url": "http://127.0.0.1:9394"}}
        if failed: raise OSError("fixture offline")
        return _healthy_monthly()
    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", change)
    with pytest.raises(traffic.ExternalTrafficSourceUnavailable, match="selection changed"):
        traffic.get_external_traffic_monthly()


def _owner(connection_id: str = "fw-metrics") -> None:
    upsert_external_connection_record({
        "connection_id": connection_id,
        "system_id": connection_id,
        "label": "FW Metrics",
        "connection_type": "external_network_source",
        "runtime_type": "fw_metrics",
        "location": "host",
        "integration_mode": "http_poll",
        "refresh_mode": "interval",
        "enabled": True,
        "collector_config": {
            "url": "http://127.0.0.1:9393/api/v1/fwrouter/traffic",
            "interval_seconds": 30,
            "timeout_seconds": 5,
            "apply_traffic": True,
            "accounting_source": True,
        },
    })


def _seed_subject(subject_id: str = "lan-1") -> None:
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, stable_key, display_name,
               desired_mode, runtime_state, is_active)
               VALUES (?, 'lan', ?, ?, 'global', 'active', 1)""",
            (subject_id, subject_id, subject_id),
        )


def test_selected_external_owner_blocks_native_commit_without_fallback(monkeypatch, tmp_path) -> None:
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    assert get_traffic_accounting_state()["safe_for_watchdog_auto"] is False

    native = record_traffic_samples(
        [{"counter_key": "lan-1:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 100, "tx_bytes": 0}],
        collector="systemd_timer",
        dry_run=False,
    )
    assert native["ok"] is False
    assert native["error_code"] == "EXTERNAL_TRAFFIC_ACCOUNTING_OWNS_SOURCE"
    assert refresh_traffic_projection(collector="systemd_timer")["skipped"] is True
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM traffic_counter_snapshots").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_native_inventory_uses_effective_state_and_requires_every_client(monkeypatch, tmp_path):
    from fwrouter_api.services import native_traffic_export as native

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.subject_policy.build_global_preflight",
                        lambda **kw: pytest.fail("counter inventory must not probe host services"))
    _seed_subject("lan:one")
    _seed_subject("lan:two")
    with db_session() as connection:
        connection.execute("INSERT INTO subject_lan(subject_id, ip_address) VALUES ('lan:one', '192.0.2.1')")
    assert not native.native_traffic_bindings(include_clients=True)["complete"]
    with db_session() as connection:
        connection.execute("INSERT INTO subject_lan(subject_id, ip_address) VALUES ('lan:two', '2001:db8::1')")
    data = native.native_traffic_bindings(include_clients=True)
    assert data["complete"] and len(data["bindings"]) == 8
    assert len({row["address_digest"] for row in data["bindings"]}) == 2
    revisions = iter([1, 2])
    monkeypatch.setattr(native, "read_core_intent_revision", lambda db: next(revisions))
    assert not native.native_traffic_bindings(include_clients=True)["complete"]


def test_native_inventory_rejects_overlapping_or_irreversible_matchers(monkeypatch, tmp_path):
    from fwrouter_api.services import native_traffic_export as native

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    matcher = {"nft_expr": "ip saddr", "family": "ipv4", "value": "192.0.2.1",
               "values": ["192.0.2.2", "192.0.2.1"]}
    other = {"nft_expr": "ip saddr", "value": "192.0.2.2"}
    subjects = [{"subject_id": f"lan:{i}", "subject_type": "lan", "scoped_runtime": {"matcher": m}}
                for i, m in enumerate((matcher, other))]
    monkeypatch.setattr(native, "_active_subjects", lambda: subjects)
    assert not native.native_traffic_bindings()["complete"]
    other["value"] = "192.0.2.3"
    assert native.native_traffic_bindings()["complete"]
    for expression in ("ip6 saddr", "ether saddr", "ip daddr"):
        other["nft_expr"] = expression
        assert not native.native_traffic_bindings()["complete"]


def test_native_vpn_binding_retains_existing_watchdog_dataplane_classification(monkeypatch, tmp_path) -> None:
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import native_traffic_export
    from fwrouter_api.services.watchdog_traffic_signal import _watchdog_traffic_sample_kind

    monkeypatch.setattr(native_traffic_export, "read_core_intent_revision", lambda _connection: 7)
    monkeypatch.setattr(native_traffic_export, "list_subjects_with_effective_state", lambda **kwargs: [{
        "subject_id": "lan-1",
        "subject_type": "lan",
        "is_active": True,
        "scoped_runtime": {"matcher": {"nft_expr": "ip saddr", "value": "192.0.2.10", "family": "ipv4"}},
    }])
    exported = native_traffic_export.native_traffic_bindings()
    exported_sample = {
        "counter_key": next(item["counter_key"] for item in exported["bindings"] if item["path"] == "vpn" and item["direction"] == "tx"),
        "metadata": {"source": "nftables", "scope": "client"},
    }
    assert _watchdog_traffic_sample_kind(exported_sample) == "dataplane"


def test_external_owner_snapshot_updates_baseline_but_not_legacy_monthly(monkeypatch, tmp_path) -> None:
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    sampled_at = datetime.now(timezone.utc).isoformat()

    result = record_traffic_samples(
        [{
            "counter_key": "cnt_lan_1_direct_rx",
            "subject_id": "lan-1",
            "path": "direct",
            "rx_bytes": 456,
            "tx_bytes": 0,
            "metadata": {"sampled_at": sampled_at, "accounting_epoch": "snapshot-1"},
        }],
        collector="external_connection:fw-metrics",
        dry_run=False,
        _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY,
    )
    assert result["ok"] is True
    assert result["processed_count"] == 1
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT rx_bytes, metadata_json FROM traffic_counter_snapshots WHERE counter_key = ?",
            ("cnt_lan_1_direct_rx",),
        ).fetchone()
        assert snapshot["rx_bytes"] == 456
        assert json.loads(snapshot["metadata_json"])["accounting_source"] == "external"
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_selected_monthly_source_does_not_fall_back_to_legacy_rows(monkeypatch, tmp_path) -> None:
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO traffic_monthly (subject_id, period_month, direct_rx_bytes, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            ("lan-1", "2026-12", 9999),
        )

    import fwrouter_api.services.traffic as traffic

    called_owner_ids = []
    offline = OSError("offline")

    def fail_load(owner):
        called_owner_ids.append(owner["connection_id"])
        raise offline

    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", fail_load)
    try:
        list_monthly_traffic()
    except ExternalTrafficSourceUnavailable as exc:
        assert exc.__cause__ is offline
    else:
        raise AssertionError("selected source must not fall back to legacy monthly rows")
    assert called_owner_ids == ["fw-metrics"]


def test_accounting_snapshot_rejects_foreign_counter_bindings(monkeypatch) -> None:
    from fwrouter_api.services import external_collectors
    from fwrouter_api.services import native_traffic_export

    monkeypatch.setattr(native_traffic_export, "native_traffic_bindings", lambda *, include_clients: {
        "client_counters": {} if include_clients else None,
        "complete": True,
        "inventory_revision": 7,
        "bindings": [{"counter_key": "cnt_lan_1_direct_rx", "subject_id": "lan-1", "path": "direct", "direction": "rx"}],
    })
    system = {"runtime_type": "fw_metrics",
              "collector_config": {"url": "http://127.0.0.1:9393/api/v1/fwrouter/traffic", "interval_seconds": 30}}
    payload = {
        "schema_version": 1,
        "source": "fw_metrics",
        "snapshot_id": "s1",
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "inventory_revision": 7,
        "source_complete": True,
        "status": "ok",
        "traffic_samples": [
            {"counter_key": "cnt_foreign_vpn_rx", "subject_id": "foreign", "path": "vpn", "rx_bytes": 1, "tx_bytes": 0},
        ],
    }
    with pytest.raises(ValueError, match="invalid counter identity"):
        external_collectors._validate_accounting_snapshot(system, payload)


def test_hidden_accounting_owner_remains_in_collector_schedule(monkeypatch, tmp_path) -> None:
    import json
    from fwrouter_api.services.external_collectors import _load_interval_external_systems
    from fwrouter_api.services.ui_display_settings import UI_DISPLAY_SETTINGS_KEY

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _owner()
    with db_session() as connection:
        connection.execute("INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                           (UI_DISPLAY_SETTINGS_KEY, json.dumps({"system_visibility": {"fw-metrics": False}})))
    selected = _load_interval_external_systems()
    assert [item["connection_id"] for item in selected] == ["fw-metrics"]


def test_accounting_snapshot_reader_uses_bounded_two_mib_response_limit(monkeypatch) -> None:
    from fwrouter_api.services import external_collectors
    observed = []

    def read(url, *, timeout, limit):
        observed.append((url, timeout, limit))
        return b"{}"

    monkeypatch.setattr(external_collectors, "read_metrics_response", read)
    assert external_collectors._read_local_accounting_json("http://127.0.0.1/test", 5) == {}
    assert observed == [("http://127.0.0.1/test", 5, 2 * 1024 * 1024)]


def test_ui_traffic_maps_expose_unavailable_external_source(monkeypatch, tmp_path) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import initialize_database
    from fwrouter_api.services import ui_state_common
    from fwrouter_api.services.traffic import ExternalTrafficSourceUnavailable

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(ui_state_common, "get_external_traffic_accounting_owner", lambda: {"connection_id": "owner"})
    monkeypatch.setattr(ui_state_common, "get_external_traffic_monthly",
                        lambda: (_ for _ in ()).throw(ExternalTrafficSourceUnavailable("offline")))
    _total, _month, breakdown = ui_state_common._load_traffic_maps()
    meta = ui_state_common._traffic_source_meta(breakdown)
    assert meta["traffic_available"] is False
    assert meta["traffic_state"] == "unavailable"


def test_native_export_routes_serialize_flat_data(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from fwrouter_api.routes import traffic as routes
    from fwrouter_api.services import native_traffic_export

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(native_traffic_export, "read_core_intent_revision", lambda _db: 7)
    monkeypatch.setattr(native_traffic_export, "list_subjects_with_effective_state", lambda **kwargs: [{
        "subject_id": "lan:fixture", "subject_type": "lan", "is_active": True,
        "scoped_runtime": {"matcher": {"nft_expr": "ip saddr", "value": "192.0.2.10", "family": "ipv4"}},
    }])
    monkeypatch.setattr(native_traffic_export, "list_subjects", lambda **kwargs: [])
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v2")
    with TestClient(app) as client:
        bindings = client.get("/api/v2/traffic/native-bindings").json()
        xray = client.get("/api/v2/traffic/native-xray").json()
    assert bindings["data"]["schema_version"] == 1
    assert len(bindings["data"]["bindings"]) == 4
    assert bindings["data"]["client_counters"] == {}
    monkeypatch.setattr(native_traffic_export, "active_client_counters", lambda subjects: None)
    assert native_traffic_export.native_traffic_bindings(include_clients=True)["complete"] is False
    assert all(row["counter_key"].startswith("nft:counter:cnt_") for row in bindings["data"]["bindings"])
    assert xray["data"]["enabled"] is False
    assert xray["data"]["complete"] is True
    assert xray["data"]["inventory_revision"] == 7


def test_ui_unknown_metrics_stay_null_but_observed_zero_is_available():
    from fwrouter_api.services.ui_state_common import _panel_traffic_metrics

    settings = {"subject_traffic_preferences": {"lan:1": ["direct_rx_bytes", "vpn_rx_bytes"]}}
    metrics = _panel_traffic_metrics("lan:1", {"direct_rx_bytes": 0, "vpn_rx_bytes": None}, settings,
                                    source_meta={"traffic_source": "custom", "traffic_state": "available"})
    assert metrics[0]["bytes"] == 0 and metrics[0]["available"] is True
    assert metrics[1]["bytes"] is None and metrics[1]["available"] is False
    missing = _panel_traffic_metrics("lan:1", {}, settings,
                                    source_meta={"traffic_source": "custom", "traffic_state": "unavailable"})
    assert all(item["bytes"] is None and item["available"] is False for item in missing)


def test_counter_epoch_reset_is_distinct_from_snapshot_identity(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    now = datetime.now(timezone.utc)
    results = []
    for i, (raw, epoch) in enumerate([(100, "counter-A"), (110, "counter-A"), (3, "counter-B")]):
        results.append(record_traffic_samples([{
            "counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": raw, "tx_bytes": 0,
            "metadata": {"sampled_at": (now + timedelta(seconds=i)).isoformat(), "counter_epoch": epoch,
                         "accounting_epoch": f"snapshot-{i}"},
        }], collector="external_connection:fw-metrics", dry_run=False,
            _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY))
    assert all(item["ok"] for item in results)
    assert results[1]["total_rx_delta"] == 10
    assert results[2]["total_rx_delta"] == 3
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_concurrent_accounting_owner_claims_have_one_winner(monkeypatch, tmp_path):
    from threading import Barrier, Thread
    from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    gate = Barrier(2)
    results = []
    def claim(name):
        try:
            gate.wait(timeout=3)
            _owner(name)
            results.append("ok")
        except ExternalConnectionValidationError as exc:
            results.append(exc.code)
        except Exception as exc:
            results.append(type(exc).__name__)
    threads = [Thread(target=claim, args=(f"owner-{i}",)) for i in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(timeout=5)
    assert not any(thread.is_alive() for thread in threads)
    assert sorted(results) == ["TRAFFIC_ACCOUNTING_OWNER_CONFLICT", "ok"]


def test_accounting_urls_are_rejected_before_fetch(monkeypatch):
    import pytest
    from fwrouter_api.services import external_collectors

    def no_fetch(*args, **kwargs):
        raise AssertionError("Invalid accounting URL reached HTTP opener")
    monkeypatch.setattr(external_collectors, "read_metrics_response", no_fetch)
    for url in ("http://192.0.2.1/counters", "https://127.0.0.1/counters", "http://user:secret@127.0.0.1/counters",
                "http://localhost/counters", "http://127.0.0.1/counters?query=1", "http://127.0.0.1/counters#fragment"):
        with pytest.raises(ValueError, match="loopback"):
            external_collectors._read_local_accounting_json(url, 5)


def test_owner_heartbeat_does_not_make_old_source_snapshots_authoritative(monkeypatch, tmp_path):
    from fwrouter_api.services.external_connections_registry import get_external_connection, mark_external_connection_seen

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    mark_external_connection_seen("fw-metrics")
    assert get_traffic_accounting_state()["safe_for_watchdog_auto"] is False
    result = record_traffic_samples([{
        "counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 1, "tx_bytes": 0,
        "metadata": {"sampled_at": datetime.now(timezone.utc).isoformat(), "counter_epoch": "counter-A"},
    }], collector="external_connection:fw-metrics", dry_run=False,
        _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert result["ok"]
    assert get_traffic_accounting_state()["safe_for_watchdog_auto"] is True
    owner = get_external_connection("fw-metrics")
    owner["collector_config"]["url"] = "http://127.0.0.1:9394"
    upsert_external_connection_record(owner)
    assert get_traffic_accounting_state()["safe_for_watchdog_auto"] is False


def test_source_switch_seeds_baseline_even_when_counter_epoch_matches(monkeypatch, tmp_path):
    from fwrouter_api.services.external_connections_registry import get_external_connection

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    now = datetime.now(timezone.utc)
    def ingest(raw, when):
        return record_traffic_samples([{
            "counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": raw, "tx_bytes": 0,
            "metadata": {"sampled_at": when.isoformat(), "counter_epoch": "non-global-epoch"},
        }], collector="external_connection:fw-metrics", dry_run=False,
            _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert ingest(100, now)["ok"]
    owner = get_external_connection("fw-metrics")
    owner["collector_config"]["url"] = "http://127.0.0.1:9394"
    upsert_external_connection_record(owner)
    changed = ingest(1000, now + timedelta(seconds=1))
    following = ingest(1007, now + timedelta(seconds=2))
    assert changed["ok"] and changed["total_rx_delta"] == 0
    assert changed["processed"][0]["delta_kind"] == "source_baseline_seeded"
    assert following["ok"] and following["total_rx_delta"] == 7
    assert get_traffic_accounting_state()["last_fresh_sample_at"] == (now + timedelta(seconds=2)).isoformat()


def test_first_external_xray_snapshot_does_not_invent_current_activity(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("xray:fixture")
    _owner()
    result = record_traffic_samples([{
        "counter_key": "xray:subject:xray:fixture", "subject_id": "xray:fixture", "path": "vpn", "rx_bytes": 9000, "tx_bytes": 12000,
        "metadata": {"source": "xray_api", "sampled_at": datetime.now(timezone.utc).isoformat(), "counter_epoch": "proc-A"},
    }], collector="external_connection:fw-metrics", dry_run=False,
        _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert result["ok"]
    assert result["total_rx_delta"] == 0 and result["total_tx_delta"] == 0


def test_inflight_collector_rejects_changed_or_removed_owner(monkeypatch, tmp_path):
    from fwrouter_api.services import external_collectors
    from fwrouter_api.services.external_connections_registry import get_external_connection, delete_external_connection_record

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    for change in ("url", "runtime", "disabled", "deleted"):
        delete_external_connection_record("fw-metrics")
        _owner()
        def fetched(*args, **kwargs):
            previous = get_external_connection("fw-metrics")
            if change == "deleted":
                delete_external_connection_record("fw-metrics")
            else:
                if change == "url": previous["collector_config"]["url"] = "http://127.0.0.1:9394"
                elif change == "runtime": previous["runtime_type"] = "standard_http_v1"
                else:
                    previous["enabled"] = False
                    previous["collector_config"]["accounting_source"] = False
                upsert_external_connection_record(previous)
            return {"traffic_samples": [{"counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 100, "tx_bytes": 0}]}
        monkeypatch.setattr(external_collectors, "_read_local_accounting_json", fetched)
        result = external_collectors.run_external_connection_collector("fw-metrics", dry_run=False)
        assert result["ok"] is False and result["error_code"] == "TRAFFIC_ACCOUNTING_SOURCE_CHANGED"
        with db_session() as connection:
            assert connection.execute("SELECT COUNT(*) FROM traffic_counter_snapshots").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_ui_source_switch_does_not_cache_one_source_under_another(monkeypatch):
    from fwrouter_api.services import ui_state_common as ui

    owner = [{"connection_id": "source-a", "runtime_type": "standard_http_v1", "collector_config": {}}]
    monkeypatch.setattr(ui, "get_external_traffic_accounting_owner", lambda: owner[0])
    monkeypatch.setattr(ui, "_load_traffic_maps", lambda: ({"which": owner[0]["connection_id"]}, {}, {}))
    cached = {}
    def interrupted_cache(key, *, ttl_seconds, loader):
        owner[0] = {"connection_id": "source-b", "runtime_type": "standard_http_v1", "collector_config": {}}
        result = loader()
        cached[key] = result
        return result
    monkeypatch.setattr(ui, "get_live_probe_cache", interrupted_cache)
    result = ui._traffic_maps()
    assert result[0] == {}
    assert ui._traffic_source_meta(result[2])["traffic_state"] == "unavailable"
    assert not cached
    owner[0] = {"connection_id": "source-a", "runtime_type": "standard_http_v1", "collector_config": {}}
    monkeypatch.setattr(ui, "get_live_probe_cache", lambda key, *, ttl_seconds, loader: loader())
    assert ui._traffic_maps()[0] == {"which": "source-a"}


@pytest.mark.parametrize("switch", [False, True])
def test_monthly_endpoint_binds_rows_and_provenance_to_one_source(monkeypatch, switch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from fwrouter_api.routes import traffic as routes

    owner = [{"connection_id": "source-a", "runtime_type": "standard_http_v1", "collector_config": {}}]
    calls = []
    monkeypatch.setattr(routes, "get_external_traffic_accounting_owner", lambda: owner[0])
    def monthly():
        calls.append("one snapshot")
        if switch: owner[0] = {"connection_id": "source-b", "runtime_type": "standard_http_v1", "collector_config": {}}
        return {"source": "source-a", "source_state": "available", "accounting_epoch": "epoch-a",
                "traffic_monthly": [{"subject_id": "lan:1", "period_month": "2026-12", "total_direct_bytes": 42}]}
    monkeypatch.setattr(routes, "get_external_traffic_monthly", monthly)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v2")
    with TestClient(app) as client:
        result = client.get("/api/v2/traffic/monthly").json()
    assert len(calls) == 1
    if switch:
        assert result["ok"] is False and result["data"]["traffic_monthly"] == []
        assert result["data"]["source_state"] == "unavailable"
    else:
        assert result["ok"] is True
        assert result["data"]["source"] == "source-a"
        assert result["data"]["accounting_epoch"] == "epoch-a"
        assert result["data"]["traffic_monthly"][0]["total_direct_bytes"] == 42


def test_watchdog_safety_rechecks_owner_after_reading_snapshot(monkeypatch, tmp_path):
    from copy import deepcopy
    from fwrouter_api.services import traffic
    from fwrouter_api.services.external_connections_registry import get_external_connection

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    result = record_traffic_samples([{
        "counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 1, "tx_bytes": 0,
        "metadata": {"sampled_at": datetime.now(timezone.utc).isoformat(), "counter_epoch": "counter-A"},
    }], collector="external_connection:fw-metrics", dry_run=False,
        _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert result["ok"]
    old = get_external_connection("fw-metrics")
    changed = deepcopy(old)
    changed["collector_config"]["url"] = "http://127.0.0.1:9394"
    versions = iter([old, changed])
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: next(versions))
    state = get_traffic_accounting_state()
    assert state["source_changed"] is True
    assert state["safe_for_watchdog_auto"] is False
    assert state["default_use_script"] is False


def test_return_to_native_seeds_baseline_and_requires_native_freshness(monkeypatch, tmp_path):
    from fwrouter_api.services.external_connections_registry import get_external_connection

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    sample = {"counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 100, "tx_bytes": 0,
              "metadata": {"sampled_at": datetime.now(timezone.utc).isoformat(), "counter_epoch": "counter-A"}}
    assert record_traffic_samples([sample], collector="external_connection:fw-metrics", dry_run=False,
                                 _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)["ok"]
    owner = get_external_connection("fw-metrics")
    owner["collector_config"]["accounting_source"] = False
    upsert_external_connection_record(owner)
    assert get_traffic_accounting_state()["safe_for_watchdog_auto"] is False
    sample["rx_bytes"] = 200
    first = record_traffic_samples([sample], collector="systemd_timer", dry_run=False)
    sample["rx_bytes"] = 207
    next_sample = record_traffic_samples([sample], collector="systemd_timer", dry_run=False)
    assert first["ok"] and first["total_rx_delta"] == 0
    assert next_sample["ok"] and next_sample["total_rx_delta"] == 7
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly WHERE subject_id='lan-1'").fetchone()[0] == 0


def test_new_source_seeds_older_fresh_sample_but_same_source_replay_is_rejected(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    sample = {"counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 50, "tx_bytes": 0,
              "metadata": {"counter_epoch": "epoch-A"}}
    assert record_traffic_samples([sample], collector="systemd_timer", dry_run=False)["ok"]
    with db_session() as connection:
        previous = datetime.fromisoformat(connection.execute("SELECT collected_at FROM traffic_counter_snapshots").fetchone()[0])
    _owner()
    older_fresh = previous - timedelta(seconds=30)
    sample["metadata"]["sampled_at"] = older_fresh.isoformat()
    sample["rx_bytes"] = 80
    switched = record_traffic_samples([sample], collector="external_connection:fw-metrics", dry_run=False,
                                     _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert switched["ok"] and switched["total_rx_delta"] == 0
    replay = record_traffic_samples([sample], collector="external_connection:fw-metrics", dry_run=False,
                                   _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert replay["ok"] is False and replay["processed_count"] == 0
    sample["metadata"]["sampled_at"] = (older_fresh + timedelta(seconds=1)).isoformat()
    sample["rx_bytes"] = 87
    following = record_traffic_samples([sample], collector="external_connection:fw-metrics", dry_run=False,
                                      _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert following["ok"] and following["total_rx_delta"] == 7


def test_selected_owner_batch_is_atomic_on_stale_counter_or_removed_subject(monkeypatch, tmp_path):
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _seed_subject("lan-2")
    _owner()
    now = datetime.now(timezone.utc)
    def sample(subject, raw, when):
        return {"counter_key": "fixture:" + subject, "subject_id": subject, "path": "direct", "rx_bytes": raw, "tx_bytes": 0,
                "metadata": {"sampled_at": when.isoformat(), "counter_epoch": "epoch-A"}}
    def ingest(rows):
        return record_traffic_samples(rows, collector="external_connection:fw-metrics", dry_run=False,
                                      _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert ingest([sample("lan-1", 100, now), sample("lan-2", 100, now)])["ok"]
    stale = ingest([sample("lan-1", 150, now + timedelta(seconds=1)), sample("lan-2", 150, now)])
    assert stale["ok"] is False and stale["processed_count"] == 0
    missing = ingest([sample("lan-1", 150, now + timedelta(seconds=2)), sample("removed", 150, now + timedelta(seconds=2))])
    assert missing["ok"] is False and missing["processed_count"] == 0
    with db_session() as connection:
        assert [row[0] for row in connection.execute("SELECT rx_bytes FROM traffic_counter_snapshots ORDER BY counter_key")] == [100, 100]
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_selected_owner_rejects_changed_inventory_revision_before_writes(monkeypatch, tmp_path):
    from fwrouter_api.services.core_intent import read_core_intent_revision
    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    with db_session() as connection:
        changed_revision = read_core_intent_revision(connection) + 1
    result = record_traffic_samples([{
        "counter_key": "fixture:direct", "subject_id": "lan-1", "path": "direct", "rx_bytes": 100, "tx_bytes": 0,
        "metadata": {"sampled_at": datetime.now(timezone.utc).isoformat(), "counter_epoch": "epoch-A", "inventory_revision": changed_revision},
    }], collector="external_connection:fw-metrics", dry_run=False,
        _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert result["ok"] is False and result["error_code"] == "TRAFFIC_INVENTORY_CHANGED"
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM traffic_counter_snapshots").fetchone()[0] == 0


def test_native_aggregate_missing_member_stays_zero_while_external_stays_unknown():
    from fwrouter_api.services.ui_state_common import _sum_month_breakdowns, _panel_traffic_metrics

    native = {"one": {"vpn_rx_bytes": 5}}
    assert _sum_month_breakdowns(["one", "missing"], native)["vpn_rx_bytes"] == 5
    assert _sum_month_breakdowns([], native)["vpn_rx_bytes"] == 0
    external = {**native, "_traffic_source_meta": {"traffic_source": "fwrouter", "traffic_external": True, "traffic_state": "available"}}
    assert _sum_month_breakdowns(["one", "missing"], external)["vpn_rx_bytes"] is None
    assert _sum_month_breakdowns(["one"], external)["vpn_rx_bytes"] == 5
    native_panel = _panel_traffic_metrics("missing", {}, {}, source_meta={"traffic_source": "fwrouter", "traffic_state": "available"})
    assert all(item["bytes"] == 0 and item["available"] is True for item in native_panel)
    external_panel = _panel_traffic_metrics("missing", {}, {}, source_meta=external["_traffic_source_meta"])
    assert all(item["bytes"] is None and item["available"] is False for item in external_panel)


def test_subject_deactivated_after_validation_is_not_reactivated_by_metrics(monkeypatch, tmp_path):
    from fwrouter_api.services import native_traffic_export, external_collectors
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.external_connections_registry import get_external_connection

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject()
    _owner()
    with db_session() as connection:
        revision = read_core_intent_revision(connection)
    key = "nft:counter:cnt_fixture_direct_rx"
    monkeypatch.setattr(native_traffic_export, "native_traffic_bindings", lambda *, include_clients: {
        "client_counters": {} if include_clients else None,
        "complete": True, "inventory_revision": revision, "bindings": [
            {"counter_key": key, "subject_id": "lan-1", "path": "direct", "direction": "rx"}]})
    payload = {"schema_version": 1, "source": "fw_metrics", "snapshot_id": "fixture", "inventory_revision": revision,
               "sampled_at": datetime.now(timezone.utc).isoformat(), "source_complete": True, "status": "ok",
               "traffic_samples": [{"counter_key": key, "subject_id": "lan-1", "path": "direct", "rx_bytes": 100, "tx_bytes": 0,
                                    "metadata": {"counter_epoch": "epoch-A"}}]}
    validated = external_collectors._validate_accounting_snapshot(get_external_connection("fw-metrics"), payload)
    with db_session() as connection:
        connection.execute("UPDATE subjects SET is_active=0 WHERE subject_id='lan-1'")
        assert read_core_intent_revision(connection) == revision
    result = record_traffic_samples(validated, collector="external_connection:fw-metrics", dry_run=False,
                                   _accounting_owner_capability=_EXTERNAL_ACCOUNTING_CAPABILITY)
    assert result["ok"] is False and result["error_code"] == "TRAFFIC_SUBJECT_INVENTORY_CHANGED"
    with db_session() as connection:
        subject = connection.execute("SELECT is_active,last_seen_at,last_traffic_at FROM subjects WHERE subject_id='lan-1'").fetchone()
        assert tuple(subject) == (0, None, None)
        assert connection.execute("SELECT COUNT(*) FROM traffic_counter_snapshots").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM traffic_monthly").fetchone()[0] == 0


def test_xray_lazy_pairs_and_partial_reads_preserve_existing_baselines(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fwrouter_api.services import native_traffic_export as native, xray_native_export as reader

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _owner()
    names = ("active", "idle")
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
               stable_key, display_name, desired_mode, runtime_state, is_active)
               VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, ?, 'enabled', 'active', 1)""",
            [(f"xray:{name}", name, name) for name in names],
        )
    policy = {"statsUserUplink": True, "statsUserDownlink": True}
    config = {"policy": {"levels": {"0": policy}}, "inbounds": [
        {"protocol": "vless", "settings": {"clients": [{"email": n, "id": n} for n in names]}},
    ]}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(reader, "CONFIG_PATH", path)
    epochs = [b"2026-01-01T00:00:00Z"] * 2
    counters = [{"name": "user>>>active>>>traffic>>>uplink", "value": 20},
                {"name": "user>>>active>>>traffic>>>downlink", "value": 10}]

    def command(argv, **kwargs):
        if argv[1] == "inspect":
            epochs.reverse()
            return epochs[0]
        return json.dumps({"stat": counters} if counters else {}).encode()

    def run(*args, **kwargs):
        return SimpleNamespace(ok=True, stdout=json.dumps(reader._read_runtime()))

    def snapshot(*args, **kwargs):
        revision = native.native_traffic_bindings()["inventory_revision"]
        exported = native.native_xray_traffic(inventory_revision=revision)
        return {**exported, "source": "fw_metrics", "status": "ok", "source_complete": exported["complete"],
                "snapshot_id": "fixture", "sampled_at": exported["collected_at"]}

    monkeypatch.setattr(reader, "_command_output", command)
    monkeypatch.setattr(native, "DEFAULT_SCRIPT_RUNNER", SimpleNamespace(run=run))
    monkeypatch.setattr(external_collectors, "_read_local_accounting_json", snapshot)

    def collect():
        return external_collectors.run_external_connection_collector("fw-metrics", dry_run=False)

    def baselines():
        with db_session() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT subject_id, rx_bytes, tx_bytes, collected_at FROM traffic_counter_snapshots ORDER BY subject_id"
            )]

    assert collect()["ok"]
    first = baselines()
    assert [row[:3] for row in first] == [("xray:active", 10, 20), ("xray:idle", 0, 0)]
    counters.pop()
    assert collect()["error_code"] == "EXTERNAL_ACCOUNTING_SNAPSHOT_INVALID"
    assert baselines() == first
    counters.clear()
    assert not collect()["ok"]  # Previously registered counters cannot disappear within the same epoch.
    assert baselines() == first
    epochs[0] = b"2026-01-02T00:00:00Z"
    assert not reader._read_runtime()["complete"]  # Restart during a read.
    epochs[:] = [b"2026-01-02T00:00:00Z"] * 2
    assert collect()["ok"]
    assert [row[1:3] for row in baselines()] == [(0, 0), (0, 0)]
    policy["statsUserDownlink"] = False
    path.write_text(json.dumps(config))
    assert not reader._read_runtime()["complete"]


def test_xray_reader_uses_canonical_binding_and_read_only_fixed_commands(monkeypatch, tmp_path):
    from fwrouter_api.services import xray_native_export as reader

    config = tmp_path / "xray-fixture.json"
    config.write_text(json.dumps({"api": {"tag": "control"}, "inbounds": [
        {"tag": "control", "listen": "127.0.0.1", "port": 10085},
        {"protocol": "vless", "settings": {"clients": [{"email": "fixture@example.test", "id": "fixture-credential",
          "fwrouterBinding": {"subject_id": "client:stable"}}]}},
    ]}))
    monkeypatch.setattr(reader, "CONFIG_PATH", config)
    monkeypatch.setattr(reader, "CONTAINER_NAME", "fwrouter-fixture")
    calls = []
    def command(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "inspect":
            return b"2026-01-01T00:00:00Z\n"
        return json.dumps({"stat": counters}).encode()

    counters = [
        {"name": "user>>>fixture@example.test>>>traffic>>>downlink", "value": 12},
        {"name": "user>>>fixture@example.test>>>traffic>>>uplink", "value": 7},
    ]
    monkeypatch.setattr(reader, "_command_output", command)
    result = reader._read_runtime()
    assert result["complete"] is True
    assert result["traffic_samples"] == [{"counter_key": "xray:subject:client:stable", "subject_id": "client:stable",
           "path": "vpn", "rx_bytes": 12, "tx_bytes": 7, "counter_epoch": "2026-01-01T00:00:00Z"}]
    assert [argv[1] for argv in calls] == ["inspect", "exec", "inspect"]
    assert calls[1][2:6] == ["fwrouter-fixture", "xray", "api", "statsquery"]
    assert "--reset=false" in calls[1]
    assert "fixture-credential" not in json.dumps(result)
    assert "fixture@example.test" not in json.dumps(result)
    counters.append({"name": "user>>>other>>>traffic>>>uplink", "value": 2})
    assert not reader._read_runtime()["complete"]
    counters.pop()
    del counters[1]["value"]
    assert reader._read_runtime()["traffic_samples"][0]["tx_bytes"] == 0
    counters.pop()
    missing = reader._read_runtime()
    assert missing["complete"] is False and missing["traffic_samples"] == []
    monkeypatch.setattr(reader, "MAX_OUTPUT_BYTES", 16)
    assert reader._read_runtime()["complete"] is False


@pytest.mark.parametrize("field,value", [
    ("runtime_type", "missing_adapter"), ("url", "http://192.0.2.1"),
    ("url", "http://127.0.0.1:9393/other"), ("url", "http://127.0.0.1:99999"),
    ("timeout_seconds", 6), ("timeout_seconds", 0), ("timeout_seconds", True),
])
def test_accounting_owner_rejects_unreadable_configuration_before_save(field, value):
    from fwrouter_api.services.external_connections_registry import get_external_connection
    from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

    _owner()
    existing = get_external_connection("fw-metrics")
    if field == "runtime_type":
        existing[field] = value
    else:
        existing["collector_config"][field] = value
    with pytest.raises(ExternalConnectionValidationError, match=".+"):
        upsert_external_connection_record(existing)
    saved = get_external_connection("fw-metrics")
    assert saved["runtime_type"] == "fw_metrics"
    assert saved["collector_config"]["timeout_seconds"] == 5
    assert saved["collector_config"]["url"] == "http://127.0.0.1:9393/api/v1/fwrouter/traffic"


def test_rejected_nonowner_does_not_report_success_or_heartbeat(monkeypatch):
    from fwrouter_api.jobs.extended_handlers import _compact_traffic_result
    from fwrouter_api.services import external_connections_registry

    _owner()
    other = _connection()
    other["collector_config"]["apply_traffic"] = True
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _: other)
    monkeypatch.setattr(external_collectors, "_run_command_json", lambda *a, **k: {"traffic_samples": [{}]})
    seen = []
    monkeypatch.setattr(external_connections_registry, "mark_external_connection_seen", seen.append)
    result = external_collectors.run_external_connection_collector("mesh-test", dry_run=False)
    assert not result["ok"] and not seen
    assert result["traffic_result"]["error_code"] == "EXTERNAL_TRAFFIC_ACCOUNTING_OWNS_SOURCE"
    skipped = _compact_traffic_result(refresh_traffic_projection())
    assert skipped["skipped"] and skipped["reason"] == "external_accounting_source_owns_traffic"


def test_monthly_stale_fallback_is_bounded_and_never_renews_on_failure(monkeypatch):
    from types import SimpleNamespace
    from fwrouter_api.services import traffic, live_probe_cache

    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(traffic, "time", clock)
    monkeypatch.setattr(live_probe_cache, "monotonic", clock.monotonic)
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: {"connection_id": "a"})
    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", lambda _: {"source_state": "available"})
    assert traffic.get_external_traffic_monthly()["source_state"] == "available"

    def offline(_):
        raise OSError("offline")

    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", offline)
    now[0] += 16
    assert traffic.get_external_traffic_monthly()["source_state"] == "stale"
    with pytest.raises(ExternalTrafficSourceUnavailable):
        traffic.get_external_traffic_monthly(allow_stale=False)
    now[0] += 105
    with pytest.raises(ExternalTrafficSourceUnavailable):
        traffic.get_external_traffic_monthly()


def test_monthly_totals_are_independent_across_subjects_and_months(monkeypatch):
    from fwrouter_api.services import ui_state_common as ui

    monkeypatch.setattr(ui, "get_external_traffic_accounting_owner", lambda: {"connection_id": "a"})
    monkeypatch.setattr(ui, "_month_key", lambda: "2026-12")
    complete = {"subject_id": "one", "period_month": "2026-12", "total_vpn_bytes": 4,
                "total_direct_bytes": 0, "total_blocked_bytes": 0}
    rows = [complete, {**complete, "subject_id": "two", "period_month": "2026-11"},
            {"subject_id": "one", "period_month": "2026-11"},
            {"subject_id": "three", "period_month": "2026-12", "vpn_rx_bytes": 0}]
    monkeypatch.setattr(ui, "get_external_traffic_monthly", lambda: {"traffic_monthly": rows})
    maps = ui._load_traffic_maps()

    def project(subject_id):
        item = {"subject_id": subject_id}
        ui._populate_traffic(item, {}, *maps)
        return item

    assert project("one")["traffic_month_bytes"] == 4 and project("one")["traffic_total_bytes"] is None
    assert project("two")["traffic_month_bytes"] is None and project("two")["traffic_total_bytes"] == 4
    assert project("three")["traffic_month"]["vpn_rx_bytes"] == 0
    assert project("missing")["traffic_month_bytes"] is None
    rows.clear()
    maps = ui._load_traffic_maps()
    assert project("one")["traffic_total_bytes"] is None and not project("one")["traffic_available"]


@pytest.mark.parametrize("count", [500, 501])
def test_native_inventory_pages_do_not_drop_boundary_subjects(count, monkeypatch):
    from fwrouter_api.services import native_traffic_export as native

    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
               stable_key, display_name, desired_mode, runtime_state, is_active)
               VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, ?, 'enabled', 'active', 1)""",
            [(f"xray:{i:04d}", f"id-{i}", f"client {i}") for i in range(count)],
        )
    assert native.active_xray_subject_ids() == {f"xray:{i:04d}" for i in range(count)}
    subjects = [{"subject_id": f"lan-{i:04d}", "subject_type": "lan",
                 "scoped_runtime": {"matcher": {"nft_expr": "ip saddr", "value": f"10.0.{i // 256}.{i % 256}"}}}
                for i in range(count)]

    def page(*, after_subject_id, limit, **kwargs):
        return [s for s in subjects if s["subject_id"] > after_subject_id][:limit]

    monkeypatch.setattr(native, "list_subjects_with_effective_state", page)
    bindings = native.native_traffic_bindings()
    assert bindings["complete"] is True and len(bindings["bindings"]) == count * 4


def test_metrics_http_enforces_total_time_and_stream_size_without_network(monkeypatch):
    import asyncio
    from fwrouter_api.adapters import metrics

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def stream(self, *args, **kwargs):
            return self

        def raise_for_status(self):
            pass

        async def aiter_raw(self):
            yield b"1234"
            await asyncio.sleep(10)

    def fake_client(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return Response()

    monkeypatch.setattr("fwrouter_api.adapters.http_transport.httpx.AsyncClient", fake_client)
    with pytest.raises(ValueError, match="too large"):
        metrics.read_metrics_response("http://127.0.0.1/", timeout=1, limit=3)
    with pytest.raises(ValueError, match="time budget"):
        metrics.read_metrics_response("http://127.0.0.1/", timeout=0.01, limit=4)


def test_file_collector_enforces_byte_limit_before_decoding(monkeypatch, tmp_path):
    monkeypatch.setattr(external_collectors, "ALLOWED_FILE_ROOT", tmp_path)
    monkeypatch.setattr(external_collectors, "MAX_COLLECTOR_RESPONSE_BYTES", 12)
    path = tmp_path / "test.json"
    path.write_text('{"k":"ééé"}', encoding="utf-8")
    with pytest.raises(ValueError, match="too large"):
        external_collectors._read_file_json(str(path))


def test_xray_command_output_stops_at_bound_and_reaps_process(monkeypatch):
    from io import BytesIO
    from fwrouter_api.services import xray_native_export as reader

    class Process:
        stdout = BytesIO(b"0123456789")
        killed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    proc = Process()
    monkeypatch.setattr(reader.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(reader.select, "select", lambda *a: ([proc.stdout], [], []))
    monkeypatch.setattr(reader, "MAX_OUTPUT_BYTES", 4)
    with pytest.raises(ValueError, match="too large"):
        reader._command_output(["unused"], timeout=1)
    assert proc.killed and proc.stdout.tell() == 5


def test_new_owner_cadence_fits_watchdog_without_overriding_explicit_values():
    from fwrouter_api.services.ui_display_settings_common import _normalize_external_collector_config

    def interval(**config):
        return _normalize_external_collector_config(
            config, integration_mode="http_poll", refresh_mode="interval",
        )["interval_seconds"]

    assert interval(accounting_source=True) == 60
    assert interval(accounting_source=True, interval_seconds=90) == 90
    assert interval() == 300


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_metrics_version_is_an_exact_integer_at_all_boundaries(monkeypatch, tmp_path, version):
    from fwrouter_api.adapters import metrics
    from fwrouter_api.services import traffic, native_traffic_export

    descriptor = select_metrics_adapter("standard_http_v1")
    owner = {"runtime_type": descriptor["runtime_type"], "collector_config": {"url": "http://127.0.0.1"}}
    payload = {**_healthy_monthly(source=descriptor["source"]), "schema_version": version}
    monkeypatch.setattr(traffic, "read_metrics_response", lambda *a, **k: json.dumps(payload).encode())
    with pytest.raises(ValueError):
        traffic._load_external_traffic_monthly(owner)
    monkeypatch.setattr(native_traffic_export, "native_traffic_bindings", lambda: pytest.fail("late validation"))
    with pytest.raises(ValueError):
        external_collectors._validate_accounting_snapshot(owner, {**payload, "inventory_revision": 1})
    monkeypatch.setattr(metrics, "DESCRIPTOR_DIR", tmp_path)
    (tmp_path / "example.json").write_text(json.dumps({**descriptor, "schema_version": version}))
    with pytest.raises(MetricsAdapterError):
        discover_metrics_adapters()


@pytest.mark.parametrize("extra", [
    '"source":"shadow"', '"entrypoint":"private-value"', '"sqlite_path":"private-value"',
    '"url":"private-value"', '"capabilities":["write"]', '"schema_version":1',
])
def test_metrics_manifest_rejects_duplicate_and_unrecognized_fields(monkeypatch, tmp_path, extra):
    descriptor = select_metrics_adapter("standard_http_v1")
    monkeypatch.setattr("fwrouter_api.adapters.metrics.DESCRIPTOR_DIR", tmp_path)
    (tmp_path / "external.json").write_text("{" + extra + "," + json.dumps(descriptor)[1:])
    with pytest.raises(MetricsAdapterError) as error:
        discover_metrics_adapters()
    assert "private-value" not in str(error.value)


@pytest.mark.parametrize("raw", [b'{"source":"x","source":"y"}', b'{"a":[{"n":1,"n":2}]}',
                                 b'{"counter":NaN}', b'{"counter":Infinity}', b'{"counter":1e999}'])
def test_accounting_rejects_ambiguous_json_before_interpretation(monkeypatch, raw):
    monkeypatch.setattr(external_collectors, "read_metrics_response", lambda *a, **k: raw)
    with pytest.raises(ValueError):
        external_collectors._read_local_accounting_json("http://127.0.0.1/test", 5)


def test_external_producer_works_with_only_standalone_contract(monkeypatch, tmp_path):
    from urllib.parse import urlsplit
    from fixtures.independent_metrics import produce
    from fwrouter_api.adapters import metrics, metrics_contract
    from fwrouter_api.services import traffic, native_traffic_export

    bundle = produce(metrics_contract.parse_metrics_descriptor)
    (tmp_path / "meter.json").write_text(json.dumps(bundle["descriptor"]))
    monkeypatch.setattr(metrics, "DESCRIPTOR_DIR", tmp_path)
    owner = {"runtime_type": "meter_v1", "collector_config": {"url": "http://127.0.0.1:8080"}}
    calls = []

    def transport(url, *, timeout, limit):
        parsed = urlsplit(url)
        assert parsed.netloc == "127.0.0.1:8080"
        calls.append(parsed.path)
        raw = json.dumps(bundle[parsed.path]).encode()
        assert len(raw) <= limit and 0 < timeout <= 5
        return raw

    monkeypatch.setattr(traffic, "read_metrics_response", transport)
    monkeypatch.setattr(external_collectors, "read_metrics_response", transport)
    monkeypatch.setattr(native_traffic_export, "native_traffic_bindings", lambda *, include_clients: {
        "client_counters": {} if include_clients else None,
        "complete": True, "inventory_revision": 7, "bindings": [
            {"counter_key": "rx1", "subject_id": "sample-lan", "path": "direct", "direction": "rx"},
        ],
    })
    descriptor, origin, timeout = metrics.accounting_endpoint(owner["runtime_type"], owner["collector_config"])
    url = origin._replace(path=descriptor["snapshot_path"]).geturl()
    snapshot = external_collectors._read_local_accounting_json(url, timeout)
    samples = external_collectors._validate_accounting_snapshot(owner, snapshot)
    monthly = traffic._load_external_traffic_monthly(owner)
    assert calls == ["/meter/current", "/meter/months"]
    assert samples[0]["rx_bytes"] == monthly["traffic_monthly"][0]["direct_rx_bytes"] == 17
    assert monthly["traffic_monthly"][0]["vpn_rx_bytes"] is None
    for invalid in ("7", True, 7.5):
        with pytest.raises(ValueError, match="revision"):
            external_collectors._validate_accounting_snapshot(owner, {**snapshot, "inventory_revision": invalid})
    with pytest.raises(ValueError):
        external_collectors._validate_accounting_snapshot(owner, {**snapshot, "source": "other"})
    bundle["/meter/months"]["source"] = "other"
    with pytest.raises(ValueError):
        traffic._load_external_traffic_monthly(owner)


@pytest.mark.parametrize("change", ["disabled", "removed", "different_connection", "malformed_flag"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_unselected_accounting_adapter_is_not_contacted(monkeypatch, dry_run, change):
    record = {**_connection(), "integration_mode": "http_poll", "runtime_type": "standard_http_v1",
              "collector_config": {"url": "http://127.0.0.1", "accounting_source": True}}
    owner = dict(record)
    if change == "disabled":
        record["enabled"] = False
    elif change == "removed":
        owner = None
    elif change == "different_connection":
        owner["connection_id"] = "other"
    else:
        record["collector_config"]["accounting_source"] = "true"
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _: record)
    monkeypatch.setattr(external_collectors, "get_external_traffic_accounting_owner", lambda: owner)
    monkeypatch.setattr(external_collectors, "read_metrics_response", lambda *a, **k: pytest.fail("unexpected fetch"))
    result = external_collectors.run_external_connection_collector(record["connection_id"], dry_run=dry_run)
    assert result["error_code"] == "TRAFFIC_ACCOUNTING_SOURCE_CHANGED"


def test_invalid_adapter_response_preserves_public_error_and_typed_reason(monkeypatch):
    record = {**_connection(), "integration_mode": "http_poll", "runtime_type": "standard_http_v1",
              "collector_config": {"url": "http://127.0.0.1", "accounting_source": True}}
    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _: record)
    monkeypatch.setattr(external_collectors, "get_external_traffic_accounting_owner", lambda: record)
    monkeypatch.setattr(external_collectors, "write_technical_log", lambda **k: None)
    for raw, public, reason in [
        (b'{"id":1,"id":"private-value"}', "EXTERNAL_COLLECTOR_FAILED", "METRICS_DUPLICATE_FIELD"),
        (b'{"schema_version":true}', "EXTERNAL_ACCOUNTING_SNAPSHOT_INVALID", "METRICS_VERSION_UNSUPPORTED"),
    ]:
        monkeypatch.setattr(external_collectors, "read_metrics_response", lambda *a, **k: raw)
        result = external_collectors.run_external_connection_collector(record["connection_id"], dry_run=False)
        assert result["error_code"] == public and result["adapter_error_code"] == reason
        assert "private-value" not in str(result)


@pytest.mark.parametrize("when", ["before", "during"])
def test_accounting_owner_conflict_aborts_only_affected_collection(monkeypatch, when):
    from fwrouter_api.services.traffic import ExternalTrafficOwnerConflict

    record = {**_connection(), "integration_mode": "http_poll", "runtime_type": "standard_http_v1",
              "collector_config": {"url": "http://127.0.0.1", "accounting_source": True}}
    reads = []

    def owner():
        if reads or when == "before":
            raise ExternalTrafficOwnerConflict("multiple owners")
        return record

    monkeypatch.setattr(external_collectors, "get_external_connection", lambda _: record)
    monkeypatch.setattr(external_collectors, "get_external_traffic_accounting_owner", owner)
    monkeypatch.setattr(external_collectors, "read_metrics_response", lambda url, **k: reads.append(url) or b"{}")
    monkeypatch.setattr(external_collectors, "record_traffic_samples", lambda *a, **k: pytest.fail("unexpected write"))
    result = external_collectors.run_external_connection_collector(record["connection_id"], dry_run=False)
    assert result["error_code"] == "TRAFFIC_ACCOUNTING_OWNER_CONFLICT"
    assert len(reads) == (0 if when == "before" else 1)


@pytest.mark.parametrize("kwargs,code", [
    ({"version": True}, "ADAPTER_VERSION_UNSUPPORTED"),
    ({"version": 2}, "ADAPTER_VERSION_UNSUPPORTED"),
    ({"requires": ("write",)}, "ADAPTER_CAPABILITY_UNAVAILABLE"),
])
def test_metrics_selection_rejects_incompatible_consumers(kwargs, code):
    with pytest.raises(MetricsAdapterError) as error:
        select_metrics_adapter("standard_http_v1", **kwargs)
    assert error.value.code == code


def test_monthly_cache_cannot_survive_owner_removal(monkeypatch, tmp_path):
    from fwrouter_api.services import traffic
    from fwrouter_api.services.external_connections_registry import delete_external_connection_record

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    _owner()
    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", lambda owner: _healthy_monthly())
    assert traffic.get_external_traffic_monthly()["snapshot_id"] == "snapshot"
    assert delete_external_connection_record("fw-metrics")
    _owner()
    monkeypatch.setattr(traffic, "_load_external_traffic_monthly", lambda owner: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(ExternalTrafficSourceUnavailable):
        traffic.get_external_traffic_monthly()


def test_first_poll_after_boot_does_not_wait_a_full_interval(monkeypatch):
    monkeypatch.setattr(external_collectors, "_LAST_RUN_AT", {})
    monkeypatch.setattr(external_collectors, "_load_interval_external_systems", lambda: [_connection()])
    monkeypatch.setattr(external_collectors, "run_external_connection_collector", lambda *a, **k: {"ok": True})
    assert external_collectors.run_due_external_collectors_once(now=1) == [{"ok": True}]
    assert external_collectors.run_due_external_collectors_once(now=2) == []


def test_metrics_period_requires_explicit_capability():
    from fwrouter_api.adapters.metrics_contract import parse_metrics_descriptor

    descriptor = select_metrics_adapter("fw_metrics", requires=("period",))
    assert descriptor["period_path"] == "/api/v1/traffic/period"
    with pytest.raises(MetricsAdapterError):
        select_metrics_adapter("standard_http_v1", requires=("period",))
    custom = dict(descriptor, source="other", runtime_type="other", period_path="/other/report")
    assert parse_metrics_descriptor(json.dumps(custom).encode()) == custom
    with pytest.raises(MetricsAdapterError):
        parse_metrics_descriptor(json.dumps(dict(custom, period_path="//another-host")).encode())

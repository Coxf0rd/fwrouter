from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from fwrouter_api.services import external_source_observations
from fwrouter_api.services import diagnostics, reconcile, state_snapshot
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache, get_live_probe_cache
from fwrouter_api.services.reconcile import ReconcileResponse
from fwrouter_api.services.state_snapshot import StateSnapshot


def _projection_item(entity_type: str, entity_id: str, *, role: str | None = None) -> dict[str, object]:
    return {
        "entity": {"type": entity_type, "id": entity_id, "role": role},
        "intent": {"state": "enabled", "mode": "vpn", "target_id": "server-1"},
        "execution": {"state": "idle"},
        "observation": {
            "state": "running",
            "observed_at": "2026-09-05T00:00:00Z",
            "stale": False,
            "evidence": {"is_active": True},
        },
        "reconcile": {"state": "in_sync"},
        "projection": {"state": "healthy", "severity": "none"},
        "effective": {},
        "reason": {},
        "legacy": {"raw": {}},
    }


def test_forced_state_snapshot_bypasses_inner_readonly_mihomo_cache(monkeypatch) -> None:
    clear_live_probe_cache()
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('vpn', 'enabled', 'managed', 'running', 'clean')
               ON CONFLICT(module_name) DO UPDATE SET desired_state='enabled', lifecycle_mode='managed'"""
        )
    calls = []

    def health():
        value = SimpleNamespace(runtime_state="running", details={}, observation=len(calls) + 1)
        calls.append(value)
        return value

    monkeypatch.setattr(state_snapshot.mihomo_adapter_module, "DEFAULT_MIHOMO_ADAPTER", SimpleNamespace(health=health))
    first = StateSnapshot().mihomo_health_model()
    assert StateSnapshot().mihomo_health_model() is first
    forced = StateSnapshot(force_refresh=True).mihomo_health_model()
    assert forced is not first and forced.observation == 2
    assert len(calls) == 2


def test_live_probe_cache_reuses_value_and_force_refresh_bypasses() -> None:
    clear_live_probe_cache()
    calls = {"count": 0}

    def loader() -> dict[str, int]:
        calls["count"] += 1
        return {"count": calls["count"]}

    first = get_live_probe_cache("test.performance.force", ttl_seconds=60, loader=loader)
    second = get_live_probe_cache("test.performance.force", ttl_seconds=60, loader=loader)
    forced = get_live_probe_cache(
        "test.performance.force",
        ttl_seconds=60,
        loader=loader,
        force_refresh=True,
    )

    assert first == second
    assert forced == {"count": 2}
    assert calls["count"] == 2


def test_live_probe_cache_deduplicates_identical_inflight_requests() -> None:
    clear_live_probe_cache()
    calls = {"count": 0}
    barrier = threading.Barrier(2)
    results: list[dict[str, int]] = []

    def loader() -> dict[str, int]:
        calls["count"] += 1
        barrier.wait(timeout=2)
        time.sleep(0.05)
        return {"count": calls["count"]}

    def worker() -> None:
        results.append(get_live_probe_cache("test.performance.inflight", ttl_seconds=60, loader=loader))

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=2)
    for thread in threads:
        thread.join(timeout=2)

    assert calls["count"] == 1
    assert results == [{"count": 1}, {"count": 1}]


def test_external_source_observations_share_snapshot_and_direct_cache(monkeypatch) -> None:
    clear_live_probe_cache()
    calls = {"count": 0}

    def fake_read(provider, *, connection_id=None, collector_config=None):
        calls["count"] += 1
        return {
            "ok": True,
            "provider": provider,
            "provider_connection_id": connection_id,
            "observed_at": "2026-09-05T00:00:00Z",
            "items": [],
            "local_identities": [],
            "by_subject_id": {},
        }

    monkeypatch.setattr(external_source_observations, "read_external_source_observations", fake_read)
    monkeypatch.setattr(state_snapshot, "read_external_source_observations", fake_read)
    monkeypatch.setattr(
        external_source_observations,
        "external_ingress_contract",
        lambda provider: {"runtime_probe": {"ttl_seconds": 60}} if provider == "provider_a" else None,
    )

    snapshot = StateSnapshot()
    assert snapshot.external_source_observations("provider_a")["ok"] is True
    assert external_source_observations.cached_external_source_observations("provider_a")["ok"] is True
    assert calls["count"] == 1


def test_state_snapshot_reuses_live_probes_within_request(monkeypatch) -> None:
    clear_live_probe_cache()
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('vpn', 'enabled', 'managed', 'running', 'clean')
               ON CONFLICT(module_name) DO UPDATE SET desired_state='enabled', lifecycle_mode='managed'"""
        )
        connection.execute(
            """
            INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
            VALUES ('xray', 'enabled', 'managed', 'running', 'clean')
            ON CONFLICT(module_name) DO UPDATE SET
                desired_state = excluded.desired_state,
                lifecycle_mode = excluded.lifecycle_mode
            """
        )
    calls = {"dataplane": 0, "health": 0}

    def dataplane_probe(**kwargs):
        calls["dataplane"] += 1
        return {
            "checked_at": "2026-09-05T00:00:00Z",
            "traffic_enforcement_guaranteed": True,
            "active_mode_matches_intent": True,
            "enforcement_level": "active",
        }

    def live_payload_probe():
        calls["dataplane"] += 1
        return {"ok": True, "checked_at": "2026-09-05T00:00:00Z"}

    def health_probe(adapter):
        calls["health"] += 1
        return {
            "runtime_state": "running",
            "active_server_id": "server-1",
            "checked_at": "2026-09-05T00:00:00Z",
            "details": {},
        }

    def mihomo_model_probe():
        calls["health"] += 1
        return SimpleNamespace(
            runtime_state="running",
            active_server_id="server-1",
            message=None,
            details={},
        )

    monkeypatch.setattr(state_snapshot, "build_runtime_enforcement_state", dataplane_probe)
    monkeypatch.setattr(state_snapshot, "read_live_dataplane_payload", live_payload_probe)
    monkeypatch.setattr(state_snapshot, "adapter_health_snapshot", health_probe)
    monkeypatch.setattr(state_snapshot, "mihomo_health_model_snapshot", mihomo_model_probe)

    snapshot = StateSnapshot()

    assert snapshot.runtime_enforcement() == snapshot.runtime_enforcement()
    assert snapshot.live_dataplane_payload() == snapshot.live_dataplane_payload()
    assert snapshot.mihomo_health() == snapshot.mihomo_health()
    assert snapshot.xray_health() == snapshot.xray_health()

    assert snapshot.probe_counts["dataplane_runtime_enforcement"] == 1
    assert snapshot.probe_counts["live_dataplane_payload"] == 1
    assert snapshot.probe_counts["mihomo_health_model"] == 1
    assert snapshot.probe_counts["xray_health"] == 1
    assert calls == {"dataplane": 2, "health": 2}


def test_unconfigured_xray_snapshot_skips_adapter_probe(monkeypatch, tmp_path) -> None:
    clear_live_probe_cache()
    calls = {"health": 0}

    def health():
        calls["health"] += 1
        raise AssertionError("unconfigured Xray must not be probed")

    monkeypatch.setattr(
        state_snapshot.xray_adapter_module,
        "DEFAULT_XRAY_ADAPTER",
        SimpleNamespace(health=health, config_path=tmp_path / "xray" / "config.json"),
    )

    snapshot = StateSnapshot()
    observed = snapshot.xray_health()

    assert observed["runtime_state"] == "not_configured"


def test_unconfigured_vpn_snapshot_skips_health_and_has_no_observation_time(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
    calls = {"health": 0}

    def forbidden_health():
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    monkeypatch.setattr(
        state_snapshot.mihomo_adapter_module,
        "DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(health=forbidden_health),
    )

    snapshot = StateSnapshot()
    observed = snapshot.mihomo_health()
    model = snapshot.mihomo_health_model()

    assert calls["health"] == 0
    assert observed["runtime_state"] == "not_configured"
    assert observed["checked_at"] is None
    assert model.runtime_state.value == "not_configured"
    assert snapshot.probe_counts.get("xray_health", 0) == 0
    assert calls["health"] == 0


def test_reconcile_builds_subject_projection_once_for_many_subjects(monkeypatch) -> None:
    subjects = [
        {
            "subject_id": f"lan:client-{index}",
            "desired_mode": "global",
            "runtime_state": "running",
            "apply_state": "clean",
            "is_active": True,
            "is_deleted": False,
            "updated_at": "2026-09-05T00:00:00Z",
        }
        for index in range(25)
    ]
    snapshot = StateSnapshot()
    snapshot._values.update(
        {
            "modules": [
                {"module_name": "core", "desired_state": "enabled", "runtime_state": "running", "apply_state": "clean"},
                {"module_name": "vpn", "desired_state": "enabled", "runtime_state": "running", "apply_state": "clean"},
                {"module_name": "xray", "desired_state": "enabled", "runtime_state": "running", "apply_state": "clean"},
                {"module_name": "watchdog", "desired_state": "disabled", "runtime_state": "stopped", "apply_state": "clean"},
            ],
            "subjects:False:1000": subjects,
            "routing_global_state": {"desired_mode": "direct", "apply_state": "clean"},
            "live_dataplane_payload": {"ok": True},
            "dataplane_runtime_enforcement": {
                "traffic_enforcement_guaranteed": True,
                "active_mode_matches_intent": True,
                "live_global_mode": "direct",
            },
            "mihomo_health": {"runtime_state": "running", "active_server_id": "server-1"},
            "xray_health": {"runtime_state": "running"},
            "xray_bindings": {"bindings": []},
            "watchdog_runtime": {"present": False},
            "rules_state": {},
            "rules_metadata": [],
            "applied_manifest": None,
        }
    )
    calls = {"subjects": 0}

    monkeypatch.setattr(
        reconcile,
        "build_module_state_projection",
        lambda **kwargs: {"items": [_projection_item("module", item["module_name"]) for item in snapshot.modules()]},
    )

    def subject_projection(**kwargs):
        calls["subjects"] += 1
        return {"items": [_projection_item("subject", item["subject_id"]) for item in subjects]}

    monkeypatch.setattr(reconcile, "build_subject_state_projection", subject_projection)
    monkeypatch.setattr(reconcile, "build_xray_state_projection", lambda **kwargs: {"xray": _projection_item("xray", "xray")})
    monkeypatch.setattr(reconcile, "build_routing_state_projection", lambda **kwargs: {"routing": _projection_item("routing", "global")})
    monkeypatch.setattr(reconcile, "build_vpn_state_projection", lambda **kwargs: {"vpn": _projection_item("vpn", "vpn")})
    monkeypatch.setattr(reconcile, "build_watchdog_state_projection", lambda **kwargs: {"watchdog": _projection_item("watchdog", "watchdog")})

    response = reconcile.build_reconcile_response(snapshot=snapshot)

    assert calls["subjects"] == 1
    assert len([item for item in response.entities if item.entity_type == "subject"]) == len(subjects)


def test_diagnose_reuses_same_snapshot_for_projection_and_reconcile(monkeypatch) -> None:
    seen_snapshot_ids: list[int] = []
    projection_calls = {"modules": 0, "subjects": 0, "routing": 0, "vpn": 0, "xray": 0, "watchdog": 0}

    monkeypatch.setattr(diagnostics, "_check_database", lambda: ({"status": "healthy", "affected_entity_count": 0}, []))
    monkeypatch.setattr(diagnostics, "_build_events_section", lambda: ({"status": "healthy"}, []))
    monkeypatch.setattr(
        diagnostics,
        "_build_external_connections_section",
        lambda xray_section, snapshot=None: (xray_section | {"overall_impact": True}, []),
    )

    def record(name: str, payload: dict[str, object]):
        def loader(*, snapshot=None, **kwargs):
            projection_calls[name] += 1
            seen_snapshot_ids.append(id(snapshot))
            return payload

        return loader

    monkeypatch.setattr(
        diagnostics,
        "build_module_state_projection",
        record("modules", {"items": [_projection_item("module", "core")], "summary": {"total_count": 1}}),
    )
    monkeypatch.setattr(
        diagnostics,
        "build_subject_state_projection",
        record("subjects", {"items": [_projection_item("subject", "lan:laptop")], "summary": {"total_count": 1}}),
    )
    monkeypatch.setattr(diagnostics, "build_routing_state_projection", record("routing", {"routing": _projection_item("routing", "global")}))
    monkeypatch.setattr(diagnostics, "build_vpn_state_projection", record("vpn", {"vpn": _projection_item("vpn", "vpn")}))
    monkeypatch.setattr(diagnostics, "build_xray_state_projection", record("xray", {"xray": _projection_item("xray", "xray")}))
    monkeypatch.setattr(diagnostics, "build_watchdog_state_projection", record("watchdog", {"watchdog": _projection_item("watchdog", "watchdog")}))

    def fake_reconcile(*, snapshot=None):
        seen_snapshot_ids.append(id(snapshot))
        return ReconcileResponse(
            entities=[reconcile.ReconcileResult(entity_type="subject", entity_id="lan:laptop", reconcile_state="in_sync")],
            summary={"healthy": 1, "drift": 0, "stale": 0, "failed": 0},
        )

    monkeypatch.setattr(diagnostics, "build_reconcile_response", fake_reconcile)

    snapshot = StateSnapshot()
    report = diagnostics.build_diagnostic_report(snapshot=snapshot)

    assert report.status == "healthy"
    assert projection_calls == {"modules": 1, "subjects": 1, "routing": 1, "vpn": 1, "xray": 1, "watchdog": 1}
    assert seen_snapshot_ids == [id(snapshot)] * 7

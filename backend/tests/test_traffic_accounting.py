from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env
from fwrouter_api.db.connection import initialize_database


import json
import os
import subprocess
from pathlib import Path

import pytest

from fwrouter_api.jobs.extended_handlers import traffic_accounting_collect_handler
from fwrouter_api.jobs.manager import JobManager
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.traffic import (
    cleanup_traffic_history,
    refresh_traffic_projection,
    get_traffic_accounting_state,
    list_monthly_traffic,
    record_traffic_samples,
)
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record




@pytest.mark.parametrize("available", [True, False])
def test_traffic_job_status_matches_metrics_owner(monkeypatch, tmp_path: Path, available: bool) -> None:
    from fwrouter_api.services import traffic
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: {"connection_id": "meter"})

    def monthly(*, allow_stale):
        assert not allow_stale
        if not available:
            raise traffic.ExternalTrafficSourceUnavailable("private source detail")
        return {"traffic_monthly": [{"subject_id": "private-client"}], "sampled_at": "2026-03-01T00:00:00Z"}

    monkeypatch.setattr(traffic, "get_external_traffic_monthly", monthly)
    manager = JobManager()
    manager.register_handler("traffic_accounting_collect", traffic_accounting_collect_handler)
    job = manager.create("traffic_accounting_collect", input_data={"use_script": True, "dry_run": False})
    finished = manager.run_job(job["job_id"])
    assert finished["status"] == ("success" if available else "failed")
    assert finished["result"]["traffic"]["ok"] is available
    assert "private" not in json.dumps(finished["result"])
    if available:
        assert finished["result"]["traffic"]["processed_count"] == 1
    else:
        assert finished["error_code"] == "TRAFFIC_SOURCE_UNAVAILABLE"


def _seed_subject(subject_id: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES (?, 'lan', ?, ?, 'global', 'active', 1)
            """,
            (subject_id, subject_id, subject_id),
        )


def test_activity_intervals_do_not_create_monthly_totals(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-1")

    baseline = record_traffic_samples(
        [
            {
                "counter_key": "lan-1:direct",
                "subject_id": "lan-1",
                "path": "direct",
                "rx_bytes": 1000,
                "tx_bytes": 500,
            }
        ],
        collector="pytest",
        dry_run=False,
    )
    assert baseline["ok"] is True
    assert baseline["seeded_count"] == 1
    assert baseline["total_rx_delta"] == 0
    assert baseline["total_tx_delta"] == 0

    second = record_traffic_samples(
        [
            {
                "counter_key": "lan-1:direct",
                "subject_id": "lan-1",
                "path": "direct",
                "rx_bytes": 1300,
                "tx_bytes": 700,
            }
        ],
        collector="pytest",
        dry_run=False,
    )
    assert second["ok"] is True
    assert second["updated_count"] == 1
    assert second["total_rx_delta"] == 300
    assert second["total_tx_delta"] == 200

    assert list_monthly_traffic(subject_id="lan-1", source="selected") == []


@pytest.fixture
def readonly_monthly_service(monkeypatch):
    from fwrouter_api.services import traffic

    def reject_io(*_args, **_kwargs):
        pytest.fail("read-only monthly view must not fetch, refresh or open a database directly")

    for name in ("get_live_probe_cache", "_load_external_traffic_monthly", "db_session"):
        monkeypatch.setattr(traffic, name, reject_io)
    return traffic


@pytest.fixture
def cached_external_monthly(monkeypatch, readonly_monthly_service):
    from datetime import datetime, timedelta, timezone

    traffic = readonly_monthly_service
    owner = {"connection_id": "synthetic-owner", "collector_config": {"interval_seconds": 300}}
    sampled = datetime.now(timezone.utc) - timedelta(seconds=1)
    payload = {
        "source": "synthetic_metrics", "accounting_epoch": "synthetic-epoch",
        "source_complete": True, "page_complete": True, "status": "ok", "period_timezone": "UTC",
        "sampled_at": sampled.isoformat(), "coverage_started_at": (sampled - timedelta(days=1)).isoformat(),
        "snapshot_id": "synthetic-snapshot", "traffic_monthly": [],
    }
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: owner)

    def peek(cache_key):
        assert cache_key == "traffic.external_monthly." + traffic._traffic_owner_identity(owner)
        return traffic.time.monotonic(), payload

    monkeypatch.setattr(traffic, "peek_live_probe_cache", peek)
    return traffic, payload


@pytest.mark.parametrize(("count", "complete"), [(499, True), (500, True), (501, False)])
def test_readonly_monthly_external_completion_matches_cached_rows(cached_external_monthly, count, complete):
    traffic, payload = cached_external_monthly
    rows = [{"subject_id": f"synthetic-{index}", "period_month": "2026-01"} for index in range(count)]
    payload["traffic_monthly"] = rows

    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["rows"] == rows[:500]
        assert snapshot["complete"] is complete
        assert snapshot["source"] == payload["source"]
        assert snapshot["sampled_at"] == payload["sampled_at"]
        assert snapshot["coverage_started_at"] == payload["coverage_started_at"]
        assert snapshot["period_timezone"] == payload["period_timezone"]
    assert len(payload["traffic_monthly"]) == count


@pytest.mark.parametrize("flag", ["page_complete", "source_complete"])
def test_readonly_monthly_rejects_incomplete_external_snapshot(cached_external_monthly, flag):
    traffic, payload = cached_external_monthly
    payload["traffic_monthly"] = [{"subject_id": "synthetic", "period_month": "2026-01"}]
    payload[flag] = False

    with pytest.raises(traffic.ExternalTrafficSourceUnavailable, match="Monthly snapshot is invalid"):
        with traffic.readonly_monthly_snapshot():
            pytest.fail("incomplete cached data must not yield rows")


def test_readonly_monthly_rejects_external_owner_change_after_yield(monkeypatch, cached_external_monthly):
    traffic, _ = cached_external_monthly

    with pytest.raises(traffic.ExternalTrafficSourceUnavailable, match="source changed"):
        with traffic.readonly_monthly_snapshot():
            monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: None)


def test_readonly_monthly_local_limit_remains_conservatively_partial(monkeypatch, readonly_monthly_service):
    traffic = readonly_monthly_service
    rows = [{"subject_id": f"synthetic-{index}", "period_month": "2026-01"} for index in range(500)]

    def read_local(*, source, limit):
        assert source == "selected" and limit == 500
        return rows

    def reject_cache(_key):
        pytest.fail("local monthly path must not read external cache")

    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: None)
    monkeypatch.setattr(traffic, "list_monthly_traffic", read_local)
    monkeypatch.setattr(traffic, "peek_live_probe_cache", reject_cache)
    with traffic.readonly_monthly_snapshot() as snapshot:
        assert snapshot["rows"] == rows
        assert snapshot["complete"] is False
        assert snapshot["source"] == "fwrouter"


def test_first_positive_xray_sample_counts_as_confirmed_activity(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("xray:uuid-sub-node")

    result = record_traffic_samples(
        [
            {
                "counter_key": "xray:subject:xray:uuid-sub-node",
                "subject_id": "xray:uuid-sub-node",
                "path": "vpn",
                "rx_bytes": 5649,
                "tx_bytes": 777,
                "metadata": {
                    "source": "xray_api",
                    "scope": "client",
                    "email": "sub-token-server@fwrouter.local",
                },
            }
        ],
        collector="pytest-xray",
        dry_run=False,
    )

    assert result["ok"] is True
    assert result["updated_count"] == 1
    assert result["seeded_count"] == 0
    assert result["total_rx_delta"] == 5649
    assert result["total_tx_delta"] == 777
    assert result["processed"][0]["delta_kind"] == "initial_xray_activity"

    assert list_monthly_traffic(subject_id="xray:uuid-sub-node", source="selected") == []
    with db_session() as connection:
        subject = connection.execute(
            "SELECT last_traffic_at, last_seen_at FROM subjects WHERE subject_id = 'xray:uuid-sub-node'"
        ).fetchone()
    assert subject["last_traffic_at"]
    assert subject["last_seen_at"] == subject["last_traffic_at"]


def test_record_traffic_samples_accounts_named_vpn_tx_and_rx_deltas(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-aa-bb")

    baseline = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_lan_aa_bb_vpn_tx",
                "rx_bytes": 1_000,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_lan_aa_bb_vpn_rx",
                "rx_bytes": 2_000,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert baseline["ok"] is True
    assert baseline["seeded_count"] == 2
    assert baseline["total_rx_delta"] == 0
    assert baseline["total_tx_delta"] == 0

    second = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_lan_aa_bb_vpn_tx",
                "rx_bytes": 1_300,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_lan_aa_bb_vpn_rx",
                "rx_bytes": 2_700,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert second["ok"] is True
    assert second["updated_count"] == 2
    assert second["total_rx_delta"] == 700
    assert second["total_tx_delta"] == 300

    processed_by_key = {item["counter_key"]: item for item in second["processed"]}
    assert processed_by_key["nft:counter:cnt_lan_aa_bb_vpn_tx"]["rx_delta"] == 0
    assert processed_by_key["nft:counter:cnt_lan_aa_bb_vpn_tx"]["tx_delta"] == 300
    assert processed_by_key["nft:counter:cnt_lan_aa_bb_vpn_rx"]["rx_delta"] == 700
    assert processed_by_key["nft:counter:cnt_lan_aa_bb_vpn_rx"]["tx_delta"] == 0

    assert list_monthly_traffic(subject_id="lan-aa-bb", source="selected") == []


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("repeat", [
    pytest.param({}, id="equal"),
    pytest.param({"rx_bytes": 175}, id="different-value"),
    pytest.param({"counter_key": "  private-key  ", "rx_bytes": -1}, id="trimmed-invalid"),
    pytest.param({"subject_id": "fwrouter:other", "path": "vpn"}, id="different-subject-path"),
])
def test_native_duplicate_rejects_whole_batch_before_writes(monkeypatch, tmp_path, dry_run, repeat):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-1")
    sample = {"subject_id": "lan-1", "path": "direct", "counter_key": "private-key", "rx_bytes": 100}
    other = {**sample, "counter_key": "Private-key"}
    assert record_traffic_samples([sample, other], dry_run=False)["seeded_count"] == 2

    def snapshot():
        with db_session() as conn:
            return (
                conn.execute("SELECT * FROM traffic_counter_snapshots ORDER BY counter_key").fetchall(),
                conn.execute("SELECT * FROM traffic_monthly ORDER BY subject_id, period_month").fetchall(),
                conn.execute("SELECT subject_id, last_traffic_at, last_seen_at, is_active "
                             "FROM subjects ORDER BY subject_id").fetchall(),
            )

    before = snapshot()
    increment = {**sample, "rx_bytes": 150}
    batch = [{**other, "rx_bytes": 125}, increment, {**increment, **repeat}]
    rejected = record_traffic_samples(batch, dry_run=dry_run)
    assert rejected["ok"] is False and rejected["error_code"] == "TRAFFIC_DUPLICATE_COUNTER_KEY"
    assert rejected["dry_run"] is dry_run and rejected["received_count"] == 3
    assert rejected["invalid_samples"] == [{"index": 1}, {"index": 2}]
    assert rejected["processed"] == [] and rejected["processed_count"] == 0
    assert rejected["total_rx_delta"] == rejected["total_tx_delta"] == 0
    assert snapshot() == before

    corrected = record_traffic_samples(batch[:2], dry_run=False)
    assert corrected["ok"] and corrected["total_rx_delta"] == 75
    replay = record_traffic_samples(batch[:2], dry_run=False)
    assert replay["ok"] and replay["total_rx_delta"] == 0
    assert list_monthly_traffic(subject_id="lan-1", source="selected") == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_timer_rejects_script_arguments_without_reading_or_writing(monkeypatch, tmp_path, dry_run):
    from fwrouter_api.services import traffic
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(traffic, "get_external_traffic_monthly", lambda **kw: pytest.fail("unexpected read"))
    monkeypatch.setattr(traffic, "cleanup_traffic_history", lambda **kw: pytest.fail("unexpected cleanup"))
    rejected = refresh_traffic_projection(dry_run=dry_run, extra_args=["private-key"])
    assert not rejected["ok"] and rejected["error_code"] == "TRAFFIC_SCRIPT_UNSUPPORTED"
    assert "private-key" not in json.dumps(rejected)


def test_timer_without_metrics_leaves_archive_intact(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-2")
    with db_session() as connection:
        connection.execute("INSERT INTO traffic_monthly(subject_id, period_month, direct_rx_bytes) "
                           "VALUES ('lan-2', '2026-01', 54)")
    result = refresh_traffic_projection(dry_run=False, collector="systemd_timer")
    assert result["ok"] and result["skipped"] and result["reason"] == "metrics_source_unconfigured"
    archive = list_monthly_traffic(source="selected")
    assert archive[0]["direct_rx_bytes"] == 54 and archive[0]["history_only"]
    state = get_traffic_accounting_state()
    assert state["snapshots_count"] == 0 and state["monthly_source"] == "local"
    assert state["monthly_rows_count"] == 1

    from fwrouter_api.services import traffic
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: {"connection_id": "meter"})
    monkeypatch.setattr(traffic, "peek_live_probe_cache", lambda key: None)
    state = get_traffic_accounting_state()
    assert state["monthly_source"] == "external" and state["monthly_rows_count"] == 0
    assert state["monthly_last_updated_at"] is None


def test_regressing_epoch_does_not_change_any_watchdog_baseline(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-compact")
    def pair(a, b):
        return [{"counter_key": key, "subject_id": "lan-compact", "path": "vpn",
                 "rx_bytes": value, "tx_bytes": 0, "metadata": {"counter_epoch": "v1"}}
                for key, value in (("one", a), ("two", b))]
    assert record_traffic_samples(pair(10, 5), dry_run=False)["ok"]
    assert record_traffic_samples(pair(20, 1), dry_run=False)["error_code"] == "COUNTER_REGRESSION"
    assert record_traffic_samples(pair(21, 6), dry_run=False)["total_rx_delta"] == 12


def test_traffic_state_exposes_signal_freshness(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-state")

    baseline = get_traffic_accounting_state()
    assert baseline["default_use_script"] is False
    assert baseline["signal_authoritative"] is False

    record_traffic_samples(
        [
            {
                "counter_key": "lan-state:vpn",
                "subject_id": "lan-state",
                "path": "vpn",
                "rx_bytes": 1,
                "tx_bytes": 1,
            }
        ],
        collector="pytest",
        dry_run=False,
    )

    current = get_traffic_accounting_state()
    assert current["source"] == "activity_snapshots"
    assert current["signal_fresh"] is True
    assert current["signal_authoritative"] is True


def test_record_traffic_samples_auto_creates_fwrouter_subject(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = record_traffic_samples(
        [
            {
                "counter_key": "fwrouter:global:vpn",
                "subject_id": "fwrouter:global",
                "path": "vpn",
                "rx_bytes": 10,
                "tx_bytes": 0,
            }
        ],
        collector="pytest",
        dry_run=False,
    )

    assert result["ok"] is True

    with db_session() as connection:
        subject = connection.execute(
            "SELECT subject_type, is_active FROM subjects WHERE subject_id = ?",
            ("fwrouter:global",),
        ).fetchone()
        detail = connection.execute(
            "SELECT component_name FROM subject_fwrouter WHERE subject_id = ?",
            ("fwrouter:global",),
        ).fetchone()

    assert subject is not None
    assert subject["subject_type"] == "fwrouter"
    assert subject["is_active"] == 1
    assert detail is not None
    assert detail["component_name"] == "global"


def test_record_traffic_samples_does_not_write_success_operational_log(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-logless")

    with db_session() as connection:
        before = connection.execute("SELECT COUNT(*) FROM operational_logs").fetchone()[0]

    result = record_traffic_samples(
        [
            {
                "counter_key": "lan-logless:direct",
                "subject_id": "lan-logless",
                "path": "direct",
                "rx_bytes": 10,
                "tx_bytes": 5,
            }
        ],
        collector="pytest",
        dry_run=False,
    )

    with db_session() as connection:
        after = connection.execute("SELECT COUNT(*) FROM operational_logs").fetchone()[0]

    assert result["ok"] is True
    assert after == before


def test_record_traffic_samples_maps_mesh_named_counters_to_mesh_node_subjects(
    mesh_ingress,
    monkeypatch, tmp_path: Path
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES (?, 'external_network_client', ?, ?, 'global', 'active', 1)
            """,
            ("mesh-node:18", "mesh-node:18", "peer-18"),
        )

    result = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_mesh_node_18_vpn_tx",
                "rx_bytes": 150,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_mesh_node_18_vpn_rx",
                "rx_bytes": 300,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert result["ok"] is True
    assert result["invalid_count"] == 0
    processed_by_key = {item["counter_key"]: item for item in result["processed"]}
    assert processed_by_key["nft:counter:cnt_mesh_node_18_vpn_tx"]["subject_id"] == "mesh-node:18"
    assert processed_by_key["nft:counter:cnt_mesh_node_18_vpn_tx"]["tx_bytes"] == 150
    assert processed_by_key["nft:counter:cnt_mesh_node_18_vpn_tx"]["rx_bytes"] == 0
    assert processed_by_key["nft:counter:cnt_mesh_node_18_vpn_rx"]["subject_id"] == "mesh-node:18"


def test_docker_counter_names_disambiguate_standalone_and_compose(monkeypatch, tmp_path):
    from fwrouter_api.services import native_traffic_export

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ids = ("docker:project-service", "docker:project:service")
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (subject_id, subject_type, stable_key, display_name,
                   desired_mode, runtime_state, is_active)
               VALUES (?, 'docker', ?, ?, 'direct', 'running', 1)""",
            [(sid, sid, sid) for sid in ids],
        )
    ambiguous = "nft:counter:cnt_docker_project_service_direct_rx"
    result = record_traffic_samples([{"counter_key": ambiguous, "rx_bytes": 100}], collector="pytest", dry_run=False)
    assert result["invalid_samples"][0]["error"]["code"] == "TRAFFIC_COUNTER_SUBJECT_AMBIGUOUS"
    with db_session() as connection:
        assert not connection.execute(
            "SELECT 1 FROM traffic_counter_snapshots WHERE counter_key = ?", (ambiguous,)
        ).fetchone()
    explicit = record_traffic_samples(
        [{"counter_key": ambiguous, "subject_id": ids[1], "rx_bytes": 100}], collector="pytest", dry_run=False,
    )
    assert explicit["processed"][0]["subject_id"] == ids[1]

    monkeypatch.setattr(native_traffic_export, "_active_subjects", lambda: [
        {"subject_id": sid, "subject_type": "docker",
         "scoped_runtime": {"matcher": {"nft_expr": "ip saddr", "value": f"172.18.0.{i}"}}}
        for i, sid in enumerate(ids, 2)
    ])
    inventory = native_traffic_export.native_traffic_bindings()
    assert inventory["complete"]
    assert len({row["counter_key"] for row in inventory["bindings"]}) == 8
    keys = {row["counter_key"]: row["subject_id"] for row in inventory["bindings"]
            if row["path"] == "direct" and row["direction"] == "rx"}
    for amount in (100, 150):
        result = record_traffic_samples(
            [{"counter_key": key, "rx_bytes": amount} for key in keys], collector="pytest", dry_run=False,
        )
        assert result["ok"]
        assert {row["counter_key"]: row["subject_id"] for row in result["processed"]} == keys
    assert result["total_rx_delta"] == 100


def test_record_traffic_samples_resolves_compose_counter_slug_to_canonical_docker_subject(
    monkeypatch, tmp_path: Path
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES (?, 'docker', ?, ?, 'direct', 'running', 1)
            """,
            ("docker:project:service", "docker:project:service", "service"),
        )
        connection.execute(
            """
            INSERT INTO subject_docker (
                subject_id,
                compose_project,
                compose_service,
                container_name,
                image_name
            )
            VALUES (?, 'project', 'service', 'project-service-1', 'example:latest')
            """,
            ("docker:project:service",),
        )

    result = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_docker_project_service_vpn_tx",
                "rx_bytes": 250,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_docker_project_service_vpn_rx",
                "rx_bytes": 750,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert result["ok"] is True
    assert result["invalid_count"] == 0
    processed_by_key = {item["counter_key"]: item for item in result["processed"]}
    assert (
        processed_by_key["nft:counter:cnt_docker_project_service_vpn_tx"]["subject_id"]
        == "docker:project:service"
    )
    assert (
        processed_by_key["nft:counter:cnt_docker_project_service_vpn_rx"]["subject_id"]
        == "docker:project:service"
    )


def test_record_traffic_samples_skips_stale_docker_named_counters(
    monkeypatch, tmp_path: Path
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_docker_old_project_service_vpn_tx",
                "rx_bytes": 250,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_docker_old_project_service_vpn_rx",
                "rx_bytes": 750,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert result["ok"] is True, {
        "invalid_samples": result["invalid_samples"],
        "skipped_samples": result["skipped_samples"],
    }
    assert result["processed_count"] == 0
    assert result["skipped_count"] == 2
    assert result["stale_count"] == 2
    assert result["invalid_count"] == 0
    assert result["skipped_samples"][0]["reason"]["code"] == "STALE_DOCKER_COUNTER"

    with db_session() as connection:
        rows = connection.execute(
            "SELECT COUNT(*) AS count FROM operational_logs"
        ).fetchone()

    assert rows["count"] == 0


def test_record_traffic_samples_skips_stale_host_named_counters(
    monkeypatch, tmp_path: Path
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_host_user_0_service_direct_tx",
                "rx_bytes": 250,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_host_user_0_service_vpn_rx",
                "rx_bytes": 750,
                "tx_bytes": 0,
            },
        ],
        collector="pytest",
        dry_run=False,
    )

    assert result["ok"] is True, {
        "invalid_samples": result["invalid_samples"],
        "skipped_samples": result["skipped_samples"],
    }
    assert result["processed_count"] == 0
    assert result["skipped_count"] == 2
    assert result["stale_count"] == 2
    assert result["invalid_count"] == 0
    assert result["skipped_samples"][0]["reason"]["code"] == "STALE_HOST_COUNTER"

    with db_session() as connection:
        rows = connection.execute(
            "SELECT COUNT(*) AS count FROM operational_logs"
        ).fetchone()

    assert rows["count"] == 0


def test_record_traffic_samples_deduplicates_repeated_invalid_sample_logs(mesh_ingress, monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    payload = [
        {
            "counter_key": "nft:counter:cnt_mesh_node_18_vpn_tx",
            "rx_bytes": 150,
            "tx_bytes": 0,
        }
    ]

    first = record_traffic_samples(payload, collector="pytest", dry_run=False)
    second = record_traffic_samples(payload, collector="pytest", dry_run=False)

    assert first["ok"] is False
    assert second["ok"] is False

    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM operational_logs
            WHERE event_type = 'traffic_accounting_collected'
            """
        ).fetchone()

    assert rows is not None
    assert rows["count"] == 1


def test_cleanup_traffic_history_removes_invalid_snapshots(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-clean")
    _seed_subject("lan-missing")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key,
                subject_id,
                path,
                rx_bytes,
                tx_bytes,
                collected_at,
                metadata_json
            )
            VALUES
                ('invalid-missing', 'lan-missing', 'vpn', 1, 1, CURRENT_TIMESTAMP, json('{}')),
                ('valid-live', 'lan-clean', 'vpn', 1, 1, CURRENT_TIMESTAMP, json('{}'))
            """
        )
        connection.execute(
            """
            UPDATE subjects
            SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = 'lan-missing'
            """
        )

    result = cleanup_traffic_history(dry_run=False)

    assert result["deleted_invalid_snapshots_count"] == 1

    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT counter_key
            FROM traffic_counter_snapshots
            ORDER BY counter_key
            """
        ).fetchall()

    assert [row["counter_key"] for row in rows] == ["valid-live"]


def test_record_traffic_samples_records_xray_client_samples(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES (
                'xray:client-1',
                'xray',
                'xray:client-1',
                'Xray client 1',
                'enabled',
                'active',
                1
            )
            """
        )

    baseline = record_traffic_samples(
        [
            {
                "counter_key": "xray:subject:xray:client-1",
                "subject_id": "xray:client-1",
                "path": "vpn",
                "rx_bytes": 100,
                "tx_bytes": 50,
                "metadata": {"source": "xray_api", "scope": "client"},
            }
        ],
        collector="pytest",
        dry_run=False,
    )
    assert baseline["ok"] is True
    assert baseline["updated_count"] == 1
    assert baseline["seeded_count"] == 0
    assert baseline["total_rx_delta"] == 100
    assert baseline["total_tx_delta"] == 50
    assert baseline["processed"][0]["delta_kind"] == "initial_xray_activity"

    second = record_traffic_samples(
        [
            {
                "counter_key": "xray:subject:xray:client-1",
                "subject_id": "xray:client-1",
                "path": "vpn",
                "rx_bytes": 125,
                "tx_bytes": 70,
                "metadata": {"source": "xray_api", "scope": "client"},
            }
        ],
        collector="pytest",
        dry_run=False,
    )
    assert second["ok"] is True
    assert second["processed_count"] == 1
    assert second["skipped_count"] == 0
    assert second["total_rx_delta"] == 25
    assert second["total_tx_delta"] == 20


def test_external_connection_traffic_sample_is_bound_to_registered_connection(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-external")
    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "replacement_target": "mihomo",
            "runtime_type": "provider-a",
            "location": "host",
        }
    )

    baseline = record_traffic_samples(
        [
            {
                    "counter_key": "connection-a:lan-external:vpn",
                    "subject_id": "lan-external",
                    "path": "vpn",
                    "rx_bytes": 10,
                    "tx_bytes": 20,
                    "metadata": {"connection_id": "connection-a"},
                }
            ],
        collector="external_connection:connection-a",
        dry_run=False,
    )
    assert baseline["ok"] is True
    assert baseline["seeded_count"] == 1

    second = record_traffic_samples(
        [
            {
                    "counter_key": "connection-a:lan-external:vpn",
                    "subject_id": "lan-external",
                    "path": "vpn",
                    "rx_bytes": 15,
                    "tx_bytes": 30,
                    "metadata": {"connection_id": "connection-a"},
                }
            ],
        collector="external_connection:connection-a",
        dry_run=False,
    )

    assert second["ok"] is True
    assert second["processed_count"] == 1
    assert second["processed"][0]["rx_delta"] == 5
    assert second["processed"][0]["tx_delta"] == 10

    with db_session() as connection:
        row = connection.execute(
            """
            SELECT metadata_json
            FROM traffic_counter_snapshots
            WHERE counter_key = 'connection-a:lan-external:vpn'
            """
        ).fetchone()

    metadata = json.loads(row["metadata_json"])
    assert metadata["connection_id"] == "connection-a"
    assert metadata["external_system_id"] == "connection-a"
    assert metadata["external_display_system_id"] == "connection-a"
    assert metadata["external_system_label"] == "Connection A"
    assert metadata["connection_type"] == "external_vpn_module"
    assert metadata["external_runtime_type"] == "provider-a"


def test_external_connection_traffic_rejects_duplicate_system_id_identity(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-external")
    for connection_id, target in (("connection-a", "mihomo"), ("connection-b", "xray")):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": "shared-system",
                "label": f"Connection {connection_id[-1].upper()}",
                "connection_type": "external_vpn_module",
                "runtime_type": "provider-a",
                "location": "host",
                "replacement_target": target,
            }
        )

    result = record_traffic_samples(
        [
            {
                "counter_key": "shared-system:lan-external:vpn",
                "subject_id": "lan-external",
                "path": "vpn",
                "rx_bytes": 10,
                "tx_bytes": 20,
                "metadata": {"external_system_id": "shared-system"},
            }
        ],
        collector="external_connection:shared-system",
        dry_run=False,
    )

    assert result["ok"] is False
    assert result["invalid_samples"][0]["error"]["code"] == "EXTERNAL_SYSTEM_NOT_REGISTERED"


def test_external_connection_traffic_rejects_unknown_or_management_system(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-external")
    upsert_external_connection_record(
        {
            "connection_id": "connection-management",
            "system_id": "connection-management",
            "label": "Connection Management",
            "connection_type": "external_management",
        }
    )

    unknown = record_traffic_samples(
        [
            {
                "counter_key": "missing:lan-external:vpn",
                "subject_id": "lan-external",
                "path": "vpn",
                "rx_bytes": 1,
                "tx_bytes": 1,
                    "metadata": {"connection_id": "missing"},
            }
        ],
        collector="external_connection:missing",
        dry_run=False,
    )
    assert unknown["ok"] is False
    assert unknown["invalid_samples"][0]["error"]["code"] == "EXTERNAL_SYSTEM_NOT_REGISTERED"

    management = record_traffic_samples(
        [
            {
                    "counter_key": "connection-management:lan-external:vpn",
                    "subject_id": "lan-external",
                    "path": "vpn",
                    "rx_bytes": 1,
                    "tx_bytes": 1,
                    "metadata": {"connection_id": "connection-management"},
                }
            ],
        collector="external_connection:connection-management",
        dry_run=False,
    )
    assert management["ok"] is False
    assert management["invalid_samples"][0]["error"]["code"] == "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED"


def test_diagnostic_requires_optional_metrics_and_never_uses_legacy_collectors(tmp_path: Path) -> None:
    # The qualified child image has no installed metrics release. No PATH
    # fallback, controller access or native counter read is allowed here.
    source = Path(__file__).resolve().parents[2] / "host/libexec/fwrouter/traffic-collect.sh"
    reader = tmp_path / "diagnostic.sh"
    script = source.read_text()
    assert "publisher=/opt/fw-metrics/" in script
    reader.write_text(script.replace("publisher=/opt/fw-metrics/", 'publisher="$0.uninstalled"/'))
    completed = subprocess.run(["/bin/sh", str(reader)], check=False, capture_output=True, text=True,
                               env={**os.environ, "PATH": str(tmp_path)})
    assert completed.returncode == 1
    assert json.loads(completed.stdout) == {"source_complete": False, "status": "unavailable"}
    assert not completed.stderr

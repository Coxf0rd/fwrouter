from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env
from fwrouter_api.db.connection import initialize_database


import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from fwrouter_api.jobs.extended_handlers import traffic_accounting_collect_handler
from fwrouter_api.jobs.manager import JobManager
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.traffic import (
    cleanup_traffic_history,
    collect_traffic_from_script,
    get_traffic_accounting_state,
    list_monthly_traffic,
    record_traffic_samples,
)
from fwrouter_api.services.external_connections_registry import upsert_external_connection_record




@pytest.mark.parametrize("script_ok", [True, False])
def test_traffic_job_status_matches_collector_result(monkeypatch, tmp_path: Path, script_ok: bool) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    script_result = {
        "ok": script_ok, "returncode": 0 if script_ok else 1,
        "script_id": "traffic_collect", "stdout": '{"counters": []}',
        "stderr": "" if script_ok else "collector fixture failed", "duration_seconds": 0.01,
    }
    monkeypatch.setattr(
        "fwrouter_api.services.traffic.DEFAULT_SCRIPT_RUNNER.run",
        lambda *_args, **_kwargs: SimpleNamespace(**script_result, to_dict=lambda: dict(script_result)),
    )
    manager = JobManager()
    manager.register_handler("traffic_accounting_collect", traffic_accounting_collect_handler)
    job = manager.create("traffic_accounting_collect", input_data={"use_script": True, "dry_run": False})

    finished = manager.run_job(job["job_id"])

    assert finished["status"] == ("success" if script_ok else "failed")
    assert finished["result"]["traffic"]["ok"] is script_ok
    assert "stdout" not in finished["result"]["traffic"]["script_result"]
    if not script_ok:
        assert finished["error_code"] == "SCRIPT_RUN_FAILED"
        assert finished["error_message"] == "collector fixture failed"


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


def test_record_traffic_samples_aggregates_monthly_deltas(monkeypatch, tmp_path: Path) -> None:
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

    rows = list_monthly_traffic(subject_id="lan-1")
    assert len(rows) == 1
    assert rows[0]["direct_rx_bytes"] == 300
    assert rows[0]["direct_tx_bytes"] == 200
    assert rows[0]["total_direct_bytes"] == 500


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
        assert source == "legacy" and limit == 500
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

    rows = list_monthly_traffic(subject_id="xray:uuid-sub-node")
    assert len(rows) == 1
    assert rows[0]["vpn_rx_bytes"] == 5649
    assert rows[0]["vpn_tx_bytes"] == 777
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

    rows = list_monthly_traffic(subject_id="lan-aa-bb")
    assert len(rows) == 1
    assert rows[0]["vpn_rx_bytes"] == 700
    assert rows[0]["vpn_tx_bytes"] == 300
    assert rows[0]["total_vpn_bytes"] == 1_000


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
    assert list_monthly_traffic(subject_id="lan-1")[0]["total_direct_bytes"] == 75


@pytest.mark.parametrize("dry_run", [True, False])
def test_duplicate_script_batch_skips_cleanup_and_raw_output(monkeypatch, tmp_path, dry_run):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    sample = {"counter_key": "private-key", "subject_id": "fwrouter:synthetic", "path": "vpn"}
    result = SimpleNamespace(ok=True, stdout=json.dumps({"counters": [sample, sample]}))
    monkeypatch.setattr("fwrouter_api.services.traffic.DEFAULT_SCRIPT_RUNNER.run", lambda *a, **kw: result)
    monkeypatch.setattr("fwrouter_api.services.traffic.cleanup_traffic_history",
                        lambda **kw: pytest.fail("rejected batch must not clean up history"))
    rejected = collect_traffic_from_script(dry_run=dry_run)
    assert not rejected["ok"] and rejected["error_code"] == "TRAFFIC_DUPLICATE_COUNTER_KEY"
    assert "state" not in rejected and "script_result" not in rejected and "private-key" not in json.dumps(rejected)


def test_collect_traffic_from_script_reads_json_payload(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-2")

    class _FakeScriptResult:
        def __init__(self) -> None:
            self.ok = True
            self.stdout = json.dumps(
                {
                    "counters": [
                        {
                            "counter_key": "lan-2:vpn",
                            "subject_id": "lan-2",
                            "path": "vpn",
                            "rx_bytes": 50,
                            "tx_bytes": 10,
                        }
                    ]
                }
            )
            self.stderr = ""

        def to_dict(self) -> dict[str, object]:
            return {"ok": True}

    monkeypatch.setattr(
        "fwrouter_api.services.traffic.DEFAULT_SCRIPT_RUNNER.run",
        lambda script_id, extra_args=None: _FakeScriptResult(),
    )

    result = collect_traffic_from_script(dry_run=False, collector="pytest-script")

    assert result["ok"] is True
    assert result["script_id"] == "traffic_collect"
    assert result["processed_count"] == 1


def test_traffic_collect_job_result_is_compact(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-compact")

    class _FakeScriptResult:
        ok = True
        stdout = json.dumps(
            {
                "counters": [
                    {
                        "counter_key": "lan-compact:vpn",
                        "subject_id": "lan-compact",
                        "path": "vpn",
                        "rx_bytes": 50,
                        "tx_bytes": 10,
                    }
                ]
            }
        )
        stderr = ""

        def to_dict(self) -> dict[str, object]:
            return {
                "script_id": "traffic_collect",
                "returncode": 0,
                "stdout": self.stdout,
                "stderr": self.stderr,
                "duration_seconds": 0.01,
                "ok": True,
            }

    monkeypatch.setattr(
        "fwrouter_api.services.traffic.DEFAULT_SCRIPT_RUNNER.run",
        lambda script_id, extra_args=None: _FakeScriptResult(),
    )

    result = traffic_accounting_collect_handler(
        {
            "job_id": "job-compact",
            "input": {
                "collector": "pytest-script",
                "dry_run": False,
                "use_script": True,
                "script_id": "traffic_collect",
            },
        }
    )

    traffic = result["traffic"]
    assert traffic["processed_count"] == 1
    assert "processed" not in traffic
    assert "stdout" not in traffic["script_result"]
    assert traffic["script_result"]["returncode"] == 0


def test_traffic_state_exposes_signal_freshness(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-state")

    baseline = get_traffic_accounting_state()
    assert baseline["default_use_script"] is True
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
    assert current["source"] == "traffic_collect_script"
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


def test_record_traffic_samples_maps_tailscale_named_counters_to_tailscale_node_subjects(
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
            VALUES (?, 'tailscale_node', ?, ?, 'global', 'active', 1)
            """,
            ("tailscale-node:18", "tailscale-node:18", "peer-18"),
        )

    result = record_traffic_samples(
        [
            {
                "counter_key": "nft:counter:cnt_tailscale_node_18_vpn_tx",
                "rx_bytes": 150,
                "tx_bytes": 0,
            },
            {
                "counter_key": "nft:counter:cnt_tailscale_node_18_vpn_rx",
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
    assert processed_by_key["nft:counter:cnt_tailscale_node_18_vpn_tx"]["subject_id"] == "tailscale-node:18"
    assert processed_by_key["nft:counter:cnt_tailscale_node_18_vpn_tx"]["tx_bytes"] == 150
    assert processed_by_key["nft:counter:cnt_tailscale_node_18_vpn_tx"]["rx_bytes"] == 0
    assert processed_by_key["nft:counter:cnt_tailscale_node_18_vpn_rx"]["subject_id"] == "tailscale-node:18"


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


def test_record_traffic_samples_deduplicates_repeated_invalid_sample_logs(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    payload = [
        {
            "counter_key": "nft:counter:cnt_tailscale_node_18_vpn_tx",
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


def test_traffic_collect_script_reads_global_vpn_mark_and_xray_stats(tmp_path: Path) -> None:
    config_path = tmp_path / "xray-config.json"
    config_path.write_text(
        json.dumps(
            {
                "api": {
                    "tag": "fwrouter-api",
                    "services": ["StatsService"],
                },
                "inbounds": [
                    {
                        "tag": "vless-ws",
                        "protocol": "vless",
                        "settings": {
                            "clients": [
                                {
                                    "id": "uuid-1",
                                    "email": "stats@example.test",
                                    "fwrouterBinding": {
                                        "subject_id": "xray:uuid-1",
                                    },
                                },
                                {
                                    "id": "uuid-without-binding",
                                    "email": "unbound-stats@example.test",
                                }
                            ]
                        },
                    },
                    {
                        "tag": "fwrouter-api",
                        "listen": "127.0.0.1",
                        "port": 10085,
                        "protocol": "dokodemo-door",
                        "settings": {"address": "127.0.0.1"},
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    (fake_bin / "nft").write_text(
        """#!/bin/sh
if [ "$1" = "list" ] && [ "$2" = "table" ]; then
cat <<'EOF'
table inet fwrouter_v2 {
  chain prerouting {
    counter packets 10 bytes 321 comment "global direct path"
    counter packets 20 bytes 654 comment "fwrouter vpn mark tcp:5202"
  }
}
EOF
elif [ "$1" = "-j" ] && [ "$2" = "list" ] && [ "$3" = "counters" ]; then
  printf '{"nftables":[]}'
else
  exit 1
fi
""",
        encoding="utf-8",
    )
    (fake_bin / "docker").write_text(
        """#!/bin/sh
cat <<'EOF'
{"stat":[
  {"name":"user>>>stats@example.test>>>traffic>>>downlink","value":1234},
  {"name":"user>>>stats@example.test>>>traffic>>>uplink","value":567},
  {"name":"user>>>unbound-stats@example.test>>>traffic>>>downlink","value":4321},
  {"name":"user>>>unbound-stats@example.test>>>traffic>>>uplink","value":765}
]}
EOF
""",
        encoding="utf-8",
    )
    (fake_bin / "curl").write_text(
        """#!/bin/sh
exit 1
""",
        encoding="utf-8",
    )

    for executable in ("nft", "docker", "curl"):
        path = fake_bin / executable
        path.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["FWROUTER_XRAY_CONFIG"] = str(config_path)
    env["FWROUTER_MIHOMO_CONFIG"] = str(tmp_path / "missing-mihomo.yaml")

    completed = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "host/libexec/fwrouter/traffic-collect.sh")],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    counters = {item["counter_key"]: item for item in payload["counters"]}

    assert counters["fwrouter:global:direct"]["rx_bytes"] == 321
    assert counters["fwrouter:global:vpn"]["rx_bytes"] == 654
    assert counters["xray:subject:xray:uuid-1"]["subject_id"] == "xray:uuid-1"
    assert counters["xray:subject:xray:uuid-1"]["path"] == "vpn"
    assert counters["xray:subject:xray:uuid-1"]["rx_bytes"] == 1234
    assert counters["xray:subject:xray:uuid-1"]["tx_bytes"] == 567
    assert counters["xray:subject:xray:uuid-1"]["metadata"]["source"] == "xray_api"
    assert counters["xray:subject:xray:uuid-1"]["metadata"]["scope"] == "client"
    assert counters["xray:subject:xray:uuid-without-binding"]["subject_id"] == "xray:uuid-without-binding"
    assert counters["xray:subject:xray:uuid-without-binding"]["path"] == "vpn"
    assert counters["xray:subject:xray:uuid-without-binding"]["rx_bytes"] == 4321
    assert counters["xray:subject:xray:uuid-without-binding"]["tx_bytes"] == 765

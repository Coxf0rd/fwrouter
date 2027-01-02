from __future__ import annotations
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database


import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from threading import Event, Thread, current_thread
from types import SimpleNamespace
import pytest

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache
from fwrouter_api.services.logs import list_technical_logs
from fwrouter_api.services.modules import get_module_state, set_module_desired_state
from fwrouter_api.services.runtime_convergence import (
    _reset_runtime_convergence_state_for_tests,
    run_runtime_convergence_check,
)
from fwrouter_api.services.servers import ensure_routing_global_state
from fwrouter_api.services.traffic import record_traffic_samples
from fwrouter_api.services.ui_state_logs import _summarize_log_event
from fwrouter_api.services import watchdog as watchdog_service
from fwrouter_api.services.watchdog import (
    detect_recent_vpn_traffic_attempts,
    _watchdog_traffic_failure_confirmation,
    _reset_watchdog_traffic_failure_candidate,
    run_vpn_watchdog_check,
    run_vpn_watchdog_auto_check,
    start_watchdog_scheduler,
    stop_watchdog_scheduler,
)
from fwrouter_api.services.watchdog_failure_state import get_recovery_pending, set_recovery_pending
from fwrouter_api.services.watchdog_decision_logs import (
    should_write_watchdog_issue_log,
    write_watchdog_decision_log,
)
from fwrouter_api.services.watchdog_scheduler import _next_interval_seconds


def _configure_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    clear_live_probe_cache()
    _reset_runtime_convergence_state_for_tests()
    _reset_watchdog_traffic_failure_candidate()
    watchdog_service._WATCHDOG_ISSUE_LOGGED_AT_BY_FINGERPRINT.clear()
    watchdog_service._WATCHDOG_LAST_FAILURE_FINGERPRINT = None
    watchdog_service._WATCHDOG_LAST_FAILURE_LOGGED_AT = None
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.get_last_runtime_convergence_status",
        lambda **kwargs: {
            "ok": True,
            "status": "ok",
            "checked": True,
            "repaired": False,
            "dnsmasq": {"ok": True, "restart_required": False},
            "dataplane": {"ok": True, "action": "none", "drift_detected": False},
        },
    )


def _enable_watchdog_runtime_projection(monkeypatch) -> None:
    # These cases exercise watchdog decisions and their module readback, not
    # the configured-disabled scheduler projection.
    monkeypatch.setenv("FWROUTER_WATCHDOG_SCHEDULER_ENABLED", "true")
    get_settings.cache_clear()


def _mock_successful_full_health_refresh(monkeypatch) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.full_health_refresh",
        lambda self, **kwargs: {"ok": True, "supported": True, "logical_servers": 1},
    )


def test_watchdog_active_quality_threshold_env_aliases(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "2500")
    monkeypatch.delenv("FWROUTER_WATCHDOG_ACTIVE_PROBE_MAX_LATENCY_MS", raising=False)
    get_settings.cache_clear()
    assert get_settings().watchdog_active_quality_max_latency_ms == 2500

    monkeypatch.delenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", raising=False)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_PROBE_MAX_LATENCY_MS", "3500")
    get_settings.cache_clear()
    assert get_settings().watchdog_active_quality_max_latency_ms == 3500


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


def _set_global_vpn_auto(active_auto_server_id: str = "srv-1") -> None:
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES (?, ?, 'pytest', 'active')
            """,
            (active_auto_server_id, active_auto_server_id),
        )
        connection.execute(
            "INSERT OR IGNORE INTO server_preferences (server_id, vpn_auto, global_list) VALUES (?, 1, 1)",
            (active_auto_server_id,),
        )
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'vpn',
                applied_mode = 'vpn',
                server_mode = 'auto',
                active_auto_server_id = ?,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (active_auto_server_id,),
        )


def _record_vpn_activity(subject_id: str) -> None:
    counter_slug = subject_id.replace(":", "_").replace("-", "_")
    record_traffic_samples(
        [
            {
                "counter_key": f"nft:counter:cnt_{counter_slug}_vpn_rx",
                "subject_id": subject_id,
                "path": "vpn",
                "rx_bytes": 100,
                "tx_bytes": 0,
                "metadata": {"source": "nftables"},
            },
            {
                "counter_key": f"nft:counter:cnt_{counter_slug}_vpn_tx",
                "subject_id": subject_id,
                "path": "vpn",
                "rx_bytes": 50,
                "tx_bytes": 0,
                "metadata": {"source": "nftables"},
            },
        ],
        collector="pytest",
        dry_run=False,
    )
    record_traffic_samples(
        [
            {
                "counter_key": f"nft:counter:cnt_{counter_slug}_vpn_rx",
                "subject_id": subject_id,
                "path": "vpn",
                "rx_bytes": 150,
                "tx_bytes": 0,
                "metadata": {"source": "nftables"},
            },
            {
                "counter_key": f"nft:counter:cnt_{counter_slug}_vpn_tx",
                "subject_id": subject_id,
                "path": "vpn",
                "rx_bytes": 80,
                "tx_bytes": 0,
                "metadata": {"source": "nftables"},
            },
        ],
        collector="pytest",
        dry_run=False,
    )


def _configure_confirmed_watchdog_stall(
    monkeypatch,
    *,
    active_server_id: str,
    decision_prefix: str = "decision",
    fake_now: dict[str, datetime] | None = None,
) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": active_server_id},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": (fake_now["value"].isoformat() if fake_now else "2026-07-01T00:00:30+00:00"),
            "decision_id": (
                f"{decision_prefix}-{fake_now['value'].isoformat()}" if fake_now else f"{decision_prefix}-static"
            ),
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {
            "confirmed": True,
            "reason": "stalled_traffic_confirmed",
            "server_id": kwargs.get("active_server_id"),
            "path_key": kwargs.get("path_key"),
        },
    )


def _insert_vpn_counter_snapshot(
    *,
    counter_key: str,
    subject_id: str,
    collected_at: str,
    rx_delta: int,
    tx_delta: int,
    rx_bytes: int | None = None,
    tx_bytes: int | None = None,
    source: str = "nftables",
    metadata_extra: dict[str, object] | None = None,
) -> None:
    metadata = {
        "rx_delta": rx_delta,
        "tx_delta": tx_delta,
        "source": source,
        "activity_observed": rx_delta > 0 or tx_delta > 0,
    }
    metadata.update(metadata_extra or {})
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
            VALUES (?, ?, 'vpn', ?, ?, ?, json(?))
            ON CONFLICT(counter_key) DO UPDATE SET
                subject_id = excluded.subject_id,
                path = excluded.path,
                rx_bytes = excluded.rx_bytes,
                tx_bytes = excluded.tx_bytes,
                collected_at = excluded.collected_at,
                metadata_json = excluded.metadata_json
            """,
            (
                counter_key,
                subject_id,
                rx_bytes if rx_bytes is not None else rx_delta,
                tx_bytes if tx_bytes is not None else tx_delta,
                collected_at,
                json.dumps(metadata),
            ),
        )


def test_watchdog_timestamp_parsing_for_failure_state_and_traffic_signal() -> None:
    from fwrouter_api.services import watchdog_traffic_signal as signal

    for parse in (watchdog_service._parse_timestamp, signal._parse_timestamp):
        assert parse(None) is None
        assert parse("") is None
        assert parse("invalid") is None
        assert parse("2026-07-01T12:00:00").isoformat() == "2026-07-01T12:00:00+00:00"
        assert parse("2026-07-01T12:00:00Z").isoformat() == "2026-07-01T12:00:00+00:00"
        assert parse("2026-07-01T12:00:00+03:00").isoformat() == "2026-07-01T12:00:00+03:00"


def test_detect_recent_vpn_traffic_attempts_uses_whole_selected_batch(monkeypatch, tmp_path):
    from fwrouter_api.services import watchdog_traffic_signal as signal

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-batch")
    now = datetime(2026, 12, 1, 0, 3, tzinfo=timezone.utc)
    owner = {"connection_id": "metrics", "runtime_type": "fw_metrics"}
    identity = signal._traffic_owner_identity(owner)
    monkeypatch.setattr(signal, "get_external_traffic_accounting_owner", lambda: owner)
    sampled = (now - timedelta(seconds=20)).isoformat()

    def insert(key, metadata):
        _insert_vpn_counter_snapshot(
            counter_key=f"nft:counter:cnt_lan_{key}_vpn_tx", subject_id="lan-batch",
            collected_at=now.isoformat(), rx_delta=0, tx_delta=1, metadata_extra=metadata,
        )

    insert("native", {})
    insert("old", {"accounting_owner_identity": "previous", "source_sampled_at": sampled})
    insert("delayed", {"accounting_owner_identity": identity,
                       "source_sampled_at": (now - timedelta(seconds=91)).isoformat()})

    def read():
        return signal.detect_recent_vpn_traffic_attempts(window_seconds=75, now_fn=lambda: now)

    assert read()["safe_for_watchdog_auto"] is False
    metadata = json.dumps({"source": "nftables", "tx_delta": 1, "accounting_owner_identity": identity,
                           "source_sampled_at": sampled})
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO traffic_counter_snapshots
               (counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json)
               VALUES (?, 'lan-batch', 'vpn', 0, 1, ?, ?)""",
            [(f"nft:counter:cnt_lan_{i}_vpn_tx", now.isoformat(), metadata) for i in range(202)],
        )
    result = read()
    assert result["latest_samples_count"] == 202
    assert result["authoritative_tx_delta"] == 202
    assert result["last_collected_age_seconds"] == 20
    assert result["safe_for_watchdog_auto"] is True

    with monkeypatch.context() as patch:
        patch.setattr(signal, "MAX_ACCOUNTING_SAMPLES", 200)
        assert read()["safe_for_watchdog_auto"] is False
    versions = iter([owner, None])
    monkeypatch.setattr(signal, "get_external_traffic_accounting_owner", lambda: next(versions))
    assert read()["safe_for_watchdog_auto"] is False


def test_detect_recent_vpn_traffic_attempts_uses_deltas(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-traffic")
    _record_vpn_activity("lan-traffic")

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["observed"] is True
    assert signal["active_samples_count"] >= 1
    assert signal["checked_samples_count"] >= 1
    assert any(sample["activity_observed"] for sample in signal["samples"])


def test_detect_recent_vpn_traffic_attempts_uses_latest_snapshot_for_failure_signal(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-old")
    _seed_subject("lan-current")
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._utc_now",
        lambda: datetime(2026, 7, 1, 0, 1, 5, tzinfo=timezone.utc),
    )

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_old_vpn_rx",
        subject_id="lan-old",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=250,
        tx_delta=0,
    )
    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_current_vpn_tx",
        subject_id="lan-current",
        collected_at="2026-07-01T00:01:00+00:00",
        rx_delta=0,
        tx_delta=100,
    )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["total_rx_delta"] == 250
    assert signal["total_tx_delta"] == 100
    assert signal["latest_rx_delta"] == 0
    assert signal["latest_tx_delta"] == 100
    assert signal["authoritative_rx_delta"] == 0
    assert signal["authoritative_tx_delta"] == 100
    assert signal["traffic_stalled"] is True


def test_detect_recent_vpn_traffic_attempts_ignores_xray_profile_responses(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-stalled")
    collected_at = datetime.now(timezone.utc).isoformat()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode, runtime_state, is_active
            )
            VALUES ('fwrouter:global', 'fwrouter', 'fwrouter:global', 'FWRouter global traffic', 'direct', 'running', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'nft:counter:cnt_lan_stalled_vpn_tx',
                'lan-stalled',
                'vpn',
                0,
                100,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps({"rx_delta": 0, "tx_delta": 100, "source": "nftables", "activity_observed": True}),
            ),
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode, runtime_state, is_active
            )
            VALUES ('xray:healthy-profile', 'xray', 'xray:healthy-profile', 'Xray profile', 'enabled', 'active', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'xray:subject:xray:healthy-profile',
                'xray:healthy-profile',
                'vpn',
                1000,
                10,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps({"rx_delta": 1000, "tx_delta": 10, "source": "xray_api", "activity_observed": True}),
            ),
        )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["observed"] is True
    assert signal["total_tx_delta"] == 100
    assert signal["total_rx_delta"] == 0
    assert signal["traffic_stalled"] is True
    assert signal["ignored_samples_count"] == 1
    assert signal["ignored_samples"][0]["subject_id"] == "xray:healthy-profile"


def test_detect_recent_vpn_traffic_attempts_uses_explicit_adapter_response_fallback_when_nft_rx_is_absent(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-stalled")
    collected_at = datetime.now(timezone.utc).isoformat()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode, runtime_state, is_active
            )
            VALUES ('fwrouter:global', 'fwrouter', 'fwrouter:global', 'FWRouter global traffic', 'direct', 'running', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'nft:counter:cnt_lan_stalled_vpn_tx',
                'lan-stalled',
                'vpn',
                0,
                100,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps({"rx_delta": 0, "tx_delta": 100, "source": "nftables", "activity_observed": True}),
            ),
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'external-adapter:global',
                'fwrouter:global',
                'vpn',
                1000,
                10,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps(
                    {
                        "rx_delta": 1000,
                        "tx_delta": 10,
                        "source": "external_adapter",
                        "watchdog_signal": "adapter_response",
                        "connection_type": "external_vpn_module",
                        "activity_observed": True,
                    }
                ),
            ),
        )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["observed"] is True
    assert signal["total_rx_delta"] == 1000
    assert signal["total_tx_delta"] == 110
    assert signal["dataplane_rx_delta"] == 0
    assert signal["dataplane_tx_delta"] == 100
    assert signal["adapter_rx_delta"] == 1000
    assert signal["adapter_tx_delta"] == 10
    assert signal["authoritative_rx_delta"] == 1000
    assert signal["authoritative_tx_delta"] == 100
    assert signal["authoritative_response_source"] == "adapter_fallback"
    assert signal["response_observed"] is True
    assert signal["traffic_stalled"] is False


def test_detect_recent_vpn_traffic_attempts_correlates_independent_collectors(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_SIGNAL_CORRELATION_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _seed_subject("lan-correlated")
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._utc_now",
        lambda: datetime(2026, 7, 1, 0, 0, 20, tzinfo=timezone.utc),
    )

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_correlated_vpn_tx",
        subject_id="lan-correlated",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=0,
        tx_delta=1000,
    )
    _insert_vpn_counter_snapshot(
        counter_key="external-adapter:correlated",
        subject_id="lan-correlated",
        collected_at="2026-07-01T00:00:08+00:00",
        rx_delta=800,
        tx_delta=0,
        source="external_adapter",
        metadata_extra={
            "watchdog_signal": "adapter_response",
            "connection_type": "external_vpn_module",
        },
    )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["path_state"] == "healthy"
    assert signal["authoritative_tx_delta"] == 1000
    assert signal["authoritative_rx_delta"] == 800
    assert signal["authoritative_response_source"] == "adapter_fallback"
    assert signal["traffic_stalled"] is False
    assert signal["current_observation"]["correlation_seconds"] == 30
    assert signal["current_observation"]["tx_observed_at"] == "2026-07-01T00:00:00+00:00"
    assert signal["current_observation"]["rx_observed_at"] == "2026-07-01T00:00:08+00:00"
    assert signal["decision_id"]


def test_detect_recent_vpn_traffic_attempts_does_not_correlate_old_adapter_rx(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_SIGNAL_CORRELATION_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _seed_subject("lan-old-adapter")
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._utc_now",
        lambda: datetime(2026, 7, 1, 0, 0, 10, tzinfo=timezone.utc),
    )

    _insert_vpn_counter_snapshot(
        counter_key="external-adapter:old",
        subject_id="lan-old-adapter",
        collected_at="2026-06-30T23:58:00+00:00",
        rx_delta=800,
        tx_delta=0,
        source="external_adapter",
        metadata_extra={
            "watchdog_signal": "adapter_response",
            "connection_type": "external_vpn_module",
        },
    )
    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_old_adapter_vpn_tx",
        subject_id="lan-old-adapter",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=0,
        tx_delta=1000,
    )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["path_state"] == "suspected_failure"
    assert signal["total_rx_delta"] == 800
    assert signal["authoritative_rx_delta"] == 0
    assert signal["authoritative_tx_delta"] == 1000
    assert signal["authoritative_response_source"] == "none"
    assert signal["traffic_stalled"] is True


def test_detect_recent_vpn_traffic_attempts_decision_id_is_stable_for_same_observation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-decision")
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._utc_now",
        lambda: datetime(2026, 7, 1, 0, 0, 10, tzinfo=timezone.utc),
    )

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_decision_vpn_tx",
        subject_id="lan-decision",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=0,
        tx_delta=1000,
    )

    first = detect_recent_vpn_traffic_attempts(window_seconds=300)
    second = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert first["decision_id"] == second["decision_id"]
    assert first["path_state"] == "suspected_failure"


def test_detect_recent_vpn_traffic_attempts_ignores_non_vpn_external_adapter_signal(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-stalled")
    collected_at = datetime.now(timezone.utc).isoformat()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'external-network-source:global',
                'lan-stalled',
                'vpn',
                1000,
                10,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps(
                    {
                        "rx_delta": 1000,
                        "tx_delta": 10,
                        "source": "external_adapter",
                        "watchdog_signal": "adapter_response",
                        "connection_type": "external_network_source",
                        "activity_observed": True,
                    }
                ),
            ),
        )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["observed"] is False
    assert signal["ignored_samples_count"] == 1
    assert signal["ignored_samples"][0]["counter_key"] == "external-network-source:global"


def test_detect_recent_vpn_traffic_attempts_treats_global_vpn_mark_as_outbound(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-stalled")
    collected_at = datetime.now(timezone.utc).isoformat()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode, runtime_state, is_active
            )
            VALUES ('fwrouter:global', 'fwrouter', 'fwrouter:global', 'FWRouter global traffic', 'direct', 'running', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'nft:counter:cnt_lan_stalled_vpn_tx',
                'lan-stalled',
                'vpn',
                0,
                100,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps({"rx_delta": 0, "tx_delta": 100, "source": "nftables", "activity_observed": True}),
            ),
        )
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            )
            VALUES (
                'fwrouter:global:vpn',
                'fwrouter:global',
                'vpn',
                1000,
                0,
                ?,
                ?
            )
            """,
            (
                collected_at,
                json.dumps(
                    {
                        "rx_delta": 1000,
                        "tx_delta": 0,
                        "source": "nftables",
                        "scope": "global",
                        "activity_observed": True,
                    }
                ),
            ),
        )

    signal = detect_recent_vpn_traffic_attempts(window_seconds=300)

    assert signal["total_rx_delta"] == 1000
    assert signal["total_tx_delta"] == 100
    assert signal["dataplane_rx_delta"] == 0
    assert signal["dataplane_tx_delta"] == 1100
    assert signal["authoritative_rx_delta"] == 0
    assert signal["authoritative_tx_delta"] == 1100
    assert signal["authoritative_response_source"] == "none"
    assert signal["response_observed"] is False
    assert signal["traffic_stalled"] is True


@pytest.mark.parametrize("handoff", ["disable", "bypass", "unchanged"])
def test_late_watchdog_failure_respects_current_owner(monkeypatch, tmp_path, handoff):
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    set_module_desired_state("watchdog", "enabled", run_now=False)
    logs = []

    def interrupted_check(**kwargs):
        if handoff == "disable":
            set_module_desired_state("watchdog", "disabled", run_now=False)
        elif handoff == "bypass":
            with db_session() as db:
                db.execute("UPDATE modules SET runtime_state='paused' WHERE module_name IN ('core','watchdog')")
        raise RuntimeError("private.example.invalid")

    monkeypatch.setattr(watchdog_service, "run_vpn_watchdog_auto_check", interrupted_check)
    monkeypatch.setattr(watchdog_service, "_should_write_watchdog_issue_log", lambda _: True)
    monkeypatch.setattr(watchdog_service, "write_technical_log", lambda **row: logs.append(row))
    result = watchdog_service.run_watchdog_scheduler_tick()
    module = get_module_state("watchdog")
    assert result["error_code"] == "WATCHDOG_SCHEDULER_FAILED"
    assert module["runtime_state"] == {"disable": "stopped", "bypass": "paused", "unchanged": "failed"}[handoff]
    assert module["error_code"] == (result["error_code"] if handoff == "unchanged" else None)
    assert logs and "private.example.invalid" not in repr((logs, result, module))


def test_watchdog_auto_check_pauses_when_global_mode_is_not_vpn(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()

    set_module_desired_state("watchdog", "enabled", run_now=False)

    result = run_vpn_watchdog_auto_check()
    module = get_module_state("watchdog")

    assert result["ok"] is True
    assert result["status"] == "paused_not_vpn"
    assert module is not None
    assert module["runtime_state"] == "paused"


def test_watchdog_auto_check_marks_module_running_on_healthy_path(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    _seed_subject("lan-vpn")
    _set_global_vpn_auto("srv-healthy")
    _record_vpn_activity("lan-vpn")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-healthy"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
            "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": "srv-healthy",
            "status": "success",
            "last_ping_ms": 42,
            "latency_label": "42 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=False,
        traffic_window_seconds=300,
    )
    module = get_module_state("watchdog")

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert result["traffic_signal"]["observed"] is True
    assert result["traffic_signal"]["response_observed"] is True
    assert result["active_target_id"] == "srv-healthy"
    assert result["failover_supported"] is True
    assert result.get("cooldown_active") is not True
    assert result["active_check"]["ok"] is True
    assert result["active_check"]["last_ping_ms"] == 42
    assert module is not None
    assert module["runtime_state"] == "running"


def test_watchdog_auto_check_reuses_fresh_successful_active_ping(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-cached")
    _set_global_vpn_auto("srv-cached")
    _record_vpn_activity("lan-cached")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO server_ping_state (
                server_id,
                status,
                last_ping_ms,
                checked_at,
                checked_by
            )
            VALUES ('srv-cached', 'success', 33, CURRENT_TIMESTAMP, 'pytest')
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-cached"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("fresh ping must be reused")),
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=False,
        traffic_window_seconds=300,
    )

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert result["active_check"]["cached"] is True
    assert result["active_check"]["last_ping_ms"] == 33


def test_watchdog_auto_check_suppresses_failover_when_healthy_traffic_has_degraded_active_quality(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "3000")
    get_settings.cache_clear()
    initialize_database()
    _seed_subject("lan-degraded")
    _set_global_vpn_auto("srv-degraded")
    _record_vpn_activity("lan-degraded")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-degraded"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": "srv-degraded",
            "status": "success",
            "last_ping_ms": 4500,
            "latency_label": "4500 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("healthy traffic must suppress active-quality failover")
        ),
    )

    result = run_vpn_watchdog_auto_check(allow_switch=False, traffic_window_seconds=300)
    module = get_module_state("watchdog")

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert result["path_state"] == "traffic_healthy"
    assert result["allow_switch"] is False
    assert result["action"] == "none"
    assert result["selector"] is None
    assert result["active_check"]["ok"] is True
    assert result["active_check"]["last_ping_ms"] == 4500
    assert result["traffic_signal"]["response_observed"] is True
    assert module is not None
    assert module["runtime_state"] == "running"


def test_watchdog_auto_check_does_not_apply_failover_when_healthy_traffic_has_degraded_active_quality(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "3000")
    get_settings.cache_clear()
    initialize_database()
    _seed_subject("lan-degraded-apply")
    _set_global_vpn_auto("srv-degraded")
    _record_vpn_activity("lan-degraded-apply")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-degraded"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": False,
            "server_id": "srv-degraded",
            "status": "timeout",
            "last_ping_ms": None,
            "latency_label": "timeout",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": "WATCHDOG_ACTIVE_TIMEOUT",
            "error_message": "Active server timeout.",
            "updated_state": kwargs.get("update_state", False),
        },
    )

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("healthy traffic must suppress active-quality failover")
        ),
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert result["path_state"] == "traffic_healthy"
    assert result["allow_switch"] is False
    assert result["action"] == "none"
    assert result["selector"] is None
    assert result["cooldown_active"] is False
    assert result["traffic_signal"]["response_observed"] is True


def test_watchdog_auto_check_soft_degraded_quality_switches_after_confirmation_window(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "3000")
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_CONFIRM_SECONDS", "30")
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_BAD_CHECKS", "2")
    monkeypatch.setenv("FWROUTER_WATCHDOG_FAILOVER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-soft-degraded")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    selector_calls: list[dict[str, object]] = []

    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-soft-degraded"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": fake_now["value"].isoformat(),
            "decision_id": f"soft-{int(fake_now['value'].timestamp())}",
            "total_rx_delta": 100,
            "total_tx_delta": 120,
            "authoritative_rx_delta": 100,
            "authoritative_tx_delta": 120,
            "response_observed": True,
            "outbound_observed": True,
            "traffic_stalled": False,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": False,
            "server_id": "srv-soft-degraded",
            "status": "timeout",
            "last_ping_ms": None,
            "latency_label": "timeout",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": "WATCHDOG_ACTIVE_TIMEOUT",
            "error_message": "Active server timeout.",
            "updated_state": kwargs.get("update_state", False),
        },
    )

    def fake_select_vpn_auto_server(**kwargs):
        selector_calls.append(kwargs)
        return {
            "ok": True,
            "applied": True,
            "active_before": "srv-soft-degraded",
            "active_after": "srv-soft-next",
            "selected_server_id": "srv-soft-next",
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", fake_select_vpn_auto_server)

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 10, tzinfo=timezone.utc)
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 31, tzinfo=timezone.utc)
    third = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 40, tzinfo=timezone.utc)
    confirmed = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300, log_events=True)

    assert [item["status"] for item in (first, second, third, confirmed)] == ["healthy_traffic"] * 4
    assert all(item["action"] == "none" for item in (first, second, third, confirmed))
    assert selector_calls == []


def test_watchdog_auto_check_partial_degradation_requires_rolling_window_majority(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "3000")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-partial")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    degraded = {"value": True}

    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-partial"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": fake_now["value"].isoformat(),
            "decision_id": f"partial-{int(fake_now['value'].timestamp())}",
            "total_rx_delta": 100,
            "total_tx_delta": 120,
            "authoritative_rx_delta": 100,
            "authoritative_tx_delta": 120,
            "response_observed": True,
            "outbound_observed": True,
            "traffic_stalled": False,
        },
    )

    def fake_check_active_server_delay(**kwargs):
        if degraded["value"]:
            return {
                "ok": False,
                "server_id": "srv-partial",
                "status": "timeout",
                "last_ping_ms": None,
                "latency_label": "timeout",
                "checked_by": kwargs.get("checked_by"),
                "test_url": "https://example.test/generate_204",
                "timeout_ms": kwargs.get("timeout_ms"),
                "error_code": "WATCHDOG_ACTIVE_TIMEOUT",
                "error_message": "Active server timeout.",
                "updated_state": kwargs.get("update_state", False),
            }
        return {
            "ok": True,
            "server_id": "srv-partial",
            "status": "success",
            "last_ping_ms": 25,
            "latency_label": "25 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    selector_calls: list[dict[str, object]] = []
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.check_server_delay", fake_check_active_server_delay)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: selector_calls.append(kwargs) or {
            "ok": True,
            "applied": True,
            "active_before": "srv-partial",
            "active_after": "srv-next",
            "selected_server_id": "srv-next",
        },
    )

    first_bad = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 1, 0, tzinfo=timezone.utc)
    second_bad = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    degraded["value"] = False
    fake_now["value"] = datetime(2026, 7, 1, 0, 1, 30, tzinfo=timezone.utc)
    good = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    degraded["value"] = True
    fake_now["value"] = datetime(2026, 7, 1, 0, 2, 0, tzinfo=timezone.utc)
    third_bad = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert first_bad["status"] == "healthy_traffic"
    assert second_bad["status"] == "healthy_traffic"
    assert good["status"] == "healthy_traffic"
    assert third_bad["status"] == "healthy_traffic"
    assert selector_calls == []


def test_watchdog_auto_check_soft_degraded_quality_recovers_after_good_checks(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_MAX_LATENCY_MS", "3000")
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_CONFIRM_SECONDS", "30")
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_BAD_CHECKS", "2")
    monkeypatch.setenv("FWROUTER_WATCHDOG_ACTIVE_QUALITY_RECOVERY_CHECKS", "2")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-soft-recover")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    check_state = {"degraded": True}

    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-soft-recover"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": fake_now["value"].isoformat(),
            "decision_id": f"recover-{int(fake_now['value'].timestamp())}",
            "total_rx_delta": 100,
            "total_tx_delta": 120,
            "authoritative_rx_delta": 100,
            "authoritative_tx_delta": 120,
            "response_observed": True,
            "outbound_observed": True,
            "traffic_stalled": False,
        },
    )

    def fake_check_active_server_delay(**kwargs):
        if check_state["degraded"]:
            return {
                "ok": True,
                "server_id": "srv-soft-recover",
                "status": "success",
                "last_ping_ms": 4500,
                "latency_label": "4500 ms",
                "checked_by": kwargs.get("checked_by"),
                "test_url": "https://example.test/generate_204",
                "timeout_ms": kwargs.get("timeout_ms"),
                "error_code": None,
                "error_message": None,
                "updated_state": kwargs.get("update_state", False),
            }
        return {
            "ok": True,
            "server_id": "srv-soft-recover",
            "status": "success",
            "last_ping_ms": 25,
            "latency_label": "25 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.check_server_delay", fake_check_active_server_delay)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("recovered soft degradation must not switch")),
    )

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 10, tzinfo=timezone.utc)
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    check_state["degraded"] = False
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 20, tzinfo=timezone.utc)
    first_good = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 30, tzinfo=timezone.utc)
    second_good = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert first["status"] == "healthy_traffic"
    assert second["status"] == "healthy_traffic"
    assert first_good["status"] == "healthy_traffic"
    assert second_good["status"] == "healthy_traffic"
    with db_session() as connection:
        row = connection.execute("SELECT failure_candidate_json FROM watchdog_state WHERE id = 1").fetchone()
    assert row is None or row["failure_candidate_json"] is None


def test_watchdog_auto_check_marks_module_degraded_on_fail_open(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    _seed_subject("lan-fail")
    _set_global_vpn_auto("srv-fail")
    _record_vpn_activity("lan-fail")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _mock_successful_full_health_refresh(monkeypatch)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-fail"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:30+00:00",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {
            "confirmed": True,
            "reason": "stalled_traffic_confirmed",
            "server_id": kwargs.get("active_server_id"),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": False,
            "server_id": kwargs.get("server_id"),
            "status": "failed",
            "last_ping_ms": None,
            "active_member_id": None,
            "error_code": "RUNTIME_LOGICAL_PROBE_FAILED",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": False,
            "reason": kwargs.get("reason"),
            "apply": kwargs.get("apply", False),
            "selected_server_id": None,
            "selected_server_name": None,
            "fail_open_direct_recommended": True,
        },
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=True,
        traffic_window_seconds=300,
    )
    module = get_module_state("watchdog")

    assert result["ok"] is False
    assert result["status"] == "fail_open_direct_recommended"
    assert result["active_check"]["source"] == "traffic_counter_snapshots"
    assert module is not None
    assert module["runtime_state"] == "degraded"
    assert module["error_code"] == "WATCHDOG_FAIL_OPEN_DIRECT_RECOMMENDED"


def test_manual_watchdog_requires_confirmation_before_runtime(monkeypatch) -> None:
    from fwrouter_api.routes.watchdog import VpnWatchdogCheckRequest, check_vpn_watchdog_endpoint

    monkeypatch.setattr(
        watchdog_service, "active_runtime_adapter_selection",
        lambda _role: pytest.fail("Unconfirmed switch reached runtime selection"),
    )
    response = check_vpn_watchdog_endpoint(VpnWatchdogCheckRequest(allow_switch=True))

    assert response.ok is False
    assert response.data == {}
    assert response.error["code"] == "WATCHDOG_SWITCH_CONFIRMATION_REQUIRED"


@pytest.mark.parametrize("case", [
    "managed", "managed-unavailable", "external-idle", "external-passive",
    "external-incomplete", "external-read-error", "external-selector", "external-manual-alias", "external-disabled",
    "external-empty-state", "external-nonobject", "external-refused", "external-missing-target",
    "external-bad-ok-type", "external-conflicting-mode", "external-conflicting-target", "external-bad-alias",
])
def test_manual_watchdog_runtime_authority(monkeypatch, tmp_path: Path, case: str) -> None:
    from contextlib import nullcontext
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.routes.watchdog import VpnWatchdogCheckRequest, check_vpn_watchdog_endpoint
    from fwrouter_api.services import (
        external_vpn, modules, runtime_adapters, selector, vpn_runtime_control,
    )
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(selector, "_traffic_collector_installed", lambda: False)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", lambda module: True)
    initialize_database()
    _set_global_vpn_auto("db-target")
    external = case.startswith("external-")
    state_bodies = {
        "external-selector": b'{"active_target_id":"edge-target","selection_mode":"auto"}',
        "external-manual-alias": b'{"active":" Edge-Target ","mode":" MANUAL "}',
        "external-disabled": b'{"mode":"none","active_target_id":null}',
        "external-empty-state": b'{}',
        "external-nonobject": b'[]',
        "external-refused": b'{"ok":false,"mode":"auto","active":"untrusted-fallback"}',
        "external-missing-target": b'{"mode":"auto"}',
        "external-bad-ok-type": b'{"ok":1,"mode":"auto","active":"untrusted-fallback"}',
        "external-conflicting-mode": b'{"selection_mode":"auto","mode":"manual","active":"untrusted-fallback"}',
        "external-conflicting-target": b'{"mode":"auto","active_target_id":"A","active":"a"}',
        "external-bad-alias": b'{"mode":"auto","active_target_id":[],"active":"untrusted-fallback"}',
    }
    selector_api = case == "external-read-error" or case in state_bodies
    mode = {"external-selector": "auto", "external-manual-alias": "manual", "external-disabled": "none"}.get(case)
    state_url = "https://watchdog.invalid/state"
    if external:
        endpoints = {
            "tcp_redir_port": "16080", "udp_tproxy_port": "16081", "selector_state_url": state_url,
        }
        if case != "external-incomplete":
            endpoints["selector_failover_url"] = "https://watchdog.invalid/failover"
        upsert_external_connection_record({
            "connection_id": "edge-a", "system_id": "edge-a", "label": "Edge A",
            "connection_type": "external_vpn_module", "replacement_target": "mihomo",
            "runtime_type": "provider-a", "location": "host", "endpoints": endpoints,
            "capabilities": {"supports_selector_api": selector_api or case == "external-incomplete"},
        })

    reads = []
    probes = []

    def read_state(request, *, timeout):
        assert selector_api and not reads
        assert request.get_method() == "GET" and request.full_url == state_url
        reads.append(request.full_url)
        if case == "external-read-error":
            raise OSError("Synthetic state read failed")
        body = state_bodies[case]
        return nullcontext(SimpleNamespace(status=200, read=lambda limit: body[:limit]))

    def health():
        if external:
            pytest.fail("External VPN must not consult Mihomo health")
        if case == "managed-unavailable":
            return MihomoHealth(runtime_state=MihomoRuntimeState.NOT_CONFIGURED)
        return MihomoHealth(runtime_state=MihomoRuntimeState.RUNNING, active_server_id="db-target")

    def probe(*, server_id, update_state, **kwargs):
        probes.append((server_id, update_state))
        return {"ok": True, "status": "success", "server_id": server_id}

    monkeypatch.setattr(runtime_adapters, "DEFAULT_MIHOMO_ADAPTER", SimpleNamespace(
        health=health, runtime_incarnation=lambda: "test-runtime",
    ))
    monkeypatch.setattr(vpn_runtime_control, "urlopen", read_state)
    monkeypatch.setattr(vpn_runtime_control, "check_server_delay", probe)
    monkeypatch.setattr(
        vpn_runtime_control, "select_vpn_auto_server",
        lambda **kwargs: pytest.fail("Manual check must not switch in this scenario"),
    )
    with db_session() as connection:
        before = read_selection_fence(connection)
    response = check_vpn_watchdog_endpoint(VpnWatchdogCheckRequest(
        traffic_attempts_observed=case != "external-idle",
        allow_switch=True, confirm_switch=True, update_ping_state=False,
    ))
    with db_session() as connection:
        assert read_selection_fence(connection) == before

    result = response.data["watchdog"]
    adapter, runtime = result["vpn_adapter"], result["vpn_runtime"]
    observer_available = mode in {"auto", "manual"}
    unavailable = case == "managed-unavailable" or (selector_api and not observer_available)
    assert response.error is None
    assert response.ok is result["ok"] is (not unavailable)
    assert adapter["adapter_id"] == ("external_vpn_module" if external else "mihomo")
    assert adapter["lifecycle_mode"] == ("external" if external else "managed")
    assert adapter["ready"] is True and runtime["ready"] is (not unavailable)
    assert runtime["probe_supported"] is (not external)
    assert runtime["failover_supported"] is (not external or selector_api)
    if external:
        assert adapter["source"]["connection_id"] == "edge-a"
        target = {"external-selector": "edge-target", "external-manual-alias": "Edge-Target"}.get(case)
        assert runtime["active_target_valid"] is observer_available
        assert runtime["selection_mode"] == (mode or "unknown")
        assert runtime["selector_state"] == (
            {"selection_mode": mode, "active_target_id": target} if mode else None
        )
        assert runtime["path_key"] == f"external_vpn_module:external:edge-a:{target or 'none'}"
        assert result["active_server_id"] == (target if selector_api else "edge-a")
        if selector_api and not observer_available and mode != "none":
            assert runtime["error_message"] == "External selector state is unavailable or invalid."
    else:
        assert runtime["selector_state"]["mihomo_runtime_state"] == (
            "not_configured" if unavailable else "running"
        )
        target = "db-target"
        assert result["active_server_id"] == target
    assert runtime["active_target_id"] == target
    assert reads == ([state_url] if selector_api else [])
    assert probes == ([("db-target", False)] if case == "managed" else [])
    assert result["selector"] is None
    assert result["action"] == ("deferred" if observer_available else "none")
    assert result["allow_switch"] is (not external or unavailable)
    check = result["active_check"]
    if unavailable:
        assert result["status"] == "runtime_unavailable" and check is None
        assert result["error_code"] == "WATCHDOG_RUNTIME_UNAVAILABLE"
    elif case == "managed":
        assert result["status"] == "healthy" and check["status"] == "success"
    elif case == "external-idle":
        assert result["status"] == "no_failure_no_traffic" and check is None
    elif observer_available:
        assert result["status"] == "selection_deferred" and "error_code" not in result
        assert check["status"] == "probe_unavailable"
        assert check["error_code"] == "WATCHDOG_PROBE_UNAVAILABLE"
    else:
        assert result["status"] == "external_runtime_active"
        assert check["status"] == "external_runtime_ready"


@pytest.fixture
def external_selector_exchange(monkeypatch):
    from contextlib import nullcontext
    from fwrouter_api.services import vpn_runtime_control

    base_url = "https://selector-receipt.invalid"
    adapter = {
        "adapter_id": "external_vpn_module", "lifecycle_mode": "external", "ready": True,
        "source": {
            "system_id": "fixture-connection", "capabilities": {"supports_selector_api": True},
            "endpoints": {"selector_state_url": f"{base_url}/state", "selector_failover_url": f"{base_url}/failover"},
        },
    }

    def setup(steps, *, apply=True, on_read=None):
        remaining = list(steps)

        def fake_open(request, *, timeout):
            assert remaining, "unexpected external selector request"
            method, response = remaining.pop(0)
            assert request.get_method() == method
            assert request.full_url == f"{base_url}/{'state' if method == 'GET' else 'failover'}"
            assert timeout == (2.0 if method == "GET" else 5.0)
            if method == "POST":
                assert json.loads(request.data) == {
                    "apply": apply, "reason": "watchdog_failover:receipt-fixture", "requested_by": "fwrouter_watchdog",
                    "exclude_target_id": "edge-A", "candidate_limit": 3, "timeout_ms": 4000,
                }
            else:
                assert request.data is None
            if isinstance(response, Exception):
                raise response
            body = response if isinstance(response, bytes) else json.dumps(
                {**response, "message": "synthetic-private-external-message"},
            ).encode()

            def read(limit):
                assert limit == 64 * 1024 + 1
                if on_read is not None:
                    on_read()
                return body[:limit]

            return nullcontext(SimpleNamespace(status=200, read=read))

        monkeypatch.setattr(vpn_runtime_control, "urlopen", fake_open)
        return vpn_runtime_control.get_vpn_runtime_controller(adapter), remaining

    return setup


@pytest.mark.parametrize("apply", [True, False])
@pytest.mark.parametrize("replace_at", ["missing", "before", "state", "post", "readback", "stable"])
def test_external_selector_keeps_selected_registration(monkeypatch, external_selector_exchange, apply, replace_at):
    from fwrouter_api.services import runtime_adapters as registry

    owner = next(item for item in registry.registered_runtime_adapters(registry.RUNTIME_ROLE_VPN_DATAPLANE)
                 if item.adapter_id == "external_vpn_module")
    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [owner])
    steps = [
        ("GET", {"mode": "auto", "active": "edge-A"}),
        ("POST", {"ok": True, "applied": apply, "selected_target_id": "edge-B"}),
        ("GET", {"mode": "auto", "active": "edge-B" if apply else "edge-A"}),
    ]
    count = {"missing": 0, "before": 0, "state": 1, "post": 2, "readback": 3, "stable": 3}[replace_at]

    def on_read():
        if not remaining and replace_at != "stable":
            registry.register_runtime_adapter(owner)

    controller, remaining = external_selector_exchange(steps[:count], apply=apply, on_read=on_read)
    monkeypatch.setattr(registry, "active_runtime_adapter_selection",
                        lambda _role: (controller.vpn_adapter, registry.registered_runtime_adapters(_role)[0]))
    controller.registration = None if replace_at == "missing" else owner
    if replace_at == "before":
        registry.register_runtime_adapter(owner)
    result = controller.failover(
        apply=apply, reason="receipt-fixture", update_ping_state=False, candidate_limit=3, timeout_ms=4000,
    )
    assert remaining == []
    assert result["ok"] is (replace_at == "stable")
    assert result["applied"] is (replace_at == "stable" and apply)
    if replace_at != "stable":
        assert result["action"] == "none"
        assert result["runtime_state"]["ready"] is False
        assert result["runtime_state"]["active_target_id"] is None
        assert result["runtime_state"]["selector_state"] is None


@pytest.mark.parametrize("case", ["manual", "disabled", "invalid", "http-exception", "recursive-json"])
def test_external_selector_failover_requires_ready_automatic_state(external_selector_exchange, case):
    from http.client import IncompleteRead

    state = {
        "manual": {"mode": "manual", "active": "edge-A"},
        "disabled": {"mode": "none"},
        "invalid": {"mode": "auto"},
        "http-exception": IncompleteRead(b"synthetic-private-http-data"),
        "recursive-json": b"[" * 2000 + b"]" * 2000,
    }[case]
    controller, remaining = external_selector_exchange([("GET", state)])

    result = controller.failover(
        apply=True, reason="receipt-fixture", update_ping_state=False, candidate_limit=3, timeout_ms=4000,
    )

    assert result["ok"] is False and result["applied"] is False and result["action"] == "none"
    assert result["error_code"] == "WATCHDOG_EXTERNAL_FAILOVER_FAILED"
    assert result["runtime_state"]["ready"] is (case == "manual")
    assert result["runtime_state"]["active_target_id"] == ("edge-A" if case == "manual" else None)
    if case == "disabled":
        assert result["runtime_state"]["selector_state"] == {"selection_mode": "none", "active_target_id": None}
    assert remaining == []
    assert "synthetic-private" not in json.dumps(result)


@pytest.mark.parametrize(("apply", "receipt", "readback", "action"), [
    (True, b"", None, "none"),
    (True, b"[]", None, "none"),
    (True, {"applied": True, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": False, "applied": True, "noop": True, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": True, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": True, "applied": 1, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": True, "applied": False, "noop": "true", "active_after": "edge-A"}, None, "none"),
    (True, {"ok": True, "applied": True, "noop": True, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": True, "applied": False, "noop": True}, None, "none"),
    (False, {"ok": True, "applied": True, "active_after": "edge-B"}, None, "none"),
    (True, {"ok": True, "applied": True, "active_after": "edge-B"}, {"mode": "auto", "active": "edge-A"}, "none"),
    (True, {"ok": True, "applied": True, "active_after": "edge-B"}, {"mode": "manual", "active": "edge-B"}, "none"),
    (True, {"ok": True, "applied": True, "active_after": "edge-B"}, {"ok": False}, "none"),
    (False, {"ok": True, "applied": False, "selected_target_id": "edge-B"}, {"mode": "auto", "active": "edge-B"}, "none"),
    (False, {"ok": True, "applied": False, "selected_target_id": "edge-B", "active_after": "edge-A"},
     {"mode": "auto", "active": "edge-A"}, "dry_run_only"),
    (True, {"ok": True, "applied": False, "target_id": "edge-A"}, {"mode": "auto", "active": "edge-A"}, "noop"),
    (True, {"ok": True, "applied": False, "noop": True, "active_after": "edge-A", "noop_reason": "synthetic-private"},
     {"mode": "auto", "active": "edge-A"}, "noop"),
    (True, {"ok": True, "applied": True, "active_after": "edge-B"},
     {"ok": True, "selection_mode": "auto", "active_target_id": "edge-B"}, "external_vpn_failover"),
], ids=[
    "empty-body", "nonobject", "missing-ok", "explicit-denial", "missing-applied", "applied-type", "noop-type", "contradictory-noop",
    "noop-without-target", "preview-claims-apply", "wrong-readback", "manual-readback", "invalid-readback",
    "preview-observed-change", "preview", "implicit-noop", "explicit-noop", "confirmed-apply",
])
def test_external_selector_failover_requires_confirmed_outcome(
    external_selector_exchange, apply, receipt, readback, action,
):
    steps = [("GET", {"mode": " AUTO ", "active_server_id": " edge-A "}), ("POST", receipt)]
    if readback is not None:
        steps.append(("GET", readback))
    controller, remaining = external_selector_exchange(steps, apply=apply)

    result = controller.failover(
        apply=apply, reason="receipt-fixture", update_ping_state=False, candidate_limit=3, timeout_ms=4000,
    )

    assert remaining == []
    assert result["ok"] is (action != "none")
    assert result["applied"] is (action == "external_vpn_failover")
    assert result["action"] == action
    assert "request" not in result and "synthetic-private" not in json.dumps(result)
    if action == "none":
        assert result["error_code"] == "WATCHDOG_EXTERNAL_FAILOVER_FAILED"
        assert "selector" not in result
    else:
        assert result["previous_target_id"] == "edge-A"
        assert result["selected_target_id"] == ("edge-A" if action == "noop" else "edge-B")
        assert result["noop"] is (action == "noop")
        assert result["selector"] == {
            "ok": True, "applied": result["applied"], "noop": result["noop"], "selected_target_id": result["selected_target_id"],
        }


@pytest.mark.parametrize(("fields", "expected_candidate"), [
    ({"target_id": "edge-B", "active_after": "edge-A"}, "edge-B"),
    ({"selected_target_id": "edge-B", "active_after": "edge-C"}, None),
    ({"target_id": "edge-A", "active_after": "edge-A", "noop": True}, "edge-A"),
    ({"active_after": "edge-B"}, "edge-B"),
    ({"selected_target_id": "edge-B", "target_id": "edge-C"}, None),
    ({"target_id": "edge-B", "active_after": "edge-A", "noop": True}, None),
], ids=[
    "legacy-candidate-with-readback", "conflicting-after", "same-target-with-noop",
    "legacy-active-after-only", "conflicting-candidate-aliases", "noop-for-different-candidate",
])
def test_external_selector_preview_keeps_candidate_separate_from_readback(
    external_selector_exchange, fields, expected_candidate,
):
    before = {"mode": "auto", "active": "edge-A"}
    steps = [("GET", before), ("POST", {"ok": True, "applied": False, **fields})]
    if expected_candidate is not None:
        steps.append(("GET", before))
    controller, remaining = external_selector_exchange(steps, apply=False)

    result = controller.failover(
        apply=False, reason="receipt-fixture", update_ping_state=False, candidate_limit=3, timeout_ms=4000,
    )

    assert remaining == []
    assert result["applied"] is False
    assert result["runtime_state"]["active_target_id"] == "edge-A"
    if expected_candidate is None:
        assert result["ok"] is False and result["action"] == "none"
        assert result["error_code"] == "WATCHDOG_EXTERNAL_FAILOVER_FAILED" and "selector" not in result
    else:
        assert result["ok"] is True and result["action"] == "dry_run_only"
        assert result["noop"] is False and result["noop_reason"] is None
        assert result["previous_target_id"] == "edge-A" and result["selected_target_id"] == expected_candidate
        assert result["selector"] == {
            "ok": True, "applied": False, "noop": False, "selected_target_id": expected_candidate,
        }


def _select_external_watchdog_adapter(monkeypatch, adapter):
    from fwrouter_api.services import runtime_adapters as registry

    owner = next(item for item in registry.registered_runtime_adapters(registry.RUNTIME_ROLE_VPN_DATAPLANE)
                 if item.adapter_id == adapter["adapter_id"])
    monkeypatch.setattr(registry, "active_runtime_adapter_selection", lambda _role: (adapter, owner))
    monkeypatch.setattr(watchdog_service, "active_runtime_adapter_selection", registry.active_runtime_adapter_selection)


def test_watchdog_external_vpn_adapter_skips_mihomo_selector(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-external")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    external_adapter = {
        "role": "vpn_dataplane",
        "adapter_id": "external_vpn_module",
        "lifecycle_mode": "external",
        "ready": True,
        "source": {
            "kind": "external",
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "runtime_type": "provider-a",
        },
        "contour": {"adapter": "external_vpn_module"},
        "reason": "external_vpn_module_ready",
    }
    _select_external_watchdog_adapter(monkeypatch, external_adapter)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: (_ for _ in ()).throw(AssertionError("external adapter must not read vpn-auto state")),
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": False,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "response_observed": False,
            "outbound_observed": False,
            "traffic_stalled": False,
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "no_failure_no_traffic"
    assert result["active_server_id"] == "connection-a"
    assert result["vpn_adapter"]["adapter_id"] == "external_vpn_module"


def test_watchdog_external_vpn_adapter_reports_missing_failover_adapter(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    _set_global_vpn_auto("srv-external")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    external_adapter = {
        "role": "vpn_dataplane",
        "adapter_id": "external_vpn_module",
        "lifecycle_mode": "external",
        "ready": True,
        "source": {
            "kind": "external",
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "runtime_type": "provider-a",
        },
        "contour": {"adapter": "external_vpn_module"},
        "reason": "external_vpn_module_ready",
    }
    _select_external_watchdog_adapter(monkeypatch, external_adapter)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("external adapter must not switch Mihomo selector")),
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:30+00:00",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {
            "confirmed": True,
            "reason": "stalled_traffic_confirmed",
            "server_id": kwargs.get("active_server_id"),
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    module = get_module_state("watchdog")

    assert result["ok"] is False
    assert result["status"] == "external_runtime_failover_unavailable"
    assert result["active_server_id"] == "connection-a"
    assert result["selector"] is None
    assert module is not None
    assert module["runtime_state"] == "degraded"
    assert module["error_code"] == "WATCHDOG_EXTERNAL_FAILOVER_UNAVAILABLE"


def test_watchdog_external_selector_only_adapter_waits_for_health_refresh(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-external")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    external_adapter = {
        "role": "vpn_dataplane",
        "adapter_id": "external_vpn_module",
        "lifecycle_mode": "external",
        "ready": True,
        "source": {
            "kind": "external",
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "runtime_type": "provider-a",
            "capabilities": {"supports_selector_api": True},
            "endpoints": {
                "selector_state_url": "http://127.0.0.1:9191/selector",
                "selector_failover_url": "http://127.0.0.1:9191/failover",
            },
        },
        "contour": {"adapter": "external_vpn_module"},
        "reason": "external_vpn_module_ready",
    }
    posts: list[dict[str, object]] = []

    class FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status = 200
            self._payload = payload
            self.headers = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self, _limit: int = -1) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def fake_urlopen(request, timeout):
        url = getattr(request, "full_url", request)
        if url == "http://127.0.0.1:9191/selector":
            return FakeResponse({"ok": True, "selection_mode": "auto", "active_target_id": "external-a"})
        if url == "http://127.0.0.1:9191/failover":
            posts.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse({"ok": True, "applied": True, "active_after": "external-b"})
        raise AssertionError(f"unexpected url: {url}")

    _select_external_watchdog_adapter(monkeypatch, external_adapter)
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.urlopen", fake_urlopen)
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("external selector API must not call Mihomo")),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:30+00:00",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {
            "confirmed": True,
            "reason": "stalled_traffic_confirmed",
            "server_id": kwargs.get("active_server_id"),
            "path_key": kwargs.get("path_key"),
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["ok"] is False
    assert result["status"] == "full_refresh_pending"
    assert result["action"] == "none"
    assert result["active_server_id"] == "external-a"
    assert result["runtime_health_refresh"]["ok"] is False
    assert result["selector"] is None
    assert posts == []


def test_watchdog_auto_check_waits_for_traffic_failure_confirmation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-pending")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-pending"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:00+00:00",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("pending traffic failure must not probe")),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("pending traffic failure must not switch")),
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "traffic_failure_pending"
    assert result["allow_switch"] is False
    assert result["traffic_failure_confirmation"]["pending"] is True
    assert result["active_check"] is None
    assert result["selector"] is None


def test_watchdog_traffic_failure_requires_distinct_stalled_snapshots(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    signal = {
        "traffic_stalled": True,
        "last_collected_at": fake_now["value"].isoformat(),
        "decision_id": "stalled-1",
        "total_rx_delta": 0,
        "total_tx_delta": 100,
        "active_samples_count": 1,
    }

    first = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-a",
        traffic_signal=signal,
        confirm_seconds=30,
        path_key="mihomo:managed:srv-a",
    )
    fake_now["value"] = datetime(2026, 7, 1, 0, 1, 0, tzinfo=timezone.utc)
    same = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-a",
        traffic_signal=signal,
        confirm_seconds=30,
        path_key="mihomo:managed:srv-a",
    )
    signal = {
        **signal,
        "last_collected_at": fake_now["value"].isoformat(),
        "decision_id": "stalled-2",
    }
    confirmed = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-a",
        traffic_signal=signal,
        confirm_seconds=30,
        path_key="mihomo:managed:srv-a",
    )

    assert first["confirmed"] is False
    assert first["reason"] == "first_stalled_traffic_snapshot"
    assert same["confirmed"] is False
    assert same["reason"] == "same_stalled_traffic_snapshot"
    assert confirmed["confirmed"] is True
    assert confirmed["stalled_snapshots"] == 2


def test_watchdog_keeps_logical_server_when_runtime_switches_to_healthy_member(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-runtime-recovery")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(
        monkeypatch,
        active_server_id="srv-runtime-recovery",
    )
    traffic_signals = iter([
        {
            "observed": True, "authoritative": True, "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:30+00:00", "decision_id": "stall-1",
            "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False,
            "outbound_observed": True, "traffic_stalled": True,
        },
        {
            "observed": True, "authoritative": True, "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:01:30+00:00", "decision_id": "response-2",
            "total_rx_delta": 20, "total_tx_delta": 100, "response_observed": True,
            "outbound_observed": True, "traffic_stalled": False,
        },
    ])
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: next(traffic_signals),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {"confirmed": True, "reason": "stalled_traffic_confirmed", "server_id": kwargs.get("active_server_id"), "path_key": kwargs.get("path_key")},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection",
        lambda self, **kwargs: {"ok": True, "supported": True, "active_member_runtime_identity": "member-b"},
    )

    topologies = iter(
        [
            {"active_member_id": "member-a"},
            {"active_member_id": "member-b"},
        ]
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_logical_topology",
        lambda server_id: next(topologies),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": kwargs.get("server_id"),
            "status": "success",
            "last_ping_ms": 47,
            "active_member_id": "member-b",
            "checked_by": kwargs.get("checked_by"),
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("healthy internal member switch must not reselect logical server")
        ),
    )

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    # Simulate a backend restart: the in-memory candidate is gone, while the
    # persisted recovery phase remains available to the next watchdog tick.
    watchdog_service._WATCHDOG_TRAFFIC_FAILURE_CANDIDATE = None
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "logical_group_recovered"
    assert result["active_server_id"] == "srv-runtime-recovery"
    assert result["action"] == "member_reselect_traffic_recovered"
    assert result["selector"] is None
    assert first["status"] == "member_reselection_pending"
    assert result["runtime_recovery"]["traffic_recovered"] is True


def test_watchdog_dead_member_requests_reselection_before_selector(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-dead-member")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-dead-member")
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection",
        lambda self, **kwargs: calls.append("reselect") or {"ok": True, "supported": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: calls.append("selector") or {"ok": True, "applied": True},
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "member_reselection_pending"
    assert calls == ["reselect"]
    assert result["selector"] is None
    assert result["runtime_recovery"]["traffic_recovered"] is False


def test_watchdog_failed_member_reselection_refreshes_then_selects(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-reselect-failed")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-reselect-failed")
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection",
        lambda self, **kwargs: {"ok": False, "supported": True, "error_code": "RESELECT_FAILED"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.full_health_refresh",
        lambda self, **kwargs: calls.append("full_refresh") or {"ok": True, "supported": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: calls.append("selector") or {"ok": True, "applied": True, "selection_outcome": "selected", "active_before": "srv-reselect-failed", "active_after": "srv-new", "selected_server_id": "srv-new"},
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    assert result["status"] == "failover_applied"
    assert calls == ["full_refresh", "selector"]
    transitions = [
        item for item in list_technical_logs(component="watchdog", limit=100)
        if item["event_type"] == "watchdog_recovery_transition"
    ]
    phases = {item["details"].get("phase") for item in transitions}
    assert {
        "traffic_failure_confirmed",
        "member_reselection_result",
        "traffic_verification",
        "full_health_refresh",
        "failover_result",
    } <= phases
    assert len({item["details"].get("workflow_id") for item in transitions}) == 1
    assert all(item["details"].get("recovery_attempt_id") for item in transitions)


def test_watchdog_failed_health_refresh_keeps_pending_without_selector(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-refresh-pending")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-refresh-pending")
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection",
        lambda self, **kwargs: {"ok": False, "supported": True, "error_code": "RESELECT_FAILED"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.full_health_refresh",
        lambda self, **kwargs: calls.append("full_refresh") or {"ok": False, "supported": True, "logical_servers": 1, "error_code": "REFRESH_FAILED"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: calls.append("selector") or {"ok": True, "applied": True},
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "full_refresh_pending"
    assert result["selector"] is None
    assert calls == ["full_refresh"]
    assert get_recovery_pending()["phase"] == "full_refresh_pending"


def test_watchdog_dead_group_refreshes_vpn_auto_before_new_selector(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-dead-group")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-dead-group")
    signals = iter(
        [
            {"observed": True, "authoritative": True, "safe_for_watchdog_auto": True, "last_collected_at": "2026-07-01T00:00:30+00:00", "decision_id": "stall-1", "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False, "outbound_observed": True, "traffic_stalled": True},
            {"observed": True, "authoritative": True, "safe_for_watchdog_auto": True, "last_collected_at": "2026-07-01T00:01:30+00:00", "decision_id": "stall-2", "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False, "outbound_observed": True, "traffic_stalled": True},
        ]
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts", lambda **kwargs: next(signals))
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection",
        lambda self, **kwargs: {"ok": True, "supported": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.full_health_refresh",
        lambda self, **kwargs: calls.append("full_refresh") or {"ok": True, "supported": True, "logical_servers": 2},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: calls.append("selector") or {"ok": True, "applied": True, "selection_outcome": "selected", "active_before": "srv-dead-group", "active_after": "srv-new", "selected_server_id": "srv-new"},
    )

    assert run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)["status"] == "member_reselection_pending"
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "failover_applied"
    assert calls == ["full_refresh", "selector"]
    assert result["runtime_health_refresh"]["logical_servers"] == 2
    assert result["runtime_recovery"]["traffic_recovered"] is False


def test_watchdog_post_reselect_single_stall_reaches_refresh_with_real_confirmation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-real-confirmation")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    import fwrouter_api.services.watchdog as watchdog_module
    real_confirmation = watchdog_module._watchdog_traffic_failure_confirmation
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-real-confirmation")
    monkeypatch.setattr("fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation", real_confirmation)
    fake_now = {"value": datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    signals = iter([
        {"observed": True, "authoritative": True, "safe_for_watchdog_auto": True, "last_collected_at": "2026-07-01T00:00:00+00:00", "decision_id": "stall-1", "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False, "outbound_observed": True, "traffic_stalled": True},
        {"observed": True, "authoritative": True, "safe_for_watchdog_auto": True, "last_collected_at": "2026-07-01T00:01:00+00:00", "decision_id": "stall-2", "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False, "outbound_observed": True, "traffic_stalled": True},
        {"observed": True, "authoritative": True, "safe_for_watchdog_auto": True, "last_collected_at": "2026-07-01T00:02:00+00:00", "decision_id": "stall-3", "total_rx_delta": 0, "total_tx_delta": 100, "response_observed": False, "outbound_observed": True, "traffic_stalled": True},
    ])
    monkeypatch.setattr("fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts", lambda **kwargs: next(signals))
    calls: list[str] = []
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.request_member_reselection", lambda self, **kwargs: {"ok": True, "supported": True})
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.full_health_refresh", lambda self, **kwargs: calls.append("full_refresh") or {"ok": True, "supported": True})
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", lambda **kwargs: calls.append("selector") or {"ok": True, "applied": True, "selection_outcome": "selected", "active_before": "srv-real-confirmation", "active_after": "srv-new", "selected_server_id": "srv-new"})

    assert run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)["status"] == "traffic_failure_pending"
    fake_now["value"] = datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc)
    assert run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)["status"] == "member_reselection_pending"
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    assert result["status"] == "failover_applied"
    assert calls == ["full_refresh", "selector"]


def test_idle_active_failure_does_not_replace_durable_pending_recovery(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_failure_state

    pending = {
        "phase": "provider_recovery",
        "generation": "synthetic-generation-1",
        "attempt_id": "synthetic-attempt-1",
        "path_key": "runtime:synthetic-server",
        "traffic_decision_id": "synthetic-stall-1",
    }
    set_recovery_pending(pending)
    before = get_recovery_pending()
    before_candidate = watchdog_failure_state.load_watchdog_runtime_state()["failure_candidate"]
    assert before == pending
    assert before_candidate["kind"] == "traffic_recovery"

    result = watchdog_failure_state.idle_active_failure_confirmation(
        active_server_id="synthetic-server",
        active_check={"status": "failed", "checked_at": "2026-07-01T00:01:00+00:00"},
        traffic_signal={
            "last_collected_at": "2026-07-01T00:01:00+00:00",
            "decision_id": "synthetic-idle-check-1",
            "response_observed": False,
            "outbound_observed": False,
        },
        confirm_seconds=60,
        bad_checks_required=2,
        window_checks=2,
        window_bad_checks=2,
        path_key="runtime:synthetic-server",
        now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
        parse_timestamp=lambda value: datetime.fromisoformat(value) if value else None,
    )

    assert result["confirmed"] is False
    assert result["reason"] == "recovery_pending"
    # Re-read SQLite rather than the in-process candidate: pending recovery
    # ownership and the complete owner candidate must survive this observation.
    assert get_recovery_pending() == pending
    assert watchdog_failure_state.load_watchdog_runtime_state()["failure_candidate"] == before_candidate

    next_pending = {**pending, "phase": "traffic_verifying", "traffic_decision_id": "synthetic-stall-2"}
    assert watchdog_failure_state.compare_and_set_recovery_pending(pending, next_pending) is True
    assert get_recovery_pending() == next_pending


def test_active_quality_snapshot_cas_preserves_concurrent_recovery_marker(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_failure_state

    snapshot_loaded = Event()
    allow_active_write = Event()
    active_result: dict[str, object] = {}
    active_errors: list[BaseException] = []
    original_load = watchdog_failure_state.load_watchdog_runtime_state
    cached_candidate_before = watchdog_failure_state.get_traffic_failure_candidate()

    def delayed_active_read(**kwargs):
        state = original_load(**kwargs)
        if current_thread().name == "watchdog-active-quality-race":
            snapshot_loaded.set()
            if not allow_active_write.wait(timeout=5):
                raise AssertionError("timed out waiting to resume active-quality snapshot")
        return state

    monkeypatch.setattr(watchdog_failure_state, "load_watchdog_runtime_state", delayed_active_read)

    def run_active_confirmation() -> None:
        try:
            active_result["value"] = watchdog_failure_state.idle_active_failure_confirmation(
                active_server_id="synthetic-server",
                active_check={"status": "failed", "checked_at": "2026-07-01T00:01:00+00:00"},
                traffic_signal={
                    "last_collected_at": "2026-07-01T00:01:00+00:00",
                    "decision_id": "synthetic-idle-race-1",
                    "response_observed": False,
                    "outbound_observed": False,
                },
                confirm_seconds=60,
                bad_checks_required=2,
                window_checks=2,
                window_bad_checks=2,
                path_key="runtime:synthetic-server",
                now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
                parse_timestamp=lambda value: datetime.fromisoformat(value) if value else None,
            )
        except BaseException as exc:  # propagate worker failures to the test thread
            active_errors.append(exc)

    active_thread = Thread(target=run_active_confirmation, name="watchdog-active-quality-race")
    active_thread.start()
    try:
        assert snapshot_loaded.wait(timeout=5), "active-quality read did not reach the race barrier"
        pending = {
            "phase": "provider_recovery",
            "generation": "synthetic-generation-race",
            "attempt_id": "synthetic-attempt-race",
            "path_key": "runtime:synthetic-server",
            "traffic_decision_id": "synthetic-stall-race-1",
        }
        watchdog_failure_state.set_recovery_pending(pending)
        advanced_pending = {**pending, "phase": "traffic_verifying", "traffic_decision_id": "synthetic-stall-race-2"}
        assert watchdog_failure_state.compare_and_set_recovery_pending(pending, advanced_pending) is True
    finally:
        allow_active_write.set()
        active_thread.join(timeout=5)

    assert not active_thread.is_alive(), "active-quality worker did not finish"
    assert active_errors == []
    result = active_result["value"]
    assert isinstance(result, dict)
    assert result["confirmed"] is False
    assert result["pending"] is False
    assert result["reason"] == "watchdog_state_changed"
    # Concurrent publication and provider-owned CAS advancement must both
    # survive the stale active-quality snapshot's attempted write.
    persisted = original_load()
    assert persisted["failure_candidate"]["kind"] == "traffic_recovery"
    assert persisted["failure_candidate"]["recovery_pending"] == advanced_pending
    assert watchdog_failure_state.get_recovery_pending() == advanced_pending
    assert watchdog_failure_state.get_traffic_failure_candidate() == cached_candidate_before


def test_active_quality_recovery_snapshot_cas_preserves_concurrent_marker(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_failure_state
    from fwrouter_api.services.watchdog_runtime_state import update_watchdog_runtime_state

    active_candidate = {
        "kind": "active_quality_degraded",
        "path_key": "runtime:synthetic-server",
        "server_id": "synthetic-server",
        "first_seen_at": "2026-07-01T00:00:00+00:00",
        "last_seen_at": "2026-07-01T00:00:00+00:00",
        "decision_id": "synthetic-idle-degraded-1",
        "bad_checks": 1,
        "good_checks": 0,
        "quality_checks": [{
            "checked_at": "2026-07-01T00:00:00+00:00",
            "decision_id": "synthetic-idle-degraded-1",
            "degraded": True,
        }],
    }
    update_watchdog_runtime_state(
        path_key="runtime:synthetic-server",
        failure_candidate=active_candidate,
        last_processed_decision_id="synthetic-idle-degraded-1",
    )
    watchdog_failure_state.set_traffic_failure_candidate(active_candidate)

    snapshot_loaded = Event()
    allow_recovery_write = Event()
    recovery_result: dict[str, object] = {}
    recovery_errors: list[BaseException] = []
    original_load = watchdog_failure_state.load_watchdog_runtime_state
    cached_candidate_before = watchdog_failure_state.get_traffic_failure_candidate()

    def delayed_recovery_read(**kwargs):
        state = original_load(**kwargs)
        if current_thread().name == "watchdog-quality-recovery-race":
            snapshot_loaded.set()
            if not allow_recovery_write.wait(timeout=5):
                raise AssertionError("timed out waiting to resume active-quality recovery snapshot")
        return state

    monkeypatch.setattr(watchdog_failure_state, "load_watchdog_runtime_state", delayed_recovery_read)

    def run_recovery_confirmation() -> None:
        try:
            recovery_result["value"] = watchdog_failure_state.active_quality_recovery_confirmation(
                active_server_id="synthetic-server",
                traffic_signal={
                    "decision_id": "synthetic-idle-recovery-1",
                    "last_collected_at": "2026-07-01T00:01:00+00:00",
                    "response_observed": True,
                    "outbound_observed": True,
                },
                recovery_checks_required=2,
                window_checks=3,
                path_key="runtime:synthetic-server",
                now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
            )
        except BaseException as exc:  # propagate worker failures to the test thread
            recovery_errors.append(exc)

    recovery_thread = Thread(target=run_recovery_confirmation, name="watchdog-quality-recovery-race")
    recovery_thread.start()
    try:
        assert snapshot_loaded.wait(timeout=5), "active-quality recovery read missed the race barrier"
        pending = {
            "phase": "provider_recovery",
            "generation": "synthetic-generation-recovery-race",
            "attempt_id": "synthetic-attempt-recovery-race",
            "path_key": "runtime:synthetic-server",
            "traffic_decision_id": "synthetic-recovery-stall-1",
        }
        watchdog_failure_state.set_recovery_pending(pending)
        advanced_pending = {**pending, "phase": "traffic_verifying", "traffic_decision_id": "synthetic-recovery-stall-2"}
        assert watchdog_failure_state.compare_and_set_recovery_pending(pending, advanced_pending) is True
    finally:
        allow_recovery_write.set()
        recovery_thread.join(timeout=5)

    assert not recovery_thread.is_alive(), "active-quality recovery worker did not finish"
    assert recovery_errors == []
    result = recovery_result["value"]
    assert isinstance(result, dict)
    assert result["recovered"] is False
    assert result["pending"] is False
    assert result["reason"] == "watchdog_state_changed"
    persisted = original_load()
    assert persisted["failure_candidate"]["kind"] == "active_quality_degraded"
    assert persisted["failure_candidate"]["recovery_pending"] == advanced_pending
    assert watchdog_failure_state.get_recovery_pending() == advanced_pending
    assert watchdog_failure_state.get_traffic_failure_candidate() == cached_candidate_before


def test_active_quality_paths_leave_preexisting_recovery_marker_owned(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_failure_state
    from fwrouter_api.services.watchdog_runtime_state import update_watchdog_runtime_state

    active_candidate = {
        "kind": "active_quality_degraded",
        "path_key": "runtime:synthetic-server",
        "server_id": "synthetic-server",
        "first_seen_at": "2026-07-01T00:00:00+00:00",
        "last_seen_at": "2026-07-01T00:00:00+00:00",
        "decision_id": "synthetic-idle-degraded-1",
        "bad_checks": 1,
        "good_checks": 0,
        "quality_checks": [{
            "checked_at": "2026-07-01T00:00:00+00:00",
            "decision_id": "synthetic-idle-degraded-1",
            "degraded": True,
        }],
    }
    update_watchdog_runtime_state(
        path_key="runtime:synthetic-server",
        failure_candidate=active_candidate,
        last_processed_decision_id="synthetic-idle-degraded-1",
    )
    watchdog_failure_state.set_traffic_failure_candidate(active_candidate)
    pending = {
        "phase": "provider_recovery",
        "generation": "synthetic-generation-existing-marker",
        "attempt_id": "synthetic-attempt-existing-marker",
        "path_key": "runtime:synthetic-server",
        "traffic_decision_id": "synthetic-stall-existing-marker",
    }
    watchdog_failure_state.set_recovery_pending(pending)
    before = watchdog_failure_state.load_watchdog_runtime_state()["failure_candidate"]

    degraded = watchdog_failure_state.idle_active_failure_confirmation(
        active_server_id="synthetic-server",
        active_check={"status": "failed", "checked_at": "2026-07-01T00:01:00+00:00"},
        traffic_signal={
            "last_collected_at": "2026-07-01T00:01:00+00:00",
            "decision_id": "synthetic-idle-check-existing-marker",
            "response_observed": False,
            "outbound_observed": False,
        },
        confirm_seconds=60,
        bad_checks_required=2,
        window_checks=2,
        window_bad_checks=2,
        path_key="runtime:synthetic-server",
        now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
        parse_timestamp=lambda value: datetime.fromisoformat(value) if value else None,
    )
    recovered = watchdog_failure_state.active_quality_recovery_confirmation(
        active_server_id="synthetic-server",
        traffic_signal={
            "decision_id": "synthetic-recovery-check-existing-marker",
            "last_collected_at": "2026-07-01T00:01:00+00:00",
            "response_observed": True,
            "outbound_observed": True,
        },
        recovery_checks_required=1,
        window_checks=2,
        path_key="runtime:synthetic-server",
        now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
    )

    assert degraded["confirmed"] is False
    assert degraded["reason"] == "recovery_pending"
    assert recovered["recovered"] is False
    assert recovered["reason"] == "recovery_pending"
    assert watchdog_failure_state.load_watchdog_runtime_state()["failure_candidate"] == before
    assert watchdog_failure_state.get_recovery_pending() == pending


def test_conditional_watchdog_state_update_fails_closed_on_database_error(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_runtime_state

    def fail_before_write():
        raise RuntimeError("synthetic database unavailable")

    monkeypatch.setattr(watchdog_runtime_state, "ensure_watchdog_runtime_state_row", fail_before_write)
    assert watchdog_runtime_state.update_watchdog_runtime_state(
        path_key="runtime:synthetic-server",
        failure_candidate={"kind": "active_quality_degraded"},
        last_processed_decision_id="synthetic-decision-1",
        expected_failure_candidate=None,
        expected_path_key=None,
        expected_last_processed_decision_id=None,
    ) is None


def test_active_quality_reads_fail_closed_without_using_cached_candidate(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import watchdog_failure_state, watchdog_runtime_state
    from fwrouter_api.services.watchdog_runtime_state import update_watchdog_runtime_state

    candidate = {
        "kind": "active_quality_degraded",
        "path_key": "runtime:synthetic-server",
        "server_id": "synthetic-server",
        "first_seen_at": "2026-07-01T00:00:00+00:00",
        "last_seen_at": "2026-07-01T00:00:00+00:00",
        "decision_id": "synthetic-idle-degraded-1",
        "bad_checks": 1,
        "good_checks": 0,
        "quality_checks": [{
            "checked_at": "2026-07-01T00:00:00+00:00",
            "decision_id": "synthetic-idle-degraded-1",
            "degraded": True,
        }],
    }
    update_watchdog_runtime_state(
        path_key="runtime:synthetic-server",
        failure_candidate=candidate,
        last_processed_decision_id="synthetic-idle-degraded-1",
    )
    watchdog_failure_state.set_traffic_failure_candidate(candidate)
    cached_before = watchdog_failure_state.get_traffic_failure_candidate()
    durable_before = watchdog_failure_state.load_watchdog_runtime_state()

    def unavailable_db_session():
        raise RuntimeError("synthetic database read unavailable")

    with monkeypatch.context() as failing_database:
        failing_database.setattr(watchdog_runtime_state, "db_session", unavailable_db_session)
        degraded = watchdog_failure_state.idle_active_failure_confirmation(
            active_server_id="synthetic-server",
            active_check={"status": "failed", "checked_at": "2026-07-01T00:01:00+00:00"},
            traffic_signal={
                "last_collected_at": "2026-07-01T00:01:00+00:00",
                "decision_id": "synthetic-idle-read-error-1",
                "response_observed": False,
                "outbound_observed": False,
            },
            confirm_seconds=60,
            bad_checks_required=2,
            window_checks=2,
            window_bad_checks=2,
            path_key="runtime:synthetic-server",
            now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
            parse_timestamp=lambda value: datetime.fromisoformat(value) if value else None,
        )
        recovered = watchdog_failure_state.active_quality_recovery_confirmation(
            active_server_id="synthetic-server",
            traffic_signal={
                "decision_id": "synthetic-recovery-read-error-1",
                "last_collected_at": "2026-07-01T00:01:00+00:00",
                "response_observed": True,
                "outbound_observed": True,
            },
            recovery_checks_required=2,
            window_checks=3,
            path_key="runtime:synthetic-server",
            now_fn=lambda: datetime(2026, 7, 1, 0, 1, tzinfo=timezone.utc),
        )

    assert degraded["confirmed"] is False
    assert degraded["reason"] == "watchdog_state_unavailable"
    assert recovered["recovered"] is False
    assert recovered["reason"] == "watchdog_state_unavailable"
    assert watchdog_failure_state.load_watchdog_runtime_state() == durable_before
    assert watchdog_failure_state.get_traffic_failure_candidate() == cached_before


def test_watchdog_recovery_phase_survives_restart_and_waits_for_distinct_traffic(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    pending = {
        "phase": "traffic_verifying",
        "generation": "generation-1",
        "attempt_id": "attempt-1",
        "path_key": "runtime:srv-a",
        "logical_server_id": "srv-a",
        "traffic_decision_id": "stall-2",
    }
    set_recovery_pending(pending)
    # Re-read from SQLite, simulating a backend restart/reconcile boundary.
    restored = get_recovery_pending()
    assert restored == pending
    assert restored["phase"] == "traffic_verifying"

    set_recovery_pending({**pending, "phase": "full_refresh_pending", "last_traffic_decision_id": "stall-3"})
    assert get_recovery_pending()["phase"] == "full_refresh_pending"


def test_watchdog_auto_check_persists_failover_cooldown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_FAILOVER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-cooldown")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _mock_successful_full_health_refresh(monkeypatch)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    selector_calls: list[dict[str, object]] = []

    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-cooldown"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": fake_now["value"].isoformat(),
            "decision_id": f"decision-{fake_now['value'].second}",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {
            "confirmed": True,
            "reason": "stalled_traffic_confirmed",
            "server_id": kwargs.get("active_server_id"),
            "path_key": kwargs.get("path_key"),
        },
    )

    def fake_select_vpn_auto_server(**kwargs):
        selector_calls.append(kwargs)
        return {
            "ok": True,
            "applied": True,
            "selection_outcome": "selected",
            "active_before": "srv-cooldown",
            "active_after": "srv-next",
            "selected_server_id": "srv-next",
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", fake_select_vpn_auto_server)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.set_global_mode",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("server-only failover must not apply global mode")),
    )

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    watchdog_service._WATCHDOG_TRAFFIC_FAILURE_CANDIDATE = None
    clear_live_probe_cache()
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 10, tzinfo=timezone.utc)
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert first["status"] == "failover_applied"
    assert first["failover_cooldown"]["cooldown_until"] == "2026-07-01T00:00:30+00:00"
    assert second["status"] == "failover_cooldown"
    assert second["allow_switch"] is False
    assert second["failover_cooldown"]["remaining_seconds"] == 20
    assert second["cooldown_active"] is True
    assert second["cooldown_until"] == "2026-07-01T00:00:30+00:00"
    assert second["cooldown_remaining_seconds"] == 20
    assert second["path_state"] == "confirmed_failure"
    assert len(selector_calls) == 1


@pytest.mark.parametrize("code", ["SELECTOR_MODULE_DISABLED", "SELECTOR_MODULE_STATE_UNAVAILABLE"])
def test_watchdog_selector_automation_deferral_preserves_selection_and_does_not_fail_open(
    monkeypatch, tmp_path: Path, code: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-watchdog-disabled-selector")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-watchdog-disabled-selector")
    _mock_successful_full_health_refresh(monkeypatch)
    calls = []

    def deferred_select(**kwargs):
        calls.append(kwargs)
        return {"ok": False, "applied": False, "selection_outcome": "deferred",
                "error_code": code, "retryable": code != "SELECTOR_MODULE_DISABLED"}

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", deferred_select)
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert len(calls) == 1
    assert result["status"] == "selection_deferred"
    assert result["action"] == "deferred"
    assert result["selector"]["error_code"] == code
    assert result.get("cooldown_active") is not True
    with db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        fence = read_selection_fence(connection)
    assert fence["revision"] == 0
    assert fence["active_server_id"] == "srv-watchdog-disabled-selector"


def test_watchdog_stale_evidence_after_auto_selection_aba_is_deferred(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-watchdog-aba")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-watchdog-aba")
    _mock_successful_full_health_refresh(monkeypatch)
    from fwrouter_api.services.vpn_auto_selection_state import (
        commit_active_selection, read_selection_fence,
    )
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) VALUES ('srv-watchdog-aba-b', 'B', 'pytest', 'active')"
        )
        connection.execute("INSERT INTO server_preferences (server_id, vpn_auto, global_list) VALUES ('srv-watchdog-aba-b', 1, 1)")

    observed: dict[str, object] = {}

    def stale_select(**kwargs):
        observed.update(kwargs)
        # A real competing Core writer changes A -> B -> A after watchdog
        # captured evidence-time revision 0, so equal active IDs cannot mask it.
        with db_session() as connection:
            before = read_selection_fence(connection)
            moved_to_b = commit_active_selection(
                connection, expected_revision=before["revision"],
                expected_active_server_id="srv-watchdog-aba",
                expected_provenance_decision_id=before["decision_id"],
                server_id="srv-watchdog-aba-b",
                provenance={"decision_id": "competing-b", "selected_server_id": "srv-watchdog-aba-b"},
            )
            assert moved_to_b is not None
        with db_session() as connection:
            before = read_selection_fence(connection)
            moved_back = commit_active_selection(
                connection, expected_revision=before["revision"],
                expected_active_server_id="srv-watchdog-aba-b",
                expected_provenance_decision_id="competing-b",
                server_id="srv-watchdog-aba",
                provenance={"decision_id": "competing-a", "selected_server_id": "srv-watchdog-aba"},
            )
            assert moved_back is not None
        return {
            "ok": False, "deferred": True, "applied": False,
            "selection_outcome": "deferred", "error_code": "VPN_AUTO_SELECTION_STALE",
            "selector": {"selection_outcome": "deferred", "error_code": "VPN_AUTO_SELECTION_STALE"},
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", stale_select)
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert observed["expected_selection_revision"] == 0
    assert observed["expected_active_server_id"] == "srv-watchdog-aba"
    assert result["status"] == "selection_deferred"
    assert result["action"] == "deferred"
    assert result.get("cooldown_active") is not True
    with db_session() as connection:
        fence = read_selection_fence(connection)
        cooldown = connection.execute("SELECT cooldown_until FROM watchdog_state WHERE id=1").fetchone()
    assert fence["revision"] == 2
    assert fence["active_server_id"] == "srv-watchdog-aba"
    assert cooldown is None or cooldown["cooldown_until"] is None


def test_watchdog_same_server_selection_is_noop_without_cooldown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-same")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-same")
    _mock_successful_full_health_refresh(monkeypatch)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": True,
            "applied": False,
            "noop": True,
            "selection_outcome": "noop",
            "noop_reason": "selected_server_already_active",
            "active_before": "srv-same",
            "active_after": "srv-same",
            "selected_server_id": "srv-same",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.set_global_mode",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("noop must not apply global mode")),
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "failover_noop"
    assert result["action"] == "noop"
    assert result["noop"] is True
    assert result["cooldown_active"] is False
    events = list_technical_logs(component="watchdog", limit=20)
    assert any(event["event_type"] == "watchdog_switch_suppressed" for event in events)
    assert not any(event["event_type"] == "watchdog_switch_applied" for event in events)
    with db_session() as connection:
        row = connection.execute("SELECT cooldown_until FROM watchdog_state WHERE id = 1").fetchone()
    assert row is None or row["cooldown_until"] is None


def test_watchdog_auto_check_dry_run_does_not_start_failover_cooldown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_FAILOVER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-dry-run")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-dry-run")
    _mock_successful_full_health_refresh(monkeypatch)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": True,
            "applied": False,
            "active_before": "srv-dry-run",
            "active_after": "srv-candidate",
            "selected_server_id": "srv-candidate",
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=False, traffic_window_seconds=300)

    assert result["status"] == "failover_candidate_found"
    assert result["cooldown_active"] is False
    assert result["failover_cooldown"]["active"] is False
    with db_session() as connection:
        row = connection.execute("SELECT cooldown_until FROM watchdog_state WHERE id = 1").fetchone()
    assert row is None or row["cooldown_until"] is None


def test_watchdog_auto_check_failed_failover_does_not_start_cooldown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_FAILOVER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-failed-cooldown")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _configure_confirmed_watchdog_stall(monkeypatch, active_server_id="srv-failed-cooldown")
    _mock_successful_full_health_refresh(monkeypatch)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: {
            "ok": False,
            "applied": False,
            "reason": kwargs.get("reason"),
            "selected_server_id": None,
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "fail_open_direct_recommended"
    assert result["cooldown_active"] is False
    with db_session() as connection:
        row = connection.execute("SELECT cooldown_until FROM watchdog_state WHERE id = 1").fetchone()
    assert row is None or row["cooldown_until"] is None


def test_watchdog_auto_check_switches_after_cooldown_with_fresh_confirmed_failure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_FAILOVER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    initialize_database()
    _set_global_vpn_auto("srv-after-cooldown")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _mock_successful_full_health_refresh(monkeypatch)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    _configure_confirmed_watchdog_stall(
        monkeypatch,
        active_server_id="srv-after-cooldown",
        decision_prefix="fresh",
        fake_now=fake_now,
    )
    selector_calls: list[dict[str, object]] = []

    def fake_select_vpn_auto_server(**kwargs):
        selector_calls.append(kwargs)
        return {
            "ok": True,
            "applied": True,
            "selection_outcome": "selected",
            "active_before": "srv-after-cooldown",
            "active_after": f"srv-next-{len(selector_calls)}",
            "selected_server_id": f"srv-next-{len(selector_calls)}",
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", fake_select_vpn_auto_server)

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    fake_now["value"] = datetime(2026, 7, 1, 0, 0, 31, tzinfo=timezone.utc)
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert first["status"] == "failover_applied"
    assert second["status"] == "failover_applied"
    assert second["cooldown_until"] == "2026-07-01T00:01:01+00:00"
    assert len(selector_calls) == 2


def test_watchdog_auto_check_monitors_manual_selection_without_failover(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-manual")
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode = 'fixed' WHERE id = 1")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-manual"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:30+00:00",
            "total_rx_delta": 0,
            "total_tx_delta": 100,
            "response_observed": False,
            "outbound_observed": True,
            "traffic_stalled": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._watchdog_traffic_failure_confirmation",
        lambda **kwargs: {"confirmed": True, "reason": "stalled_traffic_confirmed"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("manual mode must not switch")),
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "manual_selection"
    assert result["selection_mode"] == "manual"
    assert result["allow_switch"] is False
    assert result["action"] == "none"
    assert result["module"]["error_code"] == "WATCHDOG_MANUAL_SELECTION"


def test_watchdog_emulated_server_outage_requires_fresh_stalled_traffic_before_failover(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-outage")
    _set_global_vpn_auto("srv-outage")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    _mock_successful_full_health_refresh(monkeypatch)

    fake_now = {"value": datetime(2026, 7, 1, 0, 0, 5, tzinfo=timezone.utc)}
    selector_calls: list[dict[str, object]] = []
    active_checks = 0

    monkeypatch.setattr("fwrouter_api.services.watchdog._utc_now", lambda: fake_now["value"])
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-outage"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    def fake_check_server_delay(**kwargs):
        nonlocal active_checks
        active_checks += 1
        ok = active_checks == 1
        return {
            "ok": ok,
            "server_id": "srv-outage",
            "status": "success" if ok else "failed",
            "last_ping_ms": 25 if ok else None,
            "latency_label": "25 ms" if ok else "timeout",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None if ok else "TIMEOUT",
            "error_message": None if ok else "timeout",
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        fake_check_server_delay,
    )

    def fake_select_vpn_auto_server(**kwargs):
        selector_calls.append(kwargs)
        return {
            "ok": True,
            "applied": True,
            "selection_outcome": "selected",
            "selected_server_id": "srv-recovered",
            "selected_server_name": "Recovered",
            "active_after": "srv-recovered",
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", fake_select_vpn_auto_server)

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_tx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=0,
        tx_delta=120,
    )
    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_rx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:00:00+00:00",
        rx_delta=110,
        tx_delta=0,
    )

    healthy = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert healthy["status"] == "healthy_traffic"
    assert healthy["traffic_signal"]["dataplane_rx_delta"] == 110
    assert healthy["traffic_signal"]["dataplane_tx_delta"] == 120
    assert selector_calls == []

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_tx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:01:00+00:00",
        rx_delta=0,
        tx_delta=140,
    )
    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_rx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:01:00+00:00",
        rx_delta=0,
        tx_delta=0,
    )
    fake_now["value"] = datetime(2026, 7, 1, 0, 1, 5, tzinfo=timezone.utc)

    first_stall = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert first_stall["status"] == "traffic_failure_pending"
    assert first_stall["traffic_signal"]["traffic_stalled"] is True
    assert first_stall["traffic_failure_confirmation"]["reason"] == "first_stalled_traffic_snapshot"
    assert selector_calls == []

    fake_now["value"] = datetime(2026, 7, 1, 0, 2, 10, tzinfo=timezone.utc)

    same_snapshot = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert same_snapshot["status"] == "traffic_failure_pending"
    assert same_snapshot["traffic_failure_confirmation"]["reason"] == "same_stalled_traffic_snapshot"
    assert selector_calls == []

    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_tx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:02:10+00:00",
        rx_delta=0,
        tx_delta=160,
    )
    _insert_vpn_counter_snapshot(
        counter_key="nft:counter:cnt_lan_outage_vpn_rx",
        subject_id="lan-outage",
        collected_at="2026-07-01T00:02:10+00:00",
        rx_delta=0,
        tx_delta=0,
    )
    fake_now["value"] = datetime(2026, 7, 1, 0, 2, 11, tzinfo=timezone.utc)

    confirmed = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert confirmed["status"] == "failover_applied"
    assert confirmed["action"] == "switch_vpn_auto"
    assert confirmed["traffic_failure_confirmation"]["reason"] == "stalled_traffic_confirmed"
    assert len(selector_calls) == 1
    assert selector_calls[0]["apply"] is True
    assert selector_calls[0]["reason"] == "watchdog_failover:auto_watchdog_check"
    assert selector_calls[0]["check_on_demand"] is True
    assert selector_calls[0]["exclude_active"] is True
    assert selector_calls[0]["post_check"] is True


def test_watchdog_traffic_failure_confirmation_requires_fresh_snapshot(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    traffic_signal = {
        "last_collected_at": "2026-07-01T00:00:00+00:00",
        "total_rx_delta": 0,
        "total_tx_delta": 100,
        "active_samples_count": 1,
        "traffic_stalled": True,
    }

    first = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-stalled",
        traffic_signal=traffic_signal,
        confirm_seconds=30,
    )
    second = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-stalled",
        traffic_signal=traffic_signal,
        confirm_seconds=30,
    )

    assert first["pending"] is True
    assert first["confirmed"] is False
    assert second["pending"] is True
    assert second["confirmed"] is False
    assert second["reason"] == "same_stalled_traffic_snapshot"


def test_watchdog_traffic_failure_confirmation_persists_candidate_across_restart(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    traffic_signal = {
        "last_collected_at": "2026-07-01T00:00:00+00:00",
        "decision_id": "decision-a",
        "total_rx_delta": 0,
        "total_tx_delta": 100,
        "active_samples_count": 1,
        "traffic_stalled": True,
    }

    first = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-stalled",
        traffic_signal=traffic_signal,
        confirm_seconds=30,
    )

    watchdog_service._WATCHDOG_TRAFFIC_FAILURE_CANDIDATE = None

    second = _watchdog_traffic_failure_confirmation(
        active_server_id="srv-stalled",
        traffic_signal=traffic_signal,
        confirm_seconds=30,
    )

    assert first["reason"] == "first_stalled_traffic_snapshot"
    assert second["pending"] is True
    assert second["confirmed"] is False
    assert second["reason"] == "same_stalled_traffic_snapshot"


def test_watchdog_auto_check_suppresses_switching_without_fresh_signal(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    _set_global_vpn_auto("srv-stale")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-stale"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=True,
        traffic_window_seconds=300,
    )
    module = get_module_state("watchdog")

    assert result["ok"] is True
    assert result["status"] == "paused_signal_unavailable"
    assert result["allow_switch"] is False
    assert result["traffic_signal"]["authoritative"] is False
    assert module is not None
    assert module["runtime_state"] == "degraded"
    assert module["error_code"] == "WATCHDOG_SIGNAL_UNAVAILABLE"


def test_watchdog_operational_log_does_not_use_server_id_as_subject(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-logged")

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-logged"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": "srv-logged",
            "status": "success",
            "last_ping_ms": 42,
            "latency_label": "42 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )

    result = run_vpn_watchdog_check(
        traffic_attempts_observed=True,
        allow_switch=False,
        log_events=True,
    )

    with db_session() as connection:
        row = connection.execute(
            """
            SELECT subject_id
            FROM operational_logs
            WHERE event_type = 'vpn_watchdog_healthy'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()

    assert result["ok"] is True
    assert row is not None
    assert row["subject_id"] is None


def test_start_watchdog_scheduler_respects_enabled_config(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FWROUTER_WATCHDOG_SCHEDULER_ENABLED", "true")
    get_settings.cache_clear()
    initialize_database()

    started = start_watchdog_scheduler()

    assert started is True
    stop_watchdog_scheduler()


def test_watchdog_scheduler_uses_short_interval_only_when_requested() -> None:
    assert _next_interval_seconds({}, default_interval=60, suspicious_interval=30) == 60
    assert (
        _next_interval_seconds(
            {"next_check_delay_seconds": None},
            default_interval=60,
            suspicious_interval=30,
        )
        == 60
    )
    assert (
        _next_interval_seconds(
            {"next_check_delay_seconds": 30},
            default_interval=60,
            suspicious_interval=30,
        )
        == 30
    )
    assert (
        _next_interval_seconds(
            {"next_check_delay_seconds": 5},
            default_interval=60,
            suspicious_interval=30,
        )
        == 5
    )


def test_watchdog_reports_signal_unavailable_when_traffic_timer_missing(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-stale")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-stale"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": False,
            "authoritative": False,
            "safe_for_watchdog_auto": False,
            "last_collected_at": None,
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "paused_signal_unavailable"
    assert result["module"]["error_code"] == "WATCHDOG_SIGNAL_UNAVAILABLE"

    assert list_technical_logs(component="watchdog") == []

    summary = _summarize_log_event(
        {
            "timestamp": "2026-07-01T00:00:00+00:00",
            "level": "warning",
            "component": "watchdog",
            "event_type": "watchdog_switch_suppressed",
            "message": "Watchdog did not switch VPN-auto because the traffic signal is stale or unavailable.",
            "details": {
                "status": "paused_signal_unavailable",
                "error_code": "WATCHDOG_SIGNAL_UNAVAILABLE",
                "traffic_signal": {
                    "authoritative": False,
                    "observed": False,
                    "last_collected_at": None,
                },
            },
        },
        technical=True,
    )
    assert summary["message"] == "Watchdog не стал менять VPN-сервер"
    assert summary["ui_visible"] is False
    assert summary["details"]["Код"] == "WATCHDOG_SIGNAL_UNAVAILABLE"
    assert summary["details"]["Статус"] == "Нет свежего сигнала трафика"
    assert "Нет свежего достоверного снимка" in summary["details"]["Причина"]


def test_watchdog_active_quality_degraded_with_healthy_traffic_has_localized_summary() -> None:
    summary = _summarize_log_event(
        {
            "timestamp": "2026-07-01T00:00:00+00:00",
            "level": "warning",
            "component": "watchdog",
            "event_type": "watchdog_switch_suppressed",
            "message": "Watchdog suppressed VPN-auto failover because real VPN response traffic is still healthy.",
            "details": {
                "status": "active_quality_degraded_traffic_healthy",
                "error_code": "WATCHDOG_ACTIVE_QUALITY_DEGRADED_TRAFFIC_HEALTHY",
                "action": "none",
                "allow_switch": False,
                "traffic_signal": {
                    "authoritative": True,
                    "observed": True,
                    "response_observed": True,
                    "last_collected_at": "2026-07-01T00:00:00+00:00",
                },
            },
        },
        technical=True,
    )

    assert summary["message"] == "Watchdog не стал менять VPN-сервер"
    assert summary["ui_visible"] is False
    assert summary["details"]["Статус"] == "Проверка сервера нестабильна, но VPN-трафик отвечает"
    assert "Delay-check текущего сервера нестабилен" in summary["details"]["Причина"]
    assert summary["details"]["Что сделано"] == "Сервер не менялся"
    assert summary["details"]["Ответный трафик"] == "Да"


def test_watchdog_active_quality_pending_has_localized_summary() -> None:
    summary = _summarize_log_event(
        {
            "timestamp": "2026-07-01T00:00:00+00:00",
            "level": "warning",
            "component": "watchdog",
            "event_type": "watchdog_switch_suppressed",
            "message": "Watchdog saw degraded active-server quality with response traffic and is waiting before failover.",
            "details": {
                "status": "active_quality_degraded_pending",
                "error_code": "WATCHDOG_ACTIVE_QUALITY_DEGRADED_PENDING",
                "action": "none",
                "allow_switch": False,
                "active_quality_confirmation": {
                    "bad_checks": 2,
                    "bad_checks_required": 2,
                    "age_seconds": 68,
                    "confirm_seconds": 180,
                },
                "traffic_signal": {
                    "authoritative": True,
                    "observed": True,
                    "response_observed": True,
                    "last_collected_at": "2026-07-01T00:00:00+00:00",
                },
            },
        },
        technical=True,
    )

    assert summary["message"] == "Watchdog не стал менять VPN-сервер"
    assert summary["details"]["Статус"] == "Качество сервера деградирует, идет подтверждение"
    assert "окно подтверждения" in summary["details"]["Причина"]
    assert "Код статуса" not in summary["details"]
    assert summary["details"]["Код"] == "WATCHDOG_ACTIVE_QUALITY_DEGRADED_PENDING"
    assert summary["details"]["Проверка качества"] == "2/2"
    assert summary["details"]["Окно подтверждения"] == "68/180s"


def test_watchdog_decision_log_keeps_active_quality_confirmation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)

    write_watchdog_decision_log(
        level="warning",
        event_type="watchdog_switch_suppressed",
        message="Watchdog saw degraded active-server quality with response traffic and is waiting before failover.",
        result={
            "status": "active_quality_degraded_pending",
            "reason": "scheduler_watchdog_check",
            "message": "Waiting before failover.",
            "active_server_id": "srv-active",
            "allow_switch": False,
            "action": "none",
            "traffic_signal": {
                "observed": True,
                "response_observed": True,
                "last_collected_at": "2026-07-01T00:00:00+00:00",
            },
            "active_quality_confirmation": {
                "bad_checks": 2,
                "bad_checks_required": 2,
                "age_seconds": 68,
                "confirm_seconds": 180,
            },
            "runtime_recovery": {"reselection": {"ok": True, "new_member_id": "member-2"}},
            "runtime_health_refresh": {"ok": True, "outcome": "success", "healthy": 2},
            "recovery_attempt_id": "attempt-1",
            "phase": "full_refresh_pending",
        },
        timestamp="2026-07-01T00:00:00+00:00",
        should_write=lambda fingerprint: True,
        error_code="WATCHDOG_ACTIVE_QUALITY_DEGRADED_PENDING",
    )

    logs = list_technical_logs(component="watchdog", limit=1)
    assert logs[0]["details"]["active_quality_confirmation"]["bad_checks"] == 2
    assert logs[0]["details"]["runtime_recovery"]["reselection"]["new_member_id"] == "member-2"
    assert logs[0]["details"]["runtime_health_refresh"]["healthy"] == 2
    assert logs[0]["details"]["recovery_attempt_id"] == "attempt-1"
    assert logs[0]["details"]["workflow_id"] == "watchdog:attempt-1"


def test_watchdog_transition_dedupe_suppresses_unchanged_but_keeps_new_state() -> None:
    from datetime import timedelta
    from threading import Lock

    now = datetime(2026, 9, 26, tzinfo=timezone.utc)
    state: dict[str, object] = {}
    lock = Lock()
    now_fn = lambda: now
    assert should_write_watchdog_issue_log(
        state=state, lock=lock, fingerprint="phase:traffic_confirmed", now_fn=now_fn, suppression_seconds=60
    )
    assert not should_write_watchdog_issue_log(
        state=state, lock=lock, fingerprint="phase:traffic_confirmed", now_fn=lambda: now + timedelta(hours=1), suppression_seconds=60
    )
    assert should_write_watchdog_issue_log(
        state=state, lock=lock, fingerprint="phase:member_reselect", now_fn=lambda: now + timedelta(seconds=1), suppression_seconds=60
    )
    assert should_write_watchdog_issue_log(
        state=state, lock=lock, fingerprint="phase:traffic_confirmed", now_fn=lambda: now + timedelta(seconds=2), suppression_seconds=60
    )


def test_health_and_recovery_transition_titles_are_localized() -> None:
    cases = {
        "logical_member_health_transition": ("Состояние участника VPN изменилось", "VPN member health changed", True),
        "logical_group_probe_transition": ("Результат проверки VPN-группы изменился", "VPN group probe outcome changed", True),
        "logical_effective_member_changed": ("Активный участник VPN изменился", "Effective VPN member changed", True),
        "watchdog_recovery_transition": ("Этап восстановления VPN", "VPN recovery phase", True),
    }
    for event_type, (ru, en, technical) in cases.items():
        event = {"event_type": event_type, "message": "Raw diagnostic context."}
        assert _summarize_log_event(event, technical=technical, locale="ru")["message"] == ru
        assert _summarize_log_event(event, technical=technical, locale="en")["message"] == en


def test_watchdog_failover_applied_has_localized_summary() -> None:
    summary = _summarize_log_event(
        {
            "timestamp": "2026-07-01T00:00:00+00:00",
            "level": "warning",
            "component": "watchdog",
            "event_type": "watchdog_switch_applied",
            "message": "Active VPN-auto server quality degradation was confirmed; failover candidate was applied.",
            "details": {
                "status": "failover_applied",
                "error_code": "WATCHDOG_ACTIVE_QUALITY_DEGRADED_CONFIRMED",
                "action": "switch_vpn_auto",
                "allow_switch": True,
                "selector": {"active_after": "srv-next"},
                "traffic_signal": {
                    "authoritative": True,
                    "observed": True,
                    "response_observed": True,
                    "last_collected_at": "2026-07-01T00:00:00+00:00",
                },
            },
        },
        technical=True,
    )

    assert summary["message"] == "Watchdog сменил VPN-сервер"
    assert summary["details"]["Статус"] == "Failover применен"
    assert summary["details"]["Что сделано"] == "Выбран новый VPN-auto сервер"
    assert summary["details"]["Кандидат"] == "srv-next"
    assert summary["details"]["Смена разрешена"] == "Да"


def test_watchdog_unknown_status_uses_localized_fallback_and_keeps_code() -> None:
    summary = _summarize_log_event(
        {
            "timestamp": "2026-07-01T00:00:00+00:00",
            "level": "warning",
            "component": "watchdog",
            "event_type": "watchdog_switch_suppressed",
            "message": "Raw English diagnostic.",
            "details": {
                "status": "new_backend_status",
                "error_code": "WATCHDOG_NEW_BACKEND_STATUS",
                "action": "unknown_action",
            },
        },
        technical=True,
    )

    assert summary["message"] == "Watchdog не стал менять VPN-сервер"
    assert summary["details"]["Статус"] == "Неизвестный статус watchdog"
    assert summary["details"]["Код статуса"] == "new_backend_status"
    assert summary["details"]["Причина"] == (
        "UI пока не знает этот машинный статус; код оставлен в деталях для диагностики."
    )
    assert summary["details"]["Что сделано"] == "Неизвестное действие watchdog"
    assert summary["details"]["Код"] == "WATCHDOG_NEW_BACKEND_STATUS"


def test_watchdog_needs_initial_auto_selection_when_active_auto_missing(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'vpn',
                applied_mode = 'vpn',
                server_mode = 'auto',
                active_auto_server_id = NULL,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": False, "active_auto_server_valid": False, "active_auto_server_id": None},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )

    result = run_vpn_watchdog_auto_check(allow_switch=False, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "needs_initial_auto_selection"
    assert result["module"]["error_code"] == "WATCHDOG_INITIAL_AUTO_SELECTION_REQUIRED"


@pytest.mark.parametrize("health_lane", ["manual", "unknown", "failed"])
def test_watchdog_does_not_initial_select_mapped_target_without_auto_health(
    monkeypatch, tmp_path: Path, health_lane: str
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-current")
    if health_lane in {"manual", "failed"}:
        with db_session() as connection:
            connection.execute(
                "INSERT INTO server_ping_state (server_id, status, last_ping_ms, checked_at, checked_by, metadata_json) VALUES ('srv-current', ?, ?, CURRENT_TIMESTAMP, ?, json(?))",
                (
                    "success" if health_lane == "manual" else "failed",
                    23 if health_lane == "manual" else None,
                    "ui" if health_lane == "manual" else "watchdog",
                    json.dumps({"source": "manual" if health_lane == "manual" else "watchdog"}),
                ),
            )
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-current",
                details={"selectors": {"vpn_auto_targets": ["srv-current", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.active_runtime_adapter_selection", _selected_managed_mihomo)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.active_runtime_adapter_selection",
        _selected_managed_mihomo,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {"authoritative": False, "observed": False},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    initial_select_calls: list[dict[str, object]] = []

    def initial_select(self, **kwargs):
        initial_select_calls.append(kwargs)
        raise AssertionError("mapped active target must not use initial selection")

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.initial_select",
        initial_select,
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "paused_signal_unavailable"
    assert result["vpn_runtime"]["active_target_id"] == "srv-current"
    assert result["vpn_runtime"]["active_target_valid"] is True
    selector_state = result["vpn_runtime"]["selector_state"]
    assert selector_state["active_auto_server_valid"] is False
    expected_rank = "failed" if health_lane == "failed" else "unknown"
    assert selector_state["candidate_scores"][0]["ping_status"] == expected_rank
    assert initial_select_calls == []


@pytest.mark.parametrize("invalid_target_id", [None, "srv-ineligible", "srv-unmapped"])
def test_watchdog_initial_selects_when_structural_target_is_invalid(
    monkeypatch, tmp_path: Path, invalid_target_id: str | None
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET desired_mode='vpn', applied_mode='vpn', server_mode='auto', active_auto_server_id=NULL, apply_state='clean' WHERE id=1"
        )
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {
            "server_mode": "auto",
            "active_auto_server_id": invalid_target_id,
            "active_auto_target_valid": False,
            "active_auto_server_valid": False,
            "mihomo_runtime_state": "running",
        },
    )
    monkeypatch.setattr("fwrouter_api.services.runtime_adapters.active_runtime_adapter_selection", _selected_managed_mihomo)
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.active_runtime_adapter_selection",
        _selected_managed_mihomo,
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    calls: list[dict[str, object]] = []

    def initial_select(self, **kwargs):
        calls.append(kwargs)
        selected = {"ok": True, "selection_outcome": "selected", "applied": True, "active_after": "srv-new"}
        return {
            "ok": True,
            "action": "switch_vpn_auto",
            "selected_target_id": "srv-new",
            "selector": selected,
            "runtime_state": {"selector_state": {"active_auto_server_id": "srv-new"}},
        }

    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.MihomoVpnRuntimeController.initial_select",
        initial_select,
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["status"] == "initial_auto_selected"
    assert len(calls) == 1


def test_watchdog_does_not_switch_on_idle_when_active_is_valid(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-idle")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-idle"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": False,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-06-29T00:00:00+00:00",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {"ok": True, "status": "success", "latency_ms": 42},
    )
    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "idle_active_healthy"
    assert result["traffic_attempts_observed"] is False

    with db_session() as connection:
        connection.execute(
            "UPDATE watchdog_state SET last_idle_probe_at = ?, last_idle_probe_server_id = ? WHERE id = 1",
            (datetime.now(timezone.utc).isoformat(), "srv-idle"),
        )
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    assert second["status"] == "idle_probe_not_due"
    assert get_settings().watchdog_idle_probe_interval_seconds == 1800


def test_watchdog_idle_active_probe_degradation_never_triggers_failover(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-idle-dead")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-idle-dead"},
    )
    monkeypatch.setattr("fwrouter_api.services.watchdog._has_scoped_vpn_subjects", lambda: False)
    sample = {"number": 0}

    def idle_signal(**kwargs):
        sample["number"] += 1
        return {
            "observed": False,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "response_observed": False,
            "outbound_observed": False,
            "last_collected_at": f"2026-06-29T00:0{sample['number']}:00+00:00",
            "decision_id": f"idle-{sample['number']}",
        }

    monkeypatch.setattr("fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts", idle_signal)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {"ok": False, "status": "failed", "last_ping_ms": None, "latency_ms": None, "error_code": "TIMEOUT"},
    )
    selector_calls: list[dict] = []

    def select(**kwargs):
        selector_calls.append(kwargs)
        return {
            "ok": True,
            "applied": True,
            "active_before": "srv-idle-dead",
            "active_after": "srv-idle-healthy",
            "selected_server_id": "srv-idle-healthy",
        }

    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server", select)

    first = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    second = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    assert [first["status"], second["status"]] == [
        "idle_active_probe_degraded",
        "idle_active_probe_degraded",
    ]
    assert selector_calls == []


def test_watchdog_auto_check_does_not_log_idle_heartbeat_when_scheduler_logging_enabled(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-idle-log")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-idle-log"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": False,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-06-29T00:00:00+00:00",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {"ok": True, "status": "success", "latency_ms": 42},
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=True,
        traffic_window_seconds=300,
        reason="scheduler_watchdog_check",
        log_events=True,
    )

    with db_session() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_type = 'vpn_watchdog_no_traffic'"
        ).fetchone()[0]

    assert result["ok"] is True
    assert result["status"] == "idle_active_healthy"
    assert count == 0


def test_watchdog_auto_check_does_not_log_healthy_heartbeat_when_scheduler_logging_enabled(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan-healthy-log")
    _set_global_vpn_auto("srv-healthy-log")
    _record_vpn_activity("lan-healthy-log")
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-healthy-log"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": "srv-healthy-log",
            "status": "success",
            "last_ping_ms": 42,
            "latency_label": "42 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )

    result = run_vpn_watchdog_auto_check(
        allow_switch=True,
        traffic_window_seconds=300,
        reason="scheduler_watchdog_check",
        log_events=True,
    )

    with db_session() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_type = 'vpn_watchdog_healthy'"
        ).fetchone()[0]

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert count == 0


def test_watchdog_auto_check_runs_for_scoped_vpn_subjects_even_when_global_mode_direct(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('srv-scoped', 'srv-scoped', 'pytest', 'active')
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO server_preferences (server_id, vpn_auto, global_list) VALUES ('srv-scoped', 1, 1)"
        )
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'direct',
                applied_mode = 'direct',
                server_mode = 'auto',
                active_auto_server_id = 'srv-scoped',
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )
    set_module_desired_state("watchdog", "enabled", run_now=False)
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state",
        lambda: {"active_auto_target_valid": True, "active_auto_server_valid": True, "active_auto_server_id": "srv-scoped"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: True,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.detect_recent_vpn_traffic_attempts",
        lambda **kwargs: {
            "observed": True,
            "authoritative": True,
            "safe_for_watchdog_auto": True,
            "last_collected_at": "2026-07-01T00:00:00+00:00",
            "total_rx_delta": 10,
            "total_tx_delta": 5,
            "response_observed": True,
            "outbound_observed": True,
            "traffic_stalled": False,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.check_server_delay",
        lambda **kwargs: {
            "ok": True,
            "server_id": "srv-scoped",
            "status": "success",
            "last_ping_ms": 25,
            "latency_label": "25 ms",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=False, traffic_window_seconds=300)

    assert result["ok"] is True
    assert result["status"] == "healthy_traffic"
    assert result["traffic_signal"]["observed"] is True


def test_runtime_convergence_service_repairs_dnsmasq_for_scoped_selective(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('srv-dns-converge', 'srv-dns-converge', 'pytest', 'active')
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO server_preferences (server_id, vpn_auto, global_list) VALUES ('srv-dns-converge', 1, 1)"
        )
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'direct',
                applied_mode = 'direct',
                server_mode = 'auto',
                active_auto_server_id = 'srv-dns-converge',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )
    set_module_desired_state("watchdog", "enabled", run_now=False)

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: True,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {"ok": False, "missing": ["nftset_probe_failed"]},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {
            "ok": True,
            "restart_required": True,
            "restart_reason": "nftset_probe_unhealthy",
            "message": "repaired",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {"ok": True, "action": "none", "drift_detected": False},
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["repaired"] is True
    assert calls == {"dnsmasq": 1, "dataplane": 1}
    assert result["dnsmasq"]["preflight_action"] == "reconcile_after_status_unhealthy"


def test_runtime_convergence_skips_dnsmasq_reconcile_when_status_is_healthy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {"ok": True, "restart_required": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {"ok": True, "action": "none", "drift_detected": False},
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["repaired"] is False
    assert result["dnsmasq"]["skipped"] is True
    assert result["dnsmasq"]["preflight_action"] == "skip_reconcile_status_ok"
    assert calls == {"dnsmasq": 0, "dataplane": 1}


def test_runtime_convergence_skips_dnsmasq_reconcile_for_transient_nftset_probe(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {
            "ok": False,
            "missing": [
                "dnsmasq_nftset_probe_materialization_missing:direct:2ip.ru:188.40.167.82",
            ],
            "nftset_probe_status": {
                "ok": False,
                "status": "unhealthy",
                "restart_recommended": True,
                "missing": [
                    "dnsmasq_nftset_probe_materialization_missing:direct:2ip.ru:188.40.167.82",
                ],
                "probes": [
                    {
                        "action": "DIRECT",
                        "domain": "2ip.ru",
                        "ok": False,
                        "error_code": "dnsmasq_probe_materialization_missing",
                    },
                    {
                        "action": "VPN",
                        "domain": "facebook.com",
                        "ok": True,
                        "error_code": None,
                    },
                ],
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {"ok": True, "restart_required": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {"ok": True, "action": "none", "drift_detected": False},
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["repaired"] is False
    assert result["dnsmasq"]["skipped"] is True
    assert result["dnsmasq"]["preflight_action"] == "skip_reconcile_nftset_probe_transient"
    assert calls == {"dnsmasq": 0, "dataplane": 1}


def test_runtime_convergence_skips_dnsmasq_reconcile_for_single_probe_resolve_failure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {
            "ok": False,
            "missing": ["dnsmasq_nftset_probe_resolve_failed:direct:2ip.ru"],
            "nftset_probe_status": {
                "ok": False,
                "status": "unhealthy",
                "restart_recommended": True,
                "missing": ["dnsmasq_nftset_probe_resolve_failed:direct:2ip.ru"],
                "probes": [
                    {
                        "action": "DIRECT",
                        "domain": "2ip.ru",
                        "ok": False,
                        "error_code": "dnsmasq_probe_resolve_failed",
                    },
                    {
                        "action": "VPN",
                        "domain": "facebook.com",
                        "ok": True,
                        "error_code": None,
                    },
                ],
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {"ok": True, "restart_required": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {"ok": True, "action": "none", "drift_detected": False},
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["repaired"] is False
    assert result["dnsmasq"]["preflight_action"] == "skip_reconcile_nftset_probe_transient"
    assert calls == {"dnsmasq": 0, "dataplane": 1}


@pytest.mark.parametrize("resolve_failure_action", ["DIRECT", "VPN"])
def test_runtime_convergence_does_not_skip_mixed_dns_probe_failures(
    monkeypatch, resolve_failure_action: str,
) -> None:
    from fwrouter_api.services import dnsmasq, runtime_convergence

    rules = [
        {"action": action, "kind": "domain", "value": f"{action.lower()}.example.test"}
        for action in ("DIRECT", "VPN", "DIRECT")
    ]
    monkeypatch.setattr(dnsmasq, "read_effective_rules_artifact", lambda **_kwargs: {"rules": rules})
    monkeypatch.setattr(
        dnsmasq, "_resolve_ipv4_via_local_dnsmasq",
        lambda domain: [] if domain.startswith(resolve_failure_action.lower() + ".") else ["203.0.113.10"],
    )
    monkeypatch.setattr(dnsmasq, "_nft_set_contains_ipv4", lambda *_args: False)
    probes = dnsmasq._probe_dnsmasq_nftset_materialization()
    assert probes["probe_count"] == 2
    assert probes["ok"] is False
    assert probes["restart_recommended"] is True
    assert {probe["error_code"] for probe in probes["probes"]} == {
        "dnsmasq_probe_resolve_failed", "dnsmasq_probe_materialization_missing",
    }
    status = {"ok": False, "missing": probes["missing"], "nftset_probe_status": probes}
    monkeypatch.setattr(runtime_convergence, "inspect_dnsmasq_selective_status", lambda: status)
    reconciliations = []

    def failed_reconcile():
        reconciliations.append(True)
        return {"ok": False, "error_code": "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"}

    monkeypatch.setattr(runtime_convergence, "reconcile_dnsmasq_rules", failed_reconcile)

    result = runtime_convergence._converge_dnsmasq_selective_contract()

    assert reconciliations == [True]
    assert result["preflight_action"] == "reconcile_after_status_unhealthy"
    assert result["ok"] is False
    assert result["error_code"] == "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"


def test_runtime_convergence_reconciles_dnsmasq_when_all_probe_resolves_fail(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {
            "ok": False,
            "missing": [
                "dnsmasq_nftset_probe_resolve_failed:direct:2ip.ru",
                "dnsmasq_nftset_probe_resolve_failed:vpn:facebook.com",
            ],
            "nftset_probe_status": {
                "ok": False,
                "status": "unhealthy",
                "restart_recommended": True,
                "missing": [
                    "dnsmasq_nftset_probe_resolve_failed:direct:2ip.ru",
                    "dnsmasq_nftset_probe_resolve_failed:vpn:facebook.com",
                ],
                "probes": [
                    {"action": "DIRECT", "domain": "2ip.ru", "ok": False},
                    {"action": "VPN", "domain": "facebook.com", "ok": False},
                ],
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {"ok": True, "restart_required": True, "restart_reason": "nftset_probe_unhealthy"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {"ok": True, "action": "none", "drift_detected": False},
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is True
    assert result["repaired"] is True
    assert result["dnsmasq"]["preflight_action"] == "reconcile_after_status_unhealthy"
    assert calls == {"dnsmasq": 1, "dataplane": 1}


def test_runtime_convergence_enters_cooldown_after_repeated_failures(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FWROUTER_RUNTIME_CONVERGENCE_FAILURE_LIMIT", "3")
    monkeypatch.setenv("FWROUTER_RUNTIME_CONVERGENCE_COOLDOWN_SECONDS", "600")
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: {"ok": True, "missing": []},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq", calls["dnsmasq"] + 1)
        or {"ok": True, "restart_required": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {
            "ok": False,
            "action": "reapply_global_mode",
            "error_code": "SELECTIVE_ENFORCEMENT_NOT_READY",
            "error_message": "owned table missing",
        },
    )

    for _ in range(3):
        result = run_runtime_convergence_check(
            requested_by="pytest",
            log_events=False,
            force=True,
        )

    assert result["ok"] is False
    assert result["cooldown_failure_count"] == 3
    assert result["cooldown_until"] is not None
    assert calls == {"dnsmasq": 0, "dataplane": 3}

    cooldown = run_runtime_convergence_check(
        requested_by="pytest-scheduler",
        log_events=False,
        force=False,
    )

    assert cooldown["ok"] is False
    assert cooldown["status"] == "cooldown"
    assert cooldown["checked"] is False
    assert cooldown["suppressed"] is True
    assert calls == {"dnsmasq": 0, "dataplane": 3}


def test_runtime_convergence_skips_dnsmasq_when_dataplane_repair_fails(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    calls = {"dnsmasq_inspect": 0, "dnsmasq_reconcile": 0, "dataplane": 0}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence._compute_has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.inspect_dnsmasq_selective_status",
        lambda: calls.__setitem__("dnsmasq_inspect", calls["dnsmasq_inspect"] + 1)
        or {"ok": False, "missing": ["nftset_probe_failed"]},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_dnsmasq_rules",
        lambda: calls.__setitem__("dnsmasq_reconcile", calls["dnsmasq_reconcile"] + 1)
        or {"ok": True, "restart_required": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_convergence.reconcile_current_routing_if_drift",
        lambda **kwargs: calls.__setitem__("dataplane", calls["dataplane"] + 1)
        or {
            "ok": False,
            "action": "reapply_global_mode",
            "error_code": "SELECTIVE_ENFORCEMENT_NOT_READY",
            "error_message": "owned table missing",
        },
    )

    result = run_runtime_convergence_check(
        requested_by="pytest",
        log_events=False,
        force=True,
    )

    assert result["ok"] is False
    assert result["error_code"] == "SELECTIVE_ENFORCEMENT_NOT_READY"
    assert result["dnsmasq"]["skipped"] is True
    assert result["dnsmasq"]["preflight_action"] == "skip_after_dataplane_repair_failed"
    assert calls == {"dnsmasq_inspect": 0, "dnsmasq_reconcile": 0, "dataplane": 1}


def test_watchdog_marks_module_degraded_when_runtime_convergence_is_unhealthy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_watchdog_runtime_projection(monkeypatch)
    initialize_database()
    _set_global_vpn_auto("srv-converge-fail")
    set_module_desired_state("watchdog", "enabled", run_now=False)

    monkeypatch.setattr(
        "fwrouter_api.services.watchdog._has_scoped_vpn_subjects",
        lambda: False,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.watchdog.get_last_runtime_convergence_status",
        lambda **kwargs: {
            "ok": False,
            "status": "failed",
            "error_code": "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE",
            "error_message": "nftset probe failed",
            "dnsmasq": {"ok": False},
            "dataplane": {"ok": True},
        },
    )

    result = run_vpn_watchdog_auto_check(allow_switch=True, traffic_window_seconds=300)
    module = get_module_state("watchdog")

    assert result["ok"] is False
    assert result["status"] == "runtime_convergence_failed"
    assert result["runtime_convergence"]["error_code"] == "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"
    assert module is not None
    assert module["runtime_state"] == "degraded"
    assert module["error_code"] == "DNSMASQ_SELECTIVE_CONTRACT_INCOMPLETE"


def test_watchdog_defers_failover_when_probe_health_is_unknown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _set_global_vpn_auto("srv-unconfirmed")
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.get_vpn_auto_state", lambda: {
        "active_auto_target_valid": True,
        "active_auto_server_valid": False,
        "active_auto_server_id": "srv-unconfirmed",
    })
    monkeypatch.setattr("fwrouter_api.services.vpn_runtime_control.check_server_delay", lambda **_kwargs: {
        "ok": False, "status": "unknown", "error_code": "VPN_HEALTH_PROBE_BACKOFF",
    })
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_runtime_control.select_vpn_auto_server",
        lambda **_kwargs: pytest.fail("unknown health triggered failover"),
    )

    result = run_vpn_watchdog_check(traffic_attempts_observed=True, allow_switch=True)

    assert result["status"] == "selection_deferred"
    assert result["active_check"]["status"] == "unknown"
    assert result["allow_switch"] is False
    assert result["selector"] is None


@pytest.mark.parametrize("operation", ["member", "refresh"])
@pytest.mark.parametrize("timing", ["before", "during", "higher_before", "higher_during", "operations_during", "stable"])
def test_watchdog_recovery_keeps_selected_registration(monkeypatch, operation, timing) -> None:
    from fwrouter_api.services import runtime_adapters as registry, vpn_runtime_control as control

    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []

    def switch():
        nonlocal operations
        if timing == "operations_during":
            operations = SimpleNamespace()
        if timing == "during":
            registry.register_runtime_adapter(owner)
        elif timing == "higher_during":
            registry.register_runtime_adapter(higher)

    def reselect(target, **_kwargs):
        calls.append(("member", target))
        switch()
        return {"ok": True, "logical_runtime_target": target, "active_member_runtime_identity": "next"}

    def refresh(target, **_kwargs):
        calls.append(("refresh", target))
        switch()
        return {"ok": True}

    def publish(server, _snapshot, **_kwargs):
        calls.append(("publish", server))
        return {"ok": True}

    operations = SimpleNamespace(request_member_reselection=reselect, request_group_health_refresh=refresh)
    owner = registry.RuntimeAdapterRegistration(
        role=registry.RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="watchdog-test", priority=1,
        capabilities=frozenset({registry.RUNTIME_CAPABILITY_MEMBER_RESELECT,
                                registry.RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH}),
        replacement_targets=frozenset(), resolver=lambda: {"ready": True, "source": {"kind": "test"}},
        operations_factory=lambda _adapter: operations,
    )
    registry.register_runtime_adapter(owner)
    controller = watchdog_service._watchdog_flow_deps().get_vpn_runtime_controller(routing={})
    assert "registration" not in controller.vpn_adapter
    monkeypatch.setattr(control, "get_logical_runtime_name", lambda _server: "first")
    monkeypatch.setattr(control, "list_recovery_vpn_auto_targets", lambda: [("a", "first"), ("b", "second")])
    monkeypatch.setattr(control, "capture_provider_observation_scopes", lambda _servers: {})
    monkeypatch.setattr(control, "import_runtime_health_snapshot", publish)
    from dataclasses import replace
    higher = replace(owner, adapter_id="new-owner", priority=2)
    if timing == "before":
        registry.register_runtime_adapter(owner)
    elif timing == "higher_before":
        registry.register_runtime_adapter(higher)
    if operation == "member":
        result = controller.request_member_reselection(logical_server_id="a")
    else:
        result = controller.full_health_refresh(timeout_ms=1000)
    assert result["ok"] is (timing == "stable")
    expected = [] if timing in {"before", "higher_before"} else [(operation, "first")]
    if operation == "refresh" and timing == "stable":
        expected.extend([("publish", "a"), ("refresh", "second"), ("publish", "b")])
    assert calls == expected


@pytest.mark.parametrize("selection_error", [False, True])
def test_watchdog_without_selected_owner_cannot_rebind_by_id(monkeypatch, selection_error) -> None:
    from fwrouter_api.services import vpn_runtime_control as control

    def choose(_role):
        if selection_error:
            raise RuntimeError("selection unavailable")
        return {"adapter_id": "unselected", "role": "vpn_dataplane", "ready": False}, None

    monkeypatch.setattr(watchdog_service, "active_runtime_adapter_selection", choose)
    monkeypatch.setattr(
        control, "runtime_adapter_operations",
        lambda *_args, **_kwargs: pytest.fail("unselected owner must not resolve operations by ID"),
    )
    controller = watchdog_service._watchdog_runtime_controller(routing={})
    assert controller.vpn_adapter["ready"] is False
    assert controller.request_member_reselection(logical_server_id="a")["supported"] is False
    assert controller.full_health_refresh(timeout_ms=1000)["supported"] is False


def _selected_managed_mihomo(role):
    from fwrouter_api.services import runtime_adapters as registry

    owner = next(item for item in registry.registered_runtime_adapters(role)
                 if registry.is_managed_mihomo_health_registration(item))
    return {"adapter_id": "mihomo", "ready": True}, owner


@pytest.mark.parametrize("adapter_id", ["mihomo", "external_vpn_module"])
def test_custom_registration_cannot_claim_builtin_controller_by_name(monkeypatch, adapter_id):
    from fwrouter_api.services import runtime_adapters as registry, vpn_runtime_control as control

    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [])
    registry.register_runtime_adapter(registry.RuntimeAdapterRegistration(
        role=registry.RUNTIME_ROLE_VPN_DATAPLANE, adapter_id=adapter_id, priority=1,
        capabilities=frozenset(), replacement_targets=frozenset(), resolver=lambda: {"ready": True},
    ))
    controller = watchdog_service._watchdog_runtime_controller(routing={})
    assert type(controller) is control.VpnRuntimeController
    assert controller.get_state()["failover_supported"] is False
    assert type(control.get_vpn_runtime_controller(controller.vpn_adapter, registration=None)) is control.VpnRuntimeController

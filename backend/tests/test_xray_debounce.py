from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from threading import Event, Lock
import pytest

from fwrouter_api.db.connection import db_session
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
from fwrouter_api.services.xray_vpn_auto_pending import (
    XRAY_VPN_AUTO_DEBOUNCE_SECONDS,
    XRAY_VPN_AUTO_PENDING_KEY,
    XRAY_VPN_AUTO_RETRY_SECONDS,
    _finish_revision,
    clear_pending_revision_after_success,
    dispatch_due_xray_vpn_auto_reconcile,
    get_xray_vpn_auto_pending_state,
    mark_xray_vpn_auto_pending,
    pending_is_due,
    run_xray_vpn_auto_reconcile,
)


def _seed_server(server_id: str, *, vpn_auto: bool, priority: int, global_list: bool = True) -> None:
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state, raw_json) "
            "VALUES (?, ?, 'pytest', 'active', '{}')",
            (server_id, server_id),
        )
        connection.execute(
            "INSERT INTO server_preferences (server_id, vpn_auto, vpn_auto_priority, vpn_auto_priority_origin, global_list) "
            "VALUES (?, ?, ?, 'manual', ?)",
            (server_id, int(vpn_auto), priority, int(global_list)),
        )


def _mark(trigger: str = "test", *, now: datetime | None = None) -> dict:
    with db_session() as connection:
        return mark_xray_vpn_auto_pending(connection, trigger=trigger, now=now)


def test_trailing_quiet_deadline_persists_and_resets_revision() -> None:
    base = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
    first = _mark(now=base)
    second = _mark(now=base + timedelta(seconds=90))

    assert first["revision"] == 1
    assert second["revision"] == 2
    assert second["due_at"] == "2026-09-29T12:04:30Z"
    assert not pending_is_due(second, now=base + timedelta(seconds=269))
    assert pending_is_due(second, now=base + timedelta(seconds=270))
    # Readback uses the settings row, so a process restart does not lose the deadline.
    assert get_xray_vpn_auto_pending_state()["revision"] == 2
    assert XRAY_VPN_AUTO_DEBOUNCE_SECONDS == 180


def test_concurrent_explicit_markers_get_distinct_monotonic_revisions() -> None:
    def mark_one(index: int) -> int:
        return _mark(f"parallel-{index}")["revision"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        revisions = list(pool.map(mark_one, range(6)))
    assert sorted(revisions) == list(range(1, 7))
    assert get_xray_vpn_auto_pending_state()["revision"] == 6


def test_failure_retains_pending_with_bounded_retry_and_success_is_revision_cas() -> None:
    now = datetime.now(timezone.utc)
    marked = _mark(now=now)
    assert _finish_revision(marked["revision"], ok=False, error_code="TEST_FAILED", now=now)
    failed = get_xray_vpn_auto_pending_state()
    assert failed["pending"] is True
    assert failed["status"] == "failed"
    assert failed["last_error_code"] == "TEST_FAILED"
    assert datetime.fromisoformat(failed["next_retry_at"].replace("Z", "+00:00")) == now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS)
    assert not pending_is_due(failed, now=now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS - 1))
    assert pending_is_due(failed, now=now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS + 1))

    newer = _mark(now=now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS + 2))
    assert clear_pending_revision_after_success(marked["revision"]) is False
    assert get_xray_vpn_auto_pending_state()["revision"] == newer["revision"]
    assert get_xray_vpn_auto_pending_state()["pending"] is True
    assert clear_pending_revision_after_success(newer["revision"]) is True
    assert get_xray_vpn_auto_pending_state()["status"] == "applied"


def test_manual_preferences_only_debounce_eligibility_shape(monkeypatch) -> None:
    from fwrouter_api.services.server_preferences import update_server_preferences

    _seed_server("eligible", vpn_auto=True, priority=-1)
    _seed_server("manual-only", vpn_auto=False, priority=-1)
    monkeypatch.setattr(
        "fwrouter_api.services.server_preferences._maybe_reselect_vpn_auto_after_membership_change",
        lambda **_: {"ok": True, "triggered": False},
    )
    calls: list[bool] = []

    def callback(*, enabled: bool):
        calls.append(enabled)
        return {"ok": True}

    def selection_revision() -> int:
        with db_session() as connection:
            return read_selection_revision(connection)

    # Cross the auto-eligibility boundary; intent/audit and pending marker commit together.
    assert update_server_preferences("eligible", vpn_auto_priority=0, reconcile_after_preferences=callback)["ok"]
    first_selection_revision = selection_revision()
    assert first_selection_revision == 1
    state = get_xray_vpn_auto_pending_state()
    assert state["pending"] is True and state["revision"] == 1
    # Priority still advances the Core fence and reconcile path, but 0 -> 1
    # leaves the Xray eligible identity set unchanged.
    assert update_server_preferences("eligible", vpn_auto_priority=1, reconcile_after_preferences=callback)["ok"]
    assert selection_revision() == first_selection_revision + 1
    assert get_xray_vpn_auto_pending_state()["revision"] == 1
    # A global-list-only update still uses immediate Mihomo callback, never Xray pending.
    assert update_server_preferences("eligible", global_list=False, reconcile_after_preferences=callback)["ok"]
    assert get_xray_vpn_auto_pending_state()["revision"] == 1
    assert selection_revision() == first_selection_revision + 1
    # Enabling vpn_auto while priority remains -1 is not an eligible Xray identity.
    assert update_server_preferences("manual-only", vpn_auto=True, reconcile_after_preferences=callback)["ok"]
    assert get_xray_vpn_auto_pending_state()["revision"] == 1
    assert selection_revision() == first_selection_revision + 1
    assert calls == [True, True, True]


def test_ordinary_exclusive_pool_preference_edit_has_no_runtime_or_xray_work(monkeypatch) -> None:
    from fwrouter_api.services.server_preferences import (
        _eligible_vpn_auto_server_ids,
        update_server_preferences,
    )
    from fwrouter_api.services.vpn_auto_exclusive import get_vpn_auto_exclusive_source_ref

    _seed_server("outside-exclusive", vpn_auto=True, priority=0)
    _seed_server("inside-exclusive", vpn_auto=True, priority=0)
    source_ref = "src:" + "a" * 64
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_server_memberships "
            "(source_id, server_id, source_url, entry_identity_hash, is_active) "
            "VALUES (?, ?, ?, ?, 1)",
            (source_ref, "inside-exclusive", f"saved:{source_ref}", "entry:inside-exclusive"),
        )
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) "
            "VALUES ('vpn_auto_exclusive_source_ref', ?, CURRENT_TIMESTAMP)",
            (json.dumps({"source_ref": source_ref}),),
        )
        eligible_before = _eligible_vpn_auto_server_ids(connection)

    assert get_vpn_auto_exclusive_source_ref() == source_ref
    assert eligible_before == ["inside-exclusive"]

    runtime_calls: list[bool] = []
    selector_calls: list[bool] = []
    monkeypatch.setattr(
        "fwrouter_api.services.server_preferences._maybe_reselect_vpn_auto_after_membership_change",
        lambda **_: selector_calls.append(True) or {"ok": True, "triggered": False},
    )
    result = update_server_preferences(
        "outside-exclusive",
        vpn_auto_priority=1,
        reconcile_after_preferences=lambda *, enabled: runtime_calls.append(enabled) or {"ok": True},
    )

    assert result["ok"] is True
    assert result["mihomo_reconcile"] is None
    assert result["auto_select"] is None
    assert result["xray_vpn_auto_reconcile"] is None
    assert runtime_calls == []
    assert selector_calls == []
    with db_session() as connection:
        assert read_selection_revision(connection) == 0
        assert _eligible_vpn_auto_server_ids(connection) == eligible_before
        outside = connection.execute(
            "SELECT vpn_auto, vpn_auto_priority FROM server_preferences WHERE server_id=?",
            ("outside-exclusive",),
        ).fetchone()
        assert outside is not None and outside["vpn_auto"] == 1 and outside["vpn_auto_priority"] == 1
        binding_count = connection.execute("SELECT COUNT(*) FROM provider_bindings").fetchone()[0]
    assert binding_count == 0
    assert get_xray_vpn_auto_pending_state()["revision"] == 0


def test_bulk_membership_batches_only_changed_eligible_set(monkeypatch) -> None:
    from fwrouter_api.services.server_preferences import replace_vpn_auto_servers

    _seed_server("a", vpn_auto=True, priority=1)
    _seed_server("b", vpn_auto=False, priority=1)
    monkeypatch.setattr(
        "fwrouter_api.services.server_preferences._maybe_reselect_vpn_auto_after_membership_change",
        lambda **_: {"ok": True, "triggered": False},
    )
    result = replace_vpn_auto_servers(["b"], reconcile_after_preferences=lambda **_: {"ok": True})
    assert result["ok"] is True
    state = get_xray_vpn_auto_pending_state()
    assert state["pending"] is True
    assert state["revision"] == 1
    assert state["trigger"] == "vpn_auto_membership"


def test_scheduler_dispatch_due_and_deferred_state(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    monkeypatch.setattr(pending, "_confirmed_applied_config_drift", lambda: False)
    dispatched: list[dict] = []
    monkeypatch.setattr(
        pending,
        "submit_xray_vpn_auto_reconcile",
        lambda **kwargs: dispatched.append(kwargs) or {"ok": True, "status": "dispatched"},
    )
    _mark(now=now)
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: False)
    assert dispatch_due_xray_vpn_auto_reconcile(now=now)["status"] == "not_due"
    assert get_xray_vpn_auto_pending_state()["status"] == "pending"

    _mark(now=now - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    assert dispatch_due_xray_vpn_auto_reconcile(now=now)["status"] == "dispatched"
    assert dispatched == [{
        "requested_by": "runtime_convergence_scheduler",
        "bypass": False,
        "expected_revision": get_xray_vpn_auto_pending_state()["revision"],
    }]

    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: False)
    result = dispatch_due_xray_vpn_auto_reconcile(now=now)
    assert result["status"] == "deferred"
    deferred = get_xray_vpn_auto_pending_state()
    assert deferred["pending"] is True
    assert deferred["status"] == "deferred"
    # Recovery after Xray/provider authority returns bypasses the old quiet deadline.
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    result = dispatch_due_xray_vpn_auto_reconcile(now=now)
    assert result["status"] == "dispatched"
    assert dispatched[-1]["bypass"] is True


def test_only_readable_active_config_mismatch_against_last_applied_snapshot_is_critical(monkeypatch) -> None:
    from fwrouter_api.services import xray_materialize, xray_runtime_state
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    monkeypatch.setattr(
        xray_runtime_state,
        "_load_xray_bindings_state",
        lambda: {
            "generated_at": "2026-09-29T00:00:00Z",
            "bindings_count": 1,
            "applied_count": 1,
            "bindings": [{"client_email": "known@fwrouter.local"}],
            "client_modes": [],
        },
    )
    monkeypatch.setattr(xray_materialize, "_load_active_config_payload", lambda: ({"inbounds": []}, None))
    monkeypatch.setattr(
        xray_materialize,
        "_verify_active_config_bindings",
        lambda _: {"ok": False, "missing_clients": [{"client_email": "known@fwrouter.local"}]},
    )
    monkeypatch.setattr(xray_materialize, "_verify_active_config_client_modes", lambda _: {"ok": True})
    assert pending._confirmed_applied_config_drift() is True

    monkeypatch.setattr(xray_materialize, "_load_active_config_payload", lambda: (None, {"reason": "active_config_unreadable"}))
    assert pending._confirmed_applied_config_drift() is False
    monkeypatch.setattr(xray_materialize, "_load_active_config_payload", lambda: ({"inbounds": []}, None))
    monkeypatch.setattr(xray_materialize, "_verify_active_config_bindings", lambda _: {"ok": False, "reason": "active_config_unreadable"})
    assert pending._confirmed_applied_config_drift() is False


def test_scheduler_critical_drift_bypasses_quiet_window(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    _mark()
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    monkeypatch.setattr(pending, "_confirmed_applied_config_drift", lambda: True)
    dispatched: list[dict] = []
    monkeypatch.setattr(
        pending,
        "submit_xray_vpn_auto_reconcile",
        lambda **kwargs: dispatched.append(kwargs) or {"ok": True, "status": "dispatched"},
    )
    result = dispatch_due_xray_vpn_auto_reconcile()
    assert result["status"] == "dispatched"
    assert dispatched[0]["bypass"] is True


def test_startup_bypass_clears_only_after_full_success(monkeypatch) -> None:
    from fwrouter_api.services import bootstrap

    _mark()
    success = {
        "ok": True,
        "status": "success",
        "inventory_authority": "persisted_success",
        "final_mihomo_reconcile": {"ok": True},
        "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
    }
    monkeypatch.setattr(bootstrap, "_recover_startup_xray_subscription_profiles_under_guard", lambda: dict(success))
    result = bootstrap.recover_startup_xray_subscription_profiles()
    assert result["pending_revision_cleared"] is True
    assert get_xray_vpn_auto_pending_state()["pending"] is False

    newer = _mark("startup-failure")
    failed = {**success, "final_mihomo_reconcile": {"ok": False}}
    monkeypatch.setattr(bootstrap, "_recover_startup_xray_subscription_profiles_under_guard", lambda: dict(failed))
    result = bootstrap.recover_startup_xray_subscription_profiles()
    assert "pending_revision_cleared" not in result
    assert get_xray_vpn_auto_pending_state()["revision"] == newer["revision"]
    assert get_xray_vpn_auto_pending_state()["pending"] is True


def test_authoritative_subscription_bypass_clears_only_after_final_profile_promotion(monkeypatch) -> None:
    from fwrouter_api.services import subscription_pipeline

    _mark()
    full_success = {
        "ok": True,
        "runtime_verified": True,
        "xray_vpn_auto_reconcile": {"ok": True, "status": "success"},
        "xray_profile_reconcile": {"ok": True, "status": "success"},
        "final_mihomo_reconcile": {"ok": True},
        "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
    }
    monkeypatch.setattr(
        subscription_pipeline,
        "_apply_prepared_subscription_refresh_under_xray_guard",
        lambda _prepared, *, inventory_admission=None: dict(full_success),
    )
    result = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})
    assert result["pending_revision_cleared"] is True
    assert get_xray_vpn_auto_pending_state()["status"] == "applied"

    next_revision = _mark("provider-final-failure")
    failed = {**full_success, "ok": False, "final_mihomo_reconcile": {"ok": False}}
    monkeypatch.setattr(
        subscription_pipeline,
        "_apply_prepared_subscription_refresh_under_xray_guard",
        lambda _prepared, *, inventory_admission=None: dict(failed),
    )
    result = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})
    assert "pending_revision_cleared" not in result
    assert get_xray_vpn_auto_pending_state()["revision"] == next_revision["revision"]
    assert get_xray_vpn_auto_pending_state()["pending"] is True


def test_explicit_apply_now_records_immediate_revision_and_bypasses_quiet_window(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    calls: list[dict] = []
    monkeypatch.setattr(
        pending,
        "submit_xray_vpn_auto_reconcile",
        lambda **kwargs: calls.append(kwargs) or {"ok": True, "status": "dispatched"},
    )
    result = pending.request_xray_vpn_auto_apply_now(requested_by="operator")
    state = get_xray_vpn_auto_pending_state()
    assert result["status"] == "dispatched"
    assert state["pending"] is True
    assert state["trigger"] == "explicit_apply_now"
    assert pending.pending_is_due(state)
    assert calls == [{"requested_by": "operator", "bypass": True, "expected_revision": state["revision"]}]


def test_stale_queued_bypass_cannot_skip_newer_manual_quiet_window(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    old = pending.mark_xray_vpn_auto_pending  # capture the public transaction writer
    with db_session() as connection:
        queued = old(connection, trigger="explicit", immediate=True)
    newer = _mark("manual", now=datetime.now(timezone.utc))
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    calls = {"value": 0}
    monkeypatch.setattr(
        pending,
        "_finalize_xray_vpn_auto",
        lambda **_: calls.__setitem__("value", calls["value"] + 1) or {"ok": True, "status": "success"},
    )

    result = run_xray_vpn_auto_reconcile(
        requested_by="stale-queued-job",
        bypass=True,
        expected_revision=queued["revision"],
    )
    assert result["status"] == "pending"
    assert calls["value"] == 0
    state = get_xray_vpn_auto_pending_state()
    assert state["revision"] == newer["revision"]
    assert state["pending"] is True
    assert state["status"] == "pending"


def test_critical_drift_does_not_bypass_failure_retry_deadline(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    now = datetime.now(timezone.utc)
    marked = _mark(now=now - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    _finish_revision(marked["revision"], ok=False, error_code="TEMP", now=now)
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    monkeypatch.setattr(pending, "_confirmed_applied_config_drift", lambda: True)
    dispatched: list[dict] = []
    monkeypatch.setattr(
        pending,
        "submit_xray_vpn_auto_reconcile",
        lambda **kwargs: dispatched.append(kwargs) or {"ok": True, "status": "dispatched"},
    )
    assert dispatch_due_xray_vpn_auto_reconcile(now=now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS - 1))["status"] == "not_due"
    assert not dispatched
    assert dispatch_due_xray_vpn_auto_reconcile(now=now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS + 1))["status"] == "dispatched"
    assert dispatched[0]["bypass"] is True


def test_preference_and_audit_rollback_together_if_pending_marker_write_fails(monkeypatch) -> None:
    from fwrouter_api.services import server_preferences

    _seed_server("atomic", vpn_auto=True, priority=-1)
    monkeypatch.setattr(
        server_preferences,
        "_maybe_reselect_vpn_auto_after_membership_change",
        lambda **_: {"ok": True, "triggered": False},
    )

    def fail_marker(*args, **kwargs):
        raise RuntimeError("marker failure")

    monkeypatch.setattr("fwrouter_api.services.xray_vpn_auto_pending.mark_xray_vpn_auto_pending", fail_marker)
    with pytest.raises(RuntimeError, match="marker failure"):
        server_preferences.update_server_preferences("atomic", vpn_auto_priority=0)

    with db_session() as connection:
        row = connection.execute(
            "SELECT vpn_auto_priority FROM server_preferences WHERE server_id = 'atomic'"
        ).fetchone()
    assert row["vpn_auto_priority"] == -1
    assert get_xray_vpn_auto_pending_state()["pending"] is False


def test_worker_cas_keeps_newer_revision_created_during_reconcile(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    now = datetime.now(timezone.utc)
    first = _mark(now=now - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)

    def reconcile(*, requested_by: str):
        _mark("newer", now=now + timedelta(seconds=1))
        return {"ok": True, "status": "success"}

    monkeypatch.setattr(pending, "_finalize_xray_vpn_auto", reconcile)
    result = run_xray_vpn_auto_reconcile(requested_by="test", bypass=False)
    assert result["revision"] == first["revision"]
    assert result["cleared"] is False
    state = get_xray_vpn_auto_pending_state()
    assert state["revision"] == first["revision"] + 1
    assert state["pending"] is True


def test_cas_sql_update_cannot_overwrite_revision_committed_between_read_and_write(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    original = _mark(now=datetime.now(timezone.utc) - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    loaded = Event()
    resume = Event()
    save = pending._save_if_revision

    def paused_save(connection, value, revision):
        loaded.set()
        assert resume.wait(timeout=2)
        return save(connection, value, revision)

    monkeypatch.setattr(pending, "_save_if_revision", paused_save)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_finish = pool.submit(_finish_revision, original["revision"], ok=True)
        assert loaded.wait(timeout=2)
        newer = _mark("concurrent-intent")
        resume.set()
        assert old_finish.result(timeout=2) is False

    state = get_xray_vpn_auto_pending_state()
    assert state["revision"] == newer["revision"]
    assert state["pending"] is True


def test_worker_serializes_overlap_and_does_not_clear_skipped_module(monkeypatch) -> None:
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    now = datetime.now(timezone.utc)
    _mark(now=now - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)
    count = {"value": 0}
    entered = Event()
    second_waiting_for_guard = Event()
    release = Event()

    def slow_success(*, requested_by: str):
        count["value"] += 1
        entered.set()
        assert release.wait(timeout=2)
        return {"ok": True, "status": "success"}

    monkeypatch.setattr(pending, "_finalize_xray_vpn_auto", slow_success)
    from fwrouter_api.adapters import xray_common

    original_guard = xray_common.xray_writer_guard
    guard_calls = 0
    guard_calls_lock = Lock()

    @contextmanager
    def observe_guard(*args, **kwargs):
        nonlocal guard_calls
        with guard_calls_lock:
            guard_calls += 1
            if guard_calls == 2:
                second_waiting_for_guard.set()
        with original_guard(*args, **kwargs):
            yield

    monkeypatch.setattr(xray_common, "xray_writer_guard", observe_guard)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_xray_vpn_auto_reconcile, requested_by="test")
        assert entered.wait(timeout=2)
        second = pool.submit(run_xray_vpn_auto_reconcile, requested_by="test")
        assert second_waiting_for_guard.wait(timeout=2)
        assert not second.done()
        release.set()
        results = [first.result(timeout=2), second.result(timeout=2)]
    assert count["value"] == 1
    assert any(result.get("cleared") for result in results)

    skipped = _mark("disabled", now=now - timedelta(seconds=XRAY_VPN_AUTO_DEBOUNCE_SECONDS + 1))
    monkeypatch.setattr(pending, "_finalize_xray_vpn_auto", lambda **_: {"ok": True, "status": "skipped"})
    result = run_xray_vpn_auto_reconcile(requested_by="test")
    state = get_xray_vpn_auto_pending_state()
    assert result["status"] == "skipped"
    assert state["revision"] == skipped["revision"]
    assert state["pending"] is True
    assert state["status"] == "deferred"
    assert pending_is_due(state)  # scheduler dispatch remains bounded to its existing 60s tick


def test_job_registration_uses_single_resource_lock() -> None:
    from fwrouter_api.jobs.extended_handlers import register_extended_handlers
    from fwrouter_api.services.xray_vpn_auto_pending import XRAY_VPN_AUTO_RECONCILE_JOB

    manager = get_default_job_manager()
    register_extended_handlers(manager)
    assert manager._get_handler(XRAY_VPN_AUTO_RECONCILE_JOB) is not None


def test_existing_xray_status_route_projects_pending_read_only_and_apply_now_route_is_additive(monkeypatch) -> None:
    from fwrouter_api.routes import xray as xray_routes

    marked = _mark("route-test")
    monkeypatch.setattr(xray_routes, "xray_service_call", lambda _: (True, {"runtime_state": "running"}))
    status = xray_routes.get_xray_endpoint()
    assert status.data["xray"]["vpn_auto_reconcile"]["revision"] == marked["revision"]
    assert status.data["xray"]["vpn_auto_reconcile"]["pending"] is True

    calls: list[dict] = []
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.request_xray_vpn_auto_apply_now",
        lambda **kwargs: calls.append(kwargs) or {"ok": True, "status": "dispatched"},
    )
    response = xray_routes.apply_xray_vpn_auto_reconcile_endpoint(
        xray_routes.XrayRequestedByRequest(requested_by="operator")
    )
    assert response.ok is True
    assert calls == [{"requested_by": "operator"}]


def test_pending_setting_payload_is_bounded_and_non_sensitive() -> None:
    _mark("server_preferences")
    with db_session() as connection:
        row = connection.execute(
            "SELECT value_json FROM settings WHERE key = ?",
            (XRAY_VPN_AUTO_PENDING_KEY,),
        ).fetchone()
    payload = json.loads(row["value_json"])
    assert set(payload) <= {
        "revision", "pending", "status", "due_at", "trigger", "updated_at",
        "attempt_count", "last_attempt_at", "last_error_code", "next_retry_at", "applied_revision",
    }
    assert "server_id" not in payload and "url" not in payload


def _mark_fixed_owner():
    with db_session() as connection:
        return mark_xray_vpn_auto_pending(
            connection, trigger="global_fixed_server", immediate=True,
            workflow={"kind": "global_fixed_server", "phase": "core_verified"},
        )


def test_generic_success_cannot_clear_fixed_owner_but_failure_can_schedule_retry():
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    marker = _mark_fixed_owner()
    revision = marker["revision"]
    assert clear_pending_revision_after_success(revision) is False
    with db_session() as connection:
        assert _load_row(connection) == marker
    assert _finish_revision(revision, ok=False, error_code="FIXED_RETRY")
    with db_session() as connection:
        failed = _load_row(connection)
    assert failed["pending"] is True and failed["status"] == "failed"
    assert failed["workflow"] == marker["workflow"]
    assert failed["next_retry_at"] and failed["last_error_code"] == "FIXED_RETRY"


@pytest.mark.parametrize("next_fixed", [False, True])
def test_fixed_dispatch_does_not_claim_superseding_revision(monkeypatch, next_fixed):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    first = _mark_fixed_owner()
    read_owner = pending.pending_fixed_workflow_state
    replacement = {}

    def replace_after_read():
        owner = read_owner()
        with db_session() as connection:
            replacement.update(mark_xray_vpn_auto_pending(
                connection, trigger="new_intent", immediate=True, supersede_fixed_workflow=True,
                workflow=first["workflow"] if next_fixed else None,
            ))
        return owner

    monkeypatch.setattr(pending, "pending_fixed_workflow_state", replace_after_read)
    monkeypatch.setattr(pending, "_begin_attempt", lambda *_: pytest.fail("claimed newer intent"))
    result = run_xray_vpn_auto_reconcile(requested_by="pytest", bypass=True)
    assert result["status"] == "superseded"
    assert result["revision"] == replacement["revision"] > first["revision"]
    with db_session() as connection:
        assert pending._load_row(connection) == replacement


@pytest.mark.parametrize("invalid", [True, "1", 1.0, None, "invalid"])
def test_invalid_fixed_revision_blocks_generic_and_owned_generation(invalid):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    marker = _mark_fixed_owner()
    marker["revision"] = invalid
    with db_session() as connection:
        pending._save(connection, marker)
        assert pending._admission_fixed_workflow_pending(connection)
    assert pending._admission_fixed_workflow_pending()
    assert not pending._assert_xray_generation_authorized()
    assert not pending._assert_xray_generation_authorized(1)
    assert not clear_pending_revision_after_success(1)
    result = run_xray_vpn_auto_reconcile(requested_by="pytest", bypass=True)
    assert result["pending"] is True and result["ok"] is False
    assert result["error_code"] == "GLOBAL_FIXED_SERVER_REVISION_INVALID"
    assert dispatch_due_xray_vpn_auto_reconcile() == result
    assert pending.request_xray_vpn_auto_apply_now(requested_by="pytest") == result
    with db_session() as connection:
        assert pending._load_row(connection) == marker


def test_scheduler_dispatches_due_fixed_owner_without_generic_inventory_probes(monkeypatch):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    marker = _mark_fixed_owner()
    now = datetime.fromisoformat(marker["due_at"].replace("Z", "+00:00"))
    monkeypatch.setattr(pending, "_confirmed_applied_config_drift", lambda: pytest.fail("generic drift probe"))
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: pytest.fail("generic inventory probe"))
    calls = []
    monkeypatch.setattr(pending, "submit_xray_vpn_auto_reconcile", lambda **kw: calls.append(kw) or {"ok": True, "status": "dispatched"})
    result = pending.dispatch_due_xray_vpn_auto_reconcile(now=now)
    assert result["status"] == "dispatched"
    assert calls == [{"requested_by": "runtime_convergence_scheduler", "bypass": False, "expected_revision": marker["revision"]}]

    assert _finish_revision(marker["revision"], ok=False, now=now)
    retry = now + timedelta(seconds=XRAY_VPN_AUTO_RETRY_SECONDS)
    assert dispatch_due_xray_vpn_auto_reconcile(now=retry - timedelta(seconds=1))["status"] == "not_due"
    assert len(calls) == 1
    assert dispatch_due_xray_vpn_auto_reconcile(now=retry)["status"] == "dispatched"
    assert calls[1] == calls[0]
    assert pending._defer_revision(marker["revision"], now=retry)
    assert dispatch_due_xray_vpn_auto_reconcile(now=retry)["status"] == "dispatched"
    assert calls[2] == calls[0]


def test_subscription_publication_does_not_claim_fixed_owner(monkeypatch):
    from fwrouter_api.services import subscription_pipeline, xray_vpn_auto_pending as pending

    marker = _mark_fixed_owner()
    monkeypatch.setattr(pending, "clear_pending_revision_after_success",
                        lambda *_: pytest.fail("subscription cannot claim fixed completion"))
    monkeypatch.setattr(
        subscription_pipeline, "_apply_prepared_subscription_refresh_under_xray_guard",
        lambda *_args, **_kwargs: {
            "ok": True, "runtime_verified": True,
            "xray_vpn_auto_reconcile": {"ok": True, "status": "success"},
            "xray_profile_reconcile": {"ok": True, "status": "success"},
            "final_mihomo_reconcile": {"ok": True},
            "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
        },
    )
    result = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})
    assert result["ok"] and "pending_revision_cleared" not in result
    with db_session() as connection:
        assert pending._load_row(connection) == marker


@pytest.mark.parametrize("change", ["private_receipt", "phase", "retry_deadline"])
def test_fixed_attempt_rechecks_owner_and_retry_deadline_before_claim(monkeypatch, change):
    from fwrouter_api.services import server_global_selection, xray_vpn_auto_pending as pending

    marker = _mark_fixed_owner()
    read_public = pending.get_xray_vpn_auto_pending_state
    replacement = {}

    def replace_after_public_read():
        snapshot = read_public()
        if replacement:
            return snapshot
        with db_session() as connection:
            current = pending._load_row(connection)
            if change == "private_receipt":
                current["workflow"]["mihomo_generation_receipt"] = {"job_id": "other-owner"}
            elif change == "phase":
                current["workflow"]["phase"] = "xray_verified"
            else:
                current["status"] = "failed"
                current["next_retry_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            pending._save(connection, current)
            replacement.update(current)
        return snapshot

    monkeypatch.setattr(pending, "get_xray_vpn_auto_pending_state", replace_after_public_read)
    monkeypatch.setattr(
        server_global_selection, "resume_global_fixed_server_workflow",
        lambda *_args, **_kwargs: pytest.fail("stale claim resumed the workflow"),
    )
    result = run_xray_vpn_auto_reconcile(
        requested_by="pytest", bypass=True, expected_revision=marker["revision"],
    )
    assert result["pending"] is True and result["status"] == "pending"
    assert replacement["revision"] == marker["revision"]
    with db_session() as connection:
        assert pending._load_row(connection) == replacement


def test_pending_retry_writes_lock_before_reading_the_marker(monkeypatch):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    revision = _mark()["revision"]
    load = pending._load_row
    reads = []

    def guarded_read(connection):
        assert connection.in_transaction
        reads.append(True)
        return load(connection)

    monkeypatch.setattr(pending, "_load_row", guarded_read)
    assert pending._begin_attempt(revision)
    assert pending._finish_revision(revision, ok=False)
    assert pending._defer_revision(revision)
    assert len(reads) == 3


@pytest.mark.parametrize("field,value", [("revision", "1"), ("revision", True), ("revision", 1.0), ("pending", 1)])
def test_generic_success_cas_rejects_retyped_marker_after_read(monkeypatch, field, value):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    marker = _mark()
    revision = marker["revision"]
    assert revision == 1
    save = pending._save_if_revision

    def replace_before_save(connection, updated, expected):
        assert not connection.in_transaction
        marker[field] = value
        with db_session() as other:
            pending._save(other, marker)
        return save(connection, updated, expected)

    monkeypatch.setattr(pending, "_save_if_revision", replace_before_save)
    assert not clear_pending_revision_after_success(revision)
    with db_session() as connection:
        current = pending._load_row(connection)
    assert current == marker
    assert type(current[field]) is type(value)


def _staged_profile_receipt():
    return {
        "ok": True, "status": "success",
        "staged_publication_receipt": {"schema": 1, "staged_native_publication_complete": True},
        "generation_apply": {"public_snapshots_changed": False, "final_mihomo": {"ok": True}},
        "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
    }


@pytest.mark.parametrize("missing", ["vpn", "xray"])
def test_split_absent_wheel_defers_pending_without_touching_runtime(monkeypatch, missing):
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    marker = _mark(now=datetime.now(timezone.utc) - timedelta(seconds=200))
    monkeypatch.setattr(pending, "managed_component_available", lambda name: name != missing)
    monkeypatch.setattr(pending, "_confirmed_applied_config_drift_under_guard", lambda: pytest.fail("native probe"))
    monkeypatch.setattr(pending, "submit_xray_vpn_auto_reconcile", lambda **kw: pytest.fail("job submitted"))
    assert dispatch_due_xray_vpn_auto_reconcile()["status"] == "deferred"
    before = get_xray_vpn_auto_pending_state()
    assert before["revision"] == marker["revision"] and before["pending"] and before["attempt_count"] == 0
    assert run_xray_vpn_auto_reconcile(requested_by="pytest")["status"] == "deferred"
    assert get_xray_vpn_auto_pending_state() == before


@pytest.mark.parametrize("failure", ["xray", "mihomo", "promotion", "exception", "staged"])
def test_split_pending_worker_requires_verified_publication(monkeypatch, failure):
    from fwrouter_api.services import mihomo_config, subscription_profiles, xray_subscription_service
    from fwrouter_api.services import xray_vpn_auto_pending as pending

    marker = _mark()
    monkeypatch.setattr(pending, "_inventory_and_runtime_authoritative", lambda: True)

    def reconcile(**kwargs):
        if failure == "exception":
            raise ValueError("private diagnostic")
        if failure == "staged":
            return _staged_profile_receipt()
        return {"ok": True, "status": "pending" if failure == "xray" else "success"}

    calls = []
    monkeypatch.setattr(xray_subscription_service, "reconcile_xray_vpn_auto_subscription", reconcile)
    monkeypatch.setattr(mihomo_config, "reconcile_mihomo_runtime",
                        lambda: calls.append("mihomo") or {"ok": 1 if failure == "mihomo" else True})
    monkeypatch.setattr(subscription_profiles, "list_desired_subscription_xray_clients", lambda: [])
    monkeypatch.setattr(subscription_profiles, "promote_runtime_verified_subscription_nodes",
                        lambda _: calls.append("promotion") or {"profiles_count": False, "nodes_count": 0})
    result = run_xray_vpn_auto_reconcile(requested_by="pytest", bypass=True)
    state = get_xray_vpn_auto_pending_state()
    assert "private diagnostic" not in repr(result)
    assert result["ok"] is (failure == "staged")
    assert state["revision"] == marker["revision"] and state["pending"] is (failure != "staged")
    assert calls == {"mihomo": ["mihomo"], "promotion": ["mihomo", "promotion"]}.get(failure, [])


@pytest.mark.parametrize("case", ["staged", "wrong-count", "skipped", "failed-final", "unverified", "non-bool"])
def test_split_refresh_clears_only_matching_completed_generation(monkeypatch, case):
    from fwrouter_api.services import subscription_pipeline

    marker = _mark()
    profile = _staged_profile_receipt()
    result = {
        "ok": True, "runtime_verified": True,
        "xray_vpn_auto_reconcile": {"ok": True, "status": "success"},
        "xray_profile_reconcile": profile, "final_mihomo_reconcile": None,
        "public_profile_promote": dict(profile["public_profile_promote"]),
    }
    if case == "wrong-count":
        result["public_profile_promote"]["nodes_count"] = 3
    if case == "skipped":
        profile["status"] = "skipped"
    if case == "failed-final":
        result["final_mihomo_reconcile"] = {"ok": False}
    if case == "unverified":
        profile.pop("staged_publication_receipt")
    if case == "non-bool":
        result["xray_vpn_auto_reconcile"]["ok"] = "true"
    monkeypatch.setattr(subscription_pipeline, "_apply_prepared_subscription_refresh_under_xray_guard",
                        lambda *_args, **_kwargs: dict(result))
    refreshed = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})
    assert bool(refreshed.get("pending_revision_cleared")) is (case == "staged")
    state = get_xray_vpn_auto_pending_state()
    assert state["revision"] == marker["revision"] and state["pending"] is (case != "staged")

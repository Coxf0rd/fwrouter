from __future__ import annotations

from pathlib import Path
from threading import Event, Thread

import pytest

import fwrouter_api.adapters.subscription as adapter_module
import fwrouter_api.services.subscription_pipeline as pipeline_module
from fwrouter_api.adapters.subscription import (
    SubscriptionRefreshResult,
    SubscriptionRefreshStatus,
    SubscriptionServer,
)
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.services import subscription as subscription_service
from fwrouter_api.services import jobs, subscription_refresh_job as refresh_job
from fwrouter_api.services.server_state import ensure_routing_global_state
from fwrouter_api.services.subscription import (
    _source_id,
    compact_subscription_metadata,
    delete_subscription_source_intent,
    get_subscription_state,
    refresh_subscription_inventory_batch,
)


class _Adapter:
    def __init__(self, payloads: dict[str, tuple[str, ...]]) -> None:
        self.payloads = payloads

    def refresh(self, url: str) -> SubscriptionRefreshResult:
        names = self.payloads[url]
        return SubscriptionRefreshResult(
            status=SubscriptionRefreshStatus.SUCCESS,
            servers=[SubscriptionServer(server_id=n, server_name=n, provider_name="subscription", raw={"name": n, "type": "vless"}) for n in names],
            message="ok", metadata={"url": url},
        )


def _setup(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FWROUTER_MAINTENANCE_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_WATCHDOG_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FWROUTER_RUNTIME_CONVERGENCE_SCHEDULER_ENABLED", "false")
    get_settings.cache_clear()
    initialize_database()
    ensure_routing_global_state()


def _import(monkeypatch, sources: dict[str, tuple[str, ...]]) -> None:
    monkeypatch.setattr(adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", _Adapter(sources))
    refresh_subscription_inventory_batch(list(sources))


def _start_delete(source_ref: str, *, resume: str | None = None) -> dict:
    inputs = {"source_ref": source_ref}
    if resume is not None:
        inputs["resume_job_id"] = resume
    queued = jobs.create_job(
        refresh_job.SUBSCRIPTION_SOURCE_DELETE_OPERATION, lock_key=refresh_job.SUBSCRIPTION_REFRESH_LOCK_KEY,
        requested_by="api.subscription.source.delete", input_data=inputs,
    )
    job = jobs.mark_job_running(queued["job_id"])
    assert job["status"] == "running"
    return job


def _add_xray_server_override(server_id: str, *, subject_id: str = "xray:test", active: bool = True, deleted: bool = False, expires: str = "+1 day") -> None:
    with subscription_service.db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind,
                   stable_key, display_name, desired_mode, is_active, is_deleted
               ) VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'Test Xray client', 'vpn', ?, ?)""",
            (subject_id, subject_id, int(active), int(deleted)),
        )
        connection.execute(
            """INSERT INTO subject_server_overrides (subject_id, selected_server_id, selected_until)
               VALUES (?, ?, datetime('now', ?))""",
            (subject_id, server_id, expires),
        )


def test_source_delete_preserves_source_when_active_xray_override_targets_orphan(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    _add_xray_server_override("only")
    before = get_subscription_state()

    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is False
    assert result["error_code"] == "SUBSCRIPTION_DELETE_ACTIVE_XRAY_OVERRIDES"
    assert result["active_override_count"] == 1
    assert get_subscription_state() == before
    with subscription_service.db_session() as connection:
        membership = connection.execute(
            "SELECT is_active FROM subscription_server_memberships WHERE source_id=? AND server_id='only'",
            (_source_id(url),),
        ).fetchone()
    assert membership["is_active"] == 1


def test_source_delete_rechecks_xray_overrides_after_guarded_checkpoint(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    before = get_subscription_state()

    def add_override_during_guarded_preflight():
        _add_xray_server_override("only")
        return {"ok": True}

    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.subscription_inventory_checkpoint_write_gate",
        add_override_during_guarded_preflight,
    )

    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is False
    assert result["error_code"] == "SUBSCRIPTION_DELETE_ACTIVE_XRAY_OVERRIDES"
    assert get_subscription_state() == before


@pytest.mark.parametrize(
    ("active", "deleted", "expires"),
    [(True, False, "-1 day"), (False, False, "+1 day"), (True, True, "+1 day")],
)
def test_source_delete_ignores_expired_or_inactive_xray_override(
    monkeypatch, tmp_path: Path, active: bool, deleted: bool, expires: str,
) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    _add_xray_server_override("only", active=active, deleted=deleted, expires=expires)

    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is True


def test_source_delete_allows_active_xray_override_when_server_is_shared(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    first, second = "https://one.example/sub", "https://two.example/sub"
    _import(monkeypatch, {first: ("shared",), second: ("shared",)})
    _add_xray_server_override("shared")

    result = delete_subscription_source_intent(_source_id(first))

    assert result["ok"] is True
    assert result["orphaned_server_ids"] == []


def test_server_override_revalidates_target_after_source_deletion_race(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    with subscription_service.db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind,
                   stable_key, display_name, desired_mode, is_active
               ) VALUES ('xray:race', 'explicit_external_client', 'vless_client', 'xray',
                         'xray:race', 'Race client', 'vpn', 1)"""
        )

    from fwrouter_api.services import server_subject_overrides
    from fwrouter_api.services.server_subject_overrides import set_subject_server_override

    original_validate = server_subject_overrides._validate_user_selectable_server
    validations = 0
    deletion_results: list[dict[str, object]] = []

    def validate_then_delete(server_id: str) -> dict[str, object]:
        nonlocal validations
        validations += 1
        result = original_validate(server_id)
        if validations == 1:
            deletion_results.append(delete_subscription_source_intent(_source_id(url)))
        return result

    monkeypatch.setattr(server_subject_overrides, "_validate_user_selectable_server", validate_then_delete)

    result = set_subject_server_override("xray:race", "only")

    assert len(deletion_results) == 1
    assert deletion_results[0]["ok"] is True
    assert deletion_results[0]["orphaned_server_ids"] == ["only"]
    assert validations == 2
    assert result["ok"] is False
    assert result["error_code"] == "SERVER_NOT_FOUND_OR_INACTIVE"
    with subscription_service.db_session() as connection:
        override = connection.execute(
            "SELECT 1 FROM subject_server_overrides WHERE subject_id='xray:race'"
        ).fetchone()
    assert override is None


def test_source_delete_deactivates_only_exact_source_and_preserves_shared_server(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    first, second = "https://one.example/sub?token=secret", "https://two.example/sub"
    _import(monkeypatch, {first: ("orphan", "shared"), second: ("shared", "other")})
    with subscription_service.db_session() as connection:
        connection.execute(
            "UPDATE subscription_server_memberships SET is_active=0 WHERE source_id=? AND server_id='orphan'",
            (_source_id(first),),
        )

    result = delete_subscription_source_intent(_source_id(first))

    assert result["ok"] is True
    assert result["remaining_source_refs"] == [_source_id(second)]
    state = get_subscription_state()
    assert state["url"] == second
    assert all(_source_id(first) != item.get("source_ref") for item in compact_subscription_metadata(state["metadata"], redact_urls=True)["subscriptions"]["items"])
    with subscription_service.db_session() as connection:
        memberships = connection.execute("SELECT server_id, is_active, source_url FROM subscription_server_memberships WHERE source_id=?", (_source_id(first),)).fetchall()
        inventory = {row["server_id"]: row["inventory_state"] for row in connection.execute("SELECT server_id, inventory_state FROM servers")}
    assert {row["server_id"] for row in memberships if not row["is_active"]} == {"orphan", "shared"}
    assert all(row["source_url"] == f"deleted:{_source_id(first)}" for row in memberships)
    assert inventory == {"orphan": "missing", "shared": "active", "other": "active"}


def test_source_delete_last_source_never_keeps_its_last_good_snapshot(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    before = get_subscription_state()
    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is True
    state = get_subscription_state()
    assert state["url"] is None
    assert state["metadata"]["subscriptions"]["items"] == []
    assert state["last_success_at"] == before["last_success_at"]
    assert state["last_refresh_at"] == before["last_refresh_at"]
    assert result["remaining_source_refs"] == []
    with subscription_service.db_session() as connection:
        row = connection.execute("SELECT inventory_state FROM servers WHERE server_id='only'").fetchone()
        membership = connection.execute("SELECT is_active FROM subscription_server_memberships WHERE source_id=?", (_source_id(url),)).fetchone()
    assert row["inventory_state"] == "missing"
    assert membership["is_active"] == 0


def test_source_delete_does_not_change_intent_when_checkpoint_recovery_is_unproven(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    before = get_subscription_state()
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh",
        lambda: {"ok": False, "error_code": "XRAY_GENERATION_RECOVERY_FAILED"},
    )

    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_GENERATION_RECOVERY_FAILED"
    assert get_subscription_state() == before


def test_source_delete_rechecks_checkpoint_under_writer_guard_before_intent(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    before = get_subscription_state()
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    gate_observations: list[bool] = []
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh",
        lambda: {"ok": True, "status": "skipped"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.subscription_inventory_checkpoint_write_gate",
        lambda: gate_observations.append(xray_writer_guard_is_held()) or {
            "ok": False, "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED",
        },
    )

    result = delete_subscription_source_intent(_source_id(url))

    assert gate_observations == [True]
    assert result["ok"] is False
    assert result["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
    assert get_subscription_state() == before


def test_source_delete_selector_probe_is_outside_guard_and_stale_snapshot_preserves_source(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='only' WHERE id=1")

    probe_guard_states: list[bool] = []
    def stale_probe(**_kwargs):
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
        probe_guard_states.append(xray_writer_guard_is_held())
        from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
        with subscription_service.db_session() as connection:
            advance_selection_revision(connection)
        return {"auto_selectable_candidate_ids": ["only", "other"]}

    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", stale_probe)
    result = delete_subscription_source_intent(_source_id(url))

    assert probe_guard_states == [False]
    assert result["ok"] is False
    assert result["error_code"] == "VPN_AUTO_SELECTION_SNAPSHOT_STALE"
    assert get_subscription_state()["url"] == url


@pytest.mark.parametrize("change", ["add", "metadata", "primary"])
def test_source_delete_rejects_concurrent_registry_save_before_intent(
    monkeypatch, tmp_path: Path, change: str,
) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence, selection_pool_signature

    _setup(monkeypatch, tmp_path)
    target, other = "https://one.example/sub?token=private", "https://other.example/sub"
    added = "https://two.example/sub?token=winner"
    source_ref = _source_id(target)
    _import(monkeypatch, {target: ("only",), other: ("other",)})
    # Normalize batch and registry timestamps so primary-only is a real URL-only change.
    monkeypatch.setattr(subscription_service, "_utc_timestamp", lambda: "2026-01-01T00:00:00+00:00")
    before = subscription_service.save_subscription_url(other)["state"]
    assert before["url"] == other
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='only' WHERE id=1")
        connection.execute(
            """INSERT INTO provider_bindings(source_ref,provider_id,resource_id,logical_server_id,protocol,enabled,updated_at)
               VALUES(?,'pytest','resource','only','hysteria2',1,0)""",
            (source_ref,),
        )

    def inventory_snapshot():
        with subscription_service.db_session() as connection:
            return (
                read_selection_fence(connection), selection_pool_signature(connection),
                connection.execute("SELECT * FROM subscription_server_memberships ORDER BY source_id, server_id").fetchall(),
                connection.execute("SELECT * FROM servers ORDER BY server_id").fetchall(),
                connection.execute("SELECT * FROM provider_bindings ORDER BY source_ref").fetchall(),
            )

    inventory = inventory_snapshot()
    winners = []

    def save_during_probe(*, read_only):
        assert read_only and not xray_writer_guard_is_held()
        saved = subscription_service.save_subscription_url(
            {"add": added, "metadata": other, "primary": target}[change],
            metadata={"description": "private description"} if change == "metadata" else None,
        )
        assert saved["saved"]
        winners.append(saved["state"])
        assert inventory_snapshot() == inventory
        return {"auto_selectable_candidate_ids": ["only", "other"]}

    def unexpected_reconcile(*_args, **_kwargs):
        pytest.fail("A registry conflict must not reach inventory reconciliation or apply")

    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", save_during_probe)
    monkeypatch.setattr(subscription_service, "_upsert_subscription_servers", unexpected_reconcile)
    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", unexpected_reconcile)
    result = refresh_job.run_subscription_source_delete_job(_start_delete(source_ref))

    assert result["job_status"] == "failed" and result["stage"] == "preflight"
    assert result["error_code"] == "SUBSCRIPTION_STATE_SNAPSHOT_STALE"
    assert result["source"] == {"source_ref": source_ref, "deleted": False}
    assert result["runtime_verified"] is False and result["reconcile_pending"] is False
    assert "https://" not in repr(result) and "private" not in repr(result) and "winner" not in repr(result)
    winner, = winners
    urls = {item["url"] for item in winner["metadata"]["subscriptions"]["items"]}
    assert urls == ({target, other, added} if change == "add" else {target, other})
    if change == "metadata":
        assert winner["url"] == before["url"]
        assert winner["metadata"] == {**before["metadata"], "description": "private description"}
    elif change == "primary":
        assert winner["url"] == target != before["url"]
        assert winner["metadata"] == before["metadata"]
    else:
        assert winner["url"] == added
    assert get_subscription_state() == winner
    assert inventory_snapshot() == inventory
    with subscription_service.db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM operational_logs WHERE event_type='subscription.source_delete_requested'"
        ).fetchone() is None


def test_source_delete_remaining_inventory_rejects_superseded_metadata_snapshot(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    state_snapshot = get_subscription_state()
    from fwrouter_api.services.subscription import _upsert_subscription_servers, subscription_state_fingerprint
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    with subscription_service.db_session() as connection:
        expected_revision = read_selection_revision(connection)
        connection.execute(
            "UPDATE subscription_state SET metadata_json='{}', updated_at='later' WHERE id=1"
        )

    with pytest.raises(RuntimeError, match="SUBSCRIPTION_STATE_SNAPSHOT_STALE"):
        stale = SubscriptionServer(server_id="stale", server_name="stale", provider_name="subscription", raw={})
        _upsert_subscription_servers(
            [stale], servers_by_url={url: [stale]},
            expected_selection_revision=expected_revision,
            expected_subscription_state_fingerprint=subscription_state_fingerprint(state_snapshot),
        )
    with subscription_service.db_session() as connection:
        assert connection.execute("SELECT 1 FROM servers WHERE server_id='stale'").fetchone() is None


def test_source_delete_preserves_custom_local_ownership(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("custom-owned",)})
    with subscription_service.db_session() as connection:
        connection.execute("INSERT INTO server_custom_https_proxy (server_id, host, port) VALUES ('custom-owned', 'proxy.example', 443)")
    result = delete_subscription_source_intent(_source_id(url))
    assert result["ok"] is True
    assert result["orphaned_server_ids"] == []
    with subscription_service.db_session() as connection:
        row = connection.execute("SELECT inventory_state FROM servers WHERE server_id='custom-owned'").fetchone()
    assert row["inventory_state"] == "active"


def test_unknown_and_repeated_source_refs_fail_without_mutation(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    unknown = delete_subscription_source_intent(_source_id("https://unknown.example/sub"))
    assert unknown["ok"] is False
    assert unknown["error_code"] == "SUBSCRIPTION_SOURCE_NOT_FOUND"
    assert delete_subscription_source_intent(_source_id(url))["ok"] is True
    repeated = delete_subscription_source_intent(_source_id(url))
    assert repeated["ok"] is False
    assert repeated["error_code"] == "SUBSCRIPTION_SOURCE_NOT_FOUND"


def test_source_delete_refuses_current_fixed_target_before_intent_change(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("fixed",)})
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='fixed', desired_fixed_server_id='fixed' WHERE id=1")
    result = delete_subscription_source_intent(_source_id(url))
    assert result["ok"] is False
    assert result["error_code"] == "SUBSCRIPTION_DELETE_CURRENT_FIXED_SERVER"
    assert get_subscription_state()["url"] == url


def test_source_delete_refuses_current_auto_without_alternative(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("current",)})
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='current' WHERE id=1")
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", lambda **_kwargs: {"auto_selectable_candidate_ids": ["current"]})
    result = delete_subscription_source_intent(_source_id(url))
    assert result["ok"] is False
    assert result["error_code"] == "SUBSCRIPTION_DELETE_NO_AUTO_ALTERNATIVE"
    assert get_subscription_state()["url"] == url


def test_source_delete_allows_preflight_when_another_eligible_auto_target_exists(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("current",)})
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='current' WHERE id=1")
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", lambda **_kwargs: {"auto_selectable_candidate_ids": ["current", "alternative"]})

    result = delete_subscription_source_intent(_source_id(url))

    assert result["ok"] is True
    assert result["current_auto_server_id"] == "current"


def test_source_delete_apply_failure_is_partial_and_never_exposes_source_url(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub?token=private"
    _import(monkeypatch, {url: ("only",)})
    monkeypatch.setattr("fwrouter_api.services.jobs.update_job_running_result", lambda *_args, **_kwargs: None)
    apply_guard_state: list[bool] = []
    def apply_without_outer_guard(_result):
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
        apply_guard_state.append(xray_writer_guard_is_held())
        return {"ok": False, "stage": "apply_runtime", "error": {"code": "MIHOMO_APPLY_FAILED", "message": "candidate failed"}}
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_refresh_job.apply_subscription_import_result",
        apply_without_outer_guard,
    )

    from fwrouter_api.services.subscription_refresh_job import run_subscription_source_delete_job
    result = run_subscription_source_delete_job(_start_delete(_source_id(url)))

    assert result["job_status"] == "failed"
    assert result["reconcile_pending"] is True
    assert result["source"] == {"source_ref": _source_id(url), "deleted": True}
    assert apply_guard_state == [False]
    assert "token=private" not in repr(result)
    state = get_subscription_state()
    assert state["url"] is None
    assert state["metadata"]["subscriptions"]["items"] == []


@pytest.mark.parametrize("interrupt", ["before_commit", "after_commit"])
def test_source_delete_commits_inventory_and_pending_marker_together(
    monkeypatch, tmp_path: Path, interrupt: str,
) -> None:
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision, selection_pool_signature

    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub?token=private"
    _import(monkeypatch, {url: ("only",)})
    source_ref = _source_id(url)
    before = get_subscription_state()
    generation = subscription_service.get_subscription_native_generation_state()
    with subscription_service.db_session() as connection:
        revision = read_selection_revision(connection)
        pool = selection_pool_signature(connection)

    interruptions = []
    write_marker = subscription_service._write_subscription_inventory_candidate

    def stop_after_marker(connection, **kwargs):
        write_marker(connection, **kwargs)
        interruptions.append("before_commit")
        raise RuntimeError(url)

    def stop_before_apply(*_args, **_kwargs):
        interruptions.append("after_commit")
        raise RuntimeError(url)

    if interrupt == "before_commit":
        monkeypatch.setattr(subscription_service, "_write_subscription_inventory_candidate", stop_after_marker)
    monkeypatch.setattr("fwrouter_api.services.jobs.update_job_running_result", stop_before_apply)
    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", lambda _: pytest.fail("unexpected apply"))
    job = _start_delete(source_ref)
    result = refresh_job.run_subscription_source_delete_job(job)

    committed = interrupt == "after_commit"
    assert interruptions == [interrupt]
    assert result["job_status"] == "failed" and result["runtime_verified"] is False
    assert result["source"] == {"source_ref": source_ref, "deleted": committed}
    assert result["reconcile_pending"] is committed
    assert url not in repr(result)
    with subscription_service.db_session() as connection:
        marker = subscription_service._read_subscription_native_generation(connection)
        membership = connection.execute(
            "SELECT is_active, source_url FROM subscription_server_memberships WHERE source_id=?", (source_ref,),
        ).fetchone()
        server = connection.execute("SELECT inventory_state FROM servers WHERE server_id='only'").fetchone()
        audit = connection.execute(
            "SELECT 1 FROM operational_logs WHERE event_type='subscription.source_delete_requested'"
        ).fetchone()
        assert (audit is not None) is committed
        assert read_selection_revision(connection) == revision + int(selection_pool_signature(connection) != pool)
    if committed:
        assert get_subscription_state()["metadata"]["subscriptions"]["items"] == []
        assert tuple(membership) == (0, f"deleted:{source_ref}") and server[0] == "missing"
        assert marker["status"] == "pending" and marker["candidate_digest"] == marker["inventory_digest"]
        assert marker["candidate_revision"] == generation["candidate_revision"] + 1
        assert marker["delete_owner"]["job_id"] == job["job_id"]
        assert marker["delete_owner"]["source_ref"] == source_ref
        assert url not in repr(marker["delete_owner"])
        assert "delete_owner" not in subscription_service.get_subscription_native_generation_state()
        assert marker["candidate_digest"] not in repr(result)
    else:
        assert get_subscription_state() == before
        assert tuple(membership) == (1, url) and server[0] == "active"
        assert subscription_service.get_subscription_native_generation_state() == generation


@pytest.mark.parametrize("remaining", [False, True])
def test_delete_resume_transfers_only_the_interrupted_publication(monkeypatch, tmp_path, remaining):
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _setup(monkeypatch, tmp_path)
    url, other = "https://one.example/sub", "https://two.example/sub"
    ref = _source_id(url)
    _import(monkeypatch, {url: ("only",), **({other: ("other",)} if remaining else {})})
    original = _start_delete(ref)
    intent = delete_subscription_source_intent(ref, job_id=original["job_id"])
    generation = subscription_service.get_subscription_native_generation_state()
    assert generation["status"] == "pending" and generation["inventory_count"] > 0  # history remains
    jobs.mark_job_failed(original["job_id"], error_code="JOB_STALE_TIMEOUT", error_message="interrupted")
    monkeypatch.setattr(subscription_service, "_upsert_subscription_servers", lambda *a, **k: pytest.fail("rewritten"))
    monkeypatch.setattr(refresh_job, "delete_subscription_source_intent", lambda *a, **k: pytest.fail("repeated delete"))

    attempts = []

    def publish(refresh):
        assert refresh["state"]["url"] == (other if remaining else None)
        assert refresh["_delete_generation"] == intent["_delete_generation"]
        with xray_writer_guard():
            admission = subscription_service._claim_subscription_inventory_admission()
            admission = subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": refresh})
            if not attempts:
                attempts.append((refresh, admission))
                return {"ok": False, "stage": "apply_runtime"}
            previous, stale = attempts[0]
            with pytest.raises(subscription_service.SubscriptionInventoryGenerationBlocked):
                subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": previous})
            assert not subscription_service._subscription_inventory_generation_gate(stale)["ok"]
            assert not subscription_service._commit_inventory_promotion(stale, None)["ok"]
            promotion = subscription_service._commit_inventory_promotion(admission, None)
            assert not subscription_service._commit_inventory_promotion(stale, None)["ok"]
            return {"ok": True, "runtime_verified": True, "inventory_generation_promotion": promotion}

    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", publish)
    second = _start_delete(ref, resume=original["job_id"])
    failed = refresh_job.run_subscription_source_delete_job(second)
    assert failed["job_status"] == "failed" and failed["reconcile_pending"] is True
    assert subscription_service.get_subscription_native_generation_state() == generation
    jobs.mark_job_failed(second["job_id"], error_code=failed["error_code"], error_message="failed", result=failed)
    third = _start_delete(ref, resume=second["job_id"])
    result = refresh_job.run_subscription_source_delete_job(third)
    assert result["job_status"] == "success" and result["orphaned_servers_count"] == 1
    jobs.mark_job_success(third["job_id"], result=result)
    with subscription_service.db_session() as connection:
        final = subscription_service._read_subscription_native_generation(connection)
        assert final["status"] == "verified" and "delete_owner" not in final
        assert (final["verified_digest"], final["verified_revision"]) == intent["_delete_generation"]
        assert connection.execute("SELECT COUNT(*) FROM operational_logs WHERE event_type="
                                  "'subscription.source_delete_requested'").fetchone()[0] == 1
    retry = refresh_job.run_subscription_source_delete_job(_start_delete(ref, resume=third["job_id"]))
    assert retry["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"


@pytest.mark.parametrize("change", [
    "wrong_id", "wrong_source", "queue_timeout", "failed_without_evidence", "untyped", "legacy", "checkpoint",
    "readded", "metadata", "selection", "revision", "digest", "before_bind",
])
def test_delete_resume_fails_closed(monkeypatch, tmp_path, change):
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    ref = _source_id(url)
    selection_drift = change in {"selection", "before_bind"}
    sources = {url: ("only",)}
    other_url = "https://two.example/sub"
    if selection_drift or change == "wrong_source":
        sources[other_url] = ("changed",)
    _import(monkeypatch, sources)
    original = _start_delete(ref)["job_id"]
    assert delete_subscription_source_intent(ref, job_id=None if change == "legacy" else original)["ok"]
    code = {"queue_timeout": "JOB_STALE_QUEUE_TIMEOUT", "failed_without_evidence": "JOB_HANDLER_FAILED"}
    jobs.mark_job_failed(original, error_code=code.get(change, "JOB_STALE_TIMEOUT"), error_message="interrupted")
    if change == "readded":
        assert subscription_service.save_subscription_url(url)["saved"]
    if change == "checkpoint":
        monkeypatch.setattr(subscription_service, "_subscription_inventory_checkpoint_write_gate",
                            lambda: {"ok": False, "status": "pending"})
    with subscription_service.db_session() as connection:
        if change == "untyped":
            connection.execute("UPDATE jobs SET job_type='subscription_refresh' WHERE job_id=?", (original,))
        if change == "metadata":
            connection.execute("UPDATE subscription_state SET metadata_json='{}' WHERE id=1")
        if selection_drift:
            assert connection.execute("SELECT inventory_state FROM servers WHERE server_id='changed'").fetchone()[0] == "active"
            assert connection.execute("SELECT active_auto_server_id FROM routing_global_state WHERE id=1").fetchone()[0] != "changed"
        if change == "selection":
            connection.execute("UPDATE routing_global_state SET active_auto_server_id='changed' WHERE id=1")
        if change == "revision":
            subscription_service._write_subscription_inventory_candidate(connection, force_pending=True)
        if change == "digest":
            connection.execute("UPDATE servers SET server_name='changed' WHERE server_id='only'")
        before = subscription_service._read_subscription_native_generation(connection)

    def publish(refresh):
        assert change == "before_bind"
        with subscription_service.db_session() as connection:
            connection.execute("UPDATE routing_global_state SET active_auto_server_id='changed' WHERE id=1")
        with xray_writer_guard():
            admission = subscription_service._claim_subscription_inventory_admission()
            with pytest.raises(subscription_service.SubscriptionInventoryGenerationBlocked) as exc:
                subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": refresh})
            assert exc.value.result["reason"] == "delete_inventory_owner_stale"
        return {"ok": False, "stage": "inventory_generation_admission"}

    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", publish)
    previous = "00000000-0000-4000-8000-000000000001" if change == "wrong_id" else original
    request_ref = ref
    registry_before = None
    if change == "wrong_source":
        assert before["status"] == "pending" and before["delete_owner"]["job_id"] == original
        registry_before = get_subscription_state()
        assert registry_before["url"] == other_url
        request_ref = _source_id(other_url)
    job = _start_delete(request_ref, resume=previous)
    result = refresh_job.run_subscription_source_delete_job(job)
    assert result["job_status"] == "failed" and result["runtime_verified"] is False
    assert result["reconcile_pending"] is False
    if change == "before_bind":
        assert result["stage"] == "inventory_generation_admission" and result["source"]["deleted"] is True
        assert "pending" not in result["message"]
        jobs.mark_job_failed(job["job_id"], error_code=result["error_code"], error_message="stale", result=result)
        retry = refresh_job.run_subscription_source_delete_job(_start_delete(ref, resume=job["job_id"]))
        assert retry["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"
    else:
        assert result["source"]["deleted"] is False and result["stage"] == "preflight"
        if change in {"selection", "wrong_source"}:
            assert result["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"
        with subscription_service.db_session() as connection:
            assert subscription_service._read_subscription_native_generation(connection) == before
        if change == "wrong_source":
            assert get_subscription_state() == registry_before
    if change == "readded":
        assert get_subscription_state()["url"] == url


def test_source_delete_requires_publication_even_for_same_verified_digest(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    assert subscription_service.save_subscription_url(url)["saved"]
    with xray_writer_guard():
        with subscription_service.db_session() as connection:
            subscription_service._write_subscription_inventory_candidate(connection)
        admission = subscription_service._claim_subscription_inventory_admission()
        assert subscription_service._commit_inventory_promotion(admission, None)["ok"]

    result = delete_subscription_source_intent(_source_id(url))

    marker = subscription_service.get_subscription_native_generation_state()
    assert result["ok"] and marker["status"] == "pending"
    assert marker["candidate_digest"] == admission.digest
    assert marker["candidate_revision"] == admission.revision + 1
    assert marker["verified_digest"] is None and marker["verified_revision"] is None


@pytest.mark.parametrize("publication", [
    "superseded", "missing_marker", "wrong_owner", "registry_drift",
    "missing", "wrong_revision", "unverified_runtime", "not_published",
])
def test_source_delete_requires_its_own_verified_publication(monkeypatch, tmp_path: Path, publication: str) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub"
    _import(monkeypatch, {url: ("only",)})
    monkeypatch.setattr("fwrouter_api.services.jobs.update_job_running_result", lambda *_args, **_kwargs: None)

    def apply(refresh):
        digest, revision = refresh["_delete_generation"]
        assert refresh["inventory"]["active_count"] == 0
        if publication == "superseded":
            with xray_writer_guard(), subscription_service.db_session() as connection:
                subscription_service._write_subscription_inventory_candidate(connection)
            return pipeline_module.apply_prepared_subscription_refresh({"ok": True, "refresh": refresh})
        with subscription_service.db_session() as connection:
            if publication == "missing_marker":
                connection.execute("DELETE FROM settings WHERE key=?",
                                   (subscription_service.SUBSCRIPTION_NATIVE_GENERATION_KEY,))
            if publication == "wrong_owner":
                connection.execute("UPDATE settings SET value_json=json_set(value_json, '$.delete_owner.job_id', ?) "
                                   "WHERE key=?", ("00000000-0000-4000-8000-000000000001",
                                                   subscription_service.SUBSCRIPTION_NATIVE_GENERATION_KEY))
            if publication == "registry_drift":
                connection.execute("UPDATE subscription_state SET metadata_json='{}' WHERE id=1")
        result = {"ok": True, "runtime_verified": publication != "unverified_runtime"}
        if publication != "missing":
            result["inventory_generation_promotion"] = {
                "ok": True, "digest": digest, "revision": revision + int(publication == "wrong_revision"),
            }
        return result

    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", apply)
    monkeypatch.setattr(pipeline_module, "_apply_prepared_subscription_refresh_under_xray_guard",
                        lambda *_args, **_kwargs: pytest.fail("unexpected native publication"))
    ref = _source_id(url)
    job = _start_delete(ref)
    result = refresh_job.run_subscription_source_delete_job(job)

    assert result["job_status"] == "failed" and result["runtime_verified"] is False
    owned_pending = publication not in {"superseded", "missing_marker", "wrong_owner", "registry_drift"}
    assert result["source"]["deleted"] is True and result["reconcile_pending"] is owned_pending
    assert ("still pending" in result["message"]) is owned_pending
    assert result["stage"] == ("inventory_generation_admission" if publication == "superseded"
                               else "inventory_generation_promotion")
    if not owned_pending:
        jobs.mark_job_failed(job["job_id"], error_code=result["error_code"], error_message=result["message"], result=result)
        retry = refresh_job.run_subscription_source_delete_job(_start_delete(ref, resume=job["job_id"]))
        assert retry["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"


@pytest.mark.parametrize("failure", ["apply_receipt", "apply_exception", "success_event"])
def test_published_delete_does_not_report_pending_after_a_later_failure(monkeypatch, tmp_path, failure):
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    _setup(monkeypatch, tmp_path)
    url = "https://one.example/sub?token=private"
    ref = _source_id(url)
    _import(monkeypatch, {url: ("only",)})
    published = []

    def apply(refresh):
        with xray_writer_guard():
            admission = subscription_service._claim_subscription_inventory_admission()
            admission = subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": refresh})
            promotion = subscription_service._commit_inventory_promotion(admission, None)
        assert promotion["ok"]
        published.append((promotion["digest"], promotion["revision"]))
        if failure == "apply_exception":
            raise RuntimeError(url)
        return {"ok": True, "runtime_verified": True,
                "inventory_generation_promotion": None if failure == "apply_receipt" else promotion}

    monkeypatch.setattr(refresh_job, "apply_subscription_import_result", apply)
    if failure == "success_event":
        write_event = refresh_job.write_operational_event

        def stop_after_verification(**kwargs):
            if kwargs["event_type"] == "subscription_source_delete_applied":
                raise RuntimeError(url)
            return write_event(**kwargs)

        monkeypatch.setattr(refresh_job, "write_operational_event", stop_after_verification)

    job = _start_delete(ref)
    result = refresh_job.run_subscription_source_delete_job(job)

    with subscription_service.db_session() as connection:
        marker = subscription_service._read_subscription_native_generation(connection)
    assert marker["status"] == "verified" and "delete_owner" not in marker
    assert published == [(marker["verified_digest"], marker["verified_revision"])]
    assert result["job_status"] == "failed" and result["runtime_verified"] is False
    assert result["source"] == {"source_ref": ref, "deleted": True}
    assert result["reconcile_pending"] is False
    assert result["stage"] == ("inventory_generation_promotion" if failure == "apply_receipt" else "verify")
    assert "published" in result["message"] and "pending" not in result["message"]
    assert url not in repr(result) and marker["verified_digest"] not in repr(result)
    jobs.mark_job_failed(job["job_id"], error_code=result["error_code"], error_message=result["message"], result=result)
    retry = refresh_job.run_subscription_source_delete_job(_start_delete(ref, resume=job["job_id"]))
    assert retry["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"
    assert len(published) == 1


@pytest.mark.parametrize(("resume", "readback"), [
    (False, "verified"), (True, "verified"), (False, "invalid_logical"), (True, "wrong_target"),
    (False, "unmapped"), (True, "exception"), (False, "new_generation"),
])
def test_source_delete_reselects_auto_and_verifies_logical_and_effective_target(
    monkeypatch, tmp_path: Path, resume: bool, readback: str,
) -> None:
    _setup(monkeypatch, tmp_path)
    removed_url, remaining_url = "https://one.example/sub", "https://two.example/sub"
    _import(monkeypatch, {removed_url: ("current",), remaining_url: ("alternative",)})
    with subscription_service.db_session() as connection:
        connection.execute("UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='current' WHERE id=1")

    selector_reads = {"count": 0}
    def read_selector(**_kwargs):
        selector_reads["count"] += 1
        if selector_reads["count"] == 1:  # preflight before intent mutation
            return {"auto_selectable_candidate_ids": ["current", "alternative"]}
        if readback == "exception":
            raise RuntimeError(removed_url)
        if readback == "new_generation":
            with subscription_service.db_session() as connection:
                subscription_service._write_subscription_inventory_candidate(connection)
        effective = {"wrong_target": "current", "unmapped": "alternative"}.get(readback, "alternative-runtime")
        return {
            "active_auto_server_id": "alternative",
            "active_auto_server_valid": readback != "invalid_logical",
            "auto_selectable_candidate_ids": ["alternative"],
            "auto_selectable_candidate_target_names": [] if readback == "unmapped" else ["alternative-runtime"],
            "runtime_vpn_auto_targets": ["alternative-runtime"],
            "selector_runtime": {"vpn_auto_now": effective},
        }
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", read_selector)
    monkeypatch.setattr("fwrouter_api.services.jobs.update_job_running_result", lambda *_args, **_kwargs: None)

    selection_reads = {"count": 0}
    def pipeline_state():
        selection_reads["count"] += 1
        if selection_reads["count"] == 1:
            return {"server_mode": "auto", "auto_selectable_candidates_count": 1, "active_auto_server_id": None, "active_auto_server_valid": False}
        return {"server_mode": "auto", "auto_selectable_candidates_count": 1, "auto_selectable_candidate_ids": ["alternative"], "auto_selectable_candidate_target_names": ["alternative-runtime"], "selector_runtime": {"vpn_auto_now": "alternative-runtime"}, "active_auto_server_id": "alternative", "active_auto_server_valid": True}
    monkeypatch.setattr(pipeline_module, "get_routing_global_state", lambda: {"server_mode": "auto"})
    monkeypatch.setattr(pipeline_module, "get_vpn_auto_state", pipeline_state)
    selector_calls = []
    def select_alternative(**kwargs):
        selector_calls.append(kwargs)
        with subscription_service.db_session() as connection:
            connection.execute("UPDATE routing_global_state SET active_auto_server_id='alternative' WHERE id=1")
        return {"ok": True, "selected_server_id": "alternative"}
    monkeypatch.setattr(pipeline_module, "select_vpn_auto_server", select_alternative)

    def publish(refresh):
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        with xray_writer_guard():
            admission = subscription_service._claim_subscription_inventory_admission()
            admission = subscription_service._bind_refresh_owner(admission, {"ok": True, "refresh": refresh})
            selected = pipeline_module._maybe_select_vpn_auto_after_refresh()["ok"]
            assert subscription_service._subscription_inventory_generation_gate(admission)["ok"]
            promotion = subscription_service._commit_inventory_promotion(admission, None)
            assert subscription_service._commit_inventory_promotion(admission, None)["already_promoted"]
        return {"ok": selected, "stage": "verified", "runtime_verified": selected,
                "inventory_generation_promotion": promotion}

    monkeypatch.setattr("fwrouter_api.services.subscription_refresh_job.apply_subscription_import_result", publish)

    from fwrouter_api.services.subscription_refresh_job import run_subscription_source_delete_job
    ref = _source_id(removed_url)
    job = _start_delete(ref)
    if resume:
        assert delete_subscription_source_intent(ref, job_id=job["job_id"])["ok"]
        jobs.mark_job_failed(job["job_id"], error_code="JOB_STALE_TIMEOUT", error_message="interrupted")
        job = _start_delete(ref, resume=job["job_id"])
    result = run_subscription_source_delete_job(job)

    assert selector_calls and selector_calls[0]["apply"] is True
    with subscription_service.db_session() as connection:
        marker = subscription_service._read_subscription_native_generation(connection)
    assert marker["status"] == "verified" and "delete_owner" not in marker
    assert result["source"] == {"source_ref": ref, "deleted": True}
    assert result["reconcile_pending"] is False
    if readback != "verified":
        assert result["job_status"] == "failed" and result["runtime_verified"] is False
        assert "pending" not in result["message"]
        if readback == "new_generation":
            assert result["error_code"] == "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED"
            assert result["stage"] == "inventory_generation_promotion"
        else:
            assert result["error_code"] == "SUBSCRIPTION_DELETE_AUTO_SELECTION_UNVERIFIED"
            assert result["stage"] == "verify_selection" and "published" in result["message"]
        assert removed_url not in repr(result) and marker["verified_digest"] not in repr(result)
        jobs.mark_job_failed(job["job_id"], error_code=result["error_code"], error_message=result["message"], result=result)
        retry = run_subscription_source_delete_job(_start_delete(ref, resume=job["job_id"]))
        assert retry["error_code"] == "SUBSCRIPTION_DELETE_RESUME_STALE"
        with subscription_service.db_session() as connection:
            assert subscription_service._read_subscription_native_generation(connection) == marker
        assert len(selector_calls) == 1
        return
    assert result["job_status"] == "success"
    assert result["runtime_verified"] is True
    assert result["selection"] == {"logical_server_id": "alternative", "effective_server_target": "alternative-runtime", "verified": True}


def test_refresh_preparation_runs_outside_shared_writer_guard(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    entered_prepare = Event()
    release_prepare = Event()
    attempted_writer = Event()
    acquired_writer = Event()

    def prepare():
        entered_prepare.set()
        assert release_prepare.wait(2)
        return {"ok": False, "stage": "download_parse"}

    monkeypatch.setattr("fwrouter_api.services.subscription_pipeline.prepare_subscription_refresh", prepare)
    refresh_thread = Thread(target=pipeline_module.apply_subscription_refresh)
    refresh_thread.start()
    assert entered_prepare.wait(1)

    def competing_writer():
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        attempted_writer.set()
        with xray_writer_guard():
            acquired_writer.set()

    writer_thread = Thread(target=competing_writer)
    writer_thread.start()
    assert attempted_writer.wait(1)
    assert acquired_writer.wait(1)
    release_prepare.set()
    refresh_thread.join(2)
    writer_thread.join(2)
    assert acquired_writer.is_set()


@pytest.mark.parametrize("ids", [[], [""], ["not-a-job"], ["00000000-0000-4000-8000-000000000001"] * 2])
def test_delete_rejects_bad_resume_before_job_creation(monkeypatch, ids) -> None:
    from fwrouter_api.routes.subscription import delete_subscription_source_endpoint

    monkeypatch.setattr("fwrouter_api.routes.subscription.get_default_job_manager", lambda: pytest.fail("unexpected job"))
    response = delete_subscription_source_endpoint(_source_id("https://one.example/sub"), resume_job_id=ids)
    assert response.ok is False and response.error["code"] == "SUBSCRIPTION_DELETE_RESUME_INVALID"


def test_delete_endpoint_rejects_malformed_source_ref_before_job_creation(monkeypatch) -> None:
    from fwrouter_api.routes.subscription import delete_subscription_source_endpoint

    monkeypatch.setattr("fwrouter_api.routes.subscription.get_default_job_manager", lambda: (_ for _ in ()).throw(AssertionError("job manager should not be touched")))
    response = delete_subscription_source_endpoint("https://example.test/sub?token=private")
    assert response.ok is False
    assert response.error["code"] == "SUBSCRIPTION_SOURCE_REF_INVALID"
    assert "token=private" not in repr(response.model_dump())


def test_subscription_public_and_job_projections_redact_provider_urls_and_tokens() -> None:
    from fwrouter_api.routes.subscription import _redact_batch_response, _redact_subscription_state
    from fwrouter_api.services.subscription_refresh_job import _redact_subscription_refresh_result

    secret_url = "https://user:password@provider.example/list?token=private-token"
    batch_public = _redact_batch_response({
        "state": {"error_message": f"download failed: {secret_url}"},
        "batch": {"items": [{
            "url": secret_url,
            "error": {"message": f"request failed for {secret_url}"},
            "refresh": {"error_message": f"timeout at {secret_url}", "metadata": {"final_url": secret_url}},
        }]},
    })
    state_public = _redact_subscription_state({
        "url": secret_url,
        "error_message": f"download failed: {secret_url}",
        "metadata": {"subscriptions": {"items": [{"url": secret_url, "metadata": {"final_url": secret_url}}]}},
    })
    job_public = _redact_subscription_refresh_result({
        "refresh": {
            "error": {"message": f"request failed for {secret_url}"},
            "refresh": {"error_message": f"timeout at {secret_url}", "metadata": {"final_url": secret_url}},
        },
    })
    for public in (batch_public, state_public, job_public):
        rendered = repr(public)
        assert secret_url not in rendered
        assert "private-token" not in rendered
        assert "password" not in rendered
        assert "[subscription URL redacted]" in rendered
    assert batch_public["batch"]["items"][0]["refresh"]["metadata"]["final_url"] == "[REDACTED]"
    assert state_public["metadata"]["subscriptions"]["items"][0]["metadata"]["final_url"] == "[REDACTED]"

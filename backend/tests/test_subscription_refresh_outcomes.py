from __future__ import annotations

from importlib import import_module
from pathlib import Path

import pytest

# Initialize the Mihomo facade before importing the reconciler that imports it.
import_module("fwrouter_api.services.mihomo_config")
from fwrouter_api.services import mihomo_reconcile, subscription_pipeline, subscription_refresh_job
from fwrouter_api.services.events import CORE_EVENT_CODE_CATALOG
from fwrouter_api.services.ui_state_logs import UI_OPERATIONAL_EVENT_MESSAGES
from fwrouter_api.services.ui_text import _ui_text_title


def _runtime_policy_readback(failed_check: str | None = None) -> dict[str, bool]:
    return {
        check: check != failed_check
        for check in ("ok", "native_top_level_rules_match", "selector_membership_matches", "guarded_rules_match")
    }


@pytest.mark.parametrize("failed_check", [None, "ok", "native_top_level_rules_match",
                                          "selector_membership_matches", "guarded_rules_match"])
def test_mihomo_generation_checkpoint_restores_exact_previous_file_and_runtime(
    monkeypatch, tmp_path: Path, failed_check: str | None,
) -> None:
    base = tmp_path / "active.yaml"
    candidate = tmp_path / "candidate.yaml"
    last_good = tmp_path / "last-good"
    base.write_text("proxy-groups: [last-good]\n", encoding="utf-8")
    candidate.write_text("proxy-groups: [candidate]\n", encoding="utf-8")
    monkeypatch.setattr(mihomo_reconcile.config, "_resolved_last_good_mihomo_dir", lambda: last_good)
    restarts: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_runtime.restart_mihomo_container",
        lambda action, **_kwargs: restarts.append(action) or {"ok": True, "action": action},
    )

    checkpoint = mihomo_reconcile._capture_mihomo_reconcile_checkpoint(str(base), str(candidate))
    checkpoint.update({
        "expected_selection_revision": 0,
        "operation_id": "test-operation",
        "runtime_incarnation_after": "container-a|started-a",
    })
    base.write_bytes(candidate.read_bytes())
    identities = iter(["container-a|started-a", "container-b|started-b", "container-b|started-b"])
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: next(identities))
    monkeypatch.setattr(mihomo_reconcile, "_native_udp_policy_proof", lambda: _runtime_policy_readback(failed_check))
    result = mihomo_reconcile.restore_mihomo_reconcile_checkpoint(
        checkpoint, expected_revision=0, operation_id="test-operation",
    )

    assert result["ok"] is (failed_check is None)
    assert result["runtime_verified"] is (failed_check is None)
    assert base.read_text(encoding="utf-8") == "proxy-groups: [last-good]\n"
    assert restarts == ["force_recreate"]


@pytest.mark.parametrize("probe_result", ["verified", "unverified", "incarnation_changed"])
def test_mihomo_current_preimage_recovery_leaves_runtime_and_revision_unchanged(
    monkeypatch, tmp_path: Path, probe_result: str,
) -> None:
    base, candidate = tmp_path / "active.yaml", tmp_path / "candidate.yaml"
    base.write_text("proxy-groups: [last-good]\n", encoding="utf-8")
    candidate.write_text("proxy-groups: [candidate]\n", encoding="utf-8")
    monkeypatch.setattr(mihomo_reconcile.config, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "backup")
    checkpoint = mihomo_reconcile._capture_mihomo_reconcile_checkpoint(str(base), str(candidate))
    checkpoint.update({
        "expected_selection_revision": 0, "operation_id": "test-operation",
        "runtime_incarnation_before": "same-runtime", "runtime_incarnation_after": "same-runtime",
    })
    incarnation = "same-runtime"
    def native_proof():
        nonlocal incarnation
        if probe_result == "incarnation_changed":
            incarnation = "replacement-runtime"
        return _runtime_policy_readback("ok" if probe_result == "unverified" else None)

    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: incarnation)
    monkeypatch.setattr(mihomo_reconcile, "_native_udp_policy_proof", native_proof)
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_reconcile_fingerprint.mihomo_udp_policy_receipt_matches",
        lambda: True,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_runtime.restart_mihomo_container",
        lambda **_kwargs: pytest.fail("current preimage must not be recreated"),
    )
    before = base.stat().st_ino

    for _ in range(2):
        incarnation = "same-runtime"
        result = mihomo_reconcile.restore_mihomo_reconcile_checkpoint(
            checkpoint, expected_revision=0, operation_id="test-operation",
        )
        assert result["ok"] is (probe_result == "verified")
        assert result["runtime_modified"] is False
        assert result["selection_revision"] == 0
        assert base.stat().st_ino == before


def test_mihomo_generation_restore_refuses_external_active_config_change(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path / "active.yaml"
    candidate = tmp_path / "candidate.yaml"
    monkeypatch.setattr(mihomo_reconcile.config, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    base.write_text("old", encoding="utf-8")
    candidate.write_text("candidate", encoding="utf-8")
    checkpoint = mihomo_reconcile._capture_mihomo_reconcile_checkpoint(str(base), str(candidate))
    base.write_text("external-change", encoding="utf-8")

    checkpoint.update({"expected_selection_revision": 0, "operation_id": "test-operation", "runtime_incarnation_after": "container-a|started-a"})
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: "container-a|started-a")
    result = mihomo_reconcile.restore_mihomo_reconcile_checkpoint(
        checkpoint, expected_revision=0, operation_id="test-operation",
    )

    assert result["ok"] is False
    assert base.read_text(encoding="utf-8") == "external-change"


def test_mihomo_recovery_rejects_corrupt_preimage_before_mutation(monkeypatch, tmp_path: Path) -> None:
    base, candidate = tmp_path / "active.yaml", tmp_path / "candidate.yaml"
    base.write_text("proxy-groups: [last-good]\n", encoding="utf-8")
    candidate.write_text("proxy-groups: [candidate]\n", encoding="utf-8")
    monkeypatch.setattr(mihomo_reconcile.config, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "backup")
    checkpoint = mihomo_reconcile._capture_mihomo_reconcile_checkpoint(str(base), str(candidate))
    checkpoint.update({
        "expected_selection_revision": 0, "operation_id": "test-operation",
        "runtime_incarnation_after": "owned-runtime",
    })
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: "owned-runtime")
    monkeypatch.setattr(
        mihomo_reconcile, "advance_selection_revision",
        lambda *_args, **_kwargs: pytest.fail("corrupt backup may not advance revision"),
    )
    Path(checkpoint["backup_path"]).write_text("corrupt", encoding="utf-8")
    base.write_bytes(candidate.read_bytes())

    result = mihomo_reconcile.restore_mihomo_reconcile_checkpoint(
        checkpoint, expected_revision=0, operation_id="test-operation",
    )

    assert result["ok"] is False
    assert result["reason"] == "restore_hash_mismatch", result
    assert base.read_bytes() == candidate.read_bytes()


def test_invalid_source_job_does_not_claim_saved_intent_or_last_good(monkeypatch) -> None:
    result = subscription_refresh_job._subscription_refresh_failure(
        job_id="invalid-ref",
        stage="validate",
        result={"error": {"code": "SUBSCRIPTION_SOURCE_REF_INVALID", "message": "Invalid source reference."}},
    )
    assert result["outcome"] == "failed"
    assert result["intent_saved"] is False
    assert result["last_good_retained"] is False


def test_prepare_subscription_refresh_recovers_checkpoint_before_provider_fetch(monkeypatch) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.adapters.xray_common import xray_writer_guard, xray_writer_guard_is_held

    order: list[str] = []
    def recover_checkpoint():
        with xray_writer_guard():
            order.append("checkpoint_recovery")
            assert xray_writer_guard_is_held()
        assert not xray_writer_guard_is_held()
        return {"ok": True, "status": "skipped"}

    def fetch_provider_inventory():
        assert not xray_writer_guard_is_held()
        order.append("provider_fetch")
        return {"ok": True, "stage": "inventory_synced"}

    monkeypatch.setattr(
        xray_subscription_service,
        "recover_xray_generation_checkpoint_before_inventory_refresh",
        recover_checkpoint,
    )
    monkeypatch.setattr(
        subscription_pipeline, "refresh_all_subscription_inventory",
        fetch_provider_inventory,
    )
    monkeypatch.setattr(subscription_pipeline, "current_mihomo_input_fingerprint", lambda: {"hash": "synthetic"})
    monkeypatch.setattr(subscription_pipeline, "mihomo_input_unchanged", lambda _fingerprint: True)

    result = subscription_pipeline.prepare_subscription_refresh()

    assert result["ok"] is True
    assert result["stage"] == "already_current"
    assert order == ["checkpoint_recovery", "provider_fetch"]


@pytest.mark.parametrize("checkpoint_present", [False, True])
@pytest.mark.parametrize("module", [
    {"desired_state": "disabled", "lifecycle_mode": "managed"},
    {"desired_state": "enabled", "lifecycle_mode": "external"},
    None,
])
def test_refresh_preflight_respects_optional_xray_lifecycle_without_native_calls(
    monkeypatch, tmp_path: Path, checkpoint_present: bool, module: dict[str, str] | None,
) -> None:
    from fwrouter_api.services import xray_subscription_service

    checkpoint = tmp_path / "generation-checkpoint.json"
    if checkpoint_present:
        checkpoint.write_text("{}", encoding="utf-8")

    class Adapter:
        config_path = tmp_path / "xray.json"

        def __getattr__(self, name):
            if name.startswith("stage_") or name in {"reload", "restart", "readback"}:
                raise AssertionError(f"optional Xray preflight attempted native operation: {name}")
            raise AttributeError(name)

    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: Adapter())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint)
    monkeypatch.setattr(xray_subscription_service, "_module_state", lambda _name: module)

    result = xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh()

    if checkpoint_present:
        assert result["ok"] is False
        assert result["status"] == "blocked"
        assert result["stage"] == "lifecycle"
        assert result["error_code"] == "XRAY_GENERATION_RECOVERY_REQUIRES_MANAGED_RUNTIME"
        assert checkpoint.is_file()
    else:
        assert result == {"ok": True, "status": "skipped", "reason": "xray_runtime_not_managed"}


@pytest.mark.parametrize("checkpoint_present", [False, True])
def test_optional_xray_checkpoint_state_controls_provider_fetch(
    monkeypatch, tmp_path: Path, checkpoint_present: bool,
) -> None:
    from fwrouter_api.services import xray_subscription_service

    checkpoint = tmp_path / "generation-checkpoint.json"
    if checkpoint_present:
        checkpoint.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint)
    monkeypatch.setattr(
        xray_subscription_service, "_module_state",
        lambda _name: {"desired_state": "disabled", "lifecycle_mode": "managed"},
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        subscription_pipeline, "refresh_all_subscription_inventory",
        lambda: provider_calls.append("all") or {"ok": True, "stage": "inventory_synced"},
    )
    monkeypatch.setattr(subscription_pipeline, "current_mihomo_input_fingerprint", lambda: {"hash": "synthetic"})
    monkeypatch.setattr(subscription_pipeline, "mihomo_input_unchanged", lambda _fingerprint: True)

    result = subscription_pipeline.prepare_subscription_refresh()

    if checkpoint_present:
        assert result["ok"] is False
        assert result["stage"] == "generation_recovery"
        assert provider_calls == []
    else:
        assert result["ok"] is True
        assert result["stage"] == "already_current"
        assert provider_calls == ["all"]


def test_prepare_subscription_refresh_does_not_fetch_when_checkpoint_recovery_is_unproven(monkeypatch) -> None:
    from fwrouter_api.services import xray_subscription_service

    fetch_calls: list[bool] = []
    monkeypatch.setattr(
        xray_subscription_service,
        "recover_xray_generation_checkpoint_before_inventory_refresh",
        lambda: {
            "ok": False, "stage": "generation_recovery",
            "error_code": "XRAY_GENERATION_RECOVERY_FAILED", "last_good_retained": True,
            "details": {"recovered": "stale_checkpoint_declined", "reason": "inventory_generation_not_bound"},
        },
    )
    monkeypatch.setattr(
        subscription_pipeline, "refresh_all_subscription_inventory",
        lambda: fetch_calls.append(True) or {"ok": True},
    )

    result = subscription_pipeline.prepare_subscription_refresh()

    assert result["ok"] is False
    assert result["stage"] == "generation_recovery"
    assert result["error_code"] == "XRAY_GENERATION_RECOVERY_FAILED"
    assert result["generation_recovery"] == {
        "error_code": "XRAY_GENERATION_RECOVERY_FAILED",
        "stage": "generation_recovery",
        "last_good_retained": True,
        "reason": "inventory_generation_not_bound",
        "recovered": "stale_checkpoint_declined",
    }
    assert result["last_good_retained"] is True
    assert fetch_calls == []


def test_prepare_subscription_refresh_converts_checkpoint_race_to_typed_block(monkeypatch) -> None:
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh",
        lambda: {"ok": True, "status": "skipped"},
    )
    blocked = {"ok": False, "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"}

    def fetch_and_hit_writer_gate():
        raise SubscriptionInventoryGenerationBlocked(blocked)

    monkeypatch.setattr(subscription_pipeline, "refresh_all_subscription_inventory", fetch_and_hit_writer_gate)

    result = subscription_pipeline.prepare_subscription_refresh()

    assert result["ok"] is False
    assert result["stage"] == "generation_recovery"
    assert result["error_code"] == blocked["error_code"]
    assert result["last_good_retained"] is True


def test_terminal_partial_event_is_warning_with_typed_source_errors(monkeypatch) -> None:
    events = []
    monkeypatch.setattr(subscription_pipeline, "write_operational_log", lambda **kwargs: events.append(kwargs))
    subscription_pipeline._write_subscription_terminal_event({
        "ok": True,
        "outcome": "partial",
        "runtime_verified": True,
        "intent_saved": True,
        "last_good_retained": True,
        "source_outcomes": [{
            "source_ref": "src:" + "a" * 64,
            "outcome": "failed",
            "error_code": "SUBSCRIPTION_DOWNLOAD_FAILED",
            "error_message": "Subscription download failed (connection_reset).",
            "retained": True,
        }],
    })
    assert len(events) == 1
    assert events[0]["event_type"] == "subscription_refresh_partial"
    assert events[0]["level"] == "warning"
    assert events[0]["details"]["runtime_verified"] is True
    source = events[0]["details"]["source_outcomes"][0]
    assert source["error_code"] == "SUBSCRIPTION_DOWNLOAD_FAILED"
    assert source["error_message"] == "Subscription download failed (connection_reset)."
    assert source["retained"] is True


def test_subscription_terminal_events_are_registered_and_localized() -> None:
    for event_type in (
        "subscription_refresh_partial",
        "subscription_refresh_failed",
        "subscription_refresh_unconfirmed",
        "server_selection_noop",
    ):
        assert CORE_EVENT_CODE_CATALOG[event_type] == "operational"
        assert UI_OPERATIONAL_EVENT_MESSAGES[event_type]["ru"]
        assert UI_OPERATIONAL_EVENT_MESSAGES[event_type]["en"]
        assert _ui_text_title("log.event", event_type, locale="ru")
        assert _ui_text_title("log.event", event_type, locale="en")


def test_mihomo_reconcile_rolls_back_when_postapply_selection_readback_fails(monkeypatch, tmp_path: Path) -> None:
    config = mihomo_reconcile.config
    base = tmp_path / "active.yaml"
    candidate = tmp_path / "candidate.yaml"
    last_good = tmp_path / "last-good"
    base.write_text(
        "proxies:\n"
        "  - name: alpha\n    type: socks5\n    server: 192.0.2.10\n    port: 1080\n"
        "  - name: beta\n    type: socks5\n    server: 192.0.2.20\n    port: 1080\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "_resolved_base_config_path", lambda: str(base))
    monkeypatch.setattr(config, "_resolved_candidate_config_path", lambda: str(candidate))
    monkeypatch.setattr(config, "_resolved_last_good_mihomo_dir", lambda: last_good)
    monkeypatch.setattr(config, "managed_runtime_operation_blocked", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mihomo_reconcile, "current_mihomo_input_fingerprint", lambda *_args: {"hash": "new"})
    identities = iter(["container-a|started-a", "container-a|started-a", "container-b|started-b", "container-b|started-b", "container-c|started-c", "container-c|started-c"])
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: next(identities))
    monkeypatch.setattr(mihomo_reconcile, "mihomo_input_unchanged", lambda _fingerprint: False)
    def write_candidate(*_args, **_kwargs):
        candidate.write_text(
            "proxies:\n"
            "  - name: alpha\n    type: socks5\n    server: 192.0.2.11\n    port: 1080\n"
            "  - name: beta\n    type: socks5\n    server: 192.0.2.21\n    port: 1080\n",
            encoding="utf-8",
        )
        return {"candidate_path": str(candidate), "rules_count": 0}
    monkeypatch.setattr(config, "write_mihomo_candidate_config", write_candidate)
    monkeypatch.setattr(config, "validate_mihomo_candidate_config", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(config, "_write_mihomo_reconcile_logs", lambda **_kwargs: None)
    monkeypatch.setattr(mihomo_reconcile, "promote_mihomo_candidate_config", lambda **_kwargs: (base.write_bytes(candidate.read_bytes()) and {"ok": True, "promoted": True}))
    monkeypatch.setattr(config, "restart_mihomo_container", lambda **_kwargs: {"ok": True, "action": "force_recreate"})
    restarts: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_runtime.restart_mihomo_container",
        lambda action, **_kwargs: restarts.append(action) or {"ok": True, "action": action},
    )

    def native_rollback_readback():
        assert restarts == ["force_recreate"]
        assert "192.0.2.10" in base.read_text(encoding="utf-8")
        return _runtime_policy_readback()
    monkeypatch.setattr(mihomo_reconcile, "_native_udp_policy_proof", native_rollback_readback)

    result = mihomo_reconcile.reconcile_mihomo_runtime(
        verification_callback=lambda: {"ok": False, "error_code": "READBACK_MISMATCH"},
    )

    assert result["ok"] is False
    assert result["last_good_retained"] is True
    assert result["verification_callback_result"]["error_code"] == "READBACK_MISMATCH"
    assert "reentry_generation_fence" not in result
    restored = base.read_text(encoding="utf-8")
    assert "192.0.2.10" in restored
    assert "192.0.2.20" in restored
    assert restarts == ["force_recreate"]


def test_mihomo_reconcile_callback_cannot_publish_after_newer_generation_wins(monkeypatch, tmp_path: Path) -> None:
    """A successful selection callback is not final until guarded generation C."""
    config = mihomo_reconcile.config
    base = tmp_path / "active.yaml"
    candidate = tmp_path / "candidate.yaml"
    base.write_text("old", encoding="utf-8")
    monkeypatch.setattr(config, "_resolved_base_config_path", lambda: str(base))
    monkeypatch.setattr(config, "_resolved_candidate_config_path", lambda: str(candidate))
    monkeypatch.setattr(config, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    monkeypatch.setattr(config, "managed_runtime_operation_blocked", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mihomo_reconcile, "current_mihomo_input_fingerprint", lambda *_args: {"hash": "inputs-a"})
    monkeypatch.setattr(mihomo_reconcile, "mihomo_input_unchanged", lambda _fingerprint: False)
    revisions = [0]
    monkeypatch.setattr(mihomo_reconcile, "read_selection_revision", lambda _connection: revisions[0])
    monkeypatch.setattr(mihomo_reconcile, "advance_selection_revision", lambda _connection, expected_revision=None: (revisions.__setitem__(0, revisions[0] + 1) or revisions[0]) if revisions[0] == expected_revision else None)
    identities = iter(["runtime-a", "runtime-a", "runtime-b", "runtime-c"])
    latest_identity = ["runtime-a"]
    def get_identity():
        try:
            latest_identity[0] = next(identities)
        except StopIteration:
            pass
        return latest_identity[0]
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", get_identity)
    def write_candidate(*_args, **_kwargs):
        candidate.write_text("new", encoding="utf-8")
        return {"candidate_path": str(candidate), "rules_count": 0}
    monkeypatch.setattr(config, "write_mihomo_candidate_config", write_candidate)
    monkeypatch.setattr(config, "validate_mihomo_candidate_config", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(config, "_write_mihomo_reconcile_logs", lambda **_kwargs: None)
    monkeypatch.setattr(mihomo_reconcile, "promote_mihomo_candidate_config", lambda **_kwargs: (base.write_bytes(candidate.read_bytes()) and {"ok": True, "promoted": True}))
    monkeypatch.setattr(config, "restart_mihomo_container", lambda **_kwargs: {"ok": True, "action": "force_recreate"})
    fingerprints: list[dict[str, object]] = []
    monkeypatch.setattr(mihomo_reconcile, "write_mihomo_reconcile_fingerprint_state", lambda **kwargs: fingerprints.append(kwargs))

    def verify(*, operation_id: str, expected_selection_revision: int):
        # Callback commits its expected transition, then a competing runtime
        # generation wins before the outer reconcile can perform phase C.
        revisions[0] = expected_selection_revision + 1
        return {"ok": True, "operation_id": operation_id, "selection_revision": expected_selection_revision}

    result = mihomo_reconcile.reconcile_mihomo_runtime(verification_callback=verify)
    assert result["ok"] is False
    assert result["error_code"] == "MIHOMO_GENERATION_STALE_BEFORE_PUBLICATION"
    assert fingerprints == []


def test_mihomo_same_config_restart_changes_generation_identity(monkeypatch) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    monkeypatch.setattr(mihomo_reconcile, "current_mihomo_input_fingerprint", lambda _routing: {"hash": "same-input"})
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: "container-id|new-started-at")
    monkeypatch.setattr(mihomo_reconcile, "_file_hash", lambda _path: "same-config-digest")
    monkeypatch.setattr(mihomo_reconcile, "read_selection_revision", lambda _connection: 8)
    with xray_writer_guard(timeout_seconds=1):
        assert not mihomo_reconcile._selection_publication_still_owned(
            operation_id="op-old", expected_revision=8,
            expected_incarnation="container-id|old-started-at",
            expected_input_hash="same-input", expected_active_hash="same-config-digest",
            routing={}, verification=None,
        )


def test_job_projects_partial_noop_and_all_failed_outcomes_without_overclaiming(monkeypatch) -> None:
    monkeypatch.setattr(subscription_refresh_job, "update_job_running_result", lambda *_args, **_kwargs: None)
    source = {"source_ref": "src:" + "b" * 64, "display_label": "https://provider.example/…", "outcome": "failed", "error_code": "FETCH", "error_message": "offline", "retained": False}

    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_refresh", lambda: {
        "ok": True, "stage": "verify", "outcome": "partial", "runtime_verified": True,
        "intent_saved": True, "last_good_retained": False, "source_outcomes": [source],
    })
    partial = subscription_refresh_job.run_subscription_refresh_job({"job_id": "partial", "input": {}})
    assert partial["job_status"] == "failed"
    assert partial["outcome"] == "partial"
    assert partial["runtime_verified"] is True
    assert partial["last_good_retained"] is False
    assert partial["source_outcomes"][0]["error_code"] == "FETCH"

    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_refresh", lambda: {
        "ok": True, "stage": "already_current", "outcome": "no_op", "runtime_verified": True,
        "intent_saved": True, "last_good_retained": False, "applied": False, "source_outcomes": [],
    })
    noop = subscription_refresh_job.run_subscription_refresh_job({"job_id": "noop", "input": {}})
    assert noop["job_status"] == "success"
    assert noop["outcome"] == "no_op"
    assert noop["runtime_verified"] is True
    assert noop["applied"] is False

    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_refresh", lambda: {
        "ok": False, "stage": "download_parse", "outcome": "failed", "runtime_verified": False,
        "intent_saved": True, "last_good_retained": False, "source_outcomes": [source],
        "error": {"code": "FETCH", "message": "offline"},
    })
    failed = subscription_refresh_job.run_subscription_refresh_job({"job_id": "failed", "input": {}})
    assert failed["job_status"] == "failed"
    assert failed["outcome"] == "failed"
    assert failed["intent_saved"] is True
    assert failed["last_good_retained"] is False


@pytest.mark.parametrize("module_state,skip_reason", [
    (None, "subscription_module_missing"),
    (("disabled", "managed"), "subscription_automation_disabled"),
    (("enabled", "external"), "subscription_module_not_managed"),
])
@pytest.mark.parametrize("scheduled_markers", [
    {"requested_by": "systemd_timer", "input": {}},
    {"requested_by": "api", "input": {"reason": "periodic_subscription_refresh"}},
])
def test_scheduled_refresh_skips_closed_when_subscription_automation_is_unavailable(
    monkeypatch, tmp_path: Path, module_state: tuple[str, str] | None,
    skip_reason: str, scheduled_markers: dict[str, object],
) -> None:
    from _test_support import configure_test_state_dir_and_clear_live_probe_cache
    from fwrouter_api.db.connection import db_session, initialize_database

    configure_test_state_dir_and_clear_live_probe_cache(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        if module_state is None:
            connection.execute("DELETE FROM modules WHERE module_name = 'subscription'")
        else:
            connection.execute(
                "UPDATE modules SET desired_state = ?, lifecycle_mode = ? WHERE module_name = 'subscription'",
                module_state,
            )

    monkeypatch.setattr(
        subscription_refresh_job, "update_job_running_result",
        lambda *_args, **_kwargs: pytest.fail("a skipped scheduled job must not enter download stage"),
    )
    monkeypatch.setattr(
        subscription_refresh_job, "apply_subscription_refresh",
        lambda **_kwargs: pytest.fail("a skipped scheduled job must not fetch or apply inventory"),
    )

    result = subscription_refresh_job.run_subscription_refresh_job({
        "job_id": "scheduled-skip", **scheduled_markers,
    })

    assert result["job_status"] == "success"
    assert result["outcome"] == "skipped"
    assert result["completion"] == "SKIPPED"
    assert result["stage"] == "preflight"
    assert result["skip_reason"] == skip_reason
    assert result["inventory_synced"] is False
    assert result["runtime_verified"] is False
    assert result["applied"] is False
    assert result["promoted"] is False


def test_enabled_scheduled_refresh_runs_normal_pipeline(monkeypatch, tmp_path: Path) -> None:
    from _test_support import configure_test_state_dir_and_clear_live_probe_cache
    from fwrouter_api.db.connection import initialize_database

    configure_test_state_dir_and_clear_live_probe_cache(monkeypatch, tmp_path)
    initialize_database()
    calls: list[str] = []
    monkeypatch.setattr(subscription_refresh_job, "update_job_running_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        subscription_refresh_job, "apply_subscription_refresh",
        lambda: calls.append("refresh") or {
            "ok": True, "outcome": "success", "inventory_synced": True,
            "runtime_verified": True, "intent_saved": True, "promoted": True,
            "applied": True,
        },
    )

    result = subscription_refresh_job.run_subscription_refresh_job({
        "job_id": "scheduled-enabled",
        "requested_by": "systemd_timer",
        "input": {"reason": "periodic_subscription_refresh"},
    })

    assert calls == ["refresh"]
    assert result["job_status"] == "success"
    assert result["inventory_synced"] is True
    assert result["runtime_verified"] is True


def test_manual_targeted_refresh_remains_available_when_automation_is_disabled(
    monkeypatch, tmp_path: Path,
) -> None:
    from _test_support import configure_test_state_dir_and_clear_live_probe_cache
    from fwrouter_api.db.connection import db_session, initialize_database

    configure_test_state_dir_and_clear_live_probe_cache(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'disabled' WHERE module_name = 'subscription'",
        )

    source_ref = "src:" + "c" * 64
    calls: list[str] = []
    monkeypatch.setattr(subscription_refresh_job, "update_job_running_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        subscription_refresh_job, "apply_subscription_refresh",
        lambda **kwargs: calls.append(kwargs["source_ref"]) or {
            "ok": True, "outcome": "success", "inventory_synced": True,
            "runtime_verified": True, "intent_saved": True, "applied": False,
            "refresh": {"state": {}, "validation": {}, "refresh": {}},
        },
    )

    result = subscription_refresh_job.run_subscription_refresh_job({
        "job_id": "manual-targeted",
        "requested_by": "api",
        "input": {"reason": "manual_refresh", "source_ref": source_ref},
    })

    assert calls == [source_ref]
    assert result["job_status"] == "success"
    assert result["inventory_synced"] is True


def test_generation_recovery_reason_survives_pipeline_and_job_persistence(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import initialize_database
    from fwrouter_api.jobs.manager import JobManager
    from fwrouter_api.services.jobs import create_job
    from fwrouter_api.services import xray_runtime_state

    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    initialize_database()
    reason = "committed_projection_mismatch"
    profile_failure = {
        "ok": False,
        "status": "pending",
        "stage": "generation_recovery",
        "error_code": "XRAY_GENERATION_RECOVERY_FAILED",
        "details": {
            "ok": False,
            "recovered": "current_projection_unproven",
            "reason": reason,
            "secret_fixture": "https://user:secret@example.invalid/sub",
        },
    }
    monkeypatch.setattr(xray_runtime_state, "_module_state", lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"})
    monkeypatch.setattr(subscription_pipeline, "_subscription_transition_preflight", lambda: {"ok": True})
    monkeypatch.setattr(subscription_pipeline, "_reconcile_xray_after_authoritative_inventory_refresh", lambda *_args, **_kwargs: ({"ok": True}, profile_failure))
    monkeypatch.setattr(subscription_pipeline, "_source_outcomes", lambda _refresh: [])
    monkeypatch.setattr(subscription_pipeline, "_subscription_intent_saved", lambda _refresh: True)
    monkeypatch.setattr(subscription_pipeline, "_write_subscription_terminal_event", lambda _result: None)
    monkeypatch.setattr(subscription_pipeline, "write_technical_log", lambda **_kwargs: None)
    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_refresh", lambda **_kwargs: subscription_pipeline._apply_prepared_subscription_refresh_under_xray_guard({
        "ok": True,
        "stage": "candidate_validated",
        "refresh": {"state": {"metadata": {}}},
        "timings_ms": {},
    }))

    manager = JobManager()
    manager.register_handler("subscription_refresh", subscription_refresh_job.run_subscription_refresh_job)
    job = create_job("subscription_refresh", requested_by="pytest", input_data={})
    persisted = manager.run_job(job["job_id"])

    assert persisted is not None
    assert persisted["status"] == "failed"
    assert persisted["result"]["generation_recovery_reason"] == reason
    serialized = str(persisted["result"])
    assert "secret_fixture" not in serialized
    assert "user:secret" not in serialized


def test_generation_recovery_reason_rejects_arbitrary_message() -> None:
    assert subscription_pipeline._safe_generation_recovery_reason({
        "details": {"reason": "committed_projection_mismatch"},
    }) == "committed_projection_mismatch"
    assert subscription_pipeline._safe_generation_recovery_reason({
        "details": {"reason": "XRAY_NATIVE_TEST_FAILED"},
    }) == "XRAY_NATIVE_TEST_FAILED"
    assert subscription_pipeline._safe_generation_recovery_reason({
        "details": {"reason": "RuntimeError"},
    }) == "RuntimeError"
    assert subscription_pipeline._safe_generation_recovery_reason({
        "details": {"reason": "token=secret https://example.invalid"},
    }) is None


def test_failed_readback_uses_confirmed_reconcile_restore_once(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import initialize_database
    from fwrouter_api.services import xray_runtime_state

    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    initialize_database()
    monkeypatch.setattr(xray_runtime_state, "_module_state", lambda _name: {"desired_state": "enabled", "lifecycle_mode": "external"})
    monkeypatch.setattr(subscription_pipeline, "_subscription_transition_preflight", lambda: {"ok": True})
    monkeypatch.setattr(subscription_pipeline, "_maybe_select_vpn_auto_after_refresh", lambda **_kwargs: {"ok": False, "error_code": "READBACK_MISMATCH", "operation_id": "test-operation", "selection_revision": 0})
    snapshots = iter([{"state": "before"}, {"state": "after"}])
    monkeypatch.setattr("fwrouter_api.services.xray_subscription_service._capture_generation_auto_selection", lambda: next(snapshots))
    restored: list[bool] = []
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service._restore_generation_auto_selection",
        lambda **_kwargs: restored.append(True) or True,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service._verify_generation_selection_readback",
        lambda _selection: {"ok": False, "error_code": "SELECTION_RESTORE_READBACK_UNCONFIRMED"},
    )

    def reconcile(*, verification_callback=None, **_kwargs):
        verification = verification_callback(operation_id="test-operation", expected_selection_revision=0) if verification_callback else {"ok": True}
        return {
            "ok": False,
            "stage": "verification",
            "verification_callback_result": verification,
            "generation_recovery": {"ok": True, "recovered": True},
            "last_good_retained": True,
            "promoted": {"ok": True, "promoted": True},
            "container": {"ok": True, "action": "restart"},
        }
    monkeypatch.setattr(subscription_pipeline, "reconcile_mihomo_runtime", reconcile)
    monkeypatch.setattr(subscription_pipeline, "write_operational_log", lambda **_kwargs: None)
    monkeypatch.setattr(subscription_pipeline, "write_technical_log", lambda **_kwargs: None)

    result = subscription_pipeline.apply_prepared_subscription_refresh({
        "ok": True,
        "stage": "candidate_validated",
        "refresh": {"ok": True, "state": {"metadata": {"subscriptions": {"items": []}}}, "batch": {"items": [], "errors": 0}},
        "candidate": {},
    })

    assert result["outcome"] == "unconfirmed"
    assert result["last_good_retained"] is False
    assert result["runtime_verified"] is False
    assert restored == [True]


def _seed_auto_routing_and_patch_selection_fence(monkeypatch, revision):
    """Give ordinary-generation orchestration tests a real non-fixed DB state."""
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    revision_value = revision if callable(revision) else lambda: revision
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_auto_selection_state.read_selection_fence",
        lambda _connection: {"revision": revision_value(), "decision_id": None},
    )


def test_staged_profile_verification_runs_outside_writer_guard(monkeypatch, tmp_path: Path) -> None:
    import hashlib
    import json
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services import xray_subscription_service as profile_service

    active = tmp_path / "active.yaml"
    active.write_text("proxy-groups: []\n", encoding="utf-8")
    digest = hashlib.sha256(active.read_bytes()).hexdigest()
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({
        "generation_id": "op-1", "selection_revision": 4,
        "source_fingerprint": "pre-inventory-source", "mihomo_runtime_incarnation": "c1|t1",
        "derived_source_fingerprint": "post-inventory-source",
        "staged_generation": {"mihomo_final_sha256": digest},
    }), encoding="utf-8")
    callback_states: list[bool] = []
    def verify(**context):
        callback_states.append(xray_writer_guard_is_held())
        return {"ok": True, "operation_id": context["operation_id"], "selection_revision": 5}
    monkeypatch.setattr(profile_service, "_reconcile_xray_subscription_profile_nodes_guarded", lambda **kwargs: {
        "_pending_generation": {
            "verification_callback": verify, "checkpoint_path": str(checkpoint),
            "checkpoint_generation_id": "op-1", "checkpoint_selection_revision": 4,
            "checkpoint_runtime_incarnation": "c1|t1", "checkpoint_source_fingerprint": "post-inventory-source",
            "subscription_nodes": [], "affected_profile_tokens": [],
            "materialize": True, "promote_public_profile": True,
            "result_values": {},
        }
    })
    monkeypatch.setattr("fwrouter_api.services.mihomo_runtime.get_mihomo_runtime_incarnation", lambda: "c1|t1")
    _seed_auto_routing_and_patch_selection_fence(monkeypatch, 5)
    monkeypatch.setattr(profile_service, "_generation_source_fingerprint", lambda: "post-inventory-source")
    monkeypatch.setattr("fwrouter_api.services.mihomo_config._resolved_base_config_path", lambda: active)
    monkeypatch.setattr(profile_service, "_mark_generation_selection_verification_required", lambda _path: None)
    monkeypatch.setattr(profile_service, "_record_xray_generation_derived_rows", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(profile_service, "_finalize_xray_profile_publication", lambda _pending, result: {"ok": True, "pre_publication_verification": result})

    result = profile_service.reconcile_xray_subscription_profile_nodes(verification_callback=verify)
    assert callback_states == [False]
    assert result["ok"] is True


@pytest.mark.parametrize("error_code", ["PROVIDER_READBACK_FAILED", "VPN_AUTO_HEALTH_UNCONFIRMED"])
def test_staged_profile_failed_terminal_verification_keeps_own_core_revision_for_rollback(
    monkeypatch, tmp_path: Path, error_code: str,
) -> None:
    import hashlib
    import json
    from fwrouter_api.services import xray_subscription_service as profile_service

    active = tmp_path / "active.yaml"
    active.write_text("candidate", encoding="utf-8")
    digest = hashlib.sha256(active.read_bytes()).hexdigest()
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"generation_id": "op-2", "selection_revision": 7,
        "source_fingerprint": "source-2", "derived_source_fingerprint": "source-2",
        "mihomo_runtime_incarnation": "c2|t2",
        "staged_generation": {"mihomo_final_sha256": digest}}), encoding="utf-8")
    verify = lambda **_ctx: {"ok": False, "error_code": error_code,
                             "operation_id": "op-2", "selection_revision": 8}
    monkeypatch.setattr(profile_service, "_reconcile_xray_subscription_profile_nodes_guarded", lambda **_kwargs: {
        "_pending_generation": {"verification_callback": verify,
            "checkpoint_path": str(checkpoint), "checkpoint_generation_id": "op-2",
            "checkpoint_selection_revision": 7, "checkpoint_runtime_incarnation": "c2|t2",
            "checkpoint_source_fingerprint": "source-2", "subscription_nodes": [],
            "affected_profile_tokens": [], "materialize": True, "promote_public_profile": True,
            "result_values": {}}
    })
    monkeypatch.setattr("fwrouter_api.services.mihomo_runtime.get_mihomo_runtime_incarnation", lambda: "c2|t2")
    _seed_auto_routing_and_patch_selection_fence(monkeypatch, 8)
    monkeypatch.setattr(profile_service, "_generation_source_fingerprint", lambda: "source-2")
    monkeypatch.setattr("fwrouter_api.services.mihomo_config._resolved_base_config_path", lambda: active)
    restored: list[bool] = []
    monkeypatch.setattr(profile_service, "_restore_xray_generation_checkpoint", lambda *_args: restored.append(True) or {"ok": True})

    result = profile_service.reconcile_xray_subscription_profile_nodes(
        verification_callback=verify,
    )
    assert result["stage"] == "selection_verification", result
    if error_code == "VPN_AUTO_HEALTH_UNCONFIRMED":
        assert result["status"] == "pending"
        assert restored == []
        assert json.loads(checkpoint.read_text())["pre_publication_verification"]["error_code"] == error_code
    else:
        assert restored == [True]


def test_nonstaged_profile_selection_callback_runs_outside_writer_guard(monkeypatch, tmp_path: Path) -> None:
    import hashlib
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services import xray_subscription_service as profile_service

    active = tmp_path / "active.yaml"
    active.write_text("stable", encoding="utf-8")
    callback_states: list[bool] = []
    def verify(**context):
        callback_states.append(xray_writer_guard_is_held())
        return {"ok": True, "operation_id": context["operation_id"], "selection_revision": 5}
    monkeypatch.setattr(profile_service, "_reconcile_xray_subscription_profile_nodes_guarded", lambda **_kwargs: {
        "_pending_generation": {
            "staged_generation": False, "verification_callback": verify,
            "operation_id": "nonstaged-op", "selection_revision": 4,
            "runtime_incarnation": "container|started", "mihomo_config_sha256": hashlib.sha256(b"stable").hexdigest(),
            "source_fingerprint": "post-inventory-source", "subscription_nodes": [],
            "affected_profile_tokens": [], "materialize": False, "promote_public_profile": False,
            "result_values": {"desired_nodes": [], "created": [], "deleted": [], "recreated": [],
                              "reconcile_details": {}, "materialize_result": None},
        }
    })
    monkeypatch.setattr("fwrouter_api.services.mihomo_runtime.get_mihomo_runtime_incarnation", lambda: "container|started")
    _seed_auto_routing_and_patch_selection_fence(monkeypatch, 5)
    monkeypatch.setattr(profile_service, "_generation_source_fingerprint", lambda: "post-inventory-source")
    monkeypatch.setattr("fwrouter_api.services.mihomo_config._resolved_base_config_path", lambda: active)
    monkeypatch.setattr(profile_service, "_finalize_nonstaged_profile_publication", lambda _pending, verify: {"ok": True, "verification": verify})

    result = profile_service.reconcile_xray_subscription_profile_nodes(verification_callback=verify)
    assert callback_states == [False]
    assert result["ok"] is True


def test_nonstaged_profile_refuses_publication_after_competing_selection(monkeypatch, tmp_path: Path) -> None:
    import hashlib
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services import xray_subscription_service as profile_service

    active = tmp_path / "active.yaml"
    active.write_text("stable", encoding="utf-8")
    state = {"revision": 5}
    published: list[bool] = []
    callback_guard: list[bool] = []
    def verify(**context):
        callback_guard.append(xray_writer_guard_is_held())
        state["revision"] = 6  # OP2 commits while OP1's bounded probe is outside the guard.
        return {"ok": True, "operation_id": context["operation_id"], "selection_revision": 5}
    monkeypatch.setattr(profile_service, "_reconcile_xray_subscription_profile_nodes_guarded", lambda **_kwargs: {
        "_pending_generation": {
            "staged_generation": False, "verification_callback": verify,
            "operation_id": "nonstaged-op", "selection_revision": 4,
            "runtime_incarnation": "container|started", "mihomo_config_sha256": hashlib.sha256(b"stable").hexdigest(),
            "source_fingerprint": "source-op1", "subscription_nodes": [],
            "affected_profile_tokens": [], "materialize": True, "promote_public_profile": True,
            "result_values": {"desired_nodes": [], "created": [], "deleted": [], "recreated": [],
                              "reconcile_details": {}, "materialize_result": None},
        }
    })
    monkeypatch.setattr("fwrouter_api.services.mihomo_runtime.get_mihomo_runtime_incarnation", lambda: "container|started")
    _seed_auto_routing_and_patch_selection_fence(monkeypatch, lambda: state["revision"])
    monkeypatch.setattr(profile_service, "_generation_source_fingerprint", lambda: "source-op1")
    monkeypatch.setattr("fwrouter_api.services.mihomo_config._resolved_base_config_path", lambda: active)
    monkeypatch.setattr(profile_service, "_finalize_nonstaged_profile_publication", lambda *_args: published.append(True) or {"ok": True})

    result = profile_service.reconcile_xray_subscription_profile_nodes(verification_callback=verify)
    assert callback_guard == [False]
    assert result["status"] == "partial"
    assert result["error_code"] == "XRAY_GENERATION_STALE_BEFORE_PUBLICATION"
    assert published == []


def test_staged_profile_rejects_checkpoint_replaced_by_newer_operation(monkeypatch, tmp_path: Path) -> None:
    import hashlib
    import json
    from fwrouter_api.services import xray_subscription_service as profile_service

    active = tmp_path / "active.yaml"
    active.write_text("candidate", encoding="utf-8")
    digest = hashlib.sha256(active.read_bytes()).hexdigest()
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"generation_id": "op-1", "selection_revision": 4,
        "mihomo_runtime_incarnation": "c1|t1", "source_fingerprint": "source-old",
        "derived_source_fingerprint": "derived-1", "staged_generation": {"mihomo_final_sha256": digest}}), encoding="utf-8")
    def verify(**context):
        checkpoint.write_text(json.dumps({"generation_id": "op-2", "selection_revision": 6,
            "mihomo_runtime_incarnation": "c2|t2", "source_fingerprint": "source-new",
            "derived_source_fingerprint": "derived-2", "staged_generation": {"mihomo_final_sha256": digest}}), encoding="utf-8")
        return {"ok": True, "operation_id": context["operation_id"], "selection_revision": 5}
    monkeypatch.setattr(profile_service, "_reconcile_xray_subscription_profile_nodes_guarded", lambda **_kwargs: {
        "_pending_generation": {"verification_callback": verify, "checkpoint_path": str(checkpoint),
            "checkpoint_generation_id": "op-1", "checkpoint_selection_revision": 4,
            "checkpoint_runtime_incarnation": "c1|t1", "checkpoint_source_fingerprint": "derived-1",
            "subscription_nodes": [], "affected_profile_tokens": [], "materialize": True,
            "promote_public_profile": True, "result_values": {}}
    })
    monkeypatch.setattr("fwrouter_api.services.mihomo_runtime.get_mihomo_runtime_incarnation", lambda: "c1|t1")
    _seed_auto_routing_and_patch_selection_fence(monkeypatch, 5)
    monkeypatch.setattr(profile_service, "_generation_source_fingerprint", lambda: "derived-1")
    monkeypatch.setattr("fwrouter_api.services.mihomo_config._resolved_base_config_path", lambda: active)
    published: list[bool] = []
    monkeypatch.setattr(profile_service, "_finalize_xray_profile_publication", lambda *_args: published.append(True) or {"ok": True})
    monkeypatch.setattr(profile_service, "_restore_xray_generation_checkpoint", lambda *_args: published.append(True) or {"ok": True})

    result = profile_service.reconcile_xray_subscription_profile_nodes(verification_callback=verify)
    assert result["error_code"] == "XRAY_GENERATION_STALE_BEFORE_PUBLICATION"
    assert published == []


@pytest.mark.parametrize(("predicate", "selector_change", "state_change"), [
    ("selector_ok", {"ok": False}, {}),
    ("eligible", {}, {"auto_selectable_candidate_ids": [], "auto_selectable_candidate_target_names": []}),
    ("active_id_matches", {}, {"active_auto_server_id": "other"}),
    ("active_valid", {}, {"active_auto_server_valid": False}),
    ("readback_matches", {}, {"selector_runtime": {"vpn_auto_now": "different"}}),
])
def test_refresh_reports_each_selector_verification_predicate(predicate, selector_change, state_change):
    selector = {"ok": True, "selected_server_id": "node", "selection_revision": 11, **selector_change}
    state = {
        "auto_selectable_candidate_ids": ["node"],
        "auto_selectable_candidate_target_names": ["node"],
        "active_auto_server_id": "node",
        "active_auto_server_valid": True,
        "active_auto_target_valid": True,
        "active_auto_health_state": "healthy",
        "selector_runtime": {"vpn_auto_now": "node"},
        "selection_revision": 11,
        "runtime_incarnation": "container|started",
        **state_change,
    }
    diagnostic = subscription_pipeline._vpn_auto_refresh_diagnostic(selector, state, expected_revision=10)
    assert diagnostic["failed_predicates"] == [predicate]
    assert diagnostic["expected_revision"] == 10
    assert diagnostic["selection_revision"] == diagnostic["observed_revision"] == 11
    assert diagnostic["runtime_instance_fingerprint"] != state["runtime_incarnation"]
    assert diagnostic["expected_target_fingerprint"] != "node"


@pytest.mark.parametrize("health_state", ["unknown", "unhealthy"])
def test_refresh_health_alone_preserves_matching_selector(monkeypatch, health_state):
    monkeypatch.setattr(subscription_pipeline, "get_routing_global_state", lambda: {"server_mode": "auto"})
    monkeypatch.setattr(subscription_pipeline, "get_vpn_auto_state", lambda: {
        "auto_selectable_candidates_count": 2,
        "auto_selectable_candidate_ids": ["active", "alternate"],
        "auto_selectable_candidate_target_names": ["runtime-active", "runtime-alternate"],
        "active_auto_server_id": "active",
        "active_auto_target_valid": True,
        "active_auto_server_valid": False,
        "active_auto_health_state": health_state,
        "selector_runtime": {"vpn_auto_now": "runtime-active"},
    })
    monkeypatch.setattr(subscription_pipeline, "select_vpn_auto_server",
                        lambda **_kwargs: pytest.fail("unknown health triggered selector failover"))
    result = subscription_pipeline._maybe_select_vpn_auto_after_refresh(
        operation_id="fixture", expected_selection_revision=7,
    )
    assert result["ok"] is False
    assert result["triggered"] is False
    assert result["error_code"] == "VPN_AUTO_HEALTH_UNCONFIRMED"
    assert result["selection_diagnostic"]["failed_predicates"] == ["active_valid"]
    assert result["selection_diagnostic"]["health"] == health_state
    assert result["selection_revision"] == 7


def test_refresh_job_preserves_synced_inventory_and_pending_recovery(monkeypatch):
    monkeypatch.setattr(subscription_refresh_job, "update_job_running_result", lambda *_a, **_kw: None)
    prepared = {"ok": True, "refresh": {"ok": True, "stage": "inventory_synced"}}
    monkeypatch.setattr(subscription_pipeline, "_subscription_transition_preflight", lambda: {"ok": True})
    monkeypatch.setattr("fwrouter_api.services.xray_runtime_state._module_state", lambda _name: {
        "desired_state": "enabled", "lifecycle_mode": "managed",
    })
    diagnostic = {"failed_predicates": ["active_valid"], "health": "unknown"}
    monkeypatch.setattr(subscription_pipeline, "_maybe_select_vpn_auto_after_refresh", lambda **_kw: {
        "ok": False, "error_code": "VPN_AUTO_HEALTH_UNCONFIRMED", "selection_diagnostic": diagnostic,
    })

    def reconcile(_prepared, *, verification_callback, inventory_admission):
        verification = verification_callback(operation_id="generation", expected_selection_revision=4)
        return {"ok": False}, {
            "ok": False, "status": "pending", "error_code": verification["error_code"],
            "last_good_retained": True,
        }

    monkeypatch.setattr(subscription_pipeline, "_reconcile_xray_after_authoritative_inventory_refresh", reconcile)
    monkeypatch.setattr(subscription_refresh_job, "apply_subscription_refresh",
                        lambda: subscription_pipeline._apply_prepared_subscription_refresh_under_xray_guard(prepared))
    result = subscription_refresh_job.run_subscription_refresh_job({"job_id": "fixture"})
    assert result["job_status"] == "failed"
    assert result["outcome"] == "partial"
    assert result["completion"] == "PARTIAL/DEGRADED"
    assert result["inventory_synced"] is True
    assert result["runtime_verified"] is False
    assert result["recovery_pending"] is True
    assert result["last_good_retained"] is True
    assert result["subscription"]["applied"] is False
    assert result["selection_diagnostic"] == diagnostic


@pytest.mark.parametrize("health_state", ["unknown", "unhealthy", "healthy"])
def test_health_pending_checkpoint_waits_for_guarded_recovery(monkeypatch, tmp_path, health_state):
    import json
    from fwrouter_api.services import xray_subscription_service as profile_service

    checkpoint = tmp_path / "checkpoint.json"
    contents = json.dumps({
        "phase": "projections_cleaned",
        "pre_publication_verification": {"ok": False, "error_code": "VPN_AUTO_HEALTH_UNCONFIRMED"},
    })
    checkpoint.write_text(contents)
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_target_health", lambda _id: health_state)
    monkeypatch.setattr(profile_service, "_checkpoint_inventory_generation_matches", lambda _path: True)
    monkeypatch.setattr("fwrouter_api.services.subscription.get_subscription_native_generation_state",
                        lambda: {"status": "pending"})
    attempts = []
    monkeypatch.setattr(profile_service, "_recover_checkpoint_from_current_projection",
                        lambda _adapter, path: attempts.append(path) or {"ok": True})
    monkeypatch.setattr(profile_service, "_restore_xray_generation_checkpoint",
                        lambda *_args: pytest.fail("health pending triggered rollback"))

    result = profile_service._resolve_existing_xray_generation_checkpoint(object(), checkpoint)

    if health_state == "healthy":
        assert result["status"] == "recovered"
        assert attempts == [checkpoint]
    else:
        assert result["status"] == "pending"
        assert result["error_code"] == "VPN_AUTO_HEALTH_UNCONFIRMED"
        assert attempts == []
        assert checkpoint.read_text() == contents


@pytest.mark.parametrize(("scope_lost", "recovery_unconfirmed"), [
    (True, False), (True, True), (False, False),
], ids=["stale-unchanged", "stale-recovery-pending", "current-health-failure"])
def test_late_auto_generation_rejection_preserves_runtime_recovery_facts(monkeypatch, scope_lost, recovery_unconfirmed):
    from types import SimpleNamespace
    from fwrouter_api.services import xray_subscription_service as profile_service

    admission = SimpleNamespace(refresh_refs=frozenset({"src:fixture"}), fixed=None)
    gate_values, recovery_calls, selection_calls, events = [], [], [], []
    snapshot = {"selection_revision": 7}

    def gate(owner):
        assert owner is admission
        allowed = not gate_values or not scope_lost
        gate_values.append(allowed)
        return {"ok": allowed, "reason": "internal generation fixture detail"}

    def selector(**kwargs):
        selection_calls.append(kwargs)
        return {"ok": False, "error_code": "VPN_AUTO_HEALTH_UNCONFIRMED",
                "error_message": "VPN Auto health could not be confirmed."}

    def reconcile(*, verification_callback, _inventory_admission):
        assert _inventory_admission is admission
        assert gate_values == [True]
        verification = verification_callback(operation_id="fixture", expected_selection_revision=7)
        assert verification["ok"] is False
        return {
            "ok": False, "stage": "verification", "verification_callback_result": verification,
            "last_good_retained": not recovery_unconfirmed,
            "generation_recovery": {"ok": False} if recovery_unconfirmed else None,
            "promoted": {"promoted": recovery_unconfirmed},
            "container": {"action": "force_recreate" if recovery_unconfirmed else "none"},
        }

    monkeypatch.setattr("fwrouter_api.services.xray_runtime_state._module_state", lambda _name: {})
    monkeypatch.setattr(subscription_pipeline, "_subscription_inventory_generation_gate", gate)
    monkeypatch.setattr(subscription_pipeline, "_subscription_transition_preflight", lambda: {"ok": True})
    monkeypatch.setattr(subscription_pipeline, "_maybe_select_vpn_auto_after_refresh", selector)
    monkeypatch.setattr(subscription_pipeline, "reconcile_mihomo_runtime", reconcile)
    monkeypatch.setattr(subscription_pipeline, "_reconcile_xray_after_authoritative_inventory_refresh",
                        lambda *_a, **_kw: pytest.fail("late failure must not publish Xray"))
    monkeypatch.setattr(profile_service, "_capture_generation_auto_selection", lambda: snapshot)
    monkeypatch.setattr(profile_service, "_restore_generation_auto_selection",
                        lambda **_kw: recovery_calls.append("restore") or True)
    monkeypatch.setattr(profile_service, "_verify_generation_selection_readback",
                        lambda _snapshot: recovery_calls.append("readback") or {"ok": True})
    monkeypatch.setattr(subscription_pipeline, "write_operational_log", lambda **kw: events.append(kw))
    monkeypatch.setattr(subscription_pipeline, "write_technical_log", lambda **_kw: None)

    result = subscription_pipeline._apply_prepared_subscription_refresh_under_xray_guard(
        {"ok": True, "refresh": {"ok": True, "stage": "inventory_synced"}}, inventory_admission=admission,
    )

    assert gate_values == [True, not scope_lost]
    assert selection_calls == ([] if scope_lost else [{"operation_id": "fixture", "expected_selection_revision": 7}])
    assert recovery_calls == ([] if scope_lost else ["restore", "readback"])
    assert result["ok"] is False and result["applied"] is False and result["stage"] == "apply_runtime"
    assert result["completion"] == "PARTIAL/DEGRADED" and result["inventory_synced"] is True
    assert result["runtime_outcome"] == "unverified" and result["runtime_verified"] is False
    assert result["reconcile_pending"] is (not scope_lost)
    assert result["recovery_pending"] is recovery_unconfirmed
    assert result["last_good_retained"] is (not recovery_unconfirmed)
    assert result["promoted"] is recovery_unconfirmed and result["container_restarted"] is recovery_unconfirmed
    if scope_lost:
        assert result["reconcile"]["verification_callback_result"]["error_code"] == "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"
        assert result["error"]["code"] == "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"
        assert result["error"]["message"] == "Inventory generation could not be confirmed during verification."
    else:
        assert result["error"]["code"] == "VPN_AUTO_HEALTH_UNCONFIRMED"
        assert result["error"]["message"] == "VPN Auto health could not be confirmed."
    assert result["outcome"] == "partial"
    assert [event["event_type"] for event in events] == ["subscription_refresh_partial"]
    assert events[0]["details"]["error_code"] == result["error"]["code"]
    assert events[0]["details"]["reconcile_pending"] is (not scope_lost)
    assert events[0]["details"]["recovery_pending"] is recovery_unconfirmed
    assert "internal generation fixture detail" not in repr((result["error"], events))


@pytest.mark.parametrize(("fixed", "staged", "inventory_synced"), [
    (False, True, True), (False, False, False),
    (True, True, True), (True, False, True),
], ids=["auto-synced", "auto-unconfirmed", "fixed-staged", "fixed-not-staged"])
def test_refresh_generation_gate_declines_before_runtime_preflight(monkeypatch, fixed, staged, inventory_synced):
    from types import SimpleNamespace

    admission = SimpleNamespace(refresh_refs=frozenset({"src:fixture"}), fixed=object() if fixed else None)
    calls = []

    def module_state(name):
        calls.append(name)
        return {"desired_state": "enabled", "lifecycle_mode": "managed" if staged else "external"}

    def gate(candidate):
        calls.append("gate")
        assert candidate is admission
        return {"ok": False, "reason": "internal gate fixture detail"}

    def unexpected(*_args, **_kwargs):
        pytest.fail("generation rejection must not reach runtime preflight, selection or apply")

    events, technical = [], []
    monkeypatch.setattr("fwrouter_api.services.xray_runtime_state._module_state", module_state)
    monkeypatch.setattr(subscription_pipeline, "_subscription_inventory_generation_gate", gate)
    for name in ("_subscription_transition_preflight", "_maybe_select_vpn_auto_after_refresh",
                 "_reconcile_xray_after_authoritative_inventory_refresh", "reconcile_mihomo_runtime"):
        monkeypatch.setattr(subscription_pipeline, name, unexpected)
    monkeypatch.setattr(subscription_pipeline, "write_operational_log", lambda **kwargs: events.append(kwargs))
    monkeypatch.setattr(subscription_pipeline, "write_technical_log", lambda **kwargs: technical.append(kwargs))

    result = subscription_pipeline._apply_prepared_subscription_refresh_under_xray_guard({
        "ok": True, "refresh": {"ok": True, "stage": "inventory_synced" if inventory_synced else "downloaded"},
        "promoted": False, "container_restarted": False,
    }, inventory_admission=admission)

    assert calls == (["xray"] if fixed and not staged else ["xray", "gate"])
    assert result["ok"] is False and result["stage"] == "preflight"
    assert result["inventory_synced"] is inventory_synced
    assert result["runtime_verified"] is False and result["applied"] is False
    assert result["promoted"] is False and result["container_restarted"] is False
    assert result["outcome"] == ("partial" if inventory_synced else "failed")
    assert result["completion"] == ("PARTIAL/DEGRADED" if inventory_synced else "FAILED")
    assert result["reconcile_pending"] is fixed and result["recovery_pending"] is fixed
    assert result["error_code"] == result["error"]["code"]
    if fixed:
        assert result["status"] == "pending" and result["runtime_outcome"] == "unverified"
        assert result["error_code"] == "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED"
        assert result["error"]["message"] == "Fixed publication could not be verified."
        assert len(technical) == 1
    else:
        assert result.get("status") != "pending" and result["runtime_outcome"] == "not_applied"
        assert result["error_code"] == "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"
        assert "Fixed" not in result["error"]["message"]
        assert technical == []
    assert [event["event_type"] for event in events] == ["subscription_refresh_" + result["outcome"]]
    assert events[0]["details"]["reconcile_pending"] is fixed
    assert events[0]["details"]["recovery_pending"] is fixed
    assert "internal gate fixture detail" not in repr((result, events, technical))


def test_refresh_preflight_keeps_current_runtime_when_only_health_is_missing(monkeypatch):
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) "
            "VALUES ('node', 'fixture', 'pytest', 'active')"
        )
        connection.execute(
            "UPDATE routing_global_state SET server_mode='auto', active_auto_server_id='node' WHERE id=1"
        )
    monkeypatch.setattr(subscription_pipeline, "get_vpn_auto_state", lambda **_kw: {
        "auto_selectable_candidate_ids": ["node"],
        "auto_selectable_candidate_target_names": ["fixture"],
        "active_auto_server_id": "node",
        "active_auto_target_valid": True,
        "active_auto_server_valid": False,
        "active_auto_health_state": "unknown",
        "selector_runtime": {"vpn_auto_now": "fixture"},
    })
    monkeypatch.setattr(
        subscription_pipeline, "reconcile_mihomo_runtime",
        lambda **_kw: pytest.fail("missing health triggered a runtime change"),
    )
    result = subscription_pipeline._apply_prepared_subscription_refresh_under_xray_guard({
        "ok": True, "refresh": {"ok": True, "stage": "inventory_synced"},
    })

    assert result["completion"] == "PARTIAL/DEGRADED"
    assert result["runtime_outcome"] == "not_applied"
    assert result["last_good_retained"] is True
    assert result["reconcile_pending"] is True
    assert result["container_restarted"] is False
    assert result["error"]["code"] == "VPN_AUTO_HEALTH_UNCONFIRMED"


@pytest.mark.parametrize("case,code", [
    ("missing_xray", "XRAY_ADAPTER_UNAVAILABLE"),
    ("missing_xray_no_marker", "XRAY_ADAPTER_UNAVAILABLE"),
    ("missing_mihomo", "MIHOMO_ADAPTER_UNAVAILABLE"),
    ("dangling", "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE"),
    ("linked_parent", "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE"),
])
def test_split_recovery_blocks_before_rollback_or_inventory_mutation(monkeypatch, tmp_path, case, code):
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.services import xray_subscription_service as service

    checkpoint = tmp_path / ".generation" / "generation-checkpoint.json"
    if case == "linked_parent":
        target = tmp_path / "other-instance"
        target.mkdir()
        checkpoint.parent.symlink_to(target, target_is_directory=True)
    else:
        checkpoint.parent.mkdir()
    original = b'{"phase":"restore_started"}'
    if case == "dangling":
        checkpoint.symlink_to(tmp_path / "missing")
    elif case != "missing_xray_no_marker":
        checkpoint.write_bytes(original)

    def unexpected(*args, **kwargs):
        pytest.fail("unavailable recovery must not touch the runtime or publish inventory")

    monkeypatch.setattr(managed_components, "XRAY_AVAILABLE", not case.startswith("missing_xray"))
    monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", case != "missing_mihomo")
    monkeypatch.setattr(service, "_xray_generation_checkpoint_path", lambda adapter: checkpoint)
    monkeypatch.setattr(service, "_module_state", lambda name: {"lifecycle_mode": "managed", "desired_state": "enabled"})
    monkeypatch.setattr(service, "_restore_xray_generation_checkpoint", unexpected)
    monkeypatch.setattr(service, "_recover_checkpoint_from_current_projection", unexpected)
    monkeypatch.setattr(subscription_pipeline, "refresh_all_subscription_inventory", unexpected)
    result = service.recover_xray_generation_checkpoint_before_inventory_refresh()
    assert result["ok"] is False and result["last_good_retained"] is True
    assert result["error_code"] == code
    assert subscription_pipeline.prepare_subscription_refresh()["ok"] is False
    if case == "dangling":
        assert checkpoint.is_symlink()
    elif case == "missing_xray_no_marker":
        assert not checkpoint.exists()
    else:
        assert checkpoint.read_bytes() == original

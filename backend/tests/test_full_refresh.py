from __future__ import annotations
from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env

from pathlib import Path

from fwrouter_api.db.connection import initialize_database
from fwrouter_api.services.full_refresh import run_full_refresh




def test_full_refresh_reports_optional_subscription_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.request_system_subject_sync",
        lambda **kwargs: {"status": "success", "job_id": "system-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh._run_subject_inventory_sync",
        lambda **kwargs: {"status": "success", "job_id": "subjects-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.sync_xray_subjects",
        lambda **kwargs: {"ok": True, "stage": "materialized"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.submit_rules_full_update",
        lambda **kwargs: {"status": "success", "job_id": "rules-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.apply_subscription_refresh",
        lambda: {
            "ok": False,
            "stage": "validate",
            "error": {
                "code": "SUBSCRIPTION_URL_PLACEHOLDER_HOST",
                "message": "placeholder",
            },
        },
    )

    result = run_full_refresh(requested_by="pytest")

    assert result["ok"] is True
    assert result["subscription_optional_failure"]["code"] == "SUBSCRIPTION_URL_PLACEHOLDER_HOST"
    assert result["steps"][-1]["optional"] is True


def test_full_refresh_waits_for_running_rules_job(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    class _FakeManager:
        def wait_for_job(self, job_id: str, *, timeout_seconds: int | None = None):
            assert job_id == "rules-job"
            assert timeout_seconds == 180
            return {"status": "success", "job_id": "rules-job"}

    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.request_system_subject_sync",
        lambda **kwargs: {"status": "success", "job_id": "system-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh._run_subject_inventory_sync",
        lambda **kwargs: {"status": "success", "job_id": "subjects-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.sync_xray_subjects",
        lambda **kwargs: {"ok": True, "stage": "materialized"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.submit_rules_full_update",
        lambda **kwargs: {"status": "running", "job_id": "rules-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.get_default_job_manager",
        lambda: _FakeManager(),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.apply_subscription_refresh",
        lambda: {"ok": True},
    )

    result = run_full_refresh(requested_by="pytest")

    assert result["ok"] is True
    rules_step = next(step for step in result["steps"] if step["step"] == "rules_full_update")
    assert rules_step["ok"] is True


def test_full_refresh_stops_when_xray_runtime_materialization_fails(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.request_system_subject_sync",
        lambda **_kwargs: {"status": "success", "job_id": "system-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh._run_subject_inventory_sync",
        lambda **_kwargs: {"status": "success", "job_id": "subjects-job"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.full_refresh.sync_xray_subjects",
        lambda **_kwargs: {
            "ok": False,
            "status": "failed",
            "sync": {"ok": True},
            "materialize": {"ok": False, "error_code": "XRAY_BINDINGS_MATERIALIZE_FAILED"},
            "error_code": "XRAY_BINDINGS_MATERIALIZE_FAILED",
            "error_message": "Xray runtime binding apply failed.",
        },
    )

    def unexpected_followup(**_kwargs):
        raise AssertionError("full refresh must stop after Xray materialization failure")

    monkeypatch.setattr("fwrouter_api.services.full_refresh.submit_rules_full_update", unexpected_followup)
    monkeypatch.setattr("fwrouter_api.services.full_refresh.apply_subscription_refresh", unexpected_followup)

    result = run_full_refresh(requested_by="pytest")

    assert result["ok"] is False
    assert result["stage"] == "xray_sync_subjects"
    assert result["error"]["code"] == "XRAY_BINDINGS_MATERIALIZE_FAILED"
    assert result["steps"][-1]["result"]["sync"]["ok"] is True

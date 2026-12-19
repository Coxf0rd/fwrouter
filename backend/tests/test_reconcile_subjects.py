from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fwrouter_api.services.diagnostics import _build_subjects_section
from fwrouter_api.services.reconcile import SubjectReconciler


@pytest.mark.parametrize(
    ("runtime", "evidence", "expected", "reason"),
    [
        ("missing", "fresh", "drift", "runtime_missing"),
        ("missing", "stale", "stale", "observation_stale"),
        ("not_configured", "stale", "stale", "observation_stale"),
        ("missing", "no_projection", "unknown", "RUNTIME_NOT_CONFIRMED"),
        ("missing", "no_source", "unknown", "RUNTIME_NOT_CONFIRMED"),
        ("not_configured", "updated_at_only", "unknown", "RUNTIME_NOT_CONFIRMED"),
        ("not_configured", "old_row_only", "unknown", "RUNTIME_NOT_CONFIRMED"),
        ("missing", "typed_drift", "drift", "EXPLICIT_RUNTIME_MISMATCH"),
    ],
)
def test_subject_enabled_runtime_requires_fresh_typed_negative_evidence(runtime, evidence, expected, reason) -> None:
    now = datetime.now(UTC)
    expired = evidence in {"stale", "old_row_only", "typed_drift"}
    observed_at = now - timedelta(minutes=10) if expired else now
    item = {
        "entity": {"type": "subject", "id": "lan:phone", "role": "lan_client"},
        "intent": {"state": "configured", "mode": "vpn"},
        "execution": {"state": "idle"},
        "observation": {
            "state": runtime,
            "evidence": {"is_active": True},
            "source": None if evidence == "no_source" else "database",
            "observed_at": observed_at.isoformat(),
            "stale_after": (observed_at + timedelta(minutes=5)).isoformat(),
            "stale": expired,
        },
        "reconcile": {
            "state": "runtime_drift" if evidence == "typed_drift" else "in_sync",
            "reason_code": "EXPLICIT_RUNTIME_MISMATCH" if evidence == "typed_drift" else None,
        },
        "projection": {"state": "warning", "severity": "warning"},
    }
    if evidence == "no_projection":
        item = {}
    reconciler = SubjectReconciler(projection_loader=lambda **_: {"subject": item})
    result = reconciler.check({
        "subject_id": "lan:phone",
        "desired_mode": "vpn",
        "applied_mode": "vpn",
        "apply_state": "clean",
        "runtime_state": runtime,
        "is_active": True,
        "implementation_kind": "lan",
        "last_seen_at": None if evidence in {"updated_at_only", "old_row_only"} else observed_at.isoformat(),
        "updated_at": observed_at.isoformat(),
    })

    assert result.reconcile_state == expected
    assert result.reason == reason
    section, _ = _build_subjects_section({"items": [item]} if item else {}, [result])
    assert section["drift_count"] == (1 if expected == "drift" else None)


def test_subject_active_runtime_active_is_in_sync() -> None:
    reconciler = SubjectReconciler(
        projection_loader=lambda **_: {
            "subject": {
                "reconcile": {"state": "in_sync"},
                "projection": {"state": "healthy"},
            }
        }
    )

    result = reconciler.check(
        {
            "subject_id": "lan:laptop",
            "desired_mode": "vpn",
            "applied_mode": "vpn",
            "apply_state": "clean",
            "runtime_state": "active",
            "is_active": 1,
            "implementation_kind": "lan",
        }
    )

    assert result.reconcile_state == "in_sync"


def test_external_unknown_projection_is_not_reclassified_as_runtime_missing() -> None:
    reconciler = SubjectReconciler(projection_loader=lambda **_: {
        "subject": {
            "reconcile": {"state": "unknown", "reason_code": "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"},
            "projection": {"state": "unknown"},
            "observation": {"source": "external_source_observation+database"},
        }
    })

    result = reconciler.check({
        "subject_id": "source:test", "desired_mode": "vpn", "apply_state": "clean",
        "runtime_state": "offline", "is_active": 1, "implementation_kind": "provider_a",
        "last_seen_at": "2025-01-01T00:00:00Z",
    })

    assert result.reconcile_state == "unknown"
    assert result.reason == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"
    assert result.observed_state["runtime_state"] == "unknown"
    assert result.observed_state["last_seen_at"] is None


def test_subject_missing_typed_evidence_is_not_confirmed_drift() -> None:
    for projection in ({}, {"reconcile": {"state": "legacy_ambiguous"}}):
        result = SubjectReconciler(projection_index={"lan:test": projection}).check({
            "subject_id": "lan:test", "is_active": True, "desired_mode": "vpn",
            "applied_mode": None, "apply_state": "pending",
        })
        assert result.reconcile_state == "unknown"
        assert result.execution_state["applied_mode"] is None

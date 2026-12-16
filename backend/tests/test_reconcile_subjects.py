from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fwrouter_api.services.reconcile import SubjectReconciler


def test_lan_runtime_missing_requires_fresh_typed_negative_evidence() -> None:
    now = datetime.now(UTC)
    fresh = (now - timedelta(seconds=1)).isoformat()
    expired = (now - timedelta(minutes=10)).isoformat()
    future = (now + timedelta(minutes=1)).isoformat()
    unknown = ("unknown", "RUNTIME_NOT_CONFIRMED")

    def observation(stamp, *, state="missing", source="database"):
        return {
            "state": state,
            "source": source,
            "observed_at": stamp,
            "stale": False,
        }

    def check(
        item=None, *, last_seen_at=None, projected="in_sync", reason=None, apply_state="clean",
    ):
        projection = {} if item is None else {
            "observation": item,
            "reconcile": {"state": projected, "reason_code": reason},
        }
        reconciler = SubjectReconciler(projection_loader=lambda **_: {"subject": projection})
        result = reconciler.check({
            "subject_id": "lan:phone",
            "subject_type": "lan",
            "desired_mode": "vpn",
            "applied_mode": "vpn",
            "apply_state": apply_state,
            "runtime_state": "missing",
            "is_active": True,
            "implementation_kind": "lan",
            "last_seen_at": last_seen_at,
            "updated_at": fresh,
        })
        return result.reconcile_state, result.reason

    assert check(observation(fresh), last_seen_at=fresh) == ("drift", "runtime_missing")
    assert check(observation(expired), last_seen_at=expired) == ("stale", "observation_stale")
    assert check() == unknown
    assert check(observation(fresh)) == unknown  # updated_at alone is not runtime evidence.
    assert check(observation(fresh, source=None), last_seen_at=fresh) == unknown
    assert check(observation(fresh, state="unknown"), last_seen_at=fresh) == unknown
    assert check(observation(future), last_seen_at=future) == unknown
    assert check(
        observation(expired), last_seen_at=expired, projected="runtime_drift", reason="EXPLICIT_RUNTIME_MISMATCH",
    ) == ("drift", "EXPLICIT_RUNTIME_MISMATCH")
    assert check(observation(fresh), last_seen_at=fresh, apply_state="failed") == ("failed", "subject_failed")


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
    })

    assert result.reconcile_state == "unknown"
    assert result.reason == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"

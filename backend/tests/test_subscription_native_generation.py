from __future__ import annotations

import json

import pytest

from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.db.connection import db_session
from fwrouter_api.services import subscription
from fwrouter_api.adapters.subscription import SubscriptionServer


def _seed_inventory(server_id: str = "synthetic-node") -> None:
    with db_session() as connection:
        connection.execute(
            """INSERT INTO servers (server_id, server_name, provider_name, raw_json, inventory_state)
               VALUES (?, ?, 'subscription', '{}', 'active')""",
            (server_id, server_id),
        )
        connection.execute(
            """INSERT INTO subscription_server_memberships
               (source_id, server_id, source_url, entry_identity_hash, parser_format, is_active)
               VALUES ('src:synthetic', ?, 'http://127.0.0.1:9/synthetic', 'synthetic-hash', 'fixture', 1)""",
            (server_id,),
        )


def test_legacy_nonempty_inventory_is_unknown_and_cannot_reconcile() -> None:
    _seed_inventory()

    state = subscription.get_subscription_native_generation_state()
    gate = subscription._subscription_inventory_generation_gate()

    assert state["status"] == "unknown"
    assert state["candidate_digest"] is None
    assert gate["ok"] is False
    assert gate["reason"] == "verified_generation_missing"


def test_truly_empty_clean_bootstrap_is_admitted() -> None:
    state = subscription.get_subscription_native_generation_state()
    gate = subscription._subscription_inventory_generation_gate()

    assert state["status"] == "empty"
    assert gate["ok"] is True


def test_inventory_upsert_atomically_records_pending_candidate() -> None:
    server = SubscriptionServer(
        server_id="synthetic-vless-a",
        server_name="Synthetic A",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-a",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-a",
    )

    result = subscription._upsert_subscription_servers(
        [server],
        servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
    )

    state = subscription.get_subscription_native_generation_state()
    assert result["seen_count"] == 1
    assert state["status"] == "pending"
    assert state["candidate_revision"] == 1
    assert len(state["candidate_digest"]) == 64
    assert state["verified_digest"] is None
    assert subscription._subscription_inventory_generation_gate()["ok"] is False


def test_inventory_upsert_refuses_unresolved_checkpoint_before_database_mutation(monkeypatch) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    guard_observations: list[bool] = []
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.subscription_inventory_checkpoint_write_gate",
        lambda: guard_observations.append(xray_writer_guard_is_held()) or {
            "ok": False, "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED",
        },
    )
    before = subscription.get_subscription_native_generation_state()
    server = SubscriptionServer(
        server_id="blocked-candidate", server_name="Blocked", provider_name="subscription",
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-blocked-candidate", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked) as blocked:
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert guard_observations == [True]
    assert blocked.value.result["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
    assert blocked.value.result["last_good_retained"] is True
    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM servers WHERE server_id='blocked-candidate'").fetchone() is None


def _write_test_checkpoint(path, *, binding: dict | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": 1,
        "phase": "prepared",
        "subscription_inventory_generation": binding,
    }), encoding="utf-8")


def _verified_test_inventory(*, status: str = "verified") -> tuple[str, int, int]:
    _seed_inventory("synthetic-checkpoint-bound")
    with db_session() as connection:
        subscription._write_subscription_inventory_candidate(connection)
        digest, count = subscription._subscription_inventory_digest(connection)
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps({
                "schema": 1, "status": status, "candidate_digest": digest,
                "candidate_revision": 1,
                "verified_digest": digest if status == "verified" else None,
                "verified_revision": 1 if status == "verified" else None,
                "reason": None if status == "verified" else "synthetic_pending",
                "inventory_count": count,
            }, sort_keys=True, separators=(",", ":")),
             subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    return digest, count, 1


def test_verified_bound_checkpoint_refuses_discovery_until_recovery(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service

    digest, _count, revision = _verified_test_inventory()
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding={"digest": digest, "revision": revision})
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    server = SubscriptionServer(
        server_id="synthetic-next-candidate", server_name="Synthetic next",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-next-identity", parser_format="fixture", source_format="test",
    )

    before = subscription.get_subscription_native_generation_state()
    with pytest.raises(subscription.SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-next-candidate'"
        ).fetchone() is None
    assert digest and revision == 1


def test_clean_empty_bound_checkpoint_refuses_discovery_until_recovery(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service

    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding={"digest": None, "revision": None})
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    assert subscription.get_subscription_native_generation_state()["status"] == "empty"
    server = SubscriptionServer(
        server_id="synthetic-from-empty", server_name="Synthetic from empty",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-from-empty-identity", parser_format="fixture", source_format="test",
    )

    before = subscription.get_subscription_native_generation_state()
    with pytest.raises(subscription.SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    assert before["status"] == "empty"
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-from-empty'"
        ).fetchone() is None


@pytest.mark.parametrize("checkpoint_binding", [
    {"digest": "f" * 64, "revision": 1},
    {"digest": "not-a-digest", "revision": 1},
    None,
])
def test_unverified_or_malformed_checkpoint_cannot_admit_inventory_write(
    monkeypatch, tmp_path, checkpoint_binding,
) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    digest, _count, revision = _verified_test_inventory()
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding=checkpoint_binding)
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    before = subscription.get_subscription_native_generation_state()
    server = SubscriptionServer(
        server_id="synthetic-blocked-by-checkpoint", server_name="Synthetic blocked",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-blocked-identity", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-blocked-by-checkpoint'"
        ).fetchone() is None
    assert digest and revision == 1


def test_pending_bound_checkpoint_refuses_inventory_write(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    digest, _count, revision = _verified_test_inventory(status="pending")
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding={"digest": digest, "revision": revision})
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    before = subscription.get_subscription_native_generation_state()
    server = SubscriptionServer(
        server_id="synthetic-pending-checkpoint", server_name="Synthetic pending",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-pending-identity", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-pending-checkpoint'"
        ).fetchone() is None


def test_unknown_inventory_marker_with_checkpoint_refuses_inventory_write(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    digest, _count, revision = _verified_test_inventory()
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding={"digest": digest, "revision": revision})
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    with db_session() as connection:
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            ("{malformed", subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    before = subscription.get_subscription_native_generation_state()
    assert before["status"] == "unknown"
    server = SubscriptionServer(
        server_id="synthetic-unknown-checkpoint", server_name="Synthetic unknown",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-unknown-identity", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-unknown-checkpoint'"
        ).fetchone() is None


def test_nonempty_unknown_inventory_cannot_use_empty_checkpoint_binding(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    _seed_inventory("synthetic-nonempty-unknown")
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    _write_test_checkpoint(checkpoint_path, binding={"digest": None, "revision": None})
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    before = subscription.get_subscription_native_generation_state()
    assert before["status"] == "unknown"
    server = SubscriptionServer(
        server_id="synthetic-unverified-inventory", server_name="Synthetic unverified",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-unverified-identity", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before


def test_malformed_checkpoint_refuses_inventory_write_without_mutation(monkeypatch, tmp_path) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked

    _verified_test_inventory()
    checkpoint_path = tmp_path / "generation-checkpoint.json"
    checkpoint_path.write_text("{malformed", encoding="utf-8")
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint_path)
    before = subscription.get_subscription_native_generation_state()
    server = SubscriptionServer(
        server_id="synthetic-malformed-checkpoint", server_name="Synthetic malformed",
        provider_name="subscription", raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        raw_identity="synthetic-malformed-identity", parser_format="fixture", source_format="test",
    )

    with pytest.raises(SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )

    assert subscription.get_subscription_native_generation_state() == before
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-malformed-checkpoint'"
        ).fetchone() is None


def test_reviewed_migration_forces_pending_without_emitting_conflicting_verified_proof() -> None:
    _seed_inventory("synthetic-reviewed-migration")
    with db_session() as connection:
        subscription._write_subscription_inventory_candidate(connection)
        digest, count = subscription._subscription_inventory_digest(connection)
        connection.execute(
            """UPDATE settings SET value_json=? WHERE key=?""",
            (json.dumps({
                "schema": 1, "status": "verified", "candidate_digest": digest,
                "candidate_revision": 4, "verified_digest": digest,
                "verified_revision": 4, "reason": None, "inventory_count": count,
            }, sort_keys=True, separators=(",", ":")),
             subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )

    with db_session() as connection:
        subscription._write_subscription_inventory_candidate(connection, force_pending=True)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_revision"] == 5
    assert state["candidate_digest"] == digest
    # The migration intent requires fresh native proof even when the inventory
    # bytes return to an older digest; that same-digest proof cannot be carried
    # as a distinct last-good generation in this marker schema.
    assert state["verified_digest"] is None
    assert state["verified_revision"] is None


def test_reviewed_migration_preserves_a_distinct_last_good_proof() -> None:
    _seed_inventory("synthetic-reviewed-migration-last-good")
    with db_session() as connection:
        digest, count = subscription._subscription_inventory_digest(connection)
        connection.execute(
            """INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)""",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps({
                "schema": 1, "status": "pending", "candidate_digest": digest,
                "candidate_revision": 4, "verified_digest": "a" * 64,
                "verified_revision": 3, "reason": "inventory_changed_requires_native_publication",
                "inventory_count": count,
            }, sort_keys=True, separators=(",", ":"))),
        )

    with db_session() as connection:
        subscription._write_subscription_inventory_candidate(connection, force_pending=True)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_revision"] == 5
    assert state["candidate_digest"] == digest
    assert state["verified_digest"] == "a" * 64
    assert state["verified_revision"] == 3


def test_failed_candidate_marker_write_rolls_back_inventory_transaction(monkeypatch) -> None:
    server = SubscriptionServer(
        server_id="synthetic-rollback",
        server_name="Synthetic rollback",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-rollback",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-rollback",
    )

    def fail_marker(_connection) -> None:
        raise RuntimeError("synthetic marker write failure")

    monkeypatch.setattr(subscription, "_write_subscription_inventory_candidate", fail_marker)
    try:
        subscription._upsert_subscription_servers(
            [server],
            servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
        )
    except RuntimeError as exc:
        assert str(exc) == "synthetic marker write failure"
    else:
        raise AssertionError("inventory upsert should fail when its generation marker cannot persist")

    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='synthetic-rollback'"
        ).fetchone() is None
    assert subscription.get_subscription_native_generation_state()["status"] == "empty"


def test_verified_marker_with_mismatched_digest_is_unknown() -> None:
    _seed_inventory()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)""",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps({
                "schema": 1, "status": "verified", "candidate_digest": "0" * 64,
                "candidate_revision": 1, "verified_digest": "0" * 64,
                "verified_revision": 1,
            })),
        )

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "unknown"
    assert state["reason"] == "inventory_digest_mismatch"
    assert subscription._subscription_inventory_generation_gate()["ok"] is False


@pytest.mark.parametrize(("marker", "reason"), [
    ({"schema": True, "status": "pending", "candidate_revision": 1}, "generation_marker_invalid"),
    ({"schema": 1, "status": "pending", "candidate_revision": True}, "generation_revision_invalid"),
])
def test_boolean_schema_or_revision_is_not_accepted_as_integer(marker: dict, reason: str) -> None:
    _seed_inventory()
    with db_session() as connection:
        marker.setdefault("candidate_digest", subscription._subscription_inventory_digest(connection)[0])
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps(marker)),
        )

    state = subscription.get_subscription_native_generation_state()

    assert state["status"] == "unknown"
    assert state["reason"] == reason


def test_promotion_rejects_admission_with_unissued_capability() -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    forged = subscription._SubscriptionInventoryAdmission(
        digest="0" * 64, revision=1, issuer=object(),
    )
    with xray_writer_guard():
        result = subscription._promote_subscription_inventory_generation(forged)

    assert result == {"ok": False, "reason": "inventory_generation_admission_missing"}


def test_disabled_xray_keeps_the_subscription_publication_gate_adapter_neutral(monkeypatch) -> None:
    from fwrouter_api.services import subscription_pipeline

    admission = object()
    promoted: list[object] = []
    monkeypatch.setattr(
        subscription_pipeline, "_claim_subscription_inventory_admission",
        lambda **_kwargs: admission,
    )
    monkeypatch.setattr(
        subscription_pipeline,
        "_apply_prepared_subscription_refresh_under_xray_guard",
        lambda _prepared, *, inventory_admission: {
            "ok": True,
            "runtime_verified": True,
            "xray_vpn_auto_reconcile": {"ok": True, "status": "skipped", "reason": "xray_module_disabled"},
            "xray_profile_reconcile": {"ok": True, "status": "skipped", "reason": "xray_module_disabled"},
            "public_profile_promote": None,
        },
    )
    monkeypatch.setattr(
        subscription_pipeline,
        "_promote_subscription_inventory_generation",
        lambda capability: promoted.append(capability) or {"ok": True},
    )

    result = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})

    assert result["ok"] is True
    assert result["inventory_generation_promotion"]["ok"] is True
    assert promoted == [admission]


def test_stale_admission_cannot_apply_after_candidate_revision_changes() -> None:
    server = SubscriptionServer(
        server_id="synthetic-stale",
        server_name="Synthetic stale",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-stale",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-stale",
    )
    subscription._upsert_subscription_servers(
        [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
    )
    with xray_writer_guard():
        admission = subscription._claim_subscription_inventory_admission()
    assert admission is not None

    with db_session() as connection:
        marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
        marker["candidate_revision"] += 1
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )

    gate = subscription._subscription_inventory_generation_gate(admission)
    assert gate["ok"] is False
    assert gate["reason"] == "inventory_generation_stale"


def test_native_promotion_requires_the_claimed_pending_candidate() -> None:
    from fwrouter_api.services import mihomo_reconcile

    server = SubscriptionServer(
        server_id="synthetic-promotion",
        server_name="Synthetic promotion",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-promotion",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-promotion",
    )
    subscription._upsert_subscription_servers(
        [server], servers_by_url={"http://127.0.0.1:9/synthetic": [server]},
    )

    denied = mihomo_reconcile._inventory_candidate_promotion_blocked(None)
    assert denied is not None
    assert denied["error_code"] == "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"

    with xray_writer_guard():
        admission = subscription._claim_subscription_inventory_admission()
        assert admission is not None
        assert mihomo_reconcile._inventory_candidate_promotion_blocked(admission) is None


def test_inventory_equivalent_refresh_preserves_verified_generation() -> None:
    server = SubscriptionServer(
        server_id="synthetic-stable",
        server_name="Synthetic stable",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-stable",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-stable",
    )
    source = "http://127.0.0.1:9/synthetic"
    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    with db_session() as connection:
        marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
        marker.update({
            "status": "verified",
            "verified_digest": marker["candidate_digest"],
            "verified_revision": marker["candidate_revision"],
            "native_proof": {"generation_revision": marker["candidate_revision"], "fixture": "old"},
            "reason": None,
        })
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    verified_digest = marker["candidate_digest"]

    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "verified"
    assert state["candidate_digest"] == verified_digest
    assert state["verified_digest"] == verified_digest
    assert state["candidate_revision"] == marker["candidate_revision"] + 1
    assert state["verified_revision"] == state["candidate_revision"]
    with db_session() as connection:
        updated_marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
    assert "native_proof" not in updated_marker


def test_real_equivalent_refresh_republishes_fresh_optional_proof(monkeypatch) -> None:
    import hashlib

    from fwrouter_api.services import mihomo_reconcile_fingerprint
    from fwrouter_api.services import subscription_pipeline
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    server = SubscriptionServer(
        server_id="synthetic-reproof-refresh",
        server_name="Synthetic reproof refresh",
        provider_name="subscription",
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-reproof-refresh-identity",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-reproof-refresh",
    )
    source = "http://127.0.0.1:9/synthetic"
    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    with db_session() as connection:
        marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
        marker.update({
            "status": "verified",
            "verified_digest": marker["candidate_digest"],
            "verified_revision": marker["candidate_revision"],
            "native_proof": {"generation_revision": marker["candidate_revision"], "fixture": "old"},
            "reason": None,
        })
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    old_revision = marker["candidate_revision"]

    # Follow the actual repeated inventory import path: unchanged canonical
    # contents still advance the revision and invalidate the old revision's proof.
    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    advanced = subscription.get_subscription_native_generation_state()
    assert advanced["status"] == "verified"
    assert advanced["candidate_revision"] == old_revision + 1
    with db_session() as connection:
        advanced_marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
    assert "native_proof" not in advanced_marker

    with db_session() as connection:
        core_revision = read_core_intent_revision(connection)
        selection_revision = read_selection_fence(connection)["revision"]
        connection.execute(
            "INSERT INTO apply_versions (apply_id, manifest_path, status, created_at, core_intent_revision) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(apply_id) DO UPDATE SET status=excluded.status, "
            "created_at=excluded.created_at, core_intent_revision=excluded.core_intent_revision",
            ("synthetic-reproof-refresh-apply", "/tmp/manifest.json", "applied", "2099", core_revision),
        )
    fresh_proof = {
        "core": {
            "core_intent_revision": core_revision,
            "selection_revision": selection_revision,
            "latest_apply_id_sha256": hashlib.sha256(
                b"synthetic-reproof-refresh-apply"
            ).hexdigest(),
        },
        "generation_revision": advanced["candidate_revision"],
        "fixture": "fresh",
    }
    proof_calls: list[tuple[str, int]] = []

    def capture(*, expected_digest: str, expected_revision: int) -> dict:
        proof_calls.append((expected_digest, expected_revision))
        assert (expected_digest, expected_revision) == (
            advanced["candidate_digest"], advanced["candidate_revision"],
        )
        return {"status": "PASS", "proof": fresh_proof}

    monkeypatch.setattr(
        mihomo_reconcile_fingerprint, "current_mihomo_input_fingerprint", lambda *_args: {},
    )
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_input_unchanged", lambda _fingerprint: True)
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_udp_policy_receipt_matches", lambda: True)
    monkeypatch.setattr(
        "fwrouter_api.services.native_proof.capture_native_generation_proof", capture,
    )

    observed_admissions = []

    def successful_runtime_refresh(_prepared, *, inventory_admission):
        observed_admissions.append(inventory_admission)
        return {
            "ok": True,
            "runtime_verified": True,
            "xray_vpn_auto_reconcile": {"ok": True, "status": "success"},
            "xray_profile_reconcile": {"ok": True, "status": "success"},
            "public_profile_promote": None,
        }

    monkeypatch.setattr(
        subscription_pipeline, "_apply_prepared_subscription_refresh_under_xray_guard",
        successful_runtime_refresh,
    )
    result = subscription_pipeline.apply_prepared_subscription_refresh({"ok": True})

    assert result["ok"] is True, result
    assert len(observed_admissions) == 1
    admission = observed_admissions[0]
    assert admission.digest == advanced["candidate_digest"]
    assert admission.revision == advanced["candidate_revision"]
    assert admission.requires_native_proof_refresh is False
    assert proof_calls == [(advanced["candidate_digest"], advanced["candidate_revision"])]
    stored = subscription.get_subscription_native_generation_state()
    assert stored["candidate_revision"] == old_revision + 1
    with db_session() as connection:
        stored_marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
    assert stored_marker["native_proof"] == fresh_proof


@pytest.mark.parametrize("case", [
    "select_logical", "stale_handoff", "scope", "empty", "wrong_revision", "skipped", "expired",
    "STALE", "FAIL", "bad_pass", "integrity", "unowned", "checkpoint", "incomplete_pending", "optional",
    "receipt_changed", "decision_changed", "core_changed", "callback_changed", "proof_changed", "marker_gone", "pending_again", "provider_changed",
    "guard_busy", "unclosed", "fixed_after_stage", "fixed_before_fallback", "fixed_nonstaged",
])
def test_fixed_refresh_fences_inner_and_outer_publication(monkeypatch, case):
    from fwrouter_api.adapters import xray_common
    from fwrouter_api.db import provider_managed as store
    from fwrouter_api.services import logical_topology, native_proof, provider_managed, selector, servers
    from fwrouter_api.services import subscription_pipeline as pipeline, xray_generation_views, xray_subscription_service
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprints
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    target = "synthetic-checkpoint-bound"
    _verified_test_inventory(status="pending" if case == "incomplete_pending" else "verified")
    before = _stored_generation_marker()
    with db_session() as conn:
        for module in ("core", "xray"):
            conn.execute("INSERT INTO modules(module_name, desired_state, lifecycle_mode, runtime_state, apply_state) "
                         "VALUES (?, 'enabled', 'managed', 'running', 'clean') ON CONFLICT(module_name) DO UPDATE SET "
                         "desired_state='enabled', lifecycle_mode='managed', apply_state='clean'", (module,))
        conn.execute("INSERT OR REPLACE INTO routing_global_state(id, desired_mode, applied_mode, selective_default, "
                     "server_mode, desired_fixed_server_id, applied_fixed_server_id, fixed_server_until, apply_state) "
                     "VALUES(1, 'vpn', 'vpn', 'direct', 'fixed', ?, ?, '2099-01-01', 'clean')", (target, target))
        conn.execute("INSERT INTO apply_versions (apply_id, manifest_path, status, created_at, core_intent_revision) "
                     "VALUES ('fixed', 'fixture', 'applied', '2099', ?)", (read_core_intent_revision(conn),))
        revision = read_selection_revision(conn)
        if case in {"fixed_after_stage", "fixed_before_fallback"}:
            conn.execute("UPDATE routing_global_state SET server_mode='auto', desired_fixed_server_id=NULL, "
                         "applied_fixed_server_id=NULL, fixed_server_until=NULL WHERE id=1")
        if case == "fixed_nonstaged":
            conn.execute("UPDATE modules SET lifecycle_mode='external' WHERE module_name='xray'")

    calls, terminals, logs = [], [], []
    source = "http://127.0.0.1:9/synthetic"
    prepared = {"ok": True, "refresh": {"ok": True, "stage": "inventory_synced",
                                        "batch": {"items": [{"ok": True, "url": source}]}}}
    binding = dict(source_ref=subscription._source_id(source), enabled=1, logical_server_id=target,
                   provider_id="test", resource_id=3, protocol="vless", binding_revision=1,
                   current_member_id=5, current_location_id=6, observed_protocol="vless", observed_at="now")
    monkeypatch.setattr(store, "list_bindings", lambda conn: [binding])
    monkeypatch.setattr(store, "get_binding", lambda conn, ref: None if case == "stale_handoff" else binding)
    monkeypatch.setattr(provider_managed, "verify_provider_handoff", lambda p: calls.append("verify") or {"ok": True})
    monkeypatch.setattr(provider_managed, "record_provider_applied", lambda p: calls.append("provider"))
    monkeypatch.setattr(pipeline, "_write_subscription_terminal_event", lambda result: terminals.append(dict(result)))
    monkeypatch.setattr(pipeline, "write_technical_log", lambda **kw: logs.append(kw))
    monkeypatch.setattr(pipeline, "_maybe_select_vpn_auto_after_refresh", lambda **kw: pytest.fail("selector fallback"))
    monkeypatch.setattr(pipeline, "get_routing_global_state", lambda **kw: pytest.fail("TTL expiry"))
    monkeypatch.setattr(logical_topology, "get_logical_runtime_name", lambda server: "fixed-target")
    monkeypatch.setattr(selector, "get_vpn_auto_state", lambda *, read_only: {
        "server_mode": "fixed", "selector_runtime": {"vpn_global_now": "fixed-target"}} if read_only else pytest.fail("selector write"))
    monkeypatch.setattr(servers, "get_routing_global_state", lambda *, expire_ttl=True: {
        "server_mode": "fixed", "desired_fixed_server_id": target} if not expire_ttl else pytest.fail("TTL expiry"))
    monkeypatch.setattr(pipeline, "_subscription_inventory_checkpoint_write_gate", lambda: {
        "ok": case != "unclosed", "status": "clear" if case != "unclosed" else "pending"})
    receipt = {"fingerprint_hash": "1" * 64, "active_config_hash": "2" * 64, "runtime_incarnation": "test"}
    monkeypatch.setattr(fingerprints, "current_mihomo_input_fingerprint", lambda routing: {"hash": "1" * 64})
    monkeypatch.setattr(fingerprints, "matching_mihomo_input_fingerprint", lambda profiles: (profiles[0], dict(receipt)))
    monkeypatch.setattr(fingerprints, "mihomo_udp_policy_receipt_matches", lambda snapshot: snapshot == receipt)

    def capture(**kw):
        calls.append("capture")
        if case == "expired":
            with db_session() as conn:
                conn.execute("UPDATE routing_global_state SET fixed_server_until='2001-01-01' WHERE id=1")
        if case in {"decision_changed", "core_changed"}:
            with db_session() as conn:
                if case == "decision_changed":
                    conn.execute("INSERT OR REPLACE INTO settings(key, value_json) VALUES ('routing.auto_selection_provenance', ?)",
                                 (json.dumps({"decision_id": "other"}),))
                else:
                    conn.execute("UPDATE apply_versions SET apply_id='other' WHERE apply_id='fixed'")
        if case == "receipt_changed":
            receipt["runtime_incarnation"] = "other"
        if case == "bad_pass":
            return {"status": "PASS", "proof": {}}
        return {"status": case if case in {"STALE", "FAIL"} else "INCOMPLETE", "reason": {
            "integrity": "database_integrity_unverified", "unowned": "MIHOMO_OWNER_RECEIPT_UNAVAILABLE",
            "checkpoint": "generation_checkpoint_unverifiable",
        }.get(case, "native_readback_unavailable")}

    def staged(*, verification_callback, _inventory_admission, **kw):
        calls.append("stage")
        if case in {"fixed_after_stage", "fixed_before_fallback", "fixed_nonstaged"}:
            assert _inventory_admission.fixed is None
            with db_session() as conn:
                conn.execute("UPDATE routing_global_state SET server_mode='fixed', desired_fixed_server_id=?, "
                             "applied_fixed_server_id=?, fixed_server_until='2099-01-01' WHERE id=1", (target, target))
                conn.execute("UPDATE modules SET lifecycle_mode='managed' WHERE module_name='xray'")
        if case in {"skipped", "fixed_before_fallback"}:
            return {"ok": True, "status": "skipped"}
        selection = verification_callback(operation_id="generation", expected_selection_revision=(
            revision + 1 if case == "wrong_revision" else revision))
        if case in {"fixed_after_stage", "fixed_nonstaged"}:
            calls.append(selection["error_code"])
        if not selection["ok"]:
            return {"ok": False, "status": "pending"}
        with xray_writer_guard():
            promoted = subscription._promote_subscription_inventory_generation(_inventory_admission)
        if not promoted.get("ok"):
            return {"ok": False, "status": "pending"}
        calls.append("promoted")
        profile = xray_generation_views.build_publication_result(
            dict(desired_nodes=[], created=[], deleted=[], recreated=[], reconcile_details={}, materialize_result={}),
            {"profiles_count": 1, "nodes_count": 1}, selection,
            generation_apply={"public_snapshots_changed": False, "final_mihomo": {"ok": True}},
        )
        profile.update(inventory_generation_promotion=promoted,
                       staged_publication_receipt={"schema": 1, "staged_native_publication_complete": True})
        if case == "callback_changed":
            selection["operation_id"] = "other"
        if case == "provider_changed":
            binding["logical_server_id"] = "other"
        if case == "guard_busy":
            def busy(**kw):
                raise TimeoutError
            monkeypatch.setattr(xray_common, "xray_writer_guard", busy)
        if case in {"proof_changed", "marker_gone", "pending_again"}:
            with db_session() as conn:
                if case == "marker_gone":
                    conn.execute("DELETE FROM settings WHERE key=?", (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,))
                else:
                    other = dict(before, native_proof={"other": True})
                    if case == "pending_again":
                        other.update(status="pending", verified_digest=None, verified_revision=None)
                    conn.execute("UPDATE settings SET value_json=? WHERE key=?",
                                 (json.dumps(other), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY))
        return {**profile, "profile_reconcile": profile}

    original_apply = pipeline._apply_prepared_subscription_refresh_under_xray_guard

    def before_staging(prepared, *, inventory_admission):
        with db_session() as conn:
            if case == "scope":
                conn.execute("UPDATE modules SET lifecycle_mode='external' WHERE module_name='xray'")
            if case == "empty":
                conn.execute("DELETE FROM settings WHERE key=?", (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,))
                conn.execute("DELETE FROM subscription_server_memberships")
                conn.execute("UPDATE servers SET provider_name='manual' WHERE server_id=?", (target,))
        return original_apply(prepared, inventory_admission=inventory_admission)

    monkeypatch.setattr(native_proof, "capture_native_generation_proof", capture)
    monkeypatch.setattr(xray_subscription_service, "reconcile_xray_vpn_auto_subscription", staged)
    if case == "fixed_nonstaged":
        monkeypatch.setattr(pipeline, "reconcile_mihomo_runtime", staged)
        monkeypatch.setattr(xray_subscription_service, "_restore_generation_auto_selection",
                            lambda **kw: pytest.fail("unowned restore"))
    monkeypatch.setattr(pipeline, "_apply_prepared_subscription_refresh_under_xray_guard", before_staging)
    monkeypatch.setattr(pipeline, "_promote_subscription_inventory_generation", lambda *a: pytest.fail("outer write"))
    with provider_managed.material_handoff(binding, {"server_id": 5, "location_id": 6, "protocol": "vless"},
                                           select_logical=case == "select_logical"):
        result = pipeline.apply_prepared_subscription_refresh(prepared)
    assert len(terminals) == len(logs) == 1
    assert terminals[0]["runtime_verified"] == result["runtime_verified"] == (case == "optional")
    if case == "optional":
        assert calls == ["stage", "verify", "capture", "promoted", "provider"]
        assert result["ok"] and result["inventory_generation_promotion"]["native_proof_written"] is False
    else:
        assert not result["ok"] and not result["applied"]
        if case in {"fixed_after_stage", "fixed_nonstaged", "fixed_before_fallback"}:
            for reported in (result, terminals[0]):
                assert reported["reconcile_pending"] is False
                assert reported["recovery_pending"] is (case == "fixed_after_stage")
        else:
            assert result["reconcile_pending"] is True
        assert result["outcome"] == "partial" and result["runtime_outcome"] == "unverified"
        assert "provider" not in calls and logs[0]["level"] == "warning"
        if case in {"select_logical", "stale_handoff", "scope", "empty"}:
            assert not calls
        elif case in {"fixed_after_stage", "fixed_nonstaged"}:
            assert calls == ["stage", "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"]
        elif case == "fixed_before_fallback":
            assert calls == ["stage"] and result["stage"] == "selection_verification"
            assert result["status"] == "failed"
        elif case in {"wrong_revision", "skipped"}:
            assert calls == ["stage"]
        elif case in {"callback_changed", "proof_changed", "marker_gone", "pending_again", "provider_changed",
                      "guard_busy", "unclosed"}:
            assert calls == ["stage", "verify", "capture", "promoted"]
        else:
            assert calls == ["stage", "verify", "capture"]
    if case not in {"marker_gone", "pending_again", "proof_changed", "empty"}:
        assert _stored_generation_marker() == before
    if case in {"pending_again", "proof_changed"}:
        assert _stored_generation_marker()["native_proof"] == {"other": True}



def _claim_optional_verified_generation() -> tuple[dict, object]:
    _seed_inventory("synthetic-optional-publication")
    with db_session() as connection:
        subscription._write_subscription_inventory_candidate(connection)
        digest, count = subscription._subscription_inventory_digest(connection)
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps({
                "schema": 1, "status": "verified", "candidate_digest": digest,
                "candidate_revision": 1, "verified_digest": digest, "verified_revision": 1,
                "reason": None, "inventory_count": count,
            }, sort_keys=True, separators=(",", ":")),
             subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    with xray_writer_guard():
        admission = subscription._claim_subscription_inventory_admission(
            allow_verified_publication=True,
        )
    assert admission is not None
    assert admission.optional_verified_publication is True
    assert admission.requires_native_proof_refresh is False
    return subscription.get_subscription_native_generation_state(), admission


def _stored_generation_marker() -> dict:
    with db_session() as connection:
        return json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])


def test_optional_verified_promotion_succeeds_without_mihomo_receipt_or_proof_write(monkeypatch) -> None:
    from fwrouter_api.services import mihomo_reconcile_fingerprint

    state, admission = _claim_optional_verified_generation()
    before = _stored_generation_marker()
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state='disabled', lifecycle_mode='none' WHERE module_name='xray'",
        )
    monkeypatch.setattr(
        mihomo_reconcile_fingerprint, "current_mihomo_input_fingerprint",
        lambda *_args: {"hash": "a" * 64},
    )
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_udp_policy_receipt_matches", lambda: False)
    monkeypatch.setattr(
        "fwrouter_api.services.native_proof.capture_native_generation_proof",
        lambda **_kwargs: pytest.fail("missing Mihomo receipt must stop before proof capture"),
    )

    with xray_writer_guard():
        result = subscription._promote_subscription_inventory_generation(admission)

    assert result == {
        "ok": True, "digest": state["candidate_digest"], "revision": state["candidate_revision"],
        "already_promoted": True, "native_proof_written": False,
    }
    assert _stored_generation_marker() == before


def test_optional_capture_failure_does_not_erase_exact_generation_proof(monkeypatch) -> None:
    from fwrouter_api.services import mihomo_reconcile_fingerprint

    state, admission = _claim_optional_verified_generation()
    # Model a strict owner attaching evidence after the optional capability was issued.
    late_proof = {"fixture": "strict-owner-proof", "generation_revision": state["candidate_revision"]}
    with db_session() as connection:
        marker = _stored_generation_marker()
        marker["native_proof"] = late_proof
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    before = _stored_generation_marker()
    monkeypatch.setattr(
        mihomo_reconcile_fingerprint, "current_mihomo_input_fingerprint",
        lambda *_args: {"hash": "b" * 64},
    )
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_udp_policy_receipt_matches", lambda: True)
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_input_unchanged", lambda _value: True)
    monkeypatch.setattr(
        "fwrouter_api.services.native_proof.capture_native_generation_proof",
        lambda **_kwargs: {"status": "INCOMPLETE", "reason": "native_readback_unavailable"},
    )

    with xray_writer_guard():
        result = subscription._promote_subscription_inventory_generation(admission)

    assert result["ok"] is True
    assert result["native_proof_written"] is False
    assert _stored_generation_marker() == before
    assert _stored_generation_marker()["native_proof"] == late_proof


def test_optional_verified_capability_rejects_changed_generation(monkeypatch) -> None:
    from fwrouter_api.services import mihomo_reconcile_fingerprint

    state, admission = _claim_optional_verified_generation()
    with db_session() as connection:
        marker = _stored_generation_marker()
        marker["candidate_revision"] += 1
        marker["verified_revision"] += 1
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    before = _stored_generation_marker()
    monkeypatch.setattr(
        mihomo_reconcile_fingerprint, "current_mihomo_input_fingerprint",
        lambda *_args: {"hash": "c" * 64},
    )
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_udp_policy_receipt_matches", lambda: False)

    with xray_writer_guard():
        result = subscription._promote_subscription_inventory_generation(admission)

    assert result == {"ok": False, "reason": "inventory_generation_stale", "last_good_retained": True}
    assert _stored_generation_marker() == before
    assert state["candidate_revision"] + 1 == before["candidate_revision"]


def test_source_removal_invalidates_verified_inventory() -> None:
    server = SubscriptionServer(
        server_id="synthetic-removed",
        server_name="Synthetic removed",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="synthetic-identity-removed",
        parser_format="fixture",
        source_format="test",
        runtime_name="synthetic-removed",
    )
    source = "http://127.0.0.1:9/synthetic"
    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    with db_session() as connection:
        marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
        marker.update({
            "status": "verified",
            "verified_digest": marker["candidate_digest"],
            "verified_revision": marker["candidate_revision"],
            "reason": None,
        })
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )

    subscription._upsert_subscription_servers([], servers_by_url={source: []})

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_digest"] != marker["candidate_digest"]
    assert state["verified_digest"] == marker["candidate_digest"]
    assert subscription._subscription_inventory_generation_gate()["ok"] is False


@pytest.mark.parametrize("marker_updates", [
    {"status": "unknown"},
    {"status": "verified", "verified_revision": True},
    {"status": "verified", "verified_revision": 2},
    {"status": "verified", "verified_digest": "not-a-sha256"},
    {"status": "verified", "verified_revision": None},
])
def test_inventory_write_does_not_retrust_malformed_prior_proof(marker_updates: dict) -> None:
    _seed_inventory("synthetic-malformed-marker")
    with db_session() as connection:
        current_digest, _ = subscription._subscription_inventory_digest(connection)
        marker = {
            "schema": 1,
            "status": "verified",
            "candidate_digest": current_digest,
            "candidate_revision": 1,
            "verified_digest": current_digest,
            "verified_revision": 1,
        }
        marker.update(marker_updates)
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps(marker)),
        )
        subscription._write_subscription_inventory_candidate(connection)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_revision"] == 2
    assert state["verified_digest"] is None
    assert state["verified_revision"] is None


def test_inventory_write_fails_closed_when_revision_high_water_is_unusable() -> None:
    _seed_inventory("synthetic-invalid-revision-counter")
    with db_session() as connection:
        current_digest, _ = subscription._subscription_inventory_digest(connection)
        marker = {
            "schema": 1,
            "status": "pending",
            "candidate_digest": current_digest,
            "candidate_revision": True,
            "verified_digest": None,
            "verified_revision": None,
        }
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps(marker)),
        )
        subscription._write_subscription_inventory_candidate(connection)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "unknown"
    assert state["candidate_revision"] is None
    assert state["verified_digest"] is None
    assert subscription._subscription_inventory_generation_gate()["ok"] is False


def test_inventory_write_preserves_valid_historical_generation_a_while_b_is_pending() -> None:
    _seed_inventory("synthetic-historical-generation")
    with db_session() as connection:
        digest_a, _ = subscription._subscription_inventory_digest(connection)
        marker_a = {
            "schema": 1,
            "status": "verified",
            "candidate_digest": digest_a,
            "candidate_revision": 4,
            "verified_digest": digest_a,
            "verified_revision": 4,
            "reason": None,
        }
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps(marker_a)),
        )
        connection.execute(
            "UPDATE servers SET server_name='synthetic generation B' WHERE server_id=?",
            ("synthetic-historical-generation",),
        )
        subscription._write_subscription_inventory_candidate(connection)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_digest"] != digest_a
    assert state["candidate_revision"] == 5
    assert state["verified_digest"] == digest_a
    assert state["verified_revision"] == 4


def test_malformed_status_advances_revision_and_fences_previous_admission() -> None:
    _seed_inventory("synthetic-stale-admission-after-corruption")
    with db_session() as connection:
        digest, _ = subscription._subscription_inventory_digest(connection)
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps({
                "schema": 1,
                "status": "pending",
                "candidate_digest": digest,
                "candidate_revision": 7,
                "verified_digest": None,
                "verified_revision": None,
            })),
        )
    with xray_writer_guard():
        stale_admission = subscription._claim_subscription_inventory_admission()
    assert stale_admission is not None

    with db_session() as connection:
        marker = json.loads(connection.execute(
            "SELECT value_json FROM settings WHERE key=?",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,),
        ).fetchone()["value_json"])
        marker["status"] = "unknown"
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
        subscription._write_subscription_inventory_candidate(connection)

    state = subscription.get_subscription_native_generation_state()
    assert state["status"] == "pending"
    assert state["candidate_digest"] == stale_admission.digest
    assert state["candidate_revision"] == stale_admission.revision + 1
    assert subscription._subscription_inventory_generation_gate(stale_admission)["ok"] is False

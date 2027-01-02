from __future__ import annotations

import sqlite3

import pytest

from fwrouter_api.adapters.provider_base import ProviderError, RequestBudget
from fwrouter_api.db.provider_managed import (
    ensure_schema,
    get_binding,
    list_members,
    record_discovery,
    record_config,
    save_binding,
)
from fwrouter_api.services.provider_adapters import ProviderRegistry


def test_binding_storage_retains_member_history_and_drops_credential_material() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    ensure_schema(conn)
    binding = save_binding(conn, "subscription-a", "example", 309293,
                           "logical-server-a", "hysteria2", True)
    assert binding["enabled"] == 1
    record_discovery(conn, "subscription-a", 1, 26, "hysteria2", [
        {"server_id": 1456, "location_id": 26, "protocol": "hysteria2", "ip": "192.0.2.4", "available_slots": 7},
        {"server_id": 2310, "location_id": 26, "protocol": "hysteria2", "ip": "192.0.2.5", "available_slots": 8},
    ], observed_at=10)
    record_discovery(conn, "subscription-a", 2, 26, "hysteria2", [
        {"server_id": 2310, "location_id": 26, "protocol": "hysteria2", "ip": "192.0.2.5", "available_slots": 6},
    ], observed_at=20)
    record_config(conn, "subscription-a", 1, {
        "server_id": 2310, "location_id": 26, "protocol": "hysteria2",
        "connection_url": "must-not-persist",
    }, observed_at=21)
    members = list_members(conn, "subscription-a")
    assert len(members) == 2
    assert {row["provider_member_id"]: row["advertised"] for row in members} == {"1456": 0, "2310": 1}
    evidence = conn.execute("SELECT safe_json FROM provider_evidence").fetchone()[0]
    assert "must-not-persist" not in evidence
    assert get_binding(conn, "subscription-a")["current_member_id"] == "2310"


def test_config_evidence_tracks_nonadvertised_current_and_partial_identity() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    ensure_schema(conn)
    save_binding(conn, "subscription-current", "example", 309293,
                 "logical-current", "hysteria2", True)
    record_config(conn, "subscription-current", 1,
                  {"server_id": 777, "location_id": 26, "protocol": "hysteria2"}, observed_at=10)
    record_config(conn, "subscription-current", 1,
                  {"connection_url": "discarded"}, observed_at=11, outcome="partial")
    member = list_members(conn, "subscription-current")[0]
    binding = get_binding(conn, "subscription-current")
    assert member["provider_member_id"] == "777"
    assert member["advertised"] == 0
    assert binding["current_member_id"] == "777"
    assert binding["current_location_id"] == "26"
    assert binding["last_outcome"] == "partial"


def test_multiple_enabled_bindings_are_source_scoped_and_revision_checked() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    save_binding(conn, "a", "example", 1, "logical-a", "hysteria2", True)
    save_binding(conn, "b", "example", 2, "logical-b", "hysteria2", True)
    assert get_binding(conn, "a")["enabled"] == get_binding(conn, "b")["enabled"] == 1
    with pytest.raises(RuntimeError, match="REVISION_CONFLICT"):
        save_binding(conn, "a", "example", 1, "logical-a", "hysteria2", True, expected_revision=99)


def test_provider_registry_is_explicit() -> None:
    registry = ProviderRegistry()
    assert registry.ids() == ()
    with pytest.raises(LookupError):
        registry.get("example")


def test_subscription_projection_without_a_provider_catalog(monkeypatch, tmp_path) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import initialize_database
    from fwrouter_api.routes.subscription import _redact_subscription_state
    from fwrouter_api.services import provider_adapters, provider_managed

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(provider_adapters, "_DEFINITIONS", ())
    monkeypatch.setattr(provider_managed, "DEFAULT_PROVIDER_ID", None)

    state = _redact_subscription_state({"status": "idle"})
    projection = state["provider_managed"]
    assert projection["providers"] == []
    assert projection["default_provider_id"] is None
    assert projection["metrics_by_provider"] == {}
    assert projection["metrics"] == {"available": False}


def test_request_budget_caps_calls_and_deadline() -> None:
    budget = RequestBudget(max_requests=1, deadline_seconds=10)
    budget.started_at = 100
    budget.consume(now=100)
    with pytest.raises(ProviderError, match="BUDGET_EXHAUSTED"):
        budget.consume(now=101)
    expired = RequestBudget(max_requests=2, deadline_seconds=0.5)
    expired.started_at = 10
    expired.consume(now=10)
    with pytest.raises(ProviderError, match="BUDGET_EXHAUSTED"):
        expired.consume(now=10.5)

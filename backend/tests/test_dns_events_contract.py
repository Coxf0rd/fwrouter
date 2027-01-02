from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fwrouter_api.adapters.dns_events_contract import (
    DnsEventsAdapterError,
    decode_dns_event_batch,
    decode_dns_events_json,
    normalize_domain,
)


def _event(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "event_id": "evt-1",
        "subject_id": "client:abc123",
        "domain": "Example.COM.",
        "observed_at": "2026-12-26T00:00:00Z",
        "queries": 2,
    }
    value.update(overrides)
    return value


def test_dns_event_contract_normalizes_domains_and_timestamps() -> None:
    source, epoch, events = decode_dns_event_batch(
        {
            "dns_events_schema_version": 1,
            "dns_events_source": "fw_metrics",
            "dns_events_epoch": "boot-1",
            "dns_events": [_event()],
        }
    )
    assert (source, epoch) == ("fw_metrics", "boot-1")
    assert events[0]["domain"] == "example.com"
    assert events[0]["observed_at"] == "2026-12-26T00:00:00+00:00"
    assert normalize_domain("xn--e1afmkfd.xn--p1ai.") == "xn--e1afmkfd.xn--p1ai"


def test_measured_bytes_require_measured_attribution() -> None:
    with pytest.raises(DnsEventsAdapterError, match="measured attribution"):
        decode_dns_event_batch(
            {
                "dns_events_schema_version": 1,
                "dns_events_source": "fw_metrics",
                "dns_events_epoch": "boot-1",
                "dns_events": [_event(traffic_bytes=10, traffic_attribution="inferred")],
            }
        )


def test_dns_event_contract_rejects_duplicate_fields_and_ip_domains() -> None:
    with pytest.raises(DnsEventsAdapterError) as duplicate:
        decode_dns_events_json(
            b'{"dns_events_schema_version":1,"dns_events_schema_version":1}'
        )
    assert duplicate.value.code == "DNS_EVENTS_DUPLICATE_FIELD"

    with pytest.raises(DnsEventsAdapterError, match="must be a name"):
        normalize_domain("192.0.2.1")


def test_dns_timestamp_requires_explicit_timezone() -> None:
    with pytest.raises(DnsEventsAdapterError, match="timezone"):
        decode_dns_event_batch(
            {
                "dns_events_schema_version": 1,
                "dns_events_source": "fw_metrics",
                "dns_events_epoch": "boot-1",
                "dns_events": [_event(observed_at="2026-12-26T00:00:00")],
            }
        )
    from fwrouter_api.adapters.dns_events_contract import normalize_timestamp

    assert normalize_timestamp("2026-12-26T07:00:00+07:00") == "2026-12-26T00:00:00+00:00"


def _observer():
    return {
        "connection_id": "dns-one", "system_id": "dns-one", "label": "DNS",
        "connection_type": "external_network_source", "runtime_type": "fw_metrics",
        "location": "docker", "integration_mode": "http_poll", "refresh_mode": "interval",
        "collector_config": {"url": "http://127.0.0.1:9393", "dns_events_source": True},
    }


def test_observer_contract_is_separate_from_accounting():
    from fwrouter_api.services.adapter_catalog import discover_adapter_registry
    from fwrouter_api.services.ui_display_settings import preview_custom_external_connection
    from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

    discover_adapter_registry().select("dns_events", "fw_metrics", requires=("events",))
    draft = _observer()
    preview = preview_custom_external_connection(draft)
    assert preview["validation"]["ok"]
    assert preview["contract"]["role"] == "dns_observer"
    assert preview["contract"]["operations"] == ["dns_events"]
    assert not preview["contract"]["delivery"]["collector_applies_traffic"]
    for change in ({"apply_traffic": True}, {"accounting_source": True},
                   {"url": "http://example.test"}, {"url": "http://127.0.0.1/stats"},
                   {"payload_adapter": "standard"}, {"dns_events_source": "yes"}):
        with pytest.raises(ExternalConnectionValidationError):
            preview_custom_external_connection({**draft, "collector_config": {**draft["collector_config"], **change}})


def test_dns_poll_to_readonly_client_ranking(monkeypatch, tmp_path):
    import json
    from datetime import timedelta
    from fastapi.testclient import TestClient
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.main import create_app
    from fwrouter_api.routes import ui_next
    from fwrouter_api.services import dns_events, external_collectors
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
    from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError
    from fwrouter_api.services.ui_state_inventory import InventorySnapshot

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (subject_id, subject_type, stable_key, desired_mode, is_active)
               VALUES (?, 'lan', ?, 'global', 1)""", [("lan-a", "one"), ("lan-b", "two")])
    draft = _observer()
    upsert_external_connection_record(draft)
    with pytest.raises(ExternalConnectionValidationError):
        upsert_external_connection_record({**draft, "connection_id": "other", "system_id": "other"})
    now = datetime.now(UTC)
    stamp = (now - timedelta(minutes=1)).isoformat()
    def event(key, domain, **extra):
        return _event(event_id=key, domain=domain, subject_id="lan-a", observed_at=stamp, **extra)
    measured = {"traffic_bytes": 0, "traffic_attribution": "measured"}
    payload = {
        "dns_events_schema_version": 1, "dns_events_source": "fw_metrics", "dns_events_epoch": "v1",
        "sampled_at": now.isoformat(), "source_complete": True, "status": "ok",
        "dns_events": [
            event("1", "Zero.test.", **measured), event("2", "Mixed.test", queries=5),
            event("3", "mixed.test", **measured),
            _event(event_id="5", domain="backfill.test", subject_id="lan-a",
                   observed_at=(now - timedelta(weeks=2)).isoformat()),
            _event(event_id="4", domain="other.test", subject_id="lan-b", observed_at=stamp, queries=11),
        ],
    }
    def read(url, *, timeout, limit):
        assert url == "http://127.0.0.1:9393/api/v1/dns/events"
        assert timeout == 5 and limit == 2 * 1024 * 1024
        return json.dumps(payload).encode()
    monkeypatch.setattr(external_collectors, "read_json_bytes", read)
    def poll(dry=False):
        return external_collectors.run_external_connection_collector("dns-one", dry_run=dry)
    assert poll(True)["dns_events"]["accepted"] == 5
    path = dns_events.dns_event_path()
    assert not path.exists()
    assert poll()["dns_events"]["accepted"] == 5
    original = path.read_bytes()
    assert poll()["dns_events"] == {"accepted": 0, "skipped": 5}
    payload["dns_events"][0]["queries"] = 99
    assert poll()["adapter_error_code"] == "DNS_EVENTS_CONFLICT"
    for field, value in (("source_complete", False), ("dns_events_source", "unknown"),
                         ("sampled_at", (now - timedelta(hours=1)).isoformat())):
        previous = payload[field]
        payload[field] = value
        assert not poll()["ok"]
        payload[field] = previous
    assert path.read_bytes() == original
    monkeypatch.setattr(ui_next, "read_ui_settings_inventory_snapshot", lambda **kw: InventorySnapshot(
        [{"subject_id": "lan-a", "alias": "Alice"}, {"subject_id": "lan-b", "alias": "Bob"}], complete=True))
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    client = TestClient(create_app(enable_startup_tasks=False))
    root = "/api/v2/ui-next/api"
    opaque = ui_next._opaque_id("client", "lan-a")
    profile = f"{root}/client/{opaque}"
    assert client.get(profile).json()["data"]["dnsAvailable"]
    url = profile + "/traffic"
    for endpoint in (url, root + "/traffic/domains"):
        for site in ("same-site", "cross-site"):
            denied = client.get(endpoint, headers={"Sec-Fetch-Site": site})
            assert denied.status_code == 403 and denied.headers["cache-control"] == "no-store"
            assert "zero.test" not in denied.text and "lan-a" not in denied.text
        assert client.get(endpoint, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.get(f"{root}/client/lan-a/traffic").status_code == 404
    assert client.get(url + "?weeks=1&weeks=2").status_code == 422
    assert client.get(url + "?limit=0").status_code == 422
    response = client.get(url + "?sort=traffic_bytes&direction=asc")
    assert response.status_code == 200 and "lan-a" not in response.text and "other.test" not in response.text
    data = response.json()["data"]["dns"]
    assert response.headers["cache-control"] == "no-store"
    assert data["coverageLimited"] is True
    assert data["trafficAttribution"] == "unavailable"
    zero, mixed = data["items"]
    assert zero["trafficBytes"] == 0 and zero["trafficAttribution"] == "measured"
    assert mixed["queries"] == 7 and "trafficBytes" not in mixed
    page = client.get(root + "/traffic/domains?limit=1").json()["data"]
    assert not page["complete"] and page["dns"]["truncated"]
    assert page["dns"]["items"][0]["clientId"] == ui_next._opaque_id("client", "lan-b")
    assert "clientName" not in zero
    for direction, name in (("asc", "Alice"), ("desc", "Bob")):
        result = client.get(root + "/traffic/domains?limit=1&sort=client&direction=" + direction)
        assert result.json()["data"]["dns"]["items"][0]["clientName"] == name
        assert "lan-a" not in result.text and "lan-b" not in result.text
    # A quiet feed after a gap must not claim continuous history.
    from fwrouter_api.services.external_connections_registry import get_external_connection
    current = get_external_connection("dns-one")
    resumed = now + timedelta(seconds=181)
    dns_events.ingest_dns_events({**payload, "sampled_at": resumed.isoformat(), "dns_events": []},
                                 system=current, expected_source="fw_metrics", dry_run=False, now=resumed)
    assert dns_events._snapshot(path)[0]["clipped_at"] == resumed.isoformat()
    original = path.read_bytes()
    draft["collector_config"]["url"] = "http://127.0.0.1:9394"
    upsert_external_connection_record(draft)
    assert client.get(url).status_code == 503
    expired = now + timedelta(weeks=13)
    assert dns_events.cleanup_dns_history(dry_run=True, now=expired)["candidates_count"] == 5
    assert path.read_bytes() == original
    assert dns_events.cleanup_dns_history(dry_run=False, now=expired)["deleted_count"] == 5
    assert b"zero.test" not in path.read_bytes()
    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM traffic_counter_snapshots").fetchone()[0] == 0


def test_measured_flow_does_not_invent_queries_or_duplicate_attribution(monkeypatch):
    from datetime import timedelta
    from fwrouter_api.services import dns_events

    now = datetime.now(UTC)
    stamp = (now - timedelta(seconds=3)).isoformat()
    def flow(key, size, domain="Example.test"):
        return _event(event_id=key, kind="flow", observed_at=stamp, domain=domain, queries=0,
                      traffic_attribution="measured", traffic_bytes=size, domain_attribution="verified")
    batch = {"dns_events_schema_version": 1, "dns_events_source": "fw_metrics", "dns_events_epoch": "v1"}
    for bad in (flow("bad", None), {**flow("bad", 10), "queries": 1}, _event(queries=0)):
        with pytest.raises(DnsEventsAdapterError):
            decode_dns_event_batch({**batch, "dns_events": [bad]})
    _, _, rows = decode_dns_event_batch({**batch, "dns_events": [
        _event(domain="example.test", observed_at=stamp, traffic_attribution="measured", traffic_bytes=999),
        _event(domain="example.test", event_id="other", observed_at=stamp),
        flow("1", 15), flow("2", 6), flow("3", 9, "no-query.test"),
    ]})
    monkeypatch.setattr(dns_events, "_snapshot", lambda *_: ({"sampled_at": stamp, "first_sample": stamp}, rows))
    monkeypatch.setattr(dns_events, "collection_identity", lambda _: "observer")
    result = dns_events.domain_report(system={}, clients={"client:abc123": "opaque"},
                                      client_id="opaque", sort="traffic_bytes", now=now)
    assert result["dns"]["hasObservedFlows"]
    assert [(r["domain"], r["queries"], r["trafficBytes"]) for r in result["dns"]["items"]] == [
        ("example.test", 4, 21), ("no-query.test", 0, 9)]


def test_unverified_flow_is_scoped_to_client_and_never_uses_sni(monkeypatch, tmp_path):
    import json
    from datetime import timedelta
    from fwrouter_api.services import dns_events

    now = datetime.now(UTC)
    stamp = (now - timedelta(seconds=1)).isoformat()
    header = {"version": 1, "identity": "observer", "first_sample": stamp, "sampled_at": stamp}
    common = dict(source="fw_metrics", source_epoch="boot", observed_at=stamp, kind="flow", queries=0,
                  traffic_attribution="measured", domain="cloudflare-ech.com")
    rows = [_event(**common, event_id="a", traffic_bytes=12), _event(**common, event_id="b", traffic_bytes=4),
            _event(**common, event_id="c", traffic_bytes=60, subject_id="other"),
            _event(event_id="dns", subject_id="client:abc123", source="fw_metrics", source_epoch="boot",
                   observed_at=stamp, domain="example.test", traffic_attribution="unavailable")]
    path = tmp_path / "events"
    path.write_text("".join(json.dumps(item) + "\n" for item in [header, *rows]))
    monkeypatch.setattr(dns_events, "dns_event_path", lambda: path)
    monkeypatch.setattr(dns_events, "collection_identity", lambda _: "observer")
    for direction in ("asc", "desc"):
        result = dns_events.domain_report(system={}, clients={"client:abc123": "opaque", "other": "hidden"},
                                          client_id="opaque", sort="domain", direction=direction, now=now)
        dns = result["dns"]
        assert dns["hasUnattributedFlows"] and dns["trafficAttribution"] == "unavailable"
        query, flow = dns["items"]
        assert "trafficBytes" not in query and query["domain"] == "example.test"
        assert flow["domain"] is None and flow["trafficBytes"] == 16 and flow["queries"] == 0
        assert "cloudflare-ech.com" not in json.dumps(result) and "hidden" not in json.dumps(result)


def test_dns_observer_default_fits_window_and_preserves_explicit_interval():
    from fwrouter_api.services.ui_display_settings_common import _normalize_external_collector_config

    config = _observer()["collector_config"]
    for settings, expected in ((config, 60), ({**config, "interval_seconds": 90}, 90)):
        assert _normalize_external_collector_config(
            settings, integration_mode="http_poll", refresh_mode="interval")["interval_seconds"] == expected

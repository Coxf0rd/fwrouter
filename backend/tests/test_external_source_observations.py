from __future__ import annotations

from fwrouter_api.services.external_source_observations import (
    external_source_observations_from_payload,
    resolve_unscoped_subject_observation,
)


def test_external_source_observations_map_provider_local_identity_and_peers() -> None:
    payload = {
        "Self": {
            "ID": "15",
            "HostName": "minis",
            "DNSName": "minisk.vpn.example",
            "TailscaleIPs": ["100.64.0.12"],
            "Online": True,
        },
        "Peer": {
            "18": {
                "ID": "18",
                "HostName": "peer-18",
                "DNSName": "peer-18.vpn.example",
                "TailscaleIPs": ["100.64.0.18"],
                "Online": True,
            },
            "30": {
                "ID": "30",
                "HostName": "peer-30",
                "DNSName": "peer-30.vpn.example",
                "TailscaleIPs": ["100.64.0.30"],
                "Online": False,
            },
        },
    }

    observations = external_source_observations_from_payload(
        "tailscale",
        payload,
        observed_at="2026-09-05T13:00:00Z",
    )

    assert observations["local_identities"][0]["external_id"] == "15"
    assert observations["local_identities"][0]["is_local_identity"] is True
    assert observations["local_identities"][0]["subject_id"] is None
    assert observations["by_subject_id"]["tailscale-node:18"]["presence"] == "online"
    assert observations["by_subject_id"]["tailscale-node:30"]["presence"] == "offline"


def test_external_online_presence_requires_a_boolean_field() -> None:
    cases = [
        ({"Online": True}, "online"),
        ({"Online": False}, "offline"),
        ({}, "unknown"),
        ({"Online": None}, "unknown"),
        ({"Online": "false"}, "unknown"),
    ]
    for status, expected in cases:
        payload = {"Peer": {"18": {"ID": "18", "HostName": "peer-18", **status}}}
        observation = external_source_observations_from_payload(
            "tailscale", payload, observed_at="2026-09-05T13:00:00Z"
        )["by_subject_id"]["tailscale-node:18"]
        assert observation["presence"] == expected


def test_external_source_observations_reject_non_successful_envelopes_with_rows() -> None:
    payload = {
        "Self": {"ID": "15", "HostName": "fixture-local", "Online": True},
        "Peer": {"18": {"ID": "18", "HostName": "fixture-peer", "Online": True}},
    }
    observed_at = "2026-09-05T13:00:00Z"
    connection_id = "fixture-connection"

    legacy = external_source_observations_from_payload(
        "tailscale", payload, connection_id=connection_id, observed_at=observed_at
    )
    assert legacy["ok"] is True
    assert legacy["local_identities"][0]["external_id"] == "15"
    assert legacy["by_subject_id"]["tailscale-node:18"]["presence"] == "online"
    assert external_source_observations_from_payload(
        "tailscale", {**payload, "ok": True}, connection_id=connection_id, observed_at=observed_at
    ) == legacy

    for raw_ok in (False, None, 1, "true"):
        result = external_source_observations_from_payload(
            "tailscale", {**payload, "ok": raw_ok}, connection_id=connection_id, observed_at=observed_at
        )
        assert result["ok"] is False
        assert result["error_code"] == "EXTERNAL_SOURCE_PROBE_FAILED"
        assert result["provider"] == "tailscale"
        assert result["provider_connection_id"] == connection_id
        assert result["observed_at"] == observed_at
        assert result["items"] == []
        assert result["local_identities"] == []
        assert result["by_subject_id"] == {}


def test_duplicate_peer_observation_is_unconfirmed_without_losing_valid_neighbors() -> None:
    online = {"ID": "18", "Online": True}
    offline = {"ID": " 18 ", "Online": False}
    neighbor = {"ID": "30", "Online": True}
    for duplicates, status in (
        ((online, offline), {}),
        ((offline, online), {"ok": True}),
        ((online, offline, online), {"ok": True}),
    ):
        state = external_source_observations_from_payload(
            "tailscale",
            {
                **status,
                "Self": {"ID": "15", "Online": True},
                "Peer": {f"peer-{i}": item for i, item in enumerate((*duplicates, neighbor))},
            },
            observed_at="2026-09-05T13:00:00Z",
        )

        assert state["ok"] is True
        assert set(state["by_subject_id"]) == {"tailscale-node:18", "tailscale-node:30"}
        assert state["by_subject_id"]["tailscale-node:18"] is None
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:18", None, state) == (
            None, "unconfirmed",
        )

        matched, resolution = resolve_unscoped_subject_observation("tailscale", "tailscale-node:30", None, state)
        assert resolution == "matched"
        assert matched is not None and matched["presence"] == "online"
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:99", None, state) == (
            None, "missing",
        )

        local, = state["local_identities"]
        assert local["external_id"] == "15"
        assert local["is_local_identity"] is True
        assert local["subject_id"] is None
        assert [item["external_id"] for item in state["items"]] == ["15", *["18"] * len(duplicates), "30"]


def test_external_source_absence_requires_a_complete_peer_collection() -> None:
    present = {"ID": "18", "HostName": "fixture-peer", "Online": True}
    local = {"ID": "15", "HostName": "fixture-local", "Online": True}
    observed_at = "2026-09-05T13:00:00Z"

    for payload in (
        {}, {"Peer": None}, {"Peer": "invalid"}, {"Self": local}, {"Peer": "invalid", "Peers": []},
    ):
        state = external_source_observations_from_payload(
            "tailscale", payload, observed_at=observed_at
        )
        assert state["ok"] is True
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:99", None, state) == (
            None, "unconfirmed",
        )

    for payload in (
        {"Peer": {}},
        {"Peer": []},
        {"Peer": {"18": present}},
        {"Peers": [present]},
        {"Peer": {}, "Peers": [present]},
        {"Peer": [present], "complete": True, "partial": False, "has_more": False, "truncated": False},
    ):
        state = external_source_observations_from_payload(
            "tailscale", payload, observed_at=observed_at
        )
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:99", None, state) == (
            None, "missing",
        )
        if "Peer" in payload and "Peers" in payload:
            assert state["by_subject_id"] == {}

    for payload in (
        {"Peer": {"18": present, "invalid": "invalid"}},
        {"Peer": [present, {"HostName": "unkeyable"}]},
        {"Peer": [present, {"ID": {"unexpected": True}}]},
        {"Peer": [present], "complete": False},
        {"Peer": [present], "partial": True},
        {"Peer": [present], "has_more": True},
        {"Peer": [present], "truncated": True},
        {"Peer": [present], "complete": None},
        {"Peer": [present], "truncated": "true"},
        {"Peer": [present], "partial": 0},
        {"Peer": None, "Peers": [present]},
    ):
        state = external_source_observations_from_payload(
            "tailscale", {**payload, "Self": local}, observed_at=observed_at
        )
        assert state["ok"] is True
        assert state["local_identities"][0]["external_id"] == "15"
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:18", None, state) == (
            state["by_subject_id"]["tailscale-node:18"], "matched",
        )
        assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:99", None, state) == (
            None, "unconfirmed",
        )

    legacy_state = {"ok": True, "by_subject_id": {}}
    assert resolve_unscoped_subject_observation("tailscale", "tailscale-node:99", None, legacy_state) == (
        None, "unconfirmed",
    )

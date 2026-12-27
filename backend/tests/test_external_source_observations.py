from __future__ import annotations

from fwrouter_api.services import external_source_observations as source_observations
from fwrouter_api.services.external_source_observations import external_source_observations_from_payload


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


def test_unscoped_absence_requires_a_complete_peer_collection(monkeypatch) -> None:
    mapping = {
        "self_field": "local",
        "self_identity_fields": ("key",),
        "peer_collection_fields": ("peers",),
        "peer_identity_fields": ("key",),
        "peer_name_fields": ("name",),
        "legacy_subject_id_template": "synthetic:{external_id}",
    }
    monkeypatch.setattr(source_observations, "_provider_contract", lambda _provider: {"status_mapping": mapping})
    def normalize(payload):
        return external_source_observations_from_payload("synthetic", payload, observed_at="2026-09-05T13:00:00Z")

    present = {"key": "available", "online": True}
    inputs = [
        ({"peers": []}, True, False),
        ({"peers": {}}, True, False),
        ({"peers": {"one": present}}, True, True),
        ({}, False, False),
        ({"peers": None}, False, False),
        ({"peers": [present, "broken"]}, False, True),
        ({"peers": [present, {"name": "missing-identity"}]}, False, True),
        ({"peers": [present, present]}, False, False),
        ({"peers": [present], "complete": False}, False, True),
        ({"ok": True, "peers": [present], "partial": True}, False, True),
        ({"peers": [present], "truncated": True}, False, True),
        ({"peers": [present], "has_more": True}, False, True),
        ({"peers": [present], "next_cursor": "unread"}, False, True),
    ]
    for payload, complete, has_match in inputs:
        state = normalize(payload)
        assert state["ok"] is True and state["complete"] is complete
        assert source_observations.resolve_unscoped_subject_observation(
            "synthetic", "synthetic:unseen", None, state,
        ) == (None, "missing" if complete else "unconfirmed")
        observation, resolution = source_observations.resolve_unscoped_subject_observation(
            "synthetic", "synthetic:available", None, state,
        )
        if has_match:
            assert resolution == "matched" and observation["presence"] == "online"
        else:
            assert observation is None and resolution == ("missing" if complete else "unconfirmed")

    for bad_ok in (False, None, 1, "true"):
        failed = normalize({"ok": bad_ok, "peers": [present]})
        assert failed["ok"] is False and failed["complete"] is False
        assert failed["by_subject_id"] == {} and failed["items"] == []
        assert source_observations.resolve_unscoped_subject_observation(
            "synthetic", "synthetic:available", None, failed,
        ) == (None, "unavailable")

    local = {"key": "local", "online": True}
    conflict = {"key": "ambiguous", "online": True}
    mixed = normalize({
        "local": local,
        "peers": [conflict, {**conflict, "online": False}, present, conflict],
    })
    assert mixed["ok"] is True and mixed["complete"] is False
    assert {item["external_id"] for item in mixed["items"]} == {"local", "available"}
    assert [item["external_id"] for item in mixed["local_identities"]] == ["local"]
    assert set(mixed["by_subject_id"]) == {"synthetic:available"}
    assert source_observations.resolve_unscoped_subject_observation(
        "synthetic", "synthetic:ambiguous", None, mixed,
    ) == (None, "unconfirmed")
    neighbor, resolution = source_observations.resolve_unscoped_subject_observation(
        "synthetic", "synthetic:available", None, mixed,
    )
    assert resolution == "matched" and neighbor["presence"] == "online"


def test_split_observation_cache_separates_default_named_instance_and_probe_settings(monkeypatch):
    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    clear_live_probe_cache()
    calls = []

    def observe(provider, *, connection_id, collector_config):
        calls.append((connection_id, collector_config))
        return {"source": calls[-1]}

    monkeypatch.setattr(source_observations, "read_external_source_observations", observe)
    read = source_observations.cached_external_source_observations
    assert read("tailscale")["source"] == (None, None)
    assert read("tailscale", connection_id="default")["source"] == ("default", None)
    for value in ("home", "lab", "home"):
        config = {"extra_args": [value]}
        assert read("tailscale", connection_id="default", collector_config=config)["source"] == ("default", config)
    assert len(calls) == 4

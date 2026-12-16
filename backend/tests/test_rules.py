from __future__ import annotations
from _test_support import configure_test_state_dir as _configure_env

from pathlib import Path
import json

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.adapters.rules_sources import (
    RulesSourceAdapter,
    RulesSourceFetchError,
    RulesSourcePayload,
)
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.main import create_app
from fwrouter_api.services.jobs import create_job
from fwrouter_api.services.rules import (
    RULESET_BIG_DIRECT,
    RULESET_MANUAL,
    RULESET_STATIC_DIRECT,
    validate_value_list,
    validate_manual_rules,
    build_effective_rules_artifact,
    get_manual_rules_texts,
    get_rules_overview,
    run_rules_full_update,
)
from fwrouter_api.services.routing_manifest import build_dataplane_manifest_from_state
from fwrouter_api.services.rules_state_store import _default_rules_paths


GOOD_BIG_VPN_URL = (
    "git+https://github.com/1andrevich/Re-filter-lists.git"
    "?ref=main&path=community.lst&path=community_ips.lst"
)
AGGREGATE_BIG_VPN_URL = (
    "git+https://github.com/1andrevich/Re-filter-lists.git"
    "?ref=main&path=domains_all.lst&path=ipsum.lst"
)




def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    import fwrouter_api.services.dnsmasq as dnsmasq_service

    monkeypatch.setattr(
        "fwrouter_api.services.rules.run_apply_pipeline",
        lambda **kwargs: {
            "ok": True,
            "dataplane_capability": "nft_owned_table",
            "enforcement_level": "owned_table_ready",
            "traffic_enforcement_guaranteed": False,
            "supported_modes": {"direct": True, "vpn": True, "selective": True},
            "missing_runtime_requirements": [],
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.rules.reconcile_mihomo_runtime",
        lambda: {"ok": True, "stage": "reconcile"},
    )
    monkeypatch.setattr(
        dnsmasq_service,
        "reconcile_dnsmasq_rules",
        lambda: {"ok": True, "stage": "reconcile"},
    )


def test_rules_get_does_not_create_seed_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.routes.rules.build_runtime_enforcement_state",
        lambda: {
            "dataplane_capability": "nft_owned_table",
            "enforcement_level": "owned_table_missing",
            "traffic_enforcement_guaranteed": False,
        },
    )
    paths = _default_rules_paths()
    seed_keys = ("static_direct_path", "big_direct_path", "big_vpn_path")
    assert all(not paths[key].exists() for key in seed_keys)

    with TestClient(create_app(enable_startup_tasks=False)) as client:
        overview = client.get("/api/v2/rules")
        effective = client.get("/api/v2/rules/effective")

    assert overview.status_code == 200
    assert effective.status_code == 200
    assert all(not paths[key].exists() for key in seed_keys)


def test_manual_rules_api_forwards_request_actor_to_draft_service(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with TestClient(create_app(enable_startup_tasks=False)) as client:
        response = client.post(
            "/api/v2/rules/manual",
            json={"text": "VPN vpn.test\nDIRECT direct.test", "requested_by": "pytest:dns53"},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    validation = payload["data"]["rules"]["manual"]["draft_validation"]
    assert validation["valid"] is True
    assert validation["normalized_text"] == "VPN vpn.test\nDIRECT direct.test\n"
    with db_session() as connection:
        rows = connection.execute(
            "SELECT details_json FROM operational_logs ORDER BY created_at DESC"
        ).fetchall()
    events = [json.loads(row["details_json"] or "{}") for row in rows]
    draft_events = [event for event in events if event.get("event_code") == "rules.manual_draft_changed"]
    assert len(draft_events) == 1
    assert draft_events[0].get("actor") == "pytest:dns53"


def test_manual_draft_presence_and_validation_round_trip(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.routes.rules.build_runtime_enforcement_state", lambda: {})
    files = get_manual_rules_texts()
    files["active_path"].parent.mkdir(parents=True, exist_ok=True)
    active = "VPN active.example\n"
    files["active_path"].write_text(active, encoding="utf-8")
    assert files["draft_text"] == "" and files["draft_present"] is False

    with TestClient(create_app(enable_startup_tasks=False)) as client:
        def check_views(expected: str | None) -> None:
            for endpoint in ("/api/v2/rules", "/api/v2/rules/summary"):
                view = client.get(endpoint).json()["data"]["rules"]["manual"]
                assert view["draft_present"] is (expected is not None)
                assert view["draft_text"] == expected
                assert view["active_text"] == active
                assert view["draft_validation"] == validate_manual_rules(expected or "")

        check_views(None)
        assert not files["draft_path"].exists()
        for text in ("", "", "DIRECT test.example", "# comment\n", "invalid", ""):
            result = client.post("/api/v2/rules/manual", json={"text": text}).json()
            assert result["ok"] is (text != "invalid")
            if not result["ok"]:
                assert result["error"]["code"] == "RULES_VALIDATION_FAILED"
            manual = result["data"]["rules"]["manual"]
            assert manual["draft_present"] is True
            assert manual["draft_text"] == text
            assert manual["draft_validation"] == validate_manual_rules(text)
            assert files["draft_path"].read_text(encoding="utf-8") == text
            assert get_manual_rules_texts()["draft_text"] == text
            check_views(text)

    with db_session() as connection:
        rows = connection.execute("SELECT details_json FROM operational_logs").fetchall()
    logs = [json.loads(row["details_json"] or "{}") for row in rows]
    changes = [log for log in logs if log.get("event_code") == "rules.manual_draft_changed"]
    assert len(changes) == 5  # first empty save creates a draft; second is a no-op
    created = [log for log in changes if not log["previous_value"]["present"]]
    assert len(created) == 1 and created[0]["new_value"]["present"] is True
    assert created[0]["new_value"]["rule_count"] == 0
    assert "test.example" not in json.dumps(changes)


def test_manual_summary_uses_published_paths_without_loading_lists(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.rules_state_store import _rules_state_with_updates

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.routes.rules.build_runtime_enforcement_state", lambda: {})
    defaults = _default_rules_paths()
    draft, active, metadata = (tmp_path / name for name in ("draft.txt", "active.txt", "metadata.json"))
    draft.write_text("", encoding="utf-8")
    active.write_text("VPN selected.example\n", encoding="utf-8")
    metadata.write_text('{"versions":{"manual":"published"}}', encoding="utf-8")
    for key in ("manual_draft_path", "manual_active_path", "metadata_path"):
        defaults[key].parent.mkdir(parents=True, exist_ok=True)
        defaults[key].write_text("stale", encoding="utf-8")
    _rules_state_with_updates(
        manual_draft_path=str(draft),
        manual_active_path=str(active),
        metadata_path=str(metadata),
    )
    with TestClient(create_app(enable_startup_tasks=False)) as client:
        overview = client.get("/api/v2/rules").json()["data"]["rules"]
        # A summary must not read the large rule lists.
        monkeypatch.setattr("fwrouter_api.services.rules_state_readmodel.get_manual_rules_texts",
                            lambda **kwargs: pytest.fail("summary read all rules files"))
        summary = client.get("/api/v2/rules/summary").json()["data"]["rules"]
    assert summary["manual"]["draft_present"] is True
    assert summary["manual"]["draft_text"] == ""
    assert summary["manual"]["active_text"] == "VPN selected.example\n"
    assert summary["sources"]["last_effective"]["versions"] == {"manual": "published"}
    for key, value in summary["manual"].items():
        assert overview["manual"][key] == value


def test_manual_draft_version_checks_source_and_published_owner(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    files = get_manual_rules_texts()
    files["active_path"].parent.mkdir(parents=True, exist_ok=True)
    save = "/api/v2/rules/manual"
    apply = save + "/apply"
    with TestClient(create_app(enable_startup_tasks=False)) as client:
        def version():
            return client.get("/api/v2/rules/summary").json()["data"]["rules"]["manual"]["draft_version"]

        def conflict(path, expected):
            response = client.post(path, json={"expected_draft_version": expected}).json()
            assert not response["ok"] and response["error"]["code"] == "RULES_DRAFT_CONFLICT"

        for path in (save, apply):
            for bad in (None, False, {}, 3, "", "z" * 64):
                assert client.post(path, json={"expected_draft_version": bad}).status_code == 422
        missing = version()
        conflict(apply, missing)
        files["active_path"].write_text("VPN original.example\n", encoding="utf-8")
        conflict(save, missing)
        assert not files["draft_path"].exists()
        base = version()
        saved = client.post(save, json={"text": "", "expected_draft_version": base}).json()
        assert saved["ok"] and saved["data"]["rules"]["manual"]["draft_version"] == version() != base
        conflict(save, base)  # Even matching text cannot substitute for the reviewed absence.
        empty = version()
        replacement = tmp_path / "imported-draft"
        replacement.write_text("", encoding="utf-8")
        with db_session() as connection:
            connection.execute("UPDATE rules_state SET manual_draft_path = ? WHERE id = 1", (str(replacement),))
        conflict(save, empty)
        conflict(apply, empty)
        invalid = client.post(save, json={"text": "invalid", "expected_draft_version": version()}).json()
        assert invalid["error"]["code"] == "RULES_VALIDATION_FAILED"
        assert replacement.read_text(encoding="utf-8") == "invalid"
        assert invalid["data"]["rules"]["manual"]["draft_version"] == version()
    with db_session() as connection:
        assert not connection.execute("SELECT 1 FROM jobs").fetchone()


def test_save_during_full_update_preserves_draft(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.jobs import mark_job_running
    from fwrouter_api.services.rules import LOCK_RULES_APPLY

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    job = create_job("rules_full_update", lock_key=LOCK_RULES_APPLY, requested_by="pytest")
    with TestClient(create_app(enable_startup_tasks=False)) as client:
        for status in ("queued", "running"):
            if status == "running":
                mark_job_running(job["job_id"])
            reply = client.post("/api/v2/rules/manual", json={"text": "VPN blocked.example"}).json()
            assert reply["error"]["code"] == "JOB_CONFLICT"
            assert reply["data"]["active_job"]["status"] == status
            assert not get_manual_rules_texts()["draft_present"]


@pytest.mark.parametrize("change", ["new_empty", "active", "raw", "unpinned"])
def test_queued_manual_rules_reject_changed_source(monkeypatch, tmp_path: Path, change: str) -> None:
    from fwrouter_api.jobs.manager import JobManager
    from fwrouter_api.services import apply_orchestrator as orchestrator, apply_orchestrator_results as results

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    manager = JobManager()
    manager.register_handler(orchestrator.JOB_TYPE_APPLY_MUTATION, orchestrator.execute_apply_mutation)
    monkeypatch.setattr(orchestrator, "get_default_job_manager", lambda: manager)
    monkeypatch.setattr(manager, "start_job", manager.get_job)
    monkeypatch.setattr(results, "build_runtime_enforcement_state", lambda: {
        "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
    })
    monkeypatch.setattr(results, "get_dataplane_capability", lambda: "unknown")
    monkeypatch.setattr(orchestrator, "prepare_manual_rules_candidate", lambda **kw: pytest.fail("stale candidate"))
    files = get_manual_rules_texts()
    files["active_path"].parent.mkdir(parents=True, exist_ok=True)
    files["active_path"].write_text("DIRECT current.example\n", encoding="utf-8")
    if change == "raw":
        files["draft_path"].write_text("VPN reviewed.example\n", encoding="utf-8")
    pin = get_manual_rules_texts()["draft_version"]
    if change == "unpinned":
        job = manager.create(orchestrator.JOB_TYPE_APPLY_MUTATION, lock_key=orchestrator.LOCK_RULES_APPLY,
                             input_data={"intent": orchestrator.INTENT_APPLY_MANUAL_RULES, "payload": {}})
    else:
        body = {"run_now": False}
        if change == "raw":
            body["expected_draft_version"] = pin
        with TestClient(create_app(enable_startup_tasks=False)) as client:
            response = client.post("/api/v2/rules/manual/apply", json=body).json()
            assert response["ok"]
            job = response["data"]["job"]
            assert job["input"]["payload"] == {"draft_version": pin}
            if change == "active":
                files["active_path"].write_text("VPN replacement.example\n", encoding="utf-8")
            else:
                text = "" if change == "new_empty" else "# edited\nVPN reviewed.example\n"
                assert client.post("/api/v2/rules/manual", json={"text": text}).json()["ok"]

    before = get_manual_rules_texts()
    terminal = manager.run_job(job["job_id"])
    assert terminal["status"] == "failed" and terminal["error_code"] == "RULES_DRAFT_CONFLICT"
    after = get_manual_rules_texts()
    assert after["state"] == before["state"]
    assert after["active_text"] == before["active_text"]
    assert after["draft_version"] == before["draft_version"]


class _FakeRulesSourceAdapter:
    def __init__(self, *, big_vpn_payload: RulesSourcePayload) -> None:
        self._big_vpn_payload = big_vpn_payload

    def fetch_big_direct_sources(self) -> RulesSourcePayload:
        return RulesSourcePayload(
            values=[],
            source_urls=[],
            version_name="big_direct:empty",
            fetch_metadata=[],
        )

    def fetch_big_vpn_sources(self) -> RulesSourcePayload:
        return self._big_vpn_payload


class _FailingBigVpnRulesSourceAdapter:
    def fetch_big_direct_sources(self) -> RulesSourcePayload:
        return RulesSourcePayload(
            values=[],
            source_urls=[],
            version_name="big_direct:empty",
            fetch_metadata=[],
        )

    def fetch_big_vpn_sources(self) -> RulesSourcePayload:
        raise RulesSourceFetchError(
            code="RULES_SOURCE_TIMEOUT",
            message="Rules source timed out for big_vpn: https://example.invalid/ipsum.lst",
            details={"channel": "big_vpn", "timeout_seconds": 30},
        )


class _VersionOnlyBigVpnRulesSourceAdapter:
    def __init__(self) -> None:
        self.full_big_vpn_fetches = 0

    def fetch_big_direct_sources(self) -> RulesSourcePayload:
        return RulesSourcePayload(
            values=[],
            source_urls=[],
            version_name="big_direct:empty",
            fetch_metadata=[],
        )

    def fetch_big_vpn_source_versions(self) -> RulesSourcePayload:
        return RulesSourcePayload(
            values=[],
            source_urls=[GOOD_BIG_VPN_URL],
            version_name="big_vpn:good",
            fetch_metadata=[
                {
                    "configured_url": GOOD_BIG_VPN_URL,
                    "url": "https://github.com/1andrevich/Re-filter-lists.git#community.lst",
                    "source_kind": "git_repo_github_metadata",
                    "path": "community.lst",
                    "commit": "good",
                },
                {
                    "configured_url": GOOD_BIG_VPN_URL,
                    "url": "https://github.com/1andrevich/Re-filter-lists.git#community_ips.lst",
                    "source_kind": "git_repo_github_metadata",
                    "path": "community_ips.lst",
                    "commit": "good",
                },
            ],
        )

    def fetch_big_vpn_sources(self) -> RulesSourcePayload:
        self.full_big_vpn_fetches += 1
        raise AssertionError("full big_vpn fetch should be skipped for unchanged source versions")


def _create_job() -> dict[str, object]:
    return create_job(
        "rules_full_update",
        requested_by="pytest",
        input_data={"requested_by": "pytest"},
    )


def _good_big_vpn_payload() -> RulesSourcePayload:
    return RulesSourcePayload(
        values=["openai.com", "1.1.1.1/32"],
        source_urls=[GOOD_BIG_VPN_URL],
        version_name="big_vpn:good",
        fetch_metadata=[
            {
                "configured_url": GOOD_BIG_VPN_URL,
                "url": "https://github.com/1andrevich/Re-filter-lists.git#community.lst",
                "source_kind": "git_repo",
                "path": "community.lst",
                "raw_text": "openai.com\n",
            },
            {
                "configured_url": GOOD_BIG_VPN_URL,
                "url": "https://github.com/1andrevich/Re-filter-lists.git#community_ips.lst",
                "source_kind": "git_repo",
                "path": "community_ips.lst",
                "raw_text": "1.1.1.1/32\n",
            },
        ],
    )


def _bad_big_vpn_payload() -> RulesSourcePayload:
    return RulesSourcePayload(
        values=["example.com"],
        source_urls=[AGGREGATE_BIG_VPN_URL],
        version_name="big_vpn:aggregate",
        fetch_metadata=[
            {
                "configured_url": AGGREGATE_BIG_VPN_URL,
                "url": "https://github.com/1andrevich/Re-filter-lists.git#domains_all.lst",
                "source_kind": "git_repo",
                "path": "domains_all.lst",
                "raw_text": "example.com\n",
            },
            {
                "configured_url": AGGREGATE_BIG_VPN_URL,
                "url": "https://github.com/1andrevich/Re-filter-lists.git#ipsum.lst",
                "source_kind": "git_repo",
                "path": "ipsum.lst",
                "raw_text": "1.1.1.1/32\n",
            },
        ],
    )


def _invalid_big_vpn_payload() -> RulesSourcePayload:
    invalid_url = "git+https://github.com/1andrevich/Re-filter-lists.git?ref=main"
    return RulesSourcePayload(
        values=["example.com"],
        source_urls=[invalid_url],
        version_name="big_vpn:invalid",
        fetch_metadata=[
            {
                "configured_url": invalid_url,
                "url": "https://github.com/1andrevich/Re-filter-lists.git",
                "source_kind": "git_repo",
                "raw_text": "example.com\n",
            }
        ],
    )


def test_validate_manual_rules_accepts_russian_action_aliases() -> None:
    result = validate_manual_rules("ПРЯМО example.com\nВПН 8.8.8.8/32\n")

    assert result["valid"] is True
    assert result["errors"] == []
    assert result["normalized_text"] == "DIRECT example.com\nVPN 8.8.8.8/32\n"
    assert result["rules"][0]["action"] == "DIRECT"
    assert result["rules"][1]["action"] == "VPN"


def test_populated_static_direct_rules_have_distinct_effective_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.rules_compile.build_runtime_enforcement_state",
        lambda: {"supported_modes": {"direct": True, "vpn": True, "selective": True}},
    )
    static_direct = {
        "rules": [
            {"action": "DIRECT", "kind": "domain", "value": "updates.example", "line": 1},
            {"action": "DIRECT", "kind": "cidr", "value": "203.0.113.0/24", "line": 2},
        ]
    }
    manual = {
        "rules": [
            {"action": "VPN", "kind": "domain", "value": "chat.example", "line": 1},
        ]
    }
    big_direct = {
        "rules": [
            {"action": "DIRECT", "kind": "domain", "value": "cdn.example", "line": 1},
        ]
    }

    artifact = build_effective_rules_artifact(
        manual_validation=manual,
        static_direct_validation=static_direct,
        big_direct_validation=big_direct,
        big_vpn_validation={"rules": []},
        selective_default="direct",
    )

    assert artifact["source_counts"][RULESET_STATIC_DIRECT] == 2
    assert artifact["source_counts"][RULESET_MANUAL] == 1
    assert artifact["source_counts"][RULESET_BIG_DIRECT] == 1
    assert artifact["source_counts"][RULESET_STATIC_DIRECT] != artifact["source_counts"][RULESET_BIG_DIRECT]
    assert artifact["source_counts"]["protected"] >= 1
    assert [
        rule["source"]
        for rule in artifact["rules"]
        if rule["value"] in {"updates.example", "203.0.113.0/24"}
    ] == [RULESET_STATIC_DIRECT, RULESET_STATIC_DIRECT]


def test_big_vpn_git_source_requires_explicit_paths() -> None:
    with pytest.raises(RulesSourceFetchError) as exc_info:
        RulesSourceAdapter._parse_git_source(
            "big_vpn",
            "git+https://github.com/1andrevich/Re-filter-lists.git?ref=main",
        )

    assert exc_info.value.code == "RULES_SOURCE_POLICY_VIOLATION"
    assert exc_info.value.details["policy_classification"] == "invalid"


def test_github_git_source_fetches_commit_date_without_clone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)

    class _FakeResponse:
        def __init__(self, body: bytes, *, headers: dict[str, str] | None = None, status: int = 200) -> None:
            self._body = body
            self.headers = headers or {}
            self.status = status

        def read(self, *_args: object, **_kwargs: object) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResponse":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def _fake_http_get(request: object, timeout: int | None = None) -> _FakeResponse:
        del timeout
        url = request.full_url if hasattr(request, "full_url") else str(request)
        if "api.github.com/repos/1andrevich/Re-filter-lists/commits/main" in url:
            return _FakeResponse(
                body=(
                    b'{"sha":"abc123","html_url":"https://github.com/1andrevich/Re-filter-lists/commit/abc123",'
                    b'"commit":{"author":{"date":"2026-06-02T10:11:12Z"}}}'
                ),
                headers={"Content-Type": "application/json"},
            )
        if "raw.githubusercontent.com/1andrevich/Re-filter-lists/abc123/community.lst" in url:
            return _FakeResponse(body=b"openai.com\n", headers={"Content-Type": "text/plain"})
        if "raw.githubusercontent.com/1andrevich/Re-filter-lists/abc123/community_ips.lst" in url:
            return _FakeResponse(body=b"1.1.1.1/32\n", headers={"Content-Type": "text/plain"})
        raise AssertionError(f"unexpected url: {url}")

    adapter = RulesSourceAdapter(http_get=_fake_http_get)
    monkeypatch.setattr(
        adapter,
        "_run_git",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("git clone fallback should not be used")),
    )

    payload = adapter._fetch_channel("big_vpn", [GOOD_BIG_VPN_URL])

    assert payload.version_name == "big_vpn:git:abc123"
    assert payload.values == ["openai.com", "1.1.1.1/32"]
    assert payload.fetch_metadata[0]["commit"] == "abc123"
    assert payload.fetch_metadata[0]["commit_date"] == "2026-06-02T10:11:12Z"
    assert payload.fetch_metadata[0]["path"] == "community.lst"


def test_rules_full_update_accepts_broad_big_vpn_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_bad_big_vpn_payload()),
    )

    result = run_rules_full_update(_create_job())

    assert result["job_status"] == "success"
    overview = get_rules_overview()
    metadata = overview["artifacts"]["metadata"]
    fetch_summary = metadata["fetch_summary"]["big_vpn"]
    source_policy = fetch_summary["source_policy"]
    assert source_policy["valid"] is True
    assert source_policy["policy_classification"] == "broad_aggregate"
    assert source_policy["used_paths"] == ["domains_all.lst", "ipsum.lst"]


def test_rules_full_update_publishes_big_vpn_policy_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_good_big_vpn_payload()),
    )

    result = run_rules_full_update(_create_job())
    overview = get_rules_overview()
    metadata = overview["artifacts"]["metadata"]
    fetch_summary = metadata["fetch_summary"]["big_vpn"]
    source_policy = fetch_summary["source_policy"]

    assert result["job_status"] == "success"
    assert source_policy["valid"] is True
    assert source_policy["policy_classification"] == "explicit_blacklist"
    assert source_policy["used_paths"] == ["community.lst", "community_ips.lst"]


def test_rules_full_update_skips_big_vpn_download_when_git_version_is_current(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_good_big_vpn_payload()),
    )

    first_result = run_rules_full_update(_create_job())
    version_only_adapter = _VersionOnlyBigVpnRulesSourceAdapter()
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        version_only_adapter,
    )
    second_result = run_rules_full_update(_create_job())

    assert first_result["job_status"] == "success"
    assert second_result["job_status"] == "success"
    assert second_result["stage"] == "version_noop"
    assert second_result["changed"] is False
    assert version_only_adapter.full_big_vpn_fetches == 0


def test_big_vpn_value_list_treats_plain_domains_as_domain_suffix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)

    validation = validate_value_list(
        "instagram.com\n1.1.1.1/32\n",
        action="VPN",
        source="big_vpn",
    )

    assert validation["valid"] is True
    assert any(
        rule["kind"] == "domain_suffix" and rule["value"] == ".instagram.com"
        for rule in validation["rules"]
    )
    assert any(rule["kind"] == "cidr" and rule["value"] == "1.1.1.1/32" for rule in validation["rules"])


def test_big_direct_value_list_treats_plain_domains_as_domain_suffix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)

    validation = validate_value_list(
        "cdninstagram.com\n",
        action="DIRECT",
        source="big_direct",
    )

    assert validation["valid"] is True
    assert validation["rules"][0]["kind"] == "domain_suffix"
    assert validation["rules"][0]["value"] == ".cdninstagram.com"


def test_big_vpn_value_list_compiles_subsumed_suffixes_and_collapses_cidrs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)

    validation = validate_value_list(
        "example.com\nfoo.example.com\n1.1.1.0/25\n1.1.1.128/25\n",
        action="VPN",
        source="big_vpn",
    )

    assert validation["valid"] is True
    assert validation["normalized_text"] == "1.1.1.0/24\n.example.com\n"
    assert validation["compile_stats"]["domain_suffix_subsumed_removed"] == 1
    assert validation["compile_stats"]["cidr_collapsed_removed"] == 1


def test_rules_full_update_preserves_last_good_artifacts_on_policy_violation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_good_big_vpn_payload()),
    )

    first_result = run_rules_full_update(_create_job())
    first_texts = get_manual_rules_texts()
    good_big_vpn_text = first_texts["big_vpn_text"]
    good_metadata = first_texts["metadata"]

    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_invalid_big_vpn_payload()),
    )
    second_result = run_rules_full_update(_create_job())
    current_texts = get_manual_rules_texts()

    assert first_result["job_status"] == "success"
    assert second_result["job_status"] == "failed"
    assert second_result["error_code"] == "RULES_SOURCE_POLICY_VIOLATION"
    assert current_texts["big_vpn_text"] == good_big_vpn_text
    assert current_texts["metadata"] == good_metadata


def test_rules_full_update_fetch_failure_preserves_active_metadata_counts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FakeRulesSourceAdapter(big_vpn_payload=_good_big_vpn_payload()),
    )

    first_result = run_rules_full_update(_create_job())
    first_metadata = {
        item["ruleset_id"]: item
        for item in get_rules_overview()["metadata"]
    }

    monkeypatch.setattr(
        "fwrouter_api.services.rules.DEFAULT_RULES_SOURCE_ADAPTER",
        _FailingBigVpnRulesSourceAdapter(),
    )
    second_result = run_rules_full_update(_create_job())
    current_metadata = {
        item["ruleset_id"]: item
        for item in get_rules_overview()["metadata"]
    }

    assert first_result["job_status"] == "success"
    assert second_result["job_status"] == "failed"
    assert current_metadata["big_vpn"]["metadata_json"]["count"] == first_metadata["big_vpn"]["metadata_json"]["count"]
    assert current_metadata["effective"]["metadata_json"]["effective_counts"] == first_metadata["effective"]["metadata_json"]["effective_counts"]
    assert current_metadata["big_vpn"]["status"] == "active"
    assert current_metadata["big_vpn"]["last_error_code"] == "RULES_SOURCE_TIMEOUT"


def test_dataplane_manifest_bounds_heavy_effective_payloads(isolated_host_observations) -> None:
    manifest = build_dataplane_manifest_from_state(
        plan_id="plan-1",
        reason="pytest",
        routing={"desired_mode": "direct", "applied_mode": "direct", "selective_default": "direct"},
        subjects=[
            {
                "subject_id": "sub-1",
                "subject_type": "docker",
                "display_name": "docker-1",
                "desired_mode": "direct",
                "runtime_state": "active",
                "is_active": True,
                "effective_state": {
                    "effective_mode": "direct",
                    "mode_source": "default",
                    "dataplane_path": "direct",
                    "selected_server_id": None,
                    "selected_server_source": None,
                    "runtime_enforcement": {"dataplane_capability": "nft_owned_table", "supported_modes": {"direct": True}},
                    "scoped_runtime": {
                        "state": "disabled",
                        "eligible": True,
                        "applied": False,
                        "raw_map": {"a": "b"},
                    },
                },
            }
        ],
        extra={
            "rules_effective": {
                "selective_default": "direct",
                "source_counts": {"manual": 1},
                "effective_counts": {"domains": 1},
                "runtime_enforcement": {"dataplane_capability": "nft_owned_table"},
                "raw_entries": list(range(200)),
            },
            "huge_map": {"k": "v"},
        },
    )

    assert manifest["extra"]["rules_effective"]["raw_entries"] == list(range(200))
    assert "rules" not in manifest["extra"]["rules_effective_summary"]
    assert "raw_entries" not in manifest["extra"]["rules_effective_summary"]
    assert manifest["subjects"][0]["scoped_runtime"]["state"] == "disabled"
    assert "raw_map" not in manifest["subjects"][0]["scoped_runtime"]
    assert manifest["summary"]["routing"]["desired_mode"] == "direct"


@pytest.mark.parametrize("change", ["none", "start", "queued", "missing_lock", "draft"])
def test_rules_stale_repair_rechecks_running_marker_and_active_job(monkeypatch, tmp_path: Path, change: str) -> None:
    from fwrouter_api.services import jobs, rules
    from fwrouter_api.services.rules_state_metadata import _repair_stale_running_rules_state
    from fwrouter_api.services.rules_state_store import _rules_state_with_updates, get_rules_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    old_id = create_job(rules.JOB_TYPE_RULES_FULL_UPDATE, lock_key=rules.LOCK_RULES_APPLY)["job_id"]
    jobs.mark_job_running(old_id)
    observed = rules.mark_rules_job_running(job_id=old_id, update_type="full_update")
    jobs.mark_job_failed(old_id, error_code="JOB_STALE_TIMEOUT", error_message="Expired")
    original_probe = jobs.find_active_lock_conflict
    before_repair = {}

    def probe(lock):
        assert original_probe(lock) is None
        if change in {"start", "queued", "missing_lock"}:
            new_lock = None if change == "missing_lock" else rules.LOCK_RULES_APPLY
            job = create_job(rules.JOB_TYPE_RULES_FULL_UPDATE, lock_key=new_lock)
            if change == "start":
                jobs.mark_job_running(job["job_id"])
                rules.mark_rules_job_running(job_id=job["job_id"], update_type="full_update")
        elif change == "draft":
            _rules_state_with_updates(status="pending")
        before_repair.update(get_rules_state())
        monkeypatch.setattr(jobs, "cleanup_stale_running_jobs", lambda: pytest.fail("second cleanup"))
        return None

    monkeypatch.setattr(jobs, "find_active_lock_conflict", probe)
    result = _repair_stale_running_rules_state(observed)
    assert get_rules_state() == result
    if change == "none":
        assert (result["status"], result["error_code"]) == ("failed", "RULES_JOB_STALE")
        assert result["last_update_job_id"] == old_id and result["last_failed_at"]
    else:
        assert result == before_repair

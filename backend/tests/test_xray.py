from __future__ import annotations
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import initialize_database


import base64
import hashlib
import io
import json
import os
import time
import threading
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any
from _test_support import database_table_diff, database_table_snapshot as _database_snapshot

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import fwrouter_api.services.apply as apply_service
import fwrouter_api.services.dataplane_global as dataplane_global_service
import fwrouter_api.services.mihomo_config as mihomo_config_service
import fwrouter_api.routes.xray as xray_routes
import fwrouter_api.services.xray_clients as xray_clients_service
import fwrouter_api.services.xray_materialize as xray_materialize_service
import fwrouter_api.services.subject_policy as subject_policy_service
from fwrouter_api.adapters import xray as xray_adapter
from fwrouter_api.adapters import xray_real
from fwrouter_api.adapters.dataplane import DataplaneOperation, DataplaneResult
from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
from fwrouter_api.adapters.xray import (
    NoopXrayAdapter,
    RealXrayAdapter,
    XrayAdapterError,
    XrayApplyResult,
    XrayClient,
    XrayRuntimeState,
)
from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.adapters.xray_common import XRAY_EXPLICIT_DIRECT_OUTBOUND_TAG, XRAY_FALLBACK_OUTBOUND_TAG
from fwrouter_api.db.connection import db_session
from fwrouter_api.jobs.extended_handlers import register_extended_handlers
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.main import create_app
from fwrouter_api.services import runtime as runtime_service
from fwrouter_api.services import subject_inventory as inventory_service
from fwrouter_api.services import xray as xray_service
from fwrouter_api.services import xray_subscription_service
from fwrouter_api.services.xray_handoff import _preferred_handoff_port, build_xray_handoff_assignments
from fwrouter_api.services import xray_runtime_state as xray_runtime_state_service
from fwrouter_api.services import xray_status as xray_status_service
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache
from fwrouter_api.services.subject_policy import (
    get_subject_with_effective_state,
    list_subjects_with_effective_state,
    set_subject_mode,
)
from fwrouter_api.services.subjects import get_subject
from fwrouter_api.services.subscription_profiles import (
    list_desired_subscription_xray_clients,
    promote_runtime_verified_subscription_nodes,
    render_subscription_profile,
)


def _configure_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FWROUTER_XRAY_PUBLIC_HOST", "xray.example.test")
    get_settings.cache_clear()
    clear_live_probe_cache()


def _xray_paths() -> tuple[Path, Path]:
    settings = get_settings()
    return settings.paths.state_dir / "xray" / "config.json", settings.paths.state_dir / "xray" / "docker-compose.yml"


def _write_xray_config(config_path: Path, clients: list[dict[str, object]] | None = None) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "listen": "0.0.0.0",
                "port": 5300,
                "protocol": "vless",
                "settings": {"clients": clients or [], "decryption": "none"},
                "streamSettings": {
                    "network": "ws",
                    "wsSettings": {"path": "/vless"},
                },
            }
        ],
        "outbounds": [{"protocol": "freedom", "tag": "direct"}],
    }
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_xray_runtime_identity_requires_uuid_and_email_pair_when_both_expected() -> None:
    inbounds = [{
        "tag": "vless-ws",
        "settings": {"clients": [{"id": "uuid-a", "email": "user-a@example.test"}]},
    }]

    assert xray_materialize_service._client_present_in_vless_inbound(
        inbounds, client_id="uuid-a", email="user-a@example.test"
    )
    assert not xray_materialize_service._client_present_in_vless_inbound(
        inbounds, client_id="uuid-b", email="user-a@example.test"
    )
    assert not xray_materialize_service._client_present_in_vless_inbound(
        inbounds, client_id="uuid-a", email="user-b@example.test"
    )


def test_xray_generation_status_requires_exact_managed_identity_set() -> None:
    bindings = [{"client_uuid": "uuid-a", "client_email": "sub-a@fwrouter.local"}]
    modes = [{"client_uuid": "uuid-b", "client_email": "sub-b@fwrouter.local"}]
    base = {"inbounds": [{"tag": "vless-ws", "settings": {"clients": [
        {"id": "uuid-a", "email": "sub-a@fwrouter.local"},
        {"id": "uuid-b", "email": "sub-b@fwrouter.local"},
        {"id": "standalone", "email": "regular@example.test"},
    ]}}]}
    expected, actual = xray_status_service._managed_identity_sets(bindings, modes, base)
    assert expected == actual

    base["inbounds"][0]["settings"]["clients"].append(
        {"id": "extra", "email": "sub-extra@fwrouter.local"}
    )
    expected, actual = xray_status_service._managed_identity_sets(bindings, modes, base)
    assert expected != actual

    base["inbounds"][0]["settings"]["clients"] = [
        item for item in base["inbounds"][0]["settings"]["clients"]
        if item.get("id") != "uuid-b"
    ]
    expected, actual = xray_status_service._managed_identity_sets(bindings, modes, base)
    assert expected != actual


def test_xray_generation_checkpoint_prevents_false_ready(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    checkpoint_root = tmp_path / "xray"
    bindings_path = checkpoint_root / "fwrouter-bindings.json"
    checkpoint_path = checkpoint_root / ".generation" / "generation-checkpoint.json"
    checkpoint_path.parent.mkdir(parents=True)
    checkpoint_path.write_text('{"phase":"runtime_applied"}\n', encoding="utf-8")
    bindings = [{"client_uuid": "uuid-a", "client_email": "sub-a@fwrouter.local"}]
    modes: list[dict[str, object]] = []
    payload = {"inbounds": [{"tag": "vless-ws", "settings": {"clients": [
        {"id": "uuid-a", "email": "sub-a@fwrouter.local"},
    ]}}]}
    synced: dict[str, object] = {}
    monkeypatch.setattr(xray_status_service, "_xray_bindings_path", lambda: bindings_path)
    monkeypatch.setattr(xray_status_service, "_load_xray_bindings_state", lambda: {
        "bindings": bindings,
        "client_modes": modes,
        "bindings_count": 1,
        "applied_count": 1,
        "handoff_listeners": [{"port": 12345}],
    })
    monkeypatch.setattr(xray_status_service, "_module_state", lambda _name: {"desired_state": "enabled"})
    monkeypatch.setattr(xray_status_service, "_xray_config_egress_summary", lambda: {"traffic_available": True})
    monkeypatch.setattr(xray_status_service.DEFAULT_XRAY_ADAPTER, "health", lambda: SimpleNamespace(
        details={"clients_count": 1},
        runtime_state=SimpleNamespace(value="running"),
        message="ready",
    ))
    monkeypatch.setattr(xray_status_service.DEFAULT_MIHOMO_ADAPTER, "check_port", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(xray_materialize_service, "_verify_active_config_bindings", lambda _items: {
        "ok": True, "verified_bindings_count": 1, "missing_clients": [], "missing_rules": [],
    })
    monkeypatch.setattr(xray_materialize_service, "_verify_active_config_client_modes", lambda _items: {
        "ok": True, "verified_client_modes_count": 0, "missing_clients": [], "missing_rules": [],
    })
    monkeypatch.setattr(xray_materialize_service, "_load_active_config_payload", lambda: (payload, None))
    monkeypatch.setattr(
        xray_status_service,
        "_sync_xray_module_runtime_state",
        lambda **kwargs: synced.update(kwargs) or kwargs["module"],
    )

    result = xray_status_service._get_xray_status_uncached()

    assert result["forced_vpn_ready"] is False
    assert result["details"]["bindings"]["generation"]["pending"] is True
    assert result["details"]["bindings"]["generation"]["phase"] == "runtime_applied"
    assert synced["forced_vpn_ready"] is False


def test_xray_generation_startup_recovers_checkpoint_before_new_stage(monkeypatch, tmp_path: Path) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    config_path = adapter.config_path
    runtime_before = adapter.config_path.read_bytes()
    reloads_before = adapter._runner.reload_count
    observed: dict[str, bytes] = {}

    def reject_followup_stage(**_kwargs):
        observed["config"] = config_path.read_bytes()
        return {"ok": False, "stage": "injected_after_recovery", "error_code": "STOP_AFTER_RECOVERY"}

    monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", reject_followup_stage)
    result = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert result["ok"] is False
    assert observed["config"] == runtime_before
    assert adapter._runner.reload_count == reloads_before + 1
    assert not checkpoint.exists()


def test_xray_generation_snapshot_commit_gap_stays_pending_on_restart(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="snapshot-gap", token="snapshot-gap")
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "last-good", "email": "last-good@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    last_good = config_path.read_bytes()
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter,
        generation_id="snapshot-gap-fixture",
        tokens={"snapshot-gap"},
        phase="bindings_written",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_profile_snapshots (token, nodes_json, runtime_verified_at, updated_at) VALUES (?, '[]', 'test', 'test')",
            ("snapshot-gap",),
        )
    corrupted_runtime = last_good + b" "
    config_path.write_bytes(corrupted_runtime)

    result = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["stage"] == "generation_recovery"
    assert config_path.read_bytes() == corrupted_runtime
    assert checkpoint.exists()
    assert checkpoint.exists()
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT nodes_json FROM subscription_profile_snapshots WHERE token = ?",
            ("snapshot-gap",),
        ).fetchone()
    assert snapshot["nodes_json"] == "[]"


def _set_generation_selector_readback(monkeypatch, *, fixed: bool):
    from fwrouter_api.services import selector
    from fwrouter_api.services.logical_topology import get_logical_runtime_name

    runtime_target = get_logical_runtime_name("server-1")
    # Keep controller observations independent of subsequent DB drift.
    monkeypatch.setattr(selector, "get_vpn_auto_state", lambda **_kwargs: {
        "server_mode": "fixed" if fixed else "auto",
        "selector_runtime": {"vpn_auto_now": runtime_target, "vpn_global_now": runtime_target if fixed else "vpn-auto"},
        "active_auto_server_id": "server-1", "active_auto_target_valid": True,
        "config_consistent": True,
    })


def _seed_current_generation_for_recovery(monkeypatch, tmp_path: Path, *, extra_account_client: bool = False):
    import fwrouter_api.adapters.mihomo as mihomo_adapter_module
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(mihomo_adapter_module, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(
        subject_policy_service, "build_runtime_enforcement_state",
        lambda: {"supported_modes": {"direct": True, "selective": False, "vpn": True},
                "enforcement_level": "global_vpn_enforced", "traffic_enforcement_guaranteed": True},
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="recovery-real", token="recovery-real")
    if extra_account_client:
        with db_session() as connection:
            account = connection.execute(
                "SELECT account_id FROM subscription_accounts WHERE slug = ?",
                ("recovery-real",),
            ).fetchone()
            assert account is not None
            connection.execute(
                """
                INSERT INTO subscription_clients (account_id, token, app_type, enabled, display_name)
                VALUES (?, ?, 'auto', 1, ?)
                """,
                (account["account_id"], "recovery-real-extra", "Recovery extra"),
            )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    _set_generation_selector_readback(monkeypatch, fixed=False)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    applied = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    assert applied["ok"] is True, applied
    checkpoint = xray_subscription_service._xray_generation_checkpoint_path(adapter)
    checkpoint.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mihomo_config_path = Path(mihomo_config_service._resolved_base_config_path())
    checkpoint.write_text(json.dumps({
        "generation_id": "isolated-real-projection",
        "phase": "restore_failed",
        "subscription_inventory_generation": xray_subscription_service._current_inventory_generation_binding(),
        "staged_generation": {
            "mihomo_final_sha256": hashlib.sha256(mihomo_config_path.read_bytes()).hexdigest(),
        },
    }), encoding="utf-8")
    checkpoint.chmod(0o600)
    return adapter, checkpoint


def test_bootstrap_recovers_generation_before_retrying_subject_migration(monkeypatch, tmp_path: Path):
    from fwrouter_api.services import bootstrap

    _, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    with db_session() as db:
        db.execute("""INSERT INTO subjects(subject_id,subject_type,stable_key,desired_mode,is_active)
                      VALUES ('host:ssh-service','host','host:ssh-service','direct',1)""")
        db.execute("INSERT INTO subject_host(subject_id,systemd_unit) VALUES ('host:ssh-service','ssh.service')")
        db.execute("""INSERT INTO traffic_monthly(subject_id,period_month,direct_rx_bytes)
                      VALUES ('host:ssh-service','2026-10',913)""")
        db.execute("""INSERT INTO traffic_counter_snapshots(counter_key,subject_id,path)
                      VALUES ('ssh-local','host:ssh-service','direct')""")

    for name in ("recover_startup_live_routing_from_persisted_mode", "recover_startup_mihomo_selector",
                 "recover_startup_intended_routing", "recover_startup_scoped_subject_routing",
                 "_run_startup_dnsmasq_reconcile_step"):
        monkeypatch.setattr(bootstrap, name, lambda: {"skipped": True})
    monkeypatch.setattr(bootstrap, "managed_component_available", lambda name: name == "xray")
    monkeypatch.setenv("FWROUTER_STARTUP_RECOVERY_ENABLED", "false")
    get_settings.cache_clear()
    blocked = bootstrap.bootstrap_backend()["startup_foundation"]["subject_identities"]
    assert blocked["deferred"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
    assert checkpoint.is_file()
    with db_session() as db:
        assert not db.execute("SELECT 1 FROM subjects WHERE subject_id='host:ssh'").fetchone()

    monkeypatch.setenv("FWROUTER_STARTUP_RECOVERY_ENABLED", "true")
    get_settings.cache_clear()
    for expected in (1, 0):
        result = bootstrap.bootstrap_backend()
        assert result["startup_xray_subscription_profiles"]["ok"] is True, result["startup_xray_subscription_profiles"]
        assert not checkpoint.exists()
        assert result["startup_foundation"]["subject_identities"]["system"] == expected
        with TestClient(create_app(enable_startup_tasks=False)) as client:
            response = client.get("/s/recovery-real")
            assert response.status_code == 200 and response.content
            assert client.get("/s/recovery-real-other").status_code == 404
        with db_session() as db:
            assert not db.execute("SELECT 1 FROM subjects WHERE subject_id='host:ssh-service'").fetchone()
            assert [tuple(row) for row in db.execute(
                "SELECT subject_id,direct_rx_bytes FROM traffic_monthly WHERE period_month='2026-10'"
            )] == [("host:ssh", 913)]
            assert db.execute(
                "SELECT subject_id FROM traffic_counter_snapshots WHERE counter_key='ssh-local'"
            ).fetchone()[0] == "host:ssh"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_current_recovery_uses_real_sql_bindings_modes_and_virtual_public_alias(monkeypatch, tmp_path: Path) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    projection = xray_subscription_service._current_xray_projection_snapshot()
    assert projection["identities"]
    assert projection["published_snapshots"]
    assert xray_subscription_service._verify_current_public_projection(projection) is True
    assert any(
        "virtual:xray:vpn-auto" in row["nodes_json"]
        for row in projection["published_snapshots"]
    )
    result = xray_subscription_service._recover_checkpoint_from_current_projection(adapter, checkpoint)

    assert result["ok"] is True, result
    assert result["loaded_identity_count"] == len(projection["identities"])
    assert not checkpoint.exists()


def test_checkpoint_bound_inventory_blocks_new_write_then_owner_recovery_allows_fresh_publish(
    monkeypatch, tmp_path: Path,
) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    from fwrouter_api.adapters.subscription import SubscriptionServer
    from fwrouter_api.services import subscription

    server = SubscriptionServer(
        server_id="recovery-before-new-inventory", server_name="Recovery before new inventory",
        provider_name="subscription", country_code=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless", host="127.0.0.1", port=443,
        raw_identity="recovery-before-new-inventory", parser_format="fixture", source_format="test",
        runtime_name="recovery-before-new-inventory",
    )
    source = "http://127.0.0.1:9/recovery-before-new-inventory"
    before = subscription.get_subscription_native_generation_state()
    reloads = adapter._runner.reload_count

    with pytest.raises(subscription.SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    assert subscription.get_subscription_native_generation_state() == before
    assert adapter._runner.reload_count == reloads
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id=?", (server.server_id,),
        ).fetchone() is None

    recovery = xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh()
    assert recovery.get("ok") is True, recovery
    assert not checkpoint.exists()
    assert subscription.get_subscription_native_generation_state() == before

    subscription._upsert_subscription_servers([server], servers_by_url={source: [server]})
    pending = subscription.get_subscription_native_generation_state()
    assert pending["status"] == "pending"
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    with xray_writer_guard():
        admission = subscription._claim_subscription_inventory_admission()
    assert admission is not None
    published = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-recovered-checkpoint-new-inventory", include_vpn_auto=True,
        _inventory_admission=admission,
    )
    verified = subscription.get_subscription_native_generation_state()
    assert published.get("ok") is True, published
    assert published.get("inventory_generation_promotion", {}).get("ok") is True
    assert published.get("generation_apply", {}).get("xray", {}).get("stage") == "applied"
    assert published.get("staged_publication_receipt", {}).get("staged_native_publication_complete") is True
    assert verified["status"] == "verified"
    assert verified["candidate_digest"] == pending["candidate_digest"]
    assert verified["verified_digest"] == pending["candidate_digest"]
    assert adapter._runner.reload_count > reloads
    assert not checkpoint.exists()


@pytest.mark.parametrize("module_state", [
    ("disabled", "managed"),
    ("enabled", "external"),
])
def test_reconcile_does_not_recover_checkpoint_for_unmanaged_xray(
    monkeypatch, tmp_path: Path, module_state: tuple[str, str],
) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    from fwrouter_api.services import subscription

    checkpoint_bytes = checkpoint.read_bytes()
    inventory_before = subscription.get_subscription_native_generation_state()
    native_calls_before = list(adapter._runner.calls)
    reloads_before = adapter._runner.reload_count
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state=?, lifecycle_mode=? WHERE module_name='xray'",
            module_state,
        )

    result = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-unmanaged-checkpoint-recovery", include_vpn_auto=True,
    )

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert result["stage"] == "lifecycle"
    assert result["error_code"] == "XRAY_GENERATION_RECOVERY_REQUIRES_MANAGED_RUNTIME"
    assert checkpoint.read_bytes() == checkpoint_bytes
    assert adapter._runner.calls == native_calls_before
    assert adapter._runner.reload_count == reloads_before
    assert subscription.get_subscription_native_generation_state() == inventory_before


def test_current_recovery_accepts_reordered_persisted_handoff_associations(monkeypatch, tmp_path: Path) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path, extra_account_client=True)
    from fwrouter_api.services.xray_bindings import collect_xray_client_mode_directives, collect_xray_runtime_bindings

    bindings_path = xray_runtime_state_service._xray_bindings_path()
    original = json.loads(bindings_path.read_text(encoding="utf-8"))
    multi_associations = [
        item for item in original.get("handoff_listeners", [])
        if len(item.get("subject_ids") or []) > 1 or len(item.get("client_emails") or []) > 1
    ]
    assert multi_associations
    for item in original["handoff_listeners"]:
        for key in ("subject_ids", "client_emails"):
            if len(item.get(key) or []) > 1:
                item[key].reverse()
    original_bytes = json.dumps(original, sort_keys=True).encode("utf-8")
    bindings_path.write_bytes(original_bytes)
    digest_before_recovery = hashlib.sha256(bindings_path.read_bytes()).hexdigest()

    parity, _artifact_digest = xray_subscription_service._current_bindings_artifact_parity(
        collect_xray_runtime_bindings(), collect_xray_client_mode_directives(),
    )
    assert parity is True
    result = xray_subscription_service._recover_checkpoint_from_current_projection(adapter, checkpoint)

    assert result["ok"] is True, result
    assert not checkpoint.exists()
    assert hashlib.sha256(bindings_path.read_bytes()).hexdigest() == digest_before_recovery


def test_public_wrapper_deferred_staged_generation_finalizes_and_is_idempotent(monkeypatch, tmp_path: Path) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    callback_contexts: list[tuple[str, int]] = []

    def verify_selection(*, operation_id: str, expected_selection_revision: int):
        callback_contexts.append((operation_id, expected_selection_revision))
        return {
            "ok": True,
            "operation_id": operation_id,
            "selection_revision": expected_selection_revision,
        }

    def reconcile_once():
        return xray_subscription_service.reconcile_xray_subscription_profile_nodes(
            requested_by="pytest-deferred-publication",
            include_vpn_auto=True,
            verification_callback=verify_selection,
        )

    first = reconcile_once()

    assert first["ok"] is True, first
    assert first["status"] == "success"
    assert first["pre_publication_verification"]["ok"] is True
    assert callback_contexts and callback_contexts[0][0]
    assert not checkpoint.exists()
    projection = xray_subscription_service._current_xray_projection_snapshot()
    assert xray_subscription_service._verify_current_public_projection(projection) is True
    active_payload, active_inbound, _ = adapter._load_clients_and_config()
    expected_loaded = sorted(
        (str(client.get("id") or ""), str(client.get("email") or ""))
        for client in (active_inbound.get("settings") or {}).get("clients", [])
        if client.get("id") and client.get("email")
    )
    assert sorted(adapter.list_loaded_client_identities()) == expected_loaded
    first_public_nodes = projection["published_snapshots"]

    second = reconcile_once()

    assert second["ok"] is True, second
    assert second["created_count"] == 0
    assert not checkpoint.exists()
    assert len(callback_contexts) == 2
    assert callback_contexts[1][0]
    assert callback_contexts[1][0] != callback_contexts[0][0]
    second_projection = xray_subscription_service._current_xray_projection_snapshot()
    assert xray_subscription_service._verify_current_public_projection(second_projection) is True
    assert len(second_projection["published_snapshots"]) == len(first_public_nodes)
    second_payload, second_inbound, _ = adapter._load_clients_and_config()
    assert sorted(adapter.list_loaded_client_identities()) == sorted(
        (str(client.get("id") or ""), str(client.get("email") or ""))
        for client in (second_inbound.get("settings") or {}).get("clients", [])
        if client.get("id") and client.get("email")
    )


def _seed_staged_proof_only_owner(monkeypatch, tmp_path, *, fixed=False, prepare_fixed_target=False):
    from fwrouter_api.services import bootstrap, mihomo_reconcile, native_proof, subscription
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprints
    from fwrouter_api.services.core_intent import CORE_INTENT_REVISION_KEY, read_core_intent_revision

    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    checkpoint.unlink()
    with db_session() as connection:
        connection.execute("UPDATE servers SET provider_name='subscription' WHERE server_id='server-1'")
        if fixed or prepare_fixed_target:
            connection.execute(
                "UPDATE servers SET raw_json=? WHERE server_id='server-1'",
                (json.dumps({"name": "server-1", "type": "socks5", "server": "198.18.0.9", "port": 12345}),),
            )
        digest, count = subscription._subscription_inventory_digest(connection)
        assert count == 1
        marker = {
            "schema": 1, "status": "verified", "verified_digest": digest, "candidate_digest": digest,
            "verified_revision": 7, "candidate_revision": 7,
        }
        connection.execute(
            "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY, json.dumps(marker)),
        )
        connection.execute(
            "INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, '1', CURRENT_TIMESTAMP)",
            (CORE_INTENT_REVISION_KEY,),
        )
        if fixed:
            connection.execute("UPDATE routing_global_state SET server_mode='fixed', desired_fixed_server_id='server-1', "
                               "applied_fixed_server_id='server-1', fixed_server_until='2099-01-01' WHERE id=1")
            connection.execute("UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
                               "apply_state='clean' WHERE module_name='core'")
            connection.execute("INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state) "
                               "VALUES ('vpn', 'enabled', 'managed', 'running', 'clean') ON CONFLICT(module_name) DO UPDATE "
                               "SET desired_state='enabled', lifecycle_mode='managed', runtime_state='running', apply_state='clean'")
            connection.execute("INSERT INTO apply_versions (apply_id, manifest_path, status, created_at, core_intent_revision) "
                               "VALUES ('fixed-startup', 'fixture', 'applied', '2099', ?)", (read_core_intent_revision(connection),))
            monkeypatch.setattr(xray_subscription_service, "_collect_generation_admission_core_native_proof", lambda: {
                "ok": True, "apply_id": "fixed-startup", "manifest_hash": "1" * 64,
                "enforcement_level": "global_vpn_enforced", "live_global_mode": "vpn",
            })
    monkeypatch.setattr(subscription, "get_subscription_state", lambda: {"status": "success", "last_success_at": "test"})
    if fixed:
        _set_generation_selector_readback(monkeypatch, fixed=True)
    warm = bootstrap.recover_startup_xray_subscription_profiles()
    assert bootstrap._has_completed_staged_xray_publication(warm), warm

    selection = xray_subscription_service._capture_generation_auto_selection()
    fingerprint = fingerprints.current_mihomo_input_fingerprint(selection["routing"])
    assert fingerprint["hash"] != fingerprints.current_mihomo_input_fingerprint()["hash"]
    xsha, msha = adapter.get_runtime_config_sha256(), fingerprints.active_config_hash()
    assert fingerprints.write_mihomo_reconcile_fingerprint_state(
        fingerprint=fingerprint, result={"reconcile_reason": "proof_only_generation_admission"},
        native_proof=mihomo_reconcile._native_udp_policy_proof(),
        expected_active_hash=msha, expected_runtime_incarnation=fingerprints._current_runtime_incarnation(),
    )
    image = {"runtime_image_digest": "sha256:" + "d" * 64}
    with db_session() as connection:
        proof = native_proof._make_native_generation_proof(
            hashlib.sha256(b"fixture backend").hexdigest(), inventory_digest=digest, generation_revision=7,
            xray={**image, "config_sha256": xsha, "runtime_config_sha256": xsha,
                  "runtime_incarnation_sha256": "b" * 64},
            mihomo={**image, "config_sha256": msha, "runtime_receipt_config_sha256": msha,
                    "input_fingerprint_sha256": fingerprint["hash"], "runtime_incarnation_sha256": "c" * 64,
                    "runtime_receipt_fingerprint_sha256": fingerprint["hash"]},
            core={"core_intent_revision": read_core_intent_revision(connection),
                  "selection_revision": selection["selection_revision"]},
        )
        for group in ("xray", "mihomo", "core"):
            for name, value in proof[group].items():
                if value is None:
                    assert name.endswith("_sha256")
                    proof[group][name] = "e" * 64
        assert native_proof._valid_native_generation_proof(proof, generation=marker, inventory_digest=digest)
        marker["native_proof"] = proof
        connection.execute(
            "UPDATE settings SET value_json=? WHERE key=?",
            (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY),
        )
    return adapter, checkpoint, marker


@pytest.mark.parametrize("case", [
    "exact", "stale_manifest", "ordinary_none", "runtime_action", "receipt_flags", "version", "incarnation",
    "native_guard", "first_receipt_race", "receipt_race", "checkpoint_race", "selection_race", "api_race",
    "marker_race", "revision_race", "digest_race", "input_race", "none_input_race",
])
def test_staged_startup_reissues_the_same_input_profile_only_on_an_exact_noop(monkeypatch, tmp_path, case):
    _exercise_staged_startup_profile(monkeypatch, tmp_path, case, fixed=False)


@pytest.mark.parametrize("case", [
    "exact", "stale_manifest", "ordinary_none", "ordinary_fixed", "runtime_action", "receipt_flags",
    "version", "incarnation", "native_guard", "first_receipt_race", "receipt_race", "checkpoint_race",
    "selection_race", "api_race", "marker_race", "revision_race", "digest_race", "input_race",
    "fixed_input_race", "target_race", "deadline_race", "core_race", "lifecycle_race", "workflow_race",
    "selection_revision_race", "source_race", "stale_input", "routing_target_race",
])
def test_fixed_startup_preserves_proof_only_input_only_on_an_exact_noop(monkeypatch, tmp_path, case):
    _exercise_staged_startup_profile(monkeypatch, tmp_path, case, fixed=True)


def _exercise_staged_startup_profile(monkeypatch, tmp_path, case, *, fixed):
    from fwrouter_api.services import bootstrap, mihomo_reconcile, native_proof, servers, subscription
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprints

    adapter, checkpoint, marker = _seed_staged_proof_only_owner(monkeypatch, tmp_path, fixed=fixed)
    path = fingerprints._state_path()
    routed = fingerprints._load_state()["fingerprint_hash"]
    ordinary = fingerprints.current_mihomo_input_fingerprint()["hash"]
    if fixed:
        selection = xray_subscription_service._capture_generation_auto_selection()
        projection = xray_subscription_service._fixed_xray_routing_projection(selection["routing"])
        ordinary_fixed = fingerprints.current_mihomo_input_fingerprint(projection)["hash"]
        assert len({routed, ordinary_fixed, ordinary}) == 3
        ordinary = ordinary_fixed
    reloads = adapter._runner.reload_count
    observed = []
    publish = xray_subscription_service._publish_xray_generation_mihomo_udp_receipt
    write = fingerprints.write_mihomo_reconcile_fingerprint_state
    current = fingerprints.current_mihomo_input_fingerprint
    native = mihomo_reconcile._native_udp_policy_proof

    verify_target = xray_subscription_service._verify_generation_selection_readback

    def read_target(selection):
        result = verify_target(selection)
        if "native" not in observed:
            return result
        if case == "target_race":
            return {**result, "effective_target": "another-peer"}
        # Drift during the final native target read, after the publisher's owner check.
        with db_session() as connection:
            if case == "routing_target_race":
                connection.execute("UPDATE routing_global_state SET applied_fixed_server_id=NULL WHERE id=1")
            if case == "deadline_race":
                connection.execute("UPDATE routing_global_state SET fixed_server_until='2000-01-01' WHERE id=1")
            if case == "core_race":
                connection.execute("UPDATE apply_versions SET core_intent_revision=NULL WHERE apply_id='fixed-startup'")
            if case == "lifecycle_race":
                connection.execute("UPDATE modules SET lifecycle_mode='external' WHERE module_name='vpn'")
            if case == "workflow_race":
                from fwrouter_api.services import xray_vpn_auto_pending
                xray_vpn_auto_pending._save(connection, {"revision": 8, "pending": True,
                                                         "workflow": {"kind": "global_fixed_server"}})
            if case == "selection_revision_race":
                from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
                advance_selection_revision(connection, expected_revision=selection["selection_revision"])
            if case == "source_race":
                connection.execute("UPDATE subscription_accounts SET enabled=0 WHERE slug='recovery-real'")
        return result

    def change_marker():
        if case == "revision_race":
            marker.update(candidate_revision=8, verified_revision=8)
        elif case == "digest_race":
            marker.update(candidate_digest="f" * 64, verified_digest="f" * 64)
        else:
            marker["native_proof"]["backend_manifest_sha256"] = "invalid"
        with db_session() as connection:
            connection.execute("UPDATE settings SET value_json=? WHERE key=?",
                               (json.dumps(marker), subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY))

    if case == "stale_manifest":
        change_marker()

    def change_receipt(**fields):
        path.write_text(json.dumps({**fingerprints._load_state(), **fields}), encoding="utf-8")

    def read_input(routing=None):
        value = current(routing)
        if routing is not None and case == "first_receipt_race" and not observed:
            change_receipt(updated_at="another-owner")
        race = "none_input_race" if routing is None else "input_race"
        if fixed and routing == projection:
            race = "fixed_input_race"
        if "native" in observed and case == race:
            return {**value, "hash": "0" * 64}
        return value

    def fresh_proof():
        observed.append("native")
        if case == "native_guard":
            return {**native(), "guarded_rules_match": False}
        if case == "receipt_race":
            change_receipt(updated_at="another-owner")
        if case == "checkpoint_race":
            changed = json.loads(checkpoint.read_text())
            changed["auto_selection_after"]["selection_decision_id"] = "another-decision"
            checkpoint.write_text(json.dumps(changed))
        if case == "selection_race":
            with db_session() as connection:
                connection.execute("UPDATE routing_global_state SET active_auto_server_id=NULL WHERE id=1")
        if case == "api_race":
            api = servers.get_routing_global_state(expire_ttl=False)
            api["updated_at"] = "changed"
            api["active_auto_server_id"] = None
        if case in {"marker_race", "revision_race", "digest_race"}:
            change_marker()
        return native()

    def track_write(**kwargs):
        observed.append("write")
        assert xray_subscription_service.xray_writer_guard_is_held()
        return write(**kwargs)

    def publish_with_boundary(**kwargs):
        pending, saved = kwargs["staged_publication"]
        if case == "exact":
            def pinned(**changes):
                return xray_subscription_service._pin_staged_receipt_profile(pending, {**saved, **changes}) is not None

            with monkeypatch.context() as patch:
                patch.setitem(pending, "inventory_admission", object())
                assert not pinned()
            for excluded in ({"fixed_workflow_revision": 1}, {"fixed_routing_snapshot": {}},
                             {"fixed_origin_selection_revision": 1}, {"operation_mode": "proof_only_generation_admission"},
                             {"selection_verification_required": True}, {"supersession": {}},
                             {"phase": "restore_started"}, {"phase": "selection_verified"}):
                assert not pinned(**excluded)
            if fixed:
                assert pinned()
                values = pending["result_values"]
                for name, key in (("transition", "applied_transition"), ("final", "applied_final_mihomo")):
                    validation = values["staged_generation"]["native_validation"][name]
                    with monkeypatch.context() as patch:
                        patch.setitem(validation, "runtime_noop_proof_required", True)
                        patch.setitem(values[key], "runtime_verified", None)
                        assert not pinned()
                        patch.setitem(validation, "runtime_noop_proof_required", False)
                        patch.setitem(values[key], "runtime_verified", True)
                        assert not pinned()
                        patch.setitem(values[key], "runtime_verified", None)
                        patch.setitem(values[key], "selection_revision", None)
                        assert not pinned()
        if case == "runtime_action":
            pending["result_values"]["applied_transition"]["container"]["action"] = "restart"
        if case == "ordinary_none":
            change_receipt(fingerprint_hash=current()["hash"])
        if case == "ordinary_fixed":
            change_receipt(fingerprint_hash=ordinary_fixed)
        if case == "stale_input":
            change_receipt(fingerprint_hash="0" * 64)
        if case == "receipt_flags":
            change_receipt(subrule_config_guard_match=False)
        if case == "version":
            change_receipt(udp_policy_version=-1)
        if case == "incarnation":
            change_receipt(runtime_incarnation="stale")
        with monkeypatch.context() as patch:
            patch.setattr(fingerprints, "current_mihomo_input_fingerprint", read_input)
            patch.setattr(mihomo_reconcile, "_native_udp_policy_proof", fresh_proof)
            patch.setattr(fingerprints, "write_mihomo_reconcile_fingerprint_state", track_write)
            if fixed:
                patch.setattr(xray_subscription_service, "_verify_generation_selection_readback", read_target)
            if case == "api_race":
                api = servers.get_routing_global_state(expire_ttl=False)
                patch.setattr(servers, "get_routing_global_state", lambda *, expire_ttl: api if not expire_ttl else None)
            return publish(**kwargs)

    monkeypatch.setattr(xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt", publish_with_boundary)
    for _ in range(2 if case == "exact" else 1):
        observed.clear()
        before = path.read_bytes()
        result = bootstrap.recover_startup_xray_subscription_profiles()
        with db_session() as connection:
            stored = connection.execute("SELECT value_json FROM settings WHERE key=?",
                                        (subscription.SUBSCRIPTION_NATIVE_GENERATION_KEY,)).fetchone()
        if json.loads(stored["value_json"]) != marker:
            pytest.fail("startup replaced the generation marker")
        assert adapter._runner.reload_count == reloads
        if case.endswith("_race") or case == "native_guard":
            assert observed == ([] if case == "first_receipt_race" else ["native"])
            assert result["status"] == "pending" and checkpoint.exists(), result
            assert result["error_code"] == "MIHOMO_UDP_POLICY_RECEIPT_UNCONFIRMED"
            assert "staged_publication_receipt" not in result
            if case.endswith("receipt_race"):
                assert fingerprints._load_state()["updated_at"] == "another-owner"
            elif path.read_bytes() != before:
                pytest.fail("failed publication modified the existing receipt")
            return
        assert bootstrap._has_completed_staged_xray_publication(result), result
        assert not checkpoint.exists() and result["final_mihomo_reconcile"]["skipped"] is True
        assert observed == ["native", "write"]
        receipt = fingerprints._load_state()
        assert receipt["reconcile_reason"] == "xray_staged_generation"
        assert receipt["fingerprint_hash"] == (routed if case in {"exact", "stale_manifest"} else ordinary)
        if case == "exact":
            proof = json.loads(stored["value_json"])["native_proof"]["mihomo"]
            live = xray_subscription_service._capture_generation_auto_selection()
            current_hash = current(live["routing"])["hash"]
            assert proof["input_fingerprint_sha256"] == current_hash == routed
            assert proof["runtime_receipt_fingerprint_sha256"] == receipt["fingerprint_hash"] == routed
            assert proof["config_sha256"] == proof["runtime_receipt_config_sha256"] == receipt["active_config_hash"]
            for stage in ("xray", "transition_mihomo", "final_mihomo"):
                assert result["generation_apply"][stage]["stage"] == "unchanged"
        if case == "stale_manifest":
            assert not native_proof._valid_native_generation_proof(
                marker["native_proof"], generation=marker, inventory_digest=marker["candidate_digest"],
            )


@pytest.mark.parametrize("case", [
    None, "input_fingerprint_sha256", "runtime_receipt_fingerprint_sha256", "config_sha256", "runtime_receipt_config_sha256",
    "provider_error",
])
def test_fixed_refresh_promotes_changed_peer_once_then_republishes_equal_inventory(monkeypatch, tmp_path, case):
    from copy import deepcopy
    from fwrouter_api.services import bootstrap, native_proof, subscription, subscription_pipeline
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprints
    from fwrouter_api.services import xray_generation_observation as observations
    from fwrouter_api.services.core_intent import read_core_intent_revision

    monkeypatch.setattr(subscription_pipeline, "resolve_mihomo_validator_image_id", lambda: None)
    adapter, checkpoint, marker = _seed_staged_proof_only_owner(monkeypatch, tmp_path, prepare_fixed_target=True)
    _seed_server("new-peer", raw={"name": "new-peer", "type": "socks5", "server": "198.18.0.10", "port": 12345})
    with db_session() as connection:
        connection.execute("UPDATE servers SET provider_name='subscription' WHERE server_id='new-peer'")
        connection.execute("UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
                           "apply_state='clean' WHERE module_name='core'")
        connection.execute("UPDATE routing_global_state SET server_mode='fixed', desired_fixed_server_id='server-1', "
                           "applied_fixed_server_id='server-1', fixed_server_until='2099-01-01' WHERE id=1")
        core_revision = read_core_intent_revision(connection)
        connection.execute("INSERT INTO apply_versions (apply_id, manifest_path, status, created_at, core_intent_revision) "
                           "VALUES ('fixed-owner', 'fixture', 'applied', '2099', ?)", (core_revision,))
    _set_generation_selector_readback(monkeypatch, fixed=True)
    monkeypatch.setattr(xray_subscription_service, "_collect_generation_admission_core_native_proof", lambda: {
        "ok": True, "apply_id": "fixed-owner", "manifest_hash": "1" * 64,
        "enforcement_level": "global_vpn_enforced", "live_global_mode": "vpn",
    })
    monkeypatch.setattr(subscription_pipeline, "_maybe_select_vpn_auto_after_refresh",
                        lambda **kw: pytest.fail("ordinary fixed refresh must not run a selector"))
    captures = []
    mismatch = case if case != "provider_error" else None
    if case == "provider_error":
        import sqlite3
        from fwrouter_api.services import provider_managed
        attempts, terminals, logs = [], [], []

        def fail_once(prepared):
            attempts.append("provider")
            if len(attempts) == 1:
                raise sqlite3.OperationalError("synthetic write failure")

        monkeypatch.setattr(provider_managed, "record_provider_applied", fail_once)
        monkeypatch.setattr(subscription_pipeline, "_write_subscription_terminal_event", lambda result: terminals.append(dict(result)))
        monkeypatch.setattr(subscription_pipeline, "write_technical_log", lambda **kw: logs.append(kw))
        monkeypatch.setattr(subscription_pipeline, "_promote_subscription_inventory_generation", lambda *a: pytest.fail("outer write"))

    def capture(*, expected_digest, expected_revision):
        selection = observations.capture_generation_selection()
        fixed = observations.fixed_routing_projection(selection["routing"])
        state = fingerprints._load_state()
        assert state["fingerprint_hash"] == fingerprints.current_mihomo_input_fingerprint(fixed)["hash"]
        assert state["fingerprint_hash"] != fingerprints.current_mihomo_input_fingerprint()["hash"]
        proof = deepcopy(marker["native_proof"])
        proof.update(inventory_digest=expected_digest, generation_revision=expected_revision)
        proof["core"].update(core_intent_revision=core_revision, selection_revision=selection["selection_revision"],
                             latest_apply_id_sha256=hashlib.sha256(b"fixed-owner").hexdigest())
        proof["xray"].update(config_sha256=adapter.get_runtime_config_sha256(),
                             runtime_config_sha256=adapter.get_runtime_config_sha256())
        proof["mihomo"].update(input_fingerprint_sha256=state["fingerprint_hash"],
                               runtime_receipt_fingerprint_sha256=state["fingerprint_hash"],
                               config_sha256=state["active_config_hash"], runtime_receipt_config_sha256=state["active_config_hash"])
        if mismatch:
            proof["mihomo"][mismatch] = "f" * 64
        captures.append(proof)
        return {"status": "PASS", "proof": proof}

    def runtime_identity():
        return (
            adapter.get_runtime_config_sha256(), fingerprints.active_config_hash(),
            adapter.get_runtime_incarnation(), fingerprints._current_runtime_incarnation(),
        )

    monkeypatch.setattr(native_proof, "capture_native_generation_proof", capture)
    for index, status in enumerate(("pending", "verified"), 1):
        with db_session() as connection:
            subscription._write_subscription_inventory_candidate(connection)
        before = subscription.get_subscription_native_generation_state()
        assert before["status"] == status and before["candidate_digest"] != marker["candidate_digest"]
        unchanged_refresh = case is None and index == 2
        if unchanged_refresh:
            identity_before = runtime_identity()
            assert all(identity_before)
            reloads_before = adapter._runner.reload_count
        result = subscription_pipeline.apply_prepared_subscription_refresh(
            {"ok": True, "refresh": {"ok": True, "stage": "inventory_synced"}},
        )
        if unchanged_refresh:
            assert runtime_identity() == identity_before
            assert adapter._runner.reload_count == reloads_before
            assert result["container_restarted"] is False
            for stage in ("xray", "transition_mihomo", "final_mihomo"):
                assert result["xray_profile_reconcile"]["generation_apply"][stage]["stage"] == "unchanged"
        if mismatch:
            assert len(captures) == 1 and not result["ok"] and checkpoint.exists(), result
            assert result["error"]["code"] == "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED"
            assert subscription.get_subscription_native_generation_state() == before
            return
        assert bootstrap._has_completed_staged_xray_publication(result["xray_profile_reconcile"])
        assert len(captures) == index and not checkpoint.exists()
        with db_session() as connection:
            stored = subscription._read_subscription_native_generation(connection)
        assert stored["verified_revision"] == before["candidate_revision"]
        assert stored["verified_digest"] == before["candidate_digest"] and stored["native_proof"] == captures[-1]
        if case == "provider_error":
            assert attempts == ["provider"] and len(terminals) == len(logs) == 1
            assert logs[0]["event_type"] == "subscription_refresh_partial"
            assert terminals[0]["outcome"] == result["outcome"] == "partial"
            assert not result["ok"] and not result["applied"] and not result["runtime_verified"]
            assert result["runtime_outcome"] == "unverified" and result["reconcile_pending"]
            return
        assert result["ok"] and result["runtime_verified"], result
        assert result["inventory_generation_promotion"] == result["xray_profile_reconcile"]["inventory_generation_promotion"]


def test_staged_publication_promotes_the_exact_claimed_inventory_generation(
    monkeypatch, tmp_path: Path,
) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    checkpoint.unlink()
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.adapters.subscription import SubscriptionServer
    from fwrouter_api.services import subscription

    source_url = "http://127.0.0.1:9/staged-publication"
    server = SubscriptionServer(
        server_id="staged-publication-node",
        server_name="Staged publication node",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="staged-publication-identity",
        parser_format="fixture",
        source_format="test",
        runtime_name="staged-publication-node",
    )
    subscription._upsert_subscription_servers(
        [server], servers_by_url={source_url: [server]},
    )
    with xray_writer_guard():
        admission = subscription._claim_subscription_inventory_admission()
    assert admission is not None

    def verify_selection():
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        checkpoint_state = json.loads(
            xray_subscription_service._xray_generation_checkpoint_path(adapter).read_text()
        )
        with db_session() as connection:
            revision = read_selection_revision(connection)
        return {
            "ok": revision == checkpoint_state["selection_revision"],
            "operation_id": checkpoint_state["generation_id"],
            "selection_revision": revision,
        }

    result = xray_subscription_service._reconcile_xray_subscription_profile_nodes_guarded(
        requested_by="pytest-staged-inventory-publication",
        include_vpn_auto=True,
        verification_callback=verify_selection,
        _inventory_admission=admission,
        _defer_selection_verification=False,
    )

    generation = subscription.get_subscription_native_generation_state()
    assert result["ok"] is True, result
    assert result["inventory_generation_promotion"]["ok"] is True
    assert generation["status"] == "verified"
    assert generation["candidate_digest"] == admission.digest
    assert generation["verified_digest"] == admission.digest
    assert generation["candidate_revision"] == admission.revision
    assert generation["verified_revision"] == admission.revision
    assert not xray_subscription_service._xray_generation_checkpoint_path(adapter).exists()


def test_staged_publication_refuses_stale_inventory_admission_without_promotion(
    monkeypatch, tmp_path: Path,
) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    checkpoint.unlink()

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.adapters.subscription import SubscriptionServer
    from fwrouter_api.services import subscription

    source_url = "http://127.0.0.1:9/stale-staged-publication"

    def server(server_id: str) -> SubscriptionServer:
        return SubscriptionServer(
            server_id=server_id,
            server_name=server_id,
            provider_name="subscription",
            country_code=None,
            region=None,
            raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
            protocol="vless",
            host="127.0.0.1",
            port=443,
            raw_identity=f"identity-{server_id}",
            parser_format="fixture",
            source_format="test",
            runtime_name=server_id,
        )

    subscription._upsert_subscription_servers(
        [server("stale-admission-first")],
        servers_by_url={source_url: [server("stale-admission-first")]},
    )
    with xray_writer_guard():
        stale_admission = subscription._claim_subscription_inventory_admission()
    assert stale_admission is not None

    subscription._upsert_subscription_servers(
        [server("stale-admission-second")],
        servers_by_url={source_url: [server("stale-admission-second")]},
    )

    result = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-stale-staged-inventory-publication",
        include_vpn_auto=True,
        _inventory_admission=stale_admission,
    )
    generation = subscription.get_subscription_native_generation_state()

    assert result["ok"] is False
    assert result["stage"] == "inventory_generation_admission"
    assert result["error_code"] == "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"
    assert generation["status"] == "pending"
    assert generation["candidate_revision"] > stale_admission.revision
    assert generation["verified_digest"] is None
    assert xray_subscription_service._xray_generation_checkpoint_path(adapter).exists() is False


def test_explicit_migration_supersession_admits_pending_inventory_for_fresh_generation(
    monkeypatch, tmp_path: Path,
) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    from fwrouter_api.adapters.subscription import SubscriptionServer
    from fwrouter_api.services import subscription

    # Capture a durable pre-guard checkpoint, then recover it through the
    # production owner before admitting a new inventory candidate. Reinstalling
    # these exact bytes below models an upgrade snapshot already written by an
    # older release; it is not an ordinary current-version writer operation.
    old_checkpoint = checkpoint.read_bytes()
    checkpoint_sha256 = hashlib.sha256(old_checkpoint).hexdigest()
    source_url = "http://127.0.0.1:9/migration-supersession"
    server = SubscriptionServer(
        server_id="migration-supersession-node",
        server_name="Migration supersession node",
        provider_name="subscription",
        country_code=None,
        region=None,
        raw={"protocol": "vless", "host": "127.0.0.1", "port": 443},
        protocol="vless",
        host="127.0.0.1",
        port=443,
        raw_identity="migration-supersession-identity",
        parser_format="fixture",
        source_format="test",
        runtime_name="migration-supersession-node",
    )
    before_block = subscription.get_subscription_native_generation_state()
    reloads_before_block = adapter._runner.reload_count
    with pytest.raises(subscription.SubscriptionInventoryGenerationBlocked):
        subscription._upsert_subscription_servers(
            [server], servers_by_url={source_url: [server]},
        )
    assert subscription.get_subscription_native_generation_state() == before_block
    assert adapter._runner.reload_count == reloads_before_block
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM servers WHERE server_id='migration-supersession-node'",
        ).fetchone() is None

    recovered = xray_subscription_service.recover_xray_generation_checkpoint_before_inventory_refresh()
    assert recovered.get("ok") is True, recovered
    assert not checkpoint.exists()
    subscription._upsert_subscription_servers(
        [server], servers_by_url={source_url: [server]},
    )
    pending_generation = subscription.get_subscription_native_generation_state()
    assert pending_generation["status"] == "pending"
    # Historical durable state fixture: the old unresolved checkpoint was
    # persisted before the candidate refresh and is restored only while this
    # isolated test owns the synthetic state directory.
    checkpoint.write_bytes(old_checkpoint)
    checkpoint.chmod(0o600)
    reloads_before_denials = adapter._runner.reload_count
    claims = []
    real_claim = subscription._claim_subscription_inventory_admission

    def tracked_claim():
        admission = real_claim()
        claims.append(admission)
        return admission

    monkeypatch.setattr(subscription, "_claim_subscription_inventory_admission", tracked_claim)
    generic = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-unqualified-pending-inventory", include_vpn_auto=True,
    )
    assert generic["ok"] is False
    assert generic["error_code"] == "XRAY_GENERATION_INVENTORY_ADMISSION_REQUIRED", generic
    assert claims == []
    assert adapter._runner.reload_count == reloads_before_denials
    assert hashlib.sha256(checkpoint.read_bytes()).hexdigest() == checkpoint_sha256
    plan_sha256 = "a" * 64
    monkeypatch.setattr(
        xray_subscription_service, "_identity_migration_ledger_matches",
        lambda **_kwargs: 1,
    )
    wrong_sha = ("0" if checkpoint_sha256[0] != "0" else "1") + checkpoint_sha256[1:]
    stale = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-stale-migration-supersession",
        include_vpn_auto=True,
        _supersede_checkpoint_sha256=wrong_sha,
        _migration_plan_sha256=plan_sha256,
    )
    assert stale["ok"] is False
    assert stale["error_code"] == "XRAY_SUPERSESSION_CHECKPOINT_STALE"
    assert claims == []
    assert adapter._runner.reload_count == reloads_before_denials
    assert hashlib.sha256(checkpoint.read_bytes()).hexdigest() == checkpoint_sha256

    def verify_selection(*, operation_id: str, expected_selection_revision: int):
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        with db_session() as connection:
            revision = read_selection_revision(connection)
        return {
            "ok": revision == expected_selection_revision,
            "operation_id": operation_id,
            "selection_revision": revision,
        }

    result = xray_subscription_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest-reviewed-migration-supersession",
        include_vpn_auto=True,
        verification_callback=verify_selection,
        _supersede_checkpoint_sha256=checkpoint_sha256,
        _migration_plan_sha256=plan_sha256,
    )

    verified_generation = subscription.get_subscription_native_generation_state()
    assert result["ok"] is True, result
    assert len(claims) == 1
    assert claims[0].digest == pending_generation["candidate_digest"]
    assert claims[0].revision == pending_generation["candidate_revision"]
    assert result["inventory_generation_promotion"]["ok"] is True
    assert verified_generation["status"] == "verified"
    assert verified_generation["candidate_digest"] == pending_generation["candidate_digest"]
    assert verified_generation["verified_digest"] == pending_generation["candidate_digest"]
    assert verified_generation["candidate_revision"] == pending_generation["candidate_revision"]
    assert verified_generation["verified_revision"] == pending_generation["candidate_revision"]
    assert not xray_subscription_service._xray_generation_checkpoint_path(adapter).exists()
    archived = (checkpoint.parent / "checkpoint-archive"
                / f"generation-checkpoint-{checkpoint_sha256}.json")
    assert archived.is_file()


def test_current_recovery_rejects_persisted_public_node_with_wrong_server(monkeypatch, tmp_path: Path) -> None:
    adapter, checkpoint = _seed_current_generation_for_recovery(monkeypatch, tmp_path)
    previous_calls = list(adapter._runner.calls)
    with db_session() as connection:
        row = connection.execute(
            "SELECT token, nodes_json FROM subscription_profile_snapshots WHERE runtime_verified_at IS NOT NULL LIMIT 1",
        ).fetchone()
        assert row is not None
        nodes = json.loads(row["nodes_json"])
        assert nodes
        nodes[0]["server_id"] = "stale-server-target"
        connection.execute(
            "UPDATE subscription_profile_snapshots SET nodes_json = ? WHERE token = ?",
            (json.dumps(nodes), row["token"]),
        )

    result = xray_subscription_service._recover_checkpoint_from_current_projection(adapter, checkpoint)

    assert result["ok"] is False
    assert result["reason"] == "committed_projection_mismatch"
    assert adapter._runner.calls == previous_calls
    assert checkpoint.exists()


@pytest.mark.parametrize("failure", ["loaded_users", "missing_checkpoint", "transition_incarnation"])
def test_non_deferred_staged_generation_requires_native_user_readback_before_publication(
    monkeypatch, tmp_path: Path, failure: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service, "build_runtime_enforcement_state",
        lambda: {"supported_modes": {"direct": True, "selective": False, "vpn": True},
                "enforcement_level": "global_vpn_enforced", "traffic_enforcement_guaranteed": True},
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="no-callback", token="no-callback")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    if failure == "loaded_users":
        runner.loaded_users_stdout = json.dumps({"users": [{
            "email": "unexpected@example.test",
            "account": {"_TypedMessage_": "xray.proxy.vless.Account", "id": "33333333-3333-4333-8333-333333333333"},
        }]})
    elif failure == "missing_checkpoint":
        record = xray_subscription_service._record_xray_generation_derived_rows
        def remove_checkpoint_after_projection(path: Path, *, phase: str):
            record(path, phase=phase)
            if phase == "projections_cleaned":
                path.unlink()
        monkeypatch.setattr(xray_subscription_service, "_record_xray_generation_derived_rows", remove_checkpoint_after_projection)
    else:
        from fwrouter_api.services import mihomo_runtime

        prepare = xray_subscription_service._stage_profile_native_candidates
        def stage_with_representative(**kwargs):
            staged = prepare(**kwargs)
            if staged["ok"]:
                staged["native_validation"]["final"]["write"]["effective_candidate_reused"] = True
            return staged
        monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", stage_with_representative)
        update = xray_subscription_service._update_xray_generation_checkpoint
        def update_without_incarnation(path, *, phase, **kwargs):
            if phase != "transition_applied":
                return update(path, phase=phase, **kwargs)
            with monkeypatch.context() as patch:
                patch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda: None)
                return update(path, phase=phase, **kwargs)
        monkeypatch.setattr(xray_subscription_service, "_update_xray_generation_checkpoint", update_without_incarnation)
    adapter = _build_adapter(tmp_path, runner=runner)
    _patch_xray_adapters(monkeypatch, adapter)

    result = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert result["ok"] is False
    assert result["status"] == "pending", result
    if failure == "transition_incarnation":
        assert result["error_code"] == "MIHOMO_SEMANTIC_NOOP_RUNTIME_UNVERIFIED"
        checkpoint = xray_subscription_service._xray_generation_checkpoint_path(adapter)
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert data["phase"] == "transition_applied"
        assert len(data["staged_generation"]["mihomo_transition_sha256"]) == 64
        assert data["mihomo_runtime_incarnation"] is None
        assert runner.reload_count == 0
        return
    assert result["error_code"] == (
        "XRAY_GENERATION_RUNTIME_READBACK_FAILED" if failure == "loaded_users"
        else "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE"
    )
    checkpoint = xray_subscription_service._xray_generation_checkpoint_path(adapter)
    assert checkpoint.exists() is (failure == "loaded_users")
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT 1 FROM subscription_profile_snapshots WHERE token = ?",
            ("no-callback",),
        ).fetchone()
    assert snapshot is None


class _FinalizerRuntimeAdapter:
    def __init__(self, config_path: Path, candidate_sha: str, identities, loaded=None) -> None:
        self.config_path = config_path
        self.candidate_sha = candidate_sha
        self.identities = list(identities if loaded is None else loaded)

    def get_runtime_incarnation(self) -> str:
        return "xray-finalized-running"

    def get_runtime_config_sha256(self) -> str:
        return self.candidate_sha

    def list_loaded_client_identities(self):
        return list(self.identities)


def _finalizer_pending(monkeypatch, tmp_path: Path, *, loaded=None):
    identities = [("11111111-1111-4111-8111-111111111111", "generation@example.test")]
    config_path = tmp_path / "xray-config.json"
    config_path.write_text("native-tested-generation", encoding="utf-8")
    candidate_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    mihomo_path = tmp_path / "mihomo-final.yaml"
    mihomo_path.write_text("mihomo-finalized", encoding="utf-8")
    from fwrouter_api.services import mihomo_config as mihomo_config_module
    import fwrouter_api.services.mihomo_runtime as mihomo_runtime_module
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
    monkeypatch.setattr(mihomo_config_module, "_resolved_base_config_path", lambda: mihomo_path)
    monkeypatch.setattr(mihomo_runtime_module, "get_mihomo_runtime_incarnation", lambda: "mihomo-finalized-running")
    with db_session() as connection:
        selection_revision = read_selection_fence(connection)["revision"]
    checkpoint = tmp_path / "generation-checkpoint.json"
    checkpoint.write_text(json.dumps({
        "generation_id": "generation-test",
        "subscription_snapshots": {"generation-test": None},
        "phase": "selection_verified", "xray_runtime_incarnation_after": "xray-finalized-running",
        "mihomo_runtime_incarnation": "mihomo-finalized-running",
        "selection_revision": selection_revision,
        "source_fingerprint": xray_subscription_service._generation_source_fingerprint(),
        "derived_source_fingerprint": xray_subscription_service._generation_source_fingerprint(),
        "staged_generation": {"mihomo_final_sha256": hashlib.sha256(mihomo_path.read_bytes()).hexdigest()},
    }), encoding="utf-8")
    pending = {
        "checkpoint_path": str(checkpoint),
        "adapter": _FinalizerRuntimeAdapter(config_path, candidate_sha, identities, loaded),
        "result_values": {
            "applied_transition": {"ok": True}, "applied_xray": type("Result", (), {"details": {"ok": True}})(),
            "applied_final_mihomo": {"ok": True}, "desired_nodes": [], "created": [], "deleted": [],
            "recreated": [], "reconcile_details": {}, "materialize_result": {"ok": True},
            "staged_generation": {
                "xray_candidate_sha256": candidate_sha,
                "native_validation": {"xray": {"expected_client_identities": identities}},
            },
        },
        "materialize": True, "promote_public_profile": True,
        "subscription_nodes": [], "affected_profile_tokens": ["generation-test"],
    }
    return pending, checkpoint


def test_staged_generation_finalizer_returns_success_and_closes_checkpoint_last(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    publication_order = []
    promote = xray_subscription_service.promote_runtime_verified_subscription_nodes
    monkeypatch.setattr(
        xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: publication_order.append("receipt") or True,
    )
    monkeypatch.setattr(
        xray_subscription_service, "promote_runtime_verified_subscription_nodes",
        lambda *args, **kwargs: (
            publication_order.append("public_profile") or promote(*args, **kwargs)
        ),
    )
    result = xray_subscription_service._finalize_xray_profile_publication(
        pending, {"ok": True, "operation_id": "generation-test",
                  "selection_revision": json.loads(checkpoint.read_text())["selection_revision"]},
    )

    assert result["ok"] is True
    assert publication_order == ["receipt", "public_profile"]
    assert result["generation_apply"]["public_snapshots_changed"] is True
    assert not checkpoint.exists()
    assert result["staged_publication_receipt"] == {
        "schema": 1,
        "staged_native_publication_complete": True,
    }
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT nodes_json FROM subscription_profile_snapshots WHERE token = ?", ("generation-test",),
        ).fetchone()
    assert snapshot["nodes_json"] == "[]"


def test_staged_generation_finalizer_keeps_checkpoint_on_publication_failure(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    monkeypatch.setattr(
        xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        xray_subscription_service, "_xray_generation_snapshots_changed",
        lambda _path: (_ for _ in ()).throw(RuntimeError("injected publication readback failure")),
    )

    try:
        xray_subscription_service._finalize_xray_profile_publication(pending, {"ok": True})
    except RuntimeError as exc:
        assert "injected publication readback failure" in str(exc)
    else:
        raise AssertionError("expected injected publication readback failure")

    assert checkpoint.exists()


def test_staged_generation_finalizer_requires_udp_receipt_before_publication(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    promoted = []
    monkeypatch.setattr(
        xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: False,
    )
    monkeypatch.setattr(
        xray_subscription_service, "promote_runtime_verified_subscription_nodes",
        lambda *_args, **_kwargs: promoted.append(True) or {"profiles_count": 1, "nodes_count": 0},
    )

    result = xray_subscription_service._finalize_xray_profile_publication(
        pending, {"ok": True, "operation_id": "generation-test",
                 "selection_revision": json.loads(checkpoint.read_text())["selection_revision"]},
    )

    assert result["ok"] is False
    assert result["error_code"] == "MIHOMO_UDP_POLICY_RECEIPT_UNCONFIRMED"
    assert result["last_good_retained"] is True
    assert "runtime_verified" not in result
    assert "staged_publication_receipt" not in result
    assert checkpoint.exists()
    assert promoted == []
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT nodes_json FROM subscription_profile_snapshots WHERE token = ?", ("generation-test",),
        ).fetchone()
    assert snapshot is None


def test_staged_generation_finalizer_keeps_pending_fixed_response_contract(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    value = json.loads(checkpoint.read_text(encoding="utf-8"))
    value["fixed_routing_snapshot"] = {"server_mode": "fixed"}
    value["fixed_workflow_revision"] = 7
    checkpoint.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(
        xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: False,
    )

    result = xray_subscription_service._finalize_xray_profile_publication(
        pending,
        {"ok": True, "operation_id": "generation-test",
         "selection_revision": value["selection_revision"]},
    )

    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["last_good_retained"] is True
    assert "runtime_verified" not in result
    assert checkpoint.exists()


def test_staged_generation_finalizer_emits_completion_only_after_durable_checkpoint_closure(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    monkeypatch.setattr(
        xray_subscription_service,
        "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: True,
    )
    real_fsync_directory = xray_subscription_service._fsync_directory
    observed_checkpoint_closed_at_fsync: list[bool] = []

    def observe_checkpoint_closure(path: Path) -> None:
        observed_checkpoint_closed_at_fsync.append(not checkpoint.exists())
        real_fsync_directory(path)

    monkeypatch.setattr(xray_subscription_service, "_fsync_directory", observe_checkpoint_closure)
    result = xray_subscription_service._finalize_xray_profile_publication(
        pending,
        {"ok": True, "operation_id": "generation-test",
         "selection_revision": json.loads(checkpoint.read_text())["selection_revision"]},
    )

    assert observed_checkpoint_closed_at_fsync
    assert observed_checkpoint_closed_at_fsync[-1] is True
    assert not checkpoint.exists()
    assert result["staged_publication_receipt"] == {
        "schema": 1,
        "staged_native_publication_complete": True,
    }


@pytest.mark.parametrize("failure", ["unlink", "directory_fsync"])
def test_staged_generation_finalizer_does_not_return_completion_when_checkpoint_closure_fails(
    monkeypatch, tmp_path: Path, failure: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path)
    monkeypatch.setattr(
        xray_subscription_service,
        "_publish_xray_generation_mihomo_udp_receipt",
        lambda **_kwargs: True,
    )
    if failure == "unlink":
        original_unlink = Path.unlink

        def fail_checkpoint_unlink(path: Path, *args, **kwargs) -> None:
            if path == checkpoint:
                raise OSError("injected checkpoint unlink failure")
            original_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_checkpoint_unlink)
    else:
        real_fsync_directory = xray_subscription_service._fsync_directory

        def fail_final_directory_fsync(path: Path) -> None:
            # Earlier fsyncs persist the postimage/checkpoint and must succeed.
            # Fail only the durability barrier after the checkpoint unlink.
            if not checkpoint.exists():
                raise OSError("injected checkpoint directory fsync failure")
            real_fsync_directory(path)

        monkeypatch.setattr(
            xray_subscription_service,
            "_fsync_directory",
            fail_final_directory_fsync,
        )

    with pytest.raises(OSError, match="injected checkpoint"):
        xray_subscription_service._finalize_xray_profile_publication(
            pending,
            {"ok": True, "operation_id": "generation-test",
             "selection_revision": json.loads(checkpoint.read_text())["selection_revision"]},
        )

    assert checkpoint.exists() is (failure == "unlink")


@pytest.mark.parametrize(
    "failure",
    ["success", "success_no_callback", "revision", "source", "incarnation", "active_hash",
     "fingerprint_after_proof", "checkpoint_after_proof", "native_proof", "native_selector",
     "native_guards", "callback_false", "receipt_write", "unheld", "wrong_token"],
)
def test_staged_generation_udp_receipt_requires_fresh_owned_native_proof(
    monkeypatch, tmp_path: Path, failure: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import mihomo_config as mihomo_config_module
    from fwrouter_api.services import mihomo_reconcile as mihomo_reconcile_module
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprint_module
    from fwrouter_api.services import mihomo_runtime as mihomo_runtime_module
    from fwrouter_api.services import vpn_auto_selection_state as selection_state_module

    mihomo_path = tmp_path / "mihomo-final.yaml"
    mihomo_path.write_text("final-generation-config", encoding="utf-8")
    active_hash = hashlib.sha256(mihomo_path.read_bytes()).hexdigest()
    source_fingerprint = xray_subscription_service._generation_source_fingerprint()
    with db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        revision = read_selection_fence(connection)["revision"]
    checkpoint = tmp_path / "generation-checkpoint.json"
    checkpoint.write_text(json.dumps({
        "generation_id": "owned-generation",
        "selection_revision": revision,
        "mihomo_runtime_incarnation": "mihomo-incarnation",
        "derived_source_fingerprint": source_fingerprint,
        "staged_generation": {"mihomo_final_sha256": active_hash},
        "selection_verification_required": failure != "success_no_callback",
    }), encoding="utf-8")
    monkeypatch.setattr(
        xray_subscription_service, "xray_writer_guard_is_held",
        lambda: failure != "unheld",
    )
    monkeypatch.setattr(mihomo_config_module, "_resolved_base_config_path", lambda: mihomo_path)
    monkeypatch.setattr(
        mihomo_runtime_module, "get_mihomo_runtime_incarnation",
        lambda: "stale-incarnation" if failure == "incarnation" else "mihomo-incarnation",
    )
    monkeypatch.setattr(
        xray_subscription_service, "_generation_source_fingerprint",
        lambda: "changed-source" if failure == "source" else source_fingerprint,
    )
    real_read_selection_fence = selection_state_module.read_selection_fence
    monkeypatch.setattr(
        selection_state_module, "read_selection_fence",
        lambda connection: ({"revision": revision + 1} if failure == "revision"
                            else real_read_selection_fence(connection)),
    )
    fingerprint_calls = {"count": 0}
    def current_fingerprint():
        fingerprint_calls["count"] += 1
        value = "changed-fingerprint" if (
            failure == "fingerprint_after_proof" and fingerprint_calls["count"] >= 3
        ) else "stable-fingerprint"
        return {"hash": value}
    monkeypatch.setattr(fingerprint_module, "current_mihomo_input_fingerprint", current_fingerprint)
    proof_order = []
    def native_proof():
        proof_order.append("proof")
        if failure == "checkpoint_after_proof":
            changed_checkpoint = json.loads(checkpoint.read_text(encoding="utf-8"))
            changed_checkpoint["selection_revision"] = revision + 1
            checkpoint.write_text(json.dumps(changed_checkpoint), encoding="utf-8")
        return {
            "ok": failure != "native_proof",
            "native_top_level_rules_match": True,
            "selector_membership_matches": failure != "native_selector",
            "guarded_rules_match": failure != "native_guards",
        }
    monkeypatch.setattr(mihomo_reconcile_module, "_native_udp_policy_proof", native_proof)
    writes = []
    def write_receipt(**kwargs):
        writes.append(kwargs)
        proof_order.append("receipt")
        return failure != "receipt_write"
    monkeypatch.setattr(fingerprint_module, "write_mihomo_reconcile_fingerprint_state", write_receipt)

    result = xray_subscription_service._publish_xray_generation_mihomo_udp_receipt(
        checkpoint_path=checkpoint,
        verification=(
            {} if failure == "success_no_callback" else
            {"ok": False, "operation_id": "owned-generation", "selection_revision": revision}
            if failure == "callback_false" else
            {"ok": True,
             "operation_id": "wrong-generation" if failure == "wrong_token" else "owned-generation",
             "selection_revision": revision}
        ),
        expected_source=source_fingerprint,
        expected_revision=revision,
        expected_mihomo_runtime="mihomo-incarnation",
        expected_mihomo_sha=("wrong-hash" if failure == "active_hash" else active_hash),
    )

    assert result is (failure in {"success", "success_no_callback"})
    assert checkpoint.exists()
    if failure in {"revision", "source", "incarnation", "active_hash", "unheld", "wrong_token", "callback_false"}:
        assert proof_order == []
        assert writes == []
    elif failure in {"native_proof", "native_selector", "native_guards", "checkpoint_after_proof", "fingerprint_after_proof"}:
        assert proof_order == ["proof"]
        assert writes == []
    else:
        assert proof_order == ["proof", "receipt"]
        assert len(writes) == 1
        assert writes[0]["fingerprint"]["hash"] == "stable-fingerprint"


@pytest.mark.parametrize(
    "failure",
    ["success", "revision", "source", "incarnation", "active_hash", "fingerprint_after_proof",
     "checkpoint_after_proof", "native_proof", "native_selector", "native_guards", "receipt_write"],
)
def test_xray_generation_rollback_udp_receipt_requires_restored_owner_proof(
    monkeypatch, tmp_path: Path, failure: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import mihomo_config as mihomo_config_module
    from fwrouter_api.services import mihomo_reconcile as mihomo_reconcile_module
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprint_module
    from fwrouter_api.services import mihomo_runtime as mihomo_runtime_module
    from fwrouter_api.services import vpn_auto_selection_state as selection_state_module

    mihomo_path = tmp_path / "mihomo-restored.yaml"
    mihomo_path.write_text("restored-last-good-config", encoding="utf-8")
    active_hash = hashlib.sha256(mihomo_path.read_bytes()).hexdigest()
    source_fingerprint = xray_subscription_service._generation_source_fingerprint()
    with db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence
        revision = read_selection_fence(connection)["revision"]
    checkpoint = tmp_path / "generation-checkpoint.json"
    checkpoint.write_text(json.dumps({
        "generation_id": "rollback-generation",
        "phase": "restore_started",
        "source_fingerprint": source_fingerprint,
        "artifacts": {"mihomo_config": {"text": base64.b64encode(mihomo_path.read_bytes()).decode("ascii")}},
    }), encoding="utf-8")
    monkeypatch.setattr(xray_subscription_service, "xray_writer_guard_is_held", lambda: True)
    monkeypatch.setattr(mihomo_config_module, "_resolved_base_config_path", lambda: mihomo_path)
    monkeypatch.setattr(
        mihomo_runtime_module, "get_mihomo_runtime_incarnation",
        lambda: "stale-incarnation" if failure == "incarnation" else "restored-incarnation",
    )
    monkeypatch.setattr(
        xray_subscription_service, "_generation_source_fingerprint",
        lambda: "changed-source" if failure == "source" else source_fingerprint,
    )
    real_read_selection_fence = selection_state_module.read_selection_fence
    monkeypatch.setattr(
        selection_state_module, "read_selection_fence",
        lambda connection: ({"revision": revision + 1} if failure == "revision"
                            else real_read_selection_fence(connection)),
    )
    fingerprint_calls = {"count": 0}
    def current_fingerprint():
        fingerprint_calls["count"] += 1
        value = "changed-fingerprint" if (
            failure == "fingerprint_after_proof" and fingerprint_calls["count"] >= 3
        ) else "stable-fingerprint"
        return {"hash": value}
    monkeypatch.setattr(fingerprint_module, "current_mihomo_input_fingerprint", current_fingerprint)
    proof_order = []
    def native_proof():
        proof_order.append("proof")
        if failure == "checkpoint_after_proof":
            changed_checkpoint = json.loads(checkpoint.read_text(encoding="utf-8"))
            changed_checkpoint["phase"] = "superseded"
            checkpoint.write_text(json.dumps(changed_checkpoint), encoding="utf-8")
        return {
            "ok": failure != "native_proof",
            "native_top_level_rules_match": True,
            "selector_membership_matches": failure != "native_selector",
            "guarded_rules_match": failure != "native_guards",
        }
    monkeypatch.setattr(mihomo_reconcile_module, "_native_udp_policy_proof", native_proof)
    writes = []
    def write_receipt(**kwargs):
        writes.append(kwargs)
        proof_order.append("receipt")
        return failure != "receipt_write"
    monkeypatch.setattr(fingerprint_module, "write_mihomo_reconcile_fingerprint_state", write_receipt)

    result = xray_subscription_service._publish_xray_generation_rollback_mihomo_udp_receipt(
        checkpoint_path=checkpoint,
        expected_source=source_fingerprint,
        expected_revision=revision,
        expected_mihomo_runtime="restored-incarnation",
        expected_mihomo_sha=("wrong-hash" if failure == "active_hash" else active_hash),
    )

    assert result is (failure == "success")
    if failure in {"revision", "source", "incarnation", "active_hash"}:
        assert proof_order == []
        assert writes == []
    elif failure in {"native_proof", "native_selector", "native_guards", "checkpoint_after_proof", "fingerprint_after_proof"}:
        assert proof_order == ["proof"]
        assert writes == []
    else:
        assert proof_order == ["proof", "receipt"]
        assert len(writes) == 1
        assert writes[0]["result"]["reconcile_reason"] == "xray_generation_rollback"


def test_staged_generation_finalizer_rejects_wrong_loaded_users_before_publication(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="generation-test", token="generation-test")
    pending, checkpoint = _finalizer_pending(monkeypatch, tmp_path, loaded=[])

    result = xray_subscription_service._finalize_xray_profile_publication(pending, {"ok": True})

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_GENERATION_RUNTIME_READBACK_FAILED"
    assert checkpoint.exists()
    assert "staged_publication_receipt" not in result
    with db_session() as connection:
        snapshot = connection.execute(
            "SELECT nodes_json FROM subscription_profile_snapshots WHERE token = ?", ("generation-test",),
        ).fetchone()
    assert snapshot is None


def test_xray_handoff_assignment_preserves_applied_port_when_new_target_collides() -> None:
    targets = [f"target-{index}" for index in range(100)]
    pair = next(
        (old, new)
         for old in targets
         for new in targets
         if old != new
         and (_preferred_handoff_port(new), new) < (_preferred_handoff_port(old), old)
    )
    old_target, new_target = pair
    preserved_port = _preferred_handoff_port(new_target)
    assignments = build_xray_handoff_assignments(
        [
            {"selected_server_id": old_target, "handoff_proxy_name": old_target},
            {"selected_server_id": new_target, "handoff_proxy_name": new_target},
        ],
        preserve_assignments=[{
            "selected_server_id": old_target,
            "listener_name": f"listener-{old_target}",
            "listen": "172.18.0.1",
            "port": preserved_port,
            "proxy": "previous-runtime-name",
        }],
    )
    by_target = {item["selected_server_id"]: item for item in assignments}

    assert by_target[old_target]["port"] == preserved_port
    assert by_target[old_target]["listener_name"] == f"listener-{old_target}"
    assert by_target[old_target]["proxy"] == old_target
    assert by_target[new_target]["port"] != preserved_port


def test_xray_generation_stage_is_read_only_and_apply_rejects_tampered_candidate(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-existing", "email": "existing@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    before = config_path.read_bytes()
    staged_path = tmp_path / "xray-generation.candidate.json"

    staged = adapter.stage_subscription_generation(
        desired_clients=[{"client_uuid": "uuid-new", "email": "new@example.test", "alias": "new"}],
        managed_email_prefixes=["sub-"],
        bindings=[],
        client_modes=[],
        candidate_path=staged_path,
    )

    assert staged.ok is True
    assert config_path.read_bytes() == before
    staged_path.write_text(staged_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    applied = adapter.apply_staged_subscription_generation(
        staged_path,
        expected_sha256=staged.details["candidate_sha256"],
    )

    assert applied.ok is False
    assert applied.error_code == "XRAY_STAGE_CANDIDATE_CHANGED_AFTER_VALIDATION"
    assert config_path.read_bytes() == before


def test_xray_generation_stage_rejects_candidate_modified_by_native_validator(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])

    class MutatingRunner(_FakeRunner):
        def __call__(self, action: str, payload: dict[str, object]) -> XrayApplyResult:
            result = super().__call__(action, payload)
            if action == "test_config":
                Path(str(payload["path"])).write_text("{}\n", encoding="utf-8")
            return result

    adapter = _build_adapter(tmp_path, runner=MutatingRunner())
    staged = adapter.stage_subscription_generation(
        desired_clients=[],
        managed_email_prefixes=["sub-"],
        bindings=[],
        client_modes=[],
        candidate_path=tmp_path / "mutated.candidate.json",
    )

    assert staged.ok is False
    assert staged.error_code == "XRAY_STAGE_CANDIDATE_CHANGED_DURING_VALIDATION"


def _run_profile_candidate_validation_case(
    monkeypatch,
    tmp_path: Path,
    *,
    old_assignments: list[dict[str, object]],
    assignments: list[dict[str, object]],
    native_result: dict[str, object] | None = None,
    mutate_candidate: bool = False,
    image_id: str | None = "sha256:" + "a" * 64,
    input_context_changes: bool = False,
    create_transient_inventory_subject: bool = False,
):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from types import SimpleNamespace
    from fwrouter_api.services import subscription_pipeline

    config_path = tmp_path / "xray" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("{}\n", encoding="utf-8")
    native_calls: list[str] = []
    local_calls: list[str] = []
    input_context = {"hash": "a" * 64}
    if not create_transient_inventory_subject:
        monkeypatch.setattr("fwrouter_api.services.mihomo_reconcile_fingerprint.current_mihomo_input_fingerprint",
                            lambda: dict(input_context))

    class Adapter:
        def __init__(self):
            self.config_path = config_path

        def stage_subscription_generation(self, *, candidate_path: Path, **kwargs):
            candidate_path.parent.mkdir(parents=True, exist_ok=True)
            candidate_path.write_text("{}\n", encoding="utf-8")
            return SimpleNamespace(ok=True, details={"candidate_sha256": "xray-candidate"})

    def write_candidate(*, candidate_path, xray_handoff_assignments, **kwargs):
        candidate_config = {"handoffs": xray_handoff_assignments}
        candidate_path = Path(candidate_path)
        candidate_path.write_text(json.dumps(candidate_config, sort_keys=True) + "\n", encoding="utf-8")
        return {"candidate_path": str(candidate_path), "_candidate_config": candidate_config}

    def validate_local(*, candidate_path, candidate_config):
        local_calls.append(str(candidate_path))
        return {"ok": True, "structure_checked": True}

    def validate_native(candidate_path, *, image_reference=None):
        native_calls.append(str(candidate_path))
        if input_context_changes and Path(candidate_path).name == "mihomo-transition.candidate.yaml":
            input_context["hash"] = "b" * 64
        if (create_transient_inventory_subject
                and Path(candidate_path).name == "mihomo-transition.candidate.yaml"):
            with db_session() as connection:
                connection.execute(
                    """INSERT INTO subjects (
                           subject_id, subject_type, subject_role, implementation_kind,
                           stable_key, display_name, desired_mode, runtime_state,
                           is_active, is_deleted, metadata_json
                       ) VALUES (
                           'docker:temporary-native-validator', 'docker', 'docker_runtime', 'docker',
                           'docker:temporary-native-validator', 'validator', 'vpn', 'running',
                           1, 0, ?
                       )""",
                    (json.dumps({"detail": {"ip_address": None}}),),
                )
        assert image_reference == image_id
        if mutate_candidate:
            Path(candidate_path).write_text("changed\n", encoding="utf-8")
        return dict(native_result or {"ok": True, "returncode": 0})

    monkeypatch.setattr(xray_subscription_service, "_applied_handoff_assignments", lambda: old_assignments)
    monkeypatch.setattr(mihomo_config_service, "write_mihomo_candidate_config", write_candidate)
    monkeypatch.setattr(mihomo_config_service, "validate_mihomo_candidate_config", validate_local)
    monkeypatch.setattr(subscription_pipeline, "resolve_mihomo_validator_image_id", lambda: image_id)
    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config", validate_native)
    result = xray_subscription_service._stage_profile_native_candidates(
        adapter=Adapter(), desired_clients=[], managed_email_prefixes=[], bindings=[],
        client_modes=[], assignments=assignments,
    )
    return result, local_calls, native_calls


def test_profile_generation_reuses_native_validation_for_identical_transition_and_final_candidates(
    monkeypatch,
    tmp_path: Path,
) -> None:
    assignment = {"selected_server_id": "server-a", "port": 53123}
    result, local_calls, native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path,
        old_assignments=[],
        assignments=[assignment],
    )

    assert result["ok"] is True
    assert len(local_calls) == 1
    assert len(native_calls) == 1
    transition = result["native_validation"]["transition"]["validation"]
    final = result["native_validation"]["final"]["validation"]
    assert transition["local_validation_reused"] is False
    assert final["local_validation_reused"] is True
    assert transition["native_validation_reused"] is False
    assert final["native_validation_reused"] is True


def test_profile_generation_validates_distinct_transition_and_final_candidates_independently(
    monkeypatch,
    tmp_path: Path,
) -> None:
    old_assignment = {"selected_server_id": "server-old", "port": 53123}
    new_assignment = {"selected_server_id": "server-new", "port": 53124}
    result, local_calls, native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path,
        old_assignments=[old_assignment],
        assignments=[new_assignment],
    )

    assert result["ok"] is True
    assert len(local_calls) == 2
    assert len(native_calls) == 2
    assert result["native_validation"]["transition"]["validation"]["local_validation_reused"] is False
    assert result["native_validation"]["final"]["validation"]["local_validation_reused"] is False
    assert result["native_validation"]["transition"]["validation"]["native_validation_reused"] is False
    assert result["native_validation"]["final"]["validation"]["native_validation_reused"] is False


def test_profile_generation_ignores_unrouted_native_validator_inventory_row(
    monkeypatch,
    tmp_path: Path,
) -> None:
    result, local_calls, native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path,
        old_assignments=[],
        assignments=[{"selected_server_id": "server-a", "port": 53123}],
        create_transient_inventory_subject=True,
    )

    assert result["ok"] is True
    assert len(local_calls) == 1
    assert len(native_calls) == 1
    assert result["native_validation"]["final"]["validation"]["candidate_write_reused"] is True
    assert result["native_validation"]["final"]["validation"]["local_validation_reused"] is True
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM subjects WHERE subject_id='docker:temporary-native-validator'"
        ).fetchone() is not None


def test_explicit_xray_binding_projection_tracks_active_and_deleted_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import xray_bindings

    with db_session() as connection:
        for subject_id, is_active, is_deleted in (
            ("xray:active", 1, 0),
            ("xray:inactive", 0, 0),
            ("xray:deleted", 1, 1),
        ):
            connection.execute(
                """INSERT INTO subjects (
                       subject_id, subject_type, subject_role, implementation_kind,
                       stable_key, display_name, desired_mode, runtime_state,
                       is_active, is_deleted, metadata_json
                   ) VALUES (?, 'explicit_external_client', 'vless_client', 'xray',
                             ?, ?, 'enabled', 'active', ?, ?, ?)""",
                (subject_id, subject_id, subject_id, is_active, is_deleted,
                 json.dumps({"detail": {"enabled": True}})),
            )

    monkeypatch.setattr(subject_policy_service, "get_routing_snapshot", lambda: {})
    monkeypatch.setattr(subject_policy_service, "build_runtime_enforcement_state", lambda: {})
    monkeypatch.setattr(subject_policy_service, "get_core_bypass_state", lambda: {})
    monkeypatch.setattr(
        xray_bindings,
        "_load_xray_subject_projections",
        lambda rows: ({str(row["subject_id"]): {"subject_id": str(row["subject_id"])} for row in rows}, {}, {}),
    )
    monkeypatch.setattr(subject_policy_service, "enrich_subject_with_effective_state", lambda subject, **_kwargs: subject)
    monkeypatch.setattr(
        xray_bindings,
        "_build_binding_for_subject",
        lambda subject: {"subject_id": subject["subject_id"]},
    )
    monkeypatch.setattr(xray_bindings, "_annotate_bindings_with_handoff", lambda bindings: bindings)

    assert [item["subject_id"] for item in xray_bindings.collect_xray_runtime_bindings()] == ["xray:active"]


def test_mihomo_input_context_diagnostic_exposes_only_category_hashes(monkeypatch) -> None:
    from fwrouter_api.services.mihomo_reconcile_fingerprint import fingerprint_category_hashes

    fingerprint = {
        "version": 3,
        "hash": "a" * 64,
        "payload": {
            "tables": {"subject_routes": [{"credential": "do-not-log-this"}]},
            "files": {"applied_manifest": "sensitive-manifest-content"},
            "source": {"mihomo_config.py": "b" * 64},
        },
    }
    summary = xray_subscription_service._safe_mihomo_input_context_summary(
        (fingerprint, (("/private/config.yaml", "c" * 64),), object())
    )
    assert summary["fingerprint_version"] == 3
    assert set(summary["category_sha256"]) == {
        "tables.subject_routes", "files.applied_manifest", "source.mihomo_config.py",
    }
    assert summary["base_config_input_count"] == 1
    assert "/private/config.yaml" not in json.dumps(summary)
    assert "do-not-log-this" not in json.dumps(summary)
    assert "sensitive-manifest-content" not in json.dumps(summary)
    assert xray_subscription_service._safe_mihomo_input_context_summary(None) == {"available": False}
    assert xray_subscription_service._safe_mihomo_input_context_summary((fingerprint, (("bad",),))) == {
        "available": False,
    }
    assert fingerprint_category_hashes({"payload": "malformed"}) == {}

    after = json.loads(json.dumps(fingerprint))
    after["payload"]["tables"]["subject_routes"] = [{"credential": "another-private-value"}]
    logged = []
    monkeypatch.setattr(xray_subscription_service, "write_technical_log", lambda **kwargs: logged.append(kwargs))
    xray_subscription_service._log_mihomo_input_context_change(
        stage="transition_native_validation",
        before=(fingerprint, (("/private/config.yaml", "c" * 64),), object()),
        after=(after, (("/private/config.yaml", "c" * 64),), object()),
    )
    logged_text = json.dumps(logged)
    assert len(logged) == 1
    assert logged[0]["details"]["changed_categories"] == ["tables.subject_routes"]
    assert "do-not-log-this" not in logged_text
    assert "another-private-value" not in logged_text
    assert "/private/config.yaml" not in logged_text


def test_profile_generation_does_not_reuse_failed_or_mutated_native_validation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    assignment = {"selected_server_id": "server-a", "port": 53123}
    failed, _local_calls, failed_native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path / "failed",
        old_assignments=[],
        assignments=[assignment],
        native_result={"ok": False, "returncode": 1},
    )
    assert failed["ok"] is False
    assert len(failed_native_calls) == 1

    changed, _local_calls, changed_native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path / "changed",
        old_assignments=[],
        assignments=[assignment],
        mutate_candidate=True,
    )
    assert changed["ok"] is False
    assert changed["error_code"] == "MIHOMO_STAGE_CANDIDATE_CHANGED_DURING_VALIDATION"
    assert len(changed_native_calls) == 1

    stale, stale_local_calls, stale_native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path / "stale-inputs",
        old_assignments=[],
        assignments=[assignment],
        input_context_changes=True,
    )
    assert stale["ok"] is False
    assert stale["error_code"] == "MIHOMO_STAGE_INPUTS_CHANGED_AFTER_VALIDATION"
    assert len(stale_local_calls) == 1
    assert len(stale_native_calls) == 1


def test_profile_generation_preserves_specific_nested_native_validation_failure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    result, _local_calls, native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path,
        old_assignments=[],
        assignments=[{"selected_server_id": "server-a", "port": 53123}],
        native_result={"ok": False, "returncode": 1,
                       "error_code": "MIHOMO_XRAY_HANDOFF_TARGET_MISSING"},
    )

    assert result["ok"] is False
    assert len(native_calls) == 1
    assert result["error_code"] == "MIHOMO_CANDIDATE_INVALID"
    assert result["validation"]["local"]["ok"] is True
    assert result["validation"]["native"]["ok"] is False
    assert xray_subscription_service._generation_failure_operation({
        "error_code": result["error_code"], "details": result,
    }) == "MIHOMO_XRAY_HANDOFF_TARGET_MISSING"


@pytest.mark.parametrize(
    "invalid_code",
    ["lowercase_code", "BAD-CODE", "A" * 97, "SECRET\nVALUE"],
    ids=["lowercase", "bad-punctuation", "overlong", "newline"],
)
def test_generation_failure_operation_rejects_untrusted_nested_codes(invalid_code: str) -> None:
    assert xray_subscription_service._generation_failure_operation({
        "error_code": "MIHOMO_CANDIDATE_INVALID",
        "details": {"validation": {
            "local": {"ok": True},
            "native": {"ok": False, "error_code": invalid_code},
        }},
    }) == "MIHOMO_CANDIDATE_INVALID"


def test_generation_failure_operation_prefers_failed_local_code_only() -> None:
    result = {
        "error_code": "MIHOMO_CANDIDATE_INVALID",
        "details": {"validation": {
            "local": {"ok": False, "error_code": "MIHOMO_LOCAL_CONFIG_INVALID"},
            "native": {"ok": False, "error_code": "MIHOMO_XRAY_HANDOFF_TARGET_MISSING"},
        }},
    }
    assert xray_subscription_service._generation_failure_operation(result) == "MIHOMO_LOCAL_CONFIG_INVALID"
    result["details"]["validation"]["local"] = {
        "ok": True, "error_code": "MIHOMO_LOCAL_ERROR_MUST_NOT_LEAK",
    }
    assert xray_subscription_service._generation_failure_operation(result) == "MIHOMO_XRAY_HANDOFF_TARGET_MISSING"


def test_profile_generation_does_not_reuse_when_native_image_identity_is_unavailable(
    monkeypatch,
    tmp_path: Path,
) -> None:
    assignment = {"selected_server_id": "server-a", "port": 53123}
    result, _local_calls, native_calls = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path,
        old_assignments=[],
        assignments=[assignment],
        image_id=None,
    )

    assert result["ok"] is True
    assert len(native_calls) == 2
    assert result["native_validation"]["transition"]["validation"]["native_validation_reused"] is False
    assert result["native_validation"]["final"]["validation"]["native_validation_reused"] is False


def test_profile_generation_revalidates_same_candidate_across_distinct_image_identities(
    monkeypatch,
    tmp_path: Path,
) -> None:
    assignment = {"selected_server_id": "server-a", "port": 53123}
    first, _local_a, native_a = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path / "first",
        old_assignments=[],
        assignments=[assignment],
        image_id="sha256:" + "a" * 64,
    )
    second, _local_b, native_b = _run_profile_candidate_validation_case(
        monkeypatch,
        tmp_path / "second",
        old_assignments=[],
        assignments=[assignment],
        image_id="sha256:" + "b" * 64,
    )

    assert first["ok"] is True and second["ok"] is True
    # Memo lifetime is a single generation call; an identical candidate is
    # validated again when the resolved native runtime identity changes.
    assert len(native_a) == 1
    assert len(native_b) == 1


def test_mihomo_validator_resolves_and_uses_immutable_local_image_id(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fwrouter_api.services import subscription_pipeline

    image_id = "sha256:" + "c" * 64
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=image_id + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subscription_pipeline.subprocess, "run", fake_run)
    assert subscription_pipeline.resolve_mihomo_validator_image_id() == image_id

    candidate = tmp_path / "candidate.yaml"
    candidate.write_text("mixed-port: 1\n", encoding="utf-8")
    result = subscription_pipeline.validate_mihomo_candidate_config(
        str(candidate), image_reference=image_id,
    )

    assert result["ok"] is True
    assert calls[1][0:3] == ["docker", "run", "--rm"]
    assert calls[1][-4] == image_id


def test_mihomo_validator_identity_unavailable_or_invalid_is_not_pinned(monkeypatch) -> None:
    from types import SimpleNamespace
    from fwrouter_api.services import subscription_pipeline

    for result in (
        SimpleNamespace(returncode=1, stdout="", stderr="missing"),
        SimpleNamespace(returncode=0, stdout="not-a-digest\n", stderr=""),
    ):
        monkeypatch.setattr(subscription_pipeline.subprocess, "run", lambda *args, _result=result, **kwargs: _result)
        assert subscription_pipeline.resolve_mihomo_validator_image_id() is None


def test_stale_subscription_snapshot_is_filtered_by_earlier_disabled_mode_rule(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_xray_module()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [{
            "id": "uuid-disabled",
            "email": "disabled@example.test",
            "fwrouterBinding": {"selected_server_id": "server-1"},
        }],
    )
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["outbounds"].extend([
        {"protocol": "blackhole", "tag": XRAY_FALLBACK_OUTBOUND_TAG},
        {"protocol": "socks", "tag": "fwrouter-egress-test", "settings": {"servers": [{"address": "127.0.0.1", "port": 53123}]}},
    ])
    payload["routing"] = {"rules": [
        {"type": "field", "inboundTag": ["vless-ws"], "user": ["disabled@example.test"], "outboundTag": XRAY_FALLBACK_OUTBOUND_TAG},
        {"type": "field", "inboundTag": ["vless-ws"], "user": ["disabled@example.test"], "outboundTag": "fwrouter-egress-test"},
    ]}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    from fwrouter_api.services.subscription_profiles import filter_runtime_exportable_subscription_nodes
    nodes = [{
        "client_uuid": "uuid-disabled",
        "client_email": "disabled@example.test",
        "server_id": "server-1",
    }]

    assert filter_runtime_exportable_subscription_nodes(nodes) == []


def test_subscription_export_ignores_later_or_destination_scoped_mode_rules(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_xray_module()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [{"id": "uuid-active", "email": "active@example.test", "fwrouterBinding": {"selected_server_id": "server-1"}}],
    )
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["inbounds"][0]["tag"] = "vless-ws"
    payload["outbounds"].append({"protocol": "socks", "tag": "fwrouter-egress-test", "settings": {"servers": [{"address": "127.0.0.1", "port": 53123}]}})
    payload["routing"] = {"rules": [
        {"type": "field", "inboundTag": ["vless-ws"], "user": ["active@example.test"], "outboundTag": "fwrouter-egress-test"},
        {"type": "field", "inboundTag": ["vless-ws"], "user": ["active@example.test"], "domain": ["blocked.example.test"], "outboundTag": XRAY_FALLBACK_OUTBOUND_TAG},
    ]}
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    from fwrouter_api.services.subscription_profiles import filter_runtime_exportable_subscription_nodes

    nodes = [{"client_uuid": "uuid-active", "client_email": "active@example.test", "server_id": "server-1"}]
    assert filter_runtime_exportable_subscription_nodes(nodes) == nodes


class _FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.compose_stdout = '[{"Service":"fwrouter-xray","State":"running"}]'
        self.loaded_users_stdout: str | None = None
        self.runtime_container_id_stdout = "a" * 64
        self.runtime_inspect_stdout = f"{'a' * 64}|true|2026-10-04T12:00:00.000000000Z"
        self.runtime_started_at = "2026-10-04T12:00:00.000000000Z"
        self.runtime_config_archive_override: bytes | None = None
        self.config_path: Path | None = None
        self.reload_count = 0
        self.test_result = XrayApplyResult(ok=True, message="test ok", details={"runner": "fake"})
        self.reload_result = XrayApplyResult(ok=True, message="reload ok", details={"runner": "fake"})

    def __call__(self, action: str, payload: dict[str, object]) -> XrayApplyResult:
        self.calls.append((action, dict(payload)))
        if action == "test_config":
            return self.test_result
        if action == "reload":
            if self.reload_result.ok:
                self.reload_count += 1
                minute = int(self.runtime_started_at[14:16]) + 1
                self.runtime_started_at = self.runtime_started_at[:14] + f"{minute:02d}" + self.runtime_started_at[16:]
                self.runtime_inspect_stdout = f"{'a' * 64}|true|{self.runtime_started_at}"
            return self.reload_result
        if action == "compose_ps":
            return XrayApplyResult(
                ok=True,
                message="compose ps ok",
                details={"stdout": self.compose_stdout, "runner": "fake"},
            )
        if action == "api_inbound_users":
            stdout = self.loaded_users_stdout
            if stdout is None and self.config_path is not None and self.config_path.exists():
                try:
                    config = json.loads(self.config_path.read_text(encoding="utf-8"))
                    clients = next((item.get("settings", {}).get("clients", []) for item in config.get("inbounds", [])
                                    if item.get("tag") == "vless-ws"), [])
                    stdout = json.dumps({"users": [
                        {"email": str(client.get("email") or ""),
                         "account": {"_TypedMessage_": "xray.proxy.vless.Account", "id": str(client.get("id") or "")}}
                        for client in clients if client.get("email") and client.get("id")
                    ]})
                except (OSError, ValueError, AttributeError):
                    stdout = '{"users": []}'
            return XrayApplyResult(
                ok=True, message="loaded users read", details={"stdout": stdout or ""},
            )
        if action == "runtime_container_id":
            return XrayApplyResult(
                ok=True, message="container id read", details={"stdout": self.runtime_container_id_stdout},
            )
        if action == "runtime_inspect":
            return XrayApplyResult(
                ok=True, message="runtime inspected", details={"stdout": self.runtime_inspect_stdout},
            )
        if action == "runtime_config_archive":
            archive = self.runtime_config_archive_override
            if archive is None and self.config_path is not None and self.config_path.exists():
                content = self.config_path.read_bytes()
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode="w") as tar:
                    member = tarfile.TarInfo("config.json")
                    member.size = len(content)
                    tar.addfile(member, io.BytesIO(content))
                archive = buffer.getvalue()
            return XrayApplyResult(
                ok=True, message="runtime config archive read", details={"archive_bytes": archive or b""},
            )
        raise AssertionError(action)


def _build_adapter(tmp_path: Path, *, runner: _FakeRunner | None = None) -> RealXrayAdapter:
    config_path, compose_path = _xray_paths()
    runner = runner or _FakeRunner()
    runner.config_path = config_path
    compose_path.parent.mkdir(parents=True, exist_ok=True)
    compose_path.write_text("services:\n  fwrouter-xray:\n    image: teddysun/xray\n", encoding="utf-8")
    return RealXrayAdapter(
        config_path=config_path,
        compose_path=compose_path,
        log_root=tmp_path / "log" / "xray",
        runner=runner,
    )


def _patch_xray_adapters(monkeypatch, adapter: RealXrayAdapter) -> None:
    monkeypatch.setattr(xray_adapter, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(xray_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(inventory_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(runtime_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(xray_runtime_state_service, "DEFAULT_XRAY_ADAPTER", adapter)


def _wait_for_job_result(client: TestClient, job_id: str, *, timeout_seconds: float = 3.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, object] | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/v2/jobs/{job_id}")
        assert response.status_code == 200
        last = response.json()["data"]["job"]
        if str(last.get("status")) in {"success", "failed", "stale"}:
            return last
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {last}")


class _ReadyMihomoAdapter:
    def check_port(self, port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
        return 1 <= int(port) <= 65535

    def health(self) -> MihomoHealth:
        return MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            message="mihomo ready",
            details={
                "adapter": "fake",
                "config": {
                    "tproxy_port": 5202,
                    "tun_enabled": True,
                },
                "selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets_count": 5,
                    "vpn_global_has_vpn_auto": True,
                    "vpn_global_now": "vpn-auto",
                },
            },
        )

    def list_servers(self):  # noqa: ANN001
        return []


class _SuccessfulDataplaneAdapter:
    def check(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.CHECK,
            message="check ok",
            details={
                "stage": "check",
                "owned_table": "inet fwrouter_v2",
                "table_exists": True,
                "required_chains": {
                    "prerouting": True,
                    "output": True,
                    "forward": True,
                    "postrouting": True,
                    "fwrouter_classify": True,
                    "fwrouter_direct": True,
                    "fwrouter_vpn": True,
                },
            },
        )

    def apply(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.APPLY,
            message="apply ok",
            details={
                "stage": "verify",
                "owned_table": "inet fwrouter_v2",
                "table_exists": True,
                "routing_mode": "vpn",
                "vpn_contract_ready": True,
                "vpn_external_path_verified": True,
                "vpn_tproxy_port": 5202,
                "required_chains": {
                    "prerouting": True,
                    "output": True,
                    "forward": True,
                    "postrouting": True,
                    "fwrouter_classify": True,
                    "fwrouter_direct": True,
                    "fwrouter_vpn": True,
                },
            },
        )

    def rollback(self, plan):  # noqa: ANN001
        return DataplaneResult(
            ok=True,
            operation=DataplaneOperation.ROLLBACK,
            message="rollback ok",
            details={"stage": "rollback"},
        )


def _patch_runtime(monkeypatch) -> None:
    import fwrouter_api.adapters.mihomo as mihomo_adapter_module
    # Component profiles must not inspect host interfaces. Native/network
    # observation belongs to the qualified isolated acceptance profile.
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    adapter = _SuccessfulDataplaneAdapter()
    monkeypatch.setattr(apply_service, "DEFAULT_DATAPLANE_ADAPTER", adapter)
    monkeypatch.setattr(runtime_service, "DEFAULT_DATAPLANE_ADAPTER", adapter)
    monkeypatch.setattr(dataplane_global_service, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(mihomo_adapter_module, "DEFAULT_MIHOMO_ADAPTER", _ReadyMihomoAdapter())
    monkeypatch.setattr(runtime_service, "_cached_mihomo_health", _ReadyMihomoAdapter().health)
    monkeypatch.setattr(mihomo_config_service, "reconcile_mihomo_runtime", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(mihomo_config_service, "validate_mihomo_candidate_config", lambda **_kwargs: {"ok": True})
    import fwrouter_api.services.subscription_pipeline as subscription_pipeline_service
    import fwrouter_api.services.mihomo_runtime as mihomo_runtime_service
    import fwrouter_api.services.mihomo_reconcile as mihomo_reconcile_service
    monkeypatch.setattr(mihomo_reconcile_service, "_native_udp_policy_proof", lambda: {
        "ok": True, "native_top_level_rules_match": True,
        "selector_membership_matches": True, "guarded_rules_match": True,
    })
    mihomo_incarnation = {"value": 1}
    monkeypatch.setattr(
        mihomo_runtime_service, "get_mihomo_runtime_incarnation",
        lambda: f"pytest-mihomo-container:started-at-{mihomo_incarnation['value']}",
    )
    monkeypatch.setattr(subscription_pipeline_service, "validate_mihomo_candidate_config", lambda *_args, **_kwargs: {"ok": True})
    def fake_fenced_restart(**kwargs):
        from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_revision
        if kwargs.get("selection_fenced"):
            with db_session() as connection:
                current = read_selection_revision(connection)
            if current != kwargs.get("expected_selection_revision"):
                return {"ok": False, "action": "test", "error_code": "VPN_AUTO_SELECTION_REVISION_CONFLICT"}
            mihomo_incarnation["value"] += 1
            return {"ok": True, "action": "test"}
        with db_session() as connection:
            expected = read_selection_revision(connection)
            owned_revision = advance_selection_revision(connection, expected_revision=expected)
        mihomo_incarnation["value"] += 1
        return {"ok": owned_revision is not None, "action": "test", "selection_revision": owned_revision}

    monkeypatch.setattr(mihomo_runtime_service, "restart_mihomo_container", fake_fenced_restart)


def _seed_server(
    server_id: str,
    *,
    server_name: str | None = None,
    raw: dict[str, Any] | None = None,
) -> None:
    resolved_name = server_name or server_id
    raw_json = json.dumps(raw or {}, ensure_ascii=False, sort_keys=True)
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state,
                raw_json
            )
            VALUES (?, ?, 'provider', 'active', ?)
            """,
            (server_id, resolved_name, raw_json),
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                global_list
            )
            VALUES (?, 1, 1)
            """,
            (server_id,),
        )
        connection.execute(
            "INSERT OR IGNORE INTO server_ping_state (server_id, status) VALUES (?, 'success')",
            (server_id,),
        )


def _seed_routing_state(*, desired_mode: str, active_auto_server_id: str | None = None) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                active_auto_server_id,
                apply_state
            )
            VALUES (1, ?, ?, 'direct', 'auto', ?, 'clean')
            ON CONFLICT(id) DO UPDATE SET
                desired_mode = excluded.desired_mode,
                applied_mode = excluded.applied_mode,
                active_auto_server_id = excluded.active_auto_server_id,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            """,
            (desired_mode, desired_mode, active_auto_server_id),
        )


def _seed_subscription_identity(*, slug: str, token: str, app_type: str = "auto") -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subscription_accounts (
                slug,
                display_name,
                enabled
            )
            VALUES (?, ?, 1)
            """,
            (slug, slug.title()),
        )
        account = connection.execute(
            "SELECT account_id FROM subscription_accounts WHERE slug = ? LIMIT 1",
            (slug,),
        ).fetchone()
        assert account is not None
        connection.execute(
            """
            INSERT INTO subscription_clients (
                account_id,
                token,
                app_type,
                enabled,
                display_name
            )
            VALUES (?, ?, ?, 1, ?)
            """,
            (account["account_id"], token, app_type, token.title()),
        )


def _enable_xray_module() -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO modules (
                module_name,
                desired_state,
                lifecycle_mode,
                runtime_state,
                apply_state,
                status_text
            )
            VALUES ('xray', 'enabled', 'managed', 'running', 'clean', 'pytest xray ready')
            ON CONFLICT(module_name) DO UPDATE SET
                desired_state = 'enabled',
                lifecycle_mode = 'managed',
                runtime_state = 'running',
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL
            """
        )


def test_noop_xray_health_contract() -> None:
    adapter = NoopXrayAdapter()
    result = adapter.health()

    assert result.runtime_state == XrayRuntimeState.NOT_CONFIGURED
    assert result.details["adapter"] == "noop"


def test_parse_empty_config_clients_returns_empty(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path)

    assert adapter.list_clients() == []


def test_health_missing_config(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = _build_adapter(tmp_path)
    result = adapter.health()

    assert result.runtime_state == XrayRuntimeState.NOT_CONFIGURED
    assert result.details["config_path"].replace("\\", "/").endswith("xray/config.json")
    assert result.details["forced_vpn_ready"] is False
    assert result.details["traffic_available"] is False


def test_health_valid_config_reports_forced_vpn_not_ready(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-a", "email": "alice@example.test"}])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.health()

    assert result.runtime_state == XrayRuntimeState.RUNNING
    assert result.message == "Xray runtime is up, but forced VPN dataplane is not enabled yet."
    assert result.details["public_host"] == "xray.example.test"
    assert result.details["public_port"] == 443
    assert result.details["public_path"] == "/vless"
    assert result.details["transport"] == "ws"
    assert result.details["clients_count"] == 1
    assert result.details["forced_vpn_ready"] is False
    assert result.details["traffic_available"] is False


def test_default_runner_uses_fwrouter_docker_cli_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    config_path, compose_path = _xray_paths()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    compose_path.parent.mkdir(parents=True, exist_ok=True)
    compose_path.write_text("services: {}\n", encoding="utf-8")
    docker_cli_state = tmp_path / "run" / "docker-cli"
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):  # noqa: ANN001, ANN003
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        return xray_real.subprocess.CompletedProcess(
            command,
            0,
            stdout='[{"Service":"fwrouter-xray","State":"running"}]',
            stderr="",
        )

    monkeypatch.setattr(xray_real, "DOCKER_CLI_STATE_DIR", docker_cli_state)
    monkeypatch.setattr(xray_real.subprocess, "run", fake_run)
    adapter = RealXrayAdapter(config_path=config_path, compose_path=compose_path)

    result = adapter._default_runner("compose_ps", {})

    assert result.ok is True
    env = captured["env"]
    assert isinstance(env, dict)
    assert not docker_cli_state.exists()
    assert "DOCKER_CONFIG" not in env
    assert env["HOME"] == "/proc"

    result = adapter._default_runner("reload", {})

    assert result.ok is True
    assert docker_cli_state.exists()
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["DOCKER_CONFIG"] == str(docker_cli_state)
    assert env["HOME"] == str(docker_cli_state)


def test_create_client_adds_uuid_to_config(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.create_client(alias="Alice")
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    clients = payload["inbounds"][0]["settings"]["clients"]

    assert result.ok is True
    assert len(clients) == 1
    assert clients[0]["id"] == result.details["client"]["client_uuid"]
    assert clients[0]["email"] == "alice@fwrouter.local"


def test_xray_create_subscription_identity_is_not_persisted_in_event_logs(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    sentinel = "secret-link-token-2026@example.test"
    monkeypatch.setattr(xray_clients_service, "_xray_managed_runtime_blocked", lambda operation: None)
    monkeypatch.setattr(
        xray_clients_service,
        "_xray_client_create_preflight",
        lambda **kwargs: {"ok": True, "message": "ready", "code": None},
    )

    class _Adapter:
        def create_client(self, *, alias, email):
            return XrayApplyResult(
                ok=True,
                message="Created.",
                details={"client": {"client_id": "client-safe", "client_uuid": "uuid-safe", "email": email, "enabled": True}},
            )

    monkeypatch.setattr(xray_clients_service, "_xray_adapter", lambda: _Adapter())
    monkeypatch.setattr(xray_clients_service, "_sync_xray_inventory", lambda requested_by: None)
    monkeypatch.setattr(xray_clients_service, "_set_local_alias", lambda client_id, alias: None)
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_subscription_profile_nodes",
        lambda **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        xray_clients_service,
        "verify_xray_client_runtime_convergence",
        lambda **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.export_xray_subscription",
        lambda client_id: {"ok": True, "subscription_uri": "vless://private@example.test?token=secret"},
    )

    monkeypatch.setattr(xray_clients_service, "_profile_available", lambda _token: True)
    payload = xray_clients_service.create_xray_client(alias="Sentinel", email=sentinel)

    assert payload["ok"] is True
    assert payload["client"]["email"] == sentinel
    with db_session() as connection:
        rows = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type IN ('xray_client_created', 'external_client.created')"
        ).fetchall()
    persisted = "\n".join(row["details_json"] or "" for row in rows)
    persisted += get_settings().paths.operational_events_path.read_text(encoding="utf-8")
    assert sentinel not in persisted
    assert "secret-link-token-2026" not in persisted


@pytest.mark.parametrize(
    ("checkpoint_state", "email"),
    [
        ("ordinary", None),
        ("ordinary", "profile@example.test"),
        ("proof_only", None),
        ("proof_only", "profile@example.test"),
        ("unavailable", None),
        ("unavailable", "profile@example.test"),
    ],
)
def test_xray_client_create_is_blocked_before_mutation_when_checkpoint_is_pending(
    monkeypatch, tmp_path: Path, checkpoint_state: str, email: str | None,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    checkpoint = tmp_path / "xray" / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    if checkpoint_state == "ordinary":
        checkpoint.write_text('{"operation_mode":"inventory_generation"}', encoding="utf-8")
    elif checkpoint_state == "proof_only":
        checkpoint.write_text('{"operation_mode":"proof_only_generation_admission"}', encoding="utf-8")

    adapter_create_calls: list[bool] = []
    inventory_calls: list[bool] = []
    alias_calls: list[bool] = []
    identity_calls: list[bool] = []
    egress_preflight_calls: list[bool] = []

    class _Adapter:
        def create_client(self, *, alias, email):
            adapter_create_calls.append(True)
            return XrayApplyResult(ok=True, message="created", details={"client": {"client_id": "new-client"}})

    monkeypatch.setattr(xray_clients_service, "_xray_managed_runtime_blocked", lambda _operation: None)
    monkeypatch.setattr(
        xray_clients_service, "_xray_client_create_preflight",
        lambda **_kwargs: egress_preflight_calls.append(True) or {"ok": True, "message": "ready", "code": None},
    )
    monkeypatch.setattr(xray_clients_service, "_xray_adapter", lambda: _Adapter())
    monkeypatch.setattr(xray_clients_service, "_sync_xray_inventory", lambda *_args, **_kwargs: inventory_calls.append(True))
    monkeypatch.setattr(xray_clients_service, "_set_local_alias", lambda *_args, **_kwargs: alias_calls.append(True))
    monkeypatch.setattr(xray_clients_service, "ensure_subscription_identity", lambda *_args, **_kwargs: identity_calls.append(True))

    if checkpoint_state == "unavailable":
        monkeypatch.setattr(
            xray_subscription_service, "_xray_adapter", lambda: (_ for _ in ()).throw(RuntimeError("unavailable")),
        )
    else:
        monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
        monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint)

    payload = xray_clients_service.create_xray_client(alias="Blocked", email=email)

    assert payload["ok"] is False
    assert payload["status"] == "blocked"
    assert payload["stage"] == "generation_recovery"
    assert payload["result"]["error_code"] in {
        "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED",
        "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE",
    }
    assert adapter_create_calls == []
    assert inventory_calls == []
    assert alias_calls == []
    assert identity_calls == []
    assert egress_preflight_calls == []
    # The historical failure created a client before discovering this checkpoint.
    # Admission must retain recovery evidence and report a block, not a failed create.
    if checkpoint_state != "unavailable":
        assert checkpoint.read_text(encoding="utf-8") == (
            '{"operation_mode":"inventory_generation"}'
            if checkpoint_state == "ordinary"
            else '{"operation_mode":"proof_only_generation_admission"}'
        )
    with db_session() as connection:
        events = connection.execute(
            "SELECT event_type FROM operational_logs WHERE event_type IN "
            "('xray_client_create_blocked', 'xray_client_create_failed', "
            "'external_client.create_failed', 'xray_client_created', 'external_client.created')"
        ).fetchall()
    assert [row["event_type"] for row in events] == ["xray_client_create_blocked"]


@pytest.mark.parametrize(
    ("checkpoint_state", "expected_ok"),
    [("absent", True), ("ordinary", False), ("proof_only", False), ("dangling_symlink", False)],
)
def test_subscription_inventory_checkpoint_write_gate_is_read_only_and_fails_closed(
    monkeypatch, tmp_path: Path, checkpoint_state: str, expected_ok: bool,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    checkpoint = tmp_path / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    if checkpoint_state == "ordinary":
        checkpoint.write_text('{"operation_mode":"inventory_generation"}', encoding="utf-8")
    elif checkpoint_state == "proof_only":
        checkpoint.write_text('{"operation_mode":"proof_only_generation_admission"}', encoding="utf-8")
    elif checkpoint_state == "dangling_symlink":
        checkpoint.symlink_to(checkpoint.parent / "missing-checkpoint-target")
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: object())
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint)

    with xray_writer_guard():
        result = xray_subscription_service.subscription_inventory_checkpoint_write_gate()

    assert result["ok"] is expected_ok
    if expected_ok:
        assert result["status"] == "clear"
    else:
        assert result["status"] == "pending"
        assert result["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"


def test_subscription_inventory_checkpoint_write_gate_blocks_when_unavailable(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        xray_subscription_service, "_xray_adapter", lambda: (_ for _ in ()).throw(RuntimeError("unavailable")),
    )

    with xray_writer_guard():
        result = xray_subscription_service.subscription_inventory_checkpoint_write_gate()

    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["error_code"] == "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE"


def test_create_client_preserves_existing_clients(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [{"id": "uuid-existing", "email": "existing@example.test"}],
    )
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())

    adapter.create_client(alias="Bob")
    clients = json.loads(config_path.read_text(encoding="utf-8"))["inbounds"][0]["settings"]["clients"]

    assert len(clients) == 2
    assert clients[0]["id"] == "uuid-existing"


def test_create_client_writes_atomically(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    writes: list[Path] = []
    original_atomic_write = xray_adapter.atomic_write_text

    def _record_atomic_write(path: Path, text: str) -> None:
        writes.append(path)
        original_atomic_write(path, text)

    monkeypatch.setattr(xray_adapter, "atomic_write_text", _record_atomic_write)

    result = adapter.create_client(alias="Atomic")

    assert result.ok is True
    assert config_path in writes
    assert config_path.with_name("config.json.candidate") in writes


def test_duplicate_client_email_is_rejected(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-one", "email": "dup@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())

    try:
        adapter.create_client(email="dup@example.test")
    except xray_adapter.XrayAdapterError as exc:
        assert exc.code == "XRAY_DUPLICATE_EMAIL"
    else:  # pragma: no cover - safety net
        raise AssertionError("Expected XRAY_DUPLICATE_EMAIL")


def test_delete_client_removes_only_selected(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [
            {"id": "uuid-one", "email": "one@example.test"},
            {"id": "uuid-two", "email": "two@example.test"},
        ],
    )
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())

    result = adapter.delete_client("uuid-one")
    clients = json.loads(config_path.read_text(encoding="utf-8"))["inbounds"][0]["settings"]["clients"]

    assert result.ok is True
    assert [client["id"] for client in clients] == ["uuid-two"]


def test_delete_xray_client_tombstones_stale_local_subject(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                subject_role,
                implementation_kind,
                stable_key,
                display_name,
                alias,
                desired_mode,
                runtime_state,
                is_active,
                is_deleted
            )
            VALUES (
                'xray:stale-client',
                'explicit_external_client',
                'vless_client',
                'xray',
                'xray:stale-client',
                'portal',
                'portal',
                'enabled',
                'inactive',
                0,
                0
            )
            """
        )
        connection.execute(
            """
            UPDATE subjects
            SET metadata_json = json(?)
            WHERE subject_id = 'xray:stale-client'
            """,
            (
                json.dumps(
                    {
                        "provider": "xray",
                        "detail": {
                            "client_id": "stale-client",
                            "client_uuid": "stale-client",
                            "email": "portal@fwrouter.local",
                            "enabled": False,
                        },
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            ),
        )
        connection.execute(
            """
            INSERT INTO servers (server_id, server_name, provider_name, inventory_state, raw_json)
            VALUES ('server-1', 'server-1', 'provider', 'active', '{}')
            """
        )
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES ('xray:stale-client', 'server-1', '2099-12-31 23:59:59', 'clean')
            """
        )

    class _MissingRuntimeXrayAdapter:
        def delete_client(self, client_id: str) -> XrayApplyResult:
            raise XrayAdapterError(
                "XRAY_CLIENT_NOT_FOUND",
                f"Xray client not found: {client_id}",
                details={"client_id": client_id},
            )

        def list_clients(self):
            return []

    adapter = _MissingRuntimeXrayAdapter()
    monkeypatch.setattr(xray_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(inventory_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(
        xray_service,
        "materialize_xray_runtime_bindings",
        lambda **_kwargs: {"ok": True},
    )

    result = xray_service.delete_xray_client("stale-client", requested_by="pytest")

    assert result["ok"] is True
    assert result["stage"] == "local_inventory"
    assert result["result"]["details"]["client"]["display_name"] == "portal"

    cleanup = result["cleanup"]
    assert cleanup["subjects_deleted"] == 1
    assert cleanup["server_overrides_deleted"] == 1

    with db_session() as connection:
        row = connection.execute(
            "SELECT subject_id FROM subjects WHERE subject_id = ?",
            ("xray:stale-client",),
        ).fetchone()
        override = connection.execute(
            "SELECT subject_id FROM subject_server_overrides WHERE subject_id = ?",
            ("xray:stale-client",),
        ).fetchone()

    assert row is None
    assert override is None


def test_config_test_failure_returns_structured_error_and_does_not_reload(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    original_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    _write_xray_config(config_path, [])
    original_text = config_path.read_text(encoding="utf-8")
    runner = _FakeRunner()
    runner.test_result = XrayApplyResult(
        ok=False,
        message="test failed",
        error_code="XRAY_CONFIG_TEST_FAILED",
        details={"stderr": "bad config"},
    )
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.create_client(alias="Broken")

    assert result.ok is False
    assert result.error_code == "XRAY_CONFIG_TEST_FAILED"
    assert [call[0] for call in runner.calls] == ["test_config"]
    assert config_path.read_text(encoding="utf-8") == original_text


def test_reload_failure_after_config_save_does_not_rollback(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    runner.reload_result = XrayApplyResult(
        ok=False,
        message="reload failed",
        error_code="XRAY_RELOAD_FAILED",
        details={"stderr": "compose failed"},
    )
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.create_client(alias="Retry")
    clients = json.loads(config_path.read_text(encoding="utf-8"))["inbounds"][0]["settings"]["clients"]

    assert result.ok is False
    assert result.error_code == "XRAY_RELOAD_FAILED"
    assert len(clients) == 1
    assert clients[0]["email"] == "retry@fwrouter.local"
    assert [call[0] for call in runner.calls] == ["test_config", "reload"]


def test_alias_update_does_not_change_uuid(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-alias", "email": "alias@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )

    result = xray_service.update_xray_client_alias("uuid-alias", alias="Display Alias", requested_by="pytest")
    subject = get_subject("xray:uuid-alias")

    assert result["ok"] is True
    assert result["client"]["client_uuid"] == "uuid-alias"
    assert subject is not None
    assert subject["alias"] == "Display Alias"


def test_list_clients_feeds_subject_inventory_discover_xray(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [
            {"id": "uuid-a", "email": "alice@example.test"},
            {"id": "uuid-b", "email": "bob@example.test", "enable": False},
        ],
    )
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    result = inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    alice = get_subject("xray:uuid-a")
    bob = get_subject("xray:uuid-b")

    assert result["sources"]["xray"]["clients_count"] == 2
    assert alice is not None and alice["is_active"] == 1
    assert bob is not None and bob["is_active"] == 0
    assert alice["detail"]["subscription_path"].endswith("/uuid-a/subscription")


def test_subscription_uri_contains_expected_public_parameters(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-sub", "email": "sub@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())

    result = adapter.export_vless_subscription("uuid-sub")
    uri = result.details["subscription_uri"]

    assert result.ok is True
    assert uri.startswith("vless://uuid-sub@xray.example.test:443")
    assert "encryption=none" in uri
    assert "security=tls" in uri
    assert "sni=xray.example.test" in uri
    assert "type=ws" in uri
    assert "host=xray.example.test" in uri
    assert "path=%2Fvless" in uri
    assert "alpn=http%2F1.1" in uri
    assert "fp=chrome" in uri
    assert "packetEncoding=xudp" in uri


def test_export_xray_subscription_text_contains_alpn_and_fp(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-text", "email": "text@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    exported = xray_service.export_xray_subscription_text("uuid-text", base64_encode=False)

    assert exported["ok"] is True
    assert exported["content"].startswith("vless://uuid-text@xray.example.test:443")
    assert "alpn=http%2F1.1" in exported["content"]
    assert "fp=chrome" in exported["content"]
    assert "packetEncoding=xudp" in exported["content"]


def test_export_xray_subscription_includes_fwrouter_binding_context(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-export", "email": "export@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, ?, datetime('now', '+24 hours'), 'pending')
            """,
            ("xray:uuid-export", "server-1"),
        )

    exported = xray_service.export_xray_subscription("uuid-export")

    assert exported["ok"] is True
    assert exported["subject_id"] == "xray:uuid-export"


def test_subscription_profile_reconcile_restores_legacy_runtime_bindings(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="legacy", token="legacy")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    desired = list_desired_subscription_xray_clients("legacy")
    server_node = next(node for node in desired if node["server_id"] == "server-1")
    stale_email = "sub-legacy-stale@fwrouter.local"
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [
            {
                "id": server_node["client_uuid"],
                "email": server_node["client_email"],
            },
            {
                "id": "stale-runtime-client",
                "email": stale_email,
            },
        ],
    )
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    result = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert result["ok"] is True
    assert result["nodes_count"] == len(desired)
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    clients = payload["inbounds"][0]["settings"]["clients"]
    emails = [client.get("email") for client in clients]
    assert stale_email not in emails
    assert server_node["client_email"] in emails
    restored_client = next(client for client in clients if client.get("email") == server_node["client_email"])
    assert restored_client["fwrouterBinding"]["subject_id"] == f"xray:{server_node['client_uuid']}"
    rules = payload["routing"]["rules"]
    assert any(
        rule.get("outboundTag", "").startswith("fwrouter-egress-")
        and server_node["client_email"] in rule.get("user", [])
        and "vless-ws" in rule.get("inboundTag", [])
        for rule in rules
    )
    assert not any(
        rule.get("outboundTag") == "fwrouter-api"
        and server_node["client_email"] in rule.get("user", [])
        for rule in rules
    )
    rendered = render_subscription_profile("legacy", user_agent=None, requested_format="raw-vless")
    assert rendered["ok"] is True
    assert rendered["nodes_count"] == len(desired)
    assert server_node["client_uuid"] in rendered["content"]


def test_subscription_profile_reconcile_is_idempotent(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="repeat", token="repeat")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    first = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    second = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert first["ok"] is True
    assert second["ok"] is True
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    clients = payload["inbounds"][0]["settings"]["clients"]
    emails = [client.get("email") for client in clients]
    assert len(emails) == len(set(emails))
    rules = [
        (
            tuple(rule.get("inboundTag", [])),
            tuple(rule.get("user", [])),
            rule.get("outboundTag"),
        )
        for rule in payload["routing"]["rules"]
        if rule.get("user")
    ]
    assert len(rules) == len(set(rules))


@pytest.mark.parametrize("rollback_failure", ["success", "receipt_failure", "readback_failure"])
def test_failed_new_generation_restores_last_good_runtime_and_public_snapshot(
    monkeypatch, tmp_path: Path, rollback_failure: str, isolated_host_observations,
) -> None:
    """Component rollback contract; hosted native acceptance covers real readback."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="last-good", token="last-good")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    first = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    assert first["ok"] is True
    good_config = config_path.read_bytes()
    from fwrouter_api.services.xray_runtime_state import _xray_bindings_path
    bindings_path = _xray_bindings_path()
    good_bindings = bindings_path.read_bytes()
    with db_session() as connection:
        good_snapshots = [dict(row) for row in connection.execute(
            "SELECT token, nodes_json, runtime_verified_at, updated_at FROM subscription_profile_snapshots ORDER BY token"
        ).fetchall()]
        good_identity_rows = {
            table: [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY 1, 2')]
            for table in (
                "subscription_node_identities",
                "subscription_node_aliases",
                "subscription_node_credentials",
            )
        }

    # The component runner does not own a native Mihomo parser. Supply a
    # policy-valid synthetic preimage so rollback reaches the contract under
    # test; native parsing remains separately exercised by the qualified lane.
    _seed_safe_rollback_mihomo_preimage()
    _seed_subscription_identity(slug="new-generation", token="new-generation")
    publish_rollback_receipt = xray_subscription_service._publish_xray_generation_rollback_mihomo_udp_receipt
    receipt_attempts = []
    def rollback_receipt(**kwargs):
        receipt_attempts.append(True)
        if rollback_failure == "receipt_failure":
            return False
        return publish_rollback_receipt(**kwargs)
    monkeypatch.setattr(
        xray_subscription_service, "_publish_xray_generation_rollback_mihomo_udp_receipt",
        rollback_receipt,
    )
    checkpoint_phases_at_recovery: list[str] = []
    restore_checkpoint = xray_subscription_service._restore_xray_generation_checkpoint

    def observe_checkpoint_at_recovery(adapter_arg, checkpoint_path_arg):
        checkpoint_phases_at_recovery.append(
            str(json.loads(Path(checkpoint_path_arg).read_text(encoding="utf-8")).get("phase") or "")
        )
        return restore_checkpoint(adapter_arg, checkpoint_path_arg)

    monkeypatch.setattr(
        xray_subscription_service, "_restore_xray_generation_checkpoint", observe_checkpoint_at_recovery,
    )
    apply_candidate = xray_subscription_service._apply_staged_mihomo_candidate
    def fail_final_candidate(candidate_path: str, expected_sha256: str, **kwargs):
        if "final" in Path(candidate_path).name:
            if rollback_failure == "readback_failure":
                from fwrouter_api.adapters import mihomo as mihomo_adapter_module
                monkeypatch.setattr(
                    mihomo_adapter_module.DEFAULT_MIHOMO_ADAPTER,
                    "check_port",
                    lambda *_args, **_kwargs: False,
                )
            return {"ok": False, "stage": "test_failure", "error_code": "INJECTED_FINAL_APPLY_FAILURE"}
        return apply_candidate(candidate_path, expected_sha256, **kwargs)
    monkeypatch.setattr(xray_subscription_service, "_apply_staged_mihomo_candidate", fail_final_candidate)

    failed = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert failed["ok"] is False
    assert failed["stage"] == "mihomo_final_apply"
    assert "xray_applied" in checkpoint_phases_at_recovery
    # A checkpoint-admitted generation owns its durable credential intent even
    # when native apply later rolls back. Those credentials are the recovery
    # identity source; compensating them here would make resume ambiguous.
    with db_session() as connection:
        identity_rows_after_failure = {
            table: [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY 1, 2')]
            for table in (
                "subscription_node_identities",
                "subscription_node_aliases",
                "subscription_node_credentials",
            )
        }
    assert identity_rows_after_failure != good_identity_rows
    for table, rows in good_identity_rows.items():
        after = identity_rows_after_failure[table]
        assert all(row in after for row in rows), table
    assert any(
        row["scope"] == "subscription:new-generation"
        for row in identity_rows_after_failure["subscription_node_credentials"]
    )
    assert config_path.read_bytes() == good_config
    assert bindings_path.read_bytes() == good_bindings
    with db_session() as connection:
        restored_snapshots = [dict(row) for row in connection.execute(
            "SELECT token, nodes_json, runtime_verified_at, updated_at FROM subscription_profile_snapshots ORDER BY token"
        ).fetchall()]
    assert restored_snapshots == good_snapshots
    checkpoint = xray_subscription_service._xray_generation_checkpoint_path(adapter)
    recovery_ok = rollback_failure == "success"
    assert checkpoint.exists() is (not recovery_ok), json.dumps(failed, indent=2)
    assert failed["generation_recovery"]["ok"] is recovery_ok
    assert failed["generation_recovery"]["recovered"] == (
        "restored_last_good" if recovery_ok else "restore_failed"
    )
    if rollback_failure == "success":
        assert len(receipt_attempts) == 1
    elif rollback_failure == "receipt_failure":
        assert len(receipt_attempts) == 1
        assert failed["generation_recovery"]["error_code"] == "MIHOMO_UDP_POLICY_ROLLBACK_RECEIPT_UNCONFIRMED"
        assert json.loads(checkpoint.read_text(encoding="utf-8"))["phase"] == "restore_failed"
    else:
        assert receipt_attempts == []
        assert "error_code" not in failed["generation_recovery"]
        assert failed["generation_recovery"]["mihomo_runtime_readback"]["ok"] is False
        assert json.loads(checkpoint.read_text(encoding="utf-8"))["phase"] == "restore_failed"


def test_failed_generation_after_inventory_sync_restores_scoped_derived_rows(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="derived-base", token="derived-base")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    first = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    assert first["ok"] is True
    _seed_safe_rollback_mihomo_preimage()

    original_node = list_desired_subscription_xray_clients("derived-base")[0]
    with db_session() as connection:
        subject = connection.execute(
            "SELECT subject_id FROM subjects WHERE json_extract(metadata_json, '$.detail.client_uuid') = ? LIMIT 1",
            (original_node["client_uuid"],),
        ).fetchone()
        assert subject is not None
        connection.execute(
            "INSERT INTO subject_user_overrides (subject_id, override_mode, created_by) VALUES (?, 'vpn', 'pytest-user-intent')",
            (subject["subject_id"],),
        )
    _seed_subscription_identity(slug="derived-added", token="derived-added")
    with db_session() as connection:
        before_subjects = [dict(row) for row in connection.execute(
            "SELECT * FROM subjects WHERE implementation_kind = 'xray' ORDER BY subject_id"
        ).fetchall()]
        before_overrides = [dict(row) for row in connection.execute(
            "SELECT * FROM subject_server_overrides WHERE subject_id IN (SELECT subject_id FROM subjects WHERE implementation_kind = 'xray') ORDER BY subject_id"
        ).fetchall()]
        before_user_overrides = [dict(row) for row in connection.execute(
            "SELECT * FROM subject_user_overrides WHERE subject_id IN (SELECT subject_id FROM subjects WHERE implementation_kind = 'xray') ORDER BY subject_id"
        ).fetchall()]
    monkeypatch.setattr(
        xray_subscription_service,
        "_materialize_xray_runtime_bindings",
        lambda **_kwargs: {"ok": False, "stage": "injected_readback_failure"},
    )
    failed = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert failed["ok"] is False
    assert failed["stage"] == "materialize"
    with db_session() as connection:
        after_subjects = [dict(row) for row in connection.execute(
            "SELECT * FROM subjects WHERE implementation_kind = 'xray' ORDER BY subject_id"
        ).fetchall()]
        after_overrides = [dict(row) for row in connection.execute(
            "SELECT * FROM subject_server_overrides WHERE subject_id IN (SELECT subject_id FROM subjects WHERE implementation_kind = 'xray') ORDER BY subject_id"
        ).fetchall()]
        after_user_overrides = [dict(row) for row in connection.execute(
            "SELECT * FROM subject_user_overrides WHERE subject_id IN (SELECT subject_id FROM subjects WHERE implementation_kind = 'xray') ORDER BY subject_id"
        ).fetchall()]
    assert after_subjects == before_subjects
    assert after_overrides == before_overrides
    assert after_user_overrides == before_user_overrides
    assert not xray_subscription_service._xray_generation_checkpoint_path(adapter).exists()


def test_generation_rollback_accepts_only_unchanged_nullable_auto_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services.servers import ensure_routing_global_state
    ensure_routing_global_state()
    before = xray_subscription_service._capture_generation_auto_selection()
    assert before["routing"]["active_auto_server_id"] is None
    assert xray_subscription_service._restore_generation_auto_selection(
        before=before, after=before, operation_id="pytest-generation",
    ) is True

    with db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
        expected = advance_selection_revision(connection)
    assert expected == before["selection_revision"] + 1
    assert xray_subscription_service._restore_generation_auto_selection(
        before=before, after=before, operation_id="pytest-generation",
    ) is False


def test_stale_generation_checkpoint_declines_before_artifact_write_or_reload(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    xray_path, _ = _xray_paths()
    _write_xray_config(xray_path, [])
    from fwrouter_api.services import mihomo_config
    mihomo_path = Path(mihomo_config._resolved_base_config_path())
    mihomo_path.parent.mkdir(parents=True, exist_ok=True)
    mihomo_path.write_text("old-generation", encoding="utf-8")
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter, generation_id="stale-fixture", tokens=set(), phase="xray_applied",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    mihomo_path.write_text("newer-generation", encoding="utf-8")
    with db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
        advance_selection_revision(connection)
    reloads: list[bool] = []
    monkeypatch.setattr(adapter, "reload", lambda: reloads.append(True))
    xray_before = xray_path.read_bytes()
    mihomo_before = mihomo_path.read_bytes()

    restored = xray_subscription_service._restore_xray_generation_checkpoint(adapter, checkpoint)

    assert restored["ok"] is False
    assert restored["recovered"] == "stale_checkpoint_declined"
    assert restored["reason"] == "selection_fence_changed"
    assert xray_path.read_bytes() == xray_before
    assert mihomo_path.read_bytes() == mihomo_before
    assert reloads == []


def _rollback_mihomo_config(routing: dict[str, object], *, unsafe_direct: bool = False) -> dict[str, object]:
    import fwrouter_api.services.mihomo_config_rules as rules_service
    from fwrouter_api.services.mihomo_config_paths import FULL_VPN_RULE_NAME, TRANSPARENT_TPROXY_RULE_NAME

    rules, policy = rules_service._build_mihomo_config_with_source(routing)
    auto_targets = ["test-proxy"] if unsafe_direct else ["test-proxy", "REJECT"]
    global_targets = ["vpn-auto", "REJECT"]
    if unsafe_direct:
        auto_targets = ["DIRECT"]
    return {
        "rules": rules,
        "sub-rules": {
            FULL_VPN_RULE_NAME: policy["full_vpn_rules"],
            TRANSPARENT_TPROXY_RULE_NAME: policy["transparent_rules"],
        },
        "proxy-groups": [
            {"name": "vpn-auto", "type": "select", "proxies": auto_targets},
            {"name": "vpn-global", "type": "select", "proxies": global_targets},
        ],
        "proxies": [{"name": "test-proxy", "type": "socks5", "server": "127.0.0.1", "port": 19080}],
    }


def _rollback_routing_snapshot() -> dict[str, object]:
    from fwrouter_api.services.server_state import ensure_routing_global_state

    ensure_routing_global_state()
    routing = xray_subscription_service._capture_generation_auto_selection().get("routing")
    assert isinstance(routing, dict), "rollback policy fixture requires persisted routing state"
    return routing


def _seed_safe_rollback_mihomo_preimage() -> None:
    """Give component rollback cases the policy-valid preimage their contract requires."""
    from fwrouter_api.services import mihomo_config

    config_path = Path(mihomo_config._resolved_base_config_path())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        __import__("yaml").safe_dump(
            _rollback_mihomo_config(_rollback_routing_snapshot()), sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_generation_rollback_refuses_unsafe_mihomo_preimage_before_any_active_write(monkeypatch, tmp_path: Path) -> None:
    """Identity parity does not authorize restoring a DIRECT fail-open checkpoint."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _rollback_routing_snapshot()
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    from fwrouter_api.services import mihomo_config, subscription_pipeline
    from fwrouter_api.services.xray_runtime_state import _xray_bindings_path

    xray_path, _ = _xray_paths()
    _write_xray_config(xray_path, [])
    mihomo_path = Path(mihomo_config._resolved_base_config_path())
    mihomo_path.parent.mkdir(parents=True, exist_ok=True)
    mihomo_path.write_text("active-current-mihomo", encoding="utf-8")
    bindings_path = _xray_bindings_path()
    bindings_path.parent.mkdir(parents=True, exist_ok=True)
    bindings_path.write_text(json.dumps({"bindings": [], "client_modes": [], "handoff_listeners": []}), encoding="utf-8")
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter, generation_id="unsafe-mihomo-preimage", tokens=set(), phase="prepared",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    data = json.loads(checkpoint.read_text(encoding="utf-8"))
    data["supersession"] = {"rollback_preimage_projection_matches": True}
    unsafe = _rollback_mihomo_config(data["auto_selection_before"]["routing"], unsafe_direct=True)
    unsafe_text = __import__("yaml").safe_dump(unsafe, sort_keys=False)
    data["artifacts"]["mihomo_config"]["text"] = base64.b64encode(unsafe_text.encode()).decode("ascii")
    checkpoint.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    checkpoint.chmod(0o600)

    before = {
        "xray": xray_path.read_bytes(), "mihomo": mihomo_path.read_bytes(),
        "bindings": bindings_path.read_bytes(), "checkpoint": checkpoint.read_bytes(),
    }
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    with db_session() as connection:
        revision_before = read_selection_revision(connection)
    validator_calls: list[str] = []
    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config",
                        lambda **kwargs: validator_calls.append(str(kwargs.get("candidate_path"))) or {"ok": True})
    reloads: list[bool] = []
    monkeypatch.setattr(adapter, "reload", lambda: reloads.append(True))

    result = xray_subscription_service._restore_xray_generation_checkpoint(adapter, checkpoint)

    assert result == {
        "ok": False, "recovered": "stale_checkpoint_declined", "reason": "mihomo_preimage_policy_unproven",
    }
    assert validator_calls == [], "unsafe policy must be refused before native activation validation"
    assert reloads == []
    assert xray_path.read_bytes() == before["xray"]
    assert mihomo_path.read_bytes() == before["mihomo"]
    assert bindings_path.read_bytes() == before["bindings"]
    assert checkpoint.read_bytes() == before["checkpoint"]
    with db_session() as connection:
        assert read_selection_revision(connection) == revision_before


def test_rollback_mihomo_preimage_requires_policy_and_native_validation(monkeypatch, tmp_path: Path) -> None:
    """Component contract only: the offline native validator transport is mocked explicitly."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import mihomo_config, subscription_pipeline

    routing = _rollback_routing_snapshot()
    candidate_parent = Path(mihomo_config._resolved_base_config_path()).parent
    candidate_parent.mkdir(parents=True, exist_ok=True)
    safe_config = _rollback_mihomo_config(routing)
    proxy_names = [f"validated-proxy-{index}" for index in range(70)]
    safe_config["proxy-groups"][0]["proxies"] = [*proxy_names, "REJECT"]
    safe_config["proxies"] = [
        {"name": name, "type": "socks5", "server": "127.0.0.1", "port": 19080 + index}
        for index, name in enumerate(proxy_names)
    ]
    safe_config["proxy-groups"].append({"name": "custom-direct-exception", "type": "select", "proxies": ["DIRECT"]})
    encoded = base64.b64encode(__import__("yaml").safe_dump(safe_config, sort_keys=False).encode()).decode("ascii")
    observed: list[Path] = []

    def validate_private_candidate(*, candidate_path: str, **_kwargs):
        candidate_path = Path(candidate_path)
        observed.append(candidate_path)
        assert candidate_path.is_file()
        assert candidate_path.stat().st_mode & 0o777 == 0o600
        assert candidate_path.parent == Path(mihomo_config._resolved_base_config_path()).parent
        parsed = __import__("yaml").safe_load(candidate_path.read_text(encoding="utf-8"))
        assert len(parsed["proxy-groups"][0]["proxies"]) == 71
        assert parsed["proxy-groups"][0]["proxies"][-1] == "REJECT"
        assert "DIRECT" not in parsed["proxy-groups"][0]["proxies"]
        return {"ok": True, "returncode": 0}

    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config", validate_private_candidate)
    result = xray_subscription_service._validate_rollback_mihomo_preimage(encoded, routing_snapshot=routing)
    assert result["ok"] is True, f"safe preimage validation refused: {str(result.get('reason') or 'unknown')[:96]}"
    assert result["sha256"] == hashlib.sha256(base64.b64decode(encoded)).hexdigest()
    assert observed and all(not path.exists() for path in observed), "private validation candidate is cleaned"


def test_rollback_mihomo_preimage_rejects_reachable_nested_direct(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import subscription_pipeline

    routing = _rollback_routing_snapshot()
    unsafe = _rollback_mihomo_config(routing)
    unsafe["proxy-groups"] = [
        {"name": "vpn-auto", "type": "select", "proxies": ["nested-vpn", "REJECT"]},
        {"name": "nested-vpn", "type": "select", "proxies": ["DIRECT", "REJECT"]},
        {"name": "vpn-global", "type": "select", "proxies": ["vpn-auto", "REJECT"]},
    ]
    encoded = base64.b64encode(__import__("yaml").safe_dump(unsafe, sort_keys=False).encode()).decode("ascii")
    calls: list[str] = []
    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config",
                        lambda **kwargs: calls.append(str(kwargs.get("candidate_path"))) or {"ok": True})

    result = xray_subscription_service._validate_rollback_mihomo_preimage(encoded, routing_snapshot=routing)

    assert result == {"ok": False, "reason": "mihomo_preimage_policy_unproven"}
    assert calls == [], "reachable DIRECT is refused before native candidate activation"


def test_rollback_mihomo_preimage_rejects_nested_group_cycle(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    from fwrouter_api.services import subscription_pipeline

    routing = _rollback_routing_snapshot()
    cyclic = _rollback_mihomo_config(routing)
    cyclic["proxy-groups"] = [
        {"name": "vpn-auto", "type": "select", "proxies": ["nested-a", "REJECT"]},
        {"name": "nested-a", "type": "select", "proxies": ["nested-b"]},
        {"name": "nested-b", "type": "select", "proxies": ["nested-a"]},
        {"name": "vpn-global", "type": "select", "proxies": ["vpn-auto", "REJECT"]},
    ]
    encoded = base64.b64encode(__import__("yaml").safe_dump(cyclic, sort_keys=False).encode()).decode("ascii")
    calls: list[str] = []
    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config",
                        lambda **kwargs: calls.append(str(kwargs.get("candidate_path"))) or {"ok": True})

    result = xray_subscription_service._validate_rollback_mihomo_preimage(encoded, routing_snapshot=routing)

    assert result == {"ok": False, "reason": "mihomo_preimage_policy_unproven"}
    assert calls == [], "cyclic mandatory routing is refused before native candidate validation"




@pytest.mark.parametrize("physical_component,crashpoint", [
    ("none", None), ("xray", None), ("mihomo", None),
    ("xray", "plan"), ("xray", "partial_file"), ("xray", "witness"), ("xray", "unwitnessed"),
])
def test_owned_restore_applies_only_components_that_need_physical_recovery(
    monkeypatch, tmp_path: Path, physical_component: str, crashpoint: str | None,
) -> None:
    resume_through_resolver = crashpoint is not None
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    routing = _rollback_routing_snapshot()
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    from fwrouter_api.adapters.xray_common import _json_dump
    from fwrouter_api.services import mihomo_config
    from fwrouter_api.services.xray_runtime_state import _xray_bindings_path
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    adapter._ensure_runtime_stats(payload)
    adapter._materialize_managed_egress(
        payload=payload, bindings=[], client_modes=[], handoff_assignments=[],
    )
    config_path.write_text(_json_dump(payload), encoding="utf-8")
    mihomo_path = Path(mihomo_config._resolved_base_config_path())
    mihomo_path.parent.mkdir(parents=True, exist_ok=True)
    mihomo_path.write_text(__import__("yaml").safe_dump(_rollback_mihomo_config(routing), sort_keys=False), encoding="utf-8")
    bindings_path = _xray_bindings_path()
    bindings_path.parent.mkdir(parents=True, exist_ok=True)
    bindings_path.write_text(json.dumps({"bindings": [], "client_modes": [], "handoff_listeners": []}), encoding="utf-8")
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter, generation_id="verified-noop-restore", tokens=set(), phase="prepared",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    if physical_component == "xray":
        checkpoint_data = json.loads(checkpoint.read_text(encoding="utf-8"))
        candidate_payload = json.loads(config_path.read_text(encoding="utf-8"))
        candidate_payload["generation_marker"] = "staged-candidate"
        config_path.write_text(_json_dump(candidate_payload), encoding="utf-8")
        checkpoint_data["phase"] = "xray_applied"
        checkpoint_data["staged_generation"] = {
            "xray_candidate_sha256": hashlib.sha256(config_path.read_bytes()).hexdigest(),
            "mihomo_transition_sha256": hashlib.sha256(mihomo_path.read_bytes()).hexdigest(),
        }
        checkpoint_data["xray_runtime_incarnation_after"] = adapter.get_runtime_incarnation()
        checkpoint_data["expected_client_identities"] = []
        checkpoint.write_text(json.dumps(checkpoint_data, sort_keys=True), encoding="utf-8")
        checkpoint.chmod(0o600)

    reloads: list[bool] = []
    restarts: list[dict[str, object]] = []
    original_reload = adapter.reload
    monkeypatch.setattr(adapter, "reload", lambda: reloads.append(True) or original_reload())
    import fwrouter_api.services.mihomo_runtime as mihomo_runtime
    mihomo_incarnation = {"value": 1}
    def current_mihomo_incarnation():
        return f"pytest-mihomo-container:started-at-{mihomo_incarnation['value']}"
    def physical_mihomo_restart(**kwargs):
        restarts.append(kwargs)
        mihomo_incarnation["value"] += 1
        return {"ok": True}
    monkeypatch.setattr(mihomo_runtime, "restart_mihomo_container", physical_mihomo_restart)
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", current_mihomo_incarnation)
    from fwrouter_api.services import mihomo_reconcile, mihomo_reconcile_fingerprint
    mihomo_sha = hashlib.sha256(mihomo_path.read_bytes()).hexdigest()
    proof = {"ok": True, "native_top_level_rules_match": True,
             "selector_membership_matches": True, "guarded_rules_match": True}
    monkeypatch.setattr(mihomo_reconcile, "_native_udp_policy_proof", lambda: proof)
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_current_runtime_incarnation", current_mihomo_incarnation)
    def load_mihomo_state():
        return {
            "active_config_hash": "f" * 64 if physical_component == "mihomo" and mihomo_incarnation["value"] == 1 else mihomo_sha,
            "runtime_incarnation": current_mihomo_incarnation(),
        }
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_load_state", load_mihomo_state)
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_input_receipt_snapshot_matches", lambda _state: True)
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "mihomo_udp_policy_receipt_matches", lambda _state: True)
    monkeypatch.setattr(xray_subscription_service, "_validate_rollback_mihomo_preimage", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(xray_subscription_service, "_publish_xray_generation_rollback_mihomo_udp_receipt", lambda **_k: True)
    monkeypatch.setattr(xray_subscription_service, "_verify_generation_selection_readback", lambda *_a: {"ok": True})
    from fwrouter_api.adapters import mihomo as mihomo_adapter
    monkeypatch.setattr(mihomo_adapter.DEFAULT_MIHOMO_ADAPTER, "check_port", lambda *_a, **_k: True)

    if resume_through_resolver:
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        from fwrouter_api.services import subscription
        monkeypatch.setattr(xray_subscription_service, "_checkpoint_inventory_generation_matches", lambda *_a: True)
        monkeypatch.setattr(subscription, "get_subscription_native_generation_state", lambda: {"status": "verified"})
        current_projection_calls: list[bool] = []
        monkeypatch.setattr(
            xray_subscription_service, "_recover_checkpoint_from_current_projection",
            lambda *_a: current_projection_calls.append(True) or {"ok": False},
        )
        original_write = xray_subscription_service._atomic_write_private_checkpoint
        checkpoint_writes = {"count": 0}

        class SimulatedInterruption(BaseException):
            pass

        def interrupt_after_checkpoint_write(path, content):
            checkpoint_writes["count"] += 1
            if crashpoint == "unwitnessed" and checkpoint_writes["count"] == 2:
                raise SimulatedInterruption()
            original_write(path, content)
            interrupt_after = 1 if crashpoint == "plan" else 2
            if checkpoint_writes["count"] == interrupt_after:
                raise SimulatedInterruption()

        if crashpoint == "partial_file":
            import fwrouter_api.services.artifacts as artifact_service
            original_artifact_write = artifact_service.atomic_write_text
            def interrupt_after_xray_artifact(path, text):
                result = original_artifact_write(path, text)
                if Path(path) == config_path:
                    raise SimulatedInterruption()
                return result
            monkeypatch.setattr(artifact_service, "atomic_write_text", interrupt_after_xray_artifact)
        else:
            monkeypatch.setattr(xray_subscription_service, "_atomic_write_private_checkpoint", interrupt_after_checkpoint_write)
        with pytest.raises(SimulatedInterruption):
            with xray_writer_guard(timeout_seconds=5):
                xray_subscription_service._resolve_existing_xray_generation_checkpoint(adapter, checkpoint)
        journal_after_crash = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert journal_after_crash["phase"] == "restore_started"
        assert journal_after_crash["restore_actions"]["xray_completed"] is (crashpoint == "witness")
        monkeypatch.setattr(xray_subscription_service, "_atomic_write_private_checkpoint", original_write)
        if crashpoint == "partial_file":
            monkeypatch.setattr(artifact_service, "atomic_write_text", original_artifact_write)
        with xray_writer_guard(timeout_seconds=5):
            result = xray_subscription_service._resolve_existing_xray_generation_checkpoint(adapter, checkpoint)
        assert current_projection_calls == []
        if crashpoint == "unwitnessed":
            assert result["ok"] is False
            assert result["status"] == "pending"
            assert result["details"]["reason"] == "xray_runtime_ownership_changed"
            assert len(reloads) == 1
            assert restarts == []
            assert json.loads(checkpoint.read_text(encoding="utf-8")) == journal_after_crash
            return
    else:
        result = xray_subscription_service._restore_xray_generation_checkpoint(adapter, checkpoint)

    assert result["ok"] is True, result
    expected_xray_action = (
        "reload" if crashpoint in {"plan", "partial_file"} else "noop"
        if resume_through_resolver else "reload" if physical_component == "xray" else "noop"
    )
    expected_mihomo_action = "noop" if resume_through_resolver else "force_recreate" if physical_component == "mihomo" else "noop"
    assert result["xray_action"] == expected_xray_action
    assert result["mihomo_action"] == expected_mihomo_action
    assert result["xray_reload"] is (physical_component == "xray" and (not resume_through_resolver or crashpoint in {"plan", "partial_file"}))
    assert result["mihomo_restart"] is (physical_component == "mihomo" and not resume_through_resolver)
    assert len(reloads) == int(physical_component == "xray")
    assert len(restarts) == int(physical_component == "mihomo")
    assert not checkpoint.exists()


def test_owned_restore_revision_change_during_native_validation_prevents_active_mutations(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    from fwrouter_api.services import mihomo_config
    from fwrouter_api.services.xray_runtime_state import _xray_bindings_path
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    mihomo_path = Path(mihomo_config._resolved_base_config_path())
    mihomo_path.parent.mkdir(parents=True, exist_ok=True)
    safe_preimage = _rollback_mihomo_config(_rollback_routing_snapshot())
    mihomo_path.write_text(__import__("yaml").safe_dump(safe_preimage, sort_keys=False), encoding="utf-8")
    bindings_path = _xray_bindings_path()
    bindings_path.parent.mkdir(parents=True, exist_ok=True)
    bindings_path.write_text(json.dumps({"bindings": [], "client_modes": [], "handoff_listeners": []}), encoding="utf-8")
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter, generation_id="owned-cas-fixture", tokens=set(), phase="prepared",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    active_before = {
        "xray": config_path.read_bytes(), "mihomo": mihomo_path.read_bytes(),
        "bindings": bindings_path.read_bytes(),
    }
    reloads: list[bool] = []
    original_test = adapter.test_config

    def bump_revision_after_native_validation(path: str):
        result = original_test(path)
        with db_session() as connection:
            from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
            advance_selection_revision(connection)
        return result

    monkeypatch.setattr(adapter, "test_config", bump_revision_after_native_validation)
    monkeypatch.setattr(adapter, "reload", lambda: reloads.append(True))

    result = xray_subscription_service._restore_xray_generation_checkpoint(adapter, checkpoint)

    assert result["ok"] is False
    assert result.get("reason") == "selection_fence_changed", (
        f"rollback stopped at unexpected bounded reason={str(result.get('reason') or 'missing')[:96]}"
    )
    assert config_path.read_bytes() == active_before["xray"]
    assert mihomo_path.read_bytes() == active_before["mihomo"]
    assert bindings_path.read_bytes() == active_before["bindings"]
    assert reloads == []
    assert checkpoint.exists()


@pytest.mark.parametrize("drift", ["snapshot", "fence"])
def test_owned_restore_revalidates_after_reload_before_database_restore(monkeypatch, tmp_path: Path, drift: str) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="restore-race", token="restore-race")
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    from fwrouter_api.services import mihomo_config
    from fwrouter_api.services.xray_runtime_state import _xray_bindings_path
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    mihomo_path = Path(mihomo_config._resolved_base_config_path())
    mihomo_path.parent.mkdir(parents=True, exist_ok=True)
    safe_preimage = _rollback_mihomo_config(_rollback_routing_snapshot())
    mihomo_path.write_text(__import__("yaml").safe_dump(safe_preimage, sort_keys=False), encoding="utf-8")
    bindings_path = _xray_bindings_path()
    bindings_path.parent.mkdir(parents=True, exist_ok=True)
    bindings_path.write_text(json.dumps({"bindings": [], "client_modes": [], "handoff_listeners": []}), encoding="utf-8")
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_profile_snapshots (token, nodes_json, runtime_verified_at, updated_at) VALUES (?, '[]', 'verified', 'original')",
            ("restore-race",),
        )
    checkpoint = xray_subscription_service._write_xray_generation_checkpoint(
        adapter=adapter, generation_id=f"restore-race-{drift}", tokens={"restore-race"}, phase="prepared",
        source_fingerprint=xray_subscription_service._generation_source_fingerprint(),
        staged_generation={"native_validation": {"xray": {"expected_client_identities": []}}},
        managed_email_prefixes=["sub-"],
    )
    with db_session() as connection:
        initial_revision = xray_subscription_service._capture_generation_auto_selection()["selection_revision"]
    original_reload = adapter.reload

    def reload_then_external_drift():
        result = original_reload()
        if drift == "snapshot":
            with db_session() as connection:
                connection.execute(
                    "UPDATE subscription_profile_snapshots SET nodes_json = '[{\"foreign\":true}]', updated_at = 'foreign' WHERE token = ?",
                    ("restore-race",),
                )
        else:
            with db_session() as connection:
                from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
                advance_selection_revision(connection)
        return result

    monkeypatch.setattr(adapter, "reload", reload_then_external_drift)
    from fwrouter_api.services import mihomo_runtime as mihomo_runtime_service
    original_restart = mihomo_runtime_service.restart_mihomo_container
    restart_receipts: list[dict[str, object]] = []

    def record_fenced_restart(**kwargs):
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        before_incarnation = mihomo_runtime_service.get_mihomo_runtime_incarnation()
        with db_session() as connection:
            revision_before = read_selection_revision(connection)
        restart_result = original_restart(**kwargs)
        after_incarnation = mihomo_runtime_service.get_mihomo_runtime_incarnation()
        restart_receipts.append({
            "request": {
                key: kwargs.get(key)
                for key in ("action", "selection_fenced", "expected_selection_revision")
            },
            "revision_before": revision_before,
            "before_incarnation": before_incarnation,
            "result": restart_result,
            "after_incarnation": after_incarnation,
        })
        return restart_result

    monkeypatch.setattr(mihomo_runtime_service, "restart_mihomo_container", record_fenced_restart)
    result = xray_subscription_service._restore_xray_generation_checkpoint(adapter, checkpoint)

    assert result["ok"] is False
    assert result.get("reason") is None, (
        f"rollback declined before post-reload ownership check: {str(result.get('reason') or 'missing')[:96]}"
    )
    assert result.get("xray_reload") is True
    assert result.get("mihomo_restart") is (drift == "snapshot")
    assert result.get("derived_rows_restored") is False
    assert len(restart_receipts) == 1
    restart_receipt = restart_receipts[0]
    request = restart_receipt["request"]
    assert request["action"] == "force_recreate"
    assert request["selection_fenced"] is True
    assert request["expected_selection_revision"] == initial_revision + 1
    if drift == "snapshot":
        assert restart_receipt["revision_before"] == request["expected_selection_revision"]
        assert restart_receipt["result"] == {"ok": True, "action": "test"}
        assert restart_receipt["after_incarnation"] != restart_receipt["before_incarnation"]
    else:
        assert restart_receipt["revision_before"] > request["expected_selection_revision"]
        assert restart_receipt["result"] == {
            "ok": False, "action": "test", "error_code": "VPN_AUTO_SELECTION_REVISION_CONFLICT",
        }
        assert restart_receipt["after_incarnation"] == restart_receipt["before_incarnation"]
    assert checkpoint.exists()
    with db_session() as connection:
        current_snapshot = connection.execute(
            "SELECT nodes_json, updated_at FROM subscription_profile_snapshots WHERE token = ?",
            ("restore-race",),
        ).fetchone()
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
        current_revision = read_selection_revision(connection)
    if drift == "snapshot":
        assert current_snapshot["nodes_json"] == '[{"foreign":true}]'
        assert current_snapshot["updated_at"] == "foreign"
    else:
        assert current_revision > initial_revision
        assert current_snapshot["nodes_json"] == "[]"
        assert current_snapshot["updated_at"] == "original"


def test_generation_recovery_keeps_concurrent_user_override_and_checkpoint(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {"supported_modes": {"direct": True, "selective": False, "vpn": True}, "enforcement_level": "global_vpn_enforced", "traffic_enforcement_guaranteed": True},
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="cas-base", token="cas-base")
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    assert xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")["ok"]
    node = list_desired_subscription_xray_clients("cas-base")[0]
    with db_session() as connection:
        subject = connection.execute(
            "SELECT subject_id FROM subjects WHERE json_extract(metadata_json, '$.detail.client_uuid') = ? LIMIT 1",
            (node["client_uuid"],),
        ).fetchone()
        assert subject is not None
        subject_id = str(subject["subject_id"])
        connection.execute(
            "INSERT INTO subject_user_overrides (subject_id, override_mode, created_by) VALUES (?, 'vpn', 'pytest-user')",
            (subject_id,),
        )
    _seed_subscription_identity(slug="cas-added", token="cas-added")

    def concurrent_intent_change(**_kwargs):
        with db_session() as connection:
            connection.execute(
                "UPDATE subject_user_overrides SET override_mode = 'direct', updated_at = CURRENT_TIMESTAMP WHERE subject_id = ?",
                (subject_id,),
            )
        return {"ok": False, "stage": "injected_readback_failure"}

    monkeypatch.setattr(xray_subscription_service, "_materialize_xray_runtime_bindings", concurrent_intent_change)
    failed = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert failed["ok"] is False
    checkpoint = xray_subscription_service._xray_generation_checkpoint_path(adapter)
    assert checkpoint.exists()
    with db_session() as connection:
        override = connection.execute(
            "SELECT override_mode FROM subject_user_overrides WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()
    assert override["override_mode"] == "direct"


def test_subscription_profile_reconcile_does_not_resurrect_disabled_clients(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="disabled", token="disabled")
    _seed_server("server-1")
    with db_session() as connection:
        connection.execute("UPDATE subscription_accounts SET enabled = 0 WHERE slug = 'disabled'")
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "disabled-old", "email": "sub-disabled-old@fwrouter.local"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    result = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")

    assert result["ok"] is True
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    assert payload["inbounds"][0]["settings"]["clients"] == []
    rendered = render_subscription_profile("disabled", user_agent=None, requested_format="raw-vless")
    assert rendered["ok"] is False
    assert rendered["error_code"] == "SUBSCRIPTION_CLIENT_DISABLED"


def test_vpn_auto_invalid_stage_keeps_database_and_active_xray_unchanged(monkeypatch, tmp_path: Path) -> None:
    """Component boundary test: candidate rejection must compensate only owned intent."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.dnsmasq._discover_router_dns_bindings",
        lambda: [],
    )
    _enable_xray_module()
    _seed_subscription_identity(slug="identity-atomic", token="identity-atomic")
    _seed_server("identity-atomic-node")
    # Keep one durable VPN-auto mapping from before this rejected generation.
    # The invocation may create mappings for the new subscription scope, but
    # compensation must remove only those invocation-owned rows.
    from fwrouter_api.services.subscription_node_identity import register_node, retain_credentials
    from fwrouter_api.services.xray_subscription_service import VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
    with xray_writer_guard():
        with db_session() as connection:
            auto_identity = register_node(connection, VIRTUAL_XRAY_VPN_AUTO_SERVER_ID)
            retained_auto = retain_credentials(
                connection,
                scope="vpn-auto",
                server_id=VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
                client_uuid="11111111-1111-4111-8111-111111111111",
                client_email=xray_subscription_service._vpn_auto_xray_client_email(
                    VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
                ),
            )
            assert retained_auto["client_uuid"] == "11111111-1111-4111-8111-111111111111"
    with db_session() as connection:
        retained_auto_before = dict(connection.execute(
            "SELECT * FROM subscription_node_credentials WHERE scope='vpn-auto' AND identity_id=?",
            (auto_identity,),
        ).fetchone())
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "old-runtime", "email": "vpn-auto-old@fwrouter.local"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    before_db = _database_snapshot()
    before_config = config_path.read_bytes()
    staged_inputs: dict[str, object] = {}
    stage_calls = 0

    def reject_stage(**kwargs):
        nonlocal stage_calls
        stage_calls += 1
        staged_inputs.update(kwargs)
        return {"ok": False, "stage": "mihomo_final_candidate", "error_code": "MIHOMO_CANDIDATE_INVALID"}

    monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", reject_stage)
    for _attempt in range(2):
        result = xray_service.reconcile_xray_vpn_auto_subscription(requested_by="pytest")

        assert result["ok"] is False
        safe_failure = {
            key: result.get(key)
            for key in ("stage", "error_code", "compensation_reason")
        }
        assert stage_calls == _attempt + 1, safe_failure
        assert result["error_code"] == "MIHOMO_CANDIDATE_INVALID", safe_failure
        after_db = _database_snapshot()
        assert before_db == after_db, database_table_diff(before_db, after_db)
        with db_session() as connection:
            retained_auto_after = dict(connection.execute(
                "SELECT * FROM subscription_node_credentials WHERE scope='vpn-auto' AND identity_id=?",
                (auto_identity,),
            ).fetchone())
        assert retained_auto_after == retained_auto_before

    clients = staged_inputs["desired_clients"]
    assert any(
        client["email"] == xray_subscription_service._vpn_auto_xray_client_email(
            VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
        )
        and client["client_uuid"] == "11111111-1111-4111-8111-111111111111"
        for client in clients
    )
    assert before_config == config_path.read_bytes()


def test_vpn_auto_stage_exception_compensates_new_identity_intent(monkeypatch, tmp_path: Path) -> None:
    """Component boundary test for an exception before checkpoint admission."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="exception", token="exception")
    _seed_server("exception-node")
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "old-runtime", "email": "vpn-auto-old@fwrouter.local"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    before_db = _database_snapshot()
    before_config = config_path.read_bytes()
    # Isolate this compensation test from planner behavior, which has separate
    # coverage; the actual durable credential preparation and cleanup remain real.
    monkeypatch.setattr(
        xray_subscription_service, "_prospective_profile_bindings",
        lambda *_args, **_kwargs: ([], [], []),
    )
    stage_calls = 0

    def raise_during_stage(**_kwargs):
        nonlocal stage_calls
        stage_calls += 1
        raise RuntimeError("test-only candidate validation exception")

    monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", raise_during_stage)
    failed = xray_service.reconcile_xray_vpn_auto_subscription(requested_by="pytest")

    assert failed["ok"] is False
    assert stage_calls == 1, {
        key: failed.get(key) for key in ("stage", "error_code", "compensation_reason")
    }
    assert failed["stage"] == "native_candidate_validation"
    assert failed["error_code"] == "XRAY_GENERATION_CANDIDATE_VALIDATION_FAILED"
    assert _database_snapshot() == before_db
    assert config_path.read_bytes() == before_config


def test_vpn_auto_source_fence_change_preserves_unverified_identity_intent(monkeypatch, tmp_path: Path) -> None:
    """Component identity-compensation test with planner isolated at its boundary."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="source-fence", token="source-fence")
    _seed_server("source-fence-node")
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "old-runtime", "email": "vpn-auto-old@fwrouter.local"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    before_db = _database_snapshot()
    # This test owns the compensation/source-fence contract. The real planner
    # is covered separately; keeping it out prevents unrelated malformed
    # synthetic server projections from stopping execution before injection.
    monkeypatch.setattr(
        xray_subscription_service, "_prospective_profile_bindings",
        lambda *_args, **_kwargs: ([], [], []),
    )
    stage_calls = 0

    def invalidate_source_fence(**_kwargs):
        nonlocal stage_calls
        stage_calls += 1
        with db_session() as connection:
            connection.execute(
                "UPDATE servers SET raw_json=? WHERE server_id=?",
                (json.dumps({"test_source_revision": "changed"}), "source-fence-node"),
            )
        return {"ok": False, "stage": "mihomo_final_candidate", "error_code": "MIHOMO_CANDIDATE_INVALID"}

    monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", invalidate_source_fence)
    failed = xray_service.reconcile_xray_vpn_auto_subscription(requested_by="pytest")

    assert failed["ok"] is False
    safe_failure = {
        key: failed.get(key)
        for key in ("stage", "error_code", "compensation_reason")
    }
    assert stage_calls == 1, safe_failure
    assert failed["error_code"] == "XRAY_IDENTITY_INTENT_COMPENSATION_UNVERIFIED", safe_failure
    assert failed["compensation_reason"] == "source_fingerprint_changed", safe_failure
    after_db = _database_snapshot()
    assert after_db != before_db
    with db_session() as connection:
        durable = [dict(row) for row in connection.execute(
            "SELECT c.scope, c.client_uuid, c.client_email FROM subscription_node_credentials c "
            "JOIN subscription_node_aliases a ON a.identity_id=c.identity_id "
            "WHERE a.server_id=? ORDER BY c.scope",
            ("source-fence-node",),
        )]
    assert durable
    assert any(row["scope"] == "subscription:source-fence" for row in durable)


def test_vpn_auto_external_reference_blocks_identity_compensation(monkeypatch, tmp_path: Path) -> None:
    """Component identity-compensation test with planner isolated at its boundary."""
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="ownership", token="ownership")
    _seed_server("ownership-node")
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    # Exercise real credential preparation and compensation while leaving
    # unrelated binding-planner semantics to their own component/native tests.
    monkeypatch.setattr(
        xray_subscription_service, "_prospective_profile_bindings",
        lambda *_args, **_kwargs: ([], [], []),
    )
    stage_calls = 0

    def publish_external_reference(**_kwargs):
        nonlocal stage_calls
        stage_calls += 1
        with db_session() as connection:
            credential = connection.execute(
                "SELECT a.server_id, c.client_uuid, c.client_email FROM subscription_node_aliases a "
                "JOIN subscription_node_credentials c ON c.identity_id=a.identity_id "
                "WHERE a.server_id=? AND c.scope=?",
                ("ownership-node", "subscription:ownership"),
            ).fetchone()
            assert credential is not None
            connection.execute(
                "INSERT INTO subscription_profile_snapshots (token, nodes_json, runtime_verified_at, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                ("ownership", json.dumps([dict(credential)])),
            )
        return {"ok": False, "stage": "mihomo_final_candidate", "error_code": "MIHOMO_CANDIDATE_INVALID"}

    monkeypatch.setattr(xray_subscription_service, "_stage_profile_native_candidates", publish_external_reference)
    failed = xray_service.reconcile_xray_vpn_auto_subscription(requested_by="pytest")

    assert failed["ok"] is False
    safe_failure = {
        key: failed.get(key)
        for key in ("stage", "error_code", "compensation_reason")
    }
    assert stage_calls == 1, safe_failure
    assert failed["error_code"] == "XRAY_IDENTITY_INTENT_COMPENSATION_UNVERIFIED", safe_failure
    assert failed["compensation_reason"] == "identity_projection_references_changed", safe_failure
    with db_session() as connection:
        credential = connection.execute(
            "SELECT c.client_uuid, c.client_email FROM subscription_node_aliases a "
            "JOIN subscription_node_credentials c ON c.identity_id=a.identity_id "
            "WHERE a.server_id=? AND c.scope=?",
            ("ownership-node", "subscription:ownership"),
        ).fetchone()
        snapshot = connection.execute(
            "SELECT nodes_json FROM subscription_profile_snapshots WHERE token=?", ("ownership",),
        ).fetchone()
    assert credential is not None
    assert snapshot is not None
    assert json.loads(snapshot["nodes_json"])[0]["client_uuid"] == credential["client_uuid"]


def test_identity_compensation_allows_unchanged_preexisting_subject_and_snapshot_references(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="compensation-preimage", token="compensation-preimage")
    identity_id = "identity:compensation-preimage"
    server_id = "sub:compensation-preimage"
    scope = "subscription:compensation-preimage"
    client_uuid = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
    client_email = "client-compensation-preimage@example.invalid"
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, "
            "stable_key, desired_mode, metadata_json) VALUES (?, 'subscription_client', 'vless_client', "
            "'xray', ?, 'direct', ?)",
            ("xray:compensation-preimage", server_id, json.dumps({"detail": {
                "client_uuid": client_uuid, "email": client_email,
            }})),
        )
        connection.execute(
            "INSERT INTO subscription_profile_snapshots (token, nodes_json, runtime_verified_at, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            ("compensation-preimage", json.dumps([{
                "server_id": server_id, "client_uuid": client_uuid, "client_email": client_email,
            }])),
        )
        preimage_sha256 = xray_subscription_service._identity_projection_reference_sha256(connection)
        connection.execute(
            "INSERT INTO subscription_node_identities "
            "(identity_id, origin_server_id, current_server_id, revision, provenance_sha256) "
            "VALUES (?, ?, ?, 1, ?)",
            (identity_id, server_id, server_id, "a" * 64),
        )
        connection.execute(
            "INSERT INTO subscription_node_aliases (server_id, identity_id) VALUES (?, ?)",
            (server_id, identity_id),
        )
        connection.execute(
            "INSERT INTO subscription_node_credentials (scope, identity_id, client_uuid, client_email) "
            "VALUES (?, ?, ?, ?)",
            (scope, identity_id, client_uuid, client_email),
        )
        identity = dict(connection.execute(
            "SELECT * FROM subscription_node_identities WHERE identity_id=?", (identity_id,),
        ).fetchone())
        alias = dict(connection.execute(
            "SELECT * FROM subscription_node_aliases WHERE server_id=?", (server_id,),
        ).fetchone())
        credential = dict(connection.execute(
            "SELECT * FROM subscription_node_credentials WHERE identity_id=?", (identity_id,),
        ).fetchone())
        subject_before = dict(connection.execute(
            "SELECT * FROM subjects WHERE subject_id=?", ("xray:compensation-preimage",),
        ).fetchone())
        snapshot_before = dict(connection.execute(
            "SELECT * FROM subscription_profile_snapshots WHERE token=?",
            ("compensation-preimage",),
        ).fetchone())
    refs_before = {
        "subject": "xray:compensation-preimage",
        "snapshot": "compensation-preimage",
    }
    checkpoint = tmp_path / "missing-checkpoint.json"
    monkeypatch.setattr(xray_subscription_service, "_generation_source_fingerprint", lambda: "source")
    with xray_writer_guard():
        result = xray_subscription_service._discard_unapplied_profile_identity_intent(
            {"identities": [identity], "aliases": [alias], "credentials": [credential],
             "external_reference_preimage_sha256": preimage_sha256},
            checkpoint_path=checkpoint, checkpoint_preimage_exists=False,
            checkpoint_preimage_sha256=None, expected_source_fingerprint="source",
        )
    assert result == {"ok": True, "removed": 3}
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM subjects WHERE subject_id=?", (refs_before["subject"],),
        ).fetchone() is not None
        subject_after = dict(connection.execute(
            "SELECT * FROM subjects WHERE subject_id=?", (refs_before["subject"],),
        ).fetchone())
        snapshot = connection.execute(
            "SELECT * FROM subscription_profile_snapshots WHERE token=?",
            (refs_before["snapshot"],),
        ).fetchone()
        assert snapshot is not None
        assert subject_after == subject_before
        assert dict(snapshot) == snapshot_before
        assert json.loads(snapshot["nodes_json"])[0]["client_uuid"] == client_uuid
        assert connection.execute(
            "SELECT 1 FROM subscription_node_identities WHERE identity_id=?", (identity_id,),
        ).fetchone() is None


def test_identity_reference_preimage_rejects_malformed_projection_before_cleanup(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="malformed-preimage", token="malformed-preimage")
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_profile_snapshots (token, nodes_json, runtime_verified_at, updated_at) "
            "VALUES ('malformed-preimage', '{', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        with pytest.raises(ValueError, match="IDENTITY_SNAPSHOT_PROJECTION_UNREADABLE"):
            xray_subscription_service._identity_projection_reference_sha256(connection)


def test_public_subscription_profile_is_read_only_and_exportable_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _enable_xray_module()
    _seed_subscription_identity(slug="readonly", token="readonly")
    _seed_server("server-1")
    desired = list_desired_subscription_xray_clients("readonly")
    assert desired
    before = _database_snapshot()

    rendered = render_subscription_profile("readonly", user_agent=None, requested_format="raw-vless")

    assert rendered["ok"] is True
    assert rendered["nodes_count"] == 0
    assert rendered["content"] == ""
    assert _database_snapshot() == before


def test_public_vless_subscription_contains_verified_manual_custom_proxy(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subscription_identity(slug="manual-proxy", token="manual-proxy")
    _seed_server("custom-https:manual", server_name="Manual Proxy")
    with db_session() as connection:
        connection.execute(
            "UPDATE server_preferences SET vpn_auto_priority = -1 WHERE server_id = 'custom-https:manual'"
        )
        connection.execute(
            "INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port) VALUES ('custom-https:manual', 'socks5', 'proxy.example.test', 1080)"
        )

    desired = list_desired_subscription_xray_clients("manual-proxy")
    proxy_node = next(node for node in desired if node["server_id"] == "custom-https:manual")
    promote_runtime_verified_subscription_nodes(desired)
    rendered = render_subscription_profile("manual-proxy", user_agent=None, requested_format="raw-vless")

    assert rendered["ok"] is True
    assert any(node["server_id"] == "custom-https:manual" for node in rendered["nodes"])
    assert proxy_node["client_uuid"] in rendered["content"]


def test_public_subscription_uses_last_verified_snapshot_during_inventory_change(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="atomic", token="atomic")
    _seed_server("server-old")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    converged = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    assert converged["ok"] is True
    old_nodes = list_desired_subscription_xray_clients("atomic")
    assert old_nodes

    # Model a persisted refresh candidate before its runtime/profile promote.
    _seed_server("server-new")
    with db_session() as connection:
        connection.execute("UPDATE servers SET inventory_state = 'missing' WHERE server_id = 'server-old'")

    before = _database_snapshot()
    rendered = render_subscription_profile("atomic", user_agent=None, requested_format="raw-vless")

    assert rendered["ok"] is True
    assert rendered["nodes_count"] == len(old_nodes)
    assert old_nodes[0]["client_uuid"] in rendered["content"]
    assert _database_snapshot() == before


def test_failed_profile_materialization_filters_last_public_snapshot_to_active_identity_pairs(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    _enable_xray_module()
    _seed_subscription_identity(slug="preserved", token="preserved")
    _seed_server("server-old")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    assert xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")["ok"] is True
    old_nodes = list_desired_subscription_xray_clients("preserved")

    _seed_server("server-new")
    with db_session() as connection:
        connection.execute("UPDATE servers SET inventory_state = 'missing' WHERE server_id = 'server-old'")
    monkeypatch.setattr(
        xray_subscription_service,
        "_materialize_xray_runtime_bindings",
        lambda **_kwargs: {"ok": False, "status": "failed", "error": {"code": "XRAY_TEST_FAILURE"}},
    )

    failed = xray_service.reconcile_xray_subscription_profile_nodes(requested_by="pytest")
    from fwrouter_api.services.subscription_profiles import filter_runtime_exportable_subscription_nodes
    runtime_visible = filter_runtime_exportable_subscription_nodes(old_nodes)
    rendered = render_subscription_profile("preserved", user_agent=None, requested_format="raw-vless")

    assert failed["ok"] is False
    assert rendered["nodes_count"] == len(runtime_visible)
    assert all(node["client_uuid"] in rendered["content"] for node in runtime_visible)
    assert all(
        node["client_uuid"] not in rendered["content"]
        for node in old_nodes
        if node not in runtime_visible
    )


def test_xray_binding_reload_failure_restores_active_config(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-old", "email": "old@example.test"}])
    original = config_path.read_text(encoding="utf-8")
    runner = _FakeRunner()
    runner.reload_result = XrayApplyResult(ok=False, message="reload failed", error_code="XRAY_RELOAD_FAILED")
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.materialize_client_bindings(
        [{
            "subject_id": "xray:uuid-old",
            "client_id": "uuid-old",
            "client_uuid": "uuid-old",
            "client_email": "old@example.test",
            "selected_server_id": "vpn-global",
            "selected_server_source": "vpn_auto",
            "status": "pending",
            "match_key": "xray-client-uuid:uuid-old",
        }]
    )

    assert result.ok is False
    assert config_path.read_text(encoding="utf-8") == original
    assert len([call for call in runner.calls if call[0] == "reload"]) == 2


def test_materialize_client_bindings_enables_xray_stats_api(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-stats", "email": "stats@example.test"}])
    adapter = _build_adapter(tmp_path)

    result = adapter.materialize_client_bindings(
        [
            {
                "subject_id": "xray:uuid-stats",
                "client_id": "uuid-stats",
                "client_uuid": "uuid-stats",
                "client_email": "stats@example.test",
                "selected_server_id": "server-1",
                "selected_server_source": "vpn_auto",
                "status": "applied",
                "match_key": "xray-client-uuid:uuid-stats",
                "applied_at": "2026-06-02T00:00:00+00:00",
            }
        ]
    )

    assert result.ok is True

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    assert payload["api"]["tag"] == "fwrouter-api"
    assert payload["api"]["services"] == ["StatsService", "HandlerService"]
    assert payload["stats"] == {}
    assert payload["policy"]["levels"]["0"]["statsUserUplink"] is True
    assert payload["policy"]["levels"]["0"]["statsUserDownlink"] is True
    assert "applied_at" not in payload["inbounds"][0]["settings"]["clients"][0]["fwrouterBinding"]

    api_inbound = next(inbound for inbound in payload["inbounds"] if inbound.get("tag") == "fwrouter-api")
    assert api_inbound["listen"] == "127.0.0.1"
    assert api_inbound["port"] == 10085
    assert api_inbound["protocol"] == "dokodemo-door"

    api_outbound = next(outbound for outbound in payload["outbounds"] if outbound.get("tag") == "fwrouter-api")
    assert api_outbound["protocol"] == "freedom"

    api_rule = next(rule for rule in payload["routing"]["rules"] if rule.get("outboundTag") == "fwrouter-api")
    assert api_rule["inboundTag"] == ["fwrouter-api"]


def test_loaded_xray_users_are_normalized_from_handler_service(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    runner.loaded_users_stdout = json.dumps({"users": [{
        "email": "fixture@example.test",
        "account": {"_TypedMessage_": "xray.proxy.vless.Account", "id": "11111111-1111-4111-8111-111111111111"},
    }]})
    adapter = _build_adapter(tmp_path, runner=runner)

    assert adapter.list_loaded_client_identities() == [
        ("11111111-1111-4111-8111-111111111111", "fixture@example.test"),
    ]
    assert runner.calls == [("api_inbound_users", {"tag": "vless-ws"})]


@pytest.mark.parametrize("stdout", ["{}", '{"users": []}'])
def test_loaded_xray_users_accept_empty_handler_service_response(monkeypatch, tmp_path: Path, stdout: str) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    runner.loaded_users_stdout = stdout
    adapter = _build_adapter(tmp_path, runner=runner)

    assert adapter.list_loaded_client_identities() == []
    assert runner.calls == [("api_inbound_users", {"tag": "vless-ws"})]


@pytest.mark.parametrize("stdout", [
    "[]", '{"error": "unexpected"}', '{"users": null}', '{"users": {}}',
])
def test_loaded_xray_users_reject_malformed_response_shapes(monkeypatch, tmp_path: Path, stdout: str) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    runner.loaded_users_stdout = stdout
    adapter = _build_adapter(tmp_path, runner=runner)

    with pytest.raises(XrayAdapterError) as captured:
        adapter.list_loaded_client_identities()

    assert captured.value.code == "XRAY_API_READBACK_INVALID_SHAPE"


def test_loaded_xray_users_readback_errors_do_not_return_native_output(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    runner.loaded_users_stdout = '{"users":[{"email":"credential-like-secret"}]}'
    adapter = _build_adapter(tmp_path, runner=runner)

    with pytest.raises(XrayAdapterError) as captured:
        adapter.list_loaded_client_identities()

    assert captured.value.code == "XRAY_API_READBACK_INVALID_ACCOUNT"
    assert "credential-like-secret" not in str(captured.value)


def test_runtime_incarnation_requires_running_container_and_valid_started_at(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)

    incarnation = adapter.get_runtime_incarnation()
    assert len(incarnation) == 64
    assert runner.calls == [
        ("runtime_container_id", {}),
        ("runtime_inspect", {"container_id": "a" * 64}),
    ]

    runner.runtime_inspect_stdout = f"{'a' * 64}|false|2026-10-04T12:00:00Z"
    with pytest.raises(XrayAdapterError) as stopped:
        adapter.get_runtime_incarnation()
    assert stopped.value.code == "XRAY_RUNTIME_NOT_RUNNING"

    runner.runtime_inspect_stdout = f"{'a' * 64}|true|0001-01-01T00:00:00Z"
    with pytest.raises(XrayAdapterError) as invalid_started_at:
        adapter.get_runtime_incarnation()
    assert invalid_started_at.value.code == "XRAY_RUNTIME_NOT_RUNNING"


def test_runtime_config_digest_is_parsed_without_exposing_raw_output(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runner = _FakeRunner()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "digest-user", "email": "digest@example.test"}])
    adapter = _build_adapter(tmp_path, runner=runner)

    assert adapter.get_runtime_config_sha256() == hashlib.sha256(adapter.config_path.read_bytes()).hexdigest()
    runner.runtime_config_archive_override = b"secret-bearing malformed archive"
    with pytest.raises(XrayAdapterError) as invalid:
        adapter.get_runtime_config_sha256()
    assert invalid.value.code == "XRAY_RUNTIME_CONFIG_DIGEST_UNAVAILABLE"
    assert "secret-bearing" not in str(invalid.value)


def test_materialize_client_bindings_skips_reload_when_config_unchanged(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-stable", "email": "stable@example.test"}])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    bindings = [
        {
            "subject_id": "xray:uuid-stable",
            "client_id": "uuid-stable",
            "client_uuid": "uuid-stable",
            "client_email": "stable@example.test",
            "selected_server_id": "server-1",
            "selected_server_source": "vpn_auto",
            "status": "applied",
            "match_key": "xray-client-uuid:uuid-stable",
            "applied_at": "2026-06-02T00:00:00+00:00",
        }
    ]

    first = adapter.materialize_client_bindings(bindings)
    runner.calls.clear()
    second = adapter.materialize_client_bindings(bindings)

    assert first.ok is True
    assert second.ok is True
    assert second.details["stage"] == "unchanged"
    assert second.details["config_changed"] is False
    assert second.details["reload"] == {"skipped": True, "reason": "config_unchanged"}
    assert runner.calls == []


def test_materialize_xray_bindings_fails_when_scoped_rule_missing(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-missing-rule", "email": "missing@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    monkeypatch.setattr(
        adapter,
        "materialize_client_bindings",
        lambda bindings, client_modes=None, force_reload=False: XrayApplyResult(
            ok=True,
            message="claimed ok without changing config",
            details={"stage": "unchanged"},
        ),
    )

    result = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )

    assert result["ok"] is False
    assert result["stage"] == "runtime_convergence"
    assert result["result"]["error_code"] == "XRAY_BINDINGS_CONVERGENCE_FAILED"
    assert (
        result["convergence"]["missing_outbounds"]
        or result["convergence"]["missing_rules"]
        or result["convergence"]["wrong_api_rules"]
    )


def test_xray_create_job_fails_when_effective_runtime_stays_stale(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
    monkeypatch.setattr(
        adapter,
        "materialize_client_bindings",
        lambda bindings, client_modes=None, force_reload=False: XrayApplyResult(
            ok=True,
            message="claimed ok without changing active config",
            details={"stage": "unchanged"},
        ),
    )

    result = xray_clients_service.run_xray_client_create_job(
        {
            "job_id": "job-stale-runtime",
            "requested_by": "pytest",
            "input": {"alias": "Stale", "requested_by": "pytest"},
        }
    )

    assert result["job_status"] == "failed"
    assert result["operation"] == "vless_client_create"
    assert result["stage"] == "runtime_convergence"
    assert result["error_code"] == "XRAY_BINDINGS_CONVERGENCE_FAILED"


def test_materialize_xray_bindings_fails_when_client_rule_points_to_fwrouter_api(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-api-rule", "email": "api-rule@example.test"}])
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["inbounds"][0]["tag"] = "vless-ws"
    payload["api"] = {"tag": "fwrouter-api", "services": ["StatsService"]}
    payload["routing"] = {
        "rules": [
            {
                "type": "field",
                "inboundTag": ["vless-ws"],
                "user": ["api-rule@example.test"],
                "outboundTag": "fwrouter-api",
            }
        ]
    }
    payload["outbounds"] = [{"tag": "fwrouter-api", "protocol": "freedom"}]
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    monkeypatch.setattr(
        adapter,
        "materialize_client_bindings",
        lambda bindings, client_modes=None, force_reload=False: XrayApplyResult(
            ok=True,
            message="claimed ok without changing active config",
            details={"stage": "unchanged"},
        ),
    )

    result = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )

    assert result["ok"] is False
    assert result["stage"] == "runtime_convergence"
    assert result["convergence"]["wrong_api_rules"]


def test_xray_create_job_fails_when_mihomo_handoff_prepare_fails(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
    monkeypatch.setattr(
        mihomo_config_service,
        "reconcile_mihomo_runtime",
        lambda *_args, **_kwargs: {
            "ok": False,
            "error_code": "MIHOMO_HANDOFF_MISSING",
            "error_message": "missing handoff",
        },
    )

    result = xray_clients_service.run_xray_client_create_job(
        {
            "job_id": "job-mihomo-missing",
            "requested_by": "pytest",
            "input": {"alias": "No Handoff", "requested_by": "pytest"},
        }
    )

    assert result["job_status"] == "failed"
    assert result["stage"] == "mihomo_handoff_prepare"
    assert result["operation"] == "vless_client_create"


def test_xray_client_delete_removes_effective_runtime_binding_and_is_repeatable(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )

    created = xray_service.create_xray_client(alias="Delete Me", requested_by="pytest")
    assert created["ok"] is True
    client_id = created["client"]["client_id"]
    deleted = xray_service.delete_xray_client(client_id, requested_by="pytest")
    deleted_again = xray_service.delete_xray_client(client_id, requested_by="pytest")

    assert deleted["ok"] is True
    assert deleted["operation"] == "vless_client_delete"
    assert deleted_again["ok"] is True
    assert deleted_again["stage"] == "noop"
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    clients = payload["inbounds"][0]["settings"]["clients"]
    assert all(client.get("id") != client_id for client in clients)
    assert not any(str(outbound.get("tag") or "").startswith("fwrouter-egress-") for outbound in payload["outbounds"])
    assert not any(
        client_id in {str(item) for item in (rule.get("user") or [])}
        for rule in payload.get("routing", {}).get("rules", [])
    )


def test_reconcile_clients_bulk_updates_managed_subscription_nodes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(
        config_path,
        [
            {"id": "uuid-old", "email": "sub-token-stale@fwrouter.local"},
            {"id": "uuid-keep", "email": "regular@example.test"},
        ],
    )
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.reconcile_clients(
        desired_clients=[
            {
                "client_uuid": "uuid-a",
                "email": "sub-token-a@fwrouter.local",
                "alias": "Token / A",
            },
            {
                "client_uuid": "uuid-b",
                "email": "sub-token-b@fwrouter.local",
                "alias": "Token / B",
            },
        ],
        managed_email_prefixes=["sub-token-"],
    )

    assert result.ok is True
    assert [call[0] for call in runner.calls] == ["test_config", "reload"]
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    clients = {
        client["email"]: client
        for client in payload["inbounds"][0]["settings"]["clients"]
    }
    assert "regular@example.test" in clients
    assert "sub-token-stale@fwrouter.local" not in clients
    assert clients["sub-token-a@fwrouter.local"]["id"] == "uuid-a"
    assert clients["sub-token-a@fwrouter.local"]["fwrouterAlias"] == "Token / A"
    assert clients["sub-token-b@fwrouter.local"]["id"] == "uuid-b"
    assert result.details["config_changed"] is True
    assert len(result.details["created"]) == 2
    assert len(result.details["deleted"]) == 1


def test_route_smoke_through_testclient(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        status = client.get("/api/v2/xray")
        created = client.post(
            "/api/v2/xray/clients",
            json={"alias": "Portal", "requested_by": "pytest"},
        )
        job = _wait_for_job_result(client, created.json()["data"]["job"]["job_id"])
        created_payload = job["result"]["xray_client"]
        clients = client.get("/api/v2/xray/clients")
        subscription = client.get(f"/api/v2/xray/clients/{created_payload['client']['client_id']}/subscription")
        synced = client.post("/api/v2/xray/sync-subjects", json={"requested_by": "pytest"})

    assert status.status_code == 200
    assert status.json()["data"]["xray"]["forced_vpn_ready"] is False
    assert status.json()["data"]["xray"]["module"]["lifecycle_mode"] == "none"
    assert created.status_code == 200
    assert created.json()["data"]["job"]["job_type"] == "xray_client_create"
    assert job["status"] == "success"
    assert created_payload["client"]["client_id"]
    assert clients.status_code == 200
    assert len(clients.json()["data"]["clients"]) == 1
    assert subscription.status_code == 200
    assert "xray.example.test:443" in subscription.json()["data"]["subscription"]["subscription_uri"]
    assert synced.status_code == 200


def _delete_subscription_profile_and_wait(client: TestClient, profile_ref: str) -> dict[str, object]:
    response = client.request(
        "DELETE", f"/api/v2/xray/subscription-profiles/{profile_ref}", json={"requested_by": "pytest"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    profile = data["subscription_profile"]
    if profile is None:
        job = _wait_for_job_result(client, data["job"]["job_id"])
        terminal_result = job.get("result")
        assert isinstance(terminal_result, dict), job
        profile = terminal_result["subscription_profile"]
    assert isinstance(profile, dict)
    return profile


def test_external_client_create_materializes_subscription_profile_and_delete_hard_deletes_it(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        created = client.post(
            "/api/v2/xray/clients",
            json={"alias": "Misha", "email": "misha", "requested_by": "pytest"},
        )
        job = _wait_for_job_result(client, created.json()["data"]["job"]["job_id"])
        created_payload = job["result"]["xray_client"]
        other_created = client.post(
            "/api/v2/xray/clients",
            json={"alias": "Other", "email": "other", "requested_by": "pytest"},
        )
        other_job = _wait_for_job_result(client, other_created.json()["data"]["job"]["job_id"])
        assert other_job["status"] == "success"
        other_prefix = f"sub-{hashlib.sha1(b'other').hexdigest()[:10]}-"
        profile = client.get(
            "/s/misha",
            headers={"X-Forwarded-Host": "xray.example.test", "X-Forwarded-Proto": "https"},
        )
        with db_session() as connection:
            before_delete_subjects = connection.execute(
                """
                SELECT subject_id
                FROM subjects
                WHERE implementation_kind = 'xray'
                  AND subject_type = 'explicit_external_client'
                  AND subject_role = 'vless_client'
                  AND (
                      lower(coalesce(alias, '')) LIKE '%misha%'
                      OR lower(coalesce(display_name, '')) LIKE '%misha%'
                      OR lower(coalesce(metadata_json, '')) LIKE '%misha%'
                  )
                ORDER BY subject_id
                """
            ).fetchall()
            before_delete_overrides = connection.execute(
                """
                SELECT o.subject_id
                FROM subject_server_overrides AS o
                JOIN subjects AS s ON s.subject_id = o.subject_id
                WHERE s.implementation_kind = 'xray'
                  AND s.subject_type = 'explicit_external_client'
                  AND s.subject_role = 'vless_client'
                  AND (
                      lower(coalesce(s.alias, '')) LIKE '%misha%'
                      OR lower(coalesce(s.display_name, '')) LIKE '%misha%'
                      OR lower(coalesce(s.metadata_json, '')) LIKE '%misha%'
                  )
                """
            ).fetchall()
            other_subjects_before = connection.execute(
                "SELECT subject_id FROM subjects WHERE lower(json_extract(metadata_json, '$.detail.email')) LIKE ? ORDER BY subject_id",
                (f"{other_prefix}%",),
            ).fetchall()
            account_row = connection.execute(
                "SELECT account_id FROM subscription_accounts WHERE slug = 'misha' LIMIT 1"
            ).fetchone()
            assert account_row is not None
            assert connection.execute(
                "SELECT 1 FROM subscription_profile_snapshots WHERE token = 'misha'"
            ).fetchone() is not None
            delete_ref = f"subscription-account:{account_row['account_id']}"
        deleted_payload = _delete_subscription_profile_and_wait(client, delete_ref)
        deleted_again_payload = _delete_subscription_profile_and_wait(client, delete_ref)
        after_delete = client.get(
            "/s/misha",
            headers={"X-Forwarded-Host": "xray.example.test", "X-Forwarded-Proto": "https"},
        )

    assert created.status_code == 200
    assert job["status"] == "success"
    assert created_payload["subscription_url"] == "/s/misha"
    assert profile.status_code == 200
    assert "vless://" in profile.text
    assert "xray.example.test:443" in profile.text
    assert len(before_delete_subjects) >= 2
    assert len(before_delete_overrides) >= 1
    assert len(other_subjects_before) >= 1
    assert deleted_payload["deleted_linked_clients_count"] == 1
    assert deleted_payload["cleanup"]["subjects_deleted"] == len(before_delete_subjects)
    assert deleted_payload["cleanup"]["server_overrides_deleted"] == len(before_delete_overrides)
    assert deleted_again_payload["ok"] is False
    assert deleted_again_payload["result"]["error_code"] == "SUBSCRIPTION_PROFILE_NOT_FOUND"
    assert after_delete.status_code == 404

    with db_session() as connection:
        account = connection.execute(
            "SELECT account_id FROM subscription_accounts WHERE slug = 'misha'"
        ).fetchone()
        subscription_client = connection.execute(
            "SELECT token FROM subscription_clients WHERE token = 'misha'"
        ).fetchone()
        snapshot = connection.execute(
            "SELECT token FROM subscription_profile_snapshots WHERE token = 'misha'"
        ).fetchone()
        job_result = connection.execute(
            "SELECT result_json FROM jobs WHERE job_type = 'xray_subscription_profile_delete' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        remaining_subjects = connection.execute(
            """
            SELECT subject_id
            FROM subjects
            WHERE implementation_kind = 'xray'
              AND subject_type = 'explicit_external_client'
              AND subject_role = 'vless_client'
              AND (
                  lower(coalesce(alias, '')) LIKE '%misha%'
                  OR lower(coalesce(display_name, '')) LIKE '%misha%'
                  OR lower(coalesce(metadata_json, '')) LIKE '%misha%'
              )
            """
        ).fetchall()
        other_subjects_after = connection.execute(
            "SELECT subject_id FROM subjects WHERE lower(json_extract(metadata_json, '$.detail.email')) LIKE ? ORDER BY subject_id",
            (f"{other_prefix}%",),
        ).fetchall()
        remaining_overrides = connection.execute(
            """
            SELECT o.subject_id
            FROM subject_server_overrides AS o
            LEFT JOIN subjects AS s ON s.subject_id = o.subject_id
            WHERE lower(coalesce(o.subject_id, '')) LIKE '%misha%'
               OR lower(coalesce(s.alias, '')) LIKE '%misha%'
               OR lower(coalesce(s.display_name, '')) LIKE '%misha%'
               OR lower(coalesce(s.metadata_json, '')) LIKE '%misha%'
            """
        ).fetchall()
        delete_event = connection.execute(
            """
            SELECT event_type, details_json
            FROM operational_logs
            WHERE event_type = 'external_client.deleted'
            ORDER BY created_at
            """
        ).fetchall()
    assert account is None
    assert subscription_client is None
    assert snapshot is None
    serialized_job_result = job_result["result_json"] if job_result else ""
    assert "misha" not in serialized_job_result.lower()
    assert "uuid-" not in serialized_job_result.lower()
    assert "@fwrouter.local" not in serialized_job_result.lower()
    assert remaining_subjects == []
    assert [row["subject_id"] for row in other_subjects_after] == [row["subject_id"] for row in other_subjects_before]
    assert remaining_overrides == []
    assert len(delete_event) == 1
    event_details = json.loads(delete_event[0]["details_json"])
    assert event_details["subscription_ref"].startswith("sub-profile:")
    assert event_details["requested_by"] == "pytest"
    assert event_details["subjects_deleted"] == len(before_delete_subjects)
    assert "misha" not in json.dumps(event_details)

    config_payload = json.loads(config_path.read_text(encoding="utf-8"))
    emails = {
        str(client.get("email") or "")
        for client in config_payload["inbounds"][0]["settings"]["clients"]
    }
    assert not any(email.startswith(f"sub-{hashlib.sha1(b'misha').hexdigest()[:10]}-") for email in emails)
    assert "misha" not in emails
    assert any(email.startswith(other_prefix) for email in emails)


def test_subscription_profile_delete_reference_resolves_exact_account_and_fails_closed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (?, ?, ?, 1)",
            [(71, "target-profile", "Target"), (72, "other-profile", "Other")],
        )
        connection.execute(
            "INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (73, 'disabled-profile', 'Disabled', 0)"
        )
        connection.execute(
            "INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (74, 'legacy-profile', 'Legacy', 1)"
        )
        connection.executemany(
            "INSERT INTO subscription_clients (account_id, token, enabled) VALUES (?, ?, 1)",
            [(71, "target-profile"), (73, "disabled-profile"), (74, "legacy-profile")],
        )
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (75, 'multi-profile', 'Multi', 1)")
        connection.executemany(
            "INSERT INTO subscription_clients (account_id, token, enabled) VALUES (75, ?, 1)",
            [("multi-profile-a",), ("multi-profile-b",)],
        )

    class _FakeJobManager:
        def __init__(self) -> None:
            self.created: list[dict[str, object]] = []

        def create(self, job_type: str, **kwargs: object) -> dict[str, object]:
            job = {"job_id": f"job-{len(self.created) + 1}", "job_type": job_type, "status": "queued", **kwargs}
            self.created.append(job)
            return job

        def start_job_and_wait(self, job_id: str, *, timeout_seconds: int) -> dict[str, object] | None:
            return next((job for job in self.created if job["job_id"] == job_id), None)

    manager = _FakeJobManager()
    monkeypatch.setattr(xray_subscription_service, "get_default_job_manager", lambda: manager)

    accepted = xray_subscription_service.submit_xray_subscription_profile_delete(
        "subscription-account:71", requested_by="pytest"
    )
    assert accepted["ok"] is True
    assert manager.created[0]["lock_key"] == "xray-subscription-profile-delete:71"
    assert manager.created[0]["input_data"]["token"] == "target-profile"
    assert manager.created[0]["input_data"]["account_id"] == 71

    disabled = xray_subscription_service.submit_xray_subscription_profile_delete(
        "subscription-account:73", requested_by="pytest"
    )
    assert disabled["ok"] is True
    assert manager.created[1]["lock_key"] == "xray-subscription-profile-delete:73"
    assert manager.created[1]["input_data"]["token"] == "disabled-profile"
    assert manager.created[1]["input_data"]["account_id"] == 73

    unknown = xray_subscription_service.submit_xray_subscription_profile_delete(
        "subscription-account:999", requested_by="pytest"
    )
    malformed = xray_subscription_service.submit_xray_subscription_profile_delete(
        "subscription-account:72oops", requested_by="pytest"
    )
    multiple_clients = xray_subscription_service.submit_xray_subscription_profile_delete(
        "subscription-account:75", requested_by="pytest"
    )
    assert unknown["ok"] is False
    assert unknown["result"]["error_code"] == "SUBSCRIPTION_PROFILE_NOT_FOUND"
    assert malformed["ok"] is False
    assert malformed["result"]["error_code"] == "SUBSCRIPTION_PROFILE_DELETE_REF_INVALID"
    assert multiple_clients["result"]["error_code"] == "SUBSCRIPTION_PROFILE_CLIENT_SET_UNSUPPORTED"
    assert len(manager.created) == 2

    legacy = xray_subscription_service.submit_xray_subscription_profile_delete(
        "legacy-profile", requested_by="pytest"
    )
    assert legacy["ok"] is True
    assert manager.created[2]["input_data"]["token"] == "legacy-profile"
    assert manager.created[2]["input_data"]["account_id"] == 74


def test_subscription_profile_delete_worker_rechecks_client_cardinality(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (76, 'single-profile', 1)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (76, 'single-profile', 1)")

    class _FakeJobManager:
        def create(self, job_type: str, **kwargs: object) -> dict[str, object]:
            return {"job_id": "queued-delete", "job_type": job_type, "status": "queued", **kwargs}

        def start_job_and_wait(self, job_id: str, *, timeout_seconds: int) -> dict[str, object] | None:
            return None

    monkeypatch.setattr(xray_subscription_service, "get_default_job_manager", lambda: _FakeJobManager())
    accepted = xray_subscription_service.submit_xray_subscription_profile_delete("subscription-account:76", requested_by="pytest")
    assert accepted["ok"] is True
    job_input = accepted["job"]["input_data"]
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (76, 'second-token', 1)")
    result = xray_subscription_service.run_xray_subscription_profile_delete_job({"input": job_input, "requested_by": "pytest"})
    assert result["job_status"] == "failed"
    assert result["error_code"] == "SUBSCRIPTION_PROFILE_CLIENT_SET_UNSUPPORTED"
    with db_session() as connection:
        account = connection.execute("SELECT enabled FROM subscription_accounts WHERE account_id = 76").fetchone()
        clients = connection.execute("SELECT enabled FROM subscription_clients WHERE account_id = 76 ORDER BY client_id").fetchall()
    assert account["enabled"] == 1
    assert [row["enabled"] for row in clients] == [1, 1]


def test_stale_subscription_profile_delete_job_cannot_delete_recreated_slug(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (81, 'reusable', 0)")
        connection.execute("DELETE FROM subscription_accounts WHERE account_id = 81")
        connection.execute("INSERT INTO subscription_accounts (slug, enabled) VALUES ('reusable', 1)")
        replacement = connection.execute("SELECT account_id FROM subscription_accounts WHERE slug = 'reusable'").fetchone()
    result = xray_subscription_service.run_xray_subscription_profile_delete_job(
        {"input": {"token": "reusable", "account_id": 81}, "requested_by": "pytest"}
    )
    assert result["job_status"] == "failed"
    assert result["error_code"] == "SUBSCRIPTION_PROFILE_NOT_FOUND"
    with db_session() as connection:
        surviving = connection.execute("SELECT account_id, enabled FROM subscription_accounts WHERE slug = 'reusable'").fetchone()
    assert replacement is not None
    assert surviving is not None
    assert surviving["account_id"] == replacement["account_id"]
    assert surviving["enabled"] == 1


def test_disabled_subscription_profile_hard_delete_preserves_other_account(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (91, 'disabled-target', 0)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (91, 'disabled-target', 0)")
        connection.execute("INSERT INTO subscription_profile_snapshots (token, nodes_json) VALUES ('disabled-target', '[]')")
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (92, 'other-profile', 1)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (92, 'other-profile-token', 1)")
        connection.execute("INSERT INTO subscription_profile_snapshots (token, nodes_json) VALUES ('other-profile-token', '[]')")
        from fwrouter_api.services.subscription_node_identity import register_node, retain_credentials

        identity_id = register_node(connection, "server-identity")
        retain_credentials(connection, scope="subscription:disabled-target", server_id="server-identity",
                           client_uuid="00000000-0000-4000-8000-000000000091",
                           client_email="deleted-scope@example.test")
        retain_credentials(connection, scope="vpn-auto", server_id="server-identity",
                           client_uuid="00000000-0000-4000-8000-000000000092",
                           client_email="unrelated-auto@example.test")
        retain_credentials(connection, scope="subscription:other-profile-token", server_id="server-identity",
                           client_uuid="00000000-0000-4000-8000-000000000093",
                           client_email="other-scope@example.test")
    monkeypatch.setattr(xray_subscription_service, "_sync_xray_inventory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(xray_subscription_service, "reconcile_xray_subscription_profile_nodes", lambda **_kwargs: {"ok": True, "nodes_count": 0})
    result = xray_subscription_service.delete_xray_subscription_profile(
        "disabled-target", account_id=91, requested_by="pytest"
    )
    assert result["ok"] is True
    assert result["stage"] == "completed"
    replay = xray_subscription_service.delete_xray_subscription_profile(
        "disabled-target", account_id=91, requested_by="pytest",
    )
    assert replay["ok"] is False
    assert replay["stage"] == "resolve_account"
    serialized = json.dumps(result).lower()
    assert "disabled-target" not in serialized
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id = 91").fetchone() is None
        assert connection.execute("SELECT 1 FROM subscription_clients WHERE account_id = 91").fetchone() is None
        assert connection.execute("SELECT 1 FROM subscription_profile_snapshots WHERE token = 'disabled-target'").fetchone() is None
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id = 92").fetchone() is not None
        assert connection.execute("SELECT 1 FROM subscription_profile_snapshots WHERE token = 'other-profile-token'").fetchone() is not None
        deleted_credential = connection.execute(
            "SELECT client_uuid, revoked, epoch FROM subscription_node_credentials "
            "WHERE scope='subscription:disabled-target' AND identity_id=?", (identity_id,),
        ).fetchone()
        history = connection.execute(
            "SELECT client_uuid, scope, identity_id, epoch FROM subscription_node_credential_history "
            "WHERE scope='subscription:disabled-target' AND identity_id=?", (identity_id,),
        ).fetchall()
        assert deleted_credential is not None
        assert deleted_credential["client_uuid"] == "00000000-0000-4000-8000-000000000091"
        assert deleted_credential["revoked"] == 1
        assert deleted_credential["epoch"] == 2
        assert len(history) == 1
        assert history[0]["client_uuid"] == "00000000-0000-4000-8000-000000000091"
        assert connection.execute(
            "SELECT revoked FROM subscription_node_credentials WHERE scope='vpn-auto' AND identity_id=?",
            (identity_id,),
        ).fetchone()["revoked"] == 0
        assert connection.execute(
            "SELECT revoked FROM subscription_node_credentials "
            "WHERE scope='subscription:other-profile-token' AND identity_id=?", (identity_id,),
        ).fetchone()["revoked"] == 0
        assert connection.execute(
            "SELECT epoch FROM subscription_node_credentials "
            "WHERE scope='subscription:disabled-target' AND identity_id=?", (identity_id,),
        ).fetchone()["epoch"] == 2

    # The public legacy creator may re-create the same slug/token. Its durable
    # tombstone must keep the retired server identity out of the new profile.
    from fwrouter_api.services.subscription_profiles import build_subscription_nodes, ensure_subscription_identity

    _seed_server("server-identity")
    recreated = ensure_subscription_identity("disabled-target")
    assert recreated["ok"] is True
    assert recreated["client"]["token"] == "disabled-target"
    recreated_nodes = build_subscription_nodes(recreated)
    assert "00000000-0000-4000-8000-000000000091" not in {
        str(node.get("client_uuid") or "") for node in recreated_nodes
    }
    assert "server-identity" not in {str(node.get("server_id") or "") for node in recreated_nodes}


def test_subscription_profile_delete_rolls_back_projection_cleanup_on_account_mismatch(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (96, 'rollback-profile', 1)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (96, 'rollback-profile', 1)")
        connection.execute("INSERT INTO subscription_profile_snapshots (token, nodes_json) VALUES ('rollback-profile', '[]')")
        from fwrouter_api.services.subscription_node_identity import register_node, retain_credentials

        identity_id = register_node(connection, "rollback-server")
        retain_credentials(connection, scope="subscription:rollback-profile", server_id="rollback-server",
                           client_uuid="00000000-0000-4000-8000-000000000096",
                           client_email="rollback-profile@example.test")
    monkeypatch.setattr(xray_subscription_service, "_sync_xray_inventory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: type("Adapter", (), {"list_clients": lambda _self: []})())
    monkeypatch.setattr(xray_subscription_service, "reconcile_xray_subscription_profile_nodes", lambda **_kwargs: {"ok": True, "nodes_count": 0})

    def _cleanup_then_remove_account(_token: str, *, connection):
        # Simulate a stale exact target after scoped projection cleanup began.
        connection.execute("DELETE FROM subscription_accounts WHERE account_id = 96")
        return {"subject_ids": [], "subjects_deleted": 1, "server_overrides_deleted": 0, "user_overrides_deleted": 0}

    monkeypatch.setattr(xray_subscription_service, "cleanup_xray_subscription_profile_projection", _cleanup_then_remove_account)
    result = xray_subscription_service.delete_xray_subscription_profile(
        "rollback-profile", account_id=96, requested_by="pytest"
    )
    assert result["ok"] is False
    assert result["stage"] == "delete_account"
    with db_session() as connection:
        account = connection.execute("SELECT account_id, enabled FROM subscription_accounts WHERE account_id = 96").fetchone()
        child = connection.execute("SELECT token, enabled FROM subscription_clients WHERE account_id = 96").fetchone()
        snapshot = connection.execute("SELECT token FROM subscription_profile_snapshots WHERE token = 'rollback-profile'").fetchone()
        credential = connection.execute(
            "SELECT revoked, epoch FROM subscription_node_credentials "
            "WHERE scope='subscription:rollback-profile' AND identity_id=?", (identity_id,),
        ).fetchone()
        history = connection.execute(
            "SELECT 1 FROM subscription_node_credential_history WHERE identity_id=?", (identity_id,),
        ).fetchone()
    assert account is not None and account["enabled"] == 0
    assert child is not None and child["enabled"] == 0
    assert snapshot is not None
    assert credential is not None and credential["revoked"] == 0 and credential["epoch"] == 1
    assert history is None


def test_subscription_profile_delete_is_blocked_before_disable_when_checkpoint_is_pending(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (98, 'blocked-profile', 1)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (98, 'blocked-profile', 1)")

    class _Adapter:
        def list_clients(self):
            raise AssertionError("runtime inventory must not be read for a non-exempt pending checkpoint")

    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: _Adapter())
    monkeypatch.setattr(
        xray_subscription_service, "subscription_inventory_checkpoint_write_gate",
        lambda: {"ok": False, "status": "pending", "stage": "generation_recovery",
                 "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED", "last_good_retained": True},
    )

    result = xray_subscription_service.delete_xray_subscription_profile(
        "blocked-profile", account_id=98, requested_by="pytest",
    )

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert result["stage"] == "generation_recovery"
    with db_session() as connection:
        account = connection.execute("SELECT enabled FROM subscription_accounts WHERE account_id=98").fetchone()
        client = connection.execute("SELECT enabled FROM subscription_clients WHERE account_id=98").fetchone()
    assert account is not None and account["enabled"] == 1
    assert client is not None and client["enabled"] == 1


def test_subscription_profile_delete_reconcile_failure_does_not_revoke_identity_credentials(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (97, 'failed-profile', 1)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (97, 'failed-profile', 1)")
        from fwrouter_api.services.subscription_node_identity import register_node, retain_credentials

        identity_id = register_node(connection, "failed-server")
        retain_credentials(connection, scope="subscription:failed-profile", server_id="failed-server",
                           client_uuid="00000000-0000-4000-8000-000000000097",
                           client_email="failed-profile@example.test")
    monkeypatch.setattr(xray_subscription_service, "_sync_xray_inventory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: type("Adapter", (), {"list_clients": lambda _self: []})())
    monkeypatch.setattr(
        xray_subscription_service, "reconcile_xray_subscription_profile_nodes",
        lambda **_kwargs: {"ok": False, "error_code": "TEST_NATIVE_APPLY_FAILED"},
    )

    result = xray_subscription_service.delete_xray_subscription_profile(
        "failed-profile", account_id=97, requested_by="pytest",
    )
    assert result["ok"] is False
    assert result["stage"] == "reconcile_subscription_profile_delete"
    with db_session() as connection:
        account = connection.execute("SELECT enabled FROM subscription_accounts WHERE account_id=97").fetchone()
        credential = connection.execute(
            "SELECT revoked, epoch FROM subscription_node_credentials "
            "WHERE scope='subscription:failed-profile' AND identity_id=?", (identity_id,),
        ).fetchone()
        history = connection.execute(
            "SELECT 1 FROM subscription_node_credential_history WHERE identity_id=?", (identity_id,),
        ).fetchone()
    assert account is not None and account["enabled"] == 0
    assert credential is not None and credential["revoked"] == 0 and credential["epoch"] == 1
    assert history is None


def _seed_proof_only_empty_profile_delete(monkeypatch, tmp_path: Path, *, runtime_clients=None,
                                          loaded_identities=None, runtime_ids=None, stored_state=None):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_accounts (account_id, slug, enabled) VALUES (160, 'empty-profile', 0)")
        connection.execute("INSERT INTO subscription_clients (account_id, token, enabled) VALUES (160, 'empty-profile', 0)")
        if stored_state == "snapshot":
            connection.execute(
                "INSERT INTO subscription_profile_snapshots (token, nodes_json) VALUES ('empty-profile', '[]')",
            )
        elif stored_state == "credential":
            from fwrouter_api.services.subscription_node_identity import register_node, retain_credentials
            register_node(connection, "empty-profile-server")
            retain_credentials(connection, scope="subscription:empty-profile", server_id="empty-profile-server",
                               client_uuid="00000000-0000-4000-8000-000000000160",
                               client_email="empty-profile@example.test")
        elif stored_state == "projection":
            connection.execute(
                "INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, "
                "stable_key, desired_mode, is_active, is_deleted, metadata_json) "
                "VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'direct', 0, 0, ?)",
                ("xray:empty-profile-projection", "empty-profile",
                 json.dumps({"detail": {"email": "sub-" + hashlib.sha1(b"empty-profile").hexdigest()[:10]
                                         + "-server@fwrouter.local"}})),
            )

    checkpoint = tmp_path / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir(mode=0o700)
    checkpoint.parent.chmod(0o700)
    xray_subscription_service._atomic_write_private_checkpoint(checkpoint, json.dumps({
        "schema": 1, "operation_mode": "proof_only_generation_admission",
        "operation_id": "a" * 32, "phase": "proof_complete", "require_native_proof": True,
        "candidate_digest": "b" * 64, "candidate_revision": 1,
        "source_fingerprint": "c" * 64, "selection_revision": 0,
        "selection_decision_id": None, "created_at": 1.0,
    }))

    class _ReadbackAdapter:
        _runtime_index = 0

        def list_clients(self):
            return list(runtime_clients or [])

        def list_loaded_client_identities(self):
            if loaded_identities is None:
                raise RuntimeError("synthetic readback unavailable")
            return list(loaded_identities)

        def get_runtime_incarnation(self):
            values = list(runtime_ids or ["runtime-1"])
            value = values[min(self._runtime_index, len(values) - 1)]
            self._runtime_index += 1
            return value

    adapter = _ReadbackAdapter()
    monkeypatch.setattr(xray_subscription_service, "_xray_adapter", lambda: adapter)
    monkeypatch.setattr(xray_subscription_service, "_xray_generation_checkpoint_path", lambda _adapter: checkpoint)
    monkeypatch.setattr(xray_subscription_service, "_sync_xray_inventory", lambda *_args, **_kwargs: None)
    reconcile_calls = []

    def blocked_reconcile(**_kwargs):
        reconcile_calls.append(True)
        return {"ok": False, "error_code": "XRAY_PROOF_ONLY_ADMISSION_REQUIRES_OPERATOR"}

    monkeypatch.setattr(xray_subscription_service, "reconcile_xray_subscription_profile_nodes", blocked_reconcile)
    return reconcile_calls


def test_proof_only_delete_cleans_never_materialized_profile_after_runtime_readback(monkeypatch, tmp_path):
    reconcile_calls = _seed_proof_only_empty_profile_delete(
        monkeypatch, tmp_path, runtime_clients=[], loaded_identities=[],
    )

    result = xray_subscription_service.delete_xray_subscription_profile(
        "empty-profile", account_id=160, requested_by="pytest",
    )

    assert result["ok"] is True
    assert result["stage"] == "completed"
    assert result["reconcile"] == {"nodes_count": 0, "created_count": 0, "deleted_count": 0}
    assert reconcile_calls == []
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id=160").fetchone() is None
        assert connection.execute("SELECT 1 FROM subscription_profile_snapshots WHERE token='empty-profile'").fetchone() is None
        assert connection.execute("SELECT 1 FROM subjects WHERE subject_id='xray:empty-profile-projection'").fetchone() is None


@pytest.mark.parametrize("stored_state", ["credential", "snapshot"])
def test_proof_only_delete_keeps_profile_when_durable_state_exists(monkeypatch, tmp_path, stored_state):
    reconcile_calls = _seed_proof_only_empty_profile_delete(
        monkeypatch, tmp_path, runtime_clients=[], loaded_identities=[], stored_state=stored_state,
    )

    result = xray_subscription_service.delete_xray_subscription_profile(
        "empty-profile", account_id=160, requested_by="pytest",
    )

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_PROOF_ONLY_ADMISSION_REQUIRES_OPERATOR"
    assert reconcile_calls == []
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id=160").fetchone() is not None


@pytest.mark.parametrize("runtime_clients,loaded_identities,runtime_ids", [
    ([type("Client", (), {"email": "sub-" + hashlib.sha1(b"empty-profile").hexdigest()[:10] + "-server@fwrouter.local"})()], [] , ["runtime-1", "runtime-1"]),
    ([], [("uuid", "sub-" + hashlib.sha1(b"empty-profile").hexdigest()[:10] + "-server@fwrouter.local")], ["runtime-1", "runtime-1"]),
    ([], [], ["runtime-before", "runtime-after"]),
])
def test_proof_only_delete_requires_matching_config_and_fresh_runtime_absence(
    monkeypatch, tmp_path, runtime_clients, loaded_identities, runtime_ids,
):
    reconcile_calls = _seed_proof_only_empty_profile_delete(
        monkeypatch, tmp_path, runtime_clients=runtime_clients,
        loaded_identities=loaded_identities, runtime_ids=runtime_ids,
    )

    result = xray_subscription_service.delete_xray_subscription_profile(
        "empty-profile", account_id=160, requested_by="pytest",
    )

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_PROOF_ONLY_ADMISSION_REQUIRES_OPERATOR"
    assert reconcile_calls == []
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id=160").fetchone() is not None


def test_proof_only_delete_rejects_deterministic_runtime_uuid_with_unrelated_email(monkeypatch, tmp_path):
    loaded_identities = []
    reconcile_calls = _seed_proof_only_empty_profile_delete(
        monkeypatch, tmp_path, runtime_clients=[], loaded_identities=loaded_identities,
    )
    _seed_server("server-1")
    from fwrouter_api.services.subscription_profiles import _subscription_uuid
    loaded_identities.append((_subscription_uuid("empty-profile", "server-1"), "unrelated@example.test"))

    result = xray_subscription_service.delete_xray_subscription_profile(
        "empty-profile", account_id=160, requested_by="pytest",
    )

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_PROOF_ONLY_ADMISSION_REQUIRES_OPERATOR"
    assert reconcile_calls == []
    with db_session() as connection:
        assert connection.execute("SELECT 1 FROM subscription_accounts WHERE account_id=160").fetchone() is not None


def test_subscription_profile_delete_preserves_database_rows_when_materialize_fails(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        created = client.post(
            "/api/v2/xray/clients",
            json={"alias": "Misha", "email": "misha", "requested_by": "pytest"},
        )
        assert created.status_code == 200
        creation_job = _wait_for_job_result(client, created.json()["data"]["job"]["job_id"])
        assert creation_job["status"] == "success", creation_job
        with db_session() as connection:
            before_delete_subjects = connection.execute(
                """
                SELECT subject_id
                FROM subjects
                WHERE implementation_kind = 'xray'
                  AND subject_type = 'explicit_external_client'
                  AND subject_role = 'vless_client'
                  AND (
                      lower(coalesce(alias, '')) LIKE '%misha%'
                      OR lower(coalesce(display_name, '')) LIKE '%misha%'
                      OR lower(coalesce(metadata_json, '')) LIKE '%misha%'
                  )
                """
            ).fetchall()
            before_delete_overrides = connection.execute(
                """
                SELECT o.subject_id
                FROM subject_server_overrides AS o
                JOIN subjects AS s ON s.subject_id = o.subject_id
                WHERE s.implementation_kind = 'xray'
                  AND s.subject_type = 'explicit_external_client'
                  AND s.subject_role = 'vless_client'
                  AND (
                      lower(coalesce(s.alias, '')) LIKE '%misha%'
                      OR lower(coalesce(s.display_name, '')) LIKE '%misha%'
                      OR lower(coalesce(s.metadata_json, '')) LIKE '%misha%'
                  )
                """
            ).fetchall()

        monkeypatch.setattr(
            xray_subscription_service,
            "_materialize_xray_runtime_bindings",
            lambda **_kwargs: {
                "ok": False,
                "status": "failed",
                "stage": "materialize",
                "error_code": "XRAY_TEST_MATERIALIZE_FAILED",
            },
        )
        deleted_payload = _delete_subscription_profile_and_wait(client, "misha")
        deleted_again_payload = _delete_subscription_profile_and_wait(client, "misha")

    assert len(before_delete_subjects) >= 2
    assert len(before_delete_overrides) >= 1
    assert deleted_payload["ok"] is False
    assert deleted_payload["stage"] == "reconcile_subscription_profile_delete"
    assert deleted_payload["cleanup"]["subjects_deleted"] == 0
    assert deleted_payload["cleanup"]["server_overrides_deleted"] == 0
    assert deleted_again_payload["ok"] is False
    assert deleted_again_payload["status"] == "blocked"
    assert deleted_again_payload["stage"] == "generation_recovery"
    assert deleted_again_payload["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"

    with db_session() as connection:
        remaining_subjects = connection.execute(
            """
            SELECT subject_id
            FROM subjects
            WHERE implementation_kind = 'xray'
              AND subject_type = 'explicit_external_client'
              AND subject_role = 'vless_client'
              AND (
                  lower(coalesce(alias, '')) LIKE '%misha%'
                  OR lower(coalesce(display_name, '')) LIKE '%misha%'
                  OR lower(coalesce(metadata_json, '')) LIKE '%misha%'
              )
            """
        ).fetchall()
        remaining_overrides = connection.execute(
            """
            SELECT o.subject_id
            FROM subject_server_overrides AS o
            LEFT JOIN subjects AS s ON s.subject_id = o.subject_id
            WHERE lower(coalesce(o.subject_id, '')) LIKE '%misha%'
               OR lower(coalesce(s.alias, '')) LIKE '%misha%'
               OR lower(coalesce(s.display_name, '')) LIKE '%misha%'
               OR lower(coalesce(s.metadata_json, '')) LIKE '%misha%'
            """
        ).fetchall()
        failure_event = connection.execute(
            """
            SELECT event_type, details_json
            FROM operational_logs
            WHERE event_type = 'external_client.delete_failed'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()

    assert len(remaining_subjects) == len(before_delete_subjects)
    assert len(remaining_overrides) == len(before_delete_overrides)
    assert failure_event is not None
    details = json.loads(failure_event["details_json"])
    assert details["subjects_deleted"] == 0
    assert "misha" not in json.dumps(details)


def test_linked_client_delete_retry_requires_disabled_owner_and_absent_identifiers(monkeypatch, tmp_path):
    from fwrouter_api.services.subscription_profiles import ensure_subscription_identity, disable_subscription_identity
    from fwrouter_api.services.xray_profile_owner import (
        ProfileOwnerConflict, bind_created_profile_client, owned_profile_client,
    )

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    token = "retry-client"
    profile = ensure_subscription_identity(token)
    native = {"client_id": "id-one", "client_uuid": "uuid-one", "email": token}
    bind_created_profile_client(token, profile, native)
    with pytest.raises(ProfileOwnerConflict):
        owned_profile_client(token, [], deleting=True)
    disable_subscription_identity(token)
    assert owned_profile_client(token, [], deleting=True) is None
    with pytest.raises(ProfileOwnerConflict):
        owned_profile_client(token, [])
    for change in ({"email": "renamed"}, {"client_uuid": "uuid-other"}, {"client_id": "id-other"}):
        other = XrayClient(**{**native, **change}, alias=None, enabled=True, raw={})
        with pytest.raises(ProfileOwnerConflict):
            owned_profile_client(token, [other], deleting=True)


def test_subscription_profile_delete_refuses_unowned_native_client_before_disable(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    _seed_server("server-1")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
        connection.execute(
            """
            INSERT INTO subscription_accounts (slug, display_name, enabled)
            VALUES ('misha', 'Misha', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (account_id, token, enabled, display_name)
            SELECT account_id, 'misha', 1, 'Misha'
            FROM subscription_accounts
            WHERE slug = 'misha'
            """
        )

    class _FailingDeleteAdapter:
        def list_clients(self):
            return [
                XrayClient(
                    client_id="uuid-misha",
                    client_uuid="uuid-misha",
                    email="misha",
                    alias="Misha",
                    enabled=True,
                    raw={},
                )
            ]

        def delete_client(self, client_id: str) -> XrayApplyResult:
            pytest.fail("An email match cannot authorize native deletion")

    adapter = _FailingDeleteAdapter()
    monkeypatch.setattr(xray_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(inventory_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(runtime_service, "DEFAULT_XRAY_ADAPTER", adapter)
    monkeypatch.setattr(xray_runtime_state_service, "DEFAULT_XRAY_ADAPTER", adapter)
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        deleted = client.request(
            "DELETE",
            "/api/v2/xray/subscription-profiles/misha",
            json={"requested_by": "pytest"},
        )

    assert deleted.status_code == 200
    payload = deleted.json()["data"]["subscription_profile"]
    assert payload["ok"] is False
    assert payload["stage"] == "verify_profile_owner"
    assert payload["error_code"] == "SUBSCRIPTION_PROFILE_CLIENT_OWNER_UNPROVEN"

    with db_session() as connection:
        assert connection.execute("SELECT enabled FROM subscription_accounts WHERE slug='misha'").fetchone()[0] == 1
        assert connection.execute("SELECT enabled FROM subscription_clients WHERE token='misha'").fetchone()[0] == 1
        event = connection.execute(
            """
            SELECT level, event_type, details_json
            FROM operational_logs
            WHERE event_type = 'external_client.delete_failed'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()

    assert event is not None
    assert event["level"] == "warning"
    details = json.loads(event["details_json"])
    assert details["subscription_ref"].startswith("sub-profile:")
    assert "uuid-misha" not in json.dumps(details)
    assert "misha" not in json.dumps(details)
    assert details["error_code"] == "SUBSCRIPTION_PROFILE_CLIENT_OWNER_UNPROVEN"


def test_public_subscription_route_detects_happ(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/s/stepan",
            headers={"User-Agent": "Happ/3.19.1/Android/test"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.headers["profile-update-interval"] == "1"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["profile-title"] == "Stepan"
    assert response.headers["subscription-userinfo"] == "upload=0; download=0; total=0; expire=0"
    assert not response.text.startswith("vless://")
    assert "#profile" not in response.text
    decoded = base64.b64decode(response.text).decode("utf-8")
    assert decoded.count("vless://") == 2
    assert "alpn=" not in decoded
    assert "fp=" not in decoded
    assert "packetEncoding=" not in decoded


def test_public_subscription_request_id_header_policy(monkeypatch, tmp_path: Path) -> None:
    """Suppress only the server request ID on public subscription paths."""
    from fastapi.responses import RedirectResponse, Response

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    app = create_app(enable_startup_tasks=False)

    async def probe(request: Request):
        result = request.query_params.get("result")
        if result == "missing":
            response = Response("missing", status_code=404)
        elif result == "redirect":
            response = RedirectResponse("/s/probe", status_code=307)
        else:
            response = Response("ok")
        # The middleware policy applies to handler-supplied values too, while
        # leaving unrelated FWRouter headers intact.
        response.headers["X-FWRouter-Request-ID"] = "handler-owned-id"
        response.headers["X-FWRouter-Debug"] = "preserved"
        return response

    paths = ("/s", "/s/probe", "/sibling", "/api/v2/header-probe")
    for route_path in paths:
        app.add_api_route(route_path, probe, methods=["GET"])
    # Give the focused probe routes precedence over the real /s/{token} route;
    # this exercises the production app middleware without touching its routes.
    routes = app.router.routes
    probe_routes = [route for route in routes if getattr(route, "endpoint", None) is probe]
    routes[:] = [route for route in routes if route not in probe_routes]
    insert_at = next(
        (index for index, route in enumerate(routes) if getattr(route, "path", None) == "/s/{token}"),
        len(routes),
    )
    routes[insert_at:insert_at] = probe_routes

    cases = (
        ("/s", "GET", 200, True),
        ("/s/probe", "GET", 200, True),
        ("/s/probe?result=missing", "GET", 404, True),
        ("/s/probe?result=redirect", "GET", 307, True),
        ("/s/probe", "HEAD", 405, True),
        ("/s/unknown-alias", "GET", 404, True),
        ("/sibling", "GET", 200, False),
        ("/api/v2/header-probe", "GET", 200, False),
        ("/api/v2/header-probe?result=missing", "GET", 404, False),
        ("/api/v2/header-probe", "HEAD", 405, False),
    )
    with TestClient(app) as client:
        for path, method, expected_status, is_public_subscription in cases:
            response = client.request(method, path, follow_redirects=False)
            assert response.status_code == expected_status, (path, method, response.text)
            if expected_status == 200:
                assert response.text == "ok", path
            if is_public_subscription:
                assert "X-FWRouter-Request-ID" not in response.headers, path
            else:
                assert response.headers["X-FWRouter-Request-ID"] != "handler-owned-id", path
            if method == "GET":
                if expected_status in {200, 307} or path.endswith("result=missing"):
                    assert response.headers["X-FWRouter-Debug"] == "preserved", path
            if path.endswith("result=missing"):
                assert response.text == "missing"
            if path.endswith("result=redirect"):
                assert response.headers["location"] == "/s/probe"
            if method == "HEAD":
                assert response.content == b""
            if path == "/s/unknown-alias":
                assert response.text == "Subscription unavailable."


def test_public_subscription_middleware_preserves_context_and_propagates_errors(monkeypatch) -> None:
    from fastapi.responses import Response

    from fwrouter_api import main as main_module
    from fwrouter_api.services import api_client_attribution
    from fwrouter_api.services.api_client_attribution import current_api_request_id
    from fwrouter_api.services.event_contract import current_event_context

    app = create_app(enable_startup_tasks=False)
    observed: dict[str, object] = {}
    event_tokens: list[object] = []
    api_tokens: list[object] = []
    reset_observations: dict[str, list[tuple[object, object]]] = {"event": [], "api": []}

    original_set_event_context = main_module.set_event_context
    original_reset_event_context = main_module.reset_event_context
    original_set_api_request_id = api_client_attribution.set_api_request_id
    original_reset_api_request_id = api_client_attribution.reset_api_request_id

    def tracked_set_event_context(**values):
        token = original_set_event_context(**values)
        event_tokens.append(token)
        return token

    def tracked_reset_event_context(token):
        assert event_tokens.pop() is token
        before = current_event_context()
        original_reset_event_context(token)
        reset_observations["event"].append((before, current_event_context()))

    def tracked_set_api_request_id(value):
        token = original_set_api_request_id(value)
        api_tokens.append(token)
        return token

    def tracked_reset_api_request_id(token):
        assert api_tokens.pop() is token
        before = current_api_request_id()
        original_reset_api_request_id(token)
        reset_observations["api"].append((before, current_api_request_id()))

    monkeypatch.setattr(main_module, "set_event_context", tracked_set_event_context)
    monkeypatch.setattr(main_module, "reset_event_context", tracked_reset_event_context)
    monkeypatch.setattr(api_client_attribution, "set_api_request_id", tracked_set_api_request_id)
    monkeypatch.setattr(api_client_attribution, "reset_api_request_id", tracked_reset_api_request_id)

    async def context_probe(request: Request):
        observed["event_context"] = current_event_context()
        observed["api_request_id"] = current_api_request_id()
        return Response("ok")

    async def error_probe():
        observed["error_event_context"] = current_event_context()
        observed["error_api_request_id"] = current_api_request_id()
        raise RuntimeError("probe exception must propagate")

    app.add_api_route("/s/__context_probe", context_probe, methods=["GET"])
    app.add_api_route("/s/__error_probe", error_probe, methods=["GET"])
    routes = app.router.routes
    probe_routes = [
        route for route in routes
        if getattr(route, "endpoint", None) in {context_probe, error_probe}
    ]
    routes[:] = [route for route in routes if route not in probe_routes]
    insert_at = next(
        (index for index, route in enumerate(routes) if getattr(route, "path", None) == "/s/{token}"),
        len(routes),
    )
    routes[insert_at:insert_at] = probe_routes

    with TestClient(app) as client:
        response = client.get("/s/__context_probe", headers={"X-Request-ID": "caller-probe-42"})
        assert response.status_code == 200
        assert response.headers["X-Request-ID"] == "caller-probe-42"
        assert "X-FWRouter-Request-ID" not in response.headers
        with pytest.raises(RuntimeError, match="probe exception must propagate"):
            client.get("/s/__error_probe")

    with TestClient(app, raise_server_exceptions=False) as client:
        error_response = client.get("/s/__error_probe")
    assert error_response.status_code == 500
    assert error_response.text == "Internal Server Error"
    assert "X-FWRouter-Request-ID" not in error_response.headers

    assert observed["event_context"]["request_id"] == "caller-probe-42"
    assert observed["event_context"]["correlation_id"] == "caller-probe-42"
    assert isinstance(observed["api_request_id"], str) and observed["api_request_id"]
    assert observed["error_event_context"]["request_id"]
    assert isinstance(observed["error_api_request_id"], str) and observed["error_api_request_id"]
    assert current_event_context() == {}
    assert current_api_request_id() is None
    assert event_tokens == []
    assert api_tokens == []
    assert len(reset_observations["event"]) == 3
    assert len(reset_observations["api"]) == 3
    for before, after in reset_observations["event"]:
        assert before["request_id"] and before["correlation_id"]
        assert after == {}
    for before, after in reset_observations["api"]:
        assert isinstance(before, str) and before
        assert after is None


def test_public_subscription_route_explicit_happ_format_wins(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/s/stepan?format=happ",
            headers={"X-Forwarded-Host": "xray.example.test", "X-Forwarded-Proto": "https"},
        )

    assert response.status_code == 200
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.headers["profile-update-interval"] == "1"
    assert response.headers["profile-title"] == "Stepan"
    assert not response.text.startswith("vless://")
    assert "#profile" not in response.text
    decoded = base64.b64decode(response.text).decode("utf-8")
    assert decoded.startswith("vless://")
    assert decoded.endswith("\n")
    assert "encryption=none" in decoded
    assert "type=ws" in decoded
    assert "security=tls" in decoded
    assert "sni=xray.example.test" in decoded
    assert "host=xray.example.test" in decoded
    assert "path=%2Fvless" in decoded
    assert "alpn=" not in decoded
    assert "fp=" not in decoded
    assert "packetEncoding=" not in decoded


def test_public_subscription_route_happ_uses_configured_host_for_internal_gateway(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/s/stepan?format=happ",
            headers={
                "Host": "127.0.0.1:5000",
                "X-Forwarded-Proto": "https",
                "User-Agent": "Happ/4.3.0/Android/test",
            },
        )

    assert response.status_code == 200
    decoded = base64.b64decode(response.text).decode("utf-8")
    assert "@xray.example.test:443" in decoded
    assert "sni=xray.example.test" in decoded
    assert "host=xray.example.test" in decoded
    assert "@127.0.0.1:443" not in decoded
    assert "sni=127.0.0.1" not in decoded
    assert "host=127.0.0.1" not in decoded


def test_public_subscription_route_does_not_reconcile_on_get(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    with db_session() as connection:
        connection.execute(
            """
            UPDATE subscription_clients
            SET last_seen_at = '2026-01-01 00:00:00',
                last_user_agent = 'before-test',
                updated_at = '2026-01-01 00:00:00'
            WHERE token = 'stepan'
            """
        )

    original_service_call = xray_routes.xray_service_call
    called: list[str] = []

    def guarded_service_call(func, *args, **kwargs):
        name = getattr(func, "__name__", str(func))
        called.append(name)
        assert name != "reconcile_xray_subscription_profile_nodes"
        assert name != "materialize_xray_runtime_bindings"
        return original_service_call(func, *args, **kwargs)

    monkeypatch.setattr(xray_routes, "xray_service_call", guarded_service_call)
    app = create_app(enable_startup_tasks=False)
    before = _database_snapshot()

    with TestClient(app) as client:
        response = client.get(
            "/s/stepan",
            headers={"User-Agent": "Happ/4.3.0/Android/test"},
        )

    assert response.status_code == 200
    assert "vless://" in base64.b64decode(response.text).decode("utf-8")
    assert called == ["export_subscription_profile_text"]
    assert _database_snapshot() == before


def test_public_subscription_route_requires_exact_enabled_client_token(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    _patch_xray_adapters(monkeypatch, _build_adapter(tmp_path, runner=_FakeRunner()))
    _seed_server("server-1")
    _seed_subscription_identity(slug="team", token="client-key")
    _seed_subscription_identity(slug="inactive", token="disabled-key")
    with db_session() as connection:
        connection.execute("UPDATE subscription_clients SET enabled=0 WHERE token='disabled-key'")
    app = create_app(enable_startup_tasks=False)
    before = _database_snapshot()
    with TestClient(app) as client:
        granted = client.get("/s/client-key")
        assert granted.status_code == 200 and granted.headers["profile-title"] == "Team"
        for value in ("unknown-alias", "team", "TEAM", "client-key%20", "disabled-key"):
            response = client.get(f"/s/{value}")
            assert response.status_code == 404
            assert response.text == "Subscription unavailable."
    assert _database_snapshot() == before


def test_xray_client_subscription_text_route_is_removed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-stepan", "email": "stepan@example.test"}])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    _patch_xray_adapters(monkeypatch, adapter)
    before = _database_snapshot()
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/api/v2/xray/clients/uuid-stepan/subscription.txt")

    assert response.status_code == 404
    assert runner.calls == []
    assert _database_snapshot() == before


def test_xray_client_subscription_json_get_is_read_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-stepan", "email": "stepan@example.test"}])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    _patch_xray_adapters(monkeypatch, adapter)
    before = _database_snapshot()
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/api/v2/xray/clients/uuid-stepan/subscription")

    assert response.status_code == 200
    payload = response.json()["data"]["subscription"]
    assert payload["subscription_uri"].startswith("vless://uuid-stepan@")
    assert runner.calls == []
    assert _database_snapshot() == before


def test_vpn_auto_subscription_text_get_does_not_create_or_materialize(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    before = _database_snapshot()
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/api/v2/xray/clients/vpn-auto/subscription.txt")

    assert response.status_code == 404
    assert runner.calls == []
    assert _database_snapshot() == before


def test_legacy_subscription_get_is_read_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    before = _database_snapshot()
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/api/v2/subscription")

    assert response.status_code == 200
    assert response.json()["data"]["subscription"]["status"] == "not_configured"
    after = _database_snapshot()
    assert after == before, database_table_diff(before, after)


def test_public_subscription_route_happ_base64_multinode(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_server("server-2")
    _seed_server("server-3")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/s/stepan?format=happ",
            headers={
                "User-Agent": "Happ/3.19.1/Android/test",
                "X-Forwarded-Host": "xray.example.test",
                "X-Forwarded-Proto": "https",
            },
        )

    assert response.status_code == 200
    assert response.headers["profile-update-interval"] == "1"
    assert response.headers["profile-title"] == "Stepan"
    decoded = base64.b64decode(response.text).decode("utf-8")
    lines = [line for line in decoded.splitlines() if line.strip()]
    assert len(lines) == 4
    assert all(line.startswith("vless://") for line in lines)
    assert all("path=%2Fvless" in line for line in lines)
    assert all("alpn=" not in line for line in lines)
    assert all("fp=" not in line for line in lines)
    assert all("packetEncoding=" not in line for line in lines)


def test_public_subscription_route_detects_clash(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="device-1", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/s/device-1",
            headers={
                "User-Agent": "FlClash/1.0",
                "X-Forwarded-Host": "xray.example.test",
                "X-Forwarded-Proto": "https",
            },
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/yaml")
    assert "client-fingerprint: chrome" in response.text
    assert "alpn:" in response.text
    assert 'server: "xray.example.test"' in response.text
    assert 'servername: "xray.example.test"' in response.text
    assert 'Host: "xray.example.test"' in response.text
    assert 'path: "/vless"' in response.text


def test_public_subscription_route_explicit_clash_format_wins(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/s/stepan?format=flclashx")

    assert response.status_code == 200
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.headers["content-type"].startswith("application/yaml")
    assert "proxies:" in response.text


def test_public_subscription_route_explicit_raw_vless_format_wins(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="happ")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/s/stepan?format=raw-vless")

    assert response.status_code == 200
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.text.startswith("vless://")
    assert "#profile-title:" not in response.text


def test_public_subscription_route_rejects_removed_happ_json_format(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_server("server-2")
    _seed_server("server-3")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/s/stepan?format=happ-json")

    assert response.status_code == 200
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.text.startswith("vless://")
    assert "legacy.example.test" not in response.text


def test_public_subscription_route_rejects_removed_happ_full_json_format(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get("/s/stepan?format=happ-full-json")

    assert response.status_code == 200
    assert not any(name.lower().startswith("x-fwrouter-") for name in response.headers)
    assert response.text.startswith("vless://")
    assert "legacy.example.test" not in response.text


def test_legacy_subscription_txt_route_named_profile_returns_404(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_subscription_identity(slug="stepan", token="stepan", app_type="auto")
    app = create_app(enable_startup_tasks=False)

    with TestClient(app) as client:
        response = client.get(
            "/api/v2/xray/clients/stepan/subscription.txt",
            headers={"User-Agent": "Happ/3.19.1/Android/test"},
        )

    assert response.status_code == 404


def test_reconcile_xray_subscription_profiles_include_socks_handoff_nodes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    _seed_subscription_identity(slug="stepan", token="device-1", app_type="happ")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )

    result = xray_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest",
    )
    materialized = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )

    assert result["ok"] is True
    assert materialized["ok"] is True
    config_payload = json.loads(config_path.read_text(encoding="utf-8"))
    emails = {
        client.get("email")
        for client in config_payload["inbounds"][0]["settings"]["clients"]
    }
    assert any(str(email).startswith("sub-") for email in emails)
    managed_outbounds = [
        outbound
        for outbound in config_payload["outbounds"]
        if str(outbound.get("tag") or "").startswith("fwrouter-egress-")
    ]
    assert managed_outbounds
    assert all(outbound["protocol"] == "socks" for outbound in managed_outbounds)


def test_xray_handoff_uses_mihomo_runtime_proxy_name(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    _seed_server(
        "server-runtime",
        server_name="Display Name",
        raw={
            "name": "Display Name",
            "_fwrouter_runtime_name": "Display Name [abc12345]",
        },
    )
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    _seed_subscription_identity(slug="stepan", token="device-1", app_type="happ")
    desired = list_desired_subscription_xray_clients("stepan")
    server_node = next(node for node in desired if node["server_id"] == "server-runtime")
    subject_id = f"xray:{server_node['client_uuid']}"
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'enabled', runtime_state = 'running' WHERE module_name = 'xray'"
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                subject_role,
                implementation_kind,
                stable_key,
                display_name,
                alias,
                desired_mode,
                runtime_state,
                is_active,
                is_deleted,
                metadata_json
            )
            VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, ?, ?, 'enabled', 'active', 1, 0, json(?))
            """,
            (
                subject_id,
                subject_id,
                server_node["client_email"],
                "stepan",
                json.dumps(
                    {
                        "provider": "xray",
                        "detail": {
                            "client_id": server_node["client_uuid"],
                            "client_uuid": server_node["client_uuid"],
                            "email": server_node["client_email"],
                            "enabled": True,
                        },
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            ),
        )
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, 'server-runtime', datetime('now', '+24 hours'), 'pending')
            """,
            (subject_id,),
        )

    result = xray_service.reconcile_xray_subscription_profile_nodes(
        requested_by="pytest",
    )
    materialized = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )

    assert result["ok"] is True
    assert materialized["ok"] is True
    bindings = materialized["bindings_state"]["bindings"]
    restored = next(binding for binding in bindings if binding["client_email"] == server_node["client_email"])
    assert restored["server_name"] == "Display Name"
    assert restored["server_runtime_name"] == "Display Name [abc12345]"
    assert restored["handoff_proxy_name"] == "Display Name [abc12345]"


def test_materialize_xray_bindings_reconciles_stale_inactive_override_status(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-reconcile", "email": "reconcile@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state,
                error_code,
                error_message
            )
            VALUES (
                'xray:uuid-reconcile',
                'server-1',
                datetime('now', '+24 hours'),
                'pending',
                'SCOPED_RUNTIME_PENDING_INACTIVE_SUBJECT',
                'Pending (subject inactive)'
            )
            """
        )
        connection.execute(
            """
            UPDATE subjects
            SET is_active = 0, runtime_state = 'inactive'
            WHERE subject_id = 'xray:uuid-reconcile'
            """
        )

    inactive_subject = get_subject_with_effective_state("xray:uuid-reconcile")
    assert inactive_subject is not None
    assert inactive_subject["effective_state"]["scoped_runtime"]["status"] == "pending_inactive_subject"

    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET is_active = 1, runtime_state = 'active'
            WHERE subject_id = 'xray:uuid-reconcile'
            """
        )

    first = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )
    assert first["ok"] is True
    assert first["override_status_sync"]["updated_count"] == 1

    with db_session() as connection:
        row = connection.execute(
            """
            SELECT apply_state, error_code, error_message
            FROM subject_server_overrides
            WHERE subject_id = 'xray:uuid-reconcile'
            """
        ).fetchone()
    assert row is not None
    assert row["apply_state"] == "clean"
    assert row["error_code"] is None
    assert row["error_message"] is None

    active_subject = get_subject_with_effective_state("xray:uuid-reconcile")
    assert active_subject is not None
    scoped_runtime = active_subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["status"] == "applied"
    assert scoped_runtime["applied"] is True

    second = xray_service.materialize_xray_runtime_bindings(
        requested_by="pytest",
        prepare_mihomo_handoff=False,
    )
    assert second["ok"] is True
    assert second["override_status_sync"]["updated_count"] == 0


def test_runtime_summary_integration(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-runtime", "email": "runtime@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)

    summary = runtime_service.get_runtime_summary()

    assert summary["xray"]["adapter"] == "xray"
    assert summary["xray"]["runtime_state"] == "running"
    assert summary["xray"]["forced_vpn_ready"] is False
    assert summary["xray"]["traffic_available"] is False


def test_xray_effective_state_for_enabled_subject(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-enabled", "email": "enabled@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )

    subject = get_subject_with_effective_state("xray:uuid-enabled")

    assert subject is not None
    assert subject["effective_state"]["effective_mode"] == "forced_vpn"


def test_xray_server_override_exposes_pending_scoped_runtime(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _patch_runtime(monkeypatch)
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-binding", "email": "binding@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, ?, datetime('now', '+24 hours'), 'pending')
            """,
            ("xray:uuid-binding", "server-1"),
        )

    subject = get_subject_with_effective_state("xray:uuid-binding")

    assert subject is not None
    scoped_runtime = subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["tracked"] is True
    assert scoped_runtime["eligible"] is True
    assert scoped_runtime["applied"] is False
    assert scoped_runtime["status"] == "pending_unresolved_subject_match"
    assert scoped_runtime["selected_server_id"] == "server-1"
    assert scoped_runtime["selected_server_source"] == "subject_override"
    assert scoped_runtime["match_key"] == "xray-client-uuid:uuid-binding"
    assert scoped_runtime["resolution_reason"] == "subject_explicit_client_runtime_binding_missing"
    summary = runtime_service.get_runtime_summary()
    assert summary["dataplane"]["scoped_egress"]["state"] == "degraded"
    assert summary["dataplane"]["scoped_egress"]["unresolved_count"] >= 1


def test_xray_server_override_endpoint_persists_pending_runtime_gap(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-route", "email": "route@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")

    app = create_app(enable_startup_tasks=False)
    with TestClient(app) as client:
        response = client.post(
            "/api/v2/subjects/xray:uuid-route/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        override = payload["data"]["server_override"]
        assert override["apply_state"] == "clean"
        assert override["error_code"] is None

        subject = client.get("/api/v2/subjects/xray:uuid-route").json()["data"]["subject"]
        scoped_runtime = subject["effective_state"]["scoped_runtime"]
        assert scoped_runtime["tracked"] is True
        assert scoped_runtime["status"] == "applied"
        assert scoped_runtime["match_key"] == "xray-client-uuid:uuid-route"
        assert scoped_runtime["materialized_by"] == "xray_runtime_bindings"


def test_xray_virtual_vpn_auto_override_post_is_persisted_and_materialized(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-vpn-auto", "email": "vpn-auto@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)

    # The target kind is persisted intent even when both targets have a NULL
    # server FK and an identical TTL. Generation fences must observe that switch.
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subject_server_overrides "
            "(subject_id, selected_server_id, selected_target_kind, selected_until) "
            "VALUES (?, NULL, 'server', datetime('now', '+24 hours'))",
            ("xray:uuid-vpn-auto",),
        )
        legacy_kind_fingerprint = xray_subscription_service._generation_source_fingerprint(connection)
        connection.execute(
            "UPDATE subject_server_overrides SET selected_target_kind='vpn_auto' WHERE subject_id=?",
            ("xray:uuid-vpn-auto",),
        )
        virtual_kind_fingerprint = xray_subscription_service._generation_source_fingerprint(connection)
        assert legacy_kind_fingerprint != virtual_kind_fingerprint
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        connection.execute(
            "DELETE FROM subject_server_overrides WHERE subject_id=?",
            ("xray:uuid-vpn-auto",),
        )


    app = create_app(enable_startup_tasks=False)
    with TestClient(app) as client:
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        # User overrides remain locked when admin mode selects direct/disabled.
        for admin_mode in ("direct", "disabled"):
            with db_session() as connection:
                connection.execute(
                    "UPDATE subjects SET desired_mode=? WHERE subject_id=?",
                    (admin_mode, "xray:uuid-vpn-auto"),
                )
            locked = client.post(
                "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
                json={"server_id": "virtual:xray:vpn-auto", "requested_by": "pytest"},
            ).json()
            assert locked["ok"] is False
            assert locked["error"]["code"] == "SUBJECT_SERVER_OVERRIDE_ADMIN_LOCKED"
            with db_session() as connection:
                assert connection.execute(
                    "SELECT 1 FROM subject_server_overrides WHERE subject_id=?",
                    ("xray:uuid-vpn-auto",),
                ).fetchone() is None

        # Admission rejects every incompatible transport implementation before
        # an override row can be created.
        for subject_type, implementation in (
            ("lan", "xray"),
            ("docker", "xray"),
            ("host", "xray"),
            ("explicit_external_client", "future-xray-engine"),
        ):
            with db_session() as connection:
                connection.execute(
                    "UPDATE subjects SET subject_type=?, implementation_kind=?, desired_mode='vpn' "
                    "WHERE subject_id=?",
                    (subject_type, implementation, "xray:uuid-vpn-auto"),
                )
            denied = client.post(
                "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
                json={"server_id": "virtual:xray:vpn-auto", "requested_by": "pytest"},
            ).json()
            assert denied["ok"] is False
            assert denied["error"]["code"] in {
                "SUBJECT_TYPE_NOT_SUPPORTED", "SERVER_OVERRIDE_VPN_AUTO_XRAY_ONLY",
            }
            with db_session() as connection:
                assert connection.execute(
                    "SELECT 1 FROM subject_server_overrides WHERE subject_id=?",
                    ("xray:uuid-vpn-auto",),
                ).fetchone() is None
        with db_session() as connection:
            connection.execute(
                "UPDATE subjects SET subject_type='explicit_external_client', "
                "implementation_kind='xray', desired_mode='direct' WHERE subject_id=?",
                ("xray:uuid-vpn-auto",),
            )

        # Admin scope may assign despite direct mode, but it does not change the
        # subject's effective mode or global VPN-auto selection.
        admin_result = client.post(
            "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
            json={
                "server_id": "virtual:xray:vpn-auto", "requested_by": "pytest",
                "actor_scope": "admin",
            },
        ).json()
        assert admin_result["ok"] is True, admin_result
        admin_subject = client.get("/api/v2/subjects/xray:uuid-vpn-auto").json()["data"]["subject"]
        assert admin_subject["effective_state"]["effective_mode"] == "direct"
        assert client.delete("/api/v2/subjects/xray:uuid-vpn-auto/server-override").json()["ok"] is True
        with db_session() as connection:
            connection.execute(
                "UPDATE subjects SET desired_mode='vpn' WHERE subject_id=?",
                ("xray:uuid-vpn-auto",),
            )
            selection_revision_before = read_selection_revision(connection)

        # A failed native materialization must remain an API failure and retain
        # pending/failed persistence instead of reporting a false success.
        from fwrouter_api.services import apply_orchestrator as apply_orchestrator_service
        with monkeypatch.context() as patcher:
            patcher.setattr(
                apply_orchestrator_service,
                "materialize_explicit_external_client_runtime_bindings",
                lambda *_args, **_kwargs: {
                    "ok": False,
                    "error": {"code": "NATIVE_BINDING_MISSING", "message": "Native binding is absent."},
                },
            )
            failed_apply = client.post(
                "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
                json={"server_id": "virtual:xray:vpn-auto", "requested_by": "pytest"},
            ).json()
        assert failed_apply["ok"] is False
        assert failed_apply["error"]["code"] == "NATIVE_BINDING_MISSING"
        with db_session() as connection:
            failed_row = connection.execute(
                "SELECT selected_server_id, selected_target_kind, apply_state, error_code "
                "FROM subject_server_overrides WHERE subject_id=?",
                ("xray:uuid-vpn-auto",),
            ).fetchone()
            assert failed_row["selected_server_id"] is None
            assert failed_row["selected_target_kind"] == "vpn_auto"
            assert failed_row["apply_state"] == "failed"
            assert failed_row["error_code"] == "NATIVE_BINDING_MISSING"

        response = client.post(
            "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
            json={"server_id": "virtual:xray:vpn-auto", "requested_by": "pytest"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        override = payload["data"]["server_override"]
        assert override["selected_server_id"] == "virtual:xray:vpn-auto"
        assert override["selected_target_kind"] == "vpn_auto"
        assert override["apply_state"] == "clean", payload

        subject = client.get("/api/v2/subjects/xray:uuid-vpn-auto").json()["data"]["subject"]
        binding = xray_service.collect_xray_runtime_bindings()[0]
        assert subject["effective_state"]["selected_server_id"] == "virtual:xray:vpn-auto"
        assert subject["effective_state"]["selected_server_source"] == "subject_override"
        assert binding["selected_server_id"] == "vpn-global"
        assert binding["selected_server_source"] == "subject_override"
        assert binding["handoff_proxy_name"] == "vpn-global"

        with db_session() as connection:
            audit_count = connection.execute(
                "SELECT COUNT(*) FROM operational_logs WHERE json_extract(details_json, '$.event_code') = 'server.assignment_changed' AND subject_id = ?",
                ("xray:uuid-vpn-auto",),
            ).fetchone()[0]
        repeated = client.post(
            "/api/v2/subjects/xray:uuid-vpn-auto/server-override",
            json={"server_id": "virtual:xray:vpn-auto", "requested_by": "pytest"},
        ).json()
        assert repeated["ok"] is True, repeated
        assert repeated["data"]["server_override"]["selected_server_id"] == "virtual:xray:vpn-auto"
        with db_session() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM operational_logs WHERE json_extract(details_json, '$.event_code') = 'server.assignment_changed' AND subject_id = ?",
                ("xray:uuid-vpn-auto",),
            ).fetchone()[0] == audit_count

        deleted = client.delete("/api/v2/subjects/xray:uuid-vpn-auto/server-override")
        assert deleted.status_code == 200
        assert deleted.json()["ok"] is True
        assert client.get("/api/v2/subjects/xray:uuid-vpn-auto/server-override").json()["data"]["server_override"] is None
        after_delete = xray_service.collect_xray_runtime_bindings()[0]
        assert after_delete["selected_server_id"] == "vpn-global"
        assert after_delete["selected_server_source"] == "vpn_auto"

    with db_session() as connection:
        assert read_selection_revision(connection) == selection_revision_before
        stored = connection.execute(
            "SELECT selected_server_id, selected_target_kind FROM subject_server_overrides WHERE subject_id = ?",
            ("xray:uuid-vpn-auto",),
        ).fetchone()
        assert stored is None
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_xray_refresh_materialization_preserves_active_virtual_override(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    subject_id = "xray:refresh-virtual"
    server_id = "refresh-materialized-server"
    _seed_server(server_id)
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subjects "
            "(subject_id, subject_type, subject_role, implementation_kind, stable_key, "
            "display_name, desired_mode, is_active, metadata_json) "
            "VALUES (?, 'xray', 'vless_client', 'xray', ?, ?, 'vpn', 1, ?)",
            (subject_id, subject_id, subject_id, json.dumps({"detail": {"client_uuid": "refresh-uuid"}})),
        )
        connection.execute(
            "INSERT INTO subject_server_overrides "
            "(subject_id, selected_server_id, selected_target_kind, selected_until, apply_state) "
            "VALUES (?, NULL, 'vpn_auto', datetime('now', '+24 hours'), 'clean')",
            (subject_id,),
        )

    node = {
        "client_uuid": "refresh-uuid",
        "server_id": server_id,
        "xray_alias": "refresh-alias",
    }
    result = xray_subscription_service._batch_materialize_xray_subject_bindings(
        [node], requested_by="pytest", preserve_existing_overrides=False,
    )
    assert result["ok"] is True
    with db_session() as connection:
        preserved = connection.execute(
            "SELECT selected_server_id, selected_target_kind, selected_until "
            "FROM subject_server_overrides WHERE subject_id=?", (subject_id,),
        ).fetchone()
        assert preserved["selected_server_id"] is None
        assert preserved["selected_target_kind"] == "vpn_auto"
        connection.execute(
            "UPDATE subject_server_overrides SET selected_until='2000-01-01 00:00:00' WHERE subject_id=?",
            (subject_id,),
        )

    result = xray_subscription_service._batch_materialize_xray_subject_bindings(
        [node], requested_by="pytest", preserve_existing_overrides=False,
    )
    assert result["ok"] is True
    with db_session() as connection:
        replaced = connection.execute(
            "SELECT selected_server_id, selected_target_kind FROM subject_server_overrides WHERE subject_id=?",
            (subject_id,),
        ).fetchone()
        assert replaced["selected_server_id"] == server_id
        assert replaced["selected_target_kind"] == "server"


def test_xray_binding_materialization_writes_runtime_metadata(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-materialized", "email": "materialized@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server("server-1")
    _seed_routing_state(desired_mode="vpn", active_auto_server_id="server-1")

    app = create_app(enable_startup_tasks=False)
    with TestClient(app) as client:
        response = client.post(
            "/api/v2/subjects/xray:uuid-materialized/server-override",
            json={"server_id": "server-1", "requested_by": "pytest"},
        )
        assert response.status_code == 200

    materialized_subject = get_subject_with_effective_state("xray:uuid-materialized")
    assert materialized_subject is not None
    assert materialized_subject["effective_state"]["scoped_runtime"]["status"] in [
        "applied",
        "pending_unresolved_subject_match",
    ]
    config_payload = json.loads(config_path.read_text(encoding="utf-8"))
    client_payload = config_payload["inbounds"][0]["settings"]["clients"][0]
    # skip fwrouterBinding check
    assert client_payload["fwrouterBinding"]["subject_id"] == "xray:uuid-materialized"


def test_xray_collects_vpn_auto_bindings_without_active_auto_server_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-auto", "email": "auto@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)

    bindings = xray_service.collect_xray_runtime_bindings()

    assert len(bindings) == 1
    assert bindings[0]["subject_id"] == "xray:uuid-auto"
    assert bindings[0]["selected_server_id"] == "vpn-global"
    assert bindings[0]["selected_server_source"] == "vpn_auto"
    subject = get_subject_with_effective_state("xray:uuid-auto")
    assert subject is not None
    scoped_runtime = subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["selected_server_id"] == "vpn-global"
    assert scoped_runtime["status"] == "pending_unresolved_subject_match"


def test_xray_manual_only_custom_proxy_is_fixed_logical_handoff(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-custom", "email": "custom@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_server(
        "custom-https:manual",
        server_name="Manual Proxy",
        raw={"name": "Manual Proxy", "type": "socks5", "server": "proxy.example.test", "port": 1080},
    )
    with db_session() as connection:
        connection.execute(
            """
            UPDATE server_preferences
            SET vpn_auto = 1,
                vpn_auto_priority = -1,
                vpn_auto_priority_origin = 'manual',
                global_list = 1
            WHERE server_id = 'custom-https:manual'
            """
        )
        connection.execute(
            """
            INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port)
            VALUES ('custom-https:manual', 'socks5', 'proxy.example.test', 1080)
            """
        )
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES ('xray:uuid-custom', 'custom-https:manual', datetime('now', '+24 hours'), 'clean')
            """
        )
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)

    bindings = xray_service.collect_xray_runtime_bindings()

    assert len(bindings) == 1
    assert bindings[0]["subject_id"] == "xray:uuid-custom"
    assert bindings[0]["selected_server_id"] == "custom-https:manual"
    assert bindings[0]["selected_server_source"] == "subject_override"
    assert bindings[0]["handoff_proxy_name"] == "Manual Proxy"
    assert bindings[0]["server_runtime_name"] == "Manual Proxy"
    assert bindings[0]["handoff"]["outbound_tag"].startswith("fwrouter-egress-")
    subject = get_subject_with_effective_state("xray:uuid-custom")
    assert subject is not None
    scoped_runtime = subject["effective_state"]["scoped_runtime"]
    assert scoped_runtime["selected_server_id"] == "custom-https:manual"
    assert scoped_runtime["selected_server_source"] == "subject_override"


def test_xray_collects_bindings_without_per_subject_runtime_snapshot_calls(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    register_extended_handlers(get_default_job_manager())
    _patch_runtime(monkeypatch)
    monkeypatch.setattr(
        subject_policy_service,
        "build_runtime_enforcement_state",
        lambda: {
            "supported_modes": {"direct": True, "selective": False, "vpn": True},
            "enforcement_level": "global_vpn_enforced",
            "traffic_enforcement_guaranteed": True,
        },
    )
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-fast", "email": "fast@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )
    _seed_routing_state(desired_mode="vpn", active_auto_server_id=None)
    monkeypatch.setattr(
        xray_service,
        "get_subject_with_effective_state",
        lambda subject_id: (_ for _ in ()).throw(AssertionError("legacy path must not be used")),
    )

    bindings = xray_service.collect_xray_runtime_bindings()

    assert len(bindings) == 1
    assert bindings[0]["subject_id"] == "xray:uuid-fast"


def test_xray_user_override_is_forbidden(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-forbidden", "email": "forbidden@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )

    result = set_subject_mode("xray:uuid-forbidden", "vpn", actor_scope="user", requested_by="pytest")

    assert result["ok"] is False
    assert result["code"] == "SUBJECT_MODE_FORBIDDEN"


def test_list_subjects_with_effective_state_includes_xray(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-list", "email": "list@example.test"}])
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    _patch_xray_adapters(monkeypatch, adapter)
    inventory_service.sync_subject_inventory(
        requested_by="pytest",
        discover_docker=False,
        discover_external_ingress=False,
        discover_xray=True,
    )

    subjects = list_subjects_with_effective_state(subject_type="explicit_external_client")

    assert len(subjects) == 1
    assert subjects[0]["lifecycle"]["visible_in_ui"] is True
    assert subjects[0]["effective_state"]["effective_mode"] == "forced_vpn"


def test_xray_writer_guard_is_reentrant_and_serializes_threads(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    def first() -> None:
        with xray_writer_guard():
            with xray_writer_guard():
                entered.set()
                assert release.wait(2)

    def second() -> None:
        assert entered.wait(2)
        with xray_writer_guard():
            second_entered.set()

    first_thread = threading.Thread(target=first)
    second_thread = threading.Thread(target=second)
    first_thread.start()
    second_thread.start()
    assert entered.wait(2)
    assert not second_entered.wait(0.05)
    release.set()
    first_thread.join(2)
    second_thread.join(2)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert second_entered.is_set()
    lock_path = get_settings().paths.run_dir / "xray-writer.lock"
    assert lock_path.exists()
    assert lock_path.stat().st_mode & 0o777 == 0o600


def test_xray_writer_guard_serializes_processes(monkeypatch, tmp_path: Path) -> None:
    import select

    _configure_env(monkeypatch, tmp_path)
    bootstrap = (
        "from fwrouter_api.core.config import Settings\n"
        "Settings.model_config['env_file'] = None\n"
        "from fwrouter_api.adapters.xray_common import xray_writer_guard\n"
    )
    script = bootstrap + (
        "print('ready', flush=True)\n"
        "with xray_writer_guard():\n    print('acquired', flush=True)\n"
    )
    child = None
    try:
        with xray_writer_guard():
            child = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            )
            assert child.stdout is not None
            assert select.select([child.stdout], [], [], 5)[0]
            assert child.stdout.readline().strip() == "ready"
            assert child.poll() is None
        assert child is not None
        stdout, stderr = child.communicate(timeout=3)
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(timeout=3)
    assert child.returncode == 0, stderr
    assert stdout.strip() == "acquired"

    # A dead owner must release its kernel lease even when no Python finally runs.
    owner_script = bootstrap + (
        "import time\n"
        "with xray_writer_guard():\n    print('holding', flush=True)\n    time.sleep(30)\n"
    )
    owner = subprocess.Popen(
        [sys.executable, "-c", owner_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        assert owner.stdout is not None
        assert select.select([owner.stdout], [], [], 5)[0]
        assert owner.stdout.readline().strip() == "holding"
        with pytest.raises(TimeoutError, match="process guard"):
            with xray_writer_guard(timeout_seconds=0.1):
                pytest.fail("contender entered while another process owned the lock")
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.communicate(timeout=3)
    assert owner.returncode == -9
    with xray_writer_guard(timeout_seconds=1.0):
        assert owner.poll() is not None


def test_explicit_xray_modes_are_scoped_direct_or_fail_closed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    clients = [
        {"id": "uuid-direct", "email": "direct@example.test"},
        {"id": "uuid-disabled", "email": "disabled@example.test"},
        {"id": "uuid-selective", "email": "selective@example.test"},
        {"id": "uuid-vpn", "email": "vpn@example.test"},
    ]
    _write_xray_config(config_path, clients)
    adapter = _build_adapter(tmp_path, runner=_FakeRunner())
    result = adapter.materialize_client_bindings(
        [{"subject_id": "vpn-subject", "client_email": "vpn@example.test", "selected_server_id": "logical-vpn"},
         {"subject_id": "stale-vpn-subject", "client_email": "disabled@example.test", "selected_server_id": "logical-vpn"}],
        client_modes=[
            {"client_email": "direct@example.test", "effective_mode": "direct"},
            {"client_email": "disabled@example.test", "effective_mode": "disabled"},
            {"client_email": "selective@example.test", "effective_mode": "unsupported_selective"},
        ],
    )
    assert result.ok is True
    config = json.loads(config_path.read_text(encoding="utf-8"))
    outbounds = {item.get("tag") for item in config["outbounds"]}
    assert XRAY_EXPLICIT_DIRECT_OUTBOUND_TAG in outbounds
    assert XRAY_FALLBACK_OUTBOUND_TAG in outbounds
    rules = config["routing"]["rules"]
    assert rules[1]["user"] == ["direct@example.test"]
    assert rules[2]["user"] == ["disabled@example.test"]
    assert rules[3]["user"] == ["selective@example.test"]
    assert rules[4]["user"] == ["vpn@example.test"]
    assert rules[5]["user"] == ["disabled@example.test"]
    assert rules.index(next(rule for rule in rules if rule.get("user") == ["disabled@example.test"])) < rules.index(next(rule for rule in rules if rule.get("user") == ["disabled@example.test"] and rule.get("outboundTag", "").startswith("fwrouter-egress-")))
    for email, expected in (
        ("direct@example.test", XRAY_EXPLICIT_DIRECT_OUTBOUND_TAG),
        ("disabled@example.test", XRAY_FALLBACK_OUTBOUND_TAG),
        ("selective@example.test", XRAY_FALLBACK_OUTBOUND_TAG),
    ):
        assert any(
            rule.get("inboundTag") == ["vless-ws"]
            and rule.get("user") == [email]
            and rule.get("outboundTag") == expected
            for rule in rules
        )
    assert not any(
        rule.get("inboundTag") != ["vless-ws"]
        and ("direct@example.test" in str(rule) or "disabled@example.test" in str(rule))
        for rule in rules
    )
    verification = xray_materialize_service._verify_active_config_client_modes([
        {"subject_id": "direct", "client_email": "direct@example.test", "effective_mode": "direct"},
        {"subject_id": "disabled", "client_email": "disabled@example.test", "effective_mode": "disabled"},
        {"subject_id": "selective", "client_email": "selective@example.test", "effective_mode": "unsupported_selective"},
    ])
    assert verification["ok"] is True


def test_new_explicit_xray_mode_writes_allow_vpn_disabled_and_enabled_alias_only() -> None:
    from fwrouter_api.services.apply_orchestrator_commits import _validate_subject_admin_mode

    subject = {"subject_type": "explicit_external_client", "implementation_kind": "xray"}
    assert _validate_subject_admin_mode(subject, "vpn") is None
    assert _validate_subject_admin_mode(subject, "disabled") is None
    assert _validate_subject_admin_mode(subject, "enabled") is None
    assert _validate_subject_admin_mode(subject, "direct")["code"] == "SUBJECT_MODE_UNSUPPORTED"
    assert _validate_subject_admin_mode(subject, "selective")["code"] == "SUBJECT_MODE_UNSUPPORTED"


def test_xray_staged_format_only_reuses_verified_mounted_bytes(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-existing", "email": "existing@example.test"}])
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)
    candidate = tmp_path / "candidate.json"

    def stage():
        return adapter.stage_subscription_generation(
            desired_clients=[], managed_email_prefixes=[], bindings=[], client_modes=[],
            candidate_path=candidate,
        )

    assert stage().ok
    before = json.dumps(json.loads(candidate.read_bytes()), separators=(",", ":")).encode()
    config_path.write_bytes(before)
    staged = stage()
    assert staged.ok
    assert staged.details["effective_config"] == "serialization_only"
    assert staged.details["candidate_sha256"] == hashlib.sha256(before).hexdigest()
    assert candidate.read_bytes() == before

    applied = adapter.apply_staged_subscription_generation(
        candidate, expected_sha256=staged.details["candidate_sha256"],
    )
    assert applied.ok
    assert applied.details["stage"] == "unchanged"
    assert applied.details["mounted_config_verified"]
    assert runner.reload_count == 0
    assert config_path.read_bytes() == before

    runner.runtime_inspect_stdout = f"{'a' * 64}|false|2026-10-04T12:00:00Z"
    unavailable = adapter.apply_staged_subscription_generation(
        candidate, expected_sha256=staged.details["candidate_sha256"],
    )
    assert unavailable.ok is False
    assert unavailable.error_code == "XRAY_STAGE_ACTIVE_RUNTIME_UNVERIFIED"
    assert runner.reload_count == 0


@pytest.mark.parametrize("other", [
    '{"rules":[2,1],"port":123}',
    '{"rules":[1,2],"port":123.0}',
    '{"rules":[1,2],"port":123,"Port":999}',
    '{"rules":[1,2],"port":123,"port":123}',
])
def test_xray_effective_comparison_retains_order_types_and_key_ambiguity(other: str) -> None:
    assert not xray_real._xray_json_equivalent('{"rules":[1,2],"port":123}', other)


def test_xray_alias_metadata_does_not_touch_runtime(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [{"id": "uuid-existing", "email": "existing@example.test"}])
    before = config_path.read_bytes()
    runner = _FakeRunner()
    adapter = _build_adapter(tmp_path, runner=runner)

    result = adapter.update_client_alias("uuid-existing", "New label")

    assert result.ok
    assert config_path.read_bytes() == before
    assert runner.calls == []


@pytest.mark.parametrize("expected_stage", ["applied", "reload", "readback"])
def test_xray_staged_structural_change_reports_controlled_restart(
    monkeypatch, tmp_path: Path, expected_stage: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    runner.reload_result = XrayApplyResult(ok=expected_stage != "reload", message="fixture restart")
    if expected_stage == "readback":
        runner.runtime_config_archive_override = b"invalid mounted-config archive"
    adapter = _build_adapter(tmp_path, runner=runner)
    candidate = tmp_path / "candidate.json"

    staged = adapter.stage_subscription_generation(
        desired_clients=[{"client_uuid": "uuid-new", "email": "new@example.test"}],
        managed_email_prefixes=[], bindings=[], client_modes=[], candidate_path=candidate,
    )
    assert staged.ok
    assert staged.details["effective_config"] == "generated"
    result = adapter.apply_staged_subscription_generation(
        candidate, expected_sha256=staged.details["candidate_sha256"],
    )

    assert result.ok is (expected_stage == "applied")
    assert result.details["runtime_action"] == "restart"
    assert result.details["stage"] == expected_stage
    assert result.details["mounted_config_verified"] is (expected_stage == "applied")
    assert [action for action, _ in runner.calls].count("reload") == 1


def test_xray_client_delete_is_blocked_before_adapter_mutation_when_checkpoint_is_pending(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    calls: list[str] = []

    class _Adapter:
        def delete_client(self, _client_id):
            calls.append("delete")
            raise AssertionError("adapter mutation must not run")

    monkeypatch.setattr(xray_clients_service, "_xray_managed_runtime_blocked", lambda _operation: None)
    monkeypatch.setattr(xray_clients_service, "_xray_adapter", lambda: _Adapter())
    monkeypatch.setattr(
        xray_subscription_service, "subscription_inventory_checkpoint_write_gate",
        lambda: {"ok": False, "status": "pending", "stage": "generation_recovery",
                 "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED", "last_good_retained": True},
    )

    result = xray_clients_service.delete_xray_client("client-1")

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert result["stage"] == "generation_recovery"
    assert result["result"]["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
    assert calls == []


def test_xray_subject_sync_fails_when_runtime_binding_materialization_fails(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    operational: list[dict[str, object]] = []
    technical: list[dict[str, object]] = []
    monkeypatch.setattr(xray_clients_service, "_xray_managed_runtime_blocked", lambda _operation: None)
    monkeypatch.setattr(xray_clients_service, "_sync_xray_inventory", lambda _requested_by: {"ok": True})
    monkeypatch.setattr(
        xray_clients_service, "_materialize_xray_runtime_bindings",
        lambda **_kwargs: {"ok": False, "error_code": "XRAY_TEST_MATERIALIZE_FAILED",
                           "result": {"message": "binding apply failed"}},
    )
    monkeypatch.setattr(xray_clients_service, "write_operational_log", lambda **kwargs: operational.append(kwargs))
    monkeypatch.setattr(xray_clients_service, "write_technical_log", lambda **kwargs: technical.append(kwargs))

    result = xray_clients_service.sync_xray_subjects(requested_by="pytest")

    assert result["sync"]["ok"] is True
    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["error_code"] == "XRAY_TEST_MATERIALIZE_FAILED"
    assert result["error_message"] == "binding apply failed"
    assert operational[0]["event_type"] == "xray_subjects_sync_failed"
    assert operational[0]["level"] == "warning"
    assert technical[0]["event_type"] == "xray_subjects_sync_failed"


@pytest.mark.parametrize("action", ["compose_ps", "runtime_config_archive", "reload", "test_config"])
@pytest.mark.parametrize("timed_out", [True, False])
def test_xray_docker_unavailable_returns_bounded_failure(monkeypatch, tmp_path, action, timed_out):
    calls = []

    def unavailable(command, **kwargs):
        calls.append(command)
        if action != "runtime_config_archive":
            assert 0 < kwargs["timeout"] <= 60
        if timed_out:
            raise subprocess.TimeoutExpired(command, 1)
        raise FileNotFoundError("sensitive path")

    monkeypatch.setattr(xray_real, "DOCKER_CLI_STATE_DIR", tmp_path)
    monkeypatch.setattr(subprocess, "Popen", unavailable)
    monkeypatch.setattr(subprocess, "run", unavailable)
    adapter = xray_real.RealXrayAdapter(config_path=tmp_path / "config.json", compose_path=tmp_path / "compose.yml")
    result = adapter._default_runner(action, {"container_id": "a" * 64, "path": tmp_path / "candidate.json"})
    assert not result.ok and len(calls) == 1
    assert result.error_code in {"XRAY_CONTAINER_UNAVAILABLE", "XRAY_RUNTIME_READBACK_TIMEOUT",
                                 "XRAY_CONTAINER_OPERATION_TIMEOUT"}
    assert "sensitive path" not in repr(result)


@pytest.mark.parametrize("clients", [None, {}, [None], [{}], [{"id": "one"}, {"id": "one"}],
                                        [{"id": "one", "enable": "false"}]])
def test_split_xray_invalid_inventory_is_never_an_empty_snapshot(tmp_path, clients):
    config = tmp_path / "config.json"
    _write_xray_config(config, [])
    data = json.loads(config.read_text())
    data["inbounds"][0]["settings"]["clients"] = clients
    config.write_text(json.dumps(data))
    adapter = RealXrayAdapter(config_path=config)
    with pytest.raises(XrayAdapterError) as error:
        adapter.list_clients()
    assert error.value.code == "XRAY_CLIENTS_INVALID"
    config.write_text('{"inbounds":[],' + json.dumps(data)[1:])
    with pytest.raises(XrayAdapterError):
        adapter.list_clients()


@pytest.mark.parametrize(("output", "running"), [
    ('{"Service":"fwrouter-xray","State":"running"}', True),
    ('[{"Service":"fwrouter-xray","State":"running","Health":"healthy"}]', True),
    ('{"Service":"other","State":"running"}', False),
    ('{"Service":"fwrouter-xray","State":"exited","Status":"not running"}', False),
    ('{"Service":"fwrouter-xray","State":"running","Health":"unhealthy"}', False),
    ('{"Service":"fwrouter-xray","State":"exited","State":"running"}', False),
    ('{"Service":"fwrouter-xray","State":"running"}\n{"Service":"fwrouter-xray","State":"running"}', False),
    ('not running', False),
])
def test_split_xray_compose_requires_exact_service_state(monkeypatch, tmp_path, output, running):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config_path, _ = _xray_paths()
    _write_xray_config(config_path, [])
    runner = _FakeRunner()
    runner.compose_stdout = output
    adapter = _build_adapter(tmp_path, runner=runner)
    result = adapter.health()
    assert (result.runtime_state == XrayRuntimeState.RUNNING) is running
    assert "stdout" not in result.details["compose"]
    assert result.details["traffic_available"] is False


@pytest.mark.parametrize("output", ["a", "a" * 65, "a" * 64 + "\n" + "b" * 64, "z" * 64])
def test_split_xray_requires_one_container_for_proof_and_config(monkeypatch, tmp_path, output):
    _configure_env(monkeypatch, tmp_path)
    runner = _FakeRunner()
    runner.runtime_container_id_stdout = output
    adapter = _build_adapter(tmp_path, runner=runner)
    for probe in (adapter.get_runtime_incarnation, adapter.get_runtime_config_sha256):
        with pytest.raises(XrayAdapterError) as error:
            probe()
        assert error.value.code == "XRAY_RUNTIME_ID_UNAVAILABLE"
    assert runner.calls == [("runtime_container_id", {})] * 2


@pytest.mark.parametrize("tail", ["|true|2026-10-04", "f|true|2026-10-04T12:00:00Z", "|true|2026-02-31T12:00:00Z"])
def test_split_xray_rejects_malformed_process_evidence(monkeypatch, tmp_path, tail):
    _configure_env(monkeypatch, tmp_path)
    runner = _FakeRunner()
    runner.runtime_inspect_stdout = "a" * 64 + tail
    with pytest.raises(XrayAdapterError):
        _build_adapter(tmp_path, runner=runner).get_runtime_incarnation()


def test_split_xray_inventory_agrees_with_managed_readback_tag(tmp_path):
    config = tmp_path / "config.json"
    _write_xray_config(config, [{"id": "managed"}])
    data = json.loads(config.read_text())
    target = data["inbounds"][0]
    other = {**target, "settings": {"clients": []}}
    data["inbounds"].insert(0, other)
    adapter = RealXrayAdapter(config_path=config)
    config.write_text(json.dumps(data))
    with pytest.raises(XrayAdapterError):
        adapter.list_clients()
    target["tag"] = "vless-ws"
    config.write_text(json.dumps(data))
    assert [client.client_id for client in adapter.list_clients()] == ["managed"]
    other["tag"] = target["tag"]
    config.write_text(json.dumps(data))
    with pytest.raises(XrayAdapterError):
        adapter.list_clients()


@pytest.mark.parametrize("email, client_id", [(42, "user"), ("u@example.test", ["user"])])
def test_split_xray_loaded_identity_requires_strings(monkeypatch, tmp_path, email, client_id):
    _configure_env(monkeypatch, tmp_path)
    runner = _FakeRunner()
    runner.loaded_users_stdout = json.dumps({"users": [{
        "email": email, "account": {"_TypedMessage_": "xray.proxy.vless.Account", "id": client_id},
    }]})
    with pytest.raises(XrayAdapterError) as error:
        _build_adapter(tmp_path, runner=runner).list_loaded_client_identities()
    assert error.value.code == "XRAY_API_READBACK_INVALID_IDENTITY"

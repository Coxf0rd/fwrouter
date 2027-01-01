from __future__ import annotations

from _core_native_support import seed_native_binding

import json
import hashlib
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from fwrouter_api.services.dataplane_nft_constants import REQUIRED_CHAINS
from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER, MihomoApplyResult
from fwrouter_api.db.connection import db_session
from fwrouter_api.services import mihomo_config as mihomo_config_service
from fwrouter_api.services.server_global_selection import (
    apply_global_auto_server,
    apply_global_fixed_server,
    clear_global_fixed_server,
    set_global_fixed_server,
)
from fwrouter_api.services import selector as selector_service
from fwrouter_api.services.server_state import (
    ensure_routing_global_state,
    expire_global_fixed_server,
    get_routing_global_state,
)
from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
from _fixed_mode_support import _seed_server


def test_fixed_xray_staged_apply_promotes_restarts_restores_and_publishes_outer_receipt(
    monkeypatch, tmp_path: Path,
) -> None:
    """Exercise real fixed promotion/restart/selector restore/checkpoint receipt wiring."""
    import yaml

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import (
        apply_manifest, dataplane_global, dataplane_nft_artifacts, dataplane_status,
        dataplane_live, live_probe_cache, mihomo_config, mihomo_config_paths,
        mihomo_config_status, mihomo_runtime, runtime_adapters, xray_subscription_service,
    )
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.server_global_selection import (
        _capture_fixed_apply_context, _fixed_xray_generation_callback, _update_fixed_workflow,
    )
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    from fwrouter_api.services.xray_subscription_service import (
        _fixed_xray_routing_projection, _record_xray_generation_selection_revision,
    )
    from fwrouter_api.services import mihomo_reconcile_fingerprint

    server_id = "fixed-xray-effect-path"
    runtime_name = _seed_server(server_id, vpn_auto=False, global_list=False)
    fixed = set_global_fixed_server(server_id, requested_by="pytest")
    assert fixed["ok"] is True
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET applied_fixed_server_id=?, applied_mode=desired_mode, "
            "apply_state='clean' WHERE id=1",
            (server_id,),
        )
        connection.execute(
            "INSERT INTO modules(module_name, desired_state, lifecycle_mode, runtime_state, apply_state) "
            "VALUES ('vpn', 'enabled', 'managed', 'running', 'clean') "
            "ON CONFLICT(module_name) DO UPDATE SET desired_state='enabled', lifecycle_mode='managed', "
            "runtime_state='running', apply_state='clean'",
        )
        route = dict(connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone())
        selection_revision = read_selection_revision(connection)
        core_revision = read_core_intent_revision(connection)

    # Seed a real applied manifest and matching apply_versions owner row. Only
    # the low-level live dataplane probes below stand in for native transport.
    from types import SimpleNamespace
    paths = SimpleNamespace(
        generated_dir=tmp_path / "generated", state_dir=tmp_path / "state", jobs_dir=tmp_path / "jobs",
    )
    settings = SimpleNamespace(paths=paths)
    monkeypatch.setattr(dataplane_nft_artifacts, "get_settings", lambda: settings)
    monkeypatch.setattr(dataplane_global, "get_settings", lambda: settings)
    manifest = apply_manifest._materialize_manifest(
        prebuilt_manifest={"routing_global_state": route, "extra": {"rules_effective": {}}},
        plan_id="fixed-xray-core-apply", reason="test_fixture", input_data={"scope": "test"},
    )
    artifact_paths = dataplane_nft_artifacts.write_candidate_artifacts(
        job_id="fixed-xray-core-job", apply_id=manifest["plan_id"], manifest=manifest,
        renderer=lambda _manifest: "table inet fwrouter_v2 {\n}\n",
    )
    dataplane_nft_artifacts.promote_last_good(manifest=manifest, artifact_paths=artifact_paths)
    with db_session() as connection:
        connection.execute(
            "INSERT INTO apply_versions(apply_id, manifest_path, status, created_at, core_intent_revision) "
            "VALUES (?, ?, 'applied', '2099', ?)",
            (manifest["plan_id"], artifact_paths["applied_manifest_path"], core_revision),
        )

    monkeypatch.setattr(dataplane_status, "_read_live_dataplane_payload", lambda: {
        "table_exists": True,
        "required_chains": dict.fromkeys(REQUIRED_CHAINS, True),
        "artifact_consistency": {"ok": True},
    })
    monkeypatch.setattr(dataplane_live, "_probe_live_global_mode_uncached", lambda: {
        "ok": True, "mode": str(route["desired_mode"]), "selective_default": route["selective_default"],
    })
    monkeypatch.setattr(dataplane_live, "probe_live_global_mode", lambda: {
        "ok": True, "mode": str(route["desired_mode"]), "selective_default": route["selective_default"],
    })
    monkeypatch.setattr(dataplane_global, "build_global_preflight", lambda **_kwargs: {
        "can_enforce_global_direct": True, "can_enforce_global_selective": True,
        "can_enforce_global_vpn": True, "vpn_egress_ready": True,
        "selective_degraded": False, "selective_degraded_missing": [],
        "missing_by_mode": {"direct": [], "selective": [], "vpn": []},
        "missing": [], "profile": "synthetic",
    })
    monkeypatch.setattr(dataplane_status, "build_global_preflight", lambda **_kwargs: {
        "can_enforce_global_direct": True, "can_enforce_global_selective": True,
        "can_enforce_global_vpn": True, "vpn_egress_ready": True,
        "selective_degraded": False, "selective_degraded_missing": [],
        "missing_by_mode": {"direct": [], "selective": [], "vpn": []},
        "missing": [], "profile": "synthetic",
    })
    monkeypatch.setattr(live_probe_cache, "get_live_probe_cache", lambda _key, *, loader, **_kwargs: loader())

    fixed_context = {"boot_id": "synthetic-fixed-boot", "network_namespace_inode": "17"}
    monkeypatch.setattr(
        "fwrouter_api.services.core_intent.read_core_runtime_context", lambda: dict(fixed_context),
    )
    runtime_state = {"vpn-global": "REJECT"}
    groups_from_active = lambda: {
        str(group.get("name")): list(group.get("proxies") or [])
        for group in (yaml.safe_load(active_path.read_text()).get("proxy-groups") or [])
        if isinstance(group, dict)
    }

    active_path = tmp_path / "mihomo.yaml"
    candidate_path = tmp_path / "config.next.yaml"
    base_config_path = tmp_path / "base.yaml"
    base_config_path.write_text(yaml.safe_dump({"proxies": [], "proxy-groups": [], "rules": ["MATCH,DIRECT"]}))
    active_path.write_text("initial: true\n", encoding="utf-8")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(active_path))
    monkeypatch.setattr(mihomo_config_paths, "_resolved_candidate_config_path", lambda: str(candidate_path))
    monkeypatch.setattr(mihomo_config, "_resolved_base_config_path", lambda: str(active_path))
    monkeypatch.setattr(mihomo_config, "_resolved_candidate_config_path", lambda: str(candidate_path))
    monkeypatch.setattr(mihomo_config_status, "_resolved_base_config_path", lambda: str(active_path))
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_resolved_base_config_path", lambda: str(active_path))
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_resolved_candidate_config_path", lambda: str(candidate_path))
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_resolved_applied_manifest_path", lambda: paths.generated_dir / "dataplane" / "applied-manifest.json")
    monkeypatch.setattr(mihomo_reconcile_fingerprint, "_resolved_contours_path", lambda: paths.generated_dir / "contours.json")

    class NativeAdapter:
        adapter_id = "mihomo"

        def health(self):
            groups = groups_from_active()
            return SimpleNamespace(
                runtime_state="running", active_server_id=runtime_state["vpn-global"],
                details={"selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_has_vpn_auto": "vpn-auto" in groups.get("vpn-global", []),
                    "vpn_global_targets": groups.get("vpn-global", []),
                    "vpn_auto_targets": groups.get("vpn-auto", []),
                    "vpn_global_now": runtime_state["vpn-global"],
                    "vpn_global_selected_target": runtime_state["vpn-global"],
                }},
            )

        def apply_server_to_selector(self, selector_name: str, server_id: str):
            runtime_state[selector_name] = server_id
            return SimpleNamespace(ok=True, active_server_id=server_id,
                                   to_dict=lambda: {"ok": True, "active_server_id": server_id})

        def list_servers(self):
            return [SimpleNamespace(server_id=server_id)]

    native_adapter = NativeAdapter()
    monkeypatch.setattr(runtime_adapters, "DEFAULT_MIHOMO_ADAPTER", native_adapter)
    monkeypatch.setattr(mihomo_config_status, "DEFAULT_MIHOMO_ADAPTER", native_adapter)
    # Load an isolated copy of the real wrapper because the autouse test guard
    # replaces the shared module. Fake only its native transport boundaries.
    import importlib.util
    runtime_spec = importlib.util.spec_from_file_location(
        "_fwrouter_test_mihomo_runtime", mihomo_runtime.__file__,
    )
    assert runtime_spec is not None and runtime_spec.loader is not None
    actual_mihomo_runtime = importlib.util.module_from_spec(runtime_spec)
    runtime_spec.loader.exec_module(actual_mihomo_runtime)
    monkeypatch.setattr(mihomo_runtime, "restart_mihomo_container", actual_mihomo_runtime.restart_mihomo_container)
    for runtime_module in (mihomo_runtime, actual_mihomo_runtime):
        monkeypatch.setattr(runtime_module, "_run_compose_command", lambda *_a, **_k: {"ok": True, "returncode": 0})
        monkeypatch.setattr(runtime_module, "get_mihomo_container_status", lambda: {"ok": True})
        monkeypatch.setattr(runtime_module, "wait_for_mihomo_controller", lambda **_kwargs: {"ok": True})
        monkeypatch.setattr(runtime_module, "get_mihomo_runtime_incarnation", lambda **_kwargs: "fixed-runtime-proof")

    seed_native_binding(monkeypatch, tmp_path, manifest)
    core_proof = xray_subscription_service._collect_generation_admission_core_native_proof()
    assert core_proof["ok"] is True, core_proof
    workflow = _update_fixed_workflow(
        fixed["pending_revision"], phase="core_verified",
        mihomo_generation_mode="unchanged",
        core_apply_id=core_proof["apply_id"], core_manifest_hash=core_proof["manifest_hash"],
        core_enforcement_level=core_proof["enforcement_level"], core_live_mode=core_proof["live_global_mode"],
    )
    assert workflow is not None
    route = get_routing_global_state(expire_ttl=False)
    snapshot = _fixed_xray_routing_projection(route)
    token = _capture_fixed_apply_context(route)
    assert token is not None

    def candidate_bytes(marker: str) -> bytes:
        config = mihomo_config.build_mihomo_config(route, xray_handoff_assignments=[])
        return (yaml.safe_dump(config, sort_keys=False) + f"\n# {marker}\n").encode()

    with db_session() as connection:
        _load_row(connection)
    checkpoint = tmp_path / "generation-checkpoint.json"
    checkpoint.write_text(json.dumps({
        "selection_revision": selection_revision,
        "fixed_workflow_revision": fixed["pending_revision"],
        "fixed_origin_selection_revision": selection_revision,
        "fixed_routing_snapshot": snapshot,
        "selection_operation_id": "fixed-xray-operation",
    }), encoding="utf-8")
    applied = []
    for label in ("transition", "final"):
        staged = tmp_path / f"{label}.yaml"
        payload = candidate_bytes(label)
        staged.write_bytes(payload)
        fingerprint = mihomo_reconcile_fingerprint.current_mihomo_input_fingerprint(snapshot)
        with xray_writer_guard(timeout_seconds=5.0):
            result = xray_subscription_service._apply_staged_mihomo_candidate(
                str(staged), hashlib.sha256(payload).hexdigest(),
                candidate_input_fingerprint={"hash": fingerprint["hash"]},
                fixed_routing_snapshot=snapshot,
                fixed_workflow_revision=fixed["pending_revision"],
                fixed_origin_selection_revision=selection_revision,
                expected_selection_revision=(selection_revision if not applied else applied[-1]),
            )
        assert result["ok"] is True, result
        assert type(result.get("selection_revision")) is int
        _record_xray_generation_selection_revision(checkpoint, result["selection_revision"])
        applied.append(result["selection_revision"])
        with db_session() as connection:
            assert read_selection_revision(connection) == result["selection_revision"]
        assert runtime_state["vpn-global"] == runtime_name

    callback = _fixed_xray_generation_callback(
        server_id=server_id, mihomo_target=runtime_name,
        fixed_until=str(route["fixed_server_until"]), token=token,
    )
    receipt = callback(operation_id="fixed-xray-operation", expected_selection_revision=applied[-1])
    assert receipt["ok"] is True, receipt
    assert receipt["selection_revision"] == applied[-1]
    saved_checkpoint = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved_checkpoint["selection_revision"] == applied[-1]
    with db_session() as connection:
        pending = _load_row(connection)
    assert pending["workflow"]["xray_generation_operation_id"] == "fixed-xray-operation"
    assert pending["workflow"]["selection_revision"] == applied[-1]

    # A subsequent normal fixed generation has no pending fixed workflow. It
    # must reuse its captured route/Core proof and preserve the selector
    # revision across both candidate effects.
    from fwrouter_api.services.xray_vpn_auto_pending import _complete_revision_in_connection

    with db_session() as connection:
        assert _complete_revision_in_connection(connection, fixed["pending_revision"])
    ordinary_context, ordinary_error = xray_subscription_service._capture_ordinary_fixed_xray_context()
    assert ordinary_error is None
    assert ordinary_context is not None
    ordinary_context["source_fingerprint"] = xray_subscription_service._generation_source_fingerprint()
    ordinary_revision = ordinary_context["selection_snapshot"]["selection_revision"]
    assert ordinary_revision == applied[-1]

    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    stale_candidate = tmp_path / "ordinary-fixed-stale-candidate.yaml"
    with db_session() as connection:
        assert advance_selection_revision(connection, expected_revision=ordinary_revision) == ordinary_revision + 1
    stale_result = xray_subscription_service._apply_staged_mihomo_candidate(
        str(stale_candidate), "a" * 64,
        candidate_input_fingerprint={"hash": "b" * 64},
        fixed_routing_snapshot=snapshot,
        expected_selection_revision=ordinary_revision,
        ordinary_fixed_context=ordinary_context,
    )
    assert stale_result["ok"] is False
    assert stale_result["error_code"] == "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"
    assert stale_candidate.exists() is False

    ordinary_context, ordinary_error = xray_subscription_service._capture_ordinary_fixed_xray_context()
    assert ordinary_error is None and ordinary_context is not None
    ordinary_context["source_fingerprint"] = xray_subscription_service._generation_source_fingerprint()
    ordinary_revision = ordinary_context["selection_snapshot"]["selection_revision"]
    with db_session() as connection:
        connection.execute("UPDATE modules SET apply_state='failed' WHERE module_name='core'")
    core_drift_result = xray_subscription_service._apply_staged_mihomo_candidate(
        str(stale_candidate), "a" * 64,
        candidate_input_fingerprint={"hash": "b" * 64},
        fixed_routing_snapshot=snapshot,
        expected_selection_revision=ordinary_revision,
        ordinary_fixed_context=ordinary_context,
    )
    assert core_drift_result["ok"] is False
    assert core_drift_result["error_code"] == "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"
    assert stale_candidate.exists() is False
    with db_session() as connection:
        connection.execute("UPDATE modules SET apply_state='clean' WHERE module_name='core'")

    ordinary_context, ordinary_error = xray_subscription_service._capture_ordinary_fixed_xray_context()
    assert ordinary_error is None and ordinary_context is not None
    ordinary_context["source_fingerprint"] = xray_subscription_service._generation_source_fingerprint()
    ordinary_revision = ordinary_context["selection_snapshot"]["selection_revision"]

    ordinary_applied = []
    for label in ("ordinary-transition", "ordinary-final"):
        staged = tmp_path / f"{label}.yaml"
        payload = candidate_bytes(label)
        staged.write_bytes(payload)
        fingerprint = mihomo_reconcile_fingerprint.current_mihomo_input_fingerprint(snapshot)
        with xray_writer_guard(timeout_seconds=5.0):
            result = xray_subscription_service._apply_staged_mihomo_candidate(
                str(staged), hashlib.sha256(payload).hexdigest(),
                candidate_input_fingerprint={"hash": fingerprint["hash"]},
                fixed_routing_snapshot=snapshot,
                expected_selection_revision=ordinary_revision,
                ordinary_fixed_context=ordinary_context,
            )
        assert result["ok"] is True, result
        assert result["selection_revision"] == ordinary_revision
        ordinary_applied.append(result["selection_revision"])
        with db_session() as connection:
            assert read_selection_revision(connection) == ordinary_revision
        assert runtime_state["vpn-global"] == runtime_name
    assert ordinary_applied == [ordinary_revision, ordinary_revision]

    # The finalizer must re-prove the ordinary fixed Core owner after staged
    # Mihomo effects and before its durable receipt/publication boundaries.
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    xray_config_path = tmp_path / "ordinary-fixed-xray.json"
    xray_config_path.write_text("ordinary-fixed-xray-candidate", encoding="utf-8")
    xray_config_sha = hashlib.sha256(xray_config_path.read_bytes()).hexdigest()
    active_mihomo_sha = hashlib.sha256(active_path.read_bytes()).hexdigest()
    core_runtime_fingerprint = ordinary_context["core_runtime_fingerprint"]
    core_proof_snapshot = ordinary_context["core_proof"]
    source_snapshot = xray_subscription_service._generation_source_fingerprint()

    class FinalizerAdapter:
        config_path = xray_config_path

        @staticmethod
        def get_runtime_incarnation():
            return "ordinary-fixed-xray-runtime"

        @staticmethod
        def get_runtime_config_sha256():
            return xray_config_sha

        @staticmethod
        def list_loaded_client_identities():
            return []

    def set_core_drift() -> None:
        with db_session() as connection:
            connection.execute("UPDATE modules SET apply_state='failed' WHERE module_name='core'")

    def restore_core_clean() -> None:
        with db_session() as connection:
            connection.execute("UPDATE modules SET apply_state='clean' WHERE module_name='core'")

    for boundary in ("receipt", "checkpoint_cleanup"):
        generation_id = f"ordinary-fixed-finalize-{boundary}"
        finalize_checkpoint = tmp_path / f"{generation_id}.json"
        finalize_checkpoint.write_text(json.dumps({
            "generation_id": generation_id,
            "phase": "selection_verified",
            "selection_verification_required": True,
            "selection_revision": ordinary_revision,
            "mihomo_runtime_incarnation": "fixed-runtime-proof",
            "xray_runtime_incarnation_after": "ordinary-fixed-xray-runtime",
            "derived_source_fingerprint": source_snapshot,
            "fixed_routing_snapshot": ordinary_context["routing_snapshot"],
            "auto_selection_after": ordinary_context["selection_snapshot"],
            "ordinary_fixed_core_proof": core_proof_snapshot,
            "ordinary_fixed_core_runtime_fingerprint": core_runtime_fingerprint,
            "subscription_snapshots": {},
            "staged_generation": {
                "mihomo_final_sha256": active_mihomo_sha,
                "xray_candidate_sha256": xray_config_sha,
                "native_validation": {"xray": {"expected_client_identities": []}},
            },
        }), encoding="utf-8")
        pending_publication = {
            "checkpoint_path": str(finalize_checkpoint),
            "adapter": FinalizerAdapter(),
            "subscription_nodes": [],
            "affected_profile_tokens": [],
            "materialize": True,
            "promote_public_profile": True,
            "inventory_admission": object() if boundary == "checkpoint_cleanup" else None,
            "result_values": {
                "applied_transition": {"ok": True},
                "applied_xray": SimpleNamespace(details={"ok": True}),
                "applied_final_mihomo": {"ok": True},
                "desired_nodes": [], "created": [], "deleted": [], "recreated": [],
                "reconcile_details": {}, "materialize_result": {"ok": True},
                "staged_generation": {
                    "xray_candidate_sha256": xray_config_sha,
                    "native_validation": {"xray": {"expected_client_identities": []}},
                },
            },
        }

        profile_promotions = []
        monkeypatch.setattr(
            xray_subscription_service, "promote_runtime_verified_subscription_nodes",
            lambda *_args, **_kwargs: profile_promotions.append(True) or {
                "profiles_count": 1, "nodes_count": 0,
            },
        )
        if boundary == "checkpoint_cleanup":
            from fwrouter_api.services import subscription as subscription_service

            def promote_inventory(_admission):
                set_core_drift()
                return {"ok": True}

            monkeypatch.setattr(
                subscription_service, "_promote_subscription_inventory_generation", promote_inventory,
            )
            monkeypatch.setattr(
                xray_subscription_service, "_publish_xray_generation_mihomo_udp_receipt",
                lambda **_kwargs: True,
            )
        else:
            from fwrouter_api.services import mihomo_reconcile, mihomo_reconcile_fingerprint

            receipt_writes = []
            monkeypatch.setattr(
                mihomo_reconcile_fingerprint, "current_mihomo_input_fingerprint",
                lambda *_args, **_kwargs: {"hash": "ordinary-fixed-input"},
            )

            def native_proof_with_core_drift():
                set_core_drift()
                return {
                    "ok": True,
                    "native_top_level_rules_match": True,
                    "selector_membership_matches": True,
                    "guarded_rules_match": True,
                }

            monkeypatch.setattr(
                mihomo_reconcile, "_native_udp_policy_proof", native_proof_with_core_drift,
            )
            monkeypatch.setattr(
                mihomo_reconcile_fingerprint, "write_mihomo_reconcile_fingerprint_state",
                lambda **kwargs: receipt_writes.append(kwargs) or True,
            )
        with xray_writer_guard(timeout_seconds=5.0):
            result = xray_subscription_service._finalize_xray_profile_publication(
                pending_publication,
                {"ok": True, "operation_id": generation_id, "selection_revision": ordinary_revision},
            )
        assert result["ok"] is False, (boundary, result)
        assert result["status"] == "pending", (boundary, result)
        assert result["runtime_verified"] is False, (boundary, result)
        assert "last_good_retained" not in result, (boundary, result)
        assert "staged_publication_receipt" not in result
        assert finalize_checkpoint.exists(), boundary
        if boundary == "receipt":
            assert receipt_writes == []
            assert profile_promotions == []
        else:
            # The test promoter is a no-write boundary double; stale Core
            # proof must retain the owner checkpoint before it is unlinked.
            assert len(profile_promotions) == 1
        restore_core_clean()


@pytest.mark.parametrize("stale_case", ["expired_ttl", "foreign_revision", "new_auto_selection"])
def test_fixed_staged_effect_refuses_expiry_or_later_selection_without_writes(
    monkeypatch, tmp_path: Path, stale_case: str,
) -> None:
    from fwrouter_api.services import xray_subscription_service
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision
    from fwrouter_api.services.xray_subscription_service import _fixed_xray_routing_projection

    server_id = f"fixed-stale-effect-{stale_case}"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    fixed = set_global_fixed_server(server_id, requested_by="pytest")
    assert fixed["ok"] is True
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET applied_fixed_server_id=?, apply_state='clean' WHERE id=1",
            (server_id,),
        )
        initial_revision = read_selection_revision(connection)
        if stale_case == "expired_ttl":
            connection.execute(
                "UPDATE routing_global_state SET fixed_server_until='2000-01-01 00:00:00' WHERE id=1",
            )
        elif stale_case == "new_auto_selection":
            next_id = f"{server_id}-auto"
            connection.execute(
                "INSERT INTO servers(server_id, server_name, provider_name, inventory_state, raw_json) "
                "VALUES (?, ?, 'fixed-mode-source-test', 'active', ?)",
                (next_id, f"Runtime {next_id}", json.dumps({"name": f"Runtime {next_id}", "type": "socks5"})),
            )
            connection.execute(
                "INSERT INTO server_preferences(server_id, vpn_auto, vpn_auto_priority, global_list) "
                "VALUES (?, 1, 0, 1)", (next_id,),
            )
            connection.execute(
                "UPDATE routing_global_state SET active_auto_server_id=? WHERE id=1", (next_id,),
            )
            assert advance_selection_revision(connection, expected_revision=initial_revision) == initial_revision + 1
        elif stale_case == "foreign_revision":
            assert advance_selection_revision(connection, expected_revision=initial_revision) == initial_revision + 1
        route = dict(connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone())
        pending_revision = fixed["pending_revision"]

    snapshot = _fixed_xray_routing_projection(route)
    candidate = tmp_path / "must-not-be-copied.yaml"
    result = xray_subscription_service._apply_staged_mihomo_candidate(
        str(candidate), "a" * 64,
        candidate_input_fingerprint={"hash": "b" * 64},
        fixed_routing_snapshot=snapshot,
        fixed_workflow_revision=pending_revision,
        fixed_origin_selection_revision=initial_revision,
        expected_selection_revision=initial_revision,
    )

    assert result["ok"] is False
    assert result["error_code"] == "FIXED_XRAY_ROUTING_SNAPSHOT_STALE"
    assert candidate.exists() is False
    with db_session() as connection:
        from fwrouter_api.services.xray_vpn_auto_pending import _load_row

        pending = _load_row(connection)
        assert pending["pending"] is True
        assert pending["revision"] == pending_revision
        assert pending["workflow"]["phase"] == "intent"


def test_fixed_checkpoint_restore_stays_pending_without_qualified_preimage(
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services.xray_subscription_service import _restore_xray_generation_checkpoint

    checkpoint = tmp_path / "fixed-generation-checkpoint.json"
    original = json.dumps({
        "fixed_workflow_revision": 7,
        "fixed_origin_selection_revision": 4,
        "selection_revision": 5,
        "phase": "transition_applied",
    })
    checkpoint.write_text(original, encoding="utf-8")
    adapter = SimpleNamespace()

    result = _restore_xray_generation_checkpoint(adapter, checkpoint)

    assert result == {
        "ok": False,
        "status": "pending",
        "runtime_verified": False,
        "recovered": "fixed_generation_recovery_unproven",
        "reason": "fixed_generation_preimage_not_authorized",
    }
    assert checkpoint.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("phase", "expected_phase"),
    [("core_verified", "core_verified"), ("xray_verified", "xray_verified"), ("unknown_phase", None)],
)
def test_fixed_context_preserves_only_known_unchanged_generation_phases(
    monkeypatch, tmp_path: Path, phase: str, expected_phase: str | None,
) -> None:
    from fwrouter_api.services import core_intent, mihomo_config_paths, mihomo_reconcile, mihomo_runtime
    from fwrouter_api.services.server_global_selection import (
        _capture_fixed_apply_context, _update_fixed_workflow,
    )

    server_id = f"fixed-phase-context-{phase}"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    fixed = set_global_fixed_server(server_id, requested_by="pytest")
    active_config = tmp_path / "active-mihomo.yaml"
    active_config.write_text("fixed: unchanged\n", encoding="utf-8")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: active_config)
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "phase-runtime")
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(
        mihomo_reconcile, "current_mihomo_input_fingerprint",
        lambda _routing: {"hash": "a" * 64},
    )
    assert _update_fixed_workflow(
        fixed["pending_revision"],
        phase=phase,
        selection_revision=fixed["selection_revision"],
        server_id=server_id,
        fixed_until=fixed["routing"]["fixed_server_until"],
        mihomo_generation_mode="unchanged",
    ) is not None

    token = _capture_fixed_apply_context(fixed["routing"])
    if expected_phase is None:
        assert token is None
    else:
        assert token is not None
        assert token["fixed_workflow_phase"] == expected_phase


@pytest.mark.parametrize("receipt_case", ["missing", "wrong_operation"])
def test_fixed_apply_rejects_missing_or_mismatched_generation_receipt(
    monkeypatch, receipt_case: str,
) -> None:
    server_id = f"fixed-bad-receipt-{receipt_case}"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    from fwrouter_api.adapters import mihomo as mihomo_adapter_module
    from fwrouter_api.services import core_intent, mihomo_runtime, server_global_selection

    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "bad-receipt-runtime")
    native_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mihomo_adapter_module,
        "DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "REJECT",
            apply_server_to_selector=lambda selector, target: native_calls.append((selector, target)),
        ),
    )

    def invalid_receipt(routing, *, token, job_id):
        del routing, token
        operation_id = "actual-operation"
        return {
            "ok": True,
            "operation_id": operation_id,
            "job_id": job_id,
            "reentry_generation_fence": None if receipt_case == "missing" else {
                "schema": "mihomo-reentry-generation-fence/v1",
                "operation_id": "different-operation",
                "job_id": job_id,
                "before_revision": 1,
                "selection_revision": 1,
                "runtime_incarnation": "bad-receipt-runtime",
                "active_config_hash": "0" * 64,
                "native_proof_verified": True,
                "publication_verified": True,
                "unchanged_config": True,
            },
        }

    monkeypatch.setattr(server_global_selection, "_materialize_fixed_server_generation", invalid_receipt)
    result = apply_global_fixed_server(server_id, requested_by="pytest")

    assert result["ok"] is False
    assert result["error_code"] == "MIHOMO_RECONCILE_FAILED"
    assert result["mihomo_reconcile"]["error_code"] == "MIHOMO_GENERATION_RECEIPT_INVALID"
    assert native_calls == []
    assert get_routing_global_state(expire_ttl=False)["apply_state"] == "pending"


@pytest.mark.parametrize("rejection", [
    "foreign_job", "operation", "callback_revision", "before_revision", "after_revision",
    "invalid_hash", "unchanged", "missing_flag", "checkpoint", "recovery",
])
def test_fixed_generation_reservation_receipt_and_resume_use_existing_sqlite_owner(
    monkeypatch, tmp_path: Path, rejection: str,
) -> None:
    """Exercise the real R -> R+1 handoff and durable receipt in isolated SQLite."""
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import core_intent, mihomo_config_paths, mihomo_runtime, server_global_selection
    from fwrouter_api.services.mihomo_reconcile import _write_fixed_generation_checkpoint
    from fwrouter_api.services.xray_vpn_auto_pending import (
        _load_row, get_xray_vpn_auto_pending_state, pending_fixed_workflow_state,
    )

    server_id = "fixed-reservation-rebind"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    base_config = tmp_path / "mihomo.yaml"
    base_config.write_text("before: fixed\n", encoding="utf-8")
    runtime_incarnation = {"value": "reservation-runtime"}
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: runtime_incarnation["value"])
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(base_config))
    monkeypatch.setattr(mihomo_config_service, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config_status.mihomo_runtime_fixed_target_materialized",
        lambda _routing, **_kwargs: {
            "ok": True,
            "fixed_runtime_target": "Runtime fixed-reservation-rebind",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_reconcile.current_mihomo_input_fingerprint",
        lambda _routing: {"hash": "a" * 64},
    )

    desired = set_global_fixed_server(server_id, requested_by="pytest")
    token = server_global_selection._capture_fixed_apply_context(desired["routing"])
    assert desired["ok"] is True and token is not None
    source_revision = int(token["selection_revision"])
    operation_id = "8ab7f539-32af-4cf9-acf3-b75d48b43b7d"
    candidate_bytes = b"after: fixed\n"
    candidate_hash = hashlib.sha256(candidate_bytes).hexdigest()
    checkpoint = _write_fixed_generation_checkpoint(operation_id, base_config.read_bytes())
    assert checkpoint is not None
    reservation = {
        "schema": "mihomo-fixed-generation-reservation/v1",
        "operation_id": operation_id,
        "job_id": "fixed-reconcile-test",
        "before_revision": source_revision,
        "selection_revision": source_revision + 1,
        "input_fingerprint_hash": "a" * 64,
        "candidate_config_hash": candidate_hash,
        "before_active_config_hash": hashlib.sha256(base_config.read_bytes()).hexdigest(),
        "before_runtime_incarnation": "reservation-runtime",
        "checkpoint_ref": checkpoint,
    }
    reserve, publish = server_global_selection._fixed_generation_callbacks(desired["routing"], token)
    with xray_writer_guard(timeout_seconds=5):
        reserved = reserve(
            mode="reserve", reservation=reservation,
            expected_selection_revision=source_revision,
        )
        assert reserved == {
            "ok": True, "before_revision": source_revision,
            "selection_revision": source_revision + 1,
        }
        with db_session() as connection:
            marker = _load_row(connection)
        assert marker["workflow"]["phase"] == "mihomo_reserved"
        assert marker["workflow"]["mihomo_generation_reservation"] == reservation

        resumed_reservation_token = server_global_selection._capture_fixed_apply_context(desired["routing"])
        assert resumed_reservation_token is not None
        assert resumed_reservation_token["source_selection_revision"] == source_revision
        resume_reservation, _resume_publish = server_global_selection._fixed_generation_callbacks(
            desired["routing"], resumed_reservation_token,
        )
        if rejection == "operation":
            assert resume_reservation(
                mode="validate", operation_id="foreign-operation",
                expected_selection_revision=source_revision + 1,
                reservation=reservation, candidate_config_hash=candidate_hash,
                input_fingerprint_hash="a" * 64, active_config_hash=reservation["before_active_config_hash"],
                runtime_incarnation="reservation-runtime",
            ) == {"ok": False}
        validation = resume_reservation(
            mode="validate",
            operation_id=operation_id,
            expected_selection_revision=source_revision + 1,
            reservation=reservation,
            candidate_config_hash=candidate_hash,
            input_fingerprint_hash="a" * 64,
            active_config_hash=reservation["before_active_config_hash"],
            runtime_incarnation="reservation-runtime",
        )
        assert validation["ok"] is True, validation

        materialization = server_global_selection._fixed_materialization_callback(desired["routing"], token)(
            operation_id=operation_id,
            expected_selection_revision=source_revision + 1,
        )
        assert materialization["ok"] is True
        base_config.write_bytes(candidate_bytes)
        runtime_incarnation["value"] = "reservation-runtime-after"
        receipt = {
            "schema": "mihomo-fixed-generation-receipt/v1",
            "operation_id": operation_id,
            "job_id": "fixed-reconcile-test",
            "before_revision": source_revision,
            "selection_revision": source_revision + 1,
            "input_fingerprint_hash": "a" * 64,
            "candidate_config_hash": candidate_hash,
            "active_config_hash": candidate_hash,
            "runtime_incarnation": runtime_incarnation["value"],
            "native_udp_policy_verified": True,
            "native_top_level_rules_match": True,
            "native_selector_membership_matches": True,
            "guarded_rules_match": True,
            "publication_verified": True,
            "unchanged_config": False,
        }
        invalid = dict(receipt)
        revision = source_revision + 1
        if rejection == "foreign_job":
            invalid["job_id"] = "foreign-job"
        elif rejection == "operation":
            invalid["operation_id"] = "foreign-operation"
        elif rejection == "callback_revision":
            revision = float(revision)
        elif rejection == "before_revision":
            invalid["before_revision"] = float(source_revision)
        elif rejection == "after_revision":
            invalid["selection_revision"] = float(revision)
        elif rejection == "invalid_hash":
            invalid["active_config_hash"] = []
        elif rejection == "unchanged":
            invalid["unchanged_config"] = True
        elif rejection == "missing_flag":
            del invalid["unchanged_config"]
        elif rejection == "recovery":
            _, publish = server_global_selection._fixed_generation_callbacks(
                desired["routing"], resumed_reservation_token, expected_job_id="recovery-job",
            )
            receipt["job_id"] = "recovery-job"
        with monkeypatch.context() as scoped:
            if rejection == "checkpoint":
                scoped.setattr(
                    "fwrouter_api.services.mihomo_reconcile._fixed_generation_checkpoint_matches",
                    lambda *_: False,
                )
            assert publish(
                operation_id=operation_id, expected_selection_revision=revision, receipt=invalid,
            ) == {"ok": False}
        with db_session() as connection:
            assert _load_row(connection) == marker
            assert read_selection_revision(connection) == source_revision + 1
        assert token["fixed_workflow_phase"] == resumed_reservation_token["fixed_workflow_phase"] == "mihomo_reserved"
        assert "mihomo_generation_receipt" not in token
        assert "mihomo_generation_receipt" not in resumed_reservation_token
        assert publish(
            operation_id=operation_id,
            expected_selection_revision=source_revision + 1,
            receipt=receipt,
        ) == {"ok": True}

    resumed_token = server_global_selection._capture_fixed_apply_context(desired["routing"])
    assert resumed_token is not None
    assert resumed_token["selection_revision"] == source_revision + 1
    assert resumed_token["source_selection_revision"] == source_revision
    assert resumed_token["fixed_workflow_phase"] == "mihomo_generation_verified"
    assert resumed_token["mihomo_generation_receipt"] == receipt
    assert "mihomo_generation_reservation" not in get_xray_vpn_auto_pending_state()["workflow"]
    assert pending_fixed_workflow_state()["mihomo_generation_reservation"] == reservation
    receipt_resume_reservation, _ = server_global_selection._fixed_generation_callbacks(
        desired["routing"], resumed_token,
    )
    with xray_writer_guard(timeout_seconds=5):
        assert receipt_resume_reservation(
            mode="validate",
            operation_id=operation_id,
            expected_selection_revision=source_revision + 1,
            reservation=reservation,
            candidate_config_hash=candidate_hash,
            input_fingerprint_hash="a" * 64,
            active_config_hash=candidate_hash,
            runtime_incarnation="reservation-runtime-after",
        ) == {"ok": False}

    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_reconcile_fingerprint.mihomo_udp_policy_receipt_matches",
        lambda: True,
    )
    resumed = server_global_selection._materialize_fixed_server_generation(
        desired["routing"], token=resumed_token, job_id="fixed-reconcile-resume",
    )
    assert resumed["ok"] is True
    assert resumed["operation_id"] == operation_id
    assert resumed["reentry_generation_fence"]["selection_revision"] == source_revision + 1


def test_fixed_generation_foreign_checkpoint_cannot_reserve_or_advance_revision(monkeypatch) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import core_intent, mihomo_runtime, server_global_selection
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    server_id = "fixed-reservation-rollback"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "reservation-runtime")
    desired = set_global_fixed_server(server_id, requested_by="pytest")
    token = server_global_selection._capture_fixed_apply_context(desired["routing"])
    assert token is not None
    source_revision = token["selection_revision"]
    reservation = {
        "schema": "mihomo-fixed-generation-reservation/v1",
        "operation_id": "8ab7f539-32af-4cf9-acf3-b75d48b43b7d",
        "before_revision": source_revision,
        "selection_revision": source_revision + 1,
        "candidate_config_hash": "b" * 64,
        "input_fingerprint_hash": token["input_hash"],
        "before_active_config_hash": token["active_config_hash"],
        "before_runtime_incarnation": token["runtime_incarnation"],
        "checkpoint_ref": {"path": "/foreign/checkpoint", "sha256": "c" * 64, "size": 1},
    }
    reserve, _publish = server_global_selection._fixed_generation_callbacks(desired["routing"], token)
    with xray_writer_guard(timeout_seconds=5):
        result = reserve(
            mode="reserve", reservation=reservation,
            expected_selection_revision=source_revision,
        )
    with db_session() as connection:
        assert read_selection_revision(connection) == source_revision
        marker = _load_row(connection)
    assert result == {"ok": False}
    assert marker["workflow"]["phase"] == "intent"


def test_fixed_generation_checkpoint_accepts_generated_config_above_base_input_limit(
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services import mihomo_config, mihomo_reconcile
    from fwrouter_api.services.mihomo_config_paths import MAX_BASE_CONFIG_BYTES

    monkeypatch.setattr(mihomo_config, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    accepted_id = "8ab7f539-32af-4cf9-acf3-b75d48b43b7d"
    payload = b"x" * (MAX_BASE_CONFIG_BYTES + 1024 * 1024)
    reference = mihomo_reconcile._write_fixed_generation_checkpoint(accepted_id, payload)

    assert reference is not None
    assert reference["size"] == len(payload)
    assert mihomo_reconcile._fixed_generation_checkpoint_matches(accepted_id, reference)


def _fixed_reservation_fixture(monkeypatch, tmp_path, *, foreign_bytes=False):
    from fwrouter_api.services import core_intent, mihomo_config_paths, mihomo_runtime, server_global_selection
    from fwrouter_api.services.mihomo_reconcile import _write_fixed_generation_checkpoint

    server_id = "fixed-reservation-cas-rollback"
    _seed_server(server_id, vpn_auto=False, global_list=False)
    base_config = tmp_path / "mihomo.yaml"
    base_config.write_bytes(b"before\n")
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "reservation-runtime")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(base_config))
    monkeypatch.setattr(mihomo_config_service, "_resolved_last_good_mihomo_dir", lambda: tmp_path / "last-good")
    desired = set_global_fixed_server(server_id, requested_by="pytest")
    token = server_global_selection._capture_fixed_apply_context(desired["routing"])
    assert token is not None
    source_revision = token["selection_revision"]
    operation_id = "8ab7f539-32af-4cf9-acf3-b75d48b43b7d"
    checkpoint = _write_fixed_generation_checkpoint(
        operation_id, b"other config" if foreign_bytes else base_config.read_bytes(),
    )
    assert checkpoint is not None
    reservation = {
        "schema": "mihomo-fixed-generation-reservation/v1",
        "operation_id": operation_id,
        "before_revision": source_revision,
        "selection_revision": source_revision + 1,
        "candidate_config_hash": "b" * 64,
        "input_fingerprint_hash": token["input_hash"],
        "before_active_config_hash": token["active_config_hash"],
        "before_runtime_incarnation": token["runtime_incarnation"],
        "checkpoint_ref": checkpoint,
    }
    return desired["routing"], token, reservation


@pytest.mark.parametrize("case", ["other_checkpoint", "stale_input", "bad_candidate", "wrong_schema", "revision"])
def test_fixed_reservation_rejects_mismatched_inputs_before_advancing(monkeypatch, tmp_path, case):
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import server_global_selection as selection
    from fwrouter_api.services.mihomo_reconcile import _fixed_generation_checkpoint_matches
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    routing, token, reservation = _fixed_reservation_fixture(
        monkeypatch, tmp_path, foreign_bytes=case == "other_checkpoint",
    )
    assert _fixed_generation_checkpoint_matches(reservation["operation_id"], reservation["checkpoint_ref"])
    if case == "stale_input":
        reservation["input_fingerprint_hash"] = "0" * 64
        assert reservation["input_fingerprint_hash"] != token["input_hash"]
    elif case == "bad_candidate":
        reservation["candidate_config_hash"] = "z" * 64
    elif case == "wrong_schema":
        reservation["schema"] = "unexpected"
    elif case == "revision":
        reservation["selection_revision"] += 1
    with db_session() as connection:
        before = _load_row(connection)
    reserve, _ = selection._fixed_generation_callbacks(routing, token)
    with xray_writer_guard(timeout_seconds=5):
        assert reserve(
            mode="reserve", reservation=reservation, expected_selection_revision=token["selection_revision"],
        ) == {"ok": False}
    with db_session() as connection:
        assert _load_row(connection) == before
        assert read_selection_revision(connection) == reservation["before_revision"]
    assert "mihomo_generation_reservation" not in token


@pytest.mark.parametrize("case", ["missing_checkpoint", "altered_checkpoint", "wrong_preimage"])
def test_fixed_reservation_revalidates_saved_checkpoint_on_resume(monkeypatch, tmp_path, case):
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import server_global_selection as selection
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row, _save

    routing, token, reservation = _fixed_reservation_fixture(monkeypatch, tmp_path)
    reserve, _ = selection._fixed_generation_callbacks(routing, token)
    with xray_writer_guard(timeout_seconds=5):
        assert reserve(
            mode="reserve", reservation=reservation, expected_selection_revision=token["selection_revision"],
        )["ok"]
    assert selection._capture_fixed_apply_context(routing) is not None
    checkpoint = Path(reservation["checkpoint_ref"]["path"])
    assert checkpoint.resolve().is_relative_to(tmp_path.resolve())
    if case == "missing_checkpoint":
        checkpoint.unlink()
    elif case == "altered_checkpoint":
        checkpoint.write_bytes(b"altered")
    else:
        with db_session() as connection:
            marker = _load_row(connection)
            marker["workflow"]["mihomo_generation_reservation"]["before_active_config_hash"] = "f" * 64
            _save(connection, marker)
    with db_session() as connection:
        before = _load_row(connection)
    assert selection._capture_fixed_apply_context(routing) is None
    with db_session() as connection:
        assert _load_row(connection) == before
        assert read_selection_revision(connection) == reservation["selection_revision"]


def test_fixed_resume_rejects_inconsistent_generation_phases(monkeypatch, tmp_path):
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import server_global_selection as selection
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row, _save

    routing, token, reservation = _fixed_reservation_fixture(monkeypatch, tmp_path)

    def rejected(marker, **changes):
        snapshot = {**marker, "workflow": {**marker["workflow"], **changes}}
        with db_session() as connection:
            _save(connection, snapshot)
            before = _load_row(connection)
            revision = read_selection_revision(connection)
        assert selection._capture_fixed_apply_context(routing) is None, changes
        with db_session() as connection:
            assert _load_row(connection) == before
            assert read_selection_revision(connection) == revision

    with db_session() as connection:
        intent = _load_row(connection)
    rejected(intent, mihomo_generation_reservation={})
    rejected(intent, mihomo_generation_receipt={})
    rejected(intent, mihomo_generation_mode="unchanged")
    rejected(intent, selection_revision=float(token["selection_revision"]))
    with db_session() as connection:
        _save(connection, intent)
    reserve, _ = selection._fixed_generation_callbacks(routing, token)
    with xray_writer_guard(timeout_seconds=5):
        assert reserve(
            mode="reserve", reservation=reservation, expected_selection_revision=token["selection_revision"],
        )["ok"]
    with db_session() as connection:
        reserved = _load_row(connection)
    rejected(reserved, mihomo_generation_receipt={})
    rejected(reserved, mihomo_generation_mode="unchanged")
    stale = dict(reservation, before_revision=reservation["before_revision"] - 1,
                 selection_revision=reservation["selection_revision"] - 1)
    rejected(reserved, mihomo_generation_reservation=stale)
    unchanged = dict(phase="mihomo_verified", mihomo_generation_mode="unchanged")
    rejected(intent, **unchanged, selection_revision=token["selection_revision"], mihomo_generation_receipt={})
    rejected(intent, **unchanged, selection_revision=token["selection_revision"], mihomo_generation_reservation=[])


def test_fixed_generation_pending_cas_failure_rolls_back_selection_reservation(
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services import server_global_selection, xray_vpn_auto_pending
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    routing, token, reservation = _fixed_reservation_fixture(monkeypatch, tmp_path)
    source_revision = token["selection_revision"]
    attempts = []

    def refuse_save(*args, **kwargs):
        attempts.append(True)
        return False

    monkeypatch.setattr(xray_vpn_auto_pending, "_save_if_revision", refuse_save)
    reserve, _publish = server_global_selection._fixed_generation_callbacks(routing, token)
    with xray_writer_guard(timeout_seconds=5):
        result = reserve(
            mode="reserve", reservation=reservation,
            expected_selection_revision=source_revision,
        )
    with db_session() as connection:
        assert read_selection_revision(connection) == source_revision
        marker = _load_row(connection)
    assert attempts == [True]
    assert result == {"ok": False}
    assert marker["workflow"]["phase"] == "intent"


def test_malformed_fixed_ttl_is_rejected_by_proof_token_and_restore(monkeypatch) -> None:
    _seed_server("fixed-malformed-ttl", vpn_auto=False, global_list=False)
    selected = set_global_fixed_server("fixed-malformed-ttl", requested_by="pytest")
    assert selected["ok"] is True
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state
               SET applied_fixed_server_id=desired_fixed_server_id,
                   fixed_server_until='garbage', apply_state='clean'
               WHERE id=1"""
        )
        revision = read_selection_revision(connection)
        from fwrouter_api.services.core_intent import read_core_intent_revision

        core_revision = read_core_intent_revision(connection)
        core_row = connection.execute(
            "SELECT desired_state, lifecycle_mode, apply_state FROM modules WHERE module_name='core'"
        ).fetchone()
        core_snapshot = tuple(str(core_row[key]) for key in (
            "desired_state", "lifecycle_mode", "apply_state",
        ))

    routing = get_routing_global_state(expire_ttl=False)
    from fwrouter_api.services.mihomo_config_status import _fixed_intent_is_clean_and_unexpired
    from fwrouter_api.services.server_global_selection import _fixed_apply_token_matches
    from fwrouter_api.services import core_intent, mihomo_runtime

    assert _fixed_intent_is_clean_and_unexpired(routing) is False
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "synthetic-incarnation")
    assert _fixed_apply_token_matches(
        server_id="fixed-malformed-ttl",
        fixed_until="garbage",
        token={
            "selection_revision": revision,
            "core_revision": core_revision,
            "core_snapshot": core_snapshot,
            "core_runtime_context": {
                "boot_id": "00000000-0000-0000-0000-000000000001",
                "network_namespace_inode": "1",
            },
            "runtime_incarnation": "synthetic-incarnation",
        },
    ) is False

    class Operations:
        def list_servers(self):
            return []

        def apply_server_to_selector(self, selector_name: str, target: str):
            pytest.fail(f"malformed fixed TTL must not write {selector_name}={target}")

    adapter = {
        "adapter_id": "synthetic-mihomo",
        "capabilities": [
            selector_service.RUNTIME_CAPABILITY_LIST_SERVERS,
            selector_service.RUNTIME_CAPABILITY_APPLY_SELECTOR,
            selector_service.RUNTIME_CAPABILITY_HEALTH,
        ],
    }
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (adapter, Operations()))
    monkeypatch.setattr(
        selector_service,
        "_runtime_health_or_error",
        lambda *_args, **_kwargs: (SimpleNamespace(runtime_state="running"), None),
    )
    result = selector_service.restore_mihomo_selector_state(
        routing=get_routing_global_state(expire_ttl=False),
    )
    assert result["ok"] is False
    assert result.get("blocked") is True
    assert result.get("skip_reason") == "fixed_routing_intent_unsettled"


@pytest.mark.parametrize("auto_commits_during_postcheck", [True, False])
def test_fixed_completion_cannot_overwrite_a_newer_auto_clear_or_native_drift(
    monkeypatch,
    tmp_path: Path,
    auto_commits_during_postcheck: bool,
) -> None:
    runtime_name = _seed_server("fixed-clear-race", vpn_auto=False, global_list=True)
    state: dict[str, str] = {"vpn-global": "vpn-auto"}
    native_put_done = Event()
    allow_fixed_apply_return = Event()
    clear_started = Event()
    clear_done = Event()
    post_check_started = Event()
    allow_post_check_finish = Event()
    thread_errors: list[BaseException] = []
    fixed_result: dict[str, Any] = {}
    clear_result: dict[str, Any] = {}

    import yaml

    from fwrouter_api.services import mihomo_config_status
    from fwrouter_api.services import mihomo_reconcile
    from fwrouter_api.services import mihomo_runtime
    from fwrouter_api.services import mihomo_config_paths
    from fwrouter_api.services import core_intent

    active_config = tmp_path / "config.yaml"
    synthetic_routing = {
        "server_mode": "fixed",
        "desired_fixed_server_id": "fixed-clear-race",
        "applied_fixed_server_id": "fixed-clear-race",
        "desired_mode": "selective",
        "applied_mode": "selective",
        "selective_default": "direct",
    }
    config = mihomo_config_service.build_mihomo_config(synthetic_routing, xray_handoff_assignments=[])
    active_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: active_config)
    monkeypatch.setattr(mihomo_config_status, "_resolved_base_config_path", lambda: active_config)
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "synthetic-incarnation")

    def fake_health():
        groups = {
            str(group.get("name")): list(group.get("proxies") or [])
            for group in config.get("proxy-groups", [])
            if isinstance(group, dict)
        }
        return SimpleNamespace(
            runtime_state="running",
            active_server_id=state["vpn-global"],
            details={"selectors": {
                "vpn_global_exists": True,
                "vpn_global_has_vpn_auto": "vpn-auto" in groups.get("vpn-global", []),
                "vpn_global_targets": groups.get("vpn-global", []),
                "vpn_auto_targets": groups.get("vpn-auto", []),
                "vpn_auto_now": "REJECT" if groups.get("vpn-auto") == ["REJECT"] else None,
                "vpn_auto_selected_target": "REJECT" if groups.get("vpn-auto") == ["REJECT"] else None,
                "vpn_global_now": state["vpn-global"],
                "vpn_global_selected_target": state["vpn-global"],
            }, "config": {"fwrouter_contours": {"transparent_vpn": {
                "transparent_tcp_ready": True,
                "transparent_udp_ready": True,
                "transparent_tcp_listener_socket_present": True,
                "transparent_udp_listener_socket_present": True,
            }}}},
        )

    monkeypatch.setattr(DEFAULT_MIHOMO_ADAPTER, "health", fake_health)
    monkeypatch.setattr(
        mihomo_config_status, "mihomo_runtime_fixed_target_materialized",
        lambda _routing, require_selected=False, **_kwargs: (
            {
                "ok": (not require_selected or state["vpn-global"] == runtime_name),
                "fixed_runtime_target": runtime_name,
                "config_membership_ok": True,
                "native_membership_ok": True,
                "logical_group_native_membership_ok": True,
                "vpn_global_now": state["vpn-global"],
                "selected_fixed_target": state["vpn-global"] == runtime_name,
            }
        ),
    )

    def synthetic_generation(
        *, routing, job_id, verification_callback,
        generation_materialization_callback=None,
        generation_reservation_callback=None,
        generation_completion_callback=None,
        **_generation_callbacks,
    ):
        nonlocal config
        from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
        from fwrouter_api.services.mihomo_reconcile import (
            _file_hash, _write_fixed_generation_checkpoint,
            current_mihomo_input_fingerprint,
        )
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        if routing.get("server_mode") == "fixed":
            assert callable(generation_materialization_callback)
            assert generation_materialization_callback is not verification_callback
        config = mihomo_config_service.build_mihomo_config(routing, xray_handoff_assignments=[])
        candidate_bytes = yaml.safe_dump(config, sort_keys=False).encode("utf-8")
        if str(routing.get("server_mode") or "auto").strip().lower() == "fixed":
            assert callable(generation_reservation_callback)
            assert callable(generation_completion_callback)
            assert xray_writer_guard_is_held()
            operation_id = "b58826ea-61e1-4cf0-8b96-5c51402cde11"
            before_bytes = active_config.read_bytes()
            checkpoint_ref = _write_fixed_generation_checkpoint(operation_id, before_bytes)
            assert checkpoint_ref is not None
            with db_session() as connection:
                before_revision = read_selection_revision(connection)
            input_hash = current_mihomo_input_fingerprint(routing)["hash"]
            reservation = {
                "schema": "mihomo-fixed-generation-reservation/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": before_revision,
                "selection_revision": before_revision + 1,
                "input_fingerprint_hash": input_hash,
                "candidate_config_hash": hashlib.sha256(candidate_bytes).hexdigest(),
                "before_active_config_hash": hashlib.sha256(before_bytes).hexdigest(),
                "before_runtime_incarnation": "synthetic-incarnation",
                "checkpoint_ref": checkpoint_ref,
            }
            reserved = generation_reservation_callback(
                mode="reserve", reservation=reservation,
                expected_selection_revision=before_revision,
            )
            assert reserved.get("ok") is True, reserved
            expected_revision = reserved["selection_revision"]
            active_config.write_bytes(candidate_bytes)
            verification = generation_materialization_callback(
                operation_id=operation_id,
                expected_selection_revision=expected_revision,
            )
            assert verification.get("ok") is True, verification
            state["vpn-global"] = "REJECT"
            native_proof = mihomo_config_status.mihomo_runtime_fixed_target_materialized(routing)
            assert native_proof.get("ok") is True, native_proof
            active_hash = _file_hash(str(active_config))
            receipt = {
                "schema": "mihomo-fixed-generation-receipt/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": before_revision,
                "selection_revision": expected_revision,
                "input_fingerprint_hash": input_hash,
                "candidate_config_hash": reservation["candidate_config_hash"],
                "active_config_hash": active_hash,
                "runtime_incarnation": "synthetic-incarnation",
                "native_udp_policy_verified": True,
                "native_top_level_rules_match": True,
                "native_selector_membership_matches": True,
                "guarded_rules_match": True,
                "publication_verified": True,
                "unchanged_config": False,
            }
            published = generation_completion_callback(
                operation_id=operation_id,
                expected_selection_revision=expected_revision,
                receipt=receipt,
            )
            assert published.get("ok") is True, published
            generation_fence = {
                "schema": "mihomo-reentry-generation-fence/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": before_revision,
                "selection_revision": expected_revision,
                "runtime_incarnation": "synthetic-incarnation",
                "active_config_hash": active_hash,
                "native_proof_verified": True,
                "publication_verified": True,
                "unchanged_config": False,
            }
        else:
            from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

            unchanged = active_config.read_bytes() == candidate_bytes
            with db_session() as connection:
                before_revision = read_selection_revision(connection)
                expected_revision = before_revision
                if not unchanged:
                    expected_revision = advance_selection_revision(connection, expected_revision=before_revision)
                    assert expected_revision == before_revision + 1
                    active_config.write_bytes(candidate_bytes)
            operation_id = "synthetic-generation"
            verification = verification_callback(
                operation_id=operation_id,
                expected_selection_revision=expected_revision,
            )
            generation_fence = {
                "schema": "mihomo-reentry-generation-fence/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": before_revision,
                "selection_revision": expected_revision,
                "runtime_incarnation": "synthetic-incarnation",
                "active_config_hash": hashlib.sha256(active_config.read_bytes()).hexdigest(),
                "native_proof_verified": True,
                "publication_verified": True,
                "unchanged_config": unchanged,
            }
        return {
            "ok": bool(verification.get("ok")),
            "operation_id": operation_id,
            "job_id": job_id,
            "reconcile_reason": "input_fingerprint_unchanged",
            "verification_callback_result": verification,
            "reentry_generation_fence": generation_fence,
        }

    monkeypatch.setattr(mihomo_reconcile, "reconcile_mihomo_runtime", synthetic_generation)
    def fake_get_active_server_id() -> str:
        return state["vpn-global"]

    def fake_apply_server_to_selector(selector_name: str, server_id: str) -> MihomoApplyResult:
        assert selector_name == "vpn-global"
        state[selector_name] = server_id
        result = MihomoApplyResult(
            ok=True,
            message="synthetic native selector readback matched",
            active_server_id=server_id,
            details={"selector_after": server_id},
        )
        if server_id == runtime_name:
            native_put_done.set()
            if not allow_fixed_apply_return.wait(timeout=5):
                raise TimeoutError("bounded synthetic interleaving was not released")
        return result

    monkeypatch.setattr(DEFAULT_MIHOMO_ADAPTER, "get_active_server_id", fake_get_active_server_id)
    monkeypatch.setattr(DEFAULT_MIHOMO_ADAPTER, "apply_server_to_selector", fake_apply_server_to_selector)
    ping_count = 0

    def fake_check_server_delay(server_id: str, **_kwargs):
        nonlocal ping_count
        ping_count += 1
        if ping_count == 2:
            if not auto_commits_during_postcheck:
                # Simulate an unowned selector change during the unlocked probe.
                state["vpn-global"] = "vpn-auto"
            post_check_started.set()
            if not allow_post_check_finish.wait(timeout=5):
                raise TimeoutError("bounded synthetic post-check was not released")
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "error_code": None,
            "error_message": None,
        }

    monkeypatch.setattr("fwrouter_api.services.server_ping.check_server_delay", fake_check_server_delay)

    def fixed_apply_thread() -> None:
        try:
            fixed_result.update(
                apply_global_fixed_server(
                    "fixed-clear-race",
                    requested_by="pytest",
                )
            )
        except BaseException as exc:  # bounded handoff to deterministic main-thread assertion
            thread_errors.append(exc)

    def auto_clear_thread() -> None:
        clear_started.set()
        try:
            clear_result.update(apply_global_auto_server(requested_by="pytest"))
        except BaseException as exc:
            thread_errors.append(exc)
        finally:
            clear_done.set()

    fixed_thread = Thread(target=fixed_apply_thread, name="fixed-mode-clear-race")
    clear_thread = Thread(target=auto_clear_thread, name="fixed-mode-newer-auto-clear")
    fixed_thread.start()
    try:
        assert native_put_done.wait(timeout=5), (
            "fixed native PUT did not reach the controlled barrier; "
            f"result={fixed_result!r}; thread_errors={thread_errors!r}"
        )
        with db_session() as connection:
            revision_after_fixed_intent = read_selection_revision(connection)

        allow_fixed_apply_return.set()
        assert post_check_started.wait(timeout=5), "fixed apply skipped the unlocked post-check window"
        if auto_commits_during_postcheck:
            clear_thread.start()
            assert clear_started.wait(timeout=5)
            assert clear_done.wait(timeout=5), "newer auto clear did not finish during the fixed post-check"
        allow_post_check_finish.set()
        fixed_thread.join(timeout=5)
        if clear_thread.ident is not None:
            clear_thread.join(timeout=5)

        assert not fixed_thread.is_alive(), "fixed apply thread exceeded the join bound"
        assert not clear_thread.is_alive(), "auto clear thread exceeded the join bound"
        assert not thread_errors, f"selection thread failed: {thread_errors!r}"
        assert fixed_result["ok"] is False
        assert fixed_result["error_code"] == (
            "GLOBAL_FIXED_SERVER_STALE"
            if auto_commits_during_postcheck
            else "GLOBAL_FIXED_SERVER_NATIVE_PROOF_FAILED"
        )
        if auto_commits_during_postcheck:
            assert clear_result["ok"] is True, clear_result
            assert clear_result["routing_after"]["server_mode"] == "auto"
        assert state["vpn-global"] == "vpn-auto"
        with db_session() as connection:
            revision_after_clear = read_selection_revision(connection)
        if auto_commits_during_postcheck:
            assert revision_after_clear > revision_after_fixed_intent
            assert clear_result["routing_after"]["applied_fixed_server_id"] is None
        else:
            assert revision_after_clear == revision_after_fixed_intent + 1
            from fwrouter_api.services.xray_vpn_auto_pending import _load_row

            with db_session() as connection:
                pending = _load_row(connection)
            assert pending is not None and pending["pending"] is True
    finally:
        allow_fixed_apply_return.set()
        allow_post_check_finish.set()
        fixed_thread.join(timeout=5)
        if clear_thread.ident is not None:
            clear_thread.join(timeout=5)


def test_newer_auto_intent_wins_before_fixed_generation_starts(monkeypatch, tmp_path: Path) -> None:
    _seed_server("fixed-before-generation-race", vpn_auto=False, global_list=False)
    from fwrouter_api.adapters import mihomo as mihomo_adapter_module
    from fwrouter_api.services import core_intent, mihomo_reconcile, mihomo_runtime, server_global_selection

    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "pre-generation-runtime")
    monkeypatch.setattr(
        mihomo_adapter_module,
        "DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(get_active_server_id=lambda: "vpn-auto", apply_server_to_selector=lambda *_args: pytest.fail("stale generation must not select")),
    )

    materialization_captured = Event()
    allow_generation_check = Event()
    reconcile_calls: list[dict[str, Any]] = []
    original_materializer = server_global_selection._materialize_fixed_server_generation

    def delayed_materializer(routing, *, token, job_id):
        materialization_captured.set()
        if not allow_generation_check.wait(timeout=5):
            raise TimeoutError("bounded pre-generation race was not released")
        return original_materializer(routing, token=token, job_id=job_id)

    monkeypatch.setattr(server_global_selection, "_materialize_fixed_server_generation", delayed_materializer)
    monkeypatch.setattr(
        mihomo_reconcile,
        "reconcile_mihomo_runtime",
        lambda **kwargs: reconcile_calls.append(kwargs) or {"ok": False},
    )
    fixed_result: dict[str, Any] = {}
    thread_errors: list[BaseException] = []

    def fixed_apply_thread() -> None:
        try:
            fixed_result.update(apply_global_fixed_server("fixed-before-generation-race", requested_by="pytest"))
        except BaseException as exc:
            thread_errors.append(exc)

    thread = Thread(target=fixed_apply_thread, name="fixed-pre-generation-race")
    thread.start()
    try:
        assert materialization_captured.wait(timeout=5), "fixed apply did not capture intent before generation"
        auto_result = clear_global_fixed_server(requested_by="pytest-newer-auto")
        allow_generation_check.set()
        thread.join(timeout=5)
        assert not thread.is_alive(), "fixed apply thread exceeded the join bound"
        assert not thread_errors, f"fixed apply thread failed: {thread_errors!r}"
        assert auto_result["ok"] is True
        assert fixed_result["ok"] is False, fixed_result
        assert fixed_result["error_code"] == "GLOBAL_FIXED_SERVER_STALE"
        assert reconcile_calls == []
        routing = get_routing_global_state(expire_ttl=False)
        assert routing["server_mode"] == "auto"
        assert routing["desired_fixed_server_id"] is None
        assert routing["applied_fixed_server_id"] is None
    finally:
        allow_generation_check.set()
        thread.join(timeout=5)


def test_auto_clear_cannot_enter_while_fixed_reconcile_effect_window_is_open(monkeypatch, tmp_path: Path) -> None:
    _seed_server("fixed-reconcile-window-race", vpn_auto=False, global_list=False)
    from fwrouter_api.adapters import mihomo as mihomo_adapter_module
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held
    from fwrouter_api.services import core_intent, mihomo_reconcile, mihomo_runtime

    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "reconcile-window-runtime")
    monkeypatch.setattr(
        mihomo_adapter_module,
        "DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "vpn-auto",
            apply_server_to_selector=lambda *_args: pytest.fail("failed reconcile must not select"),
        ),
    )

    reconcile_entered = Event()
    allow_reconcile_finish = Event()
    clear_started = Event()
    clear_done = Event()
    reconcile_guard_held: list[bool] = []
    fixed_result: dict[str, Any] = {}
    clear_result: dict[str, Any] = {}
    thread_errors: list[BaseException] = []

    def paused_reconcile(**_kwargs):
        reconcile_guard_held.append(xray_writer_guard_is_held())
        reconcile_entered.set()
        if not allow_reconcile_finish.wait(timeout=5):
            raise TimeoutError("bounded reconcile window was not released")
        return {"ok": False, "error_code": "SYNTHETIC_RECONCILE_STOP"}

    monkeypatch.setattr(mihomo_reconcile, "reconcile_mihomo_runtime", paused_reconcile)

    def fixed_apply_thread() -> None:
        try:
            fixed_result.update(apply_global_fixed_server("fixed-reconcile-window-race", requested_by="pytest"))
        except BaseException as exc:
            thread_errors.append(exc)

    def auto_clear_thread() -> None:
        clear_started.set()
        try:
            clear_result.update(clear_global_fixed_server(requested_by="pytest-newer-auto"))
        except BaseException as exc:
            thread_errors.append(exc)
        finally:
            clear_done.set()

    fixed_thread = Thread(target=fixed_apply_thread, name="fixed-reconcile-window")
    fixed_thread.start()
    clear_thread: Thread | None = None
    try:
        assert reconcile_entered.wait(timeout=5), "fixed reconcile owner was not entered"
        clear_thread = Thread(target=auto_clear_thread, name="auto-clear-during-fixed-reconcile")
        clear_thread.start()
        assert clear_started.wait(timeout=5), "newer auto clear did not start"
        assert not clear_done.wait(timeout=0.1), "auto clear entered while fixed reconcile effect window was open"
    finally:
        allow_reconcile_finish.set()
        fixed_thread.join(timeout=5)
        if clear_thread is not None:
            clear_thread.join(timeout=5)

    assert not fixed_thread.is_alive(), "fixed apply exceeded the join bound"
    assert clear_thread is not None and not clear_thread.is_alive(), "auto clear exceeded the join bound"
    assert not thread_errors, f"selection thread failed: {thread_errors!r}"
    assert reconcile_guard_held == [True]
    assert fixed_result["ok"] is False, fixed_result
    assert clear_result["ok"] is True, clear_result
    routing = get_routing_global_state(expire_ttl=False)
    assert routing["server_mode"] == "auto"
    assert routing["desired_fixed_server_id"] is None
    assert routing["applied_fixed_server_id"] is None


def test_pending_fixed_restore_does_not_replay_stale_applied_target(monkeypatch) -> None:
    _seed_server("fixed-old-applied", vpn_auto=False, global_list=True)
    _seed_server("fixed-new-desired", vpn_auto=False, global_list=True)
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET server_mode='fixed', desired_fixed_server_id='fixed-new-desired',
                applied_fixed_server_id='fixed-old-applied',
                fixed_server_until=datetime('now', '+1 day'), apply_state='pending',
                error_code=NULL, error_message=NULL
            WHERE id=1
            """
        )

    calls: list[tuple[str, str]] = []

    class Operations:
        def list_servers(self):
            return []

        def apply_server_to_selector(self, selector_name: str, target: str):
            calls.append((selector_name, target))
            return SimpleNamespace(ok=True, to_dict=lambda: {"ok": True, "active_server_id": target})

    operations = Operations()
    adapter = {
        "adapter_id": "synthetic-mihomo",
        "capabilities": [
            selector_service.RUNTIME_CAPABILITY_LIST_SERVERS,
            selector_service.RUNTIME_CAPABILITY_APPLY_SELECTOR,
            selector_service.RUNTIME_CAPABILITY_HEALTH,
        ],
    }
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (adapter, operations))
    from fwrouter_api.services import core_intent, mihomo_runtime
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "synthetic-incarnation")
    monkeypatch.setattr(
        selector_service,
        "_runtime_health_or_error",
        lambda *_args, **_kwargs: (SimpleNamespace(runtime_state="running"), None),
    )
    monkeypatch.setattr(selector_service, "_load_selector_candidates", lambda: [])

    result = selector_service.restore_mihomo_selector_state(
        routing=get_routing_global_state(expire_ttl=False)
    )

    assert result["ok"] is False, result
    assert result.get("blocked") is True
    assert result.get("skip_reason") == "fixed_routing_intent_unsettled", result
    assert calls == []


def _seed_expired_fixed_intent():
    _seed_server("ttl-old", vpn_auto=False, global_list=False)
    _seed_server("ttl-other", vpn_auto=False, global_list=False)
    assert set_global_fixed_server("ttl-old", requested_by="pytest")["ok"]
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET applied_fixed_server_id=NULL,
               fixed_server_until='2001-01-01 00:00:00' WHERE id=1"""
        )


def _fixed_expiry_snapshot():
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    with db_session() as connection:
        routing = dict(connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone())
        events = [json.loads(row[0]) for row in connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type='global_fixed_server_expired'"
        )]
        return routing, read_selection_revision(connection), _load_row(connection), events


@pytest.mark.parametrize("changed", ["desired", "applied", "deadline", "renewal"])
def test_fixed_expiry_rejects_replaced_snapshot_before_apply(monkeypatch, changed):
    from fwrouter_api.services import server_state, server_global_selection

    _seed_expired_fixed_intent()
    clear = server_state._clear_expired_global_fixed_server_state
    replacement = []

    def replace_before_clear(row):
        with db_session() as connection:
            connection.execute({
                "desired": "UPDATE routing_global_state SET desired_fixed_server_id='ttl-other' WHERE id=1",
                "applied": "UPDATE routing_global_state SET applied_fixed_server_id='ttl-old' WHERE id=1",
                "deadline": "UPDATE routing_global_state SET fixed_server_until='2001-01-02 00:00:00' WHERE id=1",
                "renewal": "UPDATE routing_global_state SET fixed_server_until=datetime('now', '+1 day') WHERE id=1",
            }[changed])
        replacement.append(_fixed_expiry_snapshot())
        return clear(row)

    monkeypatch.setattr(server_state, "_clear_expired_global_fixed_server_state", replace_before_clear)
    monkeypatch.setattr(server_global_selection, "apply_global_auto_server",
                        lambda **kwargs: pytest.fail("stale expiry attempted runtime apply"))
    result = expire_global_fixed_server(dry_run=False, apply_runtime=True)
    assert result["expired_global_fixed_server_count"] == 0
    assert result["expired_global_fixed_server"] is None
    assert result["runtime_apply"] == {"skipped": True, "reason": "fixed_intent_changed"}
    assert replacement == [_fixed_expiry_snapshot()]


@pytest.mark.parametrize("failure", ["none", "sqlite", "jsonl"])
def test_fixed_expiry_event_and_recovery_commit_together(monkeypatch, failure):
    import sqlite3
    from contextlib import contextmanager
    from fwrouter_api.services import logs, server_state

    _seed_expired_fixed_intent()
    before = _fixed_expiry_snapshot()
    assert expire_global_fixed_server(dry_run=True)["expired_global_fixed_server_count"] == 1
    assert _fixed_expiry_snapshot() == before
    published = []

    def mirror(path, payload):
        if payload["event_type"] == "global_fixed_server_expired":
            assert len(_fixed_expiry_snapshot()[3]) == 1
            if failure == "jsonl":
                raise OSError("private fixture path")
            published.append(payload)

    monkeypatch.setattr(logs, "_append_jsonl", mirror)

    @contextmanager
    def reject_event():
        with db_session() as connection:
            connection.execute(
                """CREATE TEMP TRIGGER reject_fixed_expiry BEFORE INSERT ON main.operational_logs
                   WHEN NEW.event_type='global_fixed_server_expired'
                   BEGIN SELECT RAISE(ABORT, 'fixed expiry refused'); END"""
            )
            yield connection

    if failure == "sqlite":
        monkeypatch.setattr(server_state, "db_session", reject_event)
        with pytest.raises(sqlite3.IntegrityError, match="fixed expiry refused"):
            expire_global_fixed_server(dry_run=False)
        assert _fixed_expiry_snapshot() == before
        assert published == []
        return
    if failure == "jsonl":
        with pytest.raises(RuntimeError, match="SQLite.*JSONL") as error:
            expire_global_fixed_server(dry_run=False)
        assert "private fixture path" not in str(error.value)
        assert published == []
    else:
        assert expire_global_fixed_server(dry_run=False)["expired_global_fixed_server_count"] == 1

    after = _fixed_expiry_snapshot()
    routing, revision, marker, events = after
    assert routing["server_mode"] == "auto" and routing["apply_state"] == "pending"
    assert revision == before[1] + 1
    assert marker["trigger"] == "global_fixed_server_ttl_expired" and marker.get("workflow") is None
    assert len(events) == 1
    assert events[0]["desired_fixed_server_id"] == "ttl-old"
    assert events[0]["applied_fixed_server_id"] is None
    assert events[0]["fixed_server_until"] == before[0]["fixed_server_until"]
    if failure == "none":
        assert [event["event_id"] for event in published] == [events[0]["event_id"]]
    assert expire_global_fixed_server(dry_run=False)["expired_global_fixed_server_count"] == 0
    assert _fixed_expiry_snapshot() == after


def test_fixed_expiry_lazy_read_preserves_renewal(monkeypatch):
    from fwrouter_api.services import server_state

    _seed_expired_fixed_intent()
    before = _fixed_expiry_snapshot()
    clear = server_state._clear_expired_global_fixed_server_state
    calls = []

    def renew(row):
        calls.append(row["fixed_server_until"])
        with db_session() as connection:
            connection.execute("UPDATE routing_global_state SET fixed_server_until=datetime('now', '+1 day') WHERE id=1")
        return clear(row)

    monkeypatch.setattr(server_state, "_clear_expired_global_fixed_server_state", renew)
    assert get_routing_global_state(expire_ttl=False)["server_mode"] == "fixed"
    assert not calls
    routing = get_routing_global_state()
    assert calls == [before[0]["fixed_server_until"]]
    assert routing == get_routing_global_state(expire_ttl=False)
    assert routing["server_mode"] == "fixed" and "fixed_expired" not in routing
    assert _fixed_expiry_snapshot()[1:] == before[1:]


@pytest.mark.parametrize(("owner", "verified", "producer", "expected"), [
    (None, False, None, ("recovery", "recovery")),
    (None, True, "original", ("recovery", "original")),
    (None, True, "recovery", ("recovery", "recovery")),
    ("owned", True, "original", ("owned", "owned")),
])
def test_fixed_generation_jobs_keep_recovery_and_saved_receipt_distinct(owner, verified, producer, expected):
    from fwrouter_api.services.server_global_selection import _fixed_generation_jobs

    token = {"mihomo_generation_reservation": {"job_id": "original"}}
    if producer:
        token["mihomo_generation_receipt"] = {"job_id": producer}
    assert _fixed_generation_jobs(
        {"owner_job_id": owner}, token, job_id="recovery", already_verified=verified,
    ) == expected


def test_fixed_completion_requires_original_generation_even_when_saved_snapshot_matches():
    from fwrouter_api.services.server_global_selection import _fixed_completion_workflow_matches

    token = {"pending_revision": 5}
    unchanged = {"phase": "xray_verified", "mihomo_generation_mode": "unchanged"}
    workflow = dict(unchanged, pending_revision=5)
    assert _fixed_completion_workflow_matches(unchanged, workflow, token)
    assert not _fixed_completion_workflow_matches(workflow, workflow, token)
    assert not _fixed_completion_workflow_matches(unchanged, workflow, {"pending_revision": 6})
    changed = {
        "phase": "xray_verified",
        "mihomo_generation_reservation": {"operation_id": "original"},
        "mihomo_generation_receipt": {"publication_verified": True},
    }
    changed_workflow = dict(changed, pending_revision=5)
    assert not _fixed_completion_workflow_matches(changed, changed_workflow, token)
    token.update(changed)
    assert not _fixed_completion_workflow_matches(unchanged, workflow, token)
    assert _fixed_completion_workflow_matches(changed, changed_workflow, token)
    for replacement in (
        {"mihomo_generation_mode": "unchanged"},
        {"mihomo_generation_reservation": {"operation_id": "replacement"}},
        {"mihomo_generation_receipt": {"publication_verified": 1}},
    ):
        swapped = {**changed, **replacement}
        assert not _fixed_completion_workflow_matches(swapped, dict(swapped, pending_revision=5), token)

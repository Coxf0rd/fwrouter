from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.services import (
    xray_admission_config_proof,
    xray_generation_checkpoint,
    xray_generation_fingerprint,
    xray_subscription_service as service,
)


def _configure_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    initialize_database()


def _admission_checkpoint(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": 1,
        "operation_mode": "proof_only_generation_admission",
        "operation_id": "a" * 32,
        "phase": "proof_started",
        "candidate_digest": "b" * 64,
        "candidate_revision": 1,
        "source_fingerprint": "c" * 64,
        "selection_revision": 2,
        "selection_decision_id": "decision-2",
    }
    payload.update(overrides)
    return payload


def _write_checkpoint(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)


def test_checkpoint_reader_preserves_schema_allowlist_and_phase_contract(tmp_path: Path) -> None:
    path = tmp_path / "private" / "generation-checkpoint.json"
    payload = _admission_checkpoint(phase="proof_complete", require_native_proof=True)
    _write_checkpoint(path, payload)

    assert service._generation_admission_checkpoint_payload(path) == payload
    assert xray_generation_checkpoint._generation_admission_checkpoint_payload(path) == payload
    assert service._generation_admission_checkpoint_payload(path.with_name("missing.json")) is None

    for invalid in (
        {**payload, "unapproved": "extension"},
        {**payload, "schema": True},
        {**payload, "phase": "unknown"},
        {**payload, "require_native_proof": 1},
        {**payload, "operation_id": "not-an-operation-id"},
        {**payload, "candidate_revision": True},
    ):
        _write_checkpoint(path, invalid)
        assert service._generation_admission_checkpoint_payload(path) is None


def test_checkpoint_reader_rejects_symlink_and_unsafe_file_modes(tmp_path: Path) -> None:
    private = tmp_path / "private"
    path = private / "generation-checkpoint.json"
    _write_checkpoint(path, _admission_checkpoint())

    unsafe_parent = tmp_path / "unsafe"
    unsafe_parent.mkdir(mode=0o700)
    unsafe_path = unsafe_parent / "generation-checkpoint.json"
    _write_checkpoint(unsafe_path, _admission_checkpoint())
    unsafe_parent.chmod(0o755)
    assert service._generation_admission_checkpoint_payload(unsafe_path) is None

    link = private / "checkpoint-link.json"
    link.symlink_to(path)
    assert service._generation_admission_checkpoint_payload(link) is None


def test_checkpoint_mode_selection_and_fence_dto_compatibility() -> None:
    assert service._checkpoint_operation_mode({}) is None
    assert service._checkpoint_operation_mode({"operation_mode": "proof_only_generation_admission"}) == "proof_only_generation_admission"
    with pytest.raises(ValueError, match="XRAY_GENERATION_CHECKPOINT_MODE_UNSUPPORTED"):
        service._checkpoint_operation_mode({"operation_mode": "unrecognized"})
    with pytest.raises(ValueError, match="XRAY_GENERATION_CHECKPOINT_INVALID"):
        service._checkpoint_operation_mode(None)

    values = {
        "proof_only_source_fingerprint": "source",
        "proof_only_core_runtime_fingerprint": "core",
        "proof_only_selection_revision": 1,
        "proof_only_selection_decision_id": None,
        "proof_only_selection_snapshot": {},
        "proof_only_routing_snapshot": {},
        "proof_only_xray_incarnation": "xray",
        "proof_only_mihomo_incarnation": "mihomo",
        "proof_only_xray_config_sha256": "x" * 64,
        "proof_only_mihomo_config_sha256": "m" * 64,
        "proof_only_mihomo_fingerprint_hash": "f" * 64,
        "proof_only_core_manifest_hash": "c" * 64,
        "proof_only_core_apply_id": "apply",
        "proof_only_core_enforcement_level": "nftables",
        "proof_only_core_live_mode": "vpn",
    }
    fence = service._AdmissionFenceView(**values)
    assert fence.__dict__ == values
    assert replace(fence, proof_only_selection_revision=2).proof_only_selection_revision == 2
    assert fence.proof_only_selection_revision == 1


def test_checkpoint_selection_projection_preserves_current_and_checkpoint_bound_intent() -> None:
    current_vpn = {"routing": {"server_mode": "fixed", "desired_fixed_server_id": "server-a"}}
    assert service._checkpoint_selection_for_recovery({}, current_vpn) is current_vpn

    current_direct = {"routing": {"server_mode": "auto", "active_auto_server_id": None}}
    checkpoint_selection = {"routing": {"server_mode": "auto", "active_auto_server_id": "server-b"}}
    assert service._checkpoint_selection_for_recovery(
        {"auto_selection_after": checkpoint_selection}, current_direct,
    ) is checkpoint_selection
    assert service._checkpoint_selection_for_recovery({}, current_direct) is None


def test_config_candidate_readers_preserve_byte_identity_and_fail_closed_bounds(tmp_path: Path) -> None:
    active_xray = tmp_path / "active-xray.json"
    candidate_xray = tmp_path / "candidate-xray.json"
    xray = {
        "inbounds": [],
        "outbounds": [],
        "routing": {"rules": []},
    }
    active_xray.write_text(json.dumps(xray), encoding="utf-8")
    candidate_xray.write_text(json.dumps(xray), encoding="utf-8")
    assert service._xray_candidate_matches_active(active_xray, candidate_xray) is True
    assert xray_admission_config_proof._xray_candidate_matches_active(active_xray, candidate_xray) is True

    xray_symlink = tmp_path / "xray-link.json"
    xray_symlink.symlink_to(active_xray)
    assert service._xray_candidate_matches_active(xray_symlink, candidate_xray) is False

    active_mihomo = tmp_path / "active-mihomo.yaml"
    candidate_mihomo = tmp_path / "candidate-mihomo.yaml"
    active_mihomo.write_text("mixed-port: 7890\n", encoding="utf-8")
    candidate_mihomo.write_bytes(active_mihomo.read_bytes())
    assert service._mihomo_candidate_matches(active_mihomo, candidate_mihomo) is True
    assert xray_admission_config_proof._mihomo_candidate_matches(active_mihomo, candidate_mihomo) is True
    candidate_mihomo.write_text("mixed-port: [\n", encoding="utf-8")
    assert service._mihomo_candidate_matches(active_mihomo, candidate_mihomo) is False


def _listener_history_yaml(history: str) -> bytes:
    return (
        "listeners:\n"
        "  - {name: fwrouter-mixed, port: 5201}\n"
        "  - {name: fwrouter-xray-egress-test, port: 5202}\n"
        "rules: [one, two]\n"
        "label: yes\n"
        "number: 0123\n"
        "fwrouter:\n"
        "  removed_unsupported_inbound_keys: []\n"
        f"  sanitized_managed_listeners: {history}\n"
    ).encode()


def test_fixed_history_requires_exact_provenance_and_typed_runtime(tmp_path: Path) -> None:
    from fwrouter_api.services.mihomo_config_yaml import compare_mihomo_yaml_files

    active, candidate = tmp_path / "active.yaml", tmp_path / "candidate.yaml"
    old = _listener_history_yaml("[fwrouter-mixed]")
    new = _listener_history_yaml("[fwrouter-mixed, fwrouter-xray-egress-test]")
    active.write_bytes(old)
    candidate.write_bytes(new)
    match = xray_admission_config_proof._fixed_listener_history_match
    assert not compare_mihomo_yaml_files(active, candidate)
    assert match(active, candidate) is not None
    for changed in (
        new.replace(b"5202", b"5203"), new.replace(b"one, two", b"two, one"),
        new + b"new-runtime-key: true\n", new.replace(b": yes", b": true"),
        new.replace(b": 0123", b": 83"), new.replace(b": yes", b": 'yes'"),
        _listener_history_yaml("[invented]"), _listener_history_yaml("[42]"),
        new.replace(b"keys: []", b"keys: [port]"), new.replace(b"  sanitized_managed_listeners", b"  missing"),
    ):
        candidate.write_bytes(changed)
        assert match(active, candidate) is None
    candidate.write_bytes(new)
    for changed in (
        old.replace(b"keys: []", b"keys: [port]"), old.replace(b"  sanitized_managed_listeners", b"  missing"),
        _listener_history_yaml("[42]"), _listener_history_yaml("[" + "x" * 513 + "]"),
        _listener_history_yaml("[" + "x, " * 4096 + "x]"),
    ):
        active.write_bytes(changed)
        assert match(active, candidate) is None
    active.write_bytes(old + b"mixed-port: 7890\n")
    candidate.write_bytes(new + b"mixed-port: 7890\n")
    assert match(active, candidate) is None


@pytest.mark.parametrize("case", [
    "history", "stale", "receipt_changed", "active_changed", "candidate_changed",
    "receipt_and_candidate_changed", "bad_copy", "union", "equal",
])
def test_fixed_history_reuse_requires_runtime_and_exact_stage_fences(monkeypatch, tmp_path: Path, case: str) -> None:
    from types import SimpleNamespace
    from fwrouter_api.services import (
        artifacts, mihomo_config, mihomo_config_inbounds, mihomo_config_paths, mihomo_reconcile, mihomo_runtime,
        subscription_pipeline, xray_generation_staging as staging,
    )
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprints
    from fwrouter_api.services.mihomo_config_yaml import parse_mihomo_yaml_mapping

    active = tmp_path / "active.yaml"
    before = _listener_history_yaml("[fwrouter-mixed]")
    rendered = before if case == "equal" else _listener_history_yaml("[fwrouter-mixed, fwrouter-xray-egress-test]")
    active.write_bytes(before)
    receipt = tmp_path / "state.json"
    for owner in (mihomo_config_paths, mihomo_config, fingerprints):
        monkeypatch.setattr(owner, "_resolved_base_config_path", lambda: str(active))
    monkeypatch.setattr(fingerprints, "_state_path", lambda: receipt)
    monkeypatch.setattr(fingerprints, "_current_runtime_incarnation", lambda: "current")
    monkeypatch.setattr(fingerprints, "current_mihomo_input_fingerprint", lambda *_: {"hash": "1" * 64})
    monkeypatch.setattr(mihomo_config_inbounds, "_candidate_base_config_paths", lambda: [active])
    state = {
        "version": fingerprints.FINGERPRINT_VERSION, "udp_policy_version": fingerprints.UDP_POLICY_RECEIPT_VERSION,
        "active_config_hash": fingerprints.active_config_hash(), "fingerprint_hash": "2" * 64,
        "runtime_incarnation": "old" if case == "stale" else "current", "native_top_level_rules_match": True,
        "native_selector_membership_match": True, "subrule_config_guard_match": True,
    }
    receipt.write_text(json.dumps(state), encoding="utf-8")
    transition = tmp_path / ".generation" / "mihomo-transition.candidate.yaml"

    def readback():
        if case in {"receipt_changed", "receipt_and_candidate_changed"}:
            receipt.write_text(json.dumps({**state, "updated_at": "changed"}), encoding="utf-8")
        if case == "active_changed":
            active.write_bytes(before + b"# changed\n")
        if case in {"candidate_changed", "receipt_and_candidate_changed"}:
            transition.write_bytes(rendered + b"# changed\n")
        return {"ok": True, "native_top_level_rules_match": True,
                "selector_membership_matches": True, "guarded_rules_match": True}

    def render(*, candidate_path, **_):
        candidate_path.write_bytes(rendered)
        return {"_candidate_config": parse_mihomo_yaml_mapping(rendered)}

    def validate(*, candidate_path, candidate_config, **_):
        if case == "receipt_and_candidate_changed":
            pytest.fail("refused reuse must reject the changed render before validation")
        assert candidate_config == parse_mihomo_yaml_mapping(candidate_path.read_bytes())
        return {"ok": True}

    def prepare():
        return staging.prepare_native_candidates(
            adapter=SimpleNamespace(config_path=tmp_path / "xray.json",
                                    stage_subscription_generation=lambda **_: SimpleNamespace(ok=True, details={})),
            desired_clients=[], managed_email_prefixes=[], bindings=[], client_modes=[], assignments=[],
            routing_snapshot={"server_mode": "fixed"},
            ordinary_fixed_context={"selection_snapshot": {"selection_revision": 1}},
        )

    previous = [{"selected_server_id": "old"}] if case == "union" else []
    monkeypatch.setattr(staging, "write_technical_log", lambda **_: None)
    monkeypatch.setattr(staging, "_applied_handoff_assignments", lambda: previous)
    monkeypatch.setattr(staging, "_fixed_xray_generation_context_matches", lambda *a, **kw: True)
    monkeypatch.setattr(mihomo_reconcile, "_native_udp_policy_proof", readback)
    monkeypatch.setattr(mihomo_config, "write_mihomo_candidate_config", render)
    monkeypatch.setattr(mihomo_config, "validate_mihomo_candidate_config", validate)
    monkeypatch.setattr(subscription_pipeline, "resolve_mihomo_validator_image_id", lambda: None)
    monkeypatch.setattr(subscription_pipeline, "validate_mihomo_candidate_config", lambda _: {"ok": True})
    if case == "bad_copy":
        monkeypatch.setattr(artifacts, "atomic_copy_file", lambda src, dst: dst.write_bytes(b"bad: copy\n"))
    if case in {"candidate_changed", "bad_copy"}:
        error = "INPUTS_CHANGED_BEFORE_COPY" if case == "candidate_changed" else "CANDIDATE_COPY_MISMATCH"
        with pytest.raises(ValueError, match=error):
            prepare()
        return
    result = prepare()
    if case == "receipt_and_candidate_changed":
        assert not result["ok"] and result["error_code"] == "MIHOMO_STAGE_CANDIDATE_COPY_MISMATCH"
        assert result["stage"] == "mihomo_transition_candidate" and active.read_bytes() == before
        return
    if case == "active_changed":
        assert not result["ok"] and result["error_code"] == "MIHOMO_STAGE_INPUTS_CHANGED_AFTER_VALIDATION"
        assert transition.read_bytes() == rendered
        return
    assert result["ok"]
    first, final = (result["native_validation"][key] for key in ("transition", "final"))
    assert first["runtime_noop_proof_required"] is (case in {"history", "equal"})
    assert final["runtime_noop_proof_required"] is (case == "history")
    assert (final["write"].get("effective_candidate_reused") is True) is (case == "history")
    if case != "history":
        assert transition.read_bytes() == rendered
        return
    assert first["write"].get("effective_candidate_reused") is not True
    assert "_candidate_config" not in first["write"] and "_candidate_config" not in final["write"]
    assert transition.read_bytes() == Path(final["candidate_path"]).read_bytes() == before
    assert first["candidate_sha256"] == final["candidate_sha256"] == state["active_config_hash"]
    assert final["validation"]["local_validation_reused"] is True

    # Neither a different incarnation nor drift after transition permits an overwrite.
    monkeypatch.setattr(mihomo_config, "_resolved_candidate_config_path", lambda: str(tmp_path / "next.yaml"))
    monkeypatch.setattr(mihomo_config, "promote_mihomo_candidate_config", lambda **_: pytest.fail("unexpected promotion"))
    monkeypatch.setattr(mihomo_runtime, "restart_mihomo_container", lambda **_: pytest.fail("unexpected restart"))
    for data, incarnation in ((before, "old"), (before + b"# drift\n", "current")):
        active.write_bytes(data)
        rejected = service._apply_staged_mihomo_candidate(
            final["candidate_path"], final["candidate_sha256"],
            candidate_input_fingerprint=result["mihomo_input_fingerprint"],
            runtime_noop_proof_required=final["runtime_noop_proof_required"],
            runtime_noop_transition_proof={"sha256": first["candidate_sha256"], "incarnation": incarnation},
        )
        assert not rejected["ok"] and rejected["error_code"] == "MIHOMO_SEMANTIC_NOOP_RUNTIME_UNVERIFIED"
        assert active.read_bytes() == data


def test_source_fingerprint_session_boundaries_and_legacy_callback_seam(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _configure_db(monkeypatch, tmp_path)
    with db_session() as connection:
        expected_generation = service._generation_source_fingerprint(connection)
        expected_legacy = service._generation_admission_source_fingerprint(connection)
        assert expected_generation == "65c1793f3450c8a58a289a2c3e19cbdab4b3ea1015eba7b29403c806f9cf354d"
        assert expected_legacy == "1c7aee0c0c29abd443bba0c1a5820d08ae5b87eb9a60ca9be1982b8ae154a4e7"
        assert xray_generation_fingerprint.generation_source_fingerprint(connection) == expected_generation
        assert xray_generation_fingerprint.generation_admission_source_fingerprint(
            connection, generation_fingerprint=lambda _connection: expected_generation,
        ) == expected_legacy

    assert service._generation_source_fingerprint() == expected_generation
    assert service._generation_admission_source_fingerprint() == expected_legacy

    with db_session() as connection:
        monkeypatch.setattr(service, "_generation_source_fingerprint", lambda _connection=None: "patched-source")
        legacy = service._generation_admission_source_fingerprint(connection)
        assert legacy != expected_legacy


def test_source_hashing_stays_outside_owned_session_after_projection_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    session_active = False

    class EmptyCursor:
        def fetchall(self) -> list[object]:
            return []

        def __iter__(self):
            return iter(())

    class ReadConnection:
        def execute(self, _query: str) -> EmptyCursor:
            events.append("read")
            return EmptyCursor()

    @contextmanager
    def owned_session():
        nonlocal session_active
        events.append("enter")
        session_active = True
        try:
            yield ReadConnection()
        except Exception:
            events.append("rollback")
            raise
        else:
            events.append("commit")
        finally:
            session_active = False
            events.append("exit")

    hash_count = 0

    def fail_during_serialization(_projection: list[object]) -> str:
        nonlocal hash_count
        hash_count += 1
        events.append("hash-in-session" if session_active else "hash-after-session")
        raise ValueError("serialization failure")

    monkeypatch.setattr(service, "db_session", owned_session)
    monkeypatch.setattr(xray_generation_fingerprint, "source_projection_sha256", fail_during_serialization)
    with pytest.raises(ValueError, match="serialization failure"):
        service._generation_source_fingerprint()
    assert events[-3:] == ["commit", "exit", "hash-after-session"]
    assert "rollback" not in events

    events.clear()
    hash_count = 0

    def fail_on_legacy_serialization(projection: list[object]) -> str:
        nonlocal hash_count
        hash_count += 1
        events.append("hash-in-session" if session_active else "hash-after-session")
        if hash_count == 1:
            return "generation-fingerprint"
        raise ValueError("serialization failure")

    monkeypatch.setattr(xray_generation_fingerprint, "source_projection_sha256", fail_on_legacy_serialization)
    with pytest.raises(ValueError, match="serialization failure"):
        service._generation_admission_source_fingerprint()
    assert events.index("hash-in-session") < events.index("commit") < events.index("exit")
    assert events[-3:] == ["commit", "exit", "hash-after-session"]
    assert events.count("rollback") == 0


def test_core_projection_and_identity_reference_keep_baseline_golden_vectors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _configure_db(monkeypatch, tmp_path)
    with db_session() as connection:
        assert xray_generation_fingerprint.generation_admission_core_runtime_snapshot(connection) == (
            service._generation_admission_core_runtime_snapshot(connection)
        )
        assert service._generation_admission_core_runtime_snapshot(connection) == [
            {"apply_state": "clean", "desired_state": "enabled", "lifecycle_mode": "managed",
             "module_name": "core", "runtime_state": "not_configured"},
            {"apply_state": "clean", "desired_state": "enabled", "lifecycle_mode": "managed",
             "module_name": "selector", "runtime_state": "not_configured"},
            {"apply_state": "clean", "desired_state": "enabled", "lifecycle_mode": "managed",
             "module_name": "vpn", "runtime_state": "not_configured"},
            {"apply_state": "clean", "desired_state": "enabled", "lifecycle_mode": "managed",
             "module_name": "watchdog", "runtime_state": "not_configured"},
            {"core_intent_revision": 0},
        ]
        assert service._generation_admission_core_runtime_fingerprint(connection) == (
            "70cdcf04d46eaa37fe327cbd2718c8ff2b46973c55351dc3959287cfdf91a8e2"
        )
        assert service._identity_projection_reference_sha256(connection) == (
            "f7260846cc475e0306e3f2449c3599f0e767b480107e21c86535b99bbd22932c"
        )


def test_identity_projection_reference_hash_tracks_subject_and_snapshot_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _configure_db(monkeypatch, tmp_path)
    with db_session() as connection:
        baseline = service._identity_projection_reference_sha256(connection)
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, implementation_kind, stable_key, metadata_json, desired_mode) "
            "VALUES ('xray-ref', 'client', 'xray', 'stable-ref', '{}', 'vpn')"
        )
        changed_subject = service._identity_projection_reference_sha256(connection)
        account = connection.execute(
            "INSERT INTO subscription_accounts (slug, display_name) VALUES ('profile-ref', 'Profile ref')"
        ).lastrowid
        connection.execute(
            "INSERT INTO subscription_clients (account_id, token) VALUES (?, 'profile-ref')", (account,),
        )
        connection.execute(
            "INSERT INTO subscription_profile_snapshots "
            "(token, nodes_json, runtime_verified_at, updated_at) VALUES ('profile-ref', '[]', 't1', 't1')"
        )
        changed_snapshot = service._identity_projection_reference_sha256(connection)
        assert changed_subject != baseline
        assert changed_snapshot != changed_subject


@pytest.mark.parametrize("changed_name", [
    "xray_inventory_admission.py", "xray_identity_migration.py",
    "xray_admission_config_proof.py", "xray_generation_checkpoint.py",
    "xray_generation_fingerprint.py", "xray_profile_planning.py",
    "xray_generation_observation.py", "xray_generation_views.py", "core_native_proof.py",
    "xray_generation_staging.py", "module_attribute_aliases.py", "artifacts.py",
])
def test_extracted_executable_bytes_remain_in_mihomo_source_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changed_name: str,
) -> None:
    import hashlib
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprint

    service_dir = tmp_path / "services"
    service_dir.mkdir()
    names = (
        "xray_inventory_admission.py", "xray_identity_migration.py",
        "xray_admission_config_proof.py", "xray_generation_checkpoint.py",
        "xray_generation_fingerprint.py", "xray_profile_planning.py",
        "xray_generation_observation.py", "xray_generation_views.py", "core_native_proof.py",
        "xray_generation_staging.py", "module_attribute_aliases.py", "artifacts.py",
    )
    for name in names:
        (service_dir / name).write_bytes(b"initial-source-bytes")
    monkeypatch.setattr(fingerprint, "__file__", str(service_dir / "mihomo_reconcile_fingerprint.py"))
    before = fingerprint._source_fingerprint()
    for name in names:
        assert before[name] == hashlib.sha256(b"initial-source-bytes").hexdigest()
    (service_dir / changed_name).write_bytes(b"changed-source-bytes")
    after = fingerprint._source_fingerprint()
    assert after[changed_name] == hashlib.sha256(b"changed-source-bytes").hexdigest()
    assert {name for name in before if before[name] != after[name]} == {changed_name}


@pytest.mark.parametrize("filename", [
    "managed_components.py", "container_identity.py", "mihomo_common.py", "mihomo_http.py",
    "xray_common.py", "xray_real.py",
])
def test_split_adapter_source_changes_invalidate_mihomo_receipts(monkeypatch, tmp_path, filename):
    from fwrouter_api.services import mihomo_reconcile_fingerprint as fingerprint

    monkeypatch.setattr(fingerprint, "__file__", str(tmp_path / "services/mihomo_reconcile_fingerprint.py"))
    path = tmp_path / "adapters" / filename
    path.parent.mkdir()
    key = f"adapters/{filename}"
    absent = fingerprint._source_fingerprint()
    assert absent[key] is None
    path.write_bytes(b"first")
    installed = fingerprint._source_fingerprint()
    assert installed[key] is not None
    path.write_bytes(b"second")
    updated = fingerprint._source_fingerprint()
    assert {name for name in installed if installed[name] != updated[name]} == {key}
    path.rename(path.with_suffix(".removed"))
    assert fingerprint._source_fingerprint() == absent

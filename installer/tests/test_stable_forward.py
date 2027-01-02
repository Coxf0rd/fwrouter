"""Stable forward admission and handoff in disposable deployment targets."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from test_local_deployment import (
    INSTALLED_UPDATER_REVISION, MODULE, ROOT, _load_checked_updater, _load_f919e27,
    _qualification, _stable_rollback_generations, command,
)
from test_local_deployment import _deployment_seed as _deployment_seed
from test_local_deployment import deployment_fixture as deployment_fixture


def _isolate_forward_preflight(monkeypatch, deploy, source, lifecycle, *, updater_only=False):
    monkeypatch.setattr(deploy, "_temporary_main", lambda *_: nullcontext(source))
    monkeypatch.setattr(deploy, "_source_modules", lambda *_: (lifecycle, None, None))
    monkeypatch.setattr(deploy, "check", lambda *_: "NOOP" if updater_only else "READY_TO_APPLY")
    monkeypatch.setattr(deploy, "_facts", lambda *_: (updater_only, True, True))
    monkeypatch.setattr(deploy, "_stable_updater_args", lambda *_: object())
    monkeypatch.setattr(deploy, "_source_content_identity", lambda *_: {"backend_sha256": "f" * 64})
    _isolate_forward_host(monkeypatch, deploy)


def _isolate_forward_host(monkeypatch, deploy):
    monkeypatch.setattr(deploy, "_prepare_backend_retirements", lambda *_: [])
    monkeypatch.setattr(deploy, "_strict_database_preflight", lambda *a, **kw: "canonical")
    monkeypatch.setattr(deploy, "_require_acceptance_policy", lambda _, raw: {**raw, "observed": True})
    for name in ("_storage_preflight", "_verify_dependency_compatibility", "_find_source_commit"):
        monkeypatch.setattr(deploy, name, lambda *_: None)


def test_forward_admission_from_f919e27_blocks_unaccepted_return_without_recovery_pin(
        deployment_fixture, tmp_path, monkeypatch, capsys) -> None:
    _compare_forward_refusal(deployment_fixture, tmp_path, monkeypatch, capsys, missing_backup=False)


def test_forward_admission_from_f919e27_blocks_unaccepted_return_with_missing_pinned_backup(
        deployment_fixture, tmp_path, monkeypatch, capsys) -> None:
    _compare_forward_refusal(deployment_fixture, tmp_path, monkeypatch, capsys, missing_backup=True)


def _compare_forward_refusal(deployment_fixture, tmp_path, monkeypatch, capsys, *, missing_backup: bool) -> None:
    deploy, paths, _, _, marker, env, _, calls, *_ = deployment_fixture
    invoke, shas, _ = _stable_rollback_generations(deployment_fixture, monkeypatch, capsys, accept_latest=False)
    origin = Path(deploy.MAIN_ORIGIN)
    deploy._write_config(paths.config, origin, shas[2], paths.owner_uid)
    policy = paths.target("etc/fwrouter/deploy-acceptance.json")
    owner, _, ui = deploy._source_modules(origin, paths)
    original = deploy._read_identity(paths)
    last = original["last_verified_install"]
    acceptance = {"schema": "fwrouter-deploy-acceptance/v1", "xray_image": "sha256:" + "a" * 64,
                  "mihomo_image": "sha256:" + "d" * 64, "ui_port": 5055, "ui_path": "/"}
    backup = tmp_path / "external.bak"
    if missing_backup:
        assert not os.path.lexists(backup)
        acceptance["recovery"] = {"backup_path": str(backup), "backup_sha256": hashlib.sha256(b"snapshot").hexdigest(),
                                  "installed_backend_sha256": last["installed_content"]["backend_sha256"]}
    policy.write_text(json.dumps(acceptance))
    policy.chmod(0o600)
    operation = original["operation"]
    identity_file = deploy._identity_path(paths)
    before = identity_file.read_bytes()
    checkpoint = paths.state_dir / "pending.json"
    protected = {path: path.read_bytes() for path in (checkpoint, marker, env, policy, paths.config)}
    previous_calls = calls.copy()
    assert last["git_sha"] == shas[2] and last["acceptance"]["status"] == "NOT_VERIFIED"
    assert operation["status"] == "VERIFIED_CONTENT" and operation["lifecycle_status"] == "complete"
    assert operation["operation_id"] == last["operation_id"]
    saved = owner._read_checkpoint(checkpoint)
    assert saved["status"] == "complete" and saved["backend_manifest_sha256"] == last["installed_content"]["backend_sha256"]
    assert deploy._rollback_target(original)["source_sha"] == shas[1]
    assert deploy._unaccepted_stable_backend(original) == last["installed_content"]["backend_sha256"]

    # Only the admission and backup gates run with the disposable-target shortcut off.
    old, _ = _load_f919e27(deploy, tmp_path / "historical.py", monkeypatch)
    source = deploy.StableSource(tmp_path, _qualification("d" * 40))
    lifecycle = SimpleNamespace(
        PERSISTENT_TIMERS=(), _traffic_timer_update_required=lambda _: False,
        _preflight_timer_restore=lambda *_: None, _validate_state_dir=lambda _: None,
        _read_checkpoint=owner._read_checkpoint, _backend_manifest=owner._backend_manifest,
        _manifest_digest=owner._manifest_digest)

    def forbidden(*_args, **_kwargs):
        pytest.fail("Forward preflight must not start a process, reserve a backup or publish")

    for module, reason in ((deploy, "qualified recovery backup pin"),
                           (old, "exact accepted current Stable identity")):
        with monkeypatch.context() as isolated:
            isolated.setattr(module, "MAIN_ORIGIN", deploy.MAIN_ORIGIN)
            isolated.setattr(module, "_current_main", lambda: source.commit)
            _isolate_forward_preflight(isolated, module, source, lifecycle)
            isolated.setattr(subprocess, "Popen", forbidden)
            for name in ("_run", "_run_bytes", "_gh_api", "_gh_artifact_zip", "_prepare_managed_backup",
                         "_pin_retired_ui_release", "_self_upgrade", "apply"):
                isolated.setattr(module, name, forbidden)
            if module is deploy:
                isolated.setattr(module, "_write_identity", forbidden)
            error = module.DeploymentIncomplete
            if missing_backup:
                isolated.setattr(module, "_managed_rollback_backup", forbidden)
                error = module.DeploymentError
                reason = "recovery backup could not be read safely"
            with pytest.raises(error, match=reason) as failure:
                module._stable_deploy(deploy.replace(paths, test_driver=False), {"stages": {}},
                                      owner_driver=forbidden, system_driver=forbidden, progress=lambda _: None)
            if missing_backup:
                assert isinstance(failure.value.__cause__, FileNotFoundError)
                assert failure.value.__cause__.filename == str(backup)
                assert not os.path.lexists(backup)
        if module is deploy:
            assert identity_file.read_bytes() == before
            assert deploy._rollback_target(deploy._read_identity(paths)) == original["stable_current"]

    admitted = deploy._read_identity(paths)
    assert admitted == {**original, "stable_admission": source.qualification}
    assert deploy._rollback_target(admitted) is None
    assert deploy._installed_content_identity(origin, paths, owner, ui) == last["installed_content"]
    pinned = identity_file.read_bytes()
    code, report = invoke("--stable", "--check")
    assert code == 3 and report["status"] == "STABLE_RECOVERY_PENDING", report["stages"]
    assert report["storage"]["stable_current"] == shas[1] and report["installed_version"] == shas[2]
    assert report["storage"]["stable_rollback"] is None and report["rollback_database_backup"] == "NOT_VERIFIED"
    assert report["stages"]["Rollback database"]["status"] == "INCOMPLETE"
    recovery = report["stages"]["Recovery"]
    assert recovery["status"] == "INCOMPLETE" and f"--stable to resume {source.commit[:12]}" in recovery["detail"]
    assert "No rollback target" in recovery["detail"] and "return protection is not verified" in recovery["detail"]
    assert identity_file.read_bytes() == pinned and calls == previous_calls
    assert all(path.read_bytes() == content for path, content in protected.items())


def test_stable_handoff_from_f919e27_rechecks_protected_backend_before_apply(
        deployment_fixture, tmp_path, monkeypatch, capsys) -> None:
    """Interrupt a qualified updater replacement, then stop before application publication."""
    from contextlib import closing
    import sqlite3

    from fwrouter_api.db.schema_state import inspect_database_schema

    deploy, paths, _, _, marker, env, _, calls, *_ = deployment_fixture
    _, shas, _ = _stable_rollback_generations(deployment_fixture, monkeypatch, capsys, accept_latest=False)
    origin = Path(deploy.MAIN_ORIGIN)
    deploy._write_config(paths.config, origin, shas[2], paths.owner_uid)
    original = deploy._read_identity(paths)
    installed = original["last_verified_install"]
    digest = installed["installed_content"]["backend_sha256"]
    assert original["stable_current"]["source_sha"] == shas[1] and installed["git_sha"] == shas[2]
    assert deploy._unaccepted_stable_backend(original) == digest
    checkpoint = paths.state_dir / "pending.json"
    owner, component_lock, ui = deploy._source_modules(origin, paths)
    saved = owner._read_checkpoint(checkpoint)
    assert saved["status"] == "complete" and saved["backend_manifest_sha256"] == digest

    # D changes only the backend relative to C. Its updater must be the exact CI checkout blob.
    git = ["/usr/bin/git", "-C", str(origin)]
    relative = "backend/fwrouter_api/__init__.py"
    with (origin / relative).open("a", encoding="utf-8") as stream:
        stream.write("\n# stable-d\n")
    command([*git, "-c", "user.name=FWRouter Test", "-c", "user.email=fwrouter-test@example.invalid",
             "commit", "--quiet", "-m", "stable-d", "--", relative])
    sha = deploy._source_commit(origin, paths.owner_uid)
    command([*git, "update-ref", "refs/heads/main", sha])
    source = deploy.StableSource(origin, _qualification(sha))
    assert deploy._source_content_identity(origin, owner, ui, paths)["backend_sha256"] != digest
    candidate = deploy._git_blob_bytes(ROOT, "HEAD", "installer/local_deploy.py")
    if deploy._git_blob_bytes(origin, sha, "installer/local_deploy.py") != candidate:
        pytest.fail("Disposable Stable candidate differs from the Git checkout")
    wrapper_source = "host/sbin/fwrouter-deploy"
    expected_wrapper = deploy._git_blob_bytes(ROOT, "HEAD", wrapper_source)
    if deploy._git_blob_bytes(origin, sha, wrapper_source) != expected_wrapper:
        pytest.fail("Disposable Stable wrapper differs from the Git checkout")
    candidate_digest = hashlib.sha256(candidate).hexdigest()
    module_path = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    old, old_digest = _load_f919e27(deploy, module_path, monkeypatch)
    module_path.chmod(0o644)
    assert candidate_digest != old_digest
    if deploy._git_blob_bytes(ROOT, INSTALLED_UPDATER_REVISION, wrapper_source) != expected_wrapper:
        pytest.fail("Historical updater wrapper differs from the Git checkout")
    wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
    wrapper.parent.mkdir(exist_ok=True)
    wrapper.write_bytes(expected_wrapper)
    wrapper.chmod(0o755)

    backup = tmp_path / "external.bak"
    backup.touch(mode=0o600)
    with closing(sqlite3.connect(backup)) as db:
        db.executescript((origin / "backend/fwrouter_api/db/schema.sql").read_text(encoding="utf-8"))
    backup_sha = deploy._digest(backup)
    backup_inode = backup.stat().st_ino
    policy = paths.target("etc/fwrouter/deploy-acceptance.json")
    policy.write_text(json.dumps({"schema": "fwrouter-deploy-acceptance/v1", "xray_image": "sha256:" + "a" * 64,
                                  "mihomo_image": "sha256:" + "d" * 64, "ui_port": 5055, "ui_path": "/",
                                  "recovery": {"backup_path": str(backup), "backup_sha256": backup_sha,
                                               "installed_backend_sha256": digest}}))
    policy.chmod(0o600)
    protected = {p: p.read_bytes() for p in (checkpoint, marker, env, policy, paths.config, wrapper, backup)}
    previous_calls = calls.copy()
    lifecycle = SimpleNamespace(
        PERSISTENT_TIMERS=(), _traffic_timer_update_required=lambda _: False, _api_health=lambda: False,
        _preflight_timer_restore=lambda *_: None, _validate_state_dir=lambda _: None,
        _read_checkpoint=owner._read_checkpoint, _backend_manifest=owner._backend_manifest,
        _manifest_digest=owner._manifest_digest, _verified_backend_interpreter=lambda: "fixture-python")

    def forbidden(*_args, **_kwargs):
        pytest.fail("Unexpected process, owner, replacement or publication during Stable handoff")

    # The real updater checks the clean Git root through _run and reads exact blobs directly.
    reads = [["rev-parse", "--show-toplevel"], ["rev-parse", "--show-object-format"],
             ["rev-parse", "--verify", "HEAD^{commit}"],
             ["status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"]]
    popen = subprocess.Popen

    def local_only(argv, **kwargs):
        blob = len(argv) == 6 and argv[3:5] == ["cat-file", "blob"] and argv[5].startswith(sha + ":")
        if (argv[:3] != git or (argv[3:] not in reads and not blob)
                or kwargs.get("shell") or kwargs.get("executable")):
            forbidden()
        return popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_only)
    events = []

    def verify(module, argv, **kwargs):
        if argv[:3] == git and argv[3:] in reads:
            return deploy._run(argv, **kwargs)
        # Stand in for the installed interpreter, not for the updater's file, pin or stamp checks.
        assert argv[:4] == ["fixture-python", "-I", "-B", "-c"]
        if module is old:
            assert "_validate_database_file" in argv[4] and "_hash_regular_file" in argv[4]
            assert argv[5:] == [str(backup), backup_sha, deploy.DEPLOYMENT_LEGACY_SCHEMA27]
        else:
            assert argv[4] == deploy._READ_BACKUP_SNAPSHOT
            assert argv[5:] == [str(backup), deploy.DEPLOYMENT_LEGACY_SCHEMA27, backup_sha]
            # Exercise the new interpreter payload against the disposable SQLite backup.
            with monkeypatch.context() as invocation:
                invocation.setattr(sys, "argv", ["-c", *argv[5:]])
                exec(compile(argv[4], "<backup-check>", "exec"), {})
        assert kwargs == {"timeout": 180, "host_environment": True}
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            assert [row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"]
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            schema = inspect_database_schema(db)
            assert schema["ok"] and schema["actual_schema_version"] == "27" and not schema.get("compatibility_profile")
        assert deploy._digest(backup) == backup_sha
        events.append("verified C")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def isolate(module):
        def selected(_paths, recovery):
            assert recovery == (None if module is old else source.qualification)
            return nullcontext(source)

        _isolate_forward_host(monkeypatch, module)
        monkeypatch.setattr(module, "MAIN_ORIGIN", deploy.MAIN_ORIGIN)
        monkeypatch.setattr(module, "_temporary_main", selected)
        monkeypatch.setattr(module, "_current_main", (lambda: sha) if module is old else forbidden)
        monkeypatch.setattr(module, "_source_modules", lambda *_: (lifecycle, None, ui))
        monkeypatch.setattr(module, "_run", lambda argv, **kw: verify(module, argv, **kw))
        for name in ("_run_bytes", "_gh_api", "_gh_artifact_zip", "_managed_rollback_backup",
                     "_prepare_managed_backup", "_pin_retired_ui_release", "_read_health", "_native_acceptance", "apply"):
            monkeypatch.setattr(module, name, forbidden)

    def forward(module, result):
        module._stable_deploy(deploy.replace(paths, test_driver=False), result, owner_driver=forbidden,
                              system_driver=forbidden, progress=lambda _: None)

    isolate(old)
    write = old._write_identity

    def interrupt_completion(target, record):
        if record["operation"].get("kind") == "self_upgrade":
            if record["operation"]["status"] == "COMPLETE":
                events.append("interrupted")
                raise KeyboardInterrupt
            events.append("pending")
        return write(target, record)

    monkeypatch.setattr(old, "_write_identity", interrupt_completion)
    first = {"stages": {}}
    with pytest.raises(KeyboardInterrupt):
        forward(old, first)
    assert first["backup"]["status"] == "REUSED" and events == ["verified C", "pending", "interrupted"]
    resumed = _load_checked_updater(module_path, "test_stable_handoff_candidate", candidate_digest, monkeypatch)
    apply_candidate = resumed.apply
    isolate(resumed)
    monkeypatch.setattr(resumed, "_atomic_replace_module", forbidden)
    pending = resumed._read_identity(paths)
    transition = pending["operation"]
    assert transition["kind"] == "self_upgrade" and transition["status"] == "PENDING"
    assert transition["source_sha"] == sha and transition["old_module_sha256"] == old_digest
    assert transition["candidate_module_sha256"] == candidate_digest
    assert pending == {**original, "stable_admission": source.qualification, "operation": transition}
    identity = resumed._identity_path(paths)
    before = identity.read_bytes()
    held = backup.rename(tmp_path / "held.bak")
    try:
        with monkeypatch.context() as missing:
            missing.setattr(resumed, "_self_upgrade", forbidden)
            missing.setattr(resumed, "_write_identity", forbidden)
            with pytest.raises(resumed.DeploymentError, match="recovery backup could not be read safely"):
                forward(resumed, {"stages": {}})
    finally:
        held.rename(backup)
    assert identity.read_bytes() == before and backup.stat().st_ino == backup_inode
    assert events == ["verified C", "pending", "interrupted"]

    class BeforeApply(Exception):
        pass

    before_apply = []

    def stop(selected, root, commit, *, checked_recovery, **_kwargs):
        assert selected.stable_source == source and root == origin and commit == sha
        policy_snapshot = resumed._read_acceptance_policy(paths)
        assert checked_recovery == (policy_snapshot, resumed._recovery_backup_stamp(paths, policy_snapshot, digest))
        before_apply.append((selected, checked_recovery))
        events.append("before apply")
        raise BeforeApply

    monkeypatch.setattr(resumed, "apply", stop)
    retry = {"stages": {}}
    with pytest.raises(BeforeApply):
        forward(resumed, retry)
    assert retry["backup"]["status"] == "REUSED"
    assert events == ["verified C", "pending", "interrupted", "verified C", "before apply"]
    final = resumed._read_identity(paths)
    operation = final["operation"]
    assert operation["kind"] == "self_upgrade" and operation["status"] == "COMPLETE"
    assert operation["operation_id"] == transition["operation_id"] and operation["source_sha"] == sha
    updater = final["components"]["updater"]
    assert updater["source_sha"] == sha and updater["installed_sha256"] == candidate_digest
    assert final == {**pending, "operation": operation, "components": {**original["components"], "updater": updater}}

    # D's updater is complete, but C is still installed. A retry must recheck C without repeating D1.
    completed = identity.read_bytes()
    prior_events = events.copy()

    def assert_unchanged():
        assert identity.read_bytes() == completed and backup.stat().st_ino == backup_inode
        assert resumed._installed_content_identity(origin, paths, owner, ui) == installed["installed_content"]
        assert module_path.read_bytes() == candidate and calls == previous_calls
        assert all(p.read_bytes() == content for p, content in protected.items())

    assert_unchanged()
    monkeypatch.setattr(resumed, "_write_identity", forbidden)
    monkeypatch.setattr(resumed, "_self_upgrade", forbidden)
    refused = {"stages": {}}
    held = backup.rename(tmp_path / "held.bak")
    try:
        with pytest.raises(resumed.DeploymentError) as error:
            forward(resumed, refused)
        assert str(error.value) == "recovery backup could not be read safely"
        cause = error.value.__cause__
        assert isinstance(cause, FileNotFoundError) and cause.filename == str(backup)
        assert "backup" not in refused and "Updater" not in refused["stages"]
        assert events == prior_events
    finally:
        held.rename(backup)
    assert_unchanged()

    restored = {"stages": {}}
    with pytest.raises(BeforeApply):
        forward(resumed, restored)
    assert events == prior_events + ["verified C", "before apply"]
    assert restored["backup"]["status"] == "REUSED" and "Updater" not in restored["stages"]
    assert restored["source_commit"] == sha and restored["qualification"] == source.qualification
    assert_unchanged()

    # Resume a transferred checkpoint with C still installed. The verified backup
    # becomes unusable while taking the publication lock, after the last full read.
    selected, guard = before_apply[-1]
    target = owner._backend_manifest(origin / "backend")
    target_digest = owner._manifest_digest(target)
    transfer_id = str(uuid.uuid4())
    transfer_file = tmp_path / "transferred.json"
    transfer_file.write_text(json.dumps({
        **saved, "status": "pending", "operation_id": transfer_id, "backend_manifest": target,
        "backend_manifest_sha256": target_digest, "initial_backend_manifest_sha256": digest,
        "source_transitions": [{"from_manifest_sha256": digest, "to_manifest_sha256": target_digest,
                                "operation_id": transfer_id, "created_at": saved["created_at"]}],
    }))
    transfer_file.chmod(0o600)
    transferred = owner._read_checkpoint(transfer_file)
    sidecar = backup.with_name(backup.name + "-wal")
    attempts = []
    acquire = resumed._component_lock

    def invalidate(lock_module, target_paths):
        sidecar.touch()
        return acquire(lock_module, target_paths)

    with monkeypatch.context() as locked:
        locked.setattr(owner, "_read_checkpoint", lambda _: transferred)
        locked.setattr(resumed, "_source_modules", lambda *_: (owner, component_lock, ui))
        locked.setattr(resumed, "_component_lock", invalidate)
        locked.setattr(resumed, "_record_operation", lambda *a, **kw: attempts.append(a[8]))
        locked.setattr(resumed, "_normalize_legacy_ui", forbidden)
        locked.setattr(resumed, "_run_installer", forbidden)
        with pytest.raises(resumed.DeploymentError, match="SQLite sidecar"):
            apply_candidate(resumed.replace(selected, test_driver=True), origin, sha,
                            owner_driver=forbidden, system_driver=forbidden, checked_recovery=guard)
    assert attempts == ["FAILED"] and sidecar.is_file()
    assert_unchanged()


@pytest.mark.parametrize(("case", "expected"), [
    ("no-policy", []), ("wrong-pin", []), ("unsafe-mode", []), ("missing-file", []),
    ("dangling-sidecar", []),
    ("backend-is-current", []), ("corrupt", ["verify"]),
    ("replaced", ["verify", "lock"]), ("sidecar", ["verify", "lock"]),
    ("policy", ["verify", "lock"]), ("manifest", ["verify", "lock"]),
    ("identity", ["verify", "lock"]), ("became-unaccepted", ["lock"]),
    ("valid", ["verify", "lock", "write", "verify", "publish"]),
    ("changed-after-admission", ["verify", "lock", "write", "verify"]),
    ("sidecar-during-final-check", ["verify", "lock", "write", "verify"]),
    ("policy-after-upgrade", ["verify", "lock", "write", "verify", "publish"]),
    ("resuming", ["lock", "verify", "publish"]), ("updater-only", ["lock", "write", "publish"]),
    ("same-backend", ["lock", "write", "verify", "publish"]),
])
def test_unaccepted_stable_forward_checks_external_backup_before_admission(
        tmp_path, monkeypatch, case, expected) -> None:
    # Exercise the real Stable preflight, component mutex, policy and file gates on a disposable target.
    # Do not use the test driver: it deliberately skips recovery verification.
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_admission", MODULE)
    deploy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, deploy)
    spec.loader.exec_module(deploy)
    paths = deploy.Paths(target_root=tmp_path, state_dir=tmp_path / "state", owner_uid=os.geteuid(),
                         config=tmp_path / "config", test_driver=False)
    paths.target("opt").mkdir(mode=0o755)
    source = deploy.StableSource(tmp_path, _qualification("f" * 40))
    installed, current = "b" * 64, "c" * 64
    actual = current if case == "backend-is-current" else installed
    last = {"mode": "STABLE", "acceptance": {"status": "NOT_VERIFIED"},
            "installed_content": {"backend_sha256": installed}, "git_sha": "b" * 40}
    identity = {"last_verified_install": last,
                "stable_current": {"source_sha": "c" * 40, "installed_content": {"backend_sha256": current}}}
    if case == "resuming":
        identity["stable_admission"] = source.qualification
    accepted = identity["stable_current"]
    if case in {"same-backend", "became-unaccepted"}:
        identity["stable_current"] = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": installed}}

    backup = tmp_path / "external.bak"
    backup.write_bytes(b"snapshot")
    backup.chmod(0o644 if case == "unsafe-mode" else 0o600)
    policy = {"schema": "fwrouter-deploy-acceptance/v1", "xray_image": "sha256:" + "a" * 64,
              "mihomo_image": "sha256:" + "d" * 64, "ui_port": 5055, "ui_path": "/",
              "recovery": {"backup_path": str(backup), "backup_sha256": hashlib.sha256(b"snapshot").hexdigest(),
                           "installed_backend_sha256": current if case == "wrong-pin" else installed}}
    policy_path = paths.target("etc/fwrouter/deploy-acceptance.json")
    if case != "no-policy":
        policy_path.parent.mkdir(parents=True)
        policy_path.write_text(json.dumps(policy))
        policy_path.chmod(0o600)
    if case == "missing-file":
        backup.unlink()
    if case == "dangling-sidecar":
        backup.with_name(backup.name + "-wal").symlink_to(tmp_path / "missing")
    if case == "corrupt":
        backup.write_bytes(b"invalid")

    events = []
    writes = []
    expected_admission = json.loads(json.dumps({**identity, "stable_admission": source.qualification}))
    mutex = deploy._configuration_component_lock

    if case == "replaced":
        verifier = deploy._verify_backend_recovery

        def replace_after_verification(*args):
            result = verifier(*args)
            replacement = tmp_path / "replacement"
            shutil.copyfile(backup, replacement)
            replacement.chmod(0o600)
            replacement.replace(backup)
            return result

        monkeypatch.setattr(deploy, "_verify_backend_recovery", replace_after_verification)

    @contextmanager
    def lock(target):
        events.append("lock")
        if case == "identity":
            identity["last_verified_install"] = {**last, "acceptance": {"status": "VERIFIED"}}
        if case == "became-unaccepted":
            identity["stable_current"] = accepted
        with mutex(target):
            yield

    def current_main():
        nonlocal actual
        if case == "manifest":
            actual = current
        if case == "sidecar":
            backup.with_name(backup.name + "-wal").touch()
        if case == "policy":
            policy_path.write_text(json.dumps({**policy, "ui_port": 5056}))
        return source.commit

    def verify(argv, **kwargs):
        # Stand in for the installed SQLite owner, not the updater's pin/stamp checks.
        assert argv == ["fixture-python", "-I", "-B", "-c", deploy._READ_BACKUP_SNAPSHOT,
                        str(backup), deploy.DEPLOYMENT_LEGACY_SCHEMA27, policy["recovery"]["backup_sha256"]]
        events.append("verify")
        failed = hashlib.sha256(backup.read_bytes()).hexdigest() != argv[-1]
        if case == "sidecar-during-final-check" and writes:
            backup.with_name(backup.name + "-wal").touch()
        return subprocess.CompletedProcess(argv, int(failed), "", "")

    def write(_paths, record):
        assert record["stable_admission"] == source.qualification
        writes.append(json.loads(json.dumps(record)))
        events.append("write")
        if case == "changed-after-admission":
            backup.write_bytes(b"changed")

    class BeforePublication(Exception):
        pass

    def publish(*_):
        events.append("publish")
        if case == "policy-after-upgrade":
            policy_path.write_text(json.dumps({**policy, "ui_port": 5056}))
            return
        raise BeforePublication

    lifecycle = SimpleNamespace(
        PERSISTENT_TIMERS=(), _traffic_timer_update_required=lambda _: False,
        _preflight_timer_restore=lambda *_: None, _validate_state_dir=lambda _: None,
        _backend_manifest=lambda _: actual, _manifest_digest=lambda manifest: manifest,
        _verified_backend_interpreter=lambda: "fixture-python")
    monkeypatch.setattr(deploy, "_read_identity", lambda _: dict(identity))
    monkeypatch.setattr(deploy, "_write_identity", write)
    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_current_main", current_main)
    _isolate_forward_preflight(monkeypatch, deploy, source, lifecycle, updater_only=case == "updater-only")
    monkeypatch.setattr(deploy, "_self_upgrade", publish)
    monkeypatch.setattr(deploy, "_managed_rollback_backup", lambda *_: pytest.fail("unexpected backup reservation"))
    monkeypatch.setattr(deploy, "apply", lambda *a, **kw: pytest.fail("unexpected lifecycle stop"))
    monkeypatch.setattr(deploy, "_run", verify)

    result = {"stages": {}}
    error = deploy.DeploymentError if case in {"unsafe-mode", "missing-file", "corrupt", "sidecar",
                                              "dangling-sidecar", "sidecar-during-final-check",
                                              "changed-after-admission"} else deploy.DeploymentIncomplete
    stops_at_upgrade = "publish" in expected and case != "policy-after-upgrade"
    with pytest.raises(BeforePublication if stops_at_upgrade else error):
        deploy._stable_deploy(paths, result, owner_driver=None, system_driver=None, progress=lambda _: None)
    assert events == expected
    if case == "sidecar-during-final-check":
        assert writes == [expected_admission]
    if case in {"valid", "resuming"}:
        assert result["backup"]["status"] == "REUSED"
    if case == "no-policy":
        assert deploy._rollback_target(identity) == identity["stable_current"]


@pytest.mark.parametrize(("accepted", "change_backend"), [
    pytest.param(False, True, id="False"),
    pytest.param(True, True, id="True"),
    pytest.param(False, False, id="unaccepted-ui-only"),
])
def test_stable_content_noop_reports_only_the_installed_application_pin(
        deployment_fixture, monkeypatch, capsys, accepted, change_backend) -> None:
    deploy, paths, _, _, _, _, _, calls, *_ = deployment_fixture
    invoke, shas, proof = _stable_rollback_generations(
        deployment_fixture, monkeypatch, capsys, accept_latest=accepted, change_backend=change_backend)
    proof.update(status="PASS", reason=None)
    initial = deploy._read_identity(paths)
    before = calls.copy()
    origin = Path(deploy.MAIN_ORIGIN)
    if not accepted:
        monkeypatch.setattr(deploy, "_cleanup_retired_ui",
                            lambda *_: pytest.fail("no cleanup before application acceptance"))
    if not accepted and change_backend:
        # The qualified SHA and actual files match, but the recorded vector does
        # not. A fresh proof for these files must not attest the recorded vector.
        stale = json.loads(json.dumps(initial))
        wrong_ui = initial["stable_current"]["installed_content"]["ui_sha256"]
        assert wrong_ui != initial["last_verified_install"]["installed_content"]["ui_sha256"]
        for field in ("source_content", "installed_content"):
            stale["last_verified_install"][field]["ui_sha256"] = wrong_ui
        stale["operation"]["source_content"]["ui_sha256"] = wrong_ui
        stale["components"]["ui"]["installed_sha256"] = wrong_ui
        deploy._write_identity(paths, stale)
        pinned = deploy._identity_path(paths).read_bytes()
        code, refused = invoke("--stable")
        assert code == 3 and refused["result"] == "INCOMPLETE" and refused["content_noop"]
        assert refused["source_commit"] == refused["installed_version"] == shas[2]
        assert refused["native_proof"]["status"] == "PASS" and refused["acceptance"]["status"] == "NOT_VERIFIED"
        assert refused["stages"]["Identity"]["status"] == "INCOMPLETE"
        assert refused["deployment_identity"] == stale and deploy._identity_path(paths).read_bytes() == pinned
        assert calls == before
        deploy._write_identity(paths, initial)

    def updater(_paths, source, commit, _args):
        module = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
        wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
        wrapper.parent.mkdir(exist_ok=True)
        module.write_bytes((source / "installer/local_deploy.py").read_bytes())
        module.chmod(0o644)
        wrapper.write_bytes((source / "host/sbin/fwrouter-deploy").read_bytes())
        wrapper.chmod(0o755)
        record = deploy._read_identity(paths)
        record["operation"] = {
            "kind": "self_upgrade", "status": "COMPLETE", "source_sha": commit,
            "operation_id": str(uuid.uuid4()), "candidate_module_sha256": deploy._digest(module),
            "old_module_sha256": "b" * 64, "wrapper_sha256": deploy._digest(wrapper), "verifier_sources": [],
            "acceptance": {"status": "NOT_VERIFIED"}}
        deploy._write_identity(paths, record)

    for relative in ("installer/README.md", "installer/local_deploy.py"):
        with (origin / relative).open("a", encoding="utf-8") as stream:
            stream.write("\n# non-application change\n")
        command(["/usr/bin/git", "-C", str(origin), "-c", "user.name=FWRouter Test",
                 "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", relative, "--", relative])
        selected = command(["/usr/bin/git", "-C", str(origin), "rev-parse", "HEAD"]).stdout.strip()
        command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", selected])
        changing_updater = relative.endswith(".py")
        if changing_updater:
            monkeypatch.setattr(deploy, "_stable_updater_args", lambda *_: object())
            monkeypatch.setattr(deploy, "_self_upgrade", updater)
        code, result = invoke("--stable")
        assert code == (0 if accepted else 3), result["stages"]
        assert result["content_noop"] and result["native_proof"]["status"] == "PASS"
        assert result["source_commit"] == selected and result["installed_version"] == shas[2]
        assert result["components"]["updated"] == (["Updater"] if changing_updater else [])
        assert result["acceptance"]["status"] == ("VERIFIED" if accepted else "NOT_VERIFIED")
        if accepted:
            assert shas[2][:12] in result["stages"]["Acceptance"]["detail"]
        assert result["result"] == (("SUCCESS" if changing_updater else "NOOP") if accepted else "INCOMPLETE")
        final = deploy._read_identity(paths)
        assert result["deployment_identity"] == final
        assert all(final[key] == initial[key] for key in ("last_verified_install", "stable_current", "stable_previous"))
        assert result["storage"]["stable_current"] == initial["stable_current"]["source_sha"]
        assert calls == before
        deploy._emit_result(result, as_json=False)
        output = capsys.readouterr().out
        assert ("Active Stable: " + shas[2][:12] in output) is accepted
        assert "Active Stable: " + selected[:12] not in output
        assert "Installed Stable acceptance: " + result["acceptance"]["status"] in output

    # A verified copy for B (or no backend change) does not prove that C can be retired.
    deploy._write_config(paths.config, origin, selected, paths.owner_uid)
    target = deploy._rollback_target(final)
    assert target["source_sha"] == shas[1]
    backend = target["installed_content"]["backend_sha256"]
    assert (backend != final["last_verified_install"]["installed_content"]["backend_sha256"]) is change_backend
    verified = []
    if change_backend:
        candidate = {"id": "c" * 32, "source_sha": shas[1], "schema": 27, "backend_sha256": backend,
                     "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
        if accepted:
            # A and B share a backend. A's pin cannot protect the selected return to B.
            assert shas[0] != shas[1]
            assert not {"database_rollback", "dev_baseline_backup", "database_rollback_candidate"} & final.keys()
            assert "recovery" not in deploy._read_acceptance_policy(paths)
            stale = {**final, "database_rollback_candidate": {**candidate, "source_sha": shas[0]}}
            deploy._write_identity(paths, stale)
            assert deploy._read_identity(paths) == stale
            pinned = deploy._identity_path(paths).read_bytes()
            with monkeypatch.context() as audit:
                audit.setattr(deploy, "_write_identity", lambda *_: pytest.fail("unexpected identity write"))
                audit.setattr(deploy, "_validate_managed_backup", lambda *_: pytest.fail("wrong generation"))
                code, check = invoke("--stable", "--check")
            assert code == 3 and check["status"] == check["result"] == "INCOMPLETE"
            assert check["deployment_identity"] == stale and deploy._identity_path(paths).read_bytes() == pinned
            assert calls == before and check["acceptance"]["status"] == "VERIFIED"
            assert check["installed_version"] == check["storage"]["stable_current"] == shas[2]
            assert check["storage"]["stable_previous"] == check["storage"]["stable_rollback"] == shas[1]
            assert check["rollback_database_backup"] == "INCOMPLETE"
            stages = check["stages"]
            assert stages["Rollback database"] == {
                "status": "INCOMPLETE", "detail": "required return backup is missing or invalid"}
            assert all(row["status"] in {"PASS", "SKIP"} for name, row in stages.items()
                       if name != "Rollback database")
            assert all(stages[name]["status"] == "PASS" for name in ("Identity", "Updater", "Native proof"))
            assert check["health"]["API"]["status"] == check["health"]["Runtime"]["status"] == "PASS"
            deploy._emit_result(check, as_json=False)
            lines = capsys.readouterr().out.splitlines()
            assert f"Active Stable: {shas[2][:12]}" in lines
            assert "Installed Stable acceptance: VERIFIED" in lines
            assert f"Stable rollback: {shas[1][:12]}" in lines
            assert "Rollback database backup: INCOMPLETE" in lines

        final["database_rollback_candidate"] = candidate
        deploy._write_identity(paths, final)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda _p, _l, pin: verified.append(pin))
    write_identity = deploy._write_identity
    monkeypatch.setattr(deploy, "_write_identity", lambda *_: pytest.fail("unexpected identity write"))
    identity = deploy._identity_path(paths).read_bytes()
    code, report = invoke("--stable", "--check")
    stages = report["stages"]
    assert report["deployment_identity"] == final and report["installed_version"] == shas[2]
    assert report["acceptance"]["status"] == ("VERIFIED" if accepted else "NOT_VERIFIED")
    assert report["storage"]["stable_rollback"] == shas[1]
    assert all(stages[name]["status"] == "PASS" for name in ("Identity", "Updater", "Native proof"))
    assert report["rollback_database_backup"] == ("VERIFIED" if change_backend else "NOT_REQUIRED")
    assert stages["Rollback database"]["status"] == ("PASS" if change_backend else "SKIP")
    assert verified == ([candidate] if change_backend else [])
    assert all(row["status"] in {"PASS", "SKIP"} for name, row in stages.items() if name != "Stable rollback")
    assert all(row["status"] == "PASS" for row in report["health"].values())
    assert deploy._identity_path(paths).read_bytes() == identity and calls == before
    if accepted:
        assert code == 0 and report["status"] == "CHECKED" and "Stable rollback" not in stages
        pin = final["stable_current"]
        mismatched = {**final, "stable_current": {**pin, "proof_sha256": "0" * 64}}
        write_identity(paths, mismatched)
        mismatched_bytes = deploy._identity_path(paths).read_bytes()
        verified.clear()
        code, mismatch = invoke("--stable", "--check")
        assert code == 3 and mismatch["status"] == mismatch["result"] == "INCOMPLETE"
        assert mismatch["acceptance"]["status"] == "NOT_VERIFIED"
        assert mismatch["stages"] == {**stages, "Stable rollback": {
            "status": "INCOMPLETE",
            "detail": "rollback blocked: installed Stable acceptance proof differs from its current pin",
        }}
        assert mismatch["health"] == report["health"] and mismatch["native_proof"] == report["native_proof"]
        assert mismatch["storage"] == report["storage"]
        assert mismatch["rollback_database_backup"] == "VERIFIED" and verified == [candidate]
        assert mismatch["deployment_identity"] == mismatched
        assert deploy._identity_path(paths).read_bytes() == mismatched_bytes and calls == before
        return
    assert code == 3 and report["status"] == report["result"] == "INCOMPLETE"
    assert stages["Stable rollback"]["status"] == "INCOMPLETE"
    assert "VERIFIED_CONTENT" in stages["Stable rollback"]["detail"]
    code, blocked = invoke("--rollback")
    assert code == 3 and blocked["source_commit"] == shas[1]
    assert blocked["stages"]["CI"] == {
        "status": "INCOMPLETE", "detail": "Stable rollback requires a completed, content-verified installation."}
    assert deploy._identity_path(paths).read_bytes() == identity and calls == before

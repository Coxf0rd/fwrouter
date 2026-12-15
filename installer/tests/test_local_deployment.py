"""Public deployment command regressions using disposable installer targets."""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
import hashlib
import fcntl
import os
from pathlib import Path
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from types import SimpleNamespace
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "installer" / "install.sh"
MODULE = ROOT / "installer" / "local_deploy.py"
INSTALLED_UPDATER_REVISION = "f919e27f182293b8c395096fe2cca7d3615f30d2"


def command(argv: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess:
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=timeout, check=False)
    assert result.returncode == 0, result.stderr[-4000:]
    return result


def fd_identity(fd: int) -> tuple[int, int, int] | None:
    try:
        info = os.fstat(fd)
    except OSError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def cleanup_test_tmp_path(tmp_path: Path) -> None:
    """Remove this test's disposable clones and installer targets promptly."""
    if tmp_path.is_symlink():
        raise AssertionError("pytest temporary test root must not be a symlink")
    if tmp_path.exists():
        shutil.rmtree(tmp_path)


def pristine_checkout(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    command(["/usr/bin/git", "clone", "--no-hardlinks", "--quiet", str(ROOT), str(source)])
    return source


def installed_command(tmp_path: Path) -> tuple[Path, Path, Path]:
    target = tmp_path / "target"
    (target / "opt").mkdir(parents=True)
    (target / "etc/systemd/system").mkdir(parents=True)
    (target / "usr/local/libexec/fwrouter").mkdir(parents=True)
    command(["sh", str(INSTALLER), "--deploy", "--component", "deploy", "--target", str(target)])
    module = target / "usr/local/libexec/fwrouter/local_deploy.py"
    wrapper = target / "usr/local/sbin/fwrouter-deploy"
    assert module.is_file()
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o755
    return target, module, wrapper


def test_component_install_and_real_check_entrypoint_are_local_and_read_only(
        tmp_path: Path, request) -> None:
    request.addfinalizer(lambda: cleanup_test_tmp_path(tmp_path))
    target, module, wrapper = installed_command(tmp_path)
    source = pristine_checkout(tmp_path)
    sys.path.insert(0, str(module.parent))
    import local_deploy

    guarded = source / "README.md"
    guarded.chmod(0o664)
    with pytest.raises(local_deploy.DeploymentError, match="writable entry"):
        local_deploy._source_commit(source, os.geteuid())
    guarded.chmod(0o644)

    paths = local_deploy.Paths(config=target / "etc/fwrouter/deploy-source.json",
                               target_root=target, state_dir=target / "var/lib/fwrouter-v2/state/controlled-rollout",
                               owner_uid=os.geteuid(), test_driver=True)
    assert local_deploy.main(["--configure-source", str(source)], paths_override=paths) == 0
    config_before = paths.config.read_bytes()
    marker = target / "var/lib/fwrouter-v2/operator-state"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"durable-state\x00preserved")
    before = marker.read_bytes()
    driver = (
        "import sys; from pathlib import Path; import local_deploy; "
        "root=Path(sys.argv[1]); p=local_deploy.Paths(config=root/'etc/fwrouter/deploy-source.json', "
        "target_root=root, state_dir=root/'var/lib/fwrouter-v2/state/controlled-rollout', "
        "owner_uid=__import__('os').geteuid(), test_driver=True, api_healthy=False); "
        "raise SystemExit(local_deploy.main(['--check', '--json'], paths_override=p))"
    )
    result = subprocess.run([sys.executable, "-c", driver, str(target)], cwd=module.parent,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    assert result.returncode == 0, result.stderr
    check_result = json.loads(result.stdout.splitlines()[-1])
    assert check_result["status"] == "READY_TO_APPLY"
    assert check_result["deployment_identity"] == {
        "status": "UNKNOWN", "reason": "legacy_install_without_identity_record"}
    assert paths.config.read_bytes() == config_before
    assert marker.read_bytes() == before
    assert not paths.state_dir.exists()
    assert wrapper.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    assert "/usr/bin/python3 -I -B " in wrapper.read_text(encoding="utf-8")
    paths.config.write_text("{}\n", encoding="utf-8")
    error_result = subprocess.run([sys.executable, "-c", driver, str(target)], cwd=module.parent,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    assert error_result.returncode == 1
    assert "source config" in error_result.stderr
    paths.config.write_bytes(config_before)


def test_dev_captures_dirty_untracked_content_without_runtime_or_remote_calls(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    tracked = source / "ui/index.html"
    tracked.write_text("Development content\n")
    untracked = source / "ui/staged-development.js"
    untracked.write_text("console.log('first')\n")
    index = source / ".git/index"
    index_before = index.read_bytes()
    monkeypatch.setattr(deploy, "_gh_api", lambda *args: pytest.fail("Development queried GitHub"))
    monkeypatch.setattr(deploy, "_read_identity", lambda *args: pytest.fail("Development read Stable identity"))
    first = deploy._development_source(source)
    assert first["dirty"] is True
    assert first["provenance"] == "local_development_worktree"
    assert not paths.state_dir.exists()
    untracked.write_text("console.log('second')\n")
    second = deploy._development_source(source)
    assert first["content_sha256"] != second["content_sha256"]
    assert first["git_sha"] == second["git_sha"]
    assert index.read_bytes() == index_before
    assert tracked.read_text() == "Development content\n"


def test_dev_rejects_change_between_fenced_content_passes(deployment_fixture, monkeypatch) -> None:
    deploy, _paths, _, source, *_ = deployment_fixture
    extra = source / "ui/volatile.js"
    extra.write_text("before")
    collect = deploy._dev_content

    def mutate_after_capture(*args):
        result = collect(*args)
        extra.write_text("after")
        return result

    monkeypatch.setattr(deploy, "_dev_content", mutate_after_capture)
    with pytest.raises(deploy.DeploymentError, match="changed during capture"):
        deploy._development_source(source)


def test_dev_capture_does_not_admit_a_snapshot_after_source_mutation(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True)
    extra = source / "ui/capture-race.js"
    extra.write_text("original\n")
    collect = deploy._dev_content

    def read_after_mutation(*args, **kwargs):
        extra.write_text("changed during capture\n")
        return collect(*args, **kwargs)

    monkeypatch.setattr(deploy, "_dev_content", read_after_mutation)
    with pytest.raises(deploy.DeploymentError, match="changed during snapshot"):
        deploy._dev_snapshot_capture(source, paths)
    assert not list((paths.state_dir / "dev-snapshots").glob("*.tar*"))
    assert not (paths.state_dir / "deployment-identity.json").exists()


def test_dev_snapshot_rejects_insufficient_space_before_durable_capture(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(deploy.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0))

    with pytest.raises(deploy.DeploymentIncomplete, match="Temporary storage is insufficient"):
        deploy._dev_snapshot_capture(source, paths)
    assert not (paths.state_dir / "dev-snapshots").exists()
    assert not (paths.state_dir / "deployment-identity.json").exists()


def _qualification(sha):
    return {"source_sha": sha, "run_id": 101, "run_attempt": 2, "artifact_id": 303,
            "artifact_digest": "sha256:" + "a" * 64}


@pytest.mark.parametrize("scenario", ["valid", "missing_run", "failed_run", "pending_run", "stale_artifact",
                                     "incomplete_jobs", "forged_metadata", "invalid_bundle"])
def test_automatic_stable_qualification_rejects_unqualified_evidence(
        deployment_fixture, monkeypatch, tmp_path, scenario) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    sha = deploy._source_commit(source, paths.owner_uid)
    expected = _qualification(sha)
    run = {"id": 101, "run_attempt": 2, "event": "push", "head_branch": "main", "head_sha": sha,
           "status": "completed", "conclusion": "success", "path": deploy.MAIN_WORKFLOW,
           "repository": {"full_name": "Coxf0rd/fwrouter"}}
    if scenario == "failed_run":
        run["conclusion"] = "failure"
    if scenario == "pending_run":
        run.update(status="in_progress", conclusion=None)
    artifact = {"id": 303, "expired": scenario == "stale_artifact", "digest": expected["artifact_digest"],
                "name": f"fwrouter-main-evidence-{sha}-101-2", "workflow_run":
                    {"id": 101, "head_sha": "b" * 40 if scenario == "forged_metadata" else sha, "head_branch": "main"}}
    calls = []

    def provider(endpoint):
        calls.append(endpoint)
        if "/workflows/" in endpoint:
            rows = [] if scenario == "missing_run" else [run]
            return {"total_count": len(rows), "workflow_runs": rows}
        if endpoint.endswith("/101"):
            return run
        if "/attempts/2/jobs" in endpoint:
            return {"total_count": 2 if scenario == "incomplete_jobs" else 1,
                    "jobs": [{"name": "Affected L0-L5 with hosted profiles",
                              "status": "completed", "conclusion": "success"}]}
        if "/101/artifacts" in endpoint:
            return {"total_count": 1, "artifacts": [artifact]}
        if endpoint.endswith("/artifacts/303"):
            return artifact
        if endpoint.endswith("/commits/main"):
            return {"sha": sha}
        pytest.fail(f"unexpected GitHub read {endpoint}")

    verified = []

    def verify_bundle(*args):
        verified.append(args[-1])
        if scenario == "invalid_bundle":
            raise deploy.DeploymentError("offline bundle failed")

    monkeypatch.setattr(deploy, "_gh_api", provider)
    monkeypatch.setattr(deploy, "_verify_main_bundle", verify_bundle)
    if scenario == "valid":
        assert deploy._stable_qualification(source, sha, tmp_path, paths.owner_uid) == expected
        assert verified == [expected]
        assert len([call for call in calls if "/attempts/2/jobs" in call]) == 2
    else:
        with pytest.raises(deploy.DeploymentError):
            deploy._stable_qualification(source, sha, tmp_path, paths.owner_uid)


def test_stable_eligibility_report_keeps_noop_and_health_separate(deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, _marker, _env, _active, calls, owner_driver, system_driver = deployment_fixture
    source = pristine_checkout(old_source.parent / "selected")
    sha = deploy._source_commit(source, paths.owner_uid)
    evidence = _qualification(sha)
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)

    @contextmanager
    def fixture_source(_paths, recovery):
        assert recovery is None
        yield deploy.StableSource(source, evidence)

    monkeypatch.setattr(deploy, "_temporary_main", fixture_source)
    args = ["--stable", "--json"]
    assert deploy.main(args, paths_override=paths, owner_driver=owner_driver, system_driver=system_driver) == 3
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "INCOMPLETE"
    assert first["stages"]["CI"]["status"] == "PASS"
    assert first["installed_content"] == "VERIFIED"
    assert first["native_proof"]["status"] == "NOT_VERIFIED"
    assert first["installed_version"] == sha
    assert first["deployment_identity"]["last_verified_install"]["path"] == deploy.MAIN_ORIGIN
    assert str(source) not in json.dumps(first["deployment_identity"])
    assert "stable_admission" not in first["deployment_identity"]
    before = calls.copy()
    assert deploy.main(args, paths_override=paths, owner_driver=owner_driver, system_driver=system_driver) == 3
    second = json.loads(capsys.readouterr().out)
    assert second["content_noop"] is True and second["installed_content"] == "VERIFIED"
    assert calls == before
    unhealthy = deploy.replace(paths, runtime_healthy=False)
    assert deploy.main(args, paths_override=unhealthy) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "FAILED" and failure["acceptance"]["status"] == "NOT_VERIFIED"
    assert calls == before

    # A fresh proof can pass a read-only check, but only the exact-source retry can accept it.
    deploy._write_config(paths.config, source, sha, paths.owner_uid)
    proof = {"status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64}
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: dict(proof))
    record = deploy._read_identity(paths)
    assert deploy.main([*args, "--check"], paths_override=paths) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["native_proof"]["status"] == "PASS"
    assert checked["acceptance"]["status"] == "NOT_VERIFIED"
    assert deploy._read_identity(paths) == record
    assert deploy.main(args, paths_override=paths) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["content_noop"] and retry["acceptance"]["status"] == "VERIFIED"
    assert retry["storage"]["stable_current"] == sha
    assert retry["deployment_identity"] == deploy._read_identity(paths)
    assert calls == before

    # Losing fresh proof does not revoke the installed pin or verify this attempt.
    accepted = deploy._identity_path(paths).read_bytes()
    proof = {"status": "NOT_VERIFIED", "reason": "fresh proof unavailable"}
    assert deploy.main(args, paths_override=paths) == 3
    incomplete = json.loads(capsys.readouterr().out)
    assert incomplete["result"] == incomplete["status"] == "INCOMPLETE" and incomplete["content_noop"]
    assert incomplete["source_commit"] == incomplete["installed_version"] == sha
    assert incomplete["stages"]["Identity"]["status"] == "PASS"
    assert incomplete["native_proof"]["status"] == incomplete["acceptance"]["status"] == "NOT_VERIFIED"
    assert incomplete["deployment_identity"] == retry["deployment_identity"]
    assert deploy._installed_stable_accepted(incomplete["deployment_identity"])
    assert deploy._identity_path(paths).read_bytes() == accepted and calls == before
    deploy._emit_result(incomplete, as_json=False)
    output = capsys.readouterr().out
    assert "Result: INCOMPLETE" in output and f"Active Stable: {sha[:12]}" in output
    assert "Recorded Stable acceptance: VERIFIED" in output
    assert "Current attempt acceptance: NOT_VERIFIED" in output
    assert "Installed Stable acceptance:" not in output


def test_stable_check_reports_pending_updater_without_changing_acceptance(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, *_, owner_driver, system_driver = deployment_fixture
    source = pristine_checkout(old_source.parent / "selected")
    sha = deploy._source_commit(source, paths.owner_uid)
    evidence = _qualification(sha)

    @contextmanager
    def fixture_source(_paths, recovery):
        assert recovery is None
        yield deploy.StableSource(source, evidence)

    monkeypatch.setattr(deploy, "_temporary_main", fixture_source)
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64})
    assert deploy.main(["--stable", "--json"], paths_override=paths, owner_driver=owner_driver,
                       system_driver=system_driver) == 0
    accepted = json.loads(capsys.readouterr().out)["deployment_identity"]
    deploy._write_config(paths.config, source, sha, paths.owner_uid)
    assert deploy.main(["--check", "--json"], paths_override=paths) == 0
    assert json.loads(capsys.readouterr().out)["acceptance"]["status"] == "VERIFIED"

    record = dict(accepted, operation={
        "kind": "self_upgrade", "status": "PENDING", "source_sha": sha, "source_path": str(source),
        "operation_id": str(uuid.uuid4()), "candidate_module_sha256": "a" * 64,
        "old_module_sha256": "b" * 64, "wrapper_sha256": "c" * 64, "verifier_sources": [],
        "acceptance": {"status": "NOT_VERIFIED"},
    })
    for admitted, healthy, expected, status in (
        (False, True, 3, "INCOMPLETE"), (False, False, 1, "FAILED"), (True, True, 3, "STABLE_RECOVERY_PENDING"),
    ):
        if admitted:
            record.update(stable_admission=evidence)
            record["operation"]["source_path"] = deploy.MAIN_ORIGIN
        deploy._write_identity(paths, record)
        before = deploy._identity_path(paths).read_bytes()
        args = ["--stable"] if admitted else []
        assert deploy.main([*args, "--check", "--json"],
                           paths_override=deploy.replace(paths, runtime_healthy=healthy)) == expected
        result = json.loads(capsys.readouterr().out)
        updater = result["stages"]["Updater"]
        assert updater["status"] == "INCOMPLETE"
        assert ("--self-upgrade" in updater["detail"]) is (not admitted)
        if admitted:
            assert "--stable" in result["stages"]["Recovery"]["detail"]
            assert "return protection" not in result["stages"]["Recovery"]["detail"]
            assert result["rollback_database_backup"] == "NOT_REQUIRED"
        assert result["status"] == status
        assert result["acceptance"]["status"] == "VERIFIED"
        assert deploy._identity_path(paths).read_bytes() == before


def test_stable_check_reports_pending_updater_without_changing_acceptance(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, *_, owner_driver, system_driver = deployment_fixture
    source = pristine_checkout(old_source.parent / "selected")
    sha = deploy._source_commit(source, paths.owner_uid)
    evidence = _qualification(sha)

    @contextmanager
    def fixture_source(_paths, recovery):
        assert recovery is None
        yield deploy.StableSource(source, evidence)

    monkeypatch.setattr(deploy, "_temporary_main", fixture_source)
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64})
    assert deploy.main(["--stable", "--json"], paths_override=paths, owner_driver=owner_driver,
                       system_driver=system_driver) == 0
    accepted = json.loads(capsys.readouterr().out)["deployment_identity"]
    deploy._write_config(paths.config, source, sha, paths.owner_uid)
    assert deploy.main(["--check", "--json"], paths_override=paths) == 0
    assert json.loads(capsys.readouterr().out)["acceptance"]["status"] == "VERIFIED"

    record = dict(accepted, operation={
        "kind": "self_upgrade", "status": "PENDING", "source_sha": sha, "source_path": str(source),
        "operation_id": str(uuid.uuid4()), "candidate_module_sha256": "a" * 64,
        "old_module_sha256": "b" * 64, "wrapper_sha256": "c" * 64, "verifier_sources": [],
        "acceptance": {"status": "NOT_VERIFIED"},
    })
    for admitted, healthy, expected, status in (
        (False, True, 3, "INCOMPLETE"), (False, False, 1, "FAILED"), (True, True, 3, "STABLE_RECOVERY_PENDING"),
    ):
        if admitted:
            record.update(stable_admission=evidence)
            record["operation"]["source_path"] = deploy.MAIN_ORIGIN
        deploy._write_identity(paths, record)
        before = deploy._identity_path(paths).read_bytes()
        args = ["--stable"] if admitted else []
        assert deploy.main([*args, "--check", "--json"],
                           paths_override=deploy.replace(paths, runtime_healthy=healthy)) == expected
        result = json.loads(capsys.readouterr().out)
        updater = result["stages"]["Updater"]
        assert updater["status"] == "INCOMPLETE"
        assert ("--self-upgrade" in updater["detail"]) is (not admitted)
        if admitted:
            assert "--stable" in result["stages"]["Recovery"]["detail"]
            assert "return protection" not in result["stages"]["Recovery"]["detail"]
            assert result["rollback_database_backup"] == "NOT_REQUIRED"
        assert result["status"] == status
        assert result["acceptance"]["status"] == "VERIFIED"
        assert deploy._identity_path(paths).read_bytes() == before


def test_stable_staging_recovers_exact_source_and_cleans_up_after_interrupt(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, origin, *_ = deployment_fixture
    sha = deploy._source_commit(origin, paths.owner_uid)
    evidence = _qualification(sha)
    command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", sha])
    monkeypatch.setattr(deploy, "MAIN_ORIGIN", str(origin))
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    monkeypatch.setattr(deploy, "_stable_qualification", lambda *_: evidence)
    with pytest.raises(KeyboardInterrupt):
        with deploy._temporary_main(paths, None) as selection:
            stage = selection.root.parent
            assert stage.parent == Path("/tmp")
            assert selection.commit == sha
            assert stage.exists()
            raise KeyboardInterrupt
    assert not stage.exists()
    monkeypatch.setattr(deploy, "_current_main", lambda: pytest.fail("recovery selected a different Main"))
    monkeypatch.setattr(deploy, "_stable_qualification", lambda *_: pytest.fail("durable qualification was ignored"))
    with deploy._temporary_main(paths, evidence) as recovered:
        stage = recovered.root.parent
        assert deploy._source_commit(recovered.root, paths.owner_uid) == sha
    assert not stage.exists()


def test_stable_completes_previously_recorded_install_after_owner_success(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, _marker, _env, _active, calls, owner_driver, system_driver = deployment_fixture
    source = pristine_checkout(old_source.parent / "selected")
    sha = deploy._source_commit(source, paths.owner_uid)
    evidence = _qualification(sha)
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)

    @contextmanager
    def fixture_source(_paths, recovery):
        assert recovery in (None, evidence)
        yield deploy.StableSource(source, evidence)

    monkeypatch.setattr(deploy, "_temporary_main", fixture_source)
    original = deploy._write_identity
    interrupted = False

    def crash_after_lifecycle(paths_arg, record):
        nonlocal interrupted
        if not interrupted and (record["operation"] or {}).get("status") == "VERIFIED_CONTENT":
            interrupted = True
            raise KeyboardInterrupt
        return original(paths_arg, record)

    monkeypatch.setattr(deploy, "_write_identity", crash_after_lifecycle)
    args = ["--stable", "--json"]
    assert deploy.main(args, paths_override=paths, owner_driver=owner_driver, system_driver=system_driver) == 130
    assert json.loads(capsys.readouterr().out)["status"] == "INCOMPLETE"
    assert deploy._read_identity(paths)["stable_admission"] == evidence
    before = calls.copy()
    assert deploy.main(args, paths_override=paths, owner_driver=owner_driver, system_driver=system_driver) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["installed_content"] == "VERIFIED"
    assert result["installed_version"] == sha
    assert "stable_admission" not in result["deployment_identity"]
    assert calls == before


def test_human_and_verbose_check_avoid_dumping_identity(deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, *_ = deployment_fixture
    monkeypatch.setattr(deploy, "_gh_api", lambda *args: pytest.fail("--check queried GitHub"))
    assert deploy.main(["--stable", "--check", "--verbose"], paths_override=paths) == 3
    rendered = capsys.readouterr().out
    assert "FWRouter Deployment — STABLE" in rendered
    assert "installed version is UNKNOWN" in rendered
    assert "deployment_identity" not in rendered
    assert not paths.state_dir.exists()
    assert "Next:" not in rendered

    report = {"mode": "DEV", "status": "FAILED", "warnings": ["keep checkpoint"],
              "stages": {"Lifecycle": {"status": "INCOMPLETE", "detail": "pending"}},
              "health": {"API": {"status": "FAIL", "detail": "probe detail"}}}
    deploy._emit_result(report, as_json=False)
    rendered = capsys.readouterr().out
    assert rendered.splitlines()[1] == "First reported issue: API. Next: check the service readiness reported below."
    assert rendered.count("Next:") == rendered.count("probe detail") == 1
    assert "[INCOMPLETE] Lifecycle" in rendered and "Action: keep checkpoint" in rendered
    deploy._emit_result(dict(report, result="NOOP"), as_json=False)
    assert "Next:" not in capsys.readouterr().out

    report = {"mode": "STABLE", "result": "INCOMPLETE",
              "stages": {"Rollback database": {"status": "INCOMPLETE", "detail": "not verified"}}}
    deploy._emit_result(report, as_json=False, heading=False)
    assert capsys.readouterr().out.splitlines()[0] == (
        "First reported issue: Rollback database. Next: compare the backup identity with the return target."
    )
    report.update(result="FAILED", stages={"CI": {"status": "FAIL", "detail": "not verified"}})
    deploy._emit_result(report, as_json=False)
    assert capsys.readouterr().out.splitlines()[1] == (
        "First reported issue: CI. Next: compare the Release Acceptance evidence with the selected SHA."
    )
    deploy._emit_result({"mode": "STABLE", "result": "FAILED"}, as_json=False)
    assert capsys.readouterr().out.splitlines()[1] == "Next: review the result and diagnostics in this report."


def test_stable_report_separates_recorded_acceptance_from_current_identity(deployment_fixture, capsys) -> None:
    deploy, *_ = deployment_fixture
    identity, content, _ = _idle_stable_updater_identity(deploy)
    last = identity["last_verified_install"]
    last.update(source_content=content, acceptance={"status": "VERIFIED", "verified_at": "2026-11-19T00:00:00Z"},
                native_proof={"status": "PASS", "evidence_refs": ["f" * 64]})
    identity["stable_current"] = deploy._accepted_stable_pin(last)
    sha = last["git_sha"]
    result = {"installed_version": sha, "deployment_identity": identity, "storage": {"stable_current": sha},
              "acceptance": last["acceptance"]}
    for status in ("FAIL", "INCOMPLETE"):
        result["stages"] = {"Identity": {"status": status, "detail": "current content not verified"}}
        deploy._emit_result(result, as_json=False)
        output = capsys.readouterr().out
        assert f"Last recorded STABLE: {sha[:12]}" in output
        assert f"Last accepted Stable: {sha[:12]}" in output
        assert "Recorded Stable acceptance: VERIFIED" in output
        assert "Active Stable:" not in output
    result["stages"] = {"Identity": {"status": "PASS", "detail": "content matches"}}
    result["health"] = {"API": {"status": "FAIL", "detail": "unavailable"}}
    deploy._emit_result(result, as_json=False)
    output = capsys.readouterr().out
    assert f"Installed STABLE: {sha[:12]}" in output
    assert f"Active Stable: {sha[:12]}" in output
    assert "Installed Stable acceptance: VERIFIED" in output


def test_stable_report_separates_recorded_acceptance_from_current_identity(deployment_fixture, capsys) -> None:
    deploy, *_ = deployment_fixture
    identity, content, _ = _idle_stable_updater_identity(deploy)
    last = identity["last_verified_install"]
    last.update(source_content=content, acceptance={"status": "VERIFIED", "verified_at": "2026-11-19T00:00:00Z"},
                native_proof={"status": "PASS", "evidence_refs": ["f" * 64]})
    identity["stable_current"] = deploy._accepted_stable_pin(last)
    sha = last["git_sha"]
    result = {"installed_version": sha, "deployment_identity": identity, "storage": {"stable_current": sha},
              "acceptance": last["acceptance"]}
    for status in ("FAIL", "INCOMPLETE"):
        result["stages"] = {"Identity": {"status": status, "detail": "current content not verified"}}
        deploy._emit_result(result, as_json=False)
        output = capsys.readouterr().out
        assert f"Last recorded STABLE: {sha[:12]}" in output
        assert f"Last accepted Stable: {sha[:12]}" in output
        assert "Recorded Stable acceptance: VERIFIED" in output
        assert "Active Stable:" not in output
    result["stages"] = {"Identity": {"status": "PASS", "detail": "content matches"}}
    result["health"] = {"API": {"status": "FAIL", "detail": "unavailable"}}
    deploy._emit_result(result, as_json=False)
    output = capsys.readouterr().out
    assert f"Installed STABLE: {sha[:12]}" in output
    assert f"Active Stable: {sha[:12]}" in output
    assert "Installed Stable acceptance: VERIFIED" in output


def test_stable_report_separates_recorded_acceptance_from_current_identity(deployment_fixture, capsys) -> None:
    deploy, *_ = deployment_fixture
    identity, content, _ = _idle_stable_updater_identity(deploy)
    last = identity["last_verified_install"]
    last.update(source_content=content, acceptance={"status": "VERIFIED", "verified_at": "2026-11-19T00:00:00Z"},
                native_proof={"status": "PASS", "evidence_refs": ["f" * 64]})
    identity["stable_current"] = deploy._accepted_stable_pin(last)
    sha = last["git_sha"]
    result = {"installed_version": sha, "deployment_identity": identity, "storage": {"stable_current": sha},
              "acceptance": last["acceptance"]}
    for status in ("FAIL", "INCOMPLETE"):
        result["stages"] = {"Identity": {"status": status, "detail": "current content not verified"}}
        deploy._emit_result(result, as_json=False)
        output = capsys.readouterr().out
        assert f"Last recorded STABLE: {sha[:12]}" in output
        assert f"Last accepted Stable: {sha[:12]}" in output
        assert "Recorded Stable acceptance: VERIFIED" in output
        assert "Active Stable:" not in output
    result["stages"] = {"Identity": {"status": "PASS", "detail": "content matches"}}
    result["health"] = {"API": {"status": "FAIL", "detail": "unavailable"}}
    deploy._emit_result(result, as_json=False)
    output = capsys.readouterr().out
    assert f"Installed STABLE: {sha[:12]}" in output
    assert f"Active Stable: {sha[:12]}" in output
    assert "Installed Stable acceptance: VERIFIED" in output


def test_stable_check_inspects_configured_health_without_remote_actions(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    sha = deploy._source_commit(source, paths.owner_uid)
    deploy._write_config(paths.config, source, sha, paths.owner_uid)
    monkeypatch.setattr(deploy, "_gh_api", lambda *_: pytest.fail("--check queried GitHub"))
    paths = deploy.replace(paths, runtime_healthy=False)
    assert deploy.main(["--stable", "--check", "--json"], paths_override=paths) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["health"]["API"]["status"] == "PASS"
    assert result["health"]["Runtime"]["status"] == "FAIL"
    assert not paths.state_dir.exists()


def test_stable_host_environment_cannot_inherit_database_overrides(deployment_fixture, monkeypatch) -> None:
    deploy, *_ = deployment_fixture
    for name in ("FWROUTER_STATE_DIR", "STATE_DIR", "SYSTEMD_BUS_ADDRESS"):
        monkeypatch.setenv(name, "/tmp/fixture-override")
    command = [sys.executable, "-I", "-B", "-c",
               "import os; print({key: os.environ.get(key) for key in "
               "('FWROUTER_STATE_DIR', 'STATE_DIR', 'SYSTEMD_BUS_ADDRESS')})"]
    result = deploy._run(command, host_environment=True)
    assert result.returncode == 0
    assert result.stdout == "{'FWROUTER_STATE_DIR': None, 'STATE_DIR': None, 'SYSTEMD_BUS_ADDRESS': None}\n"


def test_stable_service_state_refuses_an_environment_file_override(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, _, _marker, env, *_ = deployment_fixture
    owner = SimpleNamespace(API_UNIT="fwrouter-api.service")
    properties = (f"EnvironmentFiles={env} (ignore_errors=yes)\n"
                  "LoadState=loaded\nEnvironment=\nDropInPaths=\nPassEnvironment=\nMainPID=0\n")

    def query(argv, **kwargs):
        assert kwargs["host_environment"]
        assert argv[0:2] == ["/usr/bin/systemctl", "show"]
        return subprocess.CompletedProcess(argv, 0, properties, "")

    monkeypatch.setattr(deploy, "_run", query)
    deploy._stable_service_state(paths, owner)
    baseline = properties
    properties = "EnvironmentFiles=/tmp/unknown.env (ignore_errors=no)\n" + baseline
    with pytest.raises(deploy.DeploymentError, match="outside the supported Stable state-root contract"):
        deploy._stable_service_state(paths, owner)
    properties = baseline
    env.write_text("STATE_DIR=/tmp/alternate-db\n")
    with pytest.raises(deploy.DeploymentError, match="environment file overrides"):
        deploy._stable_service_state(paths, owner)


def test_stable_preflight_requires_both_exact_schema_checks(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    monkeypatch.setattr(deploy, "_stable_service_state", lambda *_: None)
    owner = SimpleNamespace(_verified_backend_interpreter=lambda: Path(sys.executable))
    calls = []

    def run(argv, **kwargs):
        assert kwargs["host_environment"]
        assert argv[-4:] == ["database", "upgrade", "--expected-schema", "27"]
        calls.append(argv)
        if "-m" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "ok": True, "status": "already_current", "current_schema": 27,
                "target_schema": 27, "database_changed": False}), "")
        return subprocess.CompletedProcess(argv, 1, '{"error_code":"DATABASE_SCHEMA_PREFLIGHT_FAILED"}', "")

    monkeypatch.setattr(deploy, "_run", run)
    with pytest.raises(deploy.DeploymentError, match=r"\(selected\) DATABASE_SCHEMA_PREFLIGHT_FAILED"):
        deploy._strict_database_preflight(paths, owner, source)
    assert len(calls) == 2


def test_deploy_component_bootstrap_is_atomic_and_rejects_wrapper_drift(tmp_path: Path, request) -> None:
    request.addfinalizer(lambda: cleanup_test_tmp_path(tmp_path))
    target, module, wrapper = installed_command(tmp_path)
    old_module = module.read_bytes()
    wrapper_inode = wrapper.stat().st_ino
    command(["sh", str(INSTALLER), "--deploy", "--component", "deploy", "--target", str(target)])
    assert module.read_bytes() == old_module
    assert wrapper.stat().st_ino == wrapper_inode
    wrapper.write_bytes(b"unexpected wrapper change\n")
    result = subprocess.run(["sh", str(INSTALLER), "--deploy", "--component", "deploy", "--target", str(target)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    assert result.returncode != 0
    assert "wrapper" in result.stderr
    assert module.read_bytes() == old_module


def test_deploy_only_bootstrap_uses_common_lock_and_skips_generic_post_actions(tmp_path: Path, request) -> None:
    request.addfinalizer(lambda: cleanup_test_tmp_path(tmp_path))
    target, module, _wrapper = installed_command(tmp_path)
    bootstrap = target / "opt/fwrouter-api/scripts/bootstrap-state.sh"
    bootstrap.parent.mkdir(parents=True, exist_ok=True)
    (target / "var/lib").mkdir(parents=True, exist_ok=True)
    bootstrap.write_text('#!/bin/sh\ntouch "$1.touched"\n', encoding="utf-8")
    bootstrap.chmod(0o755)
    command(["sh", str(INSTALLER), "--deploy", "--component", "deploy", "--target", str(target)])
    assert module.is_file()
    assert (target / "opt/.fwrouter-component-install.lock").is_file()
    assert not (target / "var/lib/fwrouter-v2.touched").exists()


@pytest.fixture
def self_upgrade_fixture(tmp_path: Path, request, monkeypatch):
    target, module_path, wrapper_path = installed_command(tmp_path)
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_updater_self_upgrade", MODULE)
    deploy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = deploy
    spec.loader.exec_module(deploy)
    source = pristine_checkout(tmp_path / "candidate")
    candidate_module = source / "installer/local_deploy.py"
    candidate_module.write_bytes(MODULE.read_bytes() + b"\n# exact self-upgrade candidate\n")
    command(["/usr/bin/git", "-C", str(source), "add", "installer/local_deploy.py"])
    command(["/usr/bin/git", "-C", str(source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "qualified candidate"])
    sha = subprocess.check_output(["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    paths = deploy.Paths(config=target / "etc/fwrouter/deploy-source.json", target_root=target,
                         state_dir=target / "var/lib/fwrouter-v2/state/controlled-rollout",
                         owner_uid=os.geteuid(), test_driver=True)
    paths.state_dir.mkdir(parents=True, mode=0o700)
    paths.state_dir.chmod(0o700)
    deploy._write_config(paths.config, source, sha, paths.owner_uid)
    bundle_zip = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle_zip, "w") as bundle:
        bundle.writestr("metadata.json", "{}")
    bundle_bytes = bundle_zip.read_bytes()
    artifact_digest = "sha256:" + hashlib.sha256(bundle_bytes).hexdigest()
    api_calls = {"main": 0}

    def api(endpoint: str, **_kwargs):
        if endpoint == "repos/Coxf0rd/fwrouter/commits/main":
            api_calls["main"] += 1
            return {"sha": sha}
        if endpoint == "repos/Coxf0rd/fwrouter/actions/runs/101":
            return {"id": 101, "run_attempt": 2, "event": "push", "head_branch": "main",
                    "head_sha": sha, "status": "completed", "conclusion": "success",
                    "path": ".github/workflows/test-gates.yml",
                    "repository": {"full_name": "Coxf0rd/fwrouter"}}
        if endpoint.endswith("/runs/101/jobs?per_page=100"):
            return {"total_count": 1, "jobs": [{"name": "Affected L0-L5 with hosted profiles",
                                                   "status": "completed", "conclusion": "success"}]}
        if endpoint.endswith("/artifacts/202"):
            return {"id": 202, "expired": False,
                    "name": f"fwrouter-main-evidence-{sha}-101-2", "digest": artifact_digest,
                    "size_in_bytes": len(bundle_bytes),
                    "workflow_run": {"id": 101, "head_sha": sha, "head_branch": "main"}}
        raise AssertionError(endpoint)

    monkeypatch.setattr(deploy, "_gh_api", api)
    monkeypatch.setattr(deploy, "_gh_artifact_zip",
                        lambda _artifact, destination, **_kwargs: destination.write_bytes(bundle_bytes))
    original_run = deploy._run

    def trusted_verify(argv, **kwargs):
        if "evidence_bundle.py" in " ".join(map(str, argv)):
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "status": "evidence_verified_not_deploy_authorized", "source_sha": sha,
                "run_id": "101", "run_attempt": "2", "strict_aggregate": "passed",
                "offline_source_checkout": "verified"}), "")
        return original_run(argv, **kwargs)

    monkeypatch.setattr(deploy, "_run", trusted_verify)
    args = SimpleNamespace(main_sha=sha, run_id="101", run_attempt="2", artifact_id="202",
                           artifact_digest=artifact_digest,
                           expected_installed_module_sha256=deploy._digest(module_path),
                           confirm_main_sha=sha)
    request.addfinalizer(lambda: cleanup_test_tmp_path(tmp_path))
    return deploy, paths, source, sha, module_path, wrapper_path, args, api_calls


def test_self_upgrade_requires_actual_main_pins_and_replaces_only_module(self_upgrade_fixture, capsys) -> None:
    deploy, paths, source, sha, module_path, wrapper_path, args, api_calls = self_upgrade_fixture
    old_wrapper = wrapper_path.read_bytes()
    result = deploy._self_upgrade(paths, source, sha, args)
    assert result["status"] == "UPDATER_UPGRADED"
    assert module_path.read_bytes() == (source / "installer/local_deploy.py").read_bytes()
    assert wrapper_path.read_bytes() == old_wrapper
    identity = deploy._read_identity(paths)
    assert identity["last_verified_install"] is None
    assert identity["operation"]["kind"] == "self_upgrade"
    assert identity["operation"]["status"] == "COMPLETE"
    assert identity["operation"]["source_sha"] == sha
    assert identity["operation"]["acceptance"]["status"] == "NOT_VERIFIED"
    assert api_calls["main"] == 2
    config_before_check = paths.config.read_bytes()
    identity_path = paths.state_dir / "deployment-identity.json"
    identity_before_check = identity_path.read_bytes()
    healthy_paths = deploy.replace(paths, api_healthy=True, runtime_healthy=True)
    assert deploy.main(["--check", "--json"], paths_override=healthy_paths) == 3
    check = json.loads(capsys.readouterr().out)
    assert check["stages"]["Updater"]["status"] == "PASS"
    assert check["stages"]["Identity"]["status"] == "INCOMPLETE"
    assert paths.config.read_bytes() == config_before_check
    assert identity_path.read_bytes() == identity_before_check


def _install_local_app(deploy, paths, source, sha):
    install_env = os.environ.copy()
    install_env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(["sh", str(source / "installer/install.sh"), "--deploy", "--component", "backend",
                             "--component", "ui", "--component", "host", "--target", str(paths.target_root)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False, env=install_env)
    assert result.returncode == 0, result.stderr[-4000:]
    lifecycle, lock, ui = deploy._source_modules(source, paths)
    first_app_operation = str(uuid.uuid4())
    deploy._record_operation(paths, lock, source, sha, lifecycle, ui, first_app_operation,
                             "complete", "VERIFIED_CONTENT")
    return lifecycle, lock, ui


def test_app_identity_and_updater_provenance_survive_both_transition_directions(
        self_upgrade_fixture) -> None:
    deploy, paths, source, sha, _module_path, _wrapper_path, args, _api_calls = self_upgrade_fixture
    lifecycle, lock, ui = _install_local_app(deploy, paths, source, sha)
    first_app_identity = deploy._read_identity(paths)["last_verified_install"]

    deploy._self_upgrade(paths, source, sha, args)
    after_upgrade = deploy._read_identity(paths)
    assert after_upgrade["last_verified_install"] == first_app_identity
    assert after_upgrade["components"]["backend"]["source_sha"] == sha
    assert after_upgrade["components"]["updater"]["provenance"] == "verified_actual_main_ci"
    updater_identity = after_upgrade["components"]["updater"]

    second_app_operation = str(uuid.uuid4())
    deploy._record_operation(paths, lock, source, sha, lifecycle, ui, second_app_operation,
                             "complete", "VERIFIED_CONTENT")
    final_identity = deploy._read_identity(paths)
    assert final_identity["last_verified_install"]["operation_id"] == second_app_operation
    assert final_identity["components"]["backend"]["provenance"] == "local_git"
    assert final_identity["components"]["updater"] == updater_identity


def test_self_upgrade_retries_atomic_replacement_left_pending_after_interruption(
        self_upgrade_fixture, monkeypatch, capsys) -> None:
    deploy, paths, source, sha, module_path, _wrapper_path, args, _api_calls = self_upgrade_fixture
    write_identity = deploy._write_identity
    writes = {"count": 0}

    def fail_completion_once(paths_arg, value):
        writes["count"] += 1
        if writes["count"] == 2:
            raise deploy.DeploymentError("synthetic interruption after atomic replace")
        return write_identity(paths_arg, value)

    monkeypatch.setattr(deploy, "_write_identity", fail_completion_once)
    with pytest.raises(deploy.DeploymentError, match="synthetic interruption"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == (source / "installer/local_deploy.py").read_bytes()
    assert deploy._read_identity(paths)["operation"]["status"] == "PENDING"
    assert deploy.main(["--check", "--json"], paths_override=paths) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "UPDATER_SELF_UPGRADE_PENDING"
    before_rejected_apply = (paths.state_dir / "deployment-identity.json").read_bytes()
    with pytest.raises(deploy.DeploymentError, match="exact pinned transition"):
        deploy.apply(paths, source, sha)
    assert (paths.state_dir / "deployment-identity.json").read_bytes() == before_rejected_apply
    identity_path = paths.state_dir / "deployment-identity.json"
    pending_bytes = identity_path.read_bytes()
    pending_value = json.loads(pending_bytes)
    pending_value["operation"]["old_module_sha256"] = "f" * 64
    identity_path.write_text(json.dumps(pending_value), encoding="utf-8")
    changed_pending_bytes = identity_path.read_bytes()
    with pytest.raises(deploy.DeploymentError, match="unfinished deployment operation"):
        deploy._self_upgrade(paths, source, sha, args)
    assert identity_path.read_bytes() == changed_pending_bytes
    identity_path.write_bytes(pending_bytes)
    monkeypatch.setattr(deploy, "_gh_api", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(AssertionError("pending exact transition must resume offline")))
    monkeypatch.setattr(deploy, "_write_identity", write_identity)
    recovered = deploy._self_upgrade(paths, source, sha, args)
    assert recovered["status"] == "UPDATER_UPGRADED"
    assert deploy._read_identity(paths)["operation"]["status"] == "COMPLETE"


def _load_checked_updater(module_path, name, expected, monkeypatch):
    from types import ModuleType

    # Execute exactly the checked bytes, never a cached module or a second disk read.
    payload = module_path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected:
        pytest.fail("Unexpected installed updater bytes")
    module = ModuleType(name)
    module.__file__ = str(module_path)
    monkeypatch.setitem(sys.modules, name, module)
    exec(compile(payload, str(module_path), "exec"), module.__dict__)
    return module


def _load_f919e27(deploy, module_path, monkeypatch):
    revision = INSTALLED_UPDATER_REVISION
    old_digest = "df84518437eca6359ab80d247d636b8ff370dd79381c15a1f2ecd44101c4433e"
    blob = deploy._run_bytes(["/usr/bin/git", "-C", str(ROOT), "cat-file", "blob",
                              f"{revision}:installer/local_deploy.py"], timeout=20)
    if blob.returncode:
        pytest.fail(f"Full local Git history containing {revision} is required for this updater test")
    if hashlib.sha256(blob.stdout).hexdigest() != old_digest:
        pytest.fail("Historical updater differs from the pinned installed module")
    module_path.write_bytes(blob.stdout)
    return _load_checked_updater(module_path, "test_installed_f919e27", old_digest, monkeypatch), old_digest


def test_installed_f919e27_self_upgrade_resumes_offline_with_local_app(
        self_upgrade_fixture, tmp_path, monkeypatch) -> None:
    """Explicit updater handoff only; no Stable admission, live backup or native qualification."""
    deploy, paths, source, sha, module_path, wrapper_path, args, api_calls = self_upgrade_fixture
    old, old_digest = _load_f919e27(deploy, module_path, monkeypatch)
    wrapper = wrapper_path.read_bytes()
    candidate_digest = deploy._digest(source / "installer/local_deploy.py")
    assert candidate_digest != old_digest
    args.expected_installed_module_sha256 = old_digest

    for name in ("_gh_api", "_gh_artifact_zip", "_run"):
        monkeypatch.setattr(old, name, getattr(deploy, name))
    app = pristine_checkout(tmp_path / "app")
    app_sha = old._source_commit(app, paths.owner_uid)
    assert app_sha != sha
    old._write_config(paths.config, app, app_sha, paths.owner_uid)
    lifecycle, _, ui = _install_local_app(old, paths, app, app_sha)
    original = old._read_identity(paths)
    installed = original["last_verified_install"]
    assert installed["git_sha"] == app_sha and installed["mode"] == "UNKNOWN"
    assert installed["provenance"] == "local_git" and installed["acceptance"]["status"] == "NOT_VERIFIED"
    old._write_config(paths.config, source, sha, paths.owner_uid)
    write_identity = old._write_identity

    def interrupt_completion(target, record):
        operation = record["operation"]
        if operation["kind"] == "self_upgrade" and operation["status"] == "COMPLETE":
            raise KeyboardInterrupt
        return write_identity(target, record)

    monkeypatch.setattr(old, "_write_identity", interrupt_completion)
    with pytest.raises(KeyboardInterrupt):
        old._self_upgrade(paths, source, sha, args)
    pending = old._read_identity(paths)
    transition = pending["operation"]
    assert transition["kind"] == "self_upgrade" and transition["status"] == "PENDING"
    assert transition["old_module_sha256"] == old_digest
    assert transition["candidate_module_sha256"] == candidate_digest
    assert pending["last_verified_install"] == installed and pending["components"] == original["components"]
    assert api_calls["main"] == 2 and wrapper_path.read_bytes() == wrapper

    resumed = _load_checked_updater(module_path, "test_handoff_candidate", candidate_digest, monkeypatch)

    def unexpected(*_args, **_kwargs):
        pytest.fail("Offline resume must not fetch, replace or write on a rejected transition")

    for name in ("_gh_api", "_gh_artifact_zip", "_atomic_replace_module"):
        monkeypatch.setattr(resumed, name, unexpected)
    wrong = SimpleNamespace(**{**vars(args), "expected_installed_module_sha256": candidate_digest})
    with monkeypatch.context() as rejected:
        rejected.setattr(resumed, "_write_identity", unexpected)
        with pytest.raises(resumed.DeploymentError, match="unfinished deployment operation"):
            resumed._self_upgrade(paths, source, sha, wrong)
    assert resumed._read_identity(paths) == pending

    result = resumed._self_upgrade(paths, source, sha, args)
    assert result["status"] == "UPDATER_UPGRADED" and result["operation_id"] == transition["operation_id"]
    assert result["native_proof"] == result["acceptance"] == "NOT_VERIFIED"
    final = resumed._read_identity(paths)
    assert final["operation"]["status"] == "COMPLETE"
    assert final["operation"]["operation_id"] == transition["operation_id"]
    assert final["components"]["updater"]["installed_sha256"] == candidate_digest
    assert final["last_verified_install"] == installed
    for component in ("backend", "ui", "host_pair"):
        assert final["components"][component] == original["components"][component]
    assert resumed._installed_content_identity(app, paths, lifecycle, ui) == installed["installed_content"]
    monkeypatch.setattr(resumed, "_write_identity", unexpected)
    retry = resumed._self_upgrade(paths, source, sha, args)
    assert retry["status"] == "UPDATER_ALREADY_INSTALLED" and retry["operation_id"] == transition["operation_id"]
    assert resumed._read_identity(paths) == final
    assert resumed._digest(module_path) == candidate_digest and wrapper_path.read_bytes() == wrapper


def test_self_upgrade_resumes_d1_pending_record_from_replaced_module(self_upgrade_fixture, monkeypatch) -> None:
    """Exercise the saved D1 handoff, not qualification or execution of a historical updater."""
    import importlib.util

    deploy, paths, source, sha, module_path, wrapper_path, args, _api_calls = self_upgrade_fixture
    wrapper = wrapper_path.read_bytes()
    candidate = (source / "installer/local_deploy.py").read_bytes()
    assert candidate == MODULE.read_bytes() + b"\n# exact self-upgrade candidate\n"
    wrapper_digest = hashlib.sha256(wrapper).hexdigest()
    candidate_digest = hashlib.sha256(candidate).hexdigest()
    old_digest = args.expected_installed_module_sha256
    assert old_digest != candidate_digest

    # D1 (96b6f7b): the module rename succeeded, but COMPLETE was never written.
    operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
        f"fwrouter-updater:{sha}:{args.run_id}:{args.run_attempt}:{args.artifact_id}:"
        f"{args.artifact_digest}:{old_digest}:{wrapper_digest}:{candidate_digest}"))
    pending = {
        "schema": "fwrouter-deployment-identity/v1", "last_verified_install": None,
        "components": {"backend": None, "ui": None, "host_pair": None, "updater": None},
        "operation": {
            "kind": "self_upgrade", "status": "PENDING", "operation_id": operation_id,
            "source_sha": sha, "source_path": str(source), "source_mode": "UNKNOWN",
            "provenance": "verified_actual_main_ci", "run_id": args.run_id,
            "run_attempt": args.run_attempt, "artifact_id": args.artifact_id,
            "artifact_digest": args.artifact_digest, "old_module_sha256": old_digest,
            "candidate_module_sha256": candidate_digest, "wrapper": "unchanged",
            "wrapper_sha256": wrapper_digest,
            "verifier_sources": deploy._verify_candidate_tree(source, sha, paths.owner_uid),
            "acceptance": {"status": "NOT_VERIFIED", "scope": "updater_self_upgrade_only"},
        },
    }
    identity = paths.state_dir / "deployment-identity.json"
    identity.write_text(json.dumps(pending, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    identity.chmod(0o600)
    before = identity.read_bytes()
    deploy._atomic_replace_module(module_path, candidate, paths.owner_uid)
    assert module_path.read_bytes() == candidate

    spec = importlib.util.spec_from_file_location("test_resumed_d2_updater", module_path)
    resumed = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, resumed)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec.loader.exec_module(resumed)

    def unexpected(*_args, **_kwargs):
        pytest.fail("post-rename resume must not fetch evidence or replace the module again")

    for name in ("_gh_api", "_gh_artifact_zip", "_atomic_replace_module"):
        monkeypatch.setattr(resumed, name, unexpected)
    wrong = SimpleNamespace(**{**vars(args), "expected_installed_module_sha256": candidate_digest})
    with pytest.raises(resumed.DeploymentError, match="unfinished deployment operation"):
        resumed._self_upgrade(paths, source, sha, wrong)
    assert identity.read_bytes() == before

    result = resumed._self_upgrade(paths, source, sha, args)
    assert result["status"] == "UPDATER_UPGRADED" and result["operation_id"] == operation_id
    assert result["native_proof"] == result["acceptance"] == "NOT_VERIFIED"
    final = resumed._read_identity(paths)
    assert final["operation"]["status"] == "COMPLETE" and final["operation"]["operation_id"] == operation_id
    assert final["operation"]["old_module_sha256"] == old_digest
    assert final["components"]["updater"]["installed_sha256"] == candidate_digest
    assert final["last_verified_install"] is None
    assert module_path.read_bytes() == candidate and wrapper_path.read_bytes() == wrapper


def test_self_upgrade_interruption_before_rename_keeps_old_module_and_resumes(
        self_upgrade_fixture, monkeypatch) -> None:
    deploy, paths, source, sha, module_path, _wrapper_path, args, _api_calls = self_upgrade_fixture
    old_module = module_path.read_bytes()
    atomic_replace = deploy._atomic_replace_module

    def fail_before_replace(*_args, **_kwargs):
        raise deploy.DeploymentError("synthetic interruption before atomic replace")

    monkeypatch.setattr(deploy, "_atomic_replace_module", fail_before_replace)
    with pytest.raises(deploy.DeploymentError, match="before atomic replace"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module
    assert deploy._read_identity(paths)["operation"]["status"] == "PENDING"
    monkeypatch.setattr(deploy, "_atomic_replace_module", atomic_replace)
    assert deploy._self_upgrade(paths, source, sha, args)["status"] == "UPDATER_UPGRADED"
    assert module_path.read_bytes() == (source / "installer/local_deploy.py").read_bytes()


def test_self_upgrade_rejects_unqualified_run_and_wrapper_drift(self_upgrade_fixture) -> None:
    deploy, paths, source, sha, module_path, wrapper_path, args, _api_calls = self_upgrade_fixture
    old_module = module_path.read_bytes()
    valid_api = deploy._gh_api
    deploy._gh_api = lambda endpoint, **_kwargs: ({"sha": sha} if endpoint.endswith("commits/main") else
        {"id": 101, "run_attempt": 2, "event": "pull_request", "head_branch": "feature",
         "head_sha": sha, "status": "completed", "conclusion": "success"}
        if endpoint.endswith("/runs/101") else {})
    with pytest.raises(deploy.DeploymentError, match="successful exact-SHA push"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module
    deploy._gh_api = valid_api
    wrapper_path.write_bytes(b"drifted wrapper\n")
    with pytest.raises(deploy.DeploymentError, match="wrapper"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module


@pytest.mark.parametrize("member", ["../escape", "/absolute", "C:/drive", "folder\\file"])
def test_evidence_zip_rejects_unsafe_archive_paths(tmp_path: Path, member: str) -> None:
    archive_path = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(member, b"unsafe")
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_zip_extract", MODULE)
    deploy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = deploy
    spec.loader.exec_module(deploy)
    with pytest.raises(deploy.DeploymentError, match="unsafe or duplicate path"):
        deploy._extract_evidence_zip(archive_path, tmp_path / "extract")


def test_identity_rejects_malformed_component_digest(tmp_path: Path) -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_identity_validation", MODULE)
    deploy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = deploy
    spec.loader.exec_module(deploy)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    paths = deploy.Paths(config=tmp_path / "config", state_dir=state, owner_uid=os.geteuid(),
                         target_root=tmp_path, test_driver=True)
    identity = deploy._identity_record_base(paths)
    identity["components"]["backend"] = {"source_path": "/srv/fwrouter/backend", "source_sha": "a" * 40,
        "provenance": "local_git", "mode": "UNKNOWN", "qualification_status": "NOT_VERIFIED",
        "installed_sha256": "invalid", "operation_id": str(uuid.uuid4())}
    deploy._write_identity(paths, identity)
    with pytest.raises(deploy.DeploymentError, match="backend component digest"):
        deploy._read_identity(paths)


def test_apply_source_config_cas_rejects_change_at_component_lock(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, _marker, _env, _active, _calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "cas-next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "CAS source"])
    selected_sha = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source),
                                            "rev-parse", "HEAD"], text=True).strip()
    old_sha = subprocess.check_output(["/usr/bin/git", "-C", str(old_source), "rev-parse", "HEAD"], text=True).strip()
    deploy._write_config(paths.config, selected_source, selected_sha, paths.owner_uid)
    original_lock = deploy._component_lock

    def change_source_before_lock(lock_module, target_paths):
        deploy._write_config(paths.config, old_source, old_sha, paths.owner_uid)
        return original_lock(lock_module, target_paths)

    monkeypatch.setattr(deploy, "_component_lock", change_source_before_lock)
    with pytest.raises(deploy.DeploymentError, match="source configuration changed"):
        deploy.apply(paths, selected_source, selected_sha, owner_driver=owner_driver,
                     system_driver=system_driver)
    checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "pending"
    assert not (paths.target("opt/fwrouter-api/new-source-contract.txt")).exists()
    identity = deploy._read_identity(paths)
    assert identity["status"] == "UNKNOWN"


def test_old_source_lookup_and_archive_ignore_hostile_git_environment(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, _marker, _env, _active, _calls, _owner, _system = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "verified-old-source")
    foreign_source = pristine_checkout(old_source.parent / "foreign-replacement-source")
    selected_lifecycle, _lock, _ui = deploy._source_modules(selected_source, paths)
    # Force this fixture's selected HEAD to be installer/docs-only, even if
    # the repository HEAD used by CI happened to change backend files.
    readme_path = selected_source / "installer/README.md"
    readme_path.write_bytes(readme_path.read_bytes() + b"\nD1 hostile Git environment fixture\n")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "installer/README.md"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet",
             "-m", "installer-only fixture head"])
    selected_head = subprocess.check_output(
        ["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    selected_commit = deploy._find_source_commit(
        selected_source, paths.target("opt/fwrouter-api"), selected_lifecycle)
    assert selected_commit != selected_head

    helper_path = foreign_source / "installer/controlled_backend_lifecycle.py"
    helper_path.write_bytes(helper_path.read_bytes() + b"\n# foreign replacement helper\n")
    command(["/usr/bin/git", "-C", str(foreign_source), "add", "installer/controlled_backend_lifecycle.py"])
    command(["/usr/bin/git", "-C", str(foreign_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet",
             "-m", "foreign helper replacement target"])
    foreign_commit = subprocess.check_output(
        ["/usr/bin/git", "-C", str(foreign_source), "rev-parse", "HEAD"], text=True).strip()
    command(["/usr/bin/git", "-C", str(foreign_source), "replace", selected_commit, foreign_commit])

    # A replaced selected commit has identical backend entries but foreign
    # lifecycle code. Git subprocesses must still inspect/export selected_source.
    monkeypatch.setenv("GIT_DIR", str(foreign_source / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(foreign_source))
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(foreign_source / "hostile-hooks"))

    # Prove this fixture activates the attack: with inherited Git environment,
    # archiving the selected commit resolves the foreign replacement object.
    unsafe_archive = subprocess.run(
        ["/usr/bin/git", "-C", str(selected_source), "archive", selected_commit,
         "installer/controlled_backend_lifecycle.py"],
        check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert unsafe_archive.returncode == 0, unsafe_archive.stderr.decode("utf-8", errors="replace")
    assert b"foreign replacement helper" in unsafe_archive.stdout

    installed_commit = deploy._find_source_commit(
        selected_source, paths.target("opt/fwrouter-api"), selected_lifecycle)
    assert installed_commit == selected_commit
    with tempfile.TemporaryDirectory(prefix="fwrouter-git-env-test-") as temp:
        exported = deploy._materialize_old_source(selected_source, installed_commit, Path(temp) / "source")
        actual_helper = (exported / "installer/controlled_backend_lifecycle.py").read_bytes()
    selected_helper = deploy._git_blob_bytes(
        selected_source, selected_commit, "installer/controlled_backend_lifecycle.py")
    assert actual_helper == selected_helper
    assert b"foreign replacement helper" not in actual_helper


def test_self_upgrade_requires_the_named_successful_main_check(self_upgrade_fixture) -> None:
    deploy, paths, source, sha, module_path, _wrapper, args, _api_calls = self_upgrade_fixture
    old_module = module_path.read_bytes()
    original_api = deploy._gh_api

    def missing_check(endpoint: str, **kwargs):
        if endpoint.endswith("/runs/101/jobs?per_page=100"):
            return {"total_count": 1, "jobs": [{"name": "unrelated green check",
                                                   "status": "completed", "conclusion": "success"}]}
        return original_api(endpoint, **kwargs)

    deploy._gh_api = missing_check
    with pytest.raises(deploy.DeploymentError, match="incomplete, failed, skipped"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module
    assert deploy._read_identity(paths)["status"] == "UNKNOWN"


def test_self_upgrade_rejects_skip_worktree_candidate_drift(self_upgrade_fixture) -> None:
    deploy, paths, source, sha, module_path, _wrapper, args, _api_calls = self_upgrade_fixture
    old_module = module_path.read_bytes()
    candidate = source / "installer/local_deploy.py"
    candidate.write_bytes(candidate.read_bytes() + b"\n# skip-worktree hidden edit\n")
    command(["/usr/bin/git", "-C", str(source), "update-index", "--skip-worktree",
             "installer/local_deploy.py"])
    with pytest.raises(deploy.DeploymentError, match="exact Main Git blob"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module
    assert deploy._read_identity(paths)["status"] == "UNKNOWN"


def test_self_upgrade_rejects_wrong_attempt_expired_artifact_and_bad_verifier_result(
        self_upgrade_fixture, monkeypatch) -> None:
    deploy, paths, source, sha, module_path, _wrapper, args, _api_calls = self_upgrade_fixture
    old_module = module_path.read_bytes()
    original_api = deploy._gh_api

    def wrong_attempt(endpoint: str, **kwargs):
        value = original_api(endpoint, **kwargs)
        if endpoint.endswith("/runs/101"):
            value["run_attempt"] = 1
        return value

    monkeypatch.setattr(deploy, "_gh_api", wrong_attempt)
    with pytest.raises(deploy.DeploymentError, match="successful exact-SHA push"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module

    def expired_artifact(endpoint: str, **kwargs):
        value = original_api(endpoint, **kwargs)
        if endpoint.endswith("/artifacts/202"):
            value["expired"] = True
        return value

    monkeypatch.setattr(deploy, "_gh_api", expired_artifact)
    with pytest.raises(deploy.DeploymentError, match="artifact metadata"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module

    monkeypatch.setattr(deploy, "_gh_api", original_api)
    valid_download = deploy._gh_artifact_zip
    monkeypatch.setattr(deploy, "_gh_artifact_zip",
                        lambda _artifact, destination, **_kwargs: destination.write_bytes(b"corrupt zip"))
    with pytest.raises(deploy.DeploymentError, match="API digest"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module

    monkeypatch.setattr(deploy, "_gh_artifact_zip", valid_download)
    monkeypatch.setattr(deploy, "_run", lambda argv, **_kwargs: subprocess.CompletedProcess(
        argv, 0, json.dumps({"status": "wrong", "source_sha": sha, "run_id": "101",
                             "run_attempt": "2", "strict_aggregate": "passed",
                             "offline_source_checkout": "verified"}), "")
        if "evidence_bundle.py" in " ".join(map(str, argv)) else subprocess.CompletedProcess(argv, 1, "", "unexpected"))
    with pytest.raises(deploy.DeploymentError, match="result does not match"):
        deploy._self_upgrade(paths, source, sha, args)
    assert module_path.read_bytes() == old_module
    assert deploy._read_identity(paths)["status"] == "UNKNOWN"


@pytest.fixture(scope="module")
def _deployment_seed(tmp_path_factory, request) -> tuple[Path, str]:
    """Bootstrap once; only independent copies enter the deployment lifecycle."""
    root = tmp_path_factory.mktemp("deployment-seed")
    request.addfinalizer(lambda: cleanup_test_tmp_path(root))
    old_source = pristine_checkout(root)
    revision = command(["/usr/bin/git", "-C", str(old_source), "rev-parse", "HEAD"]).stdout.strip()
    target = root / "host"
    (target / "opt").mkdir(parents=True)
    for relative in ("etc/systemd/system", "usr/local/libexec/fwrouter"):
        (target / relative).mkdir(parents=True)
    command(["sh", str(old_source / "installer/install.sh"), "--deploy", "--component", "backend",
             "--target", str(target)])
    backend_env = target / "opt/fwrouter-api/.env"
    backend_env.write_text("FWROUTER_TEST_SETTING=preserve\n", encoding="utf-8")
    backend_env.chmod(0o600)
    marker = target / "var/lib/fwrouter-v2/state/preserve-me.db"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"sqlite-marker\x00with-existing-bytes")

    ui_target = target / "opt/fwrouter-ui"
    shutil.copytree(old_source / "ui", ui_target, symlinks=True)

    for source_rel, target_rel in (
            ("host/libexec/fwrouter/fwrouter-boot-preflight.sh",
             "usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh"),
            ("host/systemd/fwrouter-api.service", "etc/systemd/system/fwrouter-api.service")):
        destination = target / target_rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"previous source\n")
        destination.chmod(0o755 if source_rel.endswith(".sh") else 0o644)

    for path in target.rglob("*"):
        mode = path.lstat().st_mode
        assert stat.S_ISDIR(mode) or stat.S_ISREG(mode), path
    for path in sorted(ui_target.rglob("*"), reverse=True):
        if path.is_dir():
            path.chmod(0o775)
        else:
            path.chmod(0o664)
    ui_target.chmod(0o775)
    return target, revision


@pytest.fixture
def deployment_fixture(tmp_path: Path, request, _deployment_seed):
    return _prepare_deployment(tmp_path, request, _deployment_seed, with_old_source=True)


@pytest.fixture
def deployment_target_only(tmp_path: Path, request, _deployment_seed):
    return _prepare_deployment(tmp_path, request, _deployment_seed, with_old_source=False)


def _prepare_deployment(tmp_path: Path, request, _deployment_seed, *, with_old_source: bool):
    target = tmp_path / "host"
    release_root = target / "opt/.fwrouter-ui-releases"

    def cleanup_immutable_releases() -> None:
        # UI publication deliberately makes managed releases immutable. Restore
        # owner access only in this fixture's disposable installer target so
        # the non-root gate can remove its owned temporary tree.
        if not release_root.is_symlink() and release_root.exists():
            for path in sorted(release_root.rglob("*"), reverse=True):
                if path.is_dir() and not path.is_symlink():
                    path.chmod(path.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            release_root.chmod(release_root.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        cleanup_test_tmp_path(tmp_path)

    request.addfinalizer(cleanup_immutable_releases)
    source = ROOT
    old_source = pristine_checkout(tmp_path) if with_old_source else None
    seed, revision = _deployment_seed
    revision_root = old_source if old_source is not None else source
    assert command(["/usr/bin/git", "-C", str(revision_root), "rev-parse", "HEAD"]).stdout.strip() == revision
    shutil.copytree(seed, target, symlinks=True, copy_function=shutil.copy2)
    lock = "opt/.fwrouter-component-install.lock"
    original = (seed / lock).lstat()
    copied = (target / lock).lstat()
    assert (copied.st_dev, copied.st_ino) != (original.st_dev, original.st_ino)
    assert stat.S_ISREG(copied.st_mode) and stat.S_IMODE(copied.st_mode) == 0o600
    assert copied.st_uid == os.geteuid() and copied.st_nlink == 1
    backend_env = target / "opt/fwrouter-api/.env"
    marker = target / "var/lib/fwrouter-v2/state/preserve-me.db"

    import importlib.util
    spec = importlib.util.spec_from_file_location("test_local_deploy", MODULE)
    deploy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = deploy
    spec.loader.exec_module(deploy)
    paths = deploy.Paths(config=target / "etc/fwrouter/deploy-source.json", target_root=target,
                         state_dir=target / "var/lib/fwrouter-v2/state/controlled-rollout",
                         owner_uid=os.geteuid(), test_driver=True, api_healthy=True,
                         api_active=True, runtime_healthy=True, lifecycle_units_stopped=True)
    active = {"fwrouter-api.service": True, "fwrouter-xray-sub-gateway.service": True,
              "fwrouter-xray.service": True, "fwrouter-mihomo.service": True}
    calls = {"stop": 0}

    def owner_driver(lifecycle, action, state_dir, allow_timer_catchup, owner_source, owner_args):
        # This fixture models the lifecycle owner's private test state. The
        # production _validate_state_dir intentionally requires root; tests
        # instead create the disposable directory under the invoking UID.
        if state_dir.is_symlink():
            raise AssertionError("test lifecycle state directory must not be a symlink")
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_dir.chmod(0o700)
        selected_lifecycle = lifecycle
        if action == "stop" and owner_source != source:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "test_old_lifecycle", owner_source / "installer/controlled_backend_lifecycle.py")
            lifecycle = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = lifecycle
            spec.loader.exec_module(lifecycle)
            lifecycle.SOURCE_BACKEND = owner_source / "backend"
            lifecycle.TARGET_BACKEND = target / "opt/fwrouter-api"
            lifecycle.DEFAULT_STATE_DIR = state_dir
        for owner in {selected_lifecycle, lifecycle}:
            owner._is_active = lambda unit: active.get(unit, False)
            owner._api_health = lambda: True
            owner._wait_gateway_listener = lambda: None
        def systemctl(verb, unit):
            active[unit] = verb == "start"
            if calls.pop("fail_stop_after_checkpoint", False) and verb == "stop":
                raise OSError("synthetic systemctl stop failure after durable owner checkpoint")
        lifecycle._systemctl = systemctl
        if action == "stop":
            calls["stop"] += 1
            result = lifecycle._stop(state_dir)
        elif action == "transfer":
            args = SimpleNamespace(
                expected_operation_id=owner_args[owner_args.index("--expected-operation-id") + 1],
                expected_current_manifest_sha256=owner_args[
                    owner_args.index("--expected-current-manifest-sha256") + 1],
                expected_new_manifest_sha256=owner_args[
                    owner_args.index("--expected-new-manifest-sha256") + 1],
            )
            result = lifecycle._transfer(args, state_dir)
        else:
            result = lifecycle._resume(SimpleNamespace(allow_timer_catchup=allow_timer_catchup), state_dir)
        return subprocess.CompletedProcess([action, *owner_args], 0, json.dumps(result), "")

    def system_driver(argv):
        active["fwrouter-api.service"] = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    return deploy, paths, source, old_source, marker, backend_env, active, calls, owner_driver, system_driver


def test_apply_uses_real_installer_owners_preserves_state_and_retries_same_operation(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, marker, backend_env, active, calls, owner_driver, system_driver = deployment_fixture
    reserved_fds_before = {fd: fd_identity(fd) for fd in (8, 9)}
    selected_source = pristine_checkout(old_source.parent / "next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test source update"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    original_run = deploy._run
    failed = {"once": False}

    def fail_backend_once(argv, **kwargs):
        if (not failed["once"] and Path(argv[0]).name == "install.sh"
                and "--component" in argv and "backend" in argv and "ui" in argv):
            failed["once"] = True
            return subprocess.CompletedProcess(argv, 1, "", "synthetic installer interruption")
        return original_run(argv, **kwargs)

    monkeypatch.setattr(deploy, "_run", fail_backend_once)
    with pytest.raises(deploy.DeploymentError, match="installer failed"):
        deploy.apply(paths, selected_source, commit, owner_driver=owner_driver, system_driver=system_driver)
    failed_identity = deploy._read_identity(paths)
    assert failed_identity["last_verified_install"] is None
    assert failed_identity["operation"]["status"] == "FAILED"
    assert failed_identity["operation"]["lifecycle_status"] == "pending"
    assert failed_identity["operation"]["last_completed_stage"] == "lifecycle_stop_and_source_cas"
    checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    operation_id = checkpoint["operation_id"]
    assert checkpoint["status"] == "pending"
    assert active["fwrouter-api.service"] is False
    assert marker.read_bytes() == b"sqlite-marker\x00with-existing-bytes"
    assert backend_env.read_text(encoding="utf-8") == "FWROUTER_TEST_SETTING=preserve\n"
    assert stat.S_IMODE(backend_env.stat().st_mode) == 0o600
    assert calls["stop"] == 1

    monkeypatch.setattr(deploy, "_run", original_run)
    outcome = deploy.apply(paths, selected_source, commit, owner_driver=owner_driver, system_driver=system_driver)
    final_checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    assert outcome["status"] == "APPLIED"
    assert final_checkpoint["status"] == "complete"
    identity = deploy._read_identity(paths)
    assert identity["last_verified_install"]["git_sha"] == commit
    assert identity["last_verified_install"]["source_content"] == identity["last_verified_install"]["installed_content"]
    assert identity["last_verified_install"]["native_proof"]["status"] == "NOT_VERIFIED"
    assert identity["last_verified_install"]["acceptance"]["status"] == "NOT_VERIFIED"
    assert final_checkpoint["operation_id"] == operation_id
    assert len(final_checkpoint["source_transitions"]) == 1
    assert calls["stop"] == 1
    assert marker.read_bytes() == b"sqlite-marker\x00with-existing-bytes"
    assert backend_env.read_text(encoding="utf-8") == "FWROUTER_TEST_SETTING=preserve\n"
    assert stat.S_IMODE(backend_env.stat().st_mode) == 0o600
    assert stat.S_IMODE((paths.target("usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh")).stat().st_mode) == 0o755
    assert stat.S_IMODE((paths.target("etc/systemd/system/fwrouter-api.service")).stat().st_mode) == 0o644
    assert not list(paths.state_dir.glob("*.bak"))
    assert (paths.target("opt/fwrouter-ui")).is_symlink()
    assert (paths.target("opt/fwrouter-api/new-source-contract.txt")).read_text(encoding="utf-8") == "selected source\n"
    healthy_paths = deploy.Paths(config=paths.config, target_root=paths.target_root, state_dir=paths.state_dir,
                                 owner_uid=paths.owner_uid, test_driver=True, api_healthy=True,
                                 api_active=True, runtime_healthy=True, lifecycle_units_stopped=True)
    deploy._write_config(paths.config, selected_source, commit, paths.owner_uid)
    assert deploy.main(["--check"], paths_override=healthy_paths) == 0
    identity_before_check = (paths.state_dir / "deployment-identity.json").read_bytes()
    assert deploy.main(["--check"], paths_override=healthy_paths) == 0
    assert (paths.state_dir / "deployment-identity.json").read_bytes() == identity_before_check
    assert {fd: fd_identity(fd) for fd in (8, 9)} == reserved_fds_before
    unhealthy_paths = deploy.Paths(config=paths.config, target_root=paths.target_root, state_dir=paths.state_dir,
                                   owner_uid=paths.owner_uid, test_driver=True, api_healthy=True,
                                   api_active=True, runtime_healthy=False)
    checkpoint_before = (paths.state_dir / "pending.json").read_bytes()
    marker_before = marker.read_bytes()
    assert deploy.main([], paths_override=unhealthy_paths) == 1
    assert (paths.state_dir / "pending.json").read_bytes() == checkpoint_before
    assert marker.read_bytes() == marker_before


def test_apply_leaves_persistent_timers_pending_by_default(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, _marker, _env, active, _calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test source update"])
    active["fwrouter-traffic-collect.timer"] = True
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    outcome = deploy.apply(paths, selected_source, commit, owner_driver=owner_driver, system_driver=system_driver)
    checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    assert outcome["status"] == "APPLIED_WITH_PENDING_TIMERS"
    assert "fwrouter-traffic-collect.timer" in outcome["pending_units"]
    assert active["fwrouter-traffic-collect.timer"] is False
    assert checkpoint["status"] == "pending"
    identity = deploy._read_identity(paths)
    assert identity["operation"]["status"] == "PENDING"
    assert identity["last_verified_install"] is None
    assert identity["operation"]["acceptance"]["status"] == "NOT_VERIFIED"
    installs = {"count": 0}
    real_installer = deploy._run_installer

    def count_installer(*args, **kwargs):
        installs["count"] += 1
        return real_installer(*args, **kwargs)

    monkeypatch.setattr(deploy, "_run_installer", count_installer)
    healthy_paths = deploy.Paths(config=paths.config, target_root=paths.target_root, state_dir=paths.state_dir,
                                 owner_uid=paths.owner_uid, test_driver=True, api_healthy=True,
                                 api_active=True, runtime_healthy=True, lifecycle_units_stopped=True)
    repeated = deploy.apply(healthy_paths, selected_source, commit,
                            owner_driver=owner_driver, system_driver=system_driver)
    assert repeated["status"] == "APPLIED_WITH_PENDING_TIMERS"
    assert installs["count"] == 0


def test_stop_failure_after_owner_checkpoint_publishes_retryable_incomplete_identity(
        deployment_fixture, capsys) -> None:
    deploy, paths, _source, old_source, _marker, _env, _active, calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "stop-failure")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test stop failure"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()

    calls["fail_stop_after_checkpoint"] = True
    with pytest.raises(OSError, match="after durable owner checkpoint"):
        deploy.apply(paths, selected_source, commit, owner_driver=owner_driver,
                     system_driver=system_driver)

    identity_path = paths.state_dir / "deployment-identity.json"
    identity = deploy._read_identity(paths)
    checkpoint_path = paths.state_dir / "pending.json"
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert checkpoint["status"] == "pending"
    checkpoint_before_check = checkpoint_path.read_bytes()
    assert identity["last_verified_install"] is None
    assert identity["operation"]["status"] == "FAILED"
    assert identity["operation"]["lifecycle_status"] == "pending"
    assert identity["operation"]["lifecycle_operation_id"] == checkpoint["operation_id"]
    assert identity["operation"]["last_completed_stage"] == "lifecycle_stop"
    deploy._write_config(paths.config, selected_source, commit, paths.owner_uid)
    identity_before_check = identity_path.read_bytes()
    assert deploy.main(["--check", "--json"], paths_override=paths) == 0
    check_result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert check_result["status"] == "TRANSFER_PENDING_OPERATION"
    assert identity_path.read_bytes() == identity_before_check
    assert checkpoint_path.read_bytes() == checkpoint_before_check

    outcome = deploy.apply(paths, selected_source, commit, owner_driver=owner_driver,
                           system_driver=system_driver)
    assert outcome["status"] == "APPLIED"
    assert json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"] == "complete"


def test_ui_only_stop_failure_retry_finishes_same_owner_stop_before_publication(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, _marker, _env, active, calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "ui-only-stop-retry")
    ui_file = selected_source / "ui/index.html"
    ui_file.write_bytes(ui_file.read_bytes() + b"\n<!-- selected UI -->\n")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "ui/index.html"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "UI-only update"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"],
                                     text=True).strip()
    installed_digest = deploy._source_modules(selected_source, paths)[0]._manifest_digest(
        deploy._source_modules(selected_source, paths)[0]._backend_manifest(paths.target("opt/fwrouter-api")))
    selected_digest = deploy._source_modules(selected_source, paths)[0]._manifest_digest(
        deploy._source_modules(selected_source, paths)[0]._backend_manifest(selected_source / "backend"))
    assert installed_digest == selected_digest

    calls["fail_stop_after_checkpoint"] = True
    with pytest.raises(OSError, match="after durable owner checkpoint"):
        deploy.apply(paths, selected_source, commit, owner_driver=owner_driver,
                     system_driver=system_driver)

    checkpoint_path = paths.state_dir / "pending.json"
    checkpoint_before_retry = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    operation_id = checkpoint_before_retry["operation_id"]
    assert checkpoint_before_retry["status"] == "pending"
    assert checkpoint_before_retry["backend_manifest_sha256"] == installed_digest
    assert active["fwrouter-api.service"] is True
    assert any(not active.get(unit, False) for unit in (
        *deploy._source_modules(selected_source, paths)[0].RESTORE_ORDER,
        *deploy._source_modules(selected_source, paths)[0].PERSISTENT_TIMERS,
        *deploy._source_modules(selected_source, paths)[0].TRANSIENT_JOBS))
    assert calls["stop"] == 1

    installed_at_publication = {"observed": False}
    real_installer = deploy._run_installer

    def assert_quiesced_then_install(*args, **kwargs):
        assert calls["stop"] == 2
        assert all(not active.get(unit, False) for unit in (
            *deploy._source_modules(selected_source, paths)[0].RESTORE_ORDER,
            *deploy._source_modules(selected_source, paths)[0].PERSISTENT_TIMERS,
            *deploy._source_modules(selected_source, paths)[0].TRANSIENT_JOBS,
            deploy._source_modules(selected_source, paths)[0].API_UNIT))
        installed_at_publication["observed"] = True
        return real_installer(*args, **kwargs)

    monkeypatch.setattr(deploy, "_run_installer", assert_quiesced_then_install)
    outcome = deploy.apply(paths, selected_source, commit, owner_driver=owner_driver,
                           system_driver=system_driver)

    final_checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert outcome["status"] == "APPLIED"
    assert installed_at_publication["observed"]
    assert calls["stop"] == 2
    assert final_checkpoint["status"] == "complete"
    assert final_checkpoint["operation_id"] == operation_id
    assert final_checkpoint["backend_manifest_sha256"] == installed_digest


def test_api_start_failure_keeps_the_same_operation_retryable(deployment_fixture) -> None:
    deploy, paths, _source, old_source, _marker, _env, active, _calls, owner_driver, _system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test source update"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    starts = {"count": 0}

    def fail_first_start(argv):
        starts["count"] += 1
        if starts["count"] == 1:
            active["fwrouter-api.service"] = False
            return subprocess.CompletedProcess(argv, 1, "", "synthetic start failure")
        active["fwrouter-api.service"] = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(deploy.DeploymentError, match="API unit did not start"):
        deploy.apply(paths, selected_source, commit, owner_driver=owner_driver, system_driver=fail_first_start)
    checkpoint_path = paths.state_dir / "pending.json"
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    operation_id = checkpoint["operation_id"]
    assert checkpoint["status"] == "pending"
    assert active["fwrouter-api.service"] is False

    retry_paths = deploy.Paths(config=paths.config, target_root=paths.target_root, state_dir=paths.state_dir,
                               owner_uid=paths.owner_uid, test_driver=True, api_healthy=True,
                               api_active=False, runtime_healthy=True, lifecycle_units_stopped=True)
    outcome = deploy.apply(retry_paths, selected_source, commit,
                           owner_driver=owner_driver, system_driver=fail_first_start)
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert outcome["status"] == "APPLIED"
    assert checkpoint["status"] == "complete"
    assert checkpoint["operation_id"] == operation_id


@pytest.mark.parametrize("race_point", ["after_transfer", "before_lock"])
def test_backend_change_in_stop_to_lock_gap_fails_before_publication(
        deployment_fixture, monkeypatch, race_point: str) -> None:
    deploy, paths, _source, old_source, _marker, _env, active, _calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test source update"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    host_pair = paths.target("usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh")
    host_before = host_pair.read_bytes()
    installer_calls = {"count": 0}
    real_install = deploy._run_installer
    real_lock = deploy._component_lock

    def count_install(*args, **kwargs):
        installer_calls["count"] += 1
        return real_install(*args, **kwargs)

    def mutate_backend(target_paths):
        lifecycle, _lock, _ui = deploy._source_modules(selected_source, target_paths)
        entries = lifecycle._backend_manifest(target_paths.target("opt/fwrouter-api"))
        changed = target_paths.target("opt/fwrouter-api") / entries[0]["path"]
        changed.write_bytes(changed.read_bytes() + b"\nintervening writer\n")

    def mutate_then_lock(lock_module, target_paths):
        mutate_backend(target_paths)
        return real_lock(lock_module, target_paths)

    real_owner_driver = owner_driver

    def mutate_after_transfer(*args):
        result = real_owner_driver(*args)
        if args[1] == "transfer":
            mutate_backend(paths)
        return result

    monkeypatch.setattr(deploy, "_run_installer", count_install)
    if race_point == "after_transfer":
        owner_driver = mutate_after_transfer
    else:
        monkeypatch.setattr(deploy, "_component_lock", mutate_then_lock)
    with pytest.raises(deploy.DeploymentError, match="installed backend changed before publication"):
        deploy.apply(paths, selected_source, commit, owner_driver=owner_driver, system_driver=system_driver)
    assert installer_calls["count"] == 0
    assert host_pair.read_bytes() == host_before
    checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "pending"
    assert checkpoint["backend_manifest_sha256"] == deploy._source_modules(selected_source, paths)[0]._manifest_digest(
        deploy._source_modules(selected_source, paths)[0]._backend_manifest(selected_source / "backend"))
    assert active["fwrouter-api.service"] is False


def test_schema2_checkpoint_transfers_through_real_owner_compatibility(
        deployment_fixture) -> None:
    deploy, paths, _source, old_source, _marker, _env, _active, _calls, owner_driver, system_driver = deployment_fixture
    selected_source = pristine_checkout(old_source.parent / "legacy-next")
    (selected_source / "backend/new-source-contract.txt").write_text("selected source\n", encoding="utf-8")
    command(["/usr/bin/git", "-C", str(selected_source), "add", "backend/new-source-contract.txt"])
    command(["/usr/bin/git", "-C", str(selected_source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "test source update"])
    commit = subprocess.check_output(["/usr/bin/git", "-C", str(selected_source), "rev-parse", "HEAD"], text=True).strip()
    real_owner_driver = owner_driver

    def legacy_owner_driver(lifecycle, action, state_dir, allow_timer_catchup, owner_source, owner_args):
        result = real_owner_driver(lifecycle, action, state_dir, allow_timer_catchup, owner_source, owner_args)
        if action == "stop":
            checkpoint_path = state_dir / "pending.json"
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            checkpoint["schema"] = 2
            checkpoint.pop("maintenance_operation", None)
            checkpoint.pop("runtime_quiescence", None)
            checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
        return result

    outcome = deploy.apply(paths, selected_source, commit,
                           owner_driver=legacy_owner_driver, system_driver=system_driver)
    checkpoint = json.loads((paths.state_dir / "pending.json").read_text(encoding="utf-8"))
    assert outcome["status"] == "APPLIED"
    assert checkpoint["schema"] == 4
    assert checkpoint["status"] == "complete"
    assert checkpoint["source_transitions"][0]["to_manifest_sha256"] == checkpoint["backend_manifest_sha256"]


@pytest.mark.parametrize(
    ("xray_result", "expected_status"),
    [
        (subprocess.CompletedProcess([], 0, "active\n", ""), "NOOP"),
        (subprocess.CompletedProcess([], 3, "inactive\n", ""), "UNHEALTHY_CURRENT_SOURCE"),
        (subprocess.CompletedProcess([], 3, "failed\n", ""), "UNHEALTHY_CURRENT_SOURCE"),
        (subprocess.CompletedProcess([], 0, "unexpected\n", ""), "UNHEALTHY_CURRENT_SOURCE"),
        (subprocess.CompletedProcess([], 1, "active\n", "error"), "UNHEALTHY_CURRENT_SOURCE"),
        (OSError("systemctl unavailable"), "UNHEALTHY_CURRENT_SOURCE"),
        (subprocess.TimeoutExpired(["/usr/bin/systemctl"], 10), "UNHEALTHY_CURRENT_SOURCE"),
    ],
    ids=("active", "inactive", "failed", "malformed", "nonzero", "command-error", "timeout"),
)
def test_production_check_observes_xray_read_only_and_fails_closed(
        deployment_target_only, monkeypatch, xray_result, expected_status) -> None:
    deploy, paths, source, _old_source, _marker, _backend_env, _active, _calls, _owner_driver, _system_driver = deployment_target_only
    from dataclasses import replace

    paths = replace(paths, test_driver=False)
    # Match every installed component, including optional secondary UI assets,
    # so the test isolates the service-state decision on an actual content NOOP.
    shutil.copytree(source / "backend", paths.target("opt/fwrouter-api"), dirs_exist_ok=True)
    ui_target = paths.target("opt/fwrouter-ui")
    shutil.rmtree(ui_target)
    _lifecycle, _lock, ui_publication = deploy._source_modules(source, paths)
    ui_publication._source_tree(source / "ui", owner_uid=os.geteuid(), copy_to=ui_target)
    for source_rel, target_rel, mode in deploy.HOST_ROWS:
        target = paths.target(target_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / source_rel, target)
        target.chmod(mode)

    lifecycle, lock, ui = deploy._source_modules(source, paths)
    lifecycle._api_health = lambda: True
    lifecycle._gateway_listener_ready = lambda: True
    invocations: list[list[str]] = []

    def controlled_subprocess(argv, **kwargs):
        invocations.append(list(argv))
        assert kwargs.get("timeout") == 10
        assert kwargs.get("check") is False
        assert kwargs.get("text") is True
        assert "--" not in argv
        if argv == ["/usr/bin/systemctl", "is-active", "fwrouter-xray.service"]:
            if isinstance(xray_result, BaseException):
                raise xray_result
            return subprocess.CompletedProcess(argv, xray_result.returncode,
                                                xray_result.stdout, xray_result.stderr)
        if argv in (["/usr/bin/systemctl", "is-active", lifecycle.GATEWAY_UNIT],
                    ["/usr/bin/systemctl", "is-active", lifecycle.MIHOMO_UNIT]):
            return subprocess.CompletedProcess(argv, 0, "active\n", "")
        pytest.fail(f"unexpected systemctl invocation: {argv!r}")

    monkeypatch.setattr(lifecycle.subprocess, "run", controlled_subprocess)
    monkeypatch.setattr(deploy, "_source_modules", lambda _source, _paths: (lifecycle, lock, ui))

    # Create a valid completed checkpoint: it must not prevent a healthy NOOP.
    manifest = lifecycle._backend_manifest(source / "backend")
    paths.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    checkpoint = {
        "schema": lifecycle.SCHEMA,
        "operation_id": str(uuid.uuid4()),
        "status": "complete",
        "created_at": "2026-10-30T00:00:00Z",
        "backend_manifest": manifest,
        "backend_manifest_sha256": lifecycle._manifest_digest(manifest),
        "active_units": {unit: False for unit in {*lifecycle.RESTORE_ORDER,
                                                    *lifecycle.TRANSIENT_JOBS,
                                                    lifecycle.API_UNIT}},
        "pending_units": [],
        "initial_backend_manifest_sha256": lifecycle._manifest_digest(manifest),
        "source_transitions": [],
        "maintenance_operation": None,
        "runtime_quiescence": None,
    }
    checkpoint_path = paths.state_dir / "pending.json"
    checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
    checkpoint_path.chmod(0o600)

    observed = deploy._facts(source, paths, lifecycle, ui)
    assert observed[:3] == (True, True, True), observed
    invocations.clear()
    status = deploy.check(paths, source, "unused-by-check")

    assert status == expected_status
    assert invocations == [
        ["/usr/bin/systemctl", "is-active", lifecycle.GATEWAY_UNIT],
        ["/usr/bin/systemctl", "is-active", lifecycle.MIHOMO_UNIT],
        ["/usr/bin/systemctl", "is-active", "fwrouter-xray.service"],
    ]
    assert all(argv[:2] == ["/usr/bin/systemctl", "is-active"] for argv in invocations)


def test_staging_cleanup_requires_expired_owner_marker_and_unlocked_lease(
        deployment_fixture, monkeypatch, tmp_path) -> None:
    deploy, paths, *_ = deployment_fixture
    root = tmp_path / "isolated-tmp"
    root.mkdir()
    monkeypatch.setattr(deploy, "STAGING_ROOT", root)
    age = deploy.time.time() - deploy.STAGING_MAX_AGE - 60
    stale = root / "fwrouter-main-12345678"
    stale.mkdir(mode=0o700)
    lease = stale / deploy.STAGING_LEASE
    lease.write_bytes(deploy.STAGING_SIGNATURE)
    lease.chmod(0o600)
    os.utime(lease, (age, age))
    (stale / "abandoned-artifact").write_bytes(b"disposable")
    unknown = root / "fwrouter-main-abcdefgh"
    unknown.mkdir(mode=0o700)
    (unknown / "operator-data").write_text("preserve")

    with deploy._managed_staging_workspace(paths) as active:
        active_lease = active / deploy.STAGING_LEASE
        os.utime(active_lease, (age, age))
        result = deploy._cleanup_expired_staging(paths)
        assert result["failures"] == []
        assert result["reclaimed_bytes"] > 0
        assert active.is_dir()
        assert not stale.exists()
        assert (unknown / "operator-data").read_text() == "preserve"
    assert not active.exists()
    assert deploy._cleanup_expired_staging(paths) == {"reclaimed_bytes": 0, "failures": []}


def _stable_rollback_generations(deployment_fixture, monkeypatch, capsys, *, accept_latest=True, change_backend=True):
    deploy, paths, _, old_source, *_, owner_driver, system_driver = deployment_fixture
    origin = pristine_checkout(old_source.parent / "rollback-origin")
    monkeypatch.setattr(deploy, "MAIN_ORIGIN", str(origin))
    monkeypatch.setattr(deploy, "_current_main",
                        lambda: command(["/usr/bin/git", "-C", str(origin), "rev-parse", "refs/heads/main"]).stdout.strip())
    monkeypatch.setattr(deploy, "_stable_qualification", lambda _source, sha, *_: _qualification(sha))
    proof = {"status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64}
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: dict(proof))

    def invoke(*argv):
        code = deploy.main([*argv, "--json"], paths_override=paths, owner_driver=owner_driver,
                           system_driver=system_driver)
        return code, json.loads(capsys.readouterr().out)

    shas = []
    for version in ("stable-a", "stable-b", "stable-c"):
        (origin / "ui/index.html").write_text(version)
        command(["/usr/bin/git", "-C", str(origin), "add", "ui/index.html"])
        if version == "stable-c" and change_backend:
            marker = origin / "backend/fwrouter_api/__init__.py"
            with marker.open("a", encoding="utf-8") as stream:
                stream.write("\n# newer backend content\n")
            for name in ("new-a.json", "new-b.json"):
                (marker.parent / name).write_text("{}\n")
            command(["/usr/bin/git", "-C", str(origin), "add", "backend/fwrouter_api/__init__.py",
                     "backend/fwrouter_api/new-a.json", "backend/fwrouter_api/new-b.json"])
        if version == "stable-c" and not accept_latest:
            proof.update(status="NOT_VERIFIED", reason="awaiting native proof")
        command(["/usr/bin/git", "-C", str(origin), "-c", "user.name=FWRouter Test",
                 "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", version])
        sha = command(["/usr/bin/git", "-C", str(origin), "rev-parse", "HEAD"]).stdout.strip()
        command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", sha])
        shas.append(sha)
        code, result = invoke("--stable")
        if not accept_latest and version == "stable-c":
            assert code == 3 and result["installed_content"] == "VERIFIED", result["stages"]
            assert result["storage"]["stable_rollback"] == shas[1]
            break
        assert code == 0, result["stages"]
        assert result["status"] == "SUCCESS"
        assert result["storage"]["stable_current"] == sha
        assert result["backup"]["status"] == ("SKIP" if version == "stable-c" and change_backend else "NOT_CREATED")
    return invoke, shas, proof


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
    owner, _, ui = deploy._source_modules(origin, paths)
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

    def verify(argv, **kwargs):
        if argv[:3] == git and argv[3:] in reads:
            return deploy._run(argv, **kwargs)
        # Stand in for the installed interpreter, not for the updater's file, pin or stamp checks.
        assert argv[:4] == ["fixture-python", "-I", "-B", "-c"]
        assert "_validate_database_file" in argv[4] and "_hash_regular_file" in argv[4]
        assert argv[5:] == [str(backup), backup_sha, deploy.DEPLOYMENT_LEGACY_SCHEMA27]
        assert kwargs == {"timeout": 180, "host_environment": True}
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            assert [row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"]
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            schema = inspect_database_schema(db, allow_legacy_schema27_profiles=False)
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
        monkeypatch.setattr(module, "_run", verify)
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

    def stop(selected, root, commit, **_kwargs):
        assert selected.stable_source == source and root == origin and commit == sha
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
        assert argv[0] == "fixture-python" and argv[-3] == str(backup)
        events.append("verify")
        failed = hashlib.sha256(backup.read_bytes()).hexdigest() != argv[-2]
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
    monkeypatch.setattr(deploy, "_run", verify)

    result = {"stages": {}}
    error = deploy.DeploymentError if case in {"unsafe-mode", "missing-file", "corrupt", "sidecar",
                                              "dangling-sidecar", "sidecar-during-final-check",
                                              "changed-after-admission"} else deploy.DeploymentIncomplete
    with pytest.raises(BeforePublication if "publish" in expected else error):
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
        return
    assert code == 3 and report["status"] == report["result"] == "INCOMPLETE"
    assert stages["Stable rollback"]["status"] == "INCOMPLETE"
    assert "VERIFIED_CONTENT" in stages["Stable rollback"]["detail"]
    code, blocked = invoke("--rollback")
    assert code == 3 and blocked["source_commit"] == shas[1]
    assert blocked["stages"]["CI"] == {
        "status": "INCOMPLETE", "detail": "Stable rollback requires a completed, content-verified installation."}
    assert deploy._identity_path(paths).read_bytes() == identity and calls == before


def test_verified_stable_generations_rotate_and_rollback_reconstructs_the_previous_source(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, _source, marker, env, active, calls, *_ = deployment_fixture
    database_bytes, env_bytes = marker.read_bytes(), env.read_bytes()
    invoke, shas, proof = _stable_rollback_generations(deployment_fixture, monkeypatch, capsys)
    accepted = deploy._read_identity(paths)
    assert accepted["stable_current"]["source_sha"] == shas[2]
    assert accepted["stable_previous"]["source_sha"] == shas[1]
    assert shas[0] not in json.dumps({key: accepted[key] for key in ("stable_current", "stable_previous")})
    before = calls.copy()
    code, result = invoke("--stable")
    assert code == 0 and result["content_noop"]
    assert result["acceptance"]["status"] == "VERIFIED"
    assert result["deployment_identity"] == accepted
    assert calls == before

    corrupt = json.loads(json.dumps(accepted))
    corrupt["stable_previous"]["installed_content"]["ui_sha256"] = "f" * 64
    deploy._write_identity(paths, corrupt)
    code, result = invoke("--rollback")
    assert code == 3
    assert calls == before
    assert (paths.target("opt/fwrouter-ui/index.html")).read_text() == "stable-c"
    deploy._write_identity(paths, accepted)

    # A previous acceptance alone does not establish ownership of installed bytes.
    wrong_owner = json.loads(json.dumps(accepted))
    wrong_owner["stable_current"]["proof_sha256"] = "0" * 64
    deploy._write_identity(paths, wrong_owner)
    code, rejected = invoke("--stable")
    assert code == 3 and rejected["content_noop"] and rejected["native_proof"]["status"] == "PASS"
    assert rejected["acceptance"]["status"] == "NOT_VERIFIED"
    deploy._emit_result(rejected, as_json=False)
    assert "Active Stable:" not in capsys.readouterr().out
    assert deploy._read_identity(paths) == wrong_owner
    assert invoke("--rollback")[0] == 3
    assert calls == before
    deploy._write_identity(paths, accepted)

    code, result = invoke("--rollback")
    assert code == 0, result["stages"]
    assert result["storage"]["stable_current"] == shas[1]
    assert result["storage"]["stable_previous"] == shas[2]
    assert result["backup"]["status"] == "SKIP"
    assert (paths.target("opt/fwrouter-ui/index.html")).read_text() == "stable-b"
    assert "# newer backend content" not in paths.target("opt/fwrouter-api/fwrouter_api/__init__.py").read_text()
    assert not paths.target("opt/fwrouter-api/fwrouter_api/new-a.json").exists()
    assert not paths.target("opt/fwrouter-api/fwrouter_api/new-b.json").exists()
    assert active["fwrouter-xray.service"] and active["fwrouter-mihomo.service"]

    # Reinstall C after the rollback to B. The old C content is reusable, not its proof.
    rolled_back = deploy._read_identity(paths)["stable_current"]
    assert rolled_back["source_sha"] == shas[1]
    proof["proof_sha256"] = "d" * 64
    code, restored = invoke("--stable")
    assert code == 0 and restored["result"] == "SUCCESS", restored["stages"]
    assert restored["source_commit"] == restored["installed_version"] == shas[2]
    assert restored["storage"]["stable_rollback"] == shas[1]
    assert restored["acceptance"]["status"] == "VERIFIED"
    final = deploy._read_identity(paths)
    assert final == restored["deployment_identity"]
    assert "stable_admission" not in final and "rollback_admission" not in final
    assert final["stable_previous"] == rolled_back
    current = final["stable_current"]
    last = final["last_verified_install"]
    assert current["source_sha"] == last["git_sha"] == shas[2]
    assert current["proof_sha256"] == proof["proof_sha256"] != accepted["stable_current"]["proof_sha256"]
    assert last["native_proof"]["evidence_refs"] == [proof["proof_sha256"]]

    origin = Path(deploy.MAIN_ORIGIN)
    lifecycle, _, ui = deploy._source_modules(origin, paths)
    expected = deploy._source_content_identity(origin, lifecycle, ui, paths)
    assert expected == accepted["stable_current"]["installed_content"] == current["installed_content"]
    assert last["source_content"] == last["installed_content"] == expected
    assert deploy._installed_content_identity(origin, paths, lifecycle, ui) == expected
    assert paths.target("opt/fwrouter-ui/index.html").read_text() == "stable-c"
    assert "# newer backend content" in paths.target("opt/fwrouter-api/fwrouter_api/__init__.py").read_text()

    identity_file = paths.state_dir / "deployment-identity.json"
    before_noop = identity_file.read_bytes()
    before = calls.copy()
    code, noop = invoke("--stable")
    assert code == 0 and noop["result"] == "NOOP" and noop["content_noop"], noop["stages"]
    assert not noop["components"]["updated"] and calls == before
    assert noop["deployment_identity"] == final and identity_file.read_bytes() == before_noop
    assert marker.read_bytes() == database_bytes and env.read_bytes() == env_bytes


def test_unaccepted_stable_returns_to_current_and_resumes_only_its_pinned_rollback(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, marker, env, _, calls, *_ = deployment_fixture
    invoke, shas, proof = _stable_rollback_generations(deployment_fixture, monkeypatch, capsys, accept_latest=False)
    first = paths.target("opt/fwrouter-api/fwrouter_api/new-a.json")
    second = first.with_name("new-b.json")
    before = calls.copy()
    real_run = deploy._run

    def missing_owner(argv, **kwargs):
        if argv[-1] == f"{shas[2]}:refs/fwrouter/old-owner":
            return subprocess.CompletedProcess(argv, 1, "", "installed SHA unavailable")
        return real_run(argv, **kwargs)

    with monkeypatch.context() as missing:
        missing.setattr(deploy, "_run", missing_owner)
        assert invoke("--rollback")[0] == 3
    assert calls == before and first.exists() and second.exists()

    lifecycle, _, ui = deploy._source_modules(old_source, paths)
    plan = deploy._prepare_backend_retirements(paths, old_source, lifecycle)
    alias = old_source.parent / "other-owner"
    os.link(second, alias)
    with pytest.raises(deploy.DeploymentError, match="ownership or links"):
        deploy._retire_installed_backend_files(paths, old_source, lifecycle, plan)
    assert first.exists() and second.exists()
    alias.unlink()
    original = second.read_bytes()
    second.write_bytes(b"modified")
    with pytest.raises(deploy.DeploymentError, match="unpinned extra"):
        deploy._retire_installed_backend_files(paths, old_source, lifecycle, plan)
    assert first.exists() and second.read_bytes() == b"modified"
    second.write_bytes(original)
    unexpected = first.with_name("operator-file")
    unexpected.write_text("must survive")
    assert invoke("--rollback")[0] == 3
    assert calls == before and unexpected.read_text() == "must survive"
    unexpected.unlink()

    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == second:
            raise OSError("interrupted during retirement")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "unlink", interrupt)
        code, result = invoke("--rollback")
    assert code == 1, result["stages"]
    assert not first.exists() and second.exists()
    pending = deploy._read_identity(paths)
    assert pending["rollback_admission"]["source_sha"] == shas[1]
    assert pending["operation"]["retire_paths"] == plan
    after_stop = calls.copy()
    corrupt = json.loads(json.dumps(pending))
    corrupt["operation"]["retire_paths"].pop(0)
    deploy._write_identity(paths, corrupt)
    assert invoke("--rollback")[0] == 3
    assert calls == after_stop and second.exists()
    deploy._write_identity(paths, pending)

    checkpoint = lifecycle._read_checkpoint(paths.state_dir / "pending.json")
    checkpoint["source_transitions"][-1]["from_manifest_sha256"] = "0" * 64
    with deploy._temporary_main(paths, pending["rollback_admission"], additionally_fetch_sha=shas[2]) as source:
        selected = deploy.replace(paths, stable_source=source, retire_paths=plan)
        with monkeypatch.context() as mismatch:
            mismatch.setattr(lifecycle, "_read_checkpoint", lambda _: checkpoint)
            with pytest.raises(deploy.DeploymentIncomplete, match="both backend pins"):
                deploy._stable_rollback_retirements(selected, lifecycle, ui, pending, pending["stable_current"])
    assert calls == after_stop and second.exists()

    # Exercise the actual backup gate, not the disposable-target shortcut.
    live_gate = deploy.replace(paths, test_driver=False)
    with pytest.raises(deploy.DeploymentIncomplete, match="verified SQLite backup"):
        deploy._ensure_dev_baseline_backup(live_gate, lifecycle, {}, {}, returning=True, verify_only=True)
    candidate = {"id": "c" * 32, "source_sha": shas[1], "schema": 27,
                 "backend_sha256": pending["stable_current"]["installed_content"]["backend_sha256"],
                 "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    previous = {**candidate, "id": "a" * 32, "source_sha": shas[0]}
    pending.update(database_rollback=previous, database_rollback_candidate=candidate)
    deploy._write_identity(paths, pending)
    verified = []
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda _p, _l, pin: verified.append(pin))
    deploy._ensure_dev_baseline_backup(live_gate, lifecycle, {}, {}, returning=True, verify_only=True)
    assert verified == [candidate] and deploy._read_identity(paths) == pending

    code, result = invoke("--rollback")
    assert code == 3 and result["installed_content"] == "VERIFIED", result["stages"]
    assert not second.exists() and result["storage"]["stable_rollback"] == shas[1]
    assert result["rollback_database_backup"] == "VERIFIED"
    assert verified[-1] == candidate
    code, retry = invoke("--rollback")
    assert code == 3 and retry["content_noop"]
    assert deploy._read_identity(paths)["rollback_admission"] == pending["rollback_admission"]
    proof.update(status="PASS", reason=None)
    code, accepted = invoke("--rollback")
    assert code == 0 and accepted["content_noop"], accepted["stages"]
    assert calls == after_stop
    final = deploy._read_identity(paths)
    assert "rollback_admission" not in final and "stable_admission" not in final
    assert final["stable_current"]["source_sha"] == shas[1]
    assert final["stable_previous"] == pending["stable_previous"]
    assert final["database_rollback"] == previous and final["database_rollback_candidate"] == candidate
    assert accepted["storage"]["stable_rollback"] == shas[0]
    assert accepted["rollback_database_backup"] == "VERIFIED" and verified[-1] == previous
    assert "database_rollback_retired" not in final and "dev_baseline_backup" not in final
    assert marker.read_bytes() == b"sqlite-marker\x00with-existing-bytes"
    assert env.read_text() == "FWROUTER_TEST_SETTING=preserve\n"


def test_unaccepted_stable_returns_to_current_and_resumes_only_its_pinned_rollback(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, old_source, marker, env, _, calls, *_ = deployment_fixture
    invoke, shas, proof = _stable_rollback_generations(deployment_fixture, monkeypatch, capsys, accept_latest=False)
    first = paths.target("opt/fwrouter-api/fwrouter_api/new-a.json")
    second = first.with_name("new-b.json")
    before = calls.copy()
    real_run = deploy._run

    def missing_owner(argv, **kwargs):
        if argv[-1] == f"{shas[2]}:refs/fwrouter/old-owner":
            return subprocess.CompletedProcess(argv, 1, "", "installed SHA unavailable")
        return real_run(argv, **kwargs)

    with monkeypatch.context() as missing:
        missing.setattr(deploy, "_run", missing_owner)
        assert invoke("--rollback")[0] == 3
    assert calls == before and first.exists() and second.exists()

    lifecycle, _, ui = deploy._source_modules(old_source, paths)
    plan = deploy._prepare_backend_retirements(paths, old_source, lifecycle)
    alias = old_source.parent / "other-owner"
    os.link(second, alias)
    with pytest.raises(deploy.DeploymentError, match="ownership or links"):
        deploy._retire_installed_backend_files(paths, old_source, lifecycle, plan)
    assert first.exists() and second.exists()
    alias.unlink()
    original = second.read_bytes()
    second.write_bytes(b"modified")
    with pytest.raises(deploy.DeploymentError, match="unpinned extra"):
        deploy._retire_installed_backend_files(paths, old_source, lifecycle, plan)
    assert first.exists() and second.read_bytes() == b"modified"
    second.write_bytes(original)
    unexpected = first.with_name("operator-file")
    unexpected.write_text("must survive")
    assert invoke("--rollback")[0] == 3
    assert calls == before and unexpected.read_text() == "must survive"
    unexpected.unlink()

    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == second:
            raise OSError("interrupted during retirement")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "unlink", interrupt)
        code, result = invoke("--rollback")
    assert code == 1, result["stages"]
    assert not first.exists() and second.exists()
    pending = deploy._read_identity(paths)
    assert pending["rollback_admission"]["source_sha"] == shas[1]
    assert pending["operation"]["retire_paths"] == plan
    after_stop = calls.copy()
    corrupt = json.loads(json.dumps(pending))
    corrupt["operation"]["retire_paths"].pop(0)
    deploy._write_identity(paths, corrupt)
    assert invoke("--rollback")[0] == 3
    assert calls == after_stop and second.exists()
    deploy._write_identity(paths, pending)

    checkpoint = lifecycle._read_checkpoint(paths.state_dir / "pending.json")
    checkpoint["source_transitions"][-1]["from_manifest_sha256"] = "0" * 64
    with deploy._temporary_main(paths, pending["rollback_admission"], additionally_fetch_sha=shas[2]) as source:
        selected = deploy.replace(paths, stable_source=source, retire_paths=plan)
        with monkeypatch.context() as mismatch:
            mismatch.setattr(lifecycle, "_read_checkpoint", lambda _: checkpoint)
            with pytest.raises(deploy.DeploymentIncomplete, match="both backend pins"):
                deploy._stable_rollback_retirements(selected, lifecycle, ui, pending, pending["stable_current"])
    assert calls == after_stop and second.exists()

    # Exercise the actual backup gate, not the disposable-target shortcut.
    live_gate = deploy.replace(paths, test_driver=False)
    with pytest.raises(deploy.DeploymentIncomplete, match="verified SQLite backup"):
        deploy._ensure_dev_baseline_backup(live_gate, lifecycle, {}, {}, returning=True, verify_only=True)
    candidate = {"id": "c" * 32, "source_sha": shas[1], "schema": 27,
                 "backend_sha256": pending["stable_current"]["installed_content"]["backend_sha256"],
                 "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    previous = {**candidate, "id": "a" * 32, "source_sha": shas[0]}
    pending.update(database_rollback=previous, database_rollback_candidate=candidate)
    deploy._write_identity(paths, pending)
    verified = []
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda _p, _l, pin: verified.append(pin))
    deploy._ensure_dev_baseline_backup(live_gate, lifecycle, {}, {}, returning=True, verify_only=True)
    assert verified == [candidate] and deploy._read_identity(paths) == pending

    code, result = invoke("--rollback")
    assert code == 3 and result["installed_content"] == "VERIFIED", result["stages"]
    assert not second.exists() and result["storage"]["stable_rollback"] == shas[1]
    assert result["rollback_database_backup"] == "VERIFIED"
    assert verified[-1] == candidate
    code, retry = invoke("--rollback")
    assert code == 3 and retry["content_noop"]
    assert deploy._read_identity(paths)["rollback_admission"] == pending["rollback_admission"]
    proof.update(status="PASS", reason=None)
    code, accepted = invoke("--rollback")
    assert code == 0 and accepted["content_noop"], accepted["stages"]
    assert calls == after_stop
    final = deploy._read_identity(paths)
    assert "rollback_admission" not in final and "stable_admission" not in final
    assert final["stable_current"]["source_sha"] == shas[1]
    assert final["stable_previous"] == pending["stable_previous"]
    assert final["database_rollback"] == previous and final["database_rollback_candidate"] == candidate
    assert accepted["storage"]["stable_rollback"] == shas[0]
    assert accepted["rollback_database_backup"] == "VERIFIED" and verified[-1] == previous
    assert "database_rollback_retired" not in final and "dev_baseline_backup" not in final
    assert marker.read_bytes() == b"sqlite-marker\x00with-existing-bytes"
    assert env.read_text() == "FWROUTER_TEST_SETTING=preserve\n"


def test_retired_backup_is_preserved_while_configured_recovery_references_it(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True)
    record = deploy._identity_record_base(paths)
    pin = {"id": "a" * 32, "source_sha": "b" * 40, "backend_sha256": "c" * 64, "schema": 27,
           "filename": "rollback-" + "d" * 32 + ".bak", "sha256": "e" * 64, "snapshot_sha256": "f" * 64}
    record["database_rollback_retired"] = pin
    record["database_rollback"] = {**pin, "id": "1" * 32}
    deploy._write_identity(paths, record)
    retired_path = deploy._backup_directory(paths, pin) / pin["filename"]
    monkeypatch.setattr(deploy, "_read_acceptance_policy", lambda _: {
        "recovery": {"backup_path": str(retired_path)}})
    monkeypatch.setattr(deploy, "_remove_obsolete_managed_backup", lambda *_: pytest.fail("removed recovery backup"))
    result = {}
    deploy._cleanup_retired_backup(paths, SimpleNamespace(), result)
    assert "configured recovery backup pin" in result["storage"]["retained"][0]["reason"]
    assert deploy._read_identity(paths)["database_rollback_retired"] == pin


@pytest.mark.parametrize("scenario", ["existing", "missing", "active_dev", "pending", "policy",
                                      "unknown_file", "invalid_replacement", "corrupt_replacement", "interrupted_write",
                                      "current_baseline", "completed_updater", "pending_updater",
                                      "failed_updater", "unknown_complete"])
def test_obsolete_dev_baseline_backup_is_removed_after_valid_stable_rollback(
        deployment_target_only, monkeypatch, scenario) -> None:
    import sqlite3

    deploy, paths, *_ = deployment_target_only
    paths.state_dir.mkdir(mode=0o700, parents=True)
    root = paths.state_dir / "deploy-rollback-backups"
    root.mkdir(mode=0o700)

    def create_pin(identifier, source_sha, backend_sha):
        directory = root / identifier
        directory.mkdir(mode=0o700)
        filename = f"rollback-{'d' * 32}.bak"
        path = directory / filename
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE fixture(value TEXT)")
            connection.execute("INSERT INTO fixture VALUES ('disposable')")
        path.chmod(0o600)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return ({"id": identifier, "source_sha": source_sha, "backend_sha256": backend_sha,
                 "schema": 27, "filename": filename, "sha256": digest,
                 "snapshot_sha256": digest}, path)

    obsolete, obsolete_path = create_pin("a" * 32, "1" * 40, "2" * 64)
    if scenario == "missing":
        obsolete_path.unlink()
        obsolete_path.parent.rmdir()
    rollback, rollback_path = create_pin("b" * 32, "3" * 40, "4" * 64)
    current = {"source_sha": "5" * 40, "installed_content": {"backend_sha256": "6" * 64}}
    previous = {"source_sha": "3" * 40, "installed_content": {"backend_sha256": "4" * 64}}
    record = deploy._identity_record_base(paths)
    record.update({"stable_current": current, "stable_previous": previous,
                   "last_verified_install": {"fixture": True},
                   "operation": {"status": "VERIFIED_CONTENT"},
                   "dev_baseline_backup": obsolete, "database_rollback": rollback})
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: json.loads(json.dumps(record)))
    writes = []
    def save(_paths, value):
        if scenario == "interrupted_write" and not writes:
            writes.append("interrupted")
            raise OSError("interrupted identity publication")
        record.clear()
        record.update(value)
        writes.append("saved")
    monkeypatch.setattr(deploy, "_write_identity", save)
    monkeypatch.setattr(deploy, "_accepted_stable_pin", lambda _last: current)
    monkeypatch.setattr(deploy, "_read_acceptance_policy", lambda _paths: {})

    def verify_sqlite(_paths, _lifecycle, pin):
        path = deploy._backup_directory(paths, pin) / pin["filename"]
        info = deploy._protected_backup_file(paths, path)
        if deploy._backup_file_digest(path, info) != pin["sha256"]:
            raise deploy.DeploymentError("backup digest mismatch")
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    monkeypatch.setattr(deploy, "_validate_managed_backup", verify_sqlite)
    lifecycle = SimpleNamespace(_read_checkpoint=lambda _path: {"status": "pending"})
    if scenario == "active_dev":
        record["dev_current"] = {"source_sha": "1" * 40}
    elif scenario == "pending":
        (paths.state_dir / "pending.json").write_text("{}")
    elif scenario == "policy":
        monkeypatch.setattr(deploy, "_read_acceptance_policy",
                            lambda _paths: {"recovery": {"backup_path": str(obsolete_path)}})
    elif scenario == "unknown_file":
        (obsolete_path.parent / "user-file").write_text("preserve")
    elif scenario == "invalid_replacement":
        rollback_path.unlink()
    elif scenario == "corrupt_replacement":
        rollback_path.write_bytes(b"corrupt")
    elif scenario in {"completed_updater", "pending_updater", "failed_updater", "unknown_complete"}:
        record["operation"] = {
            "kind": "other" if scenario == "unknown_complete" else "self_upgrade",
            "status": {"completed_updater": "COMPLETE", "pending_updater": "PENDING",
                       "failed_updater": "FAILED", "unknown_complete": "COMPLETE"}[scenario],
        }
    elif scenario == "current_baseline":
        obsolete.update(source_sha=current["source_sha"],
                        backend_sha256=current["installed_content"]["backend_sha256"])
        record["dev_baseline_backup"] = obsolete
    result = {}
    deploy._cleanup_dev_baseline_backup(paths, lifecycle, result)
    if scenario in {"active_dev", "pending", "policy", "unknown_file", "invalid_replacement", "corrupt_replacement",
                    "pending_updater", "failed_updater", "unknown_complete"}:
        assert obsolete_path.exists()
        assert record["dev_baseline_backup"] == obsolete
        assert not writes
        if scenario in {"unknown_file", "invalid_replacement", "corrupt_replacement"}:
            assert result["storage"]["cleanup_failures"]
        return
    if scenario == "interrupted_write":
        assert not obsolete_path.exists()
        assert record["dev_baseline_backup"] == obsolete
        assert result["storage"]["cleanup_failures"]
        result = {}
        deploy._cleanup_dev_baseline_backup(paths, lifecycle, result)

    assert not obsolete_path.exists(), result
    assert rollback_path.exists()
    assert deploy._read_identity(paths).get("dev_baseline_backup") is None
    assert not result.get("storage", {}).get("cleanup_failures")
    if scenario not in {"missing", "interrupted_write"}:
        assert result["storage"]["cleanup_reclaimed_bytes"] > 0
    else:
        assert result["storage"]["cleanup_reclaimed_bytes"] == 0

    before = json.loads(json.dumps(record))
    deploy._cleanup_dev_baseline_backup(paths, lifecycle, {})
    assert record == before


def test_obsolete_dev_baseline_backup_is_preserved_without_matching_replacement(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    backup = {"id": "a" * 32, "source_sha": "1" * 40, "backend_sha256": "2" * 64,
              "schema": 27, "filename": "rollback-" + "d" * 32 + ".bak",
              "sha256": "e" * 64, "snapshot_sha256": "f" * 64}
    current = {"source_sha": "5" * 40, "installed_content": {"backend_sha256": "6" * 64}}
    previous = {"source_sha": "3" * 40, "installed_content": {"backend_sha256": "9" * 64}}
    record = {"stable_current": current, "stable_previous": previous,
              "last_verified_install": {"fixture": True},
              "operation": {"status": "VERIFIED_CONTENT"}, "dev_baseline_backup": backup}
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: record)
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, value: record.update(value))
    monkeypatch.setattr(deploy, "_accepted_stable_pin", lambda _last: current)
    monkeypatch.setattr(deploy, "_validate_managed_backup",
                        lambda *_: pytest.fail("must not validate/delete without replacement"))
    monkeypatch.setattr(deploy, "_read_acceptance_policy", lambda _paths: {})
    result = {}
    deploy._cleanup_dev_baseline_backup(paths, SimpleNamespace(), result)
    assert record["dev_baseline_backup"] == backup
    assert result["storage"]["retained"]


def test_backup_storage_alias_matches_complete_and_reservation_pins(deployment_fixture) -> None:
    deploy, paths, *_ = deployment_fixture
    reservation = {"id": "a" * 32, "source_sha": "b" * 40,
                   "backend_sha256": "c" * 64, "schema": 27}
    complete = {**reservation, "filename": "rollback-" + "d" * 32 + ".bak",
                "sha256": "e" * 64, "snapshot_sha256": "f" * 64}
    assert deploy._same_managed_backup_storage(paths, reservation, complete)


@pytest.mark.parametrize("scenario", ["retire", "active_dev", "candidate", "pending", "policy",
                                      "wrong_replacement", "missing_replacement",
                                      "interrupted_alias_write", "interrupted_final_write"])
def test_retired_backup_cleanup_retires_stale_baseline_alias_before_deletion(
        deployment_target_only, monkeypatch, scenario) -> None:
    import sqlite3

    deploy, paths, *_ = deployment_target_only
    paths.state_dir.mkdir(mode=0o700, parents=True)
    root = paths.state_dir / "deploy-rollback-backups"
    root.mkdir(mode=0o700)

    def create_pin(identifier, source_sha, backend_sha):
        directory = root / identifier
        directory.mkdir(mode=0o700)
        filename = f"rollback-{'d' * 32}.bak"
        path = directory / filename
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE fixture(value TEXT)")
            connection.execute("INSERT INTO fixture VALUES ('disposable')")
        path.chmod(0o600)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return ({"id": identifier, "source_sha": source_sha, "backend_sha256": backend_sha,
                 "schema": 27, "filename": filename, "sha256": digest,
                 "snapshot_sha256": digest}, path)

    retired, retired_path = create_pin("a" * 32, "1" * 40, "2" * 64)
    current, current_path = create_pin("b" * 32, "3" * 40, "4" * 64)
    alias = {**retired, "source_sha": "7" * 40}
    previous = {"source_sha": "3" * 40, "installed_content": {"backend_sha256": "4" * 64}}
    record = {"database_rollback_retired": retired, "database_rollback": current,
              "dev_baseline_backup": alias, "stable_previous": previous,
              "operation": {"status": "VERIFIED_CONTENT"}}
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: json.loads(json.dumps(record)))
    writes = []
    def save(_paths, value):
        interrupted = ((scenario == "interrupted_alias_write" and len(writes) == 0)
                       or (scenario == "interrupted_final_write" and len(writes) == 1))
        writes.append("attempt")
        if interrupted:
            raise OSError("interrupted identity publication")
        record.clear()
        record.update(value)
    monkeypatch.setattr(deploy, "_write_identity", save)
    monkeypatch.setattr(deploy, "_read_acceptance_policy", lambda _paths: {})

    def verify_sqlite(_paths, _lifecycle, pin):
        path = deploy._backup_directory(paths, pin) / pin["filename"]
        info = deploy._protected_backup_file(paths, path)
        if deploy._backup_file_digest(path, info) != pin["sha256"]:
            raise deploy.DeploymentError("backup digest mismatch")
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    monkeypatch.setattr(deploy, "_validate_managed_backup", verify_sqlite)
    lifecycle = SimpleNamespace(_read_checkpoint=lambda _path: {"status": "pending"})
    if scenario == "active_dev":
        record["dev_current"] = {"source_sha": alias["source_sha"]}
    elif scenario == "candidate":
        record["database_rollback_candidate"] = {key: retired[key] for key in
                                                ("id", "source_sha", "backend_sha256", "schema")}
    elif scenario == "pending":
        (paths.state_dir / "pending.json").write_text("{}")
    elif scenario == "policy":
        monkeypatch.setattr(deploy, "_read_acceptance_policy",
                            lambda _paths: {"recovery": {"backup_path": str(retired_path)}})
    elif scenario == "wrong_replacement":
        record["database_rollback"]["source_sha"] = "9" * 40
    elif scenario == "missing_replacement":
        current_path.unlink()
    result = {}
    deploy._cleanup_retired_backup(paths, lifecycle, result)
    if scenario in {"active_dev", "candidate", "pending", "policy", "wrong_replacement", "missing_replacement"}:
        assert retired_path.exists()
        assert record["dev_baseline_backup"] == alias
        assert record["database_rollback_retired"] == retired
        assert not writes
        return
    if scenario in {"interrupted_alias_write", "interrupted_final_write"}:
        assert record["database_rollback_retired"] == retired
        assert result["storage"]["cleanup_failures"]
        if scenario == "interrupted_alias_write":
            assert retired_path.exists()
            assert record["dev_baseline_backup"] == alias
        else:
            assert not retired_path.exists()
            assert "dev_baseline_backup" not in record
        result = {}
        deploy._cleanup_retired_backup(paths, lifecycle, result)
    assert not retired_path.exists()
    assert "dev_baseline_backup" not in record
    assert "database_rollback_retired" not in record
    assert record["database_rollback"] == current

    before = json.loads(json.dumps(record))
    deploy._cleanup_retired_backup(paths, lifecycle, {})
    assert record == before


def test_rollback_source_without_cleanup_helper_preserves_pinned_ui_releases(deployment_fixture) -> None:
    deploy, paths, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True)
    record = deploy._identity_record_base(paths)
    record["retired_ui_releases"] = {"a" * 64: [1, 2]}
    deploy._write_identity(paths, record)
    result = {}
    deploy._cleanup_retired_ui(paths, SimpleNamespace(), result)
    assert "predates the UI cleanup owner" in result["storage"]["retained"][0]["reason"]
    assert deploy._read_identity(paths)["retired_ui_releases"] == {"a" * 64: [1, 2]}


def test_stable_acceptance_pin_requires_independent_verified_proof(deployment_fixture) -> None:
    deploy, *_ = deployment_fixture
    sha = "a" * 40
    content = {"backend_sha256": "b" * 64, "ui_sha256": "c" * 64,
               "host_pair_sha256": {row[0]: "d" * 64 for row in deploy.HOST_ROWS}}
    last = {"mode": "STABLE", "git_sha": sha,
            "qualification": {"source_sha": sha, "run_id": 1, "run_attempt": 1,
                "artifact_id": 2, "artifact_digest": "sha256:" + "e" * 64},
            "acceptance": {"status": "VERIFIED", "verified_at": "2026-11-19T00:00:00Z"},
            "native_proof": {"status": "PASS", "evidence_refs": ["f" * 64]},
            "source_content": content, "installed_content": content}
    assert deploy._accepted_stable_pin(last)["source_sha"] == sha
    identity = {"last_verified_install": last, "stable_current": deploy._accepted_stable_pin(last)}
    assert deploy._installed_stable_accepted(identity)
    identity["stable_current"]["lifecycle_owner_sha"] = "9" * 40
    assert deploy._installed_stable_accepted(identity)
    identity["stable_current"]["accepted_at"] = "2026-11-18T00:00:00Z"
    assert not deploy._installed_stable_accepted(identity)
    assert not deploy._installed_stable_accepted({})
    last["native_proof"] = {"status": "NOT_VERIFIED", "evidence_refs": []}
    assert deploy._accepted_stable_pin(last) is None


def test_storage_preflight_rejects_insufficient_install_space_before_state_write(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    identity_path = paths.state_dir / "deployment-identity.json"
    before = identity_path.read_bytes() if identity_path.exists() else None
    original_usage = deploy.shutil.disk_usage
    def usage(path):
        return (original_usage(path) if str(path) == "/tmp"
                else deploy.shutil._ntuple_diskusage(1 << 30, (1 << 30) - 1024, 1024))
    monkeypatch.setattr(deploy.shutil, "disk_usage", usage)
    with pytest.raises(deploy.DeploymentIncomplete, match="only 1024 are available"):
        deploy._storage_preflight(paths, source, ["Backend"], {})
    assert (identity_path.read_bytes() if identity_path.exists() else None) == before


def test_rollback_without_previous_pin_fails_without_remote_resolution(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, *_ = deployment_fixture
    monkeypatch.setattr(deploy, "_current_main", lambda: pytest.fail("rollback must use its accepted pin"))
    identity_path = paths.state_dir / "deployment-identity.json"
    before = identity_path.read_bytes() if identity_path.exists() else None
    assert deploy.main(["--rollback", "--json"], paths_override=paths) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["result"] == "INCOMPLETE"
    assert not result.get("source_commit")
    assert (identity_path.read_bytes() if identity_path.exists() else None) == before


@pytest.mark.parametrize(
    ("mode", "expected_source"),
    [
        ("--stable", "Resolving qualified Stable source"),
        ("--dev", "Capturing immutable DEV source snapshot"),
    ],
)
def test_human_progress_is_flushed_to_stdout_before_deployment_finishes(
        tmp_path, mode: str, expected_source: str) -> None:
    (tmp_path / "opt").mkdir()
    driver = r"""
import importlib.util
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("progress_fixture", Path(sys.argv[1]))
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)
root = Path(sys.argv[2])
mode = sys.argv[3]
paths = deploy.Paths(target_root=root, config=root / "config", state_dir=root / "state",
                     owner_uid=os.geteuid(), test_driver=True)

def wait_after_progress(report, progress, source):
    progress(source)
    if mode == "--dev":
        progress("Source /srv/fwrouter @ abcdef0 (dirty)")
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("fixture did not receive continuation")
    deploy._stage(report, "Source", "PASS", "fixture source verified")
    report["result"] = "NOOP"

def stable_fixture(_paths, report, *, progress, **_kwargs):
    wait_after_progress(report, progress, "Resolving qualified Stable source")

def development_fixture(_paths, report, *, progress, **_kwargs):
    wait_after_progress(report, progress, "Capturing immutable DEV source snapshot")

deploy._stable_deploy = stable_fixture
deploy._development_deploy = development_fixture
raise SystemExit(deploy.main([mode], paths_override=paths))
"""
    env = os.environ.copy()
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", driver, str(MODULE), str(tmp_path), mode],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    output = bytearray()
    try:
        deadline = time.monotonic() + 8
        expected = expected_source.encode()
        milestones = [expected]
        if mode == "--dev":
            milestones.append(b"Source /srv/fwrouter @ abcdef0 (dirty)")
        while not all(milestone in output for milestone in milestones) and time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            output.extend(chunk)
        assert all(milestone in output for milestone in milestones)
        assert b"Result:" not in output
        assert proc.poll() is None
        with (tmp_path / "opt/.fwrouter-deploy-command.lock").open("rb") as transaction:
            with pytest.raises(BlockingIOError):
                fcntl.flock(transaction, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remaining, diagnostics = proc.communicate(input=b"continue\n", timeout=8)
        output.extend(remaining)
        text = output.decode()
        assert proc.returncode == 0, diagnostics.decode()
        assert text.count("FWRouter Deployment") == 1
        assert text.index(expected_source) < text.index("Result: NOOP")
        assert not diagnostics
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


def test_deployment_json_excludes_progress_and_failure_is_diagnostic_on_stderr(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, *_ = deployment_fixture

    def fail_fixture(_paths, _report, *, progress, **_kwargs):
        progress("Checking storage preflight")
        raise deploy.DeploymentError("fixture storage unavailable")

    monkeypatch.setattr(deploy, "_stable_deploy", fail_fixture)
    assert deploy.main(["--stable", "--json"], paths_override=paths) == 1
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["result"] == "FAILED"
    assert "fixture storage unavailable" in output.err
    assert "Checking storage preflight" not in output.out
    assert "Next:" not in output.out + output.err
    deploy._emit_result(report, as_json=False)
    assert capsys.readouterr().out.splitlines()[1] == (
        "First reported issue: Preflight. Next: review this check in the report below."
    )


def test_dev_cli_defaults_to_srv_and_passes_explicit_acknowledgement(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, *_ = deployment_fixture
    resolved = []

    def development_fixture(_paths, report, *, source_path, acknowledge_stable_replacement, **_kwargs):
        resolved.append((source_path, acknowledge_stable_replacement))
        report["result"] = "NOOP"

    monkeypatch.setattr(deploy, "_development_deploy", development_fixture, raising=False)
    assert deploy.main(["--dev", "--acknowledge-stable-replacement", "--json"], paths_override=paths) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "DEV"
    assert resolved == [(Path("/srv/fwrouter"), True)]


def _shared_runtime_sources(deployment_fixture, monkeypatch, capsys):
    deploy, paths, _, old_source, *_, owner_driver, system_driver = deployment_fixture
    real_report = deploy._report_lifecycle

    def report_fixture(target, target_paths, lifecycle):
        real_report(target, target_paths, lifecycle)
        if not target.get("pending_units"):
            deploy._stage(target, "Timers", "PASS", "disposable timer readback")

    monkeypatch.setattr(deploy, "_report_lifecycle", report_fixture)
    run = deploy._run

    def guard_runtime_commands(argv, **kwargs):
        assert Path(argv[0]).name not in {"docker", "systemctl"}, argv
        return run(argv, **kwargs)

    monkeypatch.setattr(deploy, "_run", guard_runtime_commands)
    origin = pristine_checkout(old_source.parent / "shared-runtime-origin")
    developer = pristine_checkout(old_source.parent / "shared-runtime-dev")
    legacy_sha = command(["/usr/bin/git", "-C", str(developer), "rev-parse", "HEAD"]).stdout.strip()
    with (origin / "backend/fwrouter_api/__init__.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# accepted Stable source absent from the developer Git history\n")
    command(["/usr/bin/git", "-C", str(origin), "add", "backend/fwrouter_api/__init__.py"])
    command(["/usr/bin/git", "-C", str(origin), "-c", "user.name=FWRouter Test",
             "-c", "user.email=fwrouter-test@example.invalid", "commit", "--quiet", "-m", "fixture next Stable"])
    sha = command(["/usr/bin/git", "-C", str(origin), "rev-parse", "HEAD"]).stdout.strip()
    command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", sha])
    monkeypatch.setattr(deploy, "MAIN_ORIGIN", str(origin))
    qualification_calls = []
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    def qualify(_source, source_sha, *_args):
        qualification_calls.append(source_sha)
        return _qualification(source_sha)
    monkeypatch.setattr(deploy, "_stable_qualification", qualify)
    monkeypatch.setattr(deploy, "_gh_api", lambda *_args: pytest.fail("fixture unexpectedly tried GitHub"))
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64})
    deploy._write_config(paths.config, old_source, legacy_sha, paths.owner_uid)

    def invoke(*argv):
        code = deploy.main([*argv, "--json"], paths_override=paths, owner_driver=owner_driver,
                           system_driver=system_driver)
        return code, json.loads(capsys.readouterr().out)

    return origin, developer, sha, qualification_calls, invoke


def test_shared_runtime_switches_stable_dirty_dev_and_back_without_requalifying_dev(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, _, database_marker, env, active, calls, *_ = deployment_fixture
    origin, developer, sha, qualification_calls, invoke = _shared_runtime_sources(deployment_fixture, monkeypatch, capsys)
    code, stable = invoke("--stable")
    assert code == 0, stable["stages"]
    baseline = deploy._read_identity(paths)
    accepted = baseline["stable_current"]
    stable_ui = paths.target("opt/fwrouter-ui").resolve()
    previous = baseline.get("stable_previous")
    identity_file = paths.state_dir / "deployment-identity.json"
    database_bytes = database_marker.read_bytes()
    env_bytes = env.read_bytes()
    index_bytes = (developer / ".git/index").read_bytes()
    tracked = developer / "ui/index.html"
    extra = developer / "backend/dirty-dev-only.py"
    tracked.write_text("dirty DEV one\n")
    extra.write_text("FIXTURE = 1\n")
    args = ("--dev", "--source", str(developer))
    existing = identity_file.read_bytes()
    before = dict(calls)
    code, denied = invoke(*args)
    assert code != 0
    assert denied["result"] in {"INCOMPLETE", "FAILED"}
    assert identity_file.read_bytes() == existing and calls == before

    code, first = invoke(*args, "--acknowledge-stable-replacement")
    assert code == 0, first["stages"]
    assert first["stages"]["CI"]["status"] == "SKIP"
    assert len(qualification_calls) == 1
    assert (paths.target("opt/fwrouter-api/dirty-dev-only.py")).read_text() == "FIXTURE = 1\n"
    assert (paths.target("opt/fwrouter-ui/index.html")).read_text() == "dirty DEV one\n"
    identity = deploy._read_identity(paths)
    assert identity["last_verified_install"]["mode"] == "DEV"
    assert identity["last_verified_install"]["dirty"] is True
    assert identity["stable_current"] == accepted and identity.get("stable_previous") == previous
    first_ui = paths.target("opt/fwrouter-ui").resolve()
    assert first_ui != stable_ui
    first_capsule = Path(identity["dev_current"]["snapshot_path"])
    assert first_capsule.is_file()
    unrelated_capsule = first_capsule.with_name("f" * 64 + ".tar")
    unrelated_capsule.write_bytes(b"independently managed data")
    unrelated_capsule.chmod(0o600)

    tracked.write_text("dirty DEV two\n")
    extra.unlink()
    code, second = invoke(*args)
    assert code == 0, second["stages"]
    assert not paths.target("opt/fwrouter-api/dirty-dev-only.py").exists()
    assert (paths.target("opt/fwrouter-ui/index.html")).read_text() == "dirty DEV two\n"
    assert not first_capsule.exists()
    assert not first_ui.exists() and stable_ui.is_dir()
    second_ui = paths.target("opt/fwrouter-ui").resolve()
    assert second["storage"]["cleanup_reclaimed_bytes"] > 0
    second_capsule = Path(deploy._read_identity(paths)["dev_current"]["snapshot_path"])
    assert second_capsule.is_file()
    assert unrelated_capsule.read_bytes() == b"independently managed data"
    assert len(qualification_calls) == 1
    before = dict(calls)
    existing = identity_file.read_bytes()
    code, noop = invoke(*args)
    assert code == 0 and noop["result"] == "NOOP"
    assert identity_file.read_bytes() == existing and calls == before
    code, checked = invoke("--dev", "--check")
    assert code == 3 and checked["result"] == "INCOMPLETE"
    assert checked["rollback_database_backup"] == "INCOMPLETE"
    assert checked["stages"]["Rollback database"] == {
        "status": "INCOMPLETE", "detail": "required return backup is missing or invalid"}
    assert checked["native_proof"]["status"] == "PASS"
    assert checked["storage"]["dev_current"]
    assert checked["storage"]["stable_rollback"] == sha
    assert checked["deployment_identity"] == json.loads(existing)
    assert identity_file.read_bytes() == existing

    component_installs = []
    run_installer = deploy._run_installer
    with monkeypatch.context() as ui_only:
        def record_components(source, target, components, **kwargs):
            component_installs.append(components)
            return run_installer(source, target, components, **kwargs)

        ui_only.setattr(deploy, "_run_installer", record_components)
        ui_only.setattr(deploy, "_ensure_dev_baseline_backup",
                        lambda *_args, **_kwargs: pytest.fail("UI-only deploy tried to prepare a SQLite backup"))
        tracked.write_text("dirty DEV UI only\n")
        code, ui = invoke(*args)
        assert code == 0, ui["stages"]
        assert ui["components"]["updated"] == ["UI"]
        assert component_installs == [["ui"]]
    assert not second_capsule.exists()
    assert not second_ui.exists() and stable_ui.is_dir()
    active_ui = paths.target("opt/fwrouter-ui").resolve()
    active_capsule = Path(deploy._read_identity(paths)["dev_current"]["snapshot_path"])
    assert active_capsule.is_file()

    code, restored = invoke("--stable")
    assert code == 0, restored["stages"]
    assert deploy._read_identity(paths)["stable_current"]["source_sha"] == sha
    assert deploy._read_identity(paths)["last_verified_install"]["mode"] == "STABLE"
    assert not active_capsule.exists()
    assert not active_ui.exists() and stable_ui.is_dir()
    assert unrelated_capsule.read_bytes() == b"independently managed data"
    assert (paths.target("opt/fwrouter-ui/index.html")).read_bytes() == (origin / "ui/index.html").read_bytes()
    assert len(qualification_calls) == 2
    assert (developer / ".git/index").read_bytes() == index_bytes
    assert tracked.read_text() == "dirty DEV UI only\n"
    assert database_marker.read_bytes() == database_bytes and env.read_bytes() == env_bytes
    assert active["fwrouter-xray.service"] and active["fwrouter-mihomo.service"]


def test_dirty_dev_promotes_new_stable_only_after_proof_and_retains_previous_pin(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, _, marker, env, _, calls, *_ = deployment_fixture
    origin, developer, b, qualifications, invoke = _shared_runtime_sources(deployment_fixture, monkeypatch, capsys)
    protected = {p: p.read_bytes() for p in (marker, env, developer / ".git/index")}
    code, stable = invoke("--stable")
    assert code == 0 and stable["installed_version"] == b, stable["stages"]
    baseline = deploy._read_identity(paths)
    accepted = baseline["stable_current"]
    assert accepted["source_sha"] == b and stable["acceptance"]["status"] == "VERIFIED"

    backend = "backend/fwrouter_api/__init__.py"
    index = "ui/index.html"
    for generation in ("X", "Y"):
        with (developer / backend).open("a", encoding="utf-8") as stream:
            stream.write(f"\n# dirty DEV {generation}\n")
        (developer / index).write_text(f"dirty DEV {generation}\n")
        protected.update({p: p.read_bytes() for p in (developer / backend, developer / index)})
        ack = ["--acknowledge-stable-replacement"] if generation == "X" else []
        code, dev = invoke("--dev", "--source", str(developer), *ack)
        assert code == 0 and dev["result"] == "SUCCESS", dev["stages"]
        assert dev["storage"]["stable_rollback"] == b and dev["stages"]["CI"]["status"] == "SKIP"
        assert paths.target("opt/fwrouter-ui/index.html").read_bytes() == protected[developer / index]
        assert paths.target("opt/fwrouter-api/fwrouter_api/__init__.py").read_bytes() == protected[developer / backend]
    active = deploy._read_identity(paths)
    assert active["last_verified_install"]["mode"] == "DEV" and active["dev_current"]["dirty"]
    assert active["stable_current"] == accepted and qualifications == [b]
    assert dev["storage"]["dev_current"] == active["dev_current"]
    dev_label = active["dev_current"]["base_git_sha"][:12] + " (dirty)"
    deploy._emit_result(dev, as_json=False)
    output = capsys.readouterr().out
    assert f"Active DEV: {dev_label}" in output and "Retained DEV:" not in output
    capsule = Path(active["dev_current"]["snapshot_path"])
    assert capsule.is_file()

    # Advance the private Main, not the developer checkout. C differs from both Y and B.
    with (origin / backend).open("a", encoding="utf-8") as stream:
        stream.write("\n# new Stable C\n")
    (origin / index).write_text("new Stable C\n")
    git = ["/usr/bin/git", "-C", str(origin)]
    command([*git, "-c", "user.name=FWRouter Test", "-c", "user.email=fwrouter-test@example.invalid",
             "commit", "--quiet", "-m", "stable-c", "--", backend, index])
    c = deploy._source_commit(origin, paths.owner_uid)
    assert c != b
    command([*git, "update-ref", "refs/heads/main", c])
    monkeypatch.setattr(deploy, "_current_main", lambda: c)
    lifecycle, _, ui = deploy._source_modules(origin, paths)
    expected = deploy._source_content_identity(origin, lifecycle, ui, paths)
    proof = {"status": "NOT_VERIFIED", "reason": "awaiting C proof"}

    def read_proof(_paths, _lifecycle, manifest, _policy):
        assert manifest == expected["backend_sha256"]
        return dict(proof)

    monkeypatch.setattr(deploy, "_native_acceptance", read_proof)
    code, partial = invoke("--stable")
    assert code == 3 and partial["status"] == partial["result"] == "INCOMPLETE", partial["stages"]
    assert partial["source_commit"] == partial["installed_version"] == c and not partial["content_noop"]
    assert partial["installed_content"] == "VERIFIED" and partial["acceptance"]["status"] == "NOT_VERIFIED"
    assert partial["storage"]["stable_current"] == partial["storage"]["stable_rollback"] == b
    assert partial["backup"]["status"] == "SKIP" and partial["rollback_database_backup"] == "INCOMPLETE"
    pending = deploy._read_identity(paths)
    assert partial["deployment_identity"] == pending and "stable_admission" not in pending
    assert pending["stable_current"] == accepted and pending.get("stable_previous") == baseline.get("stable_previous")
    assert pending["dev_current"] == active["dev_current"] and capsule.is_file()
    assert pending["operation"]["status"] == "VERIFIED_CONTENT" and pending["operation"]["lifecycle_status"] == "complete"
    operation_id = pending["operation"]["operation_id"]
    installed = pending["last_verified_install"]
    assert installed["operation_id"] == operation_id and installed["git_sha"] == c
    assert installed["acceptance"]["status"] == "NOT_VERIFIED"
    assert installed["source_content"] == installed["installed_content"] == expected
    assert deploy._installed_content_identity(origin, paths, lifecycle, ui) == expected
    assert partial["storage"]["dev_current"] == active["dev_current"]
    deploy._emit_result(partial, as_json=False)
    output = capsys.readouterr().out
    assert f"Installed STABLE: {c[:12]}" in output and f"Last accepted Stable: {b[:12]}" in output
    assert f"Stable rollback: {b[:12]}" in output
    assert f"Retained DEV: {dev_label}" in output and "Active DEV:" not in output
    assert "Installed Stable acceptance: NOT_VERIFIED" in output

    # The first content NOOP accepts C; only the second must preserve the identity bytes.
    identity = deploy._identity_path(paths)
    unaccepted = identity.read_bytes()
    before = calls.copy()
    proof.update(status="PASS", reason=None, scope="ui", proof_sha256="d" * 64)
    code, promoted = invoke("--stable")
    assert code == 0 and promoted["status"] == promoted["result"] == "NOOP", promoted["stages"]
    assert promoted["content_noop"] and not promoted["components"]["updated"] and calls == before
    assert promoted["source_commit"] == promoted["installed_version"] == c
    assert promoted["acceptance"]["status"] == "VERIFIED" and promoted["storage"]["stable_rollback"] == b
    final = deploy._read_identity(paths)
    assert final == promoted["deployment_identity"] and final["stable_previous"] == accepted
    assert not any(key in final for key in ("stable_admission", "rollback_admission", "dev_admission",
                                             "dev_current", "dev_retired"))
    assert not capsule.exists()
    deploy._emit_result(promoted, as_json=False)
    output = capsys.readouterr().out
    assert f"Active Stable: {c[:12]}" in output
    assert "Active DEV: None" in output and "Retained DEV:" not in output
    current, last = final["stable_current"], final["last_verified_install"]
    assert current["source_sha"] == last["git_sha"] == c and current["qualification"] == _qualification(c)
    assert final["operation"]["operation_id"] == last["operation_id"] == operation_id
    assert last["acceptance"]["status"] == "VERIFIED"
    assert current["proof_sha256"] == proof["proof_sha256"] != accepted["proof_sha256"]
    assert last["native_proof"]["evidence_refs"] == [proof["proof_sha256"]]
    assert current["installed_content"] == last["installed_content"] == last["source_content"] == expected
    accepted_bytes = identity.read_bytes()
    assert accepted_bytes != unaccepted

    code, noop = invoke("--stable")
    assert code == 0 and noop["status"] == noop["result"] == "NOOP", noop["stages"]
    assert noop["content_noop"] and not noop["components"]["updated"] and calls == before
    assert noop["source_commit"] == noop["installed_version"] == noop["storage"]["stable_current"] == c
    assert noop["acceptance"]["status"] == "VERIFIED" and noop["installed_content"] == "VERIFIED"
    assert noop["storage"]["stable_previous"] == noop["storage"]["stable_rollback"] == b
    assert noop["rollback_database_backup"] == "INCOMPLETE"  # No real DB backup on this disposable target.
    assert noop["deployment_identity"] == final and identity.read_bytes() == accepted_bytes
    assert deploy._installed_content_identity(origin, paths, lifecycle, ui) == expected
    assert qualifications == [b, c, c, c]
    assert all(p.read_bytes() == content for p, content in protected.items())


@pytest.mark.parametrize("accept_dev_before_rollback", [False, True])
@pytest.mark.parametrize("retained_updater", [False, True])
def test_interrupted_dev_resumes_and_rolls_back_after_original_source_is_deleted(
        deployment_fixture, monkeypatch, capsys, accept_dev_before_rollback, retained_updater) -> None:
    deploy, paths, _, old_source, _db, _env, _active, calls, owner_driver, system_driver = deployment_fixture
    real_report = deploy._report_lifecycle

    def report_fixture(target, target_paths, lifecycle):
        real_report(target, target_paths, lifecycle)
        if not target.get("pending_units"):
            deploy._stage(target, "Timers", "PASS", "disposable timer readback")

    monkeypatch.setattr(deploy, "_report_lifecycle", report_fixture)
    origin = pristine_checkout(old_source.parent / "dev-resume-origin")
    developer = pristine_checkout(old_source.parent / "dev-resume-source")
    sha = command(["/usr/bin/git", "-C", str(origin), "rev-parse", "HEAD"]).stdout.strip()
    command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", sha])
    monkeypatch.setattr(deploy, "MAIN_ORIGIN", str(origin))
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    monkeypatch.setattr(deploy, "_stable_qualification", lambda _source, source_sha, *_: _qualification(source_sha))
    monkeypatch.setattr(deploy, "_gh_api", lambda *_: pytest.fail("fixture unexpectedly tried GitHub"))
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64})
    deploy._write_config(paths.config, old_source, sha, paths.owner_uid)

    def invoke(*argv, driver=owner_driver):
        code = deploy.main([*argv, "--json"], paths_override=paths, owner_driver=driver,
                           system_driver=system_driver)
        return code, json.loads(capsys.readouterr().out)

    code, stable = invoke("--stable")
    assert code == 0, stable["stages"]
    if retained_updater:
        monkeypatch.setattr(deploy, "_verified_main_updater", lambda *_: "f" * 64)
        retained = deploy._install_dev_updater(paths, origin)
        monkeypatch.setattr(deploy, "__file__", retained["path"])
    (developer / "backend/dev-resume-local.py").write_text("SENTINEL = True\n")
    (developer / "ui/index.html").write_text("captured before interruption\n")

    def interrupted(lifecycle, action, *args):
        if action == "resume":
            raise KeyboardInterrupt
        return owner_driver(lifecycle, action, *args)

    args = ("--dev", "--source", str(developer))
    code, partial = invoke(*args, "--acknowledge-stable-replacement", driver=interrupted)
    assert code == 130, partial["stages"]
    assert partial["result"] == "INCOMPLETE"
    assert (paths.target("opt/fwrouter-api/dev-resume-local.py")).exists()
    before = dict(calls)
    shutil.rmtree(developer)

    proof = deploy._native_acceptance
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "NOT_VERIFIED", "reason": "fixture native proof unavailable"})
    code, incomplete = invoke(*args)
    assert code == 3 and incomplete["result"] == "INCOMPLETE", incomplete["stages"]
    assert incomplete["native_proof"]["status"] == "NOT_VERIFIED"
    assert deploy._read_identity(paths)["dev_admission"]["mode"] == "DEV"
    assert calls == before
    assert incomplete["stages"]["CI"]["status"] == "SKIP"
    assert (paths.target("opt/fwrouter-ui/index.html")).read_text() == "captured before interruption\n"
    monkeypatch.setattr(deploy, "_native_acceptance", proof)

    if accept_dev_before_rollback:
        code, recovered = invoke(*args)
        if code != 0:
            pytest.fail(f"Captured DEV retry: {recovered['stages']} / {recovered.get('health')}", pytrace=False)
        assert calls == before
        assert deploy._read_identity(paths).get("dev_admission") is None

    code, rolled_back = invoke("--rollback")
    assert code == 0, rolled_back["stages"]
    assert not paths.target("opt/fwrouter-api/dev-resume-local.py").exists()
    identity = deploy._read_identity(paths)
    original = stable["deployment_identity"]["stable_current"]
    current, last = identity["stable_current"], identity["last_verified_install"]
    assert last["mode"] == "STABLE" and rolled_back["deployment_identity"] == identity
    assert original["source_sha"] == current["source_sha"] == last["git_sha"] == sha
    assert rolled_back["source_commit"] == rolled_back["installed_version"] == sha
    assert original["qualification"] == current["qualification"] == last["qualification"]
    assert last["acceptance"]["status"] == rolled_back["acceptance"]["status"] == "VERIFIED"
    assert not {"dev_admission", "stable_admission", "rollback_admission"} & identity.keys()
    lifecycle, _, ui = deploy._source_modules(origin, paths)
    expected = deploy._source_content_identity(origin, lifecycle, ui, paths)
    assert original["installed_content"] == current["installed_content"] == expected
    assert last["source_content"] == last["installed_content"] == expected
    assert deploy._installed_content_identity(origin, paths, lifecycle, ui) == expected

    # Only the Stable entry point can repeat --stable. Exercise the return from an unaccepted DEV.
    if not retained_updater and not accept_dev_before_rollback:
        pinned = deploy._identity_path(paths).read_bytes()
        before = calls.copy()
        with monkeypatch.context() as repeat:
            for name in ("apply", "_run_installer", "_write_identity"):
                repeat.setattr(deploy, name, lambda *_a, **_kw: pytest.fail("unexpected publication on NOOP"))
            code, noop = invoke("--stable")
        assert code == 0 and noop["status"] == noop["result"] == "NOOP", noop["stages"]
        assert noop["content_noop"] and noop["stages"]["Install"]["status"] == "SKIP"
        assert not noop["components"]["updated"] and calls == before
        assert noop["source_commit"] == noop["installed_version"] == noop["storage"]["stable_current"] == sha
        assert noop["acceptance"]["status"] == noop["installed_content"] == "VERIFIED"
        assert noop["deployment_identity"] == identity and deploy._identity_path(paths).read_bytes() == pinned
        assert deploy._installed_content_identity(origin, paths, lifecycle, ui) == expected


def test_dev_baseline_recovery_creates_a_separate_verified_pin_and_reuses_it(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    stable_sha, manifest = "a" * 40, "b" * 64
    previous = {"id": "d" * 32, "source_sha": "c" * 40, "backend_sha256": "f" * 64, "schema": 27,
                "filename": "rollback-" + "d" * 32 + ".bak", "sha256": "8" * 64, "snapshot_sha256": "9" * 64}
    identity = {"stable_current": {"source_sha": stable_sha, "installed_content": {"backend_sha256": manifest}},
                "database_rollback": previous.copy(), "dev_admission": {"test": True}}
    current_manifest = [manifest]
    lifecycle = SimpleNamespace(_manifest_digest=lambda _items: current_manifest[0],
                                _backend_manifest=lambda _path: [])
    writes = []
    verified = []
    created = []

    @contextmanager
    def lock(_paths):
        yield

    def prepare(_paths, _lifecycle, reservation):
        assert identity["dev_baseline_backup"] == reservation
        created.append(reservation)
        return {**reservation, "filename": "rollback-" + "d" * 32 + ".bak",
                "sha256": "1" * 64, "snapshot_sha256": "2" * 64}, "CREATED"

    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, record: writes.append(dict(record)))
    monkeypatch.setattr(deploy, "_prepare_managed_backup", prepare)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda _paths, _lifecycle, pin: verified.append(pin))

    result = {}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    assert result["backup"]["status"] == "CREATED"
    assert len(created) == 1 and len(writes) == 2
    assert identity["database_rollback"] == previous
    pin = identity["dev_baseline_backup"]
    assert pin["source_sha"] == stable_sha and pin["backend_sha256"] == manifest
    assert verified == [pin]

    current_manifest[0] = "0" * 64
    identity["stable_admission"] = {"test": True}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result, returning=True)
    assert result["backup"]["status"] == "REUSED"
    assert len(created) == 1 and len(writes) == 2 and verified == [pin, pin]
    assert identity["database_rollback"] == previous

    identity.pop("dev_baseline_backup")
    with pytest.raises(deploy.DeploymentIncomplete, match="no verified SQLite recovery backup"):
        deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result, returning=True)
    assert len(created) == 1 and len(writes) == 2

    # The owner published the backup before the complete baseline pin was recorded.
    current_manifest[0] = manifest
    identity = writes[0].copy()
    monkeypatch.setattr(deploy, "_prepare_managed_backup", lambda *_: (pin, "REUSED"))
    recovered = {}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, recovered)
    assert recovered["backup"]["status"] == "REUSED" and verified == [pin, pin, pin]
    assert len(writes) == 3 and writes[-1]["dev_baseline_backup"] == pin
    assert identity["database_rollback"] == previous


def test_managed_rollback_backup_reports_creation_and_verified_reuse(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    admission = _qualification("d" * 40)
    backend = "b" * 64
    reservation = {"id": "1" * 32, "source_sha": "c" * 40, "backend_sha256": backend, "schema": 27}
    pin = {**reservation, "filename": "rollback-" + "2" * 32 + ".bak",
           "sha256": "3" * 64, "snapshot_sha256": "4" * 64}
    previous = {**pin, "id": "5" * 32, "source_sha": "a" * 40}
    current = {"source_sha": reservation["source_sha"], "installed_content": {"backend_sha256": backend}}
    initial = {"stable_admission": admission, "database_rollback": previous, "stable_current": current,
               "database_rollback_candidate": reservation}
    complete = {**initial, "database_rollback_candidate": pin}
    events = []

    def prepare(_paths, _lifecycle, reserved):
        assert reserved == reservation
        events.append("prepare")
        return pin, action

    monkeypatch.setattr(deploy, "_read_identity", lambda _: initial.copy())
    monkeypatch.setattr(deploy, "_prepare_managed_backup", prepare)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda _p, _l, item: events.append(("verify", item)))
    monkeypatch.setattr(deploy, "_write_identity", lambda _p, record: events.append(("write", record)))
    for action in ("CREATED", "REUSED"):
        events.clear()
        result = {}
        assert deploy._managed_rollback_backup(paths, None, backend, admission, result) == pin
        assert events == ["prepare", ("verify", pin), ("write", complete)]
        assert result["backup"]["status"] == action

    def forbidden(*_args, **_kwargs):
        pytest.fail("A complete candidate must not be prepared or written again")

    monkeypatch.setattr(deploy, "_read_identity", lambda _: complete.copy())
    monkeypatch.setattr(deploy, "_prepare_managed_backup", forbidden)
    monkeypatch.setattr(deploy, "_write_identity", forbidden)
    events.clear()
    retry = {}
    assert deploy._managed_rollback_backup(paths, None, backend, admission, retry) == pin
    assert events == [("verify", pin)]
    deploy._emit_result(retry, as_json=True)
    assert json.loads(capsys.readouterr().out)["backup"]["status"] == "REUSED"
    deploy._emit_result(retry, as_json=False)
    assert "Deployment backup: REUSED" in capsys.readouterr().out

    def reject(_paths, _lifecycle, candidate):
        assert candidate == pin
        raise deploy.DeploymentError("candidate integrity failed")

    monkeypatch.setattr(deploy, "_validate_managed_backup", reject)
    failed = {}
    with pytest.raises(deploy.DeploymentError, match="candidate integrity failed"):
        deploy._managed_rollback_backup(paths, None, backend, admission, failed)
    assert failed == {}


def test_managed_storage_distinguishes_zero_from_missing_or_partial_totals(deployment_fixture, capsys) -> None:
    deploy, paths, *_ = deployment_fixture

    def show(storage):
        deploy._emit_result({"storage": storage}, as_json=False)
        return capsys.readouterr().out

    assert "Managed storage: NOT_VERIFIED. Reclaimed: 0 bytes" in show({"managed_release_bytes": 64})
    assert "Managed storage: 0 bytes. Reclaimed: 0 bytes" in show({"managed_bytes": 0})
    missing = {"id": "c" * 32, "source_sha": "a" * 40, "backend_sha256": "b" * 64, "schema": 27,
               "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    for key in ("database_rollback", "database_rollback_retired"):
        result = {}
        deploy._refresh_storage_summary(paths, result, identity={key: missing})
        assert result["storage"]["managed_bytes"] > 0
        assert "Managed storage: NOT_VERIFIED." in show(result["storage"])


def test_managed_storage_distinguishes_zero_from_missing_or_partial_totals(deployment_fixture, capsys) -> None:
    deploy, paths, *_ = deployment_fixture

    def show(storage):
        deploy._emit_result({"storage": storage}, as_json=False)
        return capsys.readouterr().out

    assert "Managed storage: NOT_VERIFIED. Reclaimed: 0 bytes" in show({"managed_release_bytes": 64})
    assert "Managed storage: 0 bytes. Reclaimed: 0 bytes" in show({"managed_bytes": 0})
    missing = {"id": "c" * 32, "source_sha": "a" * 40, "backend_sha256": "b" * 64, "schema": 27,
               "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    for key in ("database_rollback", "database_rollback_retired"):
        result = {}
        deploy._refresh_storage_summary(paths, result, identity={key: missing})
        assert result["storage"]["managed_bytes"] > 0
        assert "Managed storage: NOT_VERIFIED." in show(result["storage"])


def test_rollback_report_follows_selected_generation_and_checks_only_its_pin(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": "b" * 64},
              "qualification": _qualification("a" * 40)}
    reservation = {"id": "c" * 32, "source_sha": target["source_sha"], "schema": 27,
                   "backend_sha256": target["installed_content"]["backend_sha256"]}
    candidate = {**reservation, "filename": "rollback-" + "c" * 32 + ".bak",
                 "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    old = {**candidate, "source_sha": "f" * 40, "id": "1" * 32}
    last = {"mode": "STABLE", "installed_content": {"backend_sha256": "9" * 64},
            "acceptance": {"status": "NOT_VERIFIED"}}
    record = {"stable_current": target, "last_verified_install": last, "database_rollback": old}
    verified = []

    def validate(_paths, _lifecycle, pin):
        verified.append(pin)
        if pin["sha256"] == "0" * 64:
            raise deploy.DeploymentError("corrupt backup")

    monkeypatch.setattr(deploy, "_validate_managed_backup", validate)
    monkeypatch.setattr(deploy, "_read_identity", lambda *_: pytest.fail("report re-read the identity"))
    monkeypatch.setattr(deploy, "_write_identity", lambda *_: pytest.fail("report mutated the identity"))
    monkeypatch.setattr(deploy, "_verify_backend_recovery", lambda *_: pytest.fail("unexpected fallback"))

    def report(identity, *, lifecycle=object(), policy=None):
        before = json.loads(json.dumps(identity))
        verified.clear()
        result = {}
        deploy._refresh_storage_summary(deploy.replace(paths, test_driver=False), result, lifecycle,
                                        identity=identity, policy=policy)
        assert identity == before
        assert result["storage"]["stable_rollback"] == target["source_sha"]
        return result["rollback_database_backup"]

    assert report(record) == "INCOMPLETE" and not verified
    for bad in (reservation, old, {**candidate, "backend_sha256": "9" * 64}, {**candidate, "schema": 26}):
        assert report({**record, "database_rollback_candidate": bad}) == "INCOMPLETE" and not verified
    selected = {**record, "database_rollback_candidate": candidate}
    assert report(selected, lifecycle=None) == "NOT_VERIFIED" and not verified
    assert report(selected) == "VERIFIED" and verified == [candidate]
    baseline = {**candidate, "id": "2" * 32}
    assert report({**selected, "dev_baseline_backup": baseline}) == "VERIFIED" and verified == [baseline]
    corrupt = {**candidate, "sha256": "0" * 64}
    policy = {"recovery": {"installed_backend_sha256": candidate["backend_sha256"]}}
    assert report({**selected, "database_rollback_candidate": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    assert report({**selected, "dev_baseline_backup": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    pending = {**record, "stable_admission": target["qualification"], "rollback_admission": target["qualification"],
               "last_verified_install": {**last, "installed_content": target["installed_content"]}}
    assert report(pending) == "INCOMPLETE" and not verified
    assert report({**pending, "database_rollback_candidate": candidate}) == "VERIFIED" and verified == [candidate]
    assert report({**record, "last_verified_install": {**last, "installed_content": {}}}) == "NOT_VERIFIED"
    # Even identical digests do not prove a UI-only switch if the installed owner is unknown.
    unknown = {**last, "mode": "UNKNOWN", "installed_content": target["installed_content"]}
    previous = {**record, "last_verified_install": unknown, "stable_previous": target}
    assert report(previous) == "NOT_VERIFIED" and not verified
    assert report({**selected, "database_rollback": baseline}) == "VERIFIED"
    assert verified == [baseline]


def test_external_return_backup_needs_owner_verification_for_target_backend(deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    backend = "b" * 64
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": backend}}
    identity = {"stable_current": target, "last_verified_install": {
        "mode": "DEV", "installed_content": {"backend_sha256": "c" * 64}}}
    policy = {"recovery": {"installed_backend_sha256": backend}}
    calls = []

    def verify(_paths, _lifecycle, supplied, digest):
        assert supplied == policy and digest == backend
        calls.append(digest)
        if len(calls) == 1:
            raise deploy.DeploymentError("unavailable")
        return {"status": "SKIP" if len(calls) == 2 else "REUSED"}

    monkeypatch.setattr(deploy, "_verify_backend_recovery", verify)
    disposable = deploy.replace(paths, test_driver=False)
    status = deploy._rollback_backup_status
    assert status(paths, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, None, identity, target, policy, {}) == "NOT_VERIFIED"
    wrong = {"recovery": {"installed_backend_sha256": "c" * 64}}
    assert status(disposable, object(), identity, target, wrong, {}) == "INCOMPLETE"
    assert not calls
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "VERIFIED"
    assert calls == [backend] * 3


def test_rollback_report_follows_selected_generation_and_checks_only_its_pin(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": "b" * 64},
              "qualification": _qualification("a" * 40)}
    reservation = {"id": "c" * 32, "source_sha": target["source_sha"], "schema": 27,
                   "backend_sha256": target["installed_content"]["backend_sha256"]}
    candidate = {**reservation, "filename": "rollback-" + "c" * 32 + ".bak",
                 "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    old = {**candidate, "source_sha": "f" * 40, "id": "1" * 32}
    last = {"mode": "STABLE", "installed_content": {"backend_sha256": "9" * 64},
            "acceptance": {"status": "NOT_VERIFIED"}}
    record = {"stable_current": target, "last_verified_install": last, "database_rollback": old}
    verified = []

    def validate(_paths, _lifecycle, pin):
        verified.append(pin)
        if pin["sha256"] == "0" * 64:
            raise deploy.DeploymentError("corrupt backup")

    monkeypatch.setattr(deploy, "_validate_managed_backup", validate)
    monkeypatch.setattr(deploy, "_read_identity", lambda *_: pytest.fail("report re-read the identity"))
    monkeypatch.setattr(deploy, "_write_identity", lambda *_: pytest.fail("report mutated the identity"))
    monkeypatch.setattr(deploy, "_verify_backend_recovery", lambda *_: pytest.fail("unexpected fallback"))

    def report(identity, *, lifecycle=object(), policy=None):
        before = json.loads(json.dumps(identity))
        verified.clear()
        result = {}
        deploy._refresh_storage_summary(deploy.replace(paths, test_driver=False), result, lifecycle,
                                        identity=identity, policy=policy)
        assert identity == before
        assert result["storage"]["stable_rollback"] == target["source_sha"]
        return result["rollback_database_backup"]

    assert report(record) == "INCOMPLETE" and not verified
    for bad in (reservation, old, {**candidate, "backend_sha256": "9" * 64}, {**candidate, "schema": 26}):
        assert report({**record, "database_rollback_candidate": bad}) == "INCOMPLETE" and not verified
    selected = {**record, "database_rollback_candidate": candidate}
    assert report(selected, lifecycle=None) == "NOT_VERIFIED" and not verified
    assert report(selected) == "VERIFIED" and verified == [candidate]
    baseline = {**candidate, "id": "2" * 32}
    assert report({**selected, "dev_baseline_backup": baseline}) == "VERIFIED" and verified == [baseline]
    corrupt = {**candidate, "sha256": "0" * 64}
    policy = {"recovery": {"installed_backend_sha256": candidate["backend_sha256"]}}
    assert report({**selected, "database_rollback_candidate": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    assert report({**selected, "dev_baseline_backup": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    pending = {**record, "stable_admission": target["qualification"], "rollback_admission": target["qualification"],
               "last_verified_install": {**last, "installed_content": target["installed_content"]}}
    assert report(pending) == "INCOMPLETE" and not verified
    assert report({**pending, "database_rollback_candidate": candidate}) == "VERIFIED" and verified == [candidate]
    assert report({**record, "last_verified_install": {**last, "installed_content": {}}}) == "NOT_VERIFIED"
    # Even identical digests do not prove a UI-only switch if the installed owner is unknown.
    unknown = {**last, "mode": "UNKNOWN", "installed_content": target["installed_content"]}
    previous = {**record, "last_verified_install": unknown, "stable_previous": target}
    assert report(previous) == "NOT_VERIFIED" and not verified
    assert report({**selected, "database_rollback": baseline}) == "VERIFIED"
    assert verified == [baseline]


def test_external_return_backup_needs_owner_verification_for_target_backend(deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    backend = "b" * 64
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": backend}}
    identity = {"stable_current": target, "last_verified_install": {
        "mode": "DEV", "installed_content": {"backend_sha256": "c" * 64}}}
    policy = {"recovery": {"installed_backend_sha256": backend}}
    calls = []

    def verify(_paths, _lifecycle, supplied, digest):
        assert supplied == policy and digest == backend
        calls.append(digest)
        if len(calls) == 1:
            raise deploy.DeploymentError("unavailable")
        return {"status": "SKIP" if len(calls) == 2 else "REUSED"}

    monkeypatch.setattr(deploy, "_verify_backend_recovery", verify)
    disposable = deploy.replace(paths, test_driver=False)
    status = deploy._rollback_backup_status
    assert status(paths, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, None, identity, target, policy, {}) == "NOT_VERIFIED"
    wrong = {"recovery": {"installed_backend_sha256": "c" * 64}}
    assert status(disposable, object(), identity, target, wrong, {}) == "INCOMPLETE"
    assert not calls
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "VERIFIED"
    assert calls == [backend] * 3


def test_managed_storage_distinguishes_zero_from_missing_or_partial_totals(deployment_fixture, capsys) -> None:
    deploy, paths, *_ = deployment_fixture

    def show(storage):
        deploy._emit_result({"storage": storage}, as_json=False)
        return capsys.readouterr().out

    assert "Managed storage: NOT_VERIFIED. Reclaimed: 0 bytes" in show({"managed_release_bytes": 64})
    assert "Managed storage: 0 bytes. Reclaimed: 0 bytes" in show({"managed_bytes": 0})
    missing = {"id": "c" * 32, "source_sha": "a" * 40, "backend_sha256": "b" * 64, "schema": 27,
               "filename": "rollback-" + "c" * 32 + ".bak", "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    for key in ("database_rollback", "database_rollback_retired"):
        result = {}
        deploy._refresh_storage_summary(paths, result, identity={key: missing})
        assert result["storage"]["managed_bytes"] > 0
        assert "Managed storage: NOT_VERIFIED." in show(result["storage"])


def test_rollback_report_follows_selected_generation_and_checks_only_its_pin(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": "b" * 64},
              "qualification": _qualification("a" * 40)}
    reservation = {"id": "c" * 32, "source_sha": target["source_sha"], "schema": 27,
                   "backend_sha256": target["installed_content"]["backend_sha256"]}
    candidate = {**reservation, "filename": "rollback-" + "c" * 32 + ".bak",
                 "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    old = {**candidate, "source_sha": "f" * 40, "id": "1" * 32}
    last = {"mode": "STABLE", "installed_content": {"backend_sha256": "9" * 64},
            "acceptance": {"status": "NOT_VERIFIED"}}
    record = {"stable_current": target, "last_verified_install": last, "database_rollback": old}
    verified = []

    def validate(_paths, _lifecycle, pin):
        verified.append(pin)
        if pin["sha256"] == "0" * 64:
            raise deploy.DeploymentError("corrupt backup")

    monkeypatch.setattr(deploy, "_validate_managed_backup", validate)
    monkeypatch.setattr(deploy, "_read_identity", lambda *_: pytest.fail("report re-read the identity"))
    monkeypatch.setattr(deploy, "_write_identity", lambda *_: pytest.fail("report mutated the identity"))
    monkeypatch.setattr(deploy, "_verify_backend_recovery", lambda *_: pytest.fail("unexpected fallback"))

    def report(identity, *, lifecycle=object(), policy=None):
        before = json.loads(json.dumps(identity))
        verified.clear()
        result = {}
        deploy._refresh_storage_summary(deploy.replace(paths, test_driver=False), result, lifecycle,
                                        identity=identity, policy=policy)
        assert identity == before
        assert result["storage"]["stable_rollback"] == target["source_sha"]
        return result["rollback_database_backup"]

    assert report(record) == "INCOMPLETE" and not verified
    for bad in (reservation, old, {**candidate, "backend_sha256": "9" * 64}, {**candidate, "schema": 26}):
        assert report({**record, "database_rollback_candidate": bad}) == "INCOMPLETE" and not verified
    selected = {**record, "database_rollback_candidate": candidate}
    assert report(selected, lifecycle=None) == "NOT_VERIFIED" and not verified
    assert report(selected) == "VERIFIED" and verified == [candidate]
    baseline = {**candidate, "id": "2" * 32}
    assert report({**selected, "dev_baseline_backup": baseline}) == "VERIFIED" and verified == [baseline]
    corrupt = {**candidate, "sha256": "0" * 64}
    policy = {"recovery": {"installed_backend_sha256": candidate["backend_sha256"]}}
    assert report({**selected, "database_rollback_candidate": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    assert report({**selected, "dev_baseline_backup": corrupt}, policy=policy) == "INCOMPLETE"
    assert verified == [corrupt]
    pending = {**record, "stable_admission": target["qualification"], "rollback_admission": target["qualification"],
               "last_verified_install": {**last, "installed_content": target["installed_content"]}}
    assert report(pending) == "INCOMPLETE" and not verified
    assert report({**pending, "database_rollback_candidate": candidate}) == "VERIFIED" and verified == [candidate]
    assert report({**record, "last_verified_install": {**last, "installed_content": {}}}) == "NOT_VERIFIED"
    # Even identical digests do not prove a UI-only switch if the installed owner is unknown.
    unknown = {**last, "mode": "UNKNOWN", "installed_content": target["installed_content"]}
    previous = {**record, "last_verified_install": unknown, "stable_previous": target}
    assert report(previous) == "NOT_VERIFIED" and not verified
    assert report({**selected, "database_rollback": baseline}) == "VERIFIED"
    assert verified == [baseline]


def test_external_return_backup_needs_owner_verification_for_target_backend(deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    backend = "b" * 64
    target = {"source_sha": "a" * 40, "installed_content": {"backend_sha256": backend}}
    identity = {"stable_current": target, "last_verified_install": {
        "mode": "DEV", "installed_content": {"backend_sha256": "c" * 64}}}
    policy = {"recovery": {"installed_backend_sha256": backend}}
    calls = []

    def verify(_paths, _lifecycle, supplied, digest):
        assert supplied == policy and digest == backend
        calls.append(digest)
        if len(calls) == 1:
            raise deploy.DeploymentError("unavailable")
        return {"status": "SKIP" if len(calls) == 2 else "REUSED"}

    monkeypatch.setattr(deploy, "_verify_backend_recovery", verify)
    disposable = deploy.replace(paths, test_driver=False)
    status = deploy._rollback_backup_status
    assert status(paths, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, None, identity, target, policy, {}) == "NOT_VERIFIED"
    wrong = {"recovery": {"installed_backend_sha256": "c" * 64}}
    assert status(disposable, object(), identity, target, wrong, {}) == "INCOMPLETE"
    assert not calls
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "NOT_VERIFIED"
    assert status(disposable, object(), identity, target, policy, {}) == "VERIFIED"
    assert calls == [backend] * 3


def test_dev_baseline_reuses_verified_stable_rollback_candidate_without_copy(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    stable_sha, backend_sha = "a" * 40, "b" * 64
    candidate = {"id": "c" * 32, "source_sha": stable_sha, "backend_sha256": backend_sha,
                 "schema": 27, "filename": "rollback-" + "c" * 32 + ".bak",
                 "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    identity = {"stable_current": {"source_sha": stable_sha,
                                    "installed_content": {"backend_sha256": backend_sha}},
                "database_rollback_candidate": candidate.copy(), "dev_admission": {"mode": "DEV"}}
    lifecycle = SimpleNamespace(_manifest_digest=lambda _items: backend_sha,
                                _backend_manifest=lambda _path: [])
    verified, writes = [], []

    @contextmanager
    def lock(_paths):
        yield

    def validate(_paths, _lifecycle, pin):
        assert pin == candidate
        verified.append(pin.copy())

    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, record: writes.append(dict(record)))
    monkeypatch.setattr(deploy, "_validate_managed_backup", validate)
    monkeypatch.setattr(deploy, "_prepare_managed_backup",
                        lambda *_args, **_kwargs: pytest.fail("verified rollback candidate must be reused"))

    result = {}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    assert result["backup"]["status"] == "REUSED"
    assert identity["dev_baseline_backup"] == candidate
    assert identity["database_rollback_candidate"] == candidate
    assert verified == [candidate] and len(writes) == 1


@pytest.mark.parametrize("candidate_state", ["mismatched", "corrupt"])
def test_dev_baseline_never_accepts_mismatched_or_corrupt_rollback_candidate(
        deployment_fixture, monkeypatch, candidate_state) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    stable_sha, backend_sha = "a" * 40, "b" * 64
    candidate = {"id": "c" * 32, "source_sha": stable_sha, "backend_sha256": backend_sha,
                 "schema": 27, "filename": "rollback-" + "c" * 32 + ".bak",
                 "sha256": "d" * 64, "snapshot_sha256": "e" * 64}
    if candidate_state == "mismatched":
        candidate["source_sha"] = "f" * 40
    identity = {"stable_current": {"source_sha": stable_sha,
                                    "installed_content": {"backend_sha256": backend_sha}},
                "database_rollback_candidate": candidate.copy(), "dev_admission": {"mode": "DEV"}}
    lifecycle = SimpleNamespace(_manifest_digest=lambda _items: backend_sha,
                                _backend_manifest=lambda _path: [])

    @contextmanager
    def lock(_paths):
        yield

    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_retained_backup_owner", lambda _paths: None)
    if candidate_state == "corrupt":
        monkeypatch.setattr(deploy, "_validate_managed_backup",
                            lambda *_args: (_ for _ in ()).throw(deploy.DeploymentError("candidate integrity failed")))
        monkeypatch.setattr(deploy, "_prepare_managed_backup",
                            lambda *_args, **_kwargs: pytest.fail("corrupt candidate must fail closed"))
        with pytest.raises(deploy.DeploymentError, match="candidate integrity failed"):
            deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, {})
    else:
        replacement = {"id": "1" * 32, "source_sha": stable_sha, "backend_sha256": backend_sha,
                       "schema": 27}
        monkeypatch.setattr(deploy.uuid, "uuid4", lambda: SimpleNamespace(hex="1" * 32))

        def prepare(_paths, _lifecycle, reservation, **_kwargs):
            assert reservation == replacement
            return {**replacement, "filename": "rollback-" + "1" * 32 + ".bak",
                    "sha256": "2" * 64, "snapshot_sha256": "3" * 64}, "CREATED"

        monkeypatch.setattr(deploy, "_write_identity", lambda _paths, record: None)
        monkeypatch.setattr(deploy, "_prepare_managed_backup", prepare)
        monkeypatch.setattr(deploy, "_validate_managed_backup", lambda *_args: None)
        result = {}
        deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
        assert result["backup"]["status"] == "CREATED"
        assert identity["database_rollback_candidate"] == candidate
        assert identity["dev_baseline_backup"] != candidate


def test_dev_baseline_backup_rotates_only_recognized_unpublished_wal_sidecar_attempt(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    stable_sha, backend_sha = "a" * 40, "b" * 64
    reservation = {"id": "c" * 32, "source_sha": stable_sha,
                   "backend_sha256": backend_sha, "schema": 27}
    identity = {"stable_current": {"source_sha": stable_sha,
                                   "installed_content": {"backend_sha256": backend_sha}},
                "dev_admission": {"mode": "DEV"},
                "dev_baseline_backup": reservation.copy()}
    directory = deploy._backup_directory(paths, reservation)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700)
    backup = directory / ("rollback-" + "d" * 32 + ".bak")
    header = bytearray(100)
    header[:16] = b"SQLite format 3\x00"
    header[18:20] = b"\x02\x02"
    backup.write_bytes(header)
    backup.chmod(0o600)
    wal = backup.with_name(backup.name + "-wal")
    wal.touch(mode=0o600)
    shm = backup.with_name(backup.name + "-shm")
    shm.write_bytes(bytes(32768))
    for sidecar in (wal, shm):
        sidecar.chmod(0o600)

    assert deploy._is_known_wal_sidecar_reservation(paths, reservation)
    current_manifest = [backend_sha]
    lifecycle = SimpleNamespace(_manifest_digest=lambda _items: current_manifest[0],
                                _backend_manifest=lambda _path: [])
    created = []

    @contextmanager
    def lock(_paths):
        yield

    def prepare(_paths, _lifecycle, replacement):
        created.append(replacement.copy())
        assert replacement["id"] != reservation["id"]
        assert backup.exists() and wal.exists() and shm.exists()
        return {**replacement, "filename": "rollback-" + "e" * 32 + ".bak",
                "sha256": "1" * 64, "snapshot_sha256": "2" * 64}, "CREATED"

    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, _record: None)
    monkeypatch.setattr(deploy, "_prepare_managed_backup", prepare)
    monkeypatch.setattr(deploy, "_retained_backup_owner", lambda _paths: None)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda *_args: None)

    result = {}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    first = identity["dev_baseline_backup"]
    assert result["backup"]["status"] == "CREATED"
    assert len(created) == 1 and first["id"] == created[0]["id"]
    assert backup.exists() and wal.exists() and shm.exists()

    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    assert result["backup"]["status"] == "REUSED"
    assert len(created) == 1

    (directory / "operator-file").write_text("preserve")
    assert not deploy._is_known_wal_sidecar_reservation(paths, reservation)


def test_dev_baseline_backup_rotates_only_recognized_unpublished_wal_sidecar_attempt(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    stable_sha, backend_sha = "a" * 40, "b" * 64
    reservation = {"id": "c" * 32, "source_sha": stable_sha,
                   "backend_sha256": backend_sha, "schema": 27}
    identity = {"stable_current": {"source_sha": stable_sha,
                                   "installed_content": {"backend_sha256": backend_sha}},
                "dev_admission": {"mode": "DEV"},
                "dev_baseline_backup": reservation.copy()}
    directory = deploy._backup_directory(paths, reservation)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700)
    backup = directory / ("rollback-" + "d" * 32 + ".bak")
    header = bytearray(100)
    header[:16] = b"SQLite format 3\x00"
    header[18:20] = b"\x02\x02"
    backup.write_bytes(header)
    backup.chmod(0o600)
    wal = backup.with_name(backup.name + "-wal")
    wal.touch(mode=0o600)
    shm = backup.with_name(backup.name + "-shm")
    shm.write_bytes(bytes(32768))
    for sidecar in (wal, shm):
        sidecar.chmod(0o600)

    assert deploy._is_known_wal_sidecar_reservation(paths, reservation)
    current_manifest = [backend_sha]
    lifecycle = SimpleNamespace(_manifest_digest=lambda _items: current_manifest[0],
                                _backend_manifest=lambda _path: [])
    created = []

    @contextmanager
    def lock(_paths):
        yield

    def prepare(_paths, _lifecycle, replacement):
        created.append(replacement.copy())
        assert replacement["id"] != reservation["id"]
        assert backup.exists() and wal.exists() and shm.exists()
        return {**replacement, "filename": "rollback-" + "e" * 32 + ".bak",
                "sha256": "1" * 64, "snapshot_sha256": "2" * 64}

    monkeypatch.setattr(deploy, "_configuration_component_lock", lock)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, _record: None)
    monkeypatch.setattr(deploy, "_prepare_managed_backup", prepare)
    monkeypatch.setattr(deploy, "_retained_backup_owner", lambda _paths: None)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda *_args: None)

    result = {}
    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    first = identity["dev_baseline_backup"]
    assert result["backup"]["status"] == "CREATED"
    assert len(created) == 1 and first["id"] == created[0]["id"]
    assert backup.exists() and wal.exists() and shm.exists()

    deploy._ensure_dev_baseline_backup(paths, lifecycle, {}, result)
    assert result["backup"]["status"] == "REUSED"
    assert len(created) == 1

    (directory / "operator-file").write_text("preserve")
    assert not deploy._is_known_wal_sidecar_reservation(paths, reservation)


@pytest.mark.parametrize("stable_command", ["--stable", "--rollback"])
def test_byte_identical_dev_returns_to_stable_without_publication(
        deployment_fixture, monkeypatch, capsys, stable_command) -> None:
    deploy, paths, _, old_source, _db, _env, _active, calls, owner_driver, system_driver = deployment_fixture
    origin = pristine_checkout(old_source.parent / "identical-origin")
    developer = pristine_checkout(old_source.parent / "identical-dev")
    sha = command(["/usr/bin/git", "-C", str(origin), "rev-parse", "HEAD"]).stdout.strip()
    command(["/usr/bin/git", "-C", str(origin), "update-ref", "refs/heads/main", sha])
    monkeypatch.setattr(deploy, "MAIN_ORIGIN", str(origin))
    monkeypatch.setattr(deploy, "_current_main", lambda: sha)
    monkeypatch.setattr(deploy, "_stable_qualification", lambda _source, source_sha, *_: _qualification(source_sha))
    monkeypatch.setattr(deploy, "_gh_api", lambda *_: pytest.fail("fixture unexpectedly tried GitHub"))
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "PASS", "reason": None, "scope": "ui", "proof_sha256": "e" * 64})
    report_lifecycle = deploy._report_lifecycle

    def report_fixture(target, target_paths, lifecycle):
        report_lifecycle(target, target_paths, lifecycle)
        if not target.get("pending_units"):
            deploy._stage(target, "Timers", "PASS", "disposable timer readback")

    monkeypatch.setattr(deploy, "_report_lifecycle", report_fixture)
    deploy._write_config(paths.config, old_source, sha, paths.owner_uid)

    def invoke(*argv):
        code = deploy.main([*argv, "--json"], paths_override=paths, owner_driver=owner_driver,
                           system_driver=system_driver)
        return code, json.loads(capsys.readouterr().out)

    code, stable = invoke("--stable")
    assert code == 0, stable["stages"]
    before = dict(calls)
    (developer / "installer/README.md").write_text("dirty source with byte-identical runtime components\n")
    monkeypatch.setattr(deploy, "_run_installer", lambda *_a, **_k: pytest.fail("identical content republished"))

    code, dev = invoke("--dev", "--source", str(developer), "--acknowledge-stable-replacement")
    assert code == 0, dev["stages"]
    assert "_dev_unadmitted_snapshot" not in dev
    assert dev["stages"]["Install"]["status"] == "SKIP"
    pin = deploy._read_identity(paths)["dev_current"]
    assert pin["dirty"] is True and Path(pin["snapshot_path"]).is_file()

    before_check = deploy._read_identity(paths)
    code, checked = invoke("--dev", "--check")
    assert code == 0 and checked["storage"]["stable_rollback"] == sha
    assert checked["rollback_database_backup"] == "NOT_REQUIRED"
    assert checked["stages"]["Rollback database"]["status"] == "SKIP"
    assert checked["deployment_identity"] == deploy._read_identity(paths) == before_check

    code, stable = invoke(stable_command)
    assert code == 0, stable["stages"]
    assert stable["stages"]["Install"]["status"] == "SKIP"
    record = deploy._read_identity(paths)
    assert record["last_verified_install"]["mode"] == "STABLE"
    assert record["last_verified_install"]["git_sha"] == sha
    assert record["last_verified_install"]["acceptance"]["status"] == "VERIFIED"
    assert record.get("dev_current") is None
    assert record.get("dev_admission") is None
    assert not Path(pin["snapshot_path"]).exists()
    assert calls == before


def test_dev_rejects_legacy_lifecycle_without_modifying_source(deployment_fixture, tmp_path) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    owner = source / "installer/controlled_backend_lifecycle.py"
    old_owner = owner.read_text(encoding="utf-8").replace("_preflight_timer_restore", "_legacy_timer_preflight")
    old_owner = old_owner.replace("--restore-timers", "--legacy-restore-timers")
    owner.write_text(old_owner, encoding="utf-8")
    before = owner.read_bytes()

    with pytest.raises(deploy.DeploymentIncomplete, match="Pinned Stable lifecycle owner"):
        deploy._require_development_lifecycle_contract(source, SimpleNamespace())

    assert owner.read_bytes() == before
    assert not paths.state_dir.exists()


def test_qualified_stable_lifecycle_capsule_is_exact_and_bound_to_installed_updater(
        deployment_fixture, monkeypatch, tmp_path) -> None:
    deploy, paths, _, _, *_ = deployment_fixture
    source = pristine_checkout(tmp_path / "qualified-owner-source")
    source_sha = command(["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD"]).stdout.strip()
    qualification = _qualification(source_sha)
    paths = deploy.replace(paths, test_driver=False)
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths.state_dir.chmod(0o700)
    updater = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    updater.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copyfile(MODULE, updater)
    updater.chmod(0o644)
    updater_sha = deploy._digest(updater)
    wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
    wrapper.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    wrapper_payload = b"#!/bin/sh\n# original qualified wrapper\n"
    wrapper.write_bytes(wrapper_payload)
    wrapper.chmod(0o755)
    original_wrapper_sha = hashlib.sha256(wrapper_payload).hexdigest()

    synced = []
    sync_directory = deploy._sync_lifecycle_owner_directory

    def track_sync(directory):
        synced.append(directory)
        sync_directory(directory)

    monkeypatch.setattr(deploy, "_sync_lifecycle_owner_directory", track_sync)
    pin = deploy._publish_lifecycle_owner_capsule(
        paths, source, source_sha, qualification, updater_sha)
    stage = synced[3]
    owner_root = paths.state_dir / deploy.LIFECYCLE_OWNER_ROOT
    assert synced == [stage / "host/systemd", stage / "host", stage / "installer", stage,
                      owner_root, paths.state_dir]
    assert stage.parent == owner_root and not stage.exists()
    synced.clear()
    assert deploy._publish_lifecycle_owner_capsule(paths, source, source_sha, qualification, updater_sha) == pin
    assert synced == [owner_root, paths.state_dir]
    record = {"stable_current": {"source_sha": source_sha, "qualification": qualification},
              "lifecycle_owners": {source_sha: pin},
              "components": {"updater": {"installed_sha256": updater_sha,
                                           "qualification_status": "VERIFIED_MAIN_CI",
                                           "wrapper_sha256": original_wrapper_sha}}}
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: record)
    loaded, directory = deploy._read_lifecycle_owner_capsule(paths, source_sha)
    assert loaded == pin
    assert deploy._digest(directory / "installer/controlled_backend_lifecycle.py") == pin["lifecycle_sha256"]
    assert set((directory / "host/systemd").iterdir()) == {
        directory / "host/systemd" / name for name in pin["timer_sha256"]}

    # A qualified Main self-upgrade may replace the installed engine while
    # the retained Stable lifecycle capsule remains pinned to its original bytes.
    installed_updater = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    upgraded_payload = installed_updater.read_bytes() + b"\n# qualified Main self-upgrade\n"
    installed_updater.write_bytes(upgraded_payload)
    upgraded_digest = hashlib.sha256(upgraded_payload).hexdigest()
    wrapper_payload = b"#!/bin/sh\n# qualified wrapper\n"
    wrapper.write_bytes(wrapper_payload)
    wrapper.chmod(0o755)
    current_main_sha = "1" * 40
    wrapper_digest = hashlib.sha256(wrapper_payload).hexdigest()
    record["components"]["updater"] = {
        "source_sha": current_main_sha,
        "qualification_status": "VERIFIED_MAIN_CI",
        "installed_sha256": upgraded_digest,
        "wrapper_sha256": wrapper_digest,
    }
    record["operation"] = {
        "kind": "self_upgrade", "status": "COMPLETE", "source_sha": current_main_sha,
        "candidate_module_sha256": upgraded_digest, "wrapper": "unchanged",
        "wrapper_sha256": wrapper_digest,
    }
    loaded_after_upgrade, same_directory = deploy._read_lifecycle_owner_capsule(paths, source_sha)
    assert loaded_after_upgrade == pin
    assert same_directory == directory

    record["components"]["updater"]["qualification_status"] = "LOCAL_DEV"
    with pytest.raises(deploy.DeploymentError, match="does not verify the installed D2 updater"):
        deploy._read_lifecycle_owner_capsule(paths, source_sha)
    record["components"]["updater"]["qualification_status"] = "VERIFIED_MAIN_CI"
    wrapper.write_bytes(b"#!/bin/sh\n# tampered wrapper\n")
    with pytest.raises(deploy.DeploymentIncomplete, match="must match their verified identity"):
        deploy._read_lifecycle_owner_capsule(paths, source_sha)
    wrapper.write_bytes(wrapper_payload)
    wrapper.chmod(0o755)

    (directory / "host/systemd/fwrouter-maintenance.timer").write_text("tampered\n")
    with pytest.raises(deploy.DeploymentError, match="exact digest pin"):
        deploy._read_lifecycle_owner_capsule(paths, source_sha)


def test_dev_admission_rechecks_installed_mode_and_snapshot_under_component_lock(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    stable = {"mode": "STABLE", "git_sha": "a" * 40}
    record = {"last_verified_install": stable}
    monkeypatch.setattr(deploy, "_identity_record_base", lambda _paths: record)
    monkeypatch.setattr(deploy, "_write_identity", lambda *_args: pytest.fail("stale DEV admission was persisted"))

    with pytest.raises(deploy.DeploymentIncomplete, match="Installed identity changed"):
        deploy._remember_development_admission(paths, {}, {"mode": "DEV", "git_sha": "b" * 40}, False)
    with pytest.raises(deploy.DeploymentIncomplete, match="acknowledge-stable-replacement"):
        deploy._remember_development_admission(paths, {}, stable, False)
    missing = {"snapshot_path": str(paths.state_dir / "missing.tar"), "snapshot_sha256": "a" * 64}
    with pytest.raises(FileNotFoundError):
        deploy._remember_development_admission(paths, missing, stable, True)
    assert "dev_admission" not in record


def test_dev_incomplete_supersession_requires_exact_identity_recovery_health_and_native_reason(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, source, old_source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True)
    metadata = deploy._dev_snapshot_capture(old_source, paths)
    metadata.pop("_created_by_capture", None)
    with deploy._materialize_development_snapshot(paths, metadata) as (_captured, captured_commit, _scratch):
        metadata.update(mode="DEV", qualification_status="NOT_VERIFIED", git_sha=captured_commit)
    content = {"backend_sha256": "a" * 64, "ui_sha256": "b" * 64,
               "host_pair_sha256": {row[0]: "c" * 64 for row in deploy.HOST_ROWS}}
    operation_id = str(uuid.uuid4())
    qualification = _qualification("d" * 40)
    backup = {"id": "e" * 32, "source_sha": "d" * 40, "backend_sha256": "a" * 64,
              "schema": 27, "filename": "rollback-" + "e" * 32 + ".bak",
              "sha256": "1" * 64, "snapshot_sha256": "2" * 64}
    operation = {"status": "VERIFIED_CONTENT", "lifecycle_status": "complete",
                 "pending_units": [], "pending_units_status": "OBSERVED",
                 "operation_id": operation_id, "requested_source": dict(metadata),
                 "native_proof": {"status": "NOT_VERIFIED", "scope": "owner_readback_required",
                                  "evidence_refs": []},
                 "acceptance": {"status": "NOT_VERIFIED", "reason": "native_proof_not_verified"}}
    installed = {**metadata, "source_content": content, "installed_content": content,
                 "operation_id": operation_id, "completed_at": "2026-11-20T00:00:00Z",
                 "observed_runtime_image_id": {"xray": "UNKNOWN", "mihomo": "UNKNOWN"},
                 "native_proof": operation["native_proof"], "acceptance": operation["acceptance"]}
    identity = {"operation": operation, "last_verified_install": installed,
                "dev_admission": dict(metadata),
                "stable_current": {"source_sha": "d" * 40, "qualification": qualification,
                                   "installed_content": content, "lifecycle_owner_sha": "d" * 40},
                "lifecycle_owners": {"d" * 40: {"test": True}},
                "database_rollback": backup,
                "components": {
                    "backend": {"mode": "DEV", "source_sha": metadata["git_sha"],
                                "operation_id": operation_id, "installed_sha256": content["backend_sha256"]},
                    "ui": {"mode": "DEV", "source_sha": metadata["git_sha"],
                           "operation_id": operation_id, "installed_sha256": content["ui_sha256"]},
                    "host_pair": {"mode": "DEV", "source_sha": metadata["git_sha"],
                                  "operation_id": operation_id,
                                  "installed_sha256": content["host_pair_sha256"]}}}
    lifecycle = SimpleNamespace(_read_checkpoint=lambda _path: {"status": "complete"})
    monkeypatch.setattr(deploy, "_read_lifecycle_owner_capsule", lambda *_args, **_kwargs: ({}, Path("/capsule")))
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, None, object()))
    monkeypatch.setattr(deploy, "_require_development_lifecycle_contract", lambda *_: None)
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_: content)
    monkeypatch.setattr(deploy, "_validate_managed_backup", lambda *_: None)
    monkeypatch.setattr(deploy, "_read_health", lambda *_: {"API": {"status": "PASS"},
                                                              "Mihomo": {"status": "PASS"}})
    monkeypatch.setattr(deploy, "_strict_database_preflight", lambda *_: "already_current")
    monkeypatch.setattr(deploy, "_runtime_image_evidence", lambda *_: ("PASS", "verified", {}))
    monkeypatch.setattr(deploy, "_require_fresh_core_native_readback", lambda *_: {"ok": True})
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
        "status": "NOT_VERIFIED", "reason": "native_generation_receipt_missing_or_invalid"})

    deploy._verify_incomplete_dev_supersession(paths, identity, source, {})

    # A previous Stable backup may be listed before the current Stable
    # baseline. Select the backup by its source and installed backend identity,
    # rather than accepting the first structurally valid pin.
    with_two_backups = json.loads(json.dumps(identity))
    previous_backup = dict(with_two_backups["database_rollback"])
    previous_backup.update(source_sha="f" * 40, backend_sha256="9" * 64)
    with_two_backups["database_rollback"] = previous_backup
    with_two_backups["dev_baseline_backup"] = dict(identity["database_rollback"])
    deploy._verify_incomplete_dev_supersession(paths, with_two_backups, source, {})

    no_matching_backup = json.loads(json.dumps(with_two_backups))
    no_matching_backup["dev_baseline_backup"].update(source_sha="e" * 40)
    with pytest.raises(deploy.DeploymentIncomplete, match="backup does not protect the qualified Stable baseline"):
        deploy._verify_incomplete_dev_supersession(paths, no_matching_backup, source, {})

    for failure, mutate in (
            ("component", lambda row: row["components"]["backend"].update(source_sha="0" * 40)),
            ("health", lambda row: None),
            ("proof", lambda row: None)):
        changed = json.loads(json.dumps(identity))
        if failure == "component":
            mutate(changed)
        elif failure == "health":
            monkeypatch.setattr(deploy, "_read_health", lambda *_: {"API": {"status": "FAIL"}})
        else:
            monkeypatch.setattr(deploy, "_read_health", lambda *_: {"API": {"status": "PASS"}})
            monkeypatch.setattr(deploy, "_native_acceptance", lambda *_: {
                "status": "NOT_VERIFIED", "reason": "mihomo_runtime_mismatch"})
        with pytest.raises(deploy.DeploymentIncomplete):
            deploy._verify_incomplete_dev_supersession(paths, changed, source, {})


def test_dev_incomplete_supersession_preserves_not_verified_evidence_atomically(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _source, old_source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    snapshot_root = deploy._dev_source_directory(paths)
    snapshot_root.mkdir(mode=0o700)
    old_path = snapshot_root / ("a" * 64 + ".tar")
    old_path.write_bytes(b"old snapshot")
    old_path.chmod(0o600)
    new_path = snapshot_root / ("b" * 64 + ".tar")
    new_path.write_bytes(b"new snapshot")
    new_path.chmod(0o600)
    old = {"path": str(old_source), "git_sha": "1" * 40, "base_git_sha": "1" * 40,
           "dirty": False, "provenance": "local_development_worktree", "mode": "DEV",
           "qualification_status": "NOT_VERIFIED", "content_sha256": "a" * 64,
           "snapshot_sha256": hashlib.sha256(old_path.read_bytes()).hexdigest(),
           "snapshot_path": str(old_path), "file_count": 1}
    current = {"mode": "DEV", "git_sha": old["git_sha"], "acceptance": {"status": "NOT_VERIFIED"}}
    operation_id = str(uuid.uuid4())
    content = {"backend_sha256": "c" * 64, "ui_sha256": "d" * 64,
               "host_pair_sha256": {row[0]: "e" * 64 for row in deploy.HOST_ROWS}}
    proof = {"status": "NOT_VERIFIED", "scope": "owner_readback_required", "evidence_refs": []}
    acceptance = {"status": "NOT_VERIFIED", "reason": "native_proof_not_verified"}
    current.update(operation_id=operation_id, installed_content=content)
    record = {"last_verified_install": current, "dev_admission": old,
              "dev_current": dict(old),
              "operation": {"status": "VERIFIED_CONTENT", "operation_id": operation_id,
                            "requested_source": dict(old), "native_proof": proof, "acceptance": acceptance}}
    new = {**old, "git_sha": "2" * 40, "base_git_sha": "2" * 40,
           "content_sha256": "b" * 64, "snapshot_path": str(new_path),
           "snapshot_sha256": hashlib.sha256(new_path.read_bytes()).hexdigest()}
    @contextmanager
    def no_lock(*_args, **_kwargs):
        yield

    monkeypatch.setattr(deploy, "_configuration_component_lock", no_lock)
    monkeypatch.setattr(deploy, "_identity_record_base", lambda *_: record)
    monkeypatch.setattr(deploy, "_verify_incomplete_dev_supersession", lambda *_args, **_kwargs: None)
    writes = []
    monkeypatch.setattr(deploy, "_write_identity", lambda _paths, value: writes.append(json.loads(json.dumps(value))))
    monkeypatch.setattr(deploy, "_backup_file_digest", lambda path, _info: hashlib.sha256(path.read_bytes()).hexdigest())

    deploy._remember_development_admission(paths, new, current, False, supersede_incomplete=True)

    assert len(writes) == 1
    saved = writes[0]
    assert saved["dev_admission"] == new
    assert saved["dev_retired"]["snapshot_path"] == str(old_path)
    history = saved["dev_current"]["superseded_incomplete"]
    assert history["acceptance"] == acceptance
    assert history["native_proof"] == proof
    assert history["operation_id"] == operation_id
    assert saved["last_verified_install"] == current


def test_incomplete_dev_supersession_uses_fresh_core_enforcement_not_historical_receipt_plan(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    lifecycle = SimpleNamespace(_verified_backend_interpreter=lambda: Path(sys.executable))
    pins = "a" * 64
    proof = {"ok": True, "traffic_enforcement_guaranteed": True,
             "active_mode_matches_intent": True, "live_global_mode": "selective",
             "enforcement_level": "global_selective_enforced", "apply_id": str(uuid.uuid4()),
             "manifest_hash": "b" * 64}
    output = {"backend_manifest_sha256": pins, "proof": proof}
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(output), "")

    monkeypatch.setattr(deploy, "_run", run)
    assert deploy._require_fresh_core_native_readback(paths, lifecycle, pins)["live_global_mode"] == "selective"
    argv, kwargs = calls[-1]
    assert argv[1:3] == ["-I", "-B"]
    assert "collect_core_native_proof" in argv[4]
    assert kwargs["host_environment"] is True

    output["backend_manifest_sha256"] = "c" * 64
    with pytest.raises(deploy.DeploymentIncomplete, match="Fresh Core runtime enforcement readback"):
        deploy._require_fresh_core_native_readback(paths, lifecycle, pins)
    output["backend_manifest_sha256"] = pins
    output["proof"] = {**proof, "ok": False, "reason": "core_applied_generation_unowned"}
    with pytest.raises(deploy.DeploymentIncomplete, match="Fresh Core runtime enforcement readback"):
        deploy._require_fresh_core_native_readback(paths, lifecycle, pins)


def test_dev_source_noop_ignores_only_incomplete_history_metadata(deployment_fixture) -> None:
    deploy, *_ = deployment_fixture
    candidate = {"path": "/srv/fwrouter", "git_sha": "a" * 40, "base_git_sha": "b" * 40,
                 "dirty": False, "content_sha256": "c" * 64, "snapshot_sha256": "d" * 64,
                 "snapshot_path": "/var/lib/fwrouter-v2/state/controlled-rollout/dev-snapshots/" + "c" * 64 + ".tar",
                 "file_count": 5}
    current = {**candidate, "superseded_incomplete": {"acceptance": {"status": "NOT_VERIFIED"}}}
    assert deploy._same_development_source_pin(current, candidate)
    current["git_sha"] = "e" * 40
    assert not deploy._same_development_source_pin(current, candidate)




@pytest.mark.parametrize("candidate_profile", [
    "legacy_migrated_schema27_manual_ping_additive",
    "legacy_migrated_schema27_from_7",
])
def test_legacy_database_admission_requires_both_owner_readbacks(
        deployment_fixture, monkeypatch, candidate_profile) -> None:
    deploy, paths, source, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    owner = SimpleNamespace(_verified_backend_interpreter=lambda: Path(sys.executable))
    profile = deploy.DEPLOYMENT_LEGACY_SCHEMA27
    calls = []
    monkeypatch.setattr(deploy, "_stable_service_state", lambda *_: None)

    def run(argv, **kwargs):
        assert kwargs["host_environment"]
        calls.append(argv)
        if deploy._READ_INSTALLED_SCHEMA27 in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "ok": True, "compatibility_profile": profile}), "")
        if "preflight" in argv:
            assert argv[-1] == profile
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "ok": True, "status": "already_current", "current_schema": 27,
                "target_schema": 27, "database_changed": False, "compatibility_profile": candidate_profile,
                "integrity": "ok", "foreign_key_violations": 0}), "")
        return subprocess.CompletedProcess(argv, 1, json.dumps({
            "ok": False, "error_code": "DATABASE_SCHEMA_PREFLIGHT_FAILED"}), "")

    monkeypatch.setattr(deploy, "_run", run)
    if candidate_profile == profile:
        assert deploy._strict_database_preflight(paths, owner, source) == profile
    else:
        with pytest.raises(deploy.DeploymentError, match=r"Database preflight \(selected\)"):
            deploy._strict_database_preflight(paths, owner, source)
    assert len(calls) == 4


def test_runtime_image_consistency_does_not_require_external_approval(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    xray, mihomo = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    policy = {"xray_image": xray, "mihomo_image": mihomo}
    configured = {"xray": xray, "mihomo": mihomo}
    observed = configured.copy()
    monkeypatch.setattr(deploy, "_observed_runtime_image_ids", lambda _: observed)
    monkeypatch.setattr(deploy, "_configured_runtime_image_ids", lambda _: configured)
    assert deploy._require_acceptance_policy(paths, {}) == policy
    observed["mihomo"] = "UNKNOWN"
    with pytest.raises(deploy.DeploymentIncomplete, match="Cannot establish configured and running"):
        deploy._require_acceptance_policy(paths, {})
    observed["mihomo"] = "sha256:" + "c" * 64
    with pytest.raises(deploy.DeploymentError, match="differ from their configured identities: mihomo"):
        deploy._require_acceptance_policy(paths, {})
    observed["mihomo"] = xray
    with pytest.raises(deploy.DeploymentError, match="configured identities: mihomo"):
        deploy._require_acceptance_policy(paths, policy)
    observed["mihomo"] = mihomo
    assert deploy._require_acceptance_policy(paths, policy) == policy


def test_configured_runtime_image_resolution_is_local_and_never_pulls(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    refs = {"xray": "teddysun/xray:test@sha256:" + "1" * 64,
            "mihomo": "metacubex/mihomo:test"}
    for component, ref in refs.items():
        compose = paths.target(f"opt/fwrouter-{component}/docker-compose.yml")
        compose.parent.mkdir(parents=True, exist_ok=True)
        compose.write_text(f"services:\n  app:\n    image: {ref}\n", encoding="utf-8")
    original_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: True if path == Path("/usr/bin/docker") else original_is_file(path))
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        assert "pull" not in argv
        ref = argv[-1]
        image = "sha256:" + ("2" if "xray" in ref else "3") * 64
        return subprocess.CompletedProcess(argv, 0, image + "\n", "")

    monkeypatch.setattr(deploy, "_run", run)
    assert deploy._configured_runtime_image_ids(paths) == {
        "xray": "sha256:" + "2" * 64, "mihomo": "sha256:" + "3" * 64}
    assert all(call[call.index("image") + 1] == "inspect" for call in calls)


def test_native_acceptance_runs_without_external_policy_but_keeps_ui_incomplete(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    xray, mihomo = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    monkeypatch.setattr(deploy, "_configured_runtime_image_ids", lambda _: {"xray": xray, "mihomo": mihomo})
    monkeypatch.setattr(deploy, "_observed_runtime_image_ids", lambda _: {"xray": xray, "mihomo": mihomo})
    monkeypatch.setattr(deploy, "_stable_service_state", lambda *_: None)
    lifecycle = SimpleNamespace(_verified_backend_interpreter=lambda: Path(sys.executable))
    proof = {"status": "PASS", "scope": "ui", "proof_schema_version": 1,
             "source_identity": {"kind": "backend_manifest_sha256", "sha256": "c" * 64, "commit_sha": None},
             "checks_executed": list(deploy.NATIVE_CHECKS), "native_proof_sha256": "d" * 64,
             "xray": {"runtime_image_digest": xray}, "mihomo": {"runtime_image_digest": mihomo}}
    monkeypatch.setattr(deploy, "_run", lambda argv, **_: subprocess.CompletedProcess(argv, 0,
        json.dumps(proof), ""))
    result = deploy._native_acceptance(paths, lifecycle, "c" * 64, {})
    assert result["status"] == "PASS"
    monkeypatch.setattr(deploy, "_xray_unit_active", lambda: True)
    monkeypatch.setattr(deploy, "_dns_service_ready", lambda: True)
    health = deploy._read_health(paths, SimpleNamespace(_api_health=lambda: True,
        _is_active=lambda _unit: True, MIHOMO_UNIT="mihomo", GATEWAY_UNIT="gateway",
        _gateway_listener_ready=lambda: True), {})
    assert health["UI"]["status"] == "INCOMPLETE"


def test_acceptance_policy_initialization_is_trusted_atomic_and_idempotent(
        deployment_fixture, tmp_path, capsys) -> None:
    deploy, paths, *_ = deployment_fixture
    target_dir = paths.target("etc/fwrouter")
    target_dir.mkdir(parents=True, exist_ok=True)
    policy = {"schema": "fwrouter-deploy-acceptance/v1",
              "xray_image": "sha256:" + "a" * 64,
              "mihomo_image": "sha256:" + "b" * 64,
              "ui_port": 5055, "ui_path": "/"}
    approval = tmp_path / "runtime-owner-policy.json"
    approval.write_text(json.dumps(policy) + "\n", encoding="utf-8")
    approval.chmod(0o600)

    assert deploy.main(["--initialize-acceptance-policy", str(approval)], paths_override=paths) == 0
    output = capsys.readouterr().out
    assert "ACCEPTANCE POLICY" in output
    assert "[PASS] Native policy" in output
    installed = paths.target("etc/fwrouter/deploy-acceptance.json")
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600
    assert installed.stat().st_nlink == 1
    assert deploy._read_acceptance_policy(paths) == policy

    assert deploy.main(["--initialize-acceptance-policy", str(approval), "--json"],
                       paths_override=paths) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "NOOP" and result["policy_status"] == "NOOP"
    assert not list(target_dir.glob(".deploy-acceptance.*.tmp"))

    changed = {**policy, "xray_image": "sha256:" + "c" * 64}
    approval.write_text(json.dumps(changed) + "\n", encoding="utf-8")
    approval.chmod(0o600)
    assert deploy.main(["--initialize-acceptance-policy", str(approval), "--json"],
                       paths_override=paths) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "FAILED"
    assert deploy._read_acceptance_policy(paths) == policy


@pytest.mark.parametrize("raw", [
    b'{"schema":"fwrouter-deploy-acceptance/v1","schema":"fwrouter-deploy-acceptance/v1"}',
    b'{"schema":"fwrouter-deploy-acceptance/v1"}\n{"schema":"fwrouter-deploy-acceptance/v1"}',
])
def test_acceptance_policy_rejects_duplicate_keys_and_multiple_json_objects(
        deployment_fixture, tmp_path, raw) -> None:
    deploy, paths, *_ = deployment_fixture
    (paths.target("etc/fwrouter")).mkdir(parents=True, exist_ok=True)
    approval = tmp_path / "invalid-policy.json"
    approval.write_bytes(raw)
    approval.chmod(0o600)
    with pytest.raises(deploy.DeploymentError, match="one strict JSON object"):
        deploy._initialize_acceptance_policy(paths, approval)
    assert not paths.target("etc/fwrouter/deploy-acceptance.json").exists()


def test_acceptance_policy_refuses_symlink_input_and_dangling_installed_symlink(
        deployment_fixture, tmp_path) -> None:
    deploy, paths, *_ = deployment_fixture
    directory = paths.target("etc/fwrouter")
    directory.mkdir(parents=True, exist_ok=True)
    approved = tmp_path / "approved.json"
    approved.write_text("{}\n", encoding="utf-8")
    approved.chmod(0o600)
    linked_input = tmp_path / "linked.json"
    linked_input.symlink_to(approved)
    with pytest.raises(deploy.DeploymentError, match="owner-only mode-0600 regular file"):
        deploy._initialize_acceptance_policy(paths, linked_input)
    installed = directory / "deploy-acceptance.json"
    installed.symlink_to(directory / "missing-target")
    with pytest.raises(deploy.DeploymentError, match="regular file"):
        deploy._read_acceptance_policy(paths)


def test_runtime_policy_requires_running_images_and_reports_known_mismatch_first(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: True if path == Path("/usr/bin/docker") else real_is_file(path))
    answers = iter(("false sha256:" + "a" * 64, "true sha256:" + "b" * 64))
    monkeypatch.setattr(deploy, "_run", lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, next(answers), ""))
    images = deploy._observed_runtime_image_ids(paths)
    assert images == {"xray": "UNKNOWN", "mihomo": "sha256:" + "b" * 64}
    monkeypatch.setattr(deploy, "_observed_runtime_image_ids", lambda _paths: images)
    monkeypatch.setattr(deploy, "_configured_runtime_image_ids", lambda _paths: {
        "xray": "sha256:" + "c" * 64, "mihomo": "sha256:" + "b" * 64})
    policy = {"xray_image": "sha256:" + "c" * 64, "mihomo_image": "sha256:" + "b" * 64}
    status, detail = deploy._native_policy_evidence(paths, policy)
    assert status == "INCOMPLETE"  # stopped identity is unavailable; it is not inferred from an image tag

    monkeypatch.setattr(deploy, "_observed_runtime_image_ids", lambda _paths: {
        "xray": "sha256:" + "d" * 64, "mihomo": "UNKNOWN"})
    monkeypatch.setattr(deploy, "_configured_runtime_image_ids", lambda _paths: {
        "xray": "sha256:" + "c" * 64, "mihomo": "sha256:" + "b" * 64})
    status, detail = deploy._native_policy_evidence(paths, policy)
    assert status == "FAIL" and "xray" in detail


def test_legacy_recovery_checks_resources_without_claiming_historical_proof(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, source, *_ = deployment_fixture
    sha, head = "a" * 40, "b" * 40
    selection = deploy.StableSource(source, _qualification(head))
    content = {"backend_sha256": "c" * 64, "ui_sha256": "d" * 64, "host_pair_sha256": "e" * 64}
    last = {"mode": "UNKNOWN", "git_sha": sha, "installed_content": content, "source_content": content}
    paths = deploy.replace(paths, test_driver=False)
    calls = []

    def qualify(_source, requested, _scratch, _owner, *, historical_head):
        assert requested == sha and historical_head == head
        calls.append("CI")
        return _qualification(requested)

    def database(*args, legacy_rollback=False):
        assert legacy_rollback
        calls.append("database")
        return "canonical"

    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_: content)
    monkeypatch.setattr(deploy, "_source_content_identity", lambda *_: content)
    monkeypatch.setattr(deploy, "_run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(deploy, "_stable_qualification", qualify)
    monkeypatch.setattr(deploy, "_strict_database_preflight", database)
    monkeypatch.setattr(deploy, "_native_acceptance", lambda *args: pytest.fail("historical proof requested"))
    with pytest.raises(deploy.DeploymentIncomplete, match="exact legacy install identity"):
        deploy._discover_stable_baseline(paths, selection, {}, None, None)
    pin = deploy._discover_stable_baseline(paths, selection, {"last_verified_install": last}, None, None)
    assert pin == {"source_sha": sha, "installed_content": content, "qualification": _qualification(sha),
                   "lifecycle_owner_sha": head, "provenance": "UNKNOWN", "native_acceptance": "NOT_VERIFIED"}
    assert calls == ["CI", "database"]
    assert last["mode"] == "UNKNOWN"

    monkeypatch.setattr(deploy, "_source_content_identity", lambda *_: {})
    with pytest.raises(deploy.DeploymentIncomplete, match="does not reproduce"):
        deploy._discover_stable_baseline(paths, selection, {"last_verified_install": last}, None, None)


def test_identity_reader_accepts_only_the_verified_historical_stable_pin(deployment_fixture) -> None:
    deploy, paths, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = deploy._identity_record_base(paths)
    source_sha, owner_sha, digest = "a" * 40, "b" * 40, "c" * 64
    pin = {
        "source_sha": source_sha,
        "qualification": _qualification(source_sha),
        "lifecycle_owner_sha": owner_sha,
        "provenance": "UNKNOWN",
        "native_acceptance": "NOT_VERIFIED",
        "installed_content": {
            "backend_sha256": digest,
            "ui_sha256": digest,
            "host_pair_sha256": {row[0]: digest for row in deploy.HOST_ROWS},
        },
    }
    record["lifecycle_owners"] = {owner_sha: {
        "qualification": _qualification(owner_sha),
        "updater_sha256": digest,
        "lifecycle_sha256": digest,
        "lock_sha256": digest,
        "timer_sha256": {unit: digest for unit in (
            "fwrouter-jobs-retention-dry-run.timer", "fwrouter-maintenance.timer",
            "fwrouter-subscription-refresh.timer", "fwrouter-traffic-collect.timer",
        )},
    }}
    record["stable_current"] = pin
    deploy._write_identity(paths, record)
    assert deploy._read_identity(paths)["stable_current"] == pin

    for invalid_fields in (
        {"qualification": _qualification(owner_sha)},
        {"lifecycle_owner_sha": source_sha},
        {"native_acceptance": "PASS"},
        {"proof_sha256": digest},
        {"installed_content": {}},
    ):
        record["stable_current"] = {**pin, **invalid_fields}
        deploy._write_identity(paths, record)
        with pytest.raises(deploy.DeploymentError, match="Stable rollback"):
            deploy._read_identity(paths)


def test_legacy_rollback_can_use_its_verified_historical_schema_inspector(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, source, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False,
                           stable_source=deploy.StableSource(source, _qualification("a" * 40)))
    owner = SimpleNamespace(_verified_backend_interpreter=lambda: Path(sys.executable))
    profile = deploy.DEPLOYMENT_LEGACY_SCHEMA27
    monkeypatch.setattr(deploy, "_stable_service_state", lambda *_: None)
    fallback = []

    def run(argv, **_kwargs):
        code = argv[4] if "-c" in argv else ""
        if code.endswith(deploy._READ_INSTALLED_SCHEMA27):
            if code != deploy._READ_INSTALLED_SCHEMA27:
                assert argv[5] == str(source / "backend")
                fallback.append(True)
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "ok": True, "compatibility_profile": profile}), "")
        if "preflight" in argv:
            return subprocess.CompletedProcess(argv, 2, "", "")
        return subprocess.CompletedProcess(argv, 1, json.dumps({
            "ok": False, "error_code": "DATABASE_SCHEMA_PREFLIGHT_FAILED"}), "")

    monkeypatch.setattr(deploy, "_run", run)
    with pytest.raises(deploy.DeploymentError, match=r"Database preflight \(selected\)"):
        deploy._strict_database_preflight(paths, owner, source)
    assert not fallback
    assert deploy._strict_database_preflight(paths, owner, source, legacy_rollback=True) == profile
    assert fallback == [True]


def test_dev_snapshot_retains_only_secondary_deployable_assets(deployment_fixture):
    deploy, paths, _, source, *_ = deployment_fixture
    secondary = source / 'dev-ui'
    (secondary / 'static/js').mkdir(parents=True, exist_ok=True)
    (secondary / 'index.html').write_text('secondary read-only')
    (secondary / 'static/js/adapter.js').write_text('GET only')
    (secondary / 'lab').mkdir()
    (secondary / 'lab/private.db').write_text('never deployed')
    (secondary / 'index.html.extra').write_text('not the entry')
    paths.state_dir.mkdir(mode=0o700, parents=True)
    snapshot = deploy._dev_snapshot_capture(source, paths)
    with deploy._materialize_development_snapshot(paths, snapshot) as (captured, *_):
        assert (captured / 'dev-ui/index.html').read_text() == 'secondary read-only'
        assert (captured / 'dev-ui/static/js/adapter.js').read_text() == 'GET only'
        assert not (captured / 'dev-ui/lab').exists()
        assert not (captured / 'dev-ui/index.html.extra').exists()


def test_documented_ui_probe_works_without_acceptance_policy(deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    paths = deploy.replace(paths, test_driver=False)
    config = paths.target("etc/nginx/conf.d/fwrouter-ui.conf")
    config.parent.mkdir(parents=True)
    config.write_text("server {\n listen 5500 default_server;\n listen [::]:5500;\n root /opt/fwrouter-ui;\n}\n")
    calls = []
    monkeypatch.setattr(deploy, "_http_ui", lambda _, policy: calls.append(policy) or True)
    monkeypatch.setattr(deploy, "_dns_service_ready", lambda: True)
    monkeypatch.setattr(deploy, "_xray_unit_active", lambda: True)
    lifecycle = SimpleNamespace(_api_health=lambda: True, _gateway_listener_ready=lambda: True,
                                _is_active=lambda _: True, MIHOMO_UNIT="mihomo", GATEWAY_UNIT="gateway")
    assert deploy._read_health(paths, lifecycle, {})["UI"]["status"] == "PASS"
    assert calls == [{"ui_port": 5500, "ui_path": "/"}]
    config.chmod(0o666)
    assert deploy._read_health(paths, lifecycle, {})["UI"]["status"] == "INCOMPLETE"
    assert len(calls) == 1


def test_dev_check_reports_requested_source_without_writing(deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, source, *_ = deployment_fixture
    sha = "b" * 40
    monkeypatch.setattr(deploy, "_development_source", lambda path: {"git_sha": sha, "path": str(path)})
    monkeypatch.setattr(deploy, "_stable_check", lambda *_: ("INCOMPLETE", 3))
    monkeypatch.setattr(deploy, "_write_identity", lambda *_: pytest.fail("DEV check wrote identity"))
    monkeypatch.setattr(deploy, "_dev_snapshot_capture", lambda *_: pytest.fail("DEV check snapped source"))
    assert deploy.main(["--dev", "--check", "--json", "--source", str(source)], paths_override=paths) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["source_commit"] == sha and result["stages"]["Source"]["status"] == "PASS"


def test_runtime_image_config_from_group_writable_directory_requires_exact_historical_blob(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, source, *_ = deployment_fixture
    path = paths.target("opt/fwrouter-xray/docker-compose.yml")
    path.parent.mkdir()
    path.write_text("services:\n  xray:\n    image: example/xray:fixture\n")
    path.chmod(0o644)
    path.parent.chmod(0o775)
    monkeypatch.setattr(deploy, "_read_config", lambda *_: (source, "a" * 40))
    monkeypatch.setattr(deploy, "_git_blob_bytes", lambda *_: b"unrelated Compose bytes")
    with pytest.raises(deploy.DeploymentError, match="group-writable|recorded source"):
        deploy._read_installed_runtime_config(
            paths, "opt/fwrouter-xray/docker-compose.yml", limit=4096,
            historical_blob="runtimes/xray/docker-compose.yml",
        )


def test_local_dev_updater_preserves_qualified_module_and_rejects_stable(
        deployment_fixture, monkeypatch, capsys) -> None:
    deploy, paths, _, source, *_ = deployment_fixture
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    module = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    module.write_bytes(b"# qualified module\n")
    module.chmod(0o644)
    wrapper.write_bytes(b"#!/bin/sh\n")
    wrapper.chmod(0o755)
    prior = {"components": {"updater": {
        "qualification_status": "VERIFIED_MAIN_CI",
        "installed_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
        "wrapper_sha256": hashlib.sha256(wrapper.read_bytes()).hexdigest(),
    }}}
    monkeypatch.setattr(deploy, "_read_identity", lambda _: prior)
    first = deploy._install_dev_updater(paths, source)
    assert first["source_sha"] == deploy._source_commit(source, paths.owner_uid)
    assert first["qualification"] == "LOCAL_DEV" and first["result"] == "SUCCESS"
    assert module.read_bytes() == b"# qualified module\n"
    assert deploy._install_dev_updater(paths, source)["result"] == "NOOP"
    monkeypatch.setattr(deploy, "__file__", first["path"])
    assert deploy.main(["--stable", "--json"], paths_override=paths) == 1
    assert "restricted to DEV" in capsys.readouterr().err
    Path(first["path"]).write_bytes(b"# changed local module\n")
    with pytest.raises(deploy.DeploymentError, match="does not match"):
        deploy._read_dev_updater(paths)


def test_local_dev_updater_requires_explicit_acknowledgement(deployment_fixture) -> None:
    deploy, paths, *_ = deployment_fixture
    with pytest.raises(SystemExit, match="2"):
        deploy.main(["--install-dev-updater"], paths_override=paths)
    assert not (paths.state_dir / deploy.DEV_UPDATER_DIRECTORY).exists()


def test_local_updater_can_replace_only_before_pending_dev_publication(deployment_fixture, monkeypatch):
    deploy, paths, _, source, *_ = deployment_fixture
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    state = {}
    monkeypatch.setattr(deploy, "_read_identity", lambda _: state)
    monkeypatch.setattr(deploy, "_verified_main_updater", lambda *_: "c" * 64)
    prior = deploy._install_dev_updater(paths, source)
    snapshot_root = deploy._dev_source_directory(paths)
    snapshot_root.mkdir(mode=0o700)
    snapshot = snapshot_root / "captured.tar"
    snapshot.write_bytes(b"captured source")
    snapshot.chmod(0o600)
    captured = {"base_git_sha": prior["source_sha"], "snapshot_path": str(snapshot),
                "snapshot_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest()}
    content = {"backend_sha256": "e" * 64}
    installed = {"git_sha": "d" * 40, "installed_content": content, "mode": "UNKNOWN"}
    state.update(operation={"kind": "self_upgrade", "status": "COMPLETE"},
                 last_verified_install=installed, dev_admission=captured,
                 stable_current={"source_sha": installed["git_sha"], "installed_content": content},
                 dev_baseline_backup={"id": "a" * 32, "source_sha": installed["git_sha"],
                                      "schema": 27, "backend_sha256": content["backend_sha256"]})
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_: content)
    module = source / "installer/local_deploy.py"
    module.write_bytes(module.read_bytes() + b"\n# candidate\n")
    command(["/usr/bin/git", "-C", str(source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=test@example.invalid", "commit", "-qam", "update local engine"])
    snapshot.write_bytes(b"tampered")
    with pytest.raises(deploy.DeploymentError, match="snapshot failed digest verification"):
        deploy._install_dev_updater(paths, source)
    assert deploy._read_dev_updater(paths)["module_sha256"] == prior["module_sha256"]
    snapshot.write_bytes(b"captured source")
    updated = deploy._install_dev_updater(paths, source)
    assert updated["result"] == "SUCCESS" and updated["source_sha"] != prior["source_sha"]
    assert deploy._read_dev_updater(paths)["main_updater_sha256"] == prior["main_updater_sha256"]
    assert state["dev_admission"] == captured
    assert deploy._install_dev_updater(paths, source)["result"] == "NOOP"


def _idle_stable_updater_identity(deploy):
    stable_sha = "a" * 40
    operation_id = "850ab2ee-7c17-4d72-bd85-48b86993eae8"
    qualification = {"source_sha": stable_sha, "run_id": 1, "run_attempt": 1,
                     "artifact_id": 1, "artifact_digest": "sha256:" + "b" * 64}
    installed = {"backend_sha256": "c" * 64, "ui_sha256": "d" * 64,
                 "host_pair_sha256": {row[0]: "e" * 64 for row in deploy.HOST_ROWS}}
    pin_sha = "f" * 40
    pin_qualification = {**qualification, "source_sha": pin_sha}
    return {
        "last_verified_install": {"mode": "STABLE", "qualification_status": "VERIFIED_MAIN_CI",
                                  "qualification": qualification, "git_sha": stable_sha,
                                  "lifecycle_operation_id": operation_id, "installed_content": installed},
        "operation": {"status": "VERIFIED_CONTENT", "lifecycle_status": "complete",
                      "pending_units": [], "pending_units_status": "OBSERVED",
                      "requested_source": {"mode": "STABLE", "git_sha": stable_sha,
                                          "qualification": qualification}},
        # The accepted stable_current may be older than the installed, content-verified Main.
        "stable_current": {"source_sha": pin_sha, "qualification": pin_qualification},
        "stable_previous": None,
    }, installed, operation_id


def _captured_dev_admission(deploy, paths, source):
    dirty_source = pristine_checkout(source.parent / "dirty-admission")
    (dirty_source / "ui/index.html").write_text("dirty captured UI\n")
    metadata = deploy._dev_snapshot_capture(dirty_source, paths)
    with deploy._materialize_development_snapshot(paths, metadata) as (_captured, commit, _scratch):
        metadata["git_sha"] = commit
    metadata.pop("_created_by_capture", None)
    metadata.update(mode="DEV", qualification_status="NOT_VERIFIED")
    return metadata


def test_superseded_local_updater_can_be_replaced_after_idle_stable_verification(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: {
        "status": "complete", "operation_id": operation_id}})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), object()))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)
    deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)


def test_completed_qualified_main_self_upgrade_preserves_idle_stable_dev_updater_path(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: {
        "status": "complete", "operation_id": operation_id}})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), object()))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)

    main_sha = "b" * 40
    module = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    module.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    module_payload = b"# independently verified Main updater module\n"
    module.write_bytes(module_payload)
    module.chmod(0o644)
    wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
    wrapper.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    wrapper_payload = b"#!/bin/sh\n# independently verified Main wrapper\n"
    wrapper.write_bytes(wrapper_payload)
    wrapper.chmod(0o755)
    module_digest = hashlib.sha256(module_payload).hexdigest()
    wrapper_digest = hashlib.sha256(wrapper_payload).hexdigest()
    updater = {
        "source_sha": main_sha,
        "qualification_status": "VERIFIED_MAIN_CI",
        "installed_sha256": module_digest,
        "wrapper_sha256": wrapper_digest,
        "operation_id": "main-upgrade-op",
        "run_id": 44550000000,
        "run_attempt": 1,
        "artifact_id": 44550000001,
        "artifact_digest": "sha256:" + "c" * 64,
    }
    identity["components"] = {"updater": updater}
    identity["operation"] = {
        "kind": "self_upgrade",
        "status": "COMPLETE",
        "provenance": "verified_actual_main_ci",
        "source_sha": main_sha,
        "candidate_module_sha256": module_digest,
        "wrapper": "unchanged",
        "wrapper_sha256": wrapper_digest,
        "operation_id": updater["operation_id"],
        "run_id": updater["run_id"],
        "run_attempt": updater["run_attempt"],
        "artifact_id": updater["artifact_id"],
        "artifact_digest": updater["artifact_digest"],
    }

    deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)

    identity["components"]["updater"]["qualification_status"] = "LOCAL_DEV"
    with pytest.raises(deploy.DeploymentIncomplete, match="idle verified Stable operation"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)
    identity["components"]["updater"]["qualification_status"] = "VERIFIED_MAIN_CI"
    identity["operation"]["status"] = "PENDING"
    with pytest.raises(deploy.DeploymentIncomplete, match="idle verified Stable operation"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)
    identity["operation"]["status"] = "COMPLETE"

    wrapper.write_bytes(b"#!/bin/sh\n# changed after qualification\n")
    with pytest.raises(deploy.DeploymentIncomplete, match="must match their verified identity"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)


def test_idle_stable_updater_replacement_rejects_dev_or_pending_state(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: {
        "status": "complete", "operation_id": operation_id}})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), object()))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)
    identity["dev_current"] = {"git_sha": "1" * 40}
    with pytest.raises(deploy.DeploymentIncomplete, match="no DEV recovery references"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)
    identity.pop("dev_current")
    identity["operation"]["status"] = "PENDING"
    with pytest.raises(deploy.DeploymentIncomplete, match="idle verified Stable"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)


def test_idle_stable_updater_replacement_requires_content_and_matching_checkpoint(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    checkpoint = {"status": "pending", "operation_id": operation_id}
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: checkpoint})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), object()))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)
    with pytest.raises(deploy.DeploymentIncomplete, match="checkpoint is not complete"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)
    checkpoint.update(status="complete", operation_id="00000000-0000-0000-0000-000000000000")
    with pytest.raises(deploy.DeploymentIncomplete, match="checkpoint is not complete"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)
    checkpoint["operation_id"] = operation_id
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: {**installed, "ui_sha256": "0" * 64})
    with pytest.raises(deploy.DeploymentIncomplete, match="Installed Stable content differs"):
        deploy._verify_idle_stable_for_dev_updater_replacement(paths, source, identity)


def test_prepublication_dev_updater_replacement_rejects_published_dev_generation(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths.state_dir.chmod(0o700)
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    admission = _captured_dev_admission(deploy, paths, source)
    identity["dev_admission"] = admission
    identity["dev_current"] = {"git_sha": admission["git_sha"]}
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: {
        "status": "complete", "operation_id": operation_id}})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), object()))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)
    previous = {"source_sha": admission["base_git_sha"]}
    commit = deploy._source_commit(source, paths.owner_uid)
    capsule = Path(admission["snapshot_path"])
    before = capsule.read_bytes()

    with pytest.raises(deploy.DeploymentIncomplete, match="no active DEV generation"):
        deploy._verify_prepublication_stable_dev_updater_replacement(
            paths, source, commit, identity, previous)
    assert capsule.read_bytes() == before
    assert identity["dev_admission"] == admission


def test_stale_local_updater_binding_is_ignored_only_for_integrity_inspection(
        deployment_fixture, monkeypatch) -> None:
    deploy, paths, *_ = deployment_fixture
    directory = paths.state_dir / deploy.DEV_UPDATER_DIRECTORY
    directory.mkdir(mode=0o700, parents=True)
    module = directory / "local_deploy.py"
    backup = directory / "database_backup.py"
    module.write_bytes(b"# prior local updater\n")
    module.chmod(0o644)
    backup.write_bytes(b"# prior backup owner\n")
    backup.chmod(0o644)
    receipt = {"source_sha": "a" * 40, "module_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
               "main_updater_sha256": "b" * 64, "qualification": "LOCAL_DEV",
               "backup_owner_sha256": hashlib.sha256(backup.read_bytes()).hexdigest()}
    identity = directory / "identity.json"
    identity.write_text(json.dumps(receipt), encoding="utf-8")
    identity.chmod(0o600)
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: {"components": {"updater": {}}})
    monkeypatch.setattr(deploy, "_verified_main_updater", lambda *_args: "c" * 64)
    with pytest.raises(deploy.DeploymentIncomplete, match="changed after"):
        deploy._read_dev_updater(paths)
    assert deploy._read_dev_updater(paths, require_current_main=False) == receipt
    module.write_bytes(b"tampered\n")
    with pytest.raises(deploy.DeploymentError, match="content or identity"):
        deploy._read_dev_updater(paths, require_current_main=False)


def test_idle_stable_can_atomically_replace_superseded_dev_updater(deployment_fixture, monkeypatch) -> None:
    deploy, paths, _main_source, source, *_ = deployment_fixture
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths.state_dir.chmod(0o700)
    identity, installed, operation_id = _idle_stable_updater_identity(deploy)
    # The captured app source is dirty, while updater source is an exact clean
    # checkout at a descendant commit.
    admission = _captured_dev_admission(deploy, paths, source)
    base_sha = admission["base_git_sha"]
    command(["/usr/bin/git", "-C", str(source), "-c", "user.name=FWRouter Test",
             "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm",
             "candidate updater after captured DEV admission"])
    capsule = Path(admission["snapshot_path"])
    capsule_bytes = capsule.read_bytes()
    identity["dev_admission"] = admission
    identity["components"] = {"updater": {"qualification_status": "VERIFIED_MAIN_CI"}}
    monkeypatch.setattr(deploy, "_read_identity", lambda _paths: identity)
    monkeypatch.setattr(deploy, "_verified_main_updater", lambda *_args: "c" * 64)
    lifecycle = type("Lifecycle", (), {"_read_checkpoint": lambda _self, _path: {
        "status": "complete", "operation_id": operation_id}})()

    def exchange(left: Path, right: Path) -> None:
        backup = right.with_name(right.name + ".previous")
        right.rename(backup)
        left.rename(right)
        backup.rename(left)

    ui = type("UI", (), {"_exchange": staticmethod(exchange)})()
    monkeypatch.setattr(deploy, "_source_modules", lambda *_args, **_kwargs: (lifecycle, object(), ui))
    monkeypatch.setattr(deploy, "_installed_content_identity", lambda *_args: installed)

    directory = paths.state_dir / deploy.DEV_UPDATER_DIRECTORY
    directory.mkdir(mode=0o700)
    module = directory / "local_deploy.py"
    backup_owner = directory / "database_backup.py"
    module.write_bytes(b"# old local module\n")
    module.chmod(0o644)
    backup_owner.write_bytes(b"# old local backup owner\n")
    backup_owner.chmod(0o644)
    receipt = {"source_sha": base_sha, "module_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
               "main_updater_sha256": "c" * 64, "qualification": "LOCAL_DEV",
               "backup_owner_sha256": hashlib.sha256(backup_owner.read_bytes()).hexdigest()}
    receipt_path = directory / "identity.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    receipt_path.chmod(0o600)

    qualified_module = paths.target("usr/local/libexec/fwrouter/local_deploy.py")
    wrapper = paths.target("usr/local/sbin/fwrouter-deploy")
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    qualified_module.write_bytes(b"# main qualified module\n")
    wrapper.write_bytes(b"#!/bin/sh\n# main qualified wrapper\n")
    qualified_module.chmod(0o644)
    wrapper.chmod(0o755)
    original_module, original_wrapper = qualified_module.read_bytes(), wrapper.read_bytes()

    result = deploy._install_dev_updater(paths, source)
    assert result["result"] == "SUCCESS"
    installed_dev = deploy._read_dev_updater(paths)
    assert installed_dev["main_updater_sha256"] == "c" * 64
    assert installed_dev["source_sha"] == deploy._source_commit(source, paths.owner_uid)
    assert qualified_module.read_bytes() == original_module
    assert wrapper.read_bytes() == original_wrapper
    retained = list(paths.state_dir.glob(".dev-updater-*"))
    assert len(retained) == 1
    assert (retained[0] / "local_deploy.py").read_bytes() == b"# old local module\n"
    assert json.loads((retained[0] / "identity.json").read_text()) == receipt
    assert capsule.read_bytes() == capsule_bytes
    assert identity["dev_admission"] == admission

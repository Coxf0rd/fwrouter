"""Interruption checks use disposable targets and never start system services."""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


INSTALLER = Path(__file__).resolve().parents[1]


def test_interrupted_layout_and_return(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(INSTALLER))
    import split_install as split
    import local_deploy as deploy

    lifecycle = split.lifecycle
    parent = tmp_path / "opt"
    parent.mkdir()
    target = parent / "fwrouter-api"
    monkeypatch.setattr(split.component_install_lock, "verify_inherited_lock", lambda *a, **k: None)
    args = SimpleNamespace(parent=parent, fd=9, split=True, bundled=False, rollback=None,
                           wheels=None, runtime=["xray"], expected=None, provision=False)
    original = split.install(args)
    (target / ".env").write_text("keep")
    (target / ".venv").mkdir()
    venv = (target / ".venv").stat().st_ino
    args.expected = original
    args.runtime = ["mihomo"]
    selected = lifecycle._layout_manifest(split.BACKEND, ("mihomo",))
    digest = lifecycle._manifest_digest(selected)

    # Kill the child after the package exchange, before it can update the marker
    # or run exception cleanup. The actual installer must handle the next run.
    crash = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
import split_install as split
parent = Path(sys.argv[1])
sync = split.component_bundle.sync_directory
def interrupt(path):
    sync(path)
    if path == parent / "fwrouter-api":
        os._exit(73)
split.component_bundle.sync_directory = interrupt
split.component_install_lock.verify_inherited_lock = lambda *a, **k: None
split.install(SimpleNamespace(parent=parent, fd=9, split=True, bundled=False, rollback=None,
              wheels=None, runtime=["mihomo"], expected=sys.argv[2], provision=False))
"""
    child = subprocess.run([sys.executable, "-B", "-c", crash, str(parent), original],
                           cwd=INSTALLER, timeout=60)
    assert child.returncode == 73
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle._installed_components(target)

    paths = deploy.Paths(target_root=tmp_path, state_dir=tmp_path, layout_from=original, test_driver=True)
    operation = {"status": "PENDING", "lifecycle_operation_id": "id"}
    monkeypatch.setattr(deploy, "_read_identity", lambda paths: {"operation": operation})
    checkpoint = {"status": "pending", "operation_id": "id", "backend_manifest_sha256": digest,
                  "source_transitions": [{"operation_id": "id", "from_manifest_sha256": original,
                                          "to_manifest_sha256": digest}]}
    (tmp_path / "pending.json").touch()
    monkeypatch.setattr(lifecycle, "_read_checkpoint", lambda state: checkpoint)
    recovery = deploy._rollback_layout(paths, INSTALLER.parent, lifecycle, original, digest)
    assert recovery.backend_layout == "mihomo"
    assert deploy._check_layout_pin(recovery, INSTALLER.parent, lifecycle)
    operation["lifecycle_operation_id"] = "other"
    with pytest.raises(lifecycle.LifecycleError):
        deploy._rollback_layout(paths, INSTALLER.parent, lifecycle, original, digest)
    with pytest.raises(deploy.DeploymentIncomplete):
        deploy._check_layout_pin(recovery, INSTALLER.parent, lifecycle)
    extra = target / "fwrouter_api/unrelated.py"
    extra.write_text("changed")
    with pytest.raises(ValueError, match="changed since selection"):
        split.install(args)
    extra.unlink()
    assert split.install(args) == digest
    assert lifecycle._installed_components(target) == ("mihomo",)
    args.expected, args.rollback, args.split, args.runtime = digest, original, False, []
    assert split.install(args) == original
    assert lifecycle._installed_components(target) == ("xray",)
    assert (target / ".env").read_text() == "keep"
    assert (target / ".venv").stat().st_ino == venv
    assert not (parent / lifecycle.BACKEND_RELEASES / original / ".env").exists()


def test_lock_runner_preserves_both_descriptors(tmp_path):
    script = """
import os, sys
from pathlib import Path
import component_install_lock as locks
parent = Path(sys.argv[1])
for descriptor, name in ((8, "component"), (9, "maintenance")):
    fd = os.open(parent / name, os.O_CREAT | os.O_RDWR, 0o600)
    os.dup2(fd, descriptor)
    if fd != descriptor:
        os.close(fd)
locks._open_lock = lambda *a, **k: (8, True)
locks._acquire_maintenance_lease = lambda *a: 9
def check(*args):
    for fd, name in ((8, "maintenance"), (9, "component")):
        assert os.path.samestat(os.fstat(fd), (parent / name).stat())
        assert os.get_inheritable(fd)
locks.os.execv = check
locks._run(parent, ["install.sh", "--all"])
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], cwd=INSTALLER,
                   check=True, timeout=10)

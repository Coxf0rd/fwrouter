"""Publish the selected backend under the installer's exclusive maintenance lease."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib

import backend_packages
import component_bundle
import component_install_lock
import controlled_backend_lifecycle as lifecycle

BACKEND = Path(__file__).resolve().parents[1] / "backend"
CODE_ROOTS = {"pyproject.toml", "fwrouter_api_maintenance.py", "scripts", "fwrouter_api",
              "tests", "README.md", "CONTROL_PLANE_TRANSFER.md", "uv.lock", lifecycle.COMPONENT_FILE}


def _environment(root: Path, destination: Path) -> None:
    """Provision dependencies once. Isolated Python must import the attested tree."""
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    venv = root / ".venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--copies", str(venv)], check=True)
    python = venv / "bin/python"
    if project["dependencies"]:
        subprocess.run([str(python), "-I", "-m", "pip", "install", "--", *project["dependencies"]], check=True)
    site = Path(subprocess.check_output(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
    if not site.resolve().is_relative_to(venv.resolve()):
        raise ValueError("Unexpected environment layout")
    # venv/pip embed the staging prefix in activation and console scripts.
    # Only the final location is usable after the atomic directory rename.
    for path in (venv / "bin").iterdir():
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024:
            data = path.read_bytes()
            if b"\0" not in data and os.fsencode(venv) in data:
                path.write_bytes(data.replace(os.fsencode(venv), os.fsencode(destination / ".venv")))
    (site / "fwrouter.pth").write_text(str(destination) + "\n")
    for command, entry in {"fwrouter": "fwrouter_api.cli:main", "fwrouter-api": "fwrouter_api.main:run"}.items():
        if project["scripts"][command] != entry:
            raise ValueError("Unexpected backend entry point")
        module, function = entry.split(":")
        launcher = venv / "bin" / command
        launcher.write_text(f"#!{destination}/.venv/bin/python -I\nfrom {module} import {function}\n"
                            f"raise SystemExit({function}())\n")
        launcher.chmod(0o755)


def _copy_export(source: Path, destination: Path, manifest: list[dict]) -> None:
    """Copy only attested application files. Never archive local state or credentials."""
    destination.mkdir(mode=0o700)
    for entry in manifest:
        relative = Path(entry["path"])
        if relative.parts[0] not in CODE_ROOTS:
            raise ValueError("Unexpected top-level backend file")
        path = source / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = path.lstat().st_mode
        data = path.read_bytes()
        if lifecycle._sha256(data) != entry["sha256"]:
            raise ValueError("Source changed during backend export")
        target.write_bytes(data)
        target.chmod(0o755 if mode & 0o111 else 0o644)
    if lifecycle._backend_manifest(destination) != manifest:
        raise ValueError("Backend snapshot verification failed")


def _check_export(target: Path, manifest: list[dict]) -> None:
    roots = {Path(row["path"]).parts[0] for row in manifest}
    if not roots <= CODE_ROOTS or not {"fwrouter_api", "pyproject.toml", "scripts"} <= roots:
        raise ValueError("Unsupported application layout")
    info = target.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("Unsafe backend directory")
    files = {row["path"] for row in manifest}
    for name in roots:
        root = target / name
        for path in (root, *root.rglob("*")):
            info = path.lstat()
            cached = path.parent.name == "__pycache__" and path.suffix == ".pyc"
            if (info.st_uid != os.geteuid() or info.st_mode & 0o022 or not (
                    stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (path.relative_to(target).as_posix() in files or cached)))):
                raise ValueError("Unsafe or unmanaged backend package content")
    if not (target / "scripts/bootstrap-state.sh").stat().st_mode & 0o111:
        raise ValueError("Missing executable bootstrap helper")


def _update(target: Path, staged: Path, before: list[dict], after: list[dict], *, transition: bool,
            resuming: bool = False) -> None:
    _check_export(target, before)
    _check_export(staged, after)
    selected = lifecycle._installed_components(staged)
    projects = [tomllib.loads((root / "pyproject.toml").read_text())["project"] for root in (target, staged)]
    if any(projects[0][key] != projects[1][key] for key in ("requires-python", "dependencies", "scripts")):
        raise ValueError("Dependency or entry point changes require a newly provisioned environment")
    old = {entry["path"]: entry["sha256"] for entry in before}
    new = {entry["path"]: entry["sha256"] for entry in after}
    if not transition and old.keys() - new.keys():
        raise ValueError("Unexpected backend files require controlled retirement")
    changed = lifecycle._layout_changes(before, after)
    old_roots = {Path(path).parts[0] for path in old}
    new_roots = {Path(path).parts[0] for path in new}
    for name in new_roots - old_roots:
        if os.path.lexists(target / name):
            raise ValueError("Existing unmanaged path blocks backend transition")
    if transition and not resuming:
        # Keep the exact old code for offline return. A live return still
        # requires the qualified owner, source pins and a lifecycle transfer.
        digest = lifecycle._manifest_digest(before)
        release = lifecycle._layout_archive(target.parent, digest, create=True)
        if not release.exists():
            snapshot = staged.parent / "previous"
            _copy_export(target, snapshot, before)
            component_bundle.finish_bundle(snapshot, release)
        _check_export(release, before)
        if lifecycle._backend_manifest(release) != before:
            raise ValueError("Retained backend release does not match its pin")
    component_bundle.sync_tree(staged)
    if lifecycle._backend_manifest(target) != before:
        raise ValueError("Backend changed before publication")
    exchanged = []
    try:
        # Keep the environment at its original path and publish the selection last.
        for name in changed:
            if name not in old_roots:
                (staged / name).rename(target / name)
            elif name not in new_roots:
                (target / name).rename(staged / name)
            else:
                component_bundle.exchange(staged / name, target / name)
            exchanged.append(name)
            component_bundle.sync_directory(target)
        if (lifecycle._backend_manifest(target) != after
                or lifecycle._installed_components(target) != selected):
            raise ValueError("Installed backend differs from the verified export")
    except BaseException:
        for name in reversed(exchanged):
            if name not in old_roots:
                (target / name).rename(staged / name)
            elif name not in new_roots:
                (staged / name).rename(target / name)
            else:
                component_bundle.exchange(staged / name, target / name)
        component_bundle.sync_directory(target)
        raise


def install(args: argparse.Namespace) -> str:
    target = args.parent / "fwrouter-api"
    component_install_lock.verify_inherited_lock(args.parent, args.fd, maintenance_mode="exclusive")
    live = component_install_lock._uses_host_maintenance_lease(args.parent)
    if args.rollback and (live or args.split or args.bundled or args.wheels or not args.expected):
        raise ValueError("Archived rollback requires an offline target and current manifest pin")
    if args.bundled and (args.split or args.wheels or not args.expected):
        raise ValueError("Bundled return requires the installed manifest pin")
    if (target / ".env").is_symlink() or (target / ".venv").is_symlink():
        raise ValueError("Unsafe local backend environment")
    before = lifecycle._backend_manifest(target) if target.exists() else None
    resuming = args.expected is not None and (not before or lifecycle._manifest_digest(before) != args.expected)
    if resuming:
        if not before or not (args.split or args.rollback or args.bundled):
            raise ValueError("Backend changed since selection")
        # A partial publication can have a new binding and the old marker.
        # Interpret the original selection only from its verified archive.
        original = lifecycle._layout_archive(args.parent, args.expected)
        prior = lifecycle._backend_manifest(original)
        if lifecycle._manifest_digest(prior) != args.expected:
            raise ValueError("Archived backend failed manifest verification")
        _check_export(original, prior)
        current = lifecycle._installed_components(original)
    else:
        current = lifecycle._installed_components(target)
    if current is None and not (args.split or args.rollback):
        raise ValueError("Migration requires explicit split selection")
    runtimes = tuple(sorted(args.runtime)) if args.split else current
    if args.bundled:
        runtimes = None
    if before and current != runtimes and not args.expected:
        raise ValueError("Changing installed adapters requires the current backend digest")
    with tempfile.TemporaryDirectory(dir=args.parent, prefix=".fwrouter-backend-") as work:
        staged = Path(work) / "backend"
        if args.rollback:
            release = lifecycle._layout_archive(args.parent, args.rollback)
            saved = lifecycle._backend_manifest(release)
            if lifecycle._manifest_digest(saved) != args.rollback:
                raise ValueError("Archived backend failed manifest verification")
            _check_export(release, saved)
            _copy_export(release, staged, saved)
        elif args.bundled:
            _copy_export(BACKEND, staged, lifecycle._backend_manifest(BACKEND))
            for script in (staged / "scripts").glob("*.sh"):
                script.chmod(0o755)
        elif runtimes is None:
            raise ValueError("Missing runtime selection")
        elif args.wheels:
            backend_packages.stage_runtime(args.wheels, staged, runtimes=runtimes)
        else:
            staged.mkdir(mode=0o700)
            for relative, data in lifecycle._split_payload(BACKEND, runtimes).items():
                path = staged / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            (staged / "scripts/bootstrap-state.sh").chmod(0o755)
        after = lifecycle._backend_manifest(staged)
        digest = lifecycle._manifest_digest(after)
        transition = args.rollback is not None or current != runtimes
        if resuming and (not transition or not lifecycle._layout_prefix(prior, before, after)):
            raise ValueError("Backend changed since selection")
        if before is None:
            if args.provision:
                if not live:
                    raise ValueError("Environment setup requires the final host path")
                _environment(staged, target)
            component_bundle.finish_bundle(staged, target)
        elif before != after:
            if live:
                checkpoint = lifecycle._read_checkpoint(lifecycle.DEFAULT_STATE_DIR / "pending.json")
                if (checkpoint["status"] != "pending" or checkpoint["backend_manifest"] != after
                        or checkpoint["backend_manifest_sha256"] != digest):
                    raise ValueError("Split update requires the matching controlled lifecycle checkpoint")
            if transition and live:
                history = checkpoint.get("source_transitions") or []
                if not history or history[-1]["from_manifest_sha256"] != args.expected:
                    raise ValueError("Layout transition requires an exact lifecycle source transfer")
            _update(target, staged, before, after, transition=transition, resuming=resuming)
    return digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--check-bundled", action="store_true")
    parser.add_argument("--bundled", action="store_true")
    parser.add_argument("--rollback")
    parser.add_argument("--split", action="store_true")
    parser.add_argument("--runtime", choices=sorted(lifecycle.ADAPTER_FILES), action="append", default=[])
    parser.add_argument("--expected")
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--provision", action="store_true")
    options = parser.parse_args()
    if options.check_bundled:
        if lifecycle._installed_components(options.parent / "fwrouter-api") is not None:
            raise ValueError("Cannot overlay a split backend")
    else:
        print(json.dumps({"backend_manifest_sha256": install(options)}))

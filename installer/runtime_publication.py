"""Install one managed Compose definition without changing containers or generated state."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

import component_bundle
import component_install_lock


RUNTIME_ROOT = Path(__file__).resolve().parents[1] / "runtimes"
BUNDLE_FILES = frozenset({"docker-compose.yml", "README.md"})


def _validate_bundle_directory(path: Path, label: str) -> None:
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}
            or info.st_mode & 0o022):
        raise ValueError(f"Unsafe {label} runtime directory")
    entries = {item.name for item in path.iterdir()}
    if entries != BUNDLE_FILES or any(item.is_symlink() or not item.is_file() for item in path.iterdir()):
        raise ValueError(f"{label.capitalize()} runtime bundle contains unmanaged files")


def _read(path: Path) -> bytes:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid not in {0, os.geteuid()}
            or info.st_mode & 0o022 or not 0 < info.st_size <= 1024 * 1024):
        raise ValueError("Unsafe Compose file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("Compose file changed before opening")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size or info.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
            raise ValueError("Compose file changed while reading")
        return data


def publish(parent: Path, fd: int, name: str, expected: str | None, *, check: bool = False) -> str:
    component_install_lock.verify_inherited_lock(parent, fd, maintenance_mode="shared")
    if name not in {"mihomo", "xray"}:
        raise ValueError("Unknown managed runtime")
    source = RUNTIME_ROOT / name
    _validate_bundle_directory(source, "source")
    target = parent / f"fwrouter-{name}"
    compose = target / "docker-compose.yml"
    data = _read(source / compose.name)
    readme = _read(source / "README.md")
    digest = hashlib.sha256(data).hexdigest()
    if not os.path.lexists(target):
        if expected is not None:
            raise ValueError("No previous Compose definition")
        if check:
            return digest
        with tempfile.TemporaryDirectory(dir=parent, prefix=f".{name}-") as work:
            fresh = Path(work) / name
            fresh.mkdir(mode=0o755)
            (fresh / compose.name).write_bytes(data)
            (fresh / "README.md").write_bytes(readme)
            component_bundle.sync_tree(fresh)
            component_bundle.finish_bundle(fresh, target)
        return digest
    _validate_bundle_directory(target, "installed")
    info = target.lstat()
    previous = _read(compose)
    previous_readme = _read(target / "README.md")
    if expected is not None and hashlib.sha256(previous).hexdigest() != expected:
        raise ValueError("Installed Compose definition does not match the expected digest")
    if previous == data and previous_readme == readme:
        return digest
    if expected is None:
        raise ValueError("Changing an installed Compose definition requires --expected-compose")
    if check:
        return digest
    with tempfile.TemporaryDirectory(dir=parent, prefix=f".{name}-") as work:
        staged = Path(work) / name
        staged.mkdir(mode=stat.S_IMODE(info.st_mode))
        (staged / compose.name).write_bytes(data)
        (staged / "README.md").write_bytes(readme)
        for child in staged.iterdir():
            child.chmod(0o644)
        component_bundle.sync_tree(staged)
        if _read(compose) != previous or _read(target / "README.md") != previous_readme:
            raise ValueError("Installed runtime bundle changed before publication")
        component_bundle.exchange(staged, target)
        try:
            component_bundle.sync_directory(parent)
        except OSError:
            component_bundle.exchange(staged, target)
            component_bundle.sync_directory(parent)
            raise
    return digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--runtime", required=True, choices=["mihomo", "xray"])
    parser.add_argument("--expected")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    print(json.dumps({args.runtime: publish(args.parent, args.fd, args.runtime, args.expected, check=args.check)}))

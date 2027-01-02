"""Retire individual files from an older bundled installation under the installer lock."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat

import component_install_lock
import controlled_backend_lifecycle as lifecycle


def _plan(source: Path, target: Path, inventory: Path):
    seen = set()
    for line in inventory.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, digest = line.partition(" ")
        rel = PurePosixPath(name)
        if (len(rel.parts) < 2 or rel.parts[0] not in {"fwrouter_api", "tests"}
                or rel.as_posix() != name or name in seen
                or any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", part) for part in rel.parts)
                or (digest and not re.fullmatch("[0-9a-f]{64}", digest))
                or (not digest and rel.suffix != ".py")
                or os.path.lexists(source / name)):
            raise ValueError("Invalid or still distributed backend retirement entry")
        seen.add(name)
        path = target / name
        try:
            directory = target
            for part in (".", *rel.parts[:-1]):
                directory = directory / part
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o022):
                    raise ValueError("Unsafe backend retirement directory")
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise ValueError("Unsafe backend retirement file")
        if digest:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                if (not os.path.samestat(info, os.fstat(stream.fileno()))
                        or hashlib.file_digest(stream, "sha256").hexdigest() != digest):
                    raise ValueError(f"Retired file differs from its packaged version: {name}")
        yield path, info


def retire(parent: Path, fd: int, *, check: bool) -> None:
    component_install_lock.verify_inherited_lock(parent, fd, maintenance_mode="exclusive")
    if lifecycle._installed_components(parent / "fwrouter-api") is not None:
        raise ValueError("Cannot overlay a split backend")
    installer = Path(__file__).resolve().parent
    plan = list(_plan(installer.parent / "backend", parent / "fwrouter-api",
                      installer / "obsolete-backend-paths.txt"))
    if check:
        return
    for path, before in plan:
        current = path.lstat()
        if not os.path.samestat(before, current) or current.st_ctime_ns != before.st_ctime_ns:
            raise ValueError("Retired backend file changed before cleanup")
        path.unlink()
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    retire(args.parent, args.fd, check=args.check)

"""Publish the optional fw-metrics build context and host tools without activation."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import component_bundle
import component_install_lock
import ui_publication as publication
from runtime_publication import _read as read_source_file


ROOT = Path(__file__).resolve().parents[1]
APP = Path("integrations/fw-metrics")
SDK = Path("backend/fwrouter_api/adapters")
REQUIRED = {
    SDK: {"dns_events_contract.py", "metrics_contract.py"},
    APP: {"app.py", "sampler.py", "client_metrics.py", "observations.py", "periods.py",
          "docker-compose.yaml", "Dockerfile", "Dockerfile.dockerignore"},
    APP / "dns_inputs": {"__init__.py", "dnsmasq_journal.py"},
    APP / "host": {"publish.py", "counters.py", "domains.py", "migrate.py",
                   "fw-metrics-publish.service", "fw-metrics-publish.timer"},
}
EXTENSIONS = {APP / "dns_inputs": {".py"}, APP / "host": {".py", ".service", ".timer"}}


def _source() -> dict[Path, bytes]:
    files = {}
    total = 0
    for folder, required in REQUIRED.items():
        source = ROOT / folder
        publication._validate_ancestors(source, os.geteuid())
        names = set(required)
        if folder in EXTENSIONS:
            names.update(p.name for p in source.iterdir()
                         if p.suffix in EXTENSIONS[folder] and not p.name.startswith("."))
        if len(names) > 128:
            raise ValueError("Too many fw-metrics extension files")
        for name in sorted(names):
            data = read_source_file(source / name)
            total += len(data)
            if total > 16 * 1024 * 1024:
                raise ValueError("fw-metrics bundle exceeds 16 MiB")
            files[folder / name] = data
    return files


def _stage(staged: Path) -> str:
    files = _source()
    for name, data in files.items():
        target = staged / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o644)
    for directory, _, _ in os.walk(staged):
        os.chmod(directory, 0o755)
    # A previous release must select its own retained image even if a newer
    # context has been built in the same Compose project.
    source_digest, _ = publication._walk_tree(staged, owner_uid=os.geteuid())
    compose = staged / APP / "docker-compose.yaml"
    template = compose.read_text()
    marker = "    image: fw-metrics:dev\n"
    if template.count(marker) != 1:
        raise ValueError("Missing fw-metrics image template")
    compose.write_text(template.replace(marker, f"    image: fw-metrics:source-{source_digest}\n"))
    digest, _ = publication._walk_tree(staged, owner_uid=os.geteuid())
    if _source() != files:
        raise ValueError("fw-metrics source changed during packaging")
    return digest


def _current(target: Path, releases: Path) -> str | None:
    uid = os.geteuid()
    current = publication._managed_release(target, releases, uid)
    if current is None:
        if target.exists():
            raise ValueError("Unmanaged fw-metrics installation")
        return None
    digest, _ = publication._walk_tree(current, owner_uid=uid)
    if target.lstat().st_uid != uid or current.name != f"release-{digest}":
        raise ValueError("Installed fw-metrics bundle changed")
    return digest


def publish(parent: Path, fd: int, expected: str | None, release: str | None, rollback: str | None) -> str:
    component_install_lock.verify_inherited_lock(parent, fd, maintenance_mode="shared")
    for value in (expected, release, rollback):
        if value is not None and not re.fullmatch("[a-f0-9]{64}", value):
            raise ValueError("Expected a complete lowercase SHA-256 digest")
    if rollback and (release or not expected):
        raise ValueError("Rollback requires the installed digest and one retained release")
    target = parent / "fw-metrics"
    releases = parent / ".fw-metrics-releases"
    current = _current(target, releases)
    if expected is not None and current != expected:
        # A retry may follow the atomic pointer switch but precede its acknowledgement.
        # Require both exact releases. An unpinned update still fails closed.
        if current is None or current != (rollback or release):
            raise ValueError("Installed fw-metrics bundle differs from --expected-bundle")
        previous = releases / f"release-{expected}"
        if publication._walk_tree(previous, owner_uid=os.geteuid())[0] != expected:
            raise ValueError("Previous fw-metrics release failed verification")

    with tempfile.TemporaryDirectory(dir=parent, prefix=".fw-metrics-") as work:
        staged = Path(work) / "bundle"
        digest = rollback or _stage(staged)
        if release is not None and digest != release:
            raise ValueError("Candidate differs from --metrics-release")
        if digest == current:
            if _current(target, releases) != current:
                raise ValueError("Installed fw-metrics changed during verification")
            component_bundle.sync_directory(parent)
            return digest
        if current is not None and expected is None:
            raise ValueError("Changing fw-metrics requires --expected-bundle")
        if not releases.exists():
            releases.mkdir(mode=0o755)
            releases.chmod(0o755)
        info = releases.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("Unsafe fw-metrics releases directory")
        destination = releases / f"release-{digest}"
        if not rollback and not destination.exists():
            component_bundle.finish_bundle(staged, destination)
        # Revalidate the retained tree itself, independently of today's extension set.
        if publication._walk_tree(destination, owner_uid=os.geteuid())[0] != digest:
            raise ValueError("Stored fw-metrics release failed verification")
        if _current(target, releases) != current:
            raise ValueError("Installed fw-metrics changed during publication")
        relative = Path(releases.name) / destination.name
        if current is None:
            target.symlink_to(relative)
        else:
            pointer = Path(work) / "next"
            pointer.symlink_to(relative)
            os.replace(pointer, target)
        component_bundle.sync_directory(parent)
        return digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--digest", action="store_true")
    parser.add_argument("--parent", type=Path)
    parser.add_argument("--fd", type=int)
    parser.add_argument("--expected")
    parser.add_argument("--release")
    parser.add_argument("--rollback")
    args = parser.parse_args()
    if args.digest:
        with tempfile.TemporaryDirectory() as work:
            print(_stage(Path(work) / "bundle"))
    elif args.parent is not None and args.fd is not None:
        print(json.dumps({"bundle_sha256": publish(args.parent, args.fd, args.expected,
                                                    args.release, args.rollback)}))
    else:
        parser.error("Use --digest or run through install.sh")

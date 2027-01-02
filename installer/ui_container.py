"""Build a static-only, versioned Compose bundle from a reviewed UI release.

The offline packaging command does not switch releases. The installer may
publish a release under its lock. Neither operation runs Docker or prunes bundles.
Always use a new directory. No dependency on a live Docker daemon or API.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import tempfile

import component_install_lock
import ui_publication as publication
from component_bundle import finish_bundle


COMPONENT = Path(__file__).resolve().parents[1] / "integrations/ui-container"
STATIC_ENTRIES = {"index.html", "static"}
ASSET_TYPES = {".css", ".js", ".svg", ".png", ".woff2", ".txt"}


def _copy_client(source: Path, destination: Path, *, owner: int) -> None:
    _, records = publication._walk_tree(
        source, owner_uid=owner, copy_to=destination, require_index=True, root_entries=STATIC_ENTRIES,
    )
    if not any(path.startswith("static/") and kind != "directory" for path, _, _, kind in records):
        raise publication.PublicationError("Missing UI resources")
    for path, _, _, kind in records:
        if path in {"./", "index.html"}:
            continue
        if (not path.startswith("static/") or any(part.startswith(".") for part in Path(path).parts)
                or (kind != "directory" and Path(path).suffix not in ASSET_TYPES)):
            raise publication.PublicationError("Unexpected static asset")


def stage_bundle(source: Path, destination: Path, *, expected_release: str) -> dict[str, str]:
    """Bind both clients to one trusted publication digest, with independent storage."""
    if not re.fullmatch(r"[a-f0-9]{64}", expected_release):
        raise publication.PublicationError("Expected the approved UI release digest")
    source = source.absolute()
    destination = destination.absolute()
    uid = os.geteuid()
    publication._validate_ancestors(source.parent, uid)
    publication._validate_ancestors(destination.parent, uid)
    if destination.exists() or destination.is_symlink() or destination.is_relative_to(source.parent):
        raise publication.PublicationError("Use a new bundle directory outside the source tree")
    owner = source.lstat().st_uid
    if owner not in {0, uid}:
        raise publication.PublicationError("Invalid UI source owner")
    before, _ = publication._source_tree(source, owner_uid=owner)
    if before != expected_release:
        raise publication.PublicationError("UI release digest mismatch")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ui-bundle-") as work:
        staging = Path(work) / "bundle"
        staging.mkdir(mode=0o700)
        html = staging / "html"
        _copy_client(source, html, owner=owner)
        _copy_client(source.parent / "dev-ui", html / "ui-next", owner=owner)
        after, records = publication._source_tree(source, owner_uid=owner)
        _, copied = publication._walk_tree(html, owner_uid=uid, require_index=True)
        allowed = [
            record for record in records
            if record[0] in {"./", "index.html", "ui-next/", "ui-next/index.html"}
            or record[0].startswith(("static/", "ui-next/static/"))
        ]
        if after != before or allowed != copied:
            raise publication.PublicationError("UI changed during packaging")

        compose = (COMPONENT / "compose.yaml").read_text(encoding="utf-8")
        if compose.count("source: /opt/fwrouter-ui\n") != 1:
            raise publication.PublicationError("Unknown UI volume configuration")
        compose = compose.replace("source: /opt/fwrouter-ui\n", "source: ./html\n")
        (staging / "compose.yaml").write_text(compose, encoding="utf-8")
        (staging / "nginx.conf").write_bytes((COMPONENT / "nginx.conf").read_bytes())
        for name in ("nginx.conf", "compose.yaml"):
            (staging / name).chmod(0o644)
        staging.chmod(0o755)
        digest, _ = publication._walk_tree(staging, owner_uid=uid)
        try:
            finish_bundle(staging, destination)
        except (OSError, ValueError) as exc:
            raise publication.PublicationError("Cannot publish a fresh UI bundle") from exc
    return {"release_sha256": expected_release, "bundle_sha256": digest}


def _current(target: Path, releases: Path) -> str | None:
    owner = os.geteuid()
    current = publication._managed_release(target, releases, owner)
    if current is None:
        if target.exists():
            raise publication.PublicationError("Refusing to overwrite an unmanaged UI container")
        return None
    digest, _ = publication._walk_tree(current, owner_uid=owner)
    if current.name != f"release-{digest}":
        raise publication.PublicationError("Installed UI container has changed")
    return digest


def install_bundle(parent: Path, fd: int, release: str, expected: str | None) -> dict[str, str]:
    """Publish a new Compose project, retaining old bind mounts for running clients."""
    component_install_lock.verify_inherited_lock(parent, fd, maintenance_mode="shared")
    target = parent / "fwrouter-ui-container"
    releases = parent / ".fwrouter-ui-container-releases"
    if _current(target, releases) != expected:
        raise publication.PublicationError("Installed bundle does not match the expected release")
    with tempfile.TemporaryDirectory(dir=parent, prefix=".ui-container-") as work:
        staged = Path(work) / "bundle"
        result = stage_bundle(COMPONENT.parents[1] / "ui", staged, expected_release=release)
        digest = result["bundle_sha256"]
        if digest == expected:
            return result
        releases.mkdir(mode=0o755, exist_ok=True)
        publication._check_mode(str(releases), releases.lstat(), os.geteuid(), "UI container releases")
        if releases.is_symlink() or not releases.is_dir():
            raise publication.PublicationError("Unsafe UI container release directory")
        destination = releases / f"release-{digest}"
        if not destination.exists():
            finish_bundle(staged, destination)
        if publication._walk_tree(destination, owner_uid=os.geteuid())[0] != digest:
            raise publication.PublicationError("UI container release failed verification")
        if _current(target, releases) != expected:
            raise publication.PublicationError("UI container changed before publication")
        pointer = Path(work) / "next"
        pointer.symlink_to(f"{releases.name}/{destination.name}")
        os.replace(pointer, target)
        publication._fsync_dir(parent)
        return result


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["--install"]:
        install_parser = argparse.ArgumentParser()
        install_parser.add_argument("--parent", type=Path, required=True)
        install_parser.add_argument("--fd", type=int, required=True)
        install_parser.add_argument("--release", required=True)
        install_parser.add_argument("--expected")
        args = install_parser.parse_args(sys.argv[2:])
        print(json.dumps(install_bundle(args.parent, args.fd, args.release, args.expected)))
        raise SystemExit(0)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Reviewed source UI directory with sibling dev-ui")
    parser.add_argument("destination", type=Path, help="New directory for an independent Compose project")
    parser.add_argument("--expected-release", required=True, help="Approved combined publication SHA-256")
    options = parser.parse_args()
    print(json.dumps(stage_bundle(options.source, options.destination, expected_release=options.expected_release)))

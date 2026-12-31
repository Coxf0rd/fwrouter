from __future__ import annotations

import hashlib
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_publication


def _write_runtime(root: Path, name: str, compose: str, readme: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    source = root / name
    source.mkdir()
    (source / "docker-compose.yml").write_text(compose, encoding="utf-8")
    (source / "README.md").write_text(readme, encoding="utf-8")
    return source


def test_runtime_update_atomically_replaces_compose_and_readme(monkeypatch, tmp_path: Path) -> None:
    source_root = tmp_path / "runtimes"
    _write_runtime(source_root, "xray", "image: v2\\n", "runtime docs v2\\n")
    monkeypatch.setattr(runtime_publication, "RUNTIME_ROOT", source_root)
    monkeypatch.setattr(runtime_publication.component_install_lock, "verify_inherited_lock", lambda *a, **k: None)

    parent = tmp_path / "opt"
    parent.mkdir()
    first = runtime_publication.publish(parent, 9, "xray", None)
    assert first == hashlib.sha256(b"image: v2\\n").hexdigest()
    target = parent / "fwrouter-xray"
    assert (target / "README.md").read_text() == "runtime docs v2\\n"

    (source_root / "xray/docker-compose.yml").write_text("image: v3\\n", encoding="utf-8")
    (source_root / "xray/README.md").write_text("runtime docs v3\\n", encoding="utf-8")
    second = runtime_publication.publish(parent, 9, "xray", first)

    assert second == hashlib.sha256(b"image: v3\\n").hexdigest()
    assert (target / "docker-compose.yml").read_text() == "image: v3\\n"
    assert (target / "README.md").read_text() == "runtime docs v3\\n"


def test_runtime_update_rejects_unmanaged_bundle_entries(monkeypatch, tmp_path: Path) -> None:
    source_root = tmp_path / "runtimes"
    _write_runtime(source_root, "mihomo", "image: v1\\n", "runtime docs v1\\n")
    monkeypatch.setattr(runtime_publication, "RUNTIME_ROOT", source_root)
    monkeypatch.setattr(runtime_publication.component_install_lock, "verify_inherited_lock", lambda *a, **k: None)

    parent = tmp_path / "opt"
    parent.mkdir()
    digest = runtime_publication.publish(parent, 9, "mihomo", None)
    (parent / "fwrouter-mihomo/operator-note").write_text("keep me\\n", encoding="utf-8")
    (source_root / "mihomo/docker-compose.yml").write_text("image: v2\\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unmanaged"):
        runtime_publication.publish(parent, 9, "mihomo", digest)

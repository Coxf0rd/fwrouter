from __future__ import annotations

import json
from pathlib import Path

import pytest

from fwrouter_api.core import private


def _write_root(root: Path, manifest: dict, *, source: str = "VALUE = {\"ready\": True}\n") -> None:
    (root / "adapters" / "sample").mkdir(parents=True)
    (root / "adapters" / "sample" / "__init__.py").write_text(source, encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    root.chmod(0o700)


def test_private_loader_requires_explicit_manifest_and_loads_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "private"
    _write_root(
        root,
        {"version": 1, "adapters": [
            {"family": "demo", "adapter_id": "sample", "module": "sample", "export": "VALUE"},
        ]},
        source="from .helper import VALUE\n",
    )
    (root / "adapters" / "sample" / "helper.py").write_text("VALUE = {'ready': True}\n", encoding="utf-8")
    monkeypatch.setenv("FWROUTER_PRIVATE_DIR", str(root))
    private.reset_private_cache()

    assert private.load_family("demo") == ({"ready": True},)
    assert private.load_entry("demo", "sample") == {"ready": True}
    assert private.load_family("missing") == ()


def test_private_loader_reads_settings_without_importing_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "private"
    _write_root(root, {"version": 1, "adapters": []})
    (root / "settings.json").write_text('{"site.mode": "local"}', encoding="utf-8")
    monkeypatch.setenv("FWROUTER_PRIVATE_DIR", str(root))
    private.reset_private_cache()

    assert private.setting("site.mode") == "local"
    assert private.setting("missing", "fallback") == "fallback"


def test_private_loader_rejects_duplicate_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "private"
    _write_root(
        root,
        {"version": 1, "adapters": [
            {"family": "demo", "adapter_id": "sample", "module": "sample", "export": "VALUE"},
            {"family": "demo", "adapter_id": "sample", "module": "sample", "export": "VALUE"},
        ]},
    )
    monkeypatch.setenv("FWROUTER_PRIVATE_DIR", str(root))
    private.reset_private_cache()

    with pytest.raises(private.PrivateAdapterError, match="PRIVATE_ADAPTER_DUPLICATE"):
        private.load_family("demo")


def test_private_loader_has_no_default_root_when_manifest_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FWROUTER_PRIVATE_DIR", raising=False)
    monkeypatch.setattr(private, "_repository_private_root", lambda: tmp_path / "private")
    (tmp_path / "private").mkdir()
    private.reset_private_cache()

    assert private.private_root() is None
    assert private.load_family("demo") == ()

"""Safe loader for explicitly registered, installation-local adapters.

Private adapters are opt-in through a local manifest. The loader never scans a
directory for Python files and never changes the public adapter SDK.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
from types import ModuleType
from typing import Any

from fwrouter_api.adapters.registry import CONTRACT_VERSION

PRIVATE_MANIFEST_VERSION = CONTRACT_VERSION
_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_SETTINGS_BYTES = 256 * 1024
_MAX_MODULE_BYTES = 4 * 1024 * 1024
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_MODULE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}", re.IGNORECASE)


class PrivateAdapterError(ValueError):
    """Fixed-code error raised for an invalid local extension."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _safe_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_uid in {0, os.geteuid()}
        and not info.st_mode & 0o022
    )


def _safe_file(path: Path, limit: int) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid in {0, os.geteuid()}
        and not info.st_mode & 0o022
        and 0 < info.st_size <= limit
    )


def _repository_private_root() -> Path:
    return Path(__file__).resolve().parents[3] / ".private"


def private_root() -> Path | None:
    """Return the explicitly selected private root, if one is available."""
    configured = os.environ.get("FWROUTER_PRIVATE_DIR")
    if configured is not None:
        path = Path(configured).expanduser()
        if not path.is_absolute() or not _safe_dir(path):
            raise PrivateAdapterError("PRIVATE_ROOT_INVALID")
        return path
    for candidate in (Path("/etc/fwrouter/private"), _repository_private_root()):
        if _safe_dir(candidate) and _safe_file(candidate / "manifest.json", _MAX_MANIFEST_BYTES):
            return candidate
    return None


def _read_json(path: Path, limit: int, code: str) -> Any:
    if not _safe_file(path, limit):
        raise PrivateAdapterError(code)
    try:
        raw = path.read_bytes()
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise PrivateAdapterError(code) from None
    return value


def _token(value: object, code: str) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise PrivateAdapterError(code)
    return value


def _module_path(root: Path, name: str) -> tuple[Path, bool]:
    if not isinstance(name, str) or not _MODULE.fullmatch(name):
        raise PrivateAdapterError("PRIVATE_MODULE_INVALID")
    relative = Path(*name.split("."))
    adapters_root = root / "adapters"
    if not _safe_dir(adapters_root):
        raise PrivateAdapterError("PRIVATE_MODULE_INVALID")
    parent = adapters_root
    for part in relative.parts[:-1]:
        parent = parent / part
        if not _safe_dir(parent):
            raise PrivateAdapterError("PRIVATE_MODULE_INVALID")
    package = adapters_root / relative
    package_init = package / "__init__.py"
    module = package.with_suffix(".py")
    if _safe_file(package_init, _MAX_MODULE_BYTES):
        return package_init, True
    if _safe_file(module, _MAX_MODULE_BYTES):
        return module, False
    raise PrivateAdapterError("PRIVATE_MODULE_INVALID")


def _manifest(root: Path) -> tuple[dict[str, Any], ...]:
    value = _read_json(root / "manifest.json", _MAX_MANIFEST_BYTES, "PRIVATE_MANIFEST_INVALID")
    if not isinstance(value, dict) or set(value) != {"version", "adapters"}:
        raise PrivateAdapterError("PRIVATE_MANIFEST_INVALID")
    if value["version"] != PRIVATE_MANIFEST_VERSION or not isinstance(value["adapters"], list):
        raise PrivateAdapterError("PRIVATE_MANIFEST_VERSION")
    entries: list[dict[str, Any]] = []
    identities: set[tuple[str, str]] = set()
    for item in value["adapters"]:
        if not isinstance(item, dict) or set(item) != {"family", "adapter_id", "module", "export"}:
            raise PrivateAdapterError("PRIVATE_MANIFEST_INVALID")
        family = _token(item["family"], "PRIVATE_FAMILY_INVALID")
        adapter_id = _token(item["adapter_id"], "PRIVATE_ADAPTER_ID_INVALID")
        module = item["module"]
        export = item["export"]
        if not isinstance(export, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", export):
            raise PrivateAdapterError("PRIVATE_EXPORT_INVALID")
        _module_path(root, module)
        identity = (family, adapter_id)
        if identity in identities:
            raise PrivateAdapterError("PRIVATE_ADAPTER_DUPLICATE")
        identities.add(identity)
        entries.append({"family": family, "adapter_id": adapter_id, "module": module, "export": export})
    return tuple(entries)


def _load_module(root: Path, module_name: str, family: str, adapter_id: str) -> ModuleType:
    path, package = _module_path(root, module_name)
    digest = hashlib.sha256(f"{root}:{module_name}:{family}:{adapter_id}".encode()).hexdigest()[:20]
    base_name = f"_fwrouter_private_{digest}"
    parts = module_name.split(".")
    if len(parts) > 1:
        if base_name not in sys.modules:
            root_package = ModuleType(base_name)
            root_package.__package__ = base_name
            root_package.__path__ = [str(root / "adapters")]
            sys.modules[base_name] = root_package
        parent_name = base_name
        parent_path = root / "adapters"
        for part in parts[:-1]:
            parent_path = parent_path / part
            parent_name = f"{parent_name}.{part}"
            if parent_name not in sys.modules:
                parent = ModuleType(parent_name)
                parent.__package__ = parent_name
                parent.__path__ = [str(parent_path)]
                sys.modules[parent_name] = parent
        name = f"{base_name}.{module_name}"
    else:
        name = base_name
    kwargs: dict[str, Any] = {"submodule_search_locations": [str(path.parent)]} if package else {}
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    if spec is None or spec.loader is None:
        raise PrivateAdapterError("PRIVATE_MODULE_INVALID")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise PrivateAdapterError("PRIVATE_MODULE_LOAD_FAILED") from None
    return module


@lru_cache(maxsize=1)
def _loaded_entries(root_string: str) -> dict[tuple[str, str], tuple[Any, ...]]:
    root = Path(root_string)
    result: dict[tuple[str, str], tuple[Any, ...]] = {}
    for item in _manifest(root):
        module = _load_module(root, item["module"], item["family"], item["adapter_id"])
        if not hasattr(module, item["export"]):
            raise PrivateAdapterError("PRIVATE_EXPORT_MISSING")
        value = getattr(module, item["export"])
        values = value if isinstance(value, (tuple, list)) else (value,)
        result[(item["family"], item["adapter_id"])] = tuple(values)
    return result


@lru_cache(maxsize=1)
def _loaded_families(root_string: str) -> dict[str, tuple[Any, ...]]:
    result: dict[str, list[Any]] = {}
    for (family, _adapter_id), values in _loaded_entries(root_string).items():
        result.setdefault(family, []).extend(values)
    return {family: tuple(values) for family, values in result.items()}


def reset_private_cache() -> None:
    _loaded_entries.cache_clear()
    _loaded_families.cache_clear()
    _settings.cache_clear()


def load_family(family: str) -> tuple[Any, ...]:
    """Load explicitly registered values for one adapter family."""
    _token(family, "PRIVATE_FAMILY_INVALID")
    root = private_root()
    if root is None:
        return ()
    return _loaded_families(str(root)).get(family, ())


def load_entry(family: str, adapter_id: str, default: Any = None) -> Any:
    """Load one explicit export for a compatibility facade or a factory."""
    _token(family, "PRIVATE_FAMILY_INVALID")
    _token(adapter_id, "PRIVATE_ADAPTER_ID_INVALID")
    root = private_root()
    if root is None:
        return default
    values = _loaded_entries(str(root)).get((family, adapter_id))
    if values is None:
        return default
    return values[0] if len(values) == 1 else values


@lru_cache(maxsize=1)
def _settings(root_string: str) -> dict[str, Any]:
    value = _read_json(Path(root_string) / "settings.json", _MAX_SETTINGS_BYTES, "PRIVATE_SETTINGS_INVALID")
    if not isinstance(value, dict):
        raise PrivateAdapterError("PRIVATE_SETTINGS_INVALID")
    return value


def setting(name: str, default: Any = None) -> Any:
    """Read one explicitly named private setting without importing code."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", name):
        raise PrivateAdapterError("PRIVATE_SETTING_INVALID")
    root = private_root()
    if root is None or not (root / "settings.json").exists():
        return default
    return _settings(str(root)).get(name, default)

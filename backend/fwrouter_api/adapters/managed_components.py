"""Fixed, reviewed backend components. No user paths or dynamic plugin imports."""
import hashlib
import json
from pathlib import Path


# The split build replaces this constant. No optional sidecar can enable a fallback.
_EXPECTED: dict[str, str] | None = None


def installed_runtimes() -> tuple[str, ...] | None:
    """Only an explicit canonical host record can narrow a native proof."""
    root = Path(__file__).parents[2]
    record = root / "fwrouter-components.json"
    try:
        info = record.lstat()
    except FileNotFoundError:
        return None
    if (_EXPECTED is None or record.is_symlink() or not record.is_file()
            or info.st_size > 256 or info.st_nlink != 1 or info.st_mode & 0o022):
        raise ValueError("Invalid host component record")
    data = record.read_bytes()
    for names in ((), ("xray",), ("mihomo",), ("mihomo", "xray")):
        if data == json.dumps({"runtimes": names, "schema": 1}, separators=(",", ":")).encode() + b"\n":
            for name, filename in (("xray", "xray_real.py"), ("mihomo", "mihomo_http.py")):
                path = Path(__file__).with_name(filename)
                if (path.is_symlink() or path.exists() != (name in names)
                        or (name in names and (not path.is_file()
                            or hashlib.sha256(path.read_bytes()).hexdigest() != _EXPECTED.get(filename)))):
                    raise ValueError("Host runtime inventory changed")
            return names
    raise ValueError("Invalid host component record")


def _shipped(filename: str) -> bool:
    path = Path(__file__).with_name(filename)
    if not path.is_file() or path.is_symlink():
        return False
    # The bundled source tree ships both implementations. Split Core pins the
    # exact reviewed source bytes so a stale optional wheel cannot be activated.
    if _EXPECTED is None:
        return True
    try:
        names = installed_runtimes()
        if names is not None:
            return {"mihomo_http.py": "mihomo", "xray_real.py": "xray"}[filename] in names
        return _EXPECTED.get(filename) == hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return False


MIHOMO_AVAILABLE = _shipped("mihomo_http.py")
XRAY_AVAILABLE = _shipped("xray_real.py")


def managed_component_available(module: str) -> bool:
    if module == "vpn":
        return MIHOMO_AVAILABLE
    if module == "xray":
        return XRAY_AVAILABLE
    return True

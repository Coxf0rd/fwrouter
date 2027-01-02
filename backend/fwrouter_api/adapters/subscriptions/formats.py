"""Built-in detectors. Never expose raw payloads in format diagnostics."""
from __future__ import annotations

import base64
import json
import re
from typing import Any

import yaml


URI_SCHEME_RE = re.compile(
    r"^[a-zA-Z][a-zA-Z0-9+.-]*://",
    re.IGNORECASE,
)
PLACEHOLDER_MARKERS = (
    "unsupported app",
    "unsupported client",
    "not supported",
    "не поддерживается",
    "передачу hwid",
    "enable hwid",
    "hwid",
)


def _non_empty_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _looks_like_placeholder(text: str, *, names: list[str] | None = None) -> bool:
    haystack = text.lower()
    if any(marker in haystack for marker in PLACEHOLDER_MARKERS):
        return True
    if names:
        joined = "\n".join(names).lower()
        if any(marker in joined for marker in PLACEHOLDER_MARKERS):
            return True
    return False


def _decode_base64_subscription(text: str) -> str | None:
    compact = "".join(text.strip().split())
    if not compact:
        return None
    try:
        decoded = base64.b64decode(
            compact + "=" * (-len(compact) % 4),
            validate=False,
        )
        decoded_text = decoded.decode("utf-8", errors="replace")
    except Exception:
        return None
    lines = _non_empty_lines(decoded_text)
    if any(URI_SCHEME_RE.match(line) for line in lines):
        return decoded_text
    return None


def _json_profile_entry_count(payload: Any) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        outbounds = payload.get("outbounds")
        if isinstance(outbounds, list):
            return len(outbounds)
    return 1


def wireguard(text: str) -> tuple[int, bool] | None:
    normalized = text.strip().lower()
    if normalized.startswith("[interface]") and "[peer]" in normalized:
        return 1, _looks_like_placeholder(text)
    return None


def clash(text: str) -> tuple[int, bool] | None:
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("proxies"), list):
        return None
    proxies = data["proxies"]
    names = [str(proxy.get("name") or "") for proxy in proxies if isinstance(proxy, dict)]
    return len(proxies), _looks_like_placeholder(text, names=names)


def uri_lines(text: str) -> tuple[int, bool] | None:
    lines = _non_empty_lines(text)
    if any(URI_SCHEME_RE.match(line) for line in lines):
        return len(lines), _looks_like_placeholder(text)
    return None


def encoded(text: str) -> tuple[int, bool] | None:
    decoded = _decode_base64_subscription(text)
    if decoded is None:
        return None
    return len(_non_empty_lines(decoded)), _looks_like_placeholder(decoded)


def json_profile(text: str) -> tuple[int, bool] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if data is None:
        return None
    return _json_profile_entry_count(data), _looks_like_placeholder(text)

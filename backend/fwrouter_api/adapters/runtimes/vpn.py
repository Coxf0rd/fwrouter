"""Shipped VPN bindings. Importing the catalog must not probe an owner."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .base import RUNTIME_ID_MIHOMO, SelectorEvidence

# Historical native collector keys accepted when the caller omits subject/path.
GLOBAL_COUNTER_DEFAULTS = {f"{RUNTIME_ID_MIHOMO}:global": ("fwrouter:global", "vpn")}


def _config_digest() -> str | None:
    from fwrouter_api.services.mihomo_config_paths import _resolved_base_config_path

    path = Path(_resolved_base_config_path())
    try:
        if path.is_file():
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
    return None


def _fixed_incarnation() -> str | None:
    from fwrouter_api.services.mihomo_runtime import get_mihomo_runtime_incarnation

    return get_mihomo_runtime_incarnation(timeout_seconds=5.0)


def _fixed_target(routing: dict[str, Any], *, require_selected: bool = False) -> dict[str, Any]:
    from fwrouter_api.services.mihomo_config_status import mihomo_runtime_fixed_target_materialized

    return mihomo_runtime_fixed_target_materialized(routing, require_selected=require_selected)


MIHOMO_EVIDENCE = SelectorEvidence(
    config_digest=_config_digest,
    require_incarnation=True,
    fixed_incarnation=_fixed_incarnation,
    fixed_target=_fixed_target,
)


def managed_controller(**kwargs: Any) -> Any:
    from fwrouter_api.services.vpn_runtime_control import MihomoVpnRuntimeController

    return MihomoVpnRuntimeController(**kwargs)


def external_controller(**kwargs: Any) -> Any:
    from fwrouter_api.services.vpn_runtime_control import ExternalVpnRuntimeController

    return ExternalVpnRuntimeController(**kwargs)

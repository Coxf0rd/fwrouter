"""A detector returns a count and placeholder flag, or None for a different format."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest

if TYPE_CHECKING:
    from ..subscription import SubscriptionRefreshResult


@dataclass(frozen=True)
class SubscriptionFormat:
    adapter_id: str
    detect: Callable[[str], tuple[int, bool] | None]
    read: Callable[[str, dict[str, Any]], SubscriptionRefreshResult]
    rank: int
    # Retain the published diagnostics of older clients. Actual support is
    # determined by parsing a candidate before selecting it.
    legacy_parseable: bool = True
    contract_version: int = CONTRACT_VERSION

    def manifest(self) -> AdapterManifest:
        if not callable(self.detect) or not callable(self.read):
            raise AdapterContractError("ADAPTER_HOOK_INVALID")
        if (type(self.rank) is not int or type(self.legacy_parseable) is not bool
                or self.adapter_id in ("unsupported", "empty")):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        return AdapterManifest("subscription", self.adapter_id, required=frozenset({"parse"}),
                               contract_version=self.contract_version)

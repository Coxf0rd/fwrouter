"""Trusted source hooks. Fetch returns one source, version may decline a cheap lookup."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import TYPE_CHECKING, Any, Callable

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry

if TYPE_CHECKING:
    from ..rules_sources import RulesSourceAdapter


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class RulesSourcePayload:
    values: list[str] = field(default_factory=list)
    source_urls: list[str] = field(default_factory=list)
    version_name: str | None = None
    fetch_metadata: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RulesSourceFetchError(Exception):
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class RuleSource:
    adapter_id: str
    schemes: tuple[str, ...]
    fetch: Callable[[RulesSourceAdapter, str, str], RulesSourcePayload]
    version: Callable[[RulesSourceAdapter, str, str], RulesSourcePayload | None] | None = None
    contract_version: int = CONTRACT_VERSION

    explicit_paths: Callable[[str], list[str]] | None = None
    source_kind: str | None = None
    missing_paths_reason: str = "path_unresolved"

    def manifest(self) -> AdapterManifest:
        if not callable(self.fetch) or (self.version is not None and not callable(self.version)):
            raise AdapterContractError("ADAPTER_HOOK_INVALID")
        if self.explicit_paths is not None and not callable(self.explicit_paths):
            raise AdapterContractError("ADAPTER_HOOK_INVALID")
        optional = frozenset(key for key in ("version", "explicit_paths") if getattr(self, key) is not None)
        return AdapterManifest("rules.source", self.adapter_id, frozenset({"fetch"}), optional, self.contract_version)


class RuleSources:
    def __init__(self, sources: tuple[RuleSource, ...]):
        if not isinstance(sources, tuple) or not all(isinstance(item, RuleSource) for item in sources):
            raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
        self.registry = AdapterRegistry(item.manifest() for item in sources)
        self._by_scheme: dict[str, RuleSource] = {}
        for item in sources:
            if not isinstance(item.schemes, tuple) or not item.schemes:
                raise AdapterContractError("RULES_SOURCE_SCHEME_INVALID")
            for scheme in item.schemes:
                if not isinstance(scheme, str) or not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme):
                    raise AdapterContractError("RULES_SOURCE_SCHEME_INVALID")
                if scheme in self._by_scheme:
                    raise AdapterContractError("RULES_SOURCE_SCHEME_DUPLICATE")
                self._by_scheme[scheme] = item

    def select(self, url: str) -> RuleSource:
        scheme, separator, _ = url.partition(":")
        if not separator or scheme.lower() not in self._by_scheme:
            raise RulesSourceFetchError("RULES_SOURCE_UNSUPPORTED", "Unsupported rules source scheme.")
        return self._by_scheme[scheme.lower()]

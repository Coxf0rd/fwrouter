"""Versioned, data-only adapter SDK. No imports from Core, plugin loading or I/O.

Families own their formats and implementations. A manifest records mandatory
operations for that profile and the optional operations this implementation
actually offers. A caller can require a subset when selecting an exact ID.
Discovery is descriptive only and never grants runtime or credential access.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any

CONTRACT_VERSION = 1
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")


class AdapterContractError(ValueError):
    """Report only a fixed diagnostic. Never include a descriptor or payload."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_version(version: object) -> None:
    if type(version) is not int or version != CONTRACT_VERSION:
        raise AdapterContractError("ADAPTER_VERSION_UNSUPPORTED")


def _token(value: str) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise AdapterContractError("ADAPTER_IDENTIFIER_INVALID")
    return value


def _capabilities(values: Iterable[str]) -> frozenset[str]:
    if not isinstance(values, (tuple, list, frozenset, set)):
        raise AdapterContractError("ADAPTER_CAPABILITIES_INVALID")
    names = frozenset(_token(item) for item in values)
    if len(names) != len(values):
        raise AdapterContractError("ADAPTER_CAPABILITY_DUPLICATE")
    return names


@dataclass(frozen=True, slots=True)
class AdapterManifest:
    family: str
    adapter_id: str
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    contract_version: int = CONTRACT_VERSION

    def __post_init__(self) -> None:
        check_version(self.contract_version)
        _token(self.family)
        _token(self.adapter_id)
        object.__setattr__(self, "required", _capabilities(self.required))
        object.__setattr__(self, "optional", _capabilities(self.optional))
        if self.required & self.optional:
            raise AdapterContractError("ADAPTER_CAPABILITY_DUPLICATE")

    def require(self, capabilities: Iterable[str]) -> None:
        if not _capabilities(capabilities) <= self.required | self.optional:
            raise AdapterContractError("ADAPTER_CAPABILITY_UNAVAILABLE")

    def to_dict(self) -> dict[str, Any]:
        return {"family": self.family, "adapter_id": self.adapter_id,
                "contract_version": self.contract_version,
                "required": sorted(self.required), "optional": sorted(self.optional)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdapterManifest:
        if type(data) is not dict or data.keys() != {
            "family", "adapter_id", "contract_version", "required", "optional",
        }:
            raise AdapterContractError("ADAPTER_MANIFEST_INVALID")
        return cls(**data)


class AdapterRegistry:
    """Immutable snapshot. Duplicate identities reject the whole candidate."""

    def __init__(self, manifests: Iterable[AdapterManifest]) -> None:
        entries: dict[tuple[str, str], AdapterManifest] = {}
        for manifest in manifests:
            if type(manifest) is not AdapterManifest:
                raise AdapterContractError("ADAPTER_MANIFEST_INVALID")
            key = (manifest.family, manifest.adapter_id)
            if key in entries:
                raise AdapterContractError("ADAPTER_ID_DUPLICATE")
            entries[key] = manifest
        self._entries = MappingProxyType(entries)

    def discover(self) -> tuple[AdapterManifest, ...]:
        return tuple(self._entries[key] for key in sorted(self._entries))

    def select(self, family: str, adapter_id: str, *, version: int = CONTRACT_VERSION,
               requires: Iterable[str] = ()) -> AdapterManifest:
        check_version(version)
        manifest = self._entries.get((_token(family), _token(adapter_id)))
        if manifest is None:
            raise AdapterContractError("ADAPTER_NOT_REGISTERED")
        manifest.require(requires)
        return manifest

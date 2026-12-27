"""Source-installed counter identities shared by exporters and accounting readers."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..registry import AdapterContractError
from .providers import explicit_external_client_provider_contracts, external_ingress_provider_contracts


@dataclass(frozen=True, slots=True)
class ClientCounter:
    prefix: str
    source: str
    path: str
    script_id: str | None = None
    initial_activity_kind: str = "initial_client_activity"

    def key(self, subject_id: str) -> str:
        return self.prefix + subject_id


def _counter_catalog() -> tuple[dict[str, str], dict[str, str], dict[str, ClientCounter]]:
    named = {kind + "_": kind + ":" for kind in ("lan", "host", "docker", "fwrouter")}
    legacy: dict[str, str] = {}
    clients: dict[str, ClientCounter] = {}
    explicit = explicit_external_client_provider_contracts()
    for contract in (*external_ingress_provider_contracts(), *explicit):
        aliases = contract.get("named_counter_prefixes", {})
        if not isinstance(aliases, dict):
            raise AdapterContractError("ADAPTER_COUNTER_ALIAS_INVALID")
        for slug, prefix in aliases.items():
            if (not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_]*_", slug)
                    or not isinstance(prefix, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*:", prefix)
                    or any(slug.startswith(key) or key.startswith(slug) for key in named)):
                raise AdapterContractError("ADAPTER_COUNTER_ALIAS_INVALID")
        named.update(aliases)
    for contract in explicit:
        provider = contract["provider"]
        prefix = contract.get("legacy_subject_prefix")
        if prefix is not None:
            if (not isinstance(prefix, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*:", prefix)
                    or prefix in legacy):
                raise AdapterContractError("ADAPTER_COUNTER_ALIAS_INVALID")
            legacy[prefix] = provider
        fields = contract.get("client_counter")
        if fields is None:
            continue
        if (not isinstance(fields, dict)
                or set(fields) - {"script_id", "initial_activity_kind"} != {"prefix", "source", "path"}):
            raise AdapterContractError("ADAPTER_COUNTER_INVALID")
        counter = ClientCounter(**fields)
        if counter.script_id is not None and (
            not isinstance(counter.script_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", counter.script_id)
            or any(counter.script_id == c.script_id for c in clients.values())
        ):
            raise AdapterContractError("ADAPTER_COUNTER_SCRIPT_INVALID")
        if (not isinstance(counter.initial_activity_kind, str)
                or not re.fullmatch(r"initial_[a-z0-9_]+_activity", counter.initial_activity_kind)
                or not isinstance(counter.prefix, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*:subject:", counter.prefix)
                or not isinstance(counter.source, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", counter.source)
                or counter.source == "nftables" or counter.path not in ("vpn", "direct", "blocked")
                or any(c.prefix == counter.prefix or c.source == counter.source for c in clients.values())):
            raise AdapterContractError("ADAPTER_COUNTER_INVALID")
        clients[provider] = counter
    return named, legacy, clients


_NAMED, _LEGACY, _CLIENTS = _counter_catalog()
_NAMED_PREFIXES = sorted(_NAMED, key=len, reverse=True)


def named_counter_subject(name: str) -> str:
    """Decode legacy nft slugs, matching the most specific alias in each adapter."""
    for prefix in _NAMED_PREFIXES:
        if name.startswith(prefix):
            return _NAMED[prefix] + name[len(prefix):].replace("_", "-")
    return name.replace("_", ":")


def legacy_client_provider(subject_id: str) -> str | None:
    namespace, separator, identifier = subject_id.partition(":")
    return _LEGACY.get(namespace + separator) if identifier else None


def client_counter(provider: str) -> ClientCounter | None:
    return _CLIENTS.get(provider)


def client_counter_scripts() -> frozenset[str]:
    return frozenset(item.script_id for item in _CLIENTS.values() if item.script_id is not None)


def _match_client_counter(counter_key: str, source: str) -> ClientCounter | None:
    for item in _CLIENTS.values():
        if counter_key.startswith(item.prefix):
            return item
    normalized = str(source or "").strip().lower()
    return next((item for item in _CLIENTS.values() if item.source == normalized), None)


def is_client_counter(counter_key: str, source: str) -> bool:
    return _match_client_counter(counter_key, source) is not None


def initial_activity_kind(counter_key: str, source: str) -> str:
    counter = _match_client_counter(counter_key, source)
    return counter.initial_activity_kind if counter else "initial_client_activity"

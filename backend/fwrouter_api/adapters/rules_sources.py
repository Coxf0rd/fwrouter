from __future__ import annotations

import hashlib
import json
from socket import timeout as SocketTimeout
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import ipaddress

from fwrouter_api.core.config import get_settings

from .rule_sources import SOURCES
from .rule_sources.base import RuleSources, RulesSourceFetchError, RulesSourcePayload, _utc_now_iso


class RulesSourceAdapter:
    """Registry-backed source adapter for large DIRECT/VPN rules lists."""

    def __init__(
        self,
        *,
        http_get: Callable[..., Any] | None = None,
        sources: RuleSources = SOURCES,
    ) -> None:
        self._sources = sources
        self._http_get = http_get or urlopen

    def fetch_big_direct_sources(self) -> RulesSourcePayload:
        settings = get_settings()
        return self._fetch_channel("big_direct", settings.rules_big_direct_urls)

    def fetch_big_vpn_sources(self) -> RulesSourcePayload:
        settings = get_settings()
        return self._fetch_channel("big_vpn", settings.rules_big_vpn_urls)

    def fetch_big_vpn_source_versions(self) -> RulesSourcePayload | None:
        settings = get_settings()
        return self._fetch_channel_versions("big_vpn", settings.rules_big_vpn_urls)

    def _fetch_channel(self, channel: str, urls: list[str]) -> RulesSourcePayload:
        result = self._collect(channel, urls, versions_only=False)
        assert result is not None
        return result

    def _fetch_channel_versions(self, channel: str, urls: list[str]) -> RulesSourcePayload | None:
        return self._collect(channel, urls, versions_only=True)

    def _collect(self, channel: str, urls: list[str], *, versions_only: bool) -> RulesSourcePayload | None:
        configured = [str(url).strip() for url in urls if str(url).strip()]
        result = RulesSourcePayload(source_urls=configured)
        if not configured:
            result.version_name = f"{channel}:empty-config"
            return result
        sources = [self._sources.select(url) for url in configured]
        if versions_only and any(source.version is None for source in sources):
            return None

        revisions = []
        fingerprints = []
        for url, source in zip(configured, sources, strict=True):
            hook = source.version if versions_only else source.fetch
            if hook is None:
                return None
            try:
                payload = hook(self, channel, url)
                if versions_only and payload is None:
                    return None
                if (not isinstance(payload, RulesSourcePayload)
                        or not isinstance(payload.values, list)
                        or not all(isinstance(value, str) for value in payload.values)
                        or not isinstance(payload.fetch_metadata, list)
                        or not all(isinstance(item, dict) for item in payload.fetch_metadata)
                        or not isinstance(payload.version_name, (str, type(None)))):
                    raise ValueError("Invalid source payload.")
            except RulesSourceFetchError:
                raise
            except Exception:
                raise RulesSourceFetchError(
                    "RULES_SOURCE_ADAPTER_FAILED", "Rules source adapter failed.",
                    {"channel": channel, "adapter_id": source.adapter_id},
                ) from None
            if versions_only and not payload.version_name:
                return None
            if payload.version_name:
                revisions.append(payload.version_name)
            fingerprints.append([
                source.adapter_id, payload.version_name,
                [[str(m.get("etag") or ""), str(m.get("last_modified") or "")] for m in payload.fetch_metadata]
                if not payload.version_name else [],
            ])
            scheme = url.partition(":")[0].lower()
            source_kind = str(source.source_kind or source.adapter_id).strip()
            # Keep source ownership explicit in the payload. This is safe metadata
            # used by the rules job and audit projection, not a second selector.
            result.values.extend(payload.values)
            result.fetch_metadata.extend([
                {
                    **item,
                    "adapter_id": source.adapter_id,
                    "adapter_contract_version": source.contract_version,
                    "source_kind": str(item.get("source_kind") or source_kind),
                    "source_scheme": scheme,
                }
                for item in payload.fetch_metadata
            ])

        if len(configured) > 1:
            # Preserve the association between each configured URL and its revision.
            # Sets of revisions miss two sources exchanging versions.
            data = json.dumps(list(zip(configured, fingerprints, strict=True)), separators=(",", ":"))
            result.version_name = f"{channel}:sources:{hashlib.sha256(data.encode()).hexdigest()}"
            return result
        result.version_name = self._build_version_name(
            channel=channel,
            etags=[str(m["etag"]) for m in result.fetch_metadata if m.get("etag")],
            last_modified_values=[str(m["last_modified"]) for m in result.fetch_metadata if m.get("last_modified")],
            revisions=revisions,
        )
        return result

    def _fetch_one(self, *, channel: str, url: str) -> tuple[str, dict[str, Any]]:
        settings = get_settings()
        request = Request(url, headers={"User-Agent": settings.rules_fetch_user_agent})
        try:
            with self._http_get(request, timeout=settings.rules_fetch_timeout_seconds) as response:
                status_code = int(getattr(response, "status", 200) or 200)
                raw_bytes = response.read(settings.rules_fetch_max_bytes + 1)
                if len(raw_bytes) > settings.rules_fetch_max_bytes:
                    raise RulesSourceFetchError(
                        code="RULES_SOURCE_SIZE_LIMIT_EXCEEDED",
                        message=f"Rules source payload exceeded size limit for {channel}: {url}",
                        details={
                            "channel": channel,
                            "url": url,
                            "max_bytes": settings.rules_fetch_max_bytes,
                            "received_bytes": len(raw_bytes),
                        },
                    )
                try:
                    response_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise RulesSourceFetchError(
                        code="RULES_SOURCE_INVALID_TEXT",
                        message=f"Rules source payload is not valid UTF-8 for {channel}: {url}",
                        details={
                            "channel": channel,
                            "url": url,
                            "decode_error": str(exc),
                        },
                    ) from exc

                headers = getattr(response, "headers", {}) or {}
                parsed_url = urlparse(url)
                metadata = {
                    "configured_url": url,
                    "url": url,
                    "channel": channel,
                    "source_kind": parsed_url.scheme or "http",
                    "path": parsed_url.path.lstrip("/"),
                    "status_code": status_code,
                    "etag": self._header_value(headers, "ETag"),
                    "last_modified": self._header_value(headers, "Last-Modified"),
                    "content_type": self._header_value(headers, "Content-Type"),
                    "bytes_count": len(raw_bytes),
                    "line_count": len(response_text.splitlines()),
                    "value_count": len(self._normalize_values(response_text)),
                    "fetched_at": _utc_now_iso(),
                    "raw_text": response_text,
                }
                return response_text, metadata
        except RulesSourceFetchError:
            raise
        except HTTPError as exc:
            raise RulesSourceFetchError(
                code="RULES_SOURCE_HTTP_ERROR",
                message=f"Rules source returned HTTP {exc.code} for {channel}: {url}",
                details={
                    "channel": channel,
                    "url": url,
                    "status_code": exc.code,
                    "reason": str(exc.reason),
                },
            ) from exc
        except (TimeoutError, SocketTimeout) as exc:
            raise RulesSourceFetchError(
                code="RULES_SOURCE_TIMEOUT",
                message=f"Rules source timed out for {channel}: {url}",
                details={
                    "channel": channel,
                    "url": url,
                    "timeout_seconds": settings.rules_fetch_timeout_seconds,
                },
            ) from exc
        except URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise RulesSourceFetchError(
                    code="RULES_SOURCE_TIMEOUT",
                    message=f"Rules source timed out for {channel}: {url}",
                    details={
                        "channel": channel,
                        "url": url,
                        "timeout_seconds": settings.rules_fetch_timeout_seconds,
                    },
                ) from exc
            raise RulesSourceFetchError(
                code="RULES_SOURCE_NETWORK_ERROR",
                message=f"Rules source network error for {channel}: {url}",
                details={
                    "channel": channel,
                    "url": url,
                    "reason": str(reason),
                },
            ) from exc

    @staticmethod
    def _normalize_values(text: str) -> list[str]:
        normalized: list[str] = []
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            normalized.append(RulesSourceAdapter._normalize_external_value_token(stripped))
        return normalized

    @staticmethod
    def _normalize_external_value_token(value: str) -> str:
        stripped = value.strip()
        if stripped.count(":") == 1 and "/" not in stripped:
            host_part, port_part = stripped.rsplit(":", 1)
            if port_part.isdigit():
                try:
                    ipaddress.ip_address(host_part)
                    return host_part
                except ValueError:
                    if "." in host_part:
                        return host_part
        return stripped

    @staticmethod
    def _header_value(headers: Any, key: str) -> str | None:
        if hasattr(headers, "get"):
            value = headers.get(key)
            return str(value) if value is not None else None
        return None

    @staticmethod
    def _build_version_name(
        *,
        channel: str,
        etags: list[str],
        last_modified_values: list[str],
        revisions: list[str],
    ) -> str:
        if revisions:
            return f"{channel}:{'|'.join(sorted(set(revisions)))}"
        if etags:
            return f"{channel}:etag:{'|'.join(sorted(set(etags)))}"
        if last_modified_values:
            return f"{channel}:last-modified:{'|'.join(sorted(set(last_modified_values)))}"
        return f"{channel}:fetched:{_utc_now_iso()}"


DEFAULT_RULES_SOURCE_ADAPTER = RulesSourceAdapter()

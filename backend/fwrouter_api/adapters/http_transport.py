"""Bounded JSON reads shared by reviewed HTTP adapters."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx


def validate_http_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.port == 0
                or parts.username is not None or parts.password is not None or "#" in url
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            raise ValueError
    except ValueError as exc:
        raise ValueError("Invalid collector HTTP endpoint.") from exc


def read_json_bytes(url: str, *, timeout: float, limit: int) -> bytes:
    """Bound the entire exchange, not just individual socket reads."""
    validate_http_url(url)

    async def read() -> bytes:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=timeout,
        ) as client:
            async with client.stream("GET", url, headers={"accept": "application/json",
                                                          "accept-encoding": "identity"}) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    if len(raw) + len(chunk) > limit:
                        raise ValueError("HTTP response is too large.")
                    raw.extend(chunk)
                return bytes(raw)

    try:
        return asyncio.run(read())
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise ValueError("HTTP request failed or exceeded its time budget.") from exc

"""Ordinary HTTP transport registry for the compatibility engine."""
from __future__ import annotations

from typing import Any

from .base import BaseFetcher, BlockedError, FetchError, looks_blocked
from .httpx_fetch import HttpxFetcher
from .requests_fetch import RequestsFetcher
from .stdlib_fetch import StdlibFetcher

REGISTRY: dict[str, type[BaseFetcher]] = {
    "httpx": HttpxFetcher,
    "requests": RequestsFetcher,
    "stdlib": StdlibFetcher,
}


def build_chain(settings: Any) -> list[BaseFetcher]:
    """Build the configured list of installed HTTP clients."""
    transports: list[BaseFetcher] = []
    for name in settings.fetch.chain:
        fetcher = REGISTRY.get(name)
        if fetcher is not None and fetcher.available():
            try:
                transports.append(fetcher(settings))
            except (ImportError, RuntimeError):
                continue
    return transports or [StdlibFetcher(settings)]


__all__ = [
    "BaseFetcher", "BlockedError", "FetchError", "looks_blocked", "REGISTRY",
    "build_chain", "HttpxFetcher", "RequestsFetcher", "StdlibFetcher",
]

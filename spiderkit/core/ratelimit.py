"""限速与代理轮换。

限速按域名维度做令牌桶：不同站点互不拖累，
同域名严格串行到 delay 秒一次，附加抖动避免整齐的机器人节奏。
"""
from __future__ import annotations

import asyncio
import random
import time


class DomainRateLimiter:
    def __init__(self, delay: float = 1.0, jitter: float = 0.3, per_domain: dict[str, float] | None = None):
        self.default_delay = max(0.0, delay)
        self.jitter = max(0.0, jitter)
        self.per_domain = {k.lower(): v for k, v in (per_domain or {}).items()}
        self._next_free: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _delay_for(self, domain: str) -> float:
        return self.per_domain.get(domain, self.default_delay)

    def slow_down(self, domain: str, seconds: float) -> None:
        """把来源间隔提高到对方公布的最小值，也推迟下一次发送。"""
        if seconds > self._delay_for(domain):
            self.per_domain[domain] = seconds
            self._next_free[domain] = max(self._next_free.get(domain, 0.0), time.monotonic() + seconds)

    async def acquire(self, domain: str, stop: asyncio.Event | None = None) -> float:
        """返回实际等待秒数。"""
        lock = self._locks.setdefault(domain, asyncio.Lock())
        async with lock:
            if stop is not None and stop.is_set():
                return 0.0
            now = time.monotonic()
            ready = self._next_free.get(domain, 0.0)
            wait = max(0.0, ready - now)
            if wait > 0:
                if stop is None:
                    await asyncio.sleep(wait)
                else:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=wait)
                        return 0.0
                    except TimeoutError:
                        pass
            base = self._delay_for(domain)
            jit = random.uniform(0, self.jitter) if base > 0 else 0.0
            self._next_free[domain] = time.monotonic() + base + jit
            return wait


class ProxyPool:
    """简单的轮换池。支持 per_request / per_domain / sticky 三种模式。"""

    def __init__(self, pool: list[str] | None = None, mode: str = "per_request", enable: bool = True):
        self.pool = [p for p in (pool or []) if p]
        self.mode = mode
        self.enable = enable and bool(self.pool)
        self._i = 0
        self._sticky: dict[str, str] = {}

    def pick(self, domain: str = "") -> str | None:
        if not self.enable:
            return None
        if self.mode == "per_domain":
            if domain not in self._sticky:
                self._sticky[domain] = self._next()
            return self._sticky[domain]
        if self.mode == "sticky":
            if domain not in self._sticky:
                self._sticky[domain] = self._next()
            return self._sticky[domain]
        return self._next()

    def _next(self) -> str:
        p = self.pool[self._i % len(self.pool)]
        self._i += 1
        return p

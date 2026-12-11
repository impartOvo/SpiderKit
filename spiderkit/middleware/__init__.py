"""中间件：请求/响应在进出 Fetcher 时穿过的洋葱。

只做“全局无差别”的事：补 UA、补 Referer、注代理、记日志、重试决策。
和业务相关的东西一律不写这里，否则 Spider 之间互相污染。
"""
from __future__ import annotations

import random
import time
from typing import Any

from ..core.models import Request, Response

# 精简 UA 池；有 fake_useragent 时优先用它
_FALLBACK_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]


class Middleware:
    order = 100

    def process_request(self, req: Request, ctx: dict) -> Request | None:
        return req

    def process_response(self, resp: Response, ctx: dict) -> Response | None:
        return resp

    def process_exception(self, req: Request, exc: Exception, ctx: dict) -> Request | None:
        """返回 Request 表示要重试；返回 None 表示放弃。"""
        return None


class UserAgentMiddleware(Middleware):
    """补全浏览器常见请求头。缺 UA / Accept-Language 是最高频的秒封原因。"""

    order = 10

    def __init__(self, settings: Any = None, rotate: bool = False) -> None:
        self.rotate = rotate
        self.default_ua = settings.engine.user_agent if settings else _FALLBACK_UAS[0]
        self.lang = settings.engine.accept_language if settings else "zh-CN,zh;q=0.9"
        self._fake = None
        if rotate:
            try:
                from fake_useragent import UserAgent
                self._fake = UserAgent()
            except Exception:
                self._fake = None

    def _pick(self) -> str:
        if self._fake is not None:
            try:
                return self._fake.random
            except Exception:
                pass
        return random.choice(_FALLBACK_UAS) if self.rotate else self.default_ua

    def process_request(self, req: Request, ctx: dict) -> Request:
        if "User-Agent" not in req.headers:
            req.headers["User-Agent"] = self._pick()
        if "Accept-Language" not in req.headers:
            req.headers["Accept-Language"] = self.lang
        req.headers.setdefault(
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        )
        req.headers.setdefault("Upgrade-Insecure-Requests", "1")
        # 顺序也影响指纹：让 Connection / sec-ch-ua 出现在合理位置
        req.headers.setdefault("sec-ch-ua-platform", '"Windows"')
        return req


class RefererMiddleware(Middleware):
    """同域请求自动带 Referer，模拟站内点击的来路。"""

    order = 20

    def process_request(self, req: Request, ctx: dict) -> Request:
        if "Referer" not in req.headers and req.meta.get("referer"):
            req.headers["Referer"] = str(req.meta["referer"])
        return req


class ProxyMiddleware(Middleware):
    order = 30

    def __init__(self, pool: Any = None) -> None:
        self.pool = pool

    def process_request(self, req: Request, ctx: dict) -> Request:
        if self.pool is None:
            return req
        if req.meta.get("proxy"):
            return req
        p = self.pool.pick(req.domain)
        if p:
            req.meta["proxy"] = p
        return req


class LoggingMiddleware(Middleware):
    order = 90

    def __init__(self, logger: Any = None) -> None:
        self.log = logger

    def process_response(self, resp: Response, ctx: dict) -> Response:
        if self.log:
            self.log.debug(
                "%s %s -> %s  %.0fms  %dB  via %s",
                resp.request.method, _short(resp.url), resp.status,
                resp.elapsed * 1000, len(resp.body), resp.fetcher,
            )
        return resp


class RetryMiddleware(Middleware):
    """指数退避 + 抖动。真正决定"要不要再打一次"的地方。

    注意：**不在中间件里 sleep**。旧版直接调 `time.sleep()`，而中间件跑在
    事件循环线程上，一次退避会把全部 worker 一起冻住，Ctrl+C 也要等它睡完。
    现在只往 `meta["not_before"]` 写一个单调时钟时间点，由引擎在协程里 await。
    """

    order = 95

    def __init__(self, settings: Any = None, logger: Any = None) -> None:
        self.max_retry = getattr(settings.engine, "retry", 2) if settings else 2
        self.backoff = getattr(settings.engine, "retry_backoff", 1.5) if settings else 1.5
        self.log = logger

    def process_exception(self, req: Request, exc: Exception, ctx: dict) -> Request | None:
        from ..fetch.base import BlockedError
        # 访问限制保留失败状态，由使用方处理
        if isinstance(exc, BlockedError):
            return None
        if req.retries >= self.max_retry:
            return None
        delay = (self.backoff ** (req.retries + 1)) + random.uniform(0, 0.5)
        if self.log:
            self.log.debug("retry %d/%d in %.1fs -> %s (%s)",
                           req.retries + 1, self.max_retry, delay, _short(req.url),
                           type(exc).__name__)
        meta = dict(req.meta)
        meta["not_before"] = time.monotonic() + delay
        return req.replace(retries=req.retries + 1, meta=meta)


def build_middlewares(settings: Any, logger: Any = None, proxy_pool: Any = None) -> list[Middleware]:
    mws: list[Middleware] = [
        UserAgentMiddleware(settings),
        RefererMiddleware(),
        ProxyMiddleware(proxy_pool),
        LoggingMiddleware(logger),
        RetryMiddleware(settings, logger),
    ]
    mws.sort(key=lambda m: m.order)
    return mws


def _short(url: str, n: int = 70) -> str:
    return url if len(url) <= n else url[: n - 3] + "..."

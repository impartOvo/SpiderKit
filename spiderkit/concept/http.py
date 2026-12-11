"""只访问任务声明来源的普通 HTTP 下载器。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import re
import time
from typing import TYPE_CHECKING, Callable
from urllib.parse import urljoin

import httpx
from protego import Protego

from ..core.models import Request, Response
from ..core.ratelimit import DomainRateLimiter
from ..fetch.base import FetchError
from .interstitial import softwall_response
from .spec import Job, origin_of, request_url

if TYPE_CHECKING:
    from .render import OfflineRenderer


_AGENT = "SpiderKitConcept"
_REDIRECTS = {301, 302, 303, 307, 308}
_DENIED = {401, 403, 407, 451}
_CHALLENGE = re.compile(
    rb"<title[^>]*>\s*(?:robot check|verify (?:that )?you are human|captcha)\s*</title"
    rb"|<(?:form|input)\s[^>]*(?:validatecaptcha|captchacharacters)",
    re.IGNORECASE,
)


def visible_url(url: str) -> str:
    """诊断只写来源和路径。队列保留经验证的完整 URL。"""
    try:
        address = request_url(url)
    except ValueError:
        return "(invalid URL)"
    return origin_of(address) + address.raw_path.partition(b"?")[0].decode("ascii")


def retry_time(value: str | None) -> float:
    now = time.time()
    if value and value.strip().isascii() and value.strip().isdigit():
        try:
            stamp = now + int(value)
            datetime.fromtimestamp(stamp, timezone.utc)
            return stamp
        except (OverflowError, OSError, ValueError):
            return 253402300799.0  # UTC datetime 可表示的最后一秒
    if value:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return max(now, date.timestamp())
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    return now + 60.0


@dataclass
class WireReply:
    status: int
    headers: httpx.Headers
    body: bytes
    elapsed_ms: float


class NetworkFailure(FetchError):
    """连接、传输或墙钟超时，允许在本轮内重试一次。"""


class ScopedDownloader:
    def __init__(self, job: Job, client: httpx.AsyncClient, emit: Callable[..., None],
                 save_stop: Callable[[dict], None], saved_stop: dict | None,
                 renderer: OfflineRenderer | None = None) -> None:
        self.job = job
        self.client = client
        self.emit = emit
        self.save_stop = save_stop
        self.renderer = renderer
        self.stop = saved_stop
        self.stop_signal = asyncio.Event()
        if self.stop:
            self.stop_signal.set()
        self.attempts = 0
        self.statuses: dict[int, int] = {}
        self.latencies_ms: list[float] = []
        self.transport_failures = 0
        self.limiter = DomainRateLimiter(job.min_interval, jitter=0)
        self.robots: dict[str, Protego] = {}
        self.robots_locks: dict[str, asyncio.Lock] = {}

    @property
    def halted(self) -> bool:
        return self.stop is not None

    def permits(self, url: str) -> bool:
        return self.job.permits(url)

    def _stop(self, reason: str, url: str, *, status: int | None = None,
              resume_at: float | None = None, persist: bool = False) -> None:
        # 已经发出的请求可以回来，它们的拒绝响应比本轮额度先到更重要。
        if self.stop is not None and self.stop["code"] != "budget_exhausted":
            previous = self.stop["resume_at"]
            if previous is None or resume_at is not None and resume_at <= previous:
                return
        self.stop = {"code": reason, "url": visible_url(url), "http_status": status,
                     "resume_at": resume_at}
        self.stop_signal.set()
        self.emit("stop", **self.stop)
        if persist:
            self.save_stop(self.stop)

    async def _send(self, url: str, *, purpose: str) -> WireReply | None:
        robots = purpose == "robots"
        if self.halted:
            return None
        if not self.job.permits(url, robots=robots):
            self.emit("scope_skip", url=visible_url(url), source="request")
            raise FetchError("URL 超出声明范围")

        await self.limiter.acquire(origin_of(request_url(url)), stop=self.stop_signal)
        if self.halted:
            return None
        if self.attempts >= self.job.max_requests:
            self._stop("budget_exhausted", url)
            return None

        request = httpx.Request("GET", url, headers={"User-Agent": _AGENT + "/0.1"})
        self.attempts += 1
        sequence = self.attempts
        started = time.perf_counter()
        code = None
        failure = None
        response = None
        payload = bytearray()
        try:
            async with asyncio.timeout(self.job.timeout_seconds):
                response = await self.client.send(request, stream=True, follow_redirects=False)
                code = response.status_code
                self.statuses[code] = self.statuses.get(code, 0) + 1
                try:
                    if code == 200 and response.headers.get("cf-mitigated", "").lower() != "challenge":
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if len(payload) + len(chunk) > self.job.max_body_bytes:
                                failure = "body_limit"
                                raise FetchError("响应超过正文大小限制")
                            payload.extend(chunk)
                finally:
                    await response.aclose()
        except (httpx.RequestError, TimeoutError) as exc:
            self.transport_failures += 1
            failure = type(exc).__name__
            raise NetworkFailure(f"网络请求失败：{failure}") from exc
        except asyncio.CancelledError:
            failure = "cancelled"
            raise
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            self.latencies_ms.append(elapsed)
            self.emit("http", sequence=sequence, url=visible_url(url), purpose=purpose,
                      fingerprint=Request(url).fingerprint(), started_epoch=time.time() - elapsed / 1000.0,
                      started_monotonic=started,
                      http_status=code, elapsed_ms=round(elapsed, 3), bytes=len(payload), failure=failure)
        return WireReply(code, response.headers, bytes(payload), elapsed)

    async def _download(self, url: str, *, purpose: str = "data") -> WireReply | None:
        try:
            return await self._send(url, purpose=purpose)
        except NetworkFailure:
            if self.halted:
                return None
            self.emit("retry", url=visible_url(url), reason="transport")
            return await self._send(url, purpose=purpose)

    def _access_stopped(self, url: str, reply: WireReply) -> bool:
        status = reply.status
        media_type = reply.headers.get("content-type", "").split(";", 1)[0].lower().strip()
        looks_like_html = not media_type or media_type in {"text/html", "application/xhtml+xml"}
        reason = None
        if reply.headers.get("cf-mitigated", "").lower() == "challenge":
            reason = "challenge"
        elif status in _DENIED:
            reason = "access_denied"
        elif softwall_response(status, media_type, reply.body):
            reason = "softwall"
        elif looks_like_html and _CHALLENGE.search(reply.body[:65536]):
            reason = "challenge"
        if reason is not None:
            self._stop(reason, url, status=status, persist=True)
            return True
        if status in {429, 503}:
            self._stop("rate_limited" if status == 429 else "service_unavailable", url,
                       status=status, resume_at=retry_time(reply.headers.get("retry-after")),
                       persist=True)
            return True
        return False

    async def _check_robots(self, url: str) -> bool:
        origin = origin_of(request_url(url))
        lock = self.robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if self.halted:
                return False
            if origin not in self.robots:
                robots_url = origin + "/robots.txt"
                try:
                    reply = await self._download(robots_url, purpose="robots")
                except FetchError:
                    self._stop("robots_unavailable", robots_url,
                               resume_at=retry_time(None), persist=True)
                    return False
                if reply is None or self._access_stopped(robots_url, reply):
                    return False
                media = reply.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                wrong_document = reply.status == 200 and (
                    media in {"text/html", "application/xhtml+xml"} or reply.body.lstrip().startswith(b"<")
                )
                if reply.status not in {200, 404, 410} or wrong_document:
                    self._stop("robots_unavailable", robots_url, status=reply.status,
                               resume_at=retry_time(None), persist=True)
                    return False
                robots_text = reply.body.decode("utf-8-sig", errors="replace") if reply.status == 200 else ""
                parsed = Protego.parse(robots_text)
                self.robots[origin] = parsed
                delay = parsed.crawl_delay(_AGENT)
                if delay is not None:
                    interval = max(self.job.min_interval, delay)
                    self.emit("robots_delay", origin=origin, crawl_delay_seconds=delay,
                              effective_interval_seconds=interval)
                    if delay > self.job.min_interval:
                        logging.getLogger("spiderkit.concept").info(
                            "%s 的 robots.txt 公布 Crawl-delay %.3g 秒，下一请求按此间隔等待",
                            origin, delay,
                        )
                    self.limiter.slow_down(origin, delay)
            if not self.robots[origin].can_fetch(url, _AGENT):
                self.emit("robots_skip", url=visible_url(url), reason="disallow")
                raise FetchError("robots.txt 禁止该路径")
            return True

    async def _load_render_resource(self, url: str, purpose: str) -> Response | None:
        if not await self._check_robots(url):
            return None
        reply = await self._download(url, purpose=purpose)
        if reply is None or self._access_stopped(url, reply):
            return None
        if purpose == "json_cursor" and reply.status == 410 and request_url(url).query:
            self._stop("cursor_expired", url, status=410, persist=True)
            return None
        if reply.status != 200:
            self.emit("http_error", url=visible_url(url), http_status=reply.status, purpose=purpose)
            raise FetchError(f"渲染资源 HTTP {reply.status}")
        return Response(url, reply.status, dict(reply.headers), reply.body, Request(url),
                        reply.elapsed_ms / 1000, "scoped-httpx")

    async def _document(self, url: str, reply: WireReply, request: Request) -> Response | None:
        response = Response(url, reply.status, dict(reply.headers), reply.body, request,
                            reply.elapsed_ms / 1000, "scoped-httpx")
        if self.renderer is None:
            return response
        rule = self.job.matching_rule(url)
        if rule is None or rule.render is None:
            return response

        def stop_on_access(body: bytes) -> bool:
            return self._access_stopped(url, WireReply(reply.status, reply.headers, body, 0.0))

        try:
            return await self.renderer.render(response, rule, self._load_render_resource,
                                              stop_on_access, lambda: self.halted)
        except FetchError:
            if self.halted:
                return None
            raise

    async def fetch(self, request: Request) -> Response | None:
        if request.method != "GET":
            raise FetchError("概念版仅支持 GET")
        if not self.permits(request.url):
            self.emit("scope_skip", url=visible_url(request.url), source="request")
            raise FetchError("种子或子请求超出声明范围")
        url = str(request_url(request.url))
        seen = {url}
        for hop in range(self.job.max_redirects + 1):
            if not await self._check_robots(url):
                return None
            reply = await self._download(url)
            if reply is None or self._access_stopped(url, reply):
                return None
            if reply.status == 200:
                return await self._document(url, reply, request)
            if reply.status not in _REDIRECTS:
                self.emit("http_error", url=visible_url(url), http_status=reply.status)
                raise FetchError(f"HTTP {reply.status}")
            try:
                target = urljoin(url, reply.headers.get("location", ""))
            except ValueError:
                target = "(invalid URL)"
            if not self.permits(target):
                self.emit("scope_skip", url=visible_url(target), source="redirect", from_url=visible_url(url))
                raise FetchError("重定向目标超出声明范围")
            target = str(request_url(target))
            if target in seen or hop == self.job.max_redirects:
                self.emit("redirect_error", url=visible_url(url), reason="loop_or_limit")
                raise FetchError("重定向循环或超出跳数")
            self.emit("redirect", url=visible_url(url), target=visible_url(target))
            seen.add(target)
            url = target
        return None

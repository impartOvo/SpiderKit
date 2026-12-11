"""引擎：调度 + 抓取 + 分发。整个框架唯一的循环。

数据流：
    start_requests()
        │
        ▼
    ┌──────────────┐   asyncio.PriorityQueue（小顶堆）
    │  Scheduler   │   入队前过：域名边界 → 正则 → 深度/额度 → 去重
    └──────┬───────┘
           │ await get()
           ▼
    ┌──────────────┐   per-domain 令牌桶 + 代理注入 + 请求头补全 + 延迟重试
    │  Middleware  │
    └──────┬───────┘
           ▼
    ┌──────────────┐   HTTP 线程池或受控下载器
    │  Fetcher     │   访问限制时保留失败进度
    └──────┬───────┘
           ▼
    ┌──────────────┐   callback(response) → yield Request / Item / dict / str
    │  Parser      │
    └──────┬───────┘
           ├─ Request ──► 回到 Scheduler（depth+1）
           └─ Item ─────► Pipeline

结束协议（评审后改）：不再用 `_pending` 计数 + 哨兵，改用 Python 3.13 的
`Queue.join()` + `Queue.shutdown()`。原方案在 task 被取消时 `finally` 里的
`await _mark_done()` 会立刻再次抛 CancelledError，pending 减不掉、哨兵发不出，
其余 worker 永久卡在 `get()`。
"""
from __future__ import annotations

import asyncio
import itertools
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator, Iterator, Protocol

from .dedup import SqliteDedup, build_dedup
from .models import Item, Request, Response, ensure_item, ensure_request
from .pipeline import Pipeline, build_pipeline
from .ratelimit import DomainRateLimiter, ProxyPool
from .request_storage import FrontierError
from .settings import Settings
from .spider import Spider
from ..fetch import BaseFetcher, BlockedError, FetchError, build_chain
from ..middleware import build_middlewares
from ..utils.log import get_logger


class AsyncDownloader(Protocol):
    """可带独立的出网范围、限速和预算策略的下载接口。"""

    @property
    def halted(self) -> bool: ...
    def permits(self, url: str) -> bool: ...
    async def fetch(self, request: Request) -> Response | None: ...


class Engine:
    def __init__(self, spider: Spider, settings: Settings | None = None,
                 settings_path: str | None = None, *, downloader: AsyncDownloader | None = None,
                 pipeline: Pipeline | None = None) -> None:
        self.spider = spider
        self.downloader = downloader
        self.settings = settings or Settings.load(settings_path or "settings.toml")
        self.log = (get_logger("spiderkit", self.settings.log_level) if downloader is None else
                    get_logger("spiderkit.concept", self.settings.log_level, stream=sys.stderr))

        # ---- 抓取链
        self.chain: list[BaseFetcher] = build_chain(self.settings) if downloader is None else []
        chain_desc = " > ".join(f.name for f in self.chain)
        self.log.info("fetch chain: %s", chain_desc if downloader is None else "scoped downloader")

        # ---- 支撑件
        self.dedup = build_dedup(self.settings.dedup.backend, self.settings.dedup.path)
        self._frontier = self.dedup if isinstance(self.dedup, SqliteDedup) else None
        self.pipeline = pipeline if pipeline is not None else build_pipeline(self.settings, logger=self.log)
        self.proxy_pool = ProxyPool(
            self.settings.proxy.pool, self.settings.proxy.mode, self.settings.proxy.enable)
        self.limiter = DomainRateLimiter(
            spider.per_domain_delay if spider.per_domain_delay is not None
            else self.settings.engine.per_domain_delay,
            self.settings.engine.jitter,
            self.settings.engine.per_domain_override,
        )
        self.middlewares = (build_middlewares(self.settings, self.log, self.proxy_pool)
                            if downloader is None else [])

        # ---- 并发参数（Spider 覆盖全局）
        self.concurrency = spider.concurrency or self.settings.engine.concurrency
        self.timeout = spider.timeout or self.settings.engine.timeout
        self.max_depth = (spider.max_depth if spider.max_depth is not None
                          else self.settings.engine.max_depth)
        self.max_urls = self.settings.engine.max_urls

        # ---- 运行时状态
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._lock = asyncio.Lock()
        self._accepted = 0
        self._stopping = False
        self._http_pool = (ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="http")
                           if downloader is None else None)
        self._regex_allow = [re.compile(p) for p in spider.allow_patterns]
        self._regex_deny = [re.compile(p) for p in spider.deny_patterns]
        self._domains = {d.lower() for d in spider.allowed_domains if d}

        # ---- 统计
        self.stats: dict[str, Any] = {
            "requests": 0, "responses": 0, "items": 0, "errors": 0,
            "blocked": 0, "upgraded": 0, "retries": 0, "dropped": 0,
            "filtered": 0, "timeouts": 0, "pipeline_errors": 0,
            "frontier_errors": 0, "resumed": 0, "legacy_unrecoverable": 0,
            "by_fetcher": {},
        }
        self._t0 = 0.0

    # ================================================================ 入队

    def _in_scope(self, req: Request) -> bool:
        if self.downloader is not None and not self.downloader.permits(req.url):
            return False
        if self._domains and not any(
            req.domain == domain or req.domain.endswith("." + domain)
            for domain in self._domains
        ):
            return False
        if any(pattern.search(req.url) for pattern in self._regex_deny):
            return False
        if self._regex_allow and not any(pattern.search(req.url) for pattern in self._regex_allow):
            return False
        return self.max_depth is None or int(req.meta.get("depth", 0)) <= self.max_depth

    async def _enqueue(self, req: Request, parent_depth: int | None = None) -> bool:
        if self._stopping:
            return False
        if "depth" not in req.meta and parent_depth is not None:
            req.meta["depth"] = parent_depth + 1
        if not self._in_scope(req):
            self.stats["filtered"] += 1
            return False

        async with self._lock:
            if self._stopping:
                return False
            if self.max_urls and self._accepted >= self.max_urls:
                self.stats["filtered"] += 1
                return False
            namespace = self.spider.name
            key = None
            if self._frontier is not None:
                try:
                    key = self._frontier.add_request(req, namespace)
                except FrontierError as exc:
                    self._frontier_error("enqueue", exc)
                    raise
                duplicate = key is None
            else:
                duplicate = not req.dont_filter and self.dedup.seen_request(req, namespace)
            if duplicate:
                self.stats["dropped"] += 1
                return False
            self._accepted += 1
            self._publish(req, key)
        return True

    def _publish(self, req: Request, key: str | None) -> None:
        if not self._domains and self.downloader is None:
            self._domains.add(req.domain)
        self._queue.put_nowait((req.priority, next(self._seq), req, key))

    def _restore_frontier(self) -> None:
        if self._frontier is None:
            return
        namespace = self.spider.name
        self._accepted = self._frontier.scheduled_count(namespace)
        legacy = self._frontier.legacy_pending_count(namespace)
        self.stats["legacy_unrecoverable"] = legacy
        if legacy:
            self.log.warning("保留 %d 条只有指纹的旧任务，缺少请求载荷，无法续跑", legacy)

        if not self._domains and self.downloader is None:
            # 自动域名边界仍以原始首个已接收请求为准，包括已完成的种子。
            first = self._frontier.earliest_request(namespace)
            if first is not None:
                self._domains.add(first.domain)

        for key, req in self._frontier.pending_requests(namespace):
            if not self._in_scope(req):
                self.stats["filtered"] += 1
                continue
            self._publish(req, key)
            self.stats["resumed"] += 1

    def _frontier_error(self, operation: str, exc: FrontierError) -> None:
        self.stats["errors"] += 1
        self.stats["frontier_errors"] += 1
        self.log.warning("frontier %s error: %s", operation, exc)

    # ================================================================ 抓取

    def _call_fetcher(self, fetcher: BaseFetcher, req: Request) -> Response:
        return fetcher.fetch(
            req,
            timeout=self.timeout,
            proxy=req.meta.get("proxy"),
            verify_ssl=self.settings.fetch.verify_ssl,
        )

    async def _fetch_one(self, fetcher: BaseFetcher, req: Request) -> Response:
        """执行一次普通 HTTP 抓取，限定调用方等待时间。"""
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._http_pool, self._call_fetcher, fetcher, req)
        try:
            # 池本身不会超过 max_workers，但槽位会被堵在 socket / page.goto 上，
            # 所以这里只约束"调用方等待"，不让一个卡死请求拖住整条链路。
            return await asyncio.wait_for(fut, timeout=self.timeout + 5)
        except asyncio.TimeoutError:
            self.stats["timeouts"] += 1
            raise FetchError(
                f"{fetcher.name}: timeout after {self.timeout + 5:.0f}s") from None

    async def _fetch_http(self, req: Request) -> Response:
        from ..fetch.base import looks_blocked
        from ..concept.interstitial import softwall_response

        last_error: FetchError | None = None
        for fetcher in self.chain:
            try:
                response = await self._fetch_one(fetcher, req)
            except BlockedError:
                self.stats["blocked"] += 1
                raise
            except FetchError as exc:
                last_error = exc
                self.stats["errors"] += 1
                self.log.debug("fetch error %s: %s", fetcher.name, exc)
                continue

            if (response.status in {401, 407, 451}
                    or looks_blocked(response.status, response.headers, response.body)
                    or softwall_response(response.status, response.headers.get("content-type", ""), response.body)):
                self.stats["blocked"] += 1
                raise BlockedError(f"{fetcher.name} stopped on status={response.status}")

            self._count_fetcher(fetcher.name)
            return response
        raise last_error or FetchError("no fetcher available")

    def _count_fetcher(self, name: str) -> None:
        self.stats["by_fetcher"][name] = self.stats["by_fetcher"].get(name, 0) + 1

    # ================================================================ 单条处理

    async def _process(self, req: Request, frontier_key: str | None) -> None:
        self.stats["requests"] += 1
        parent_depth = int(req.meta.get("depth", 0))

        # 重试延迟：由 RetryMiddleware 写 meta["not_before"]，不在这里 time.sleep
        not_before = req.meta.get("not_before")
        if not_before:
            wait = float(not_before) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(min(wait, 60.0))
            req.meta.pop("not_before", None)

        if self.downloader is None:
            await self.limiter.acquire(req.domain)

        # --- 请求中间件
        for mw in self.middlewares:
            try:
                r = mw.process_request(req, {"engine": self})
                if r is None:
                    return
                req = r
            except Exception as e:  # noqa: BLE001
                self.log.debug("request middleware %s: %s", type(mw).__name__, e)

        # --- 抓取
        try:
            if self.downloader is None:
                resp = await self._fetch_http(req)
            else:
                resp = await self.downloader.fetch(req)
                if resp is None:
                    return  # 暂停任务，SQLite 中的请求仍待处理。
        except Exception as e:
            self.stats["errors"] += 1
            for mw in self.middlewares:
                try:
                    again = mw.process_exception(req, e, {"engine": self})
                except Exception:
                    again = None
                if again is not None:
                    self.stats["retries"] += 1
                    try:
                        await self._enqueue(again, parent_depth)
                    except FrontierError:
                        pass  # 入队失败已记录，原请求仍可续跑。
                    return
            self.spider.on_error(req, e)
            self.log.warning("FAIL %s  %s", _short(req.url), type(e).__name__)
            return

        # --- 响应中间件
        for mw in self.middlewares:
            try:
                r2 = mw.process_response(resp, {"engine": self})
                if r2 is None:
                    return
                resp = r2
            except Exception:
                pass
        self.stats["responses"] += 1

        # --- 解析分发
        cb_name = req.callback or self.spider.default_callback
        cb = getattr(self.spider, cb_name, None)
        if cb is None:
            self.log.warning("callback %s 不存在于 %s", cb_name, self.spider.name)
            return
        item_count = 0
        output_failed = False
        try:
            produced = cb(resp)
            for out in self._iter_output(produced, resp.url):
                if isinstance(out, Request):
                    await self._enqueue(out, int(resp.meta().get("depth", 0)))
                elif isinstance(out, Item):
                    item_count += 1
                    if not self._emit(out, resp.url):
                        output_failed = True
        except FrontierError:
            return  # 子请求入队失败已记录，父请求保持未完成。
        except Exception as e:  # noqa: BLE001
            self.stats["errors"] += 1
            self.log.exception("parse error on %s: %s", _short(req.url), e)
            return

        if item_count:
            flush = getattr(self.pipeline, "flush", None)
            if flush is not None:
                try:
                    flush()
                except Exception as exc:
                    self._pipeline_error("flush", exc, req.url)
                    return
        if output_failed:
            return

        # items 只统计整条请求经所有输出端确认的条目。先提交输出，再记 done。
        self.stats["items"] += item_count
        try:
            self.dedup.mark_done(frontier_key or req.fingerprint(), self.spider.name)
        except FrontierError as exc:
            self._frontier_error("mark_done", exc)
        except Exception as exc:
            self.stats["errors"] += 1
            self.log.warning("dedup mark_done error: %s", exc)

    def _iter_output(self, produced: Any, base_url: str = "") -> Iterator[Any]:
        """把 Spider 的产出规范化。dict / str 也接住 —— 旧代码静默丢掉这两类。"""
        if produced is None:
            return
        if isinstance(produced, (Request, Item, dict, str)):
            produced = (produced,)
        for x in produced:
            if isinstance(x, (Request, Item)):
                yield x
            elif isinstance(x, dict):
                item = ensure_item(x, self.spider.name)
                if item is not None:
                    yield item
            elif isinstance(x, str):
                r = ensure_request(x, base_url)
                if r is not None:
                    yield r

    def _emit(self, item: Item, source_url: str = "") -> bool:
        if source_url and not item.source_url:
            item.source_url = source_url
            item.data.setdefault("_source", source_url)
        try:
            if self.pipeline.process_item(item) is False:
                raise RuntimeError("输出端拒绝写入条目")
        except Exception as exc:
            self._pipeline_error("write", exc, source_url)
            return False
        return True

    def _pipeline_error(self, operation: str, exc: Exception, url: str = "") -> None:
        self.stats["errors"] += 1
        self.stats["pipeline_errors"] += 1
        self.log.warning("pipeline %s error %s: %s", operation, _short(url), exc)

    # ================================================================ worker

    async def _worker(self, wid: int) -> None:
        while True:
            try:
                _, _, req, frontier_key = await self._queue.get()
            except asyncio.QueueShutDown:
                return
            try:
                if self.downloader is None or not self.downloader.halted:
                    await self._process(req, frontier_key)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if self.downloader is not None:
                    self.stats["errors"] += 1
                self.log.exception("worker %d unhandled: %s", wid, e)
            finally:
                # task_done 是同步调用，取消时也一定执行得到
                self._queue.task_done()

    # ================================================================ 主入口

    async def run_async(self) -> dict[str, Any]:
        self._t0 = time.perf_counter()
        self.log.info("spider=%s  %s", self.spider.name, self.settings.describe())
        workers = []
        seeded = 0
        try:
            try:
                self.pipeline.open()
            except Exception as exc:
                self._pipeline_error("open", exc)
                raise
            try:
                self._restore_frontier()
            except FrontierError as exc:
                self._frontier_error("restore", exc)
                raise
            self.spider.on_start(self)
            workers = [asyncio.create_task(self._worker(i)) for i in range(self.concurrency)]
            for req in self.spider.start_requests():
                req = ensure_request(req) or req
                if await self._enqueue(req, parent_depth=-1):
                    seeded += 1
            self.log.info("seeded %d request(s), resumed %d", seeded, self.stats["resumed"])
            if seeded == 0 and self.stats["resumed"] == 0:
                self.log.warning("没有任何种子 URL，直接结束")
            await self._queue.join()
        except asyncio.CancelledError:
            if self.downloader is not None:
                for worker in workers:
                    worker.cancel()
            raise
        finally:
            self._stopping = True
            self._queue.shutdown()
            await asyncio.gather(*workers, return_exceptions=True)
            try:
                if self.downloader is not None and self._frontier is not None:
                    self.stats["pending_requests"] = self._frontier.pending()
            finally:
                await self.shutdown()

        elapsed = time.perf_counter() - self._t0
        self.stats["elapsed"] = round(elapsed, 2)
        self.stats["rps"] = round(self.stats["responses"] / elapsed, 2) if elapsed else 0
        self.stats["unique_seen"] = self.dedup.count()
        self.log.info(
            "done: %d req / %d resp / %d items / %d err / %d blocked / %.1fs (%.2f rps)  %s",
            self.stats["requests"], self.stats["responses"], self.stats["items"],
            self.stats["errors"], self.stats["blocked"], elapsed, self.stats["rps"],
            self.stats["by_fetcher"],
        )
        return self.stats

    def run(self) -> dict[str, Any]:
        try:
            return asyncio.run(self.run_async())
        except KeyboardInterrupt:
            self.log.warning("interrupted by user")
            return self.stats

    # ================================================================ 收尾

    async def shutdown(self) -> None:
        try:
            self.spider.on_close(self)
        except Exception:
            pass
        for fetcher in self.chain:
            try:
                fetcher.close()
            except Exception:
                pass
        if self._http_pool is not None:
            self._http_pool.shutdown(wait=False, cancel_futures=True)
        try:
            self.pipeline.close()
        except Exception as exc:
            self._pipeline_error("close", exc)
        finally:
            try:
                self.dedup.close()
            except Exception as exc:
                self.log.warning("dedup close error: %s", exc)


def _short(url: str, n: int = 80) -> str:
    return url if len(url) <= n else url[: n - 3] + "..."

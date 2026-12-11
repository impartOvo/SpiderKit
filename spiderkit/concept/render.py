"""离线 Edge 渲染接收 HTTPX 核准的 HTML、脚本和同源 JSON。"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import replace
from time import perf_counter
from typing import Awaitable, Callable

from ..core.models import Response
from ..fetch.base import FetchError
from .json_paging import JsonCheckpoints, JsonPageFailure, JsonPager
from .parser import extract
from .spec import Job, RenderOptions, Rule, origin_of, request_url


_PASSTHROUGH = frozenset({"content-type", "content-security-policy",
                          "content-security-policy-report-only", "x-content-type-options"})
_SCRIPTS = frozenset({"application/javascript", "text/javascript", "application/ecmascript",
                      "text/ecmascript", "application/x-javascript"})


def _headers(response: Response, content_type: str) -> dict[str, str]:
    result = {k.lower(): v for k, v in response.headers.items() if k.lower() in _PASSTHROUGH}
    result.setdefault("content-type", content_type)
    return result


def _same_document(value: str, source) -> bool:
    try:
        url = request_url(value)
    except ValueError:
        return False
    return origin_of(url) == origin_of(source) and url.raw_path == source.raw_path


class RenderFailure(FetchError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class OfflineRenderer:
    def __init__(self, job: Job, emit: Callable[..., None],
                 checkpoints: JsonCheckpoints | None = None) -> None:
        try:
            from playwright.async_api import Error, TimeoutError, async_playwright
        except ModuleNotFoundError as exc:
            raise ValueError("JS 渲染需要安装 requirements-render.txt") from exc
        self.job = job
        self.emit = emit
        self.checkpoints = checkpoints
        self._factory = async_playwright
        self._error = Error
        self._timeout = TimeoutError
        self._lifetime = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._browser = None

    async def _start(self):
        if self._browser is None:
            playwright = await self._lifetime.enter_async_context(self._factory())
            self._browser = await playwright.chromium.launch(channel="msedge", headless=True, timeout=15000)
            self._lifetime.push_async_callback(self._browser.close)
        return self._browser

    async def close(self) -> None:
        await self._lifetime.aclose()

    async def render(self, response: Response, rule: Rule,
                     load_resource: Callable[[str, str], Awaitable[Response | None]],
                     stop_on_access: Callable[[bytes], bool],
                     is_halted: Callable[[], bool]) -> Response | None:
        opts = rule.render
        if opts is None:
            raise ValueError("渲染需要显式规则")
        started = perf_counter()
        source = request_url(response.url)
        details = {"url": origin_of(source) + source.path, "fingerprint": response.request.fingerprint(),
                   "selector": opts.wait_for, "raw_rows": None, "rendered_rows": None,
                   "blocked_resources": {}, "script_failures": []}
        try:
            media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if media and media not in {"text/html", "application/xhtml+xml"}:
                raise RenderFailure("render_content_type", "JS 渲染需要 HTML 响应")
            details["raw_rows"] = len(response.select(rule.rows or "html"))
            async with self._lock:
                rendered = await self._render(response, rule, opts, source, details,
                                              load_resource, stop_on_access)
        except (self._error, RenderFailure, JsonPageFailure) as exc:
            if is_halted():
                self.emit("render_stopped", **details,
                          elapsed_ms=round((perf_counter() - started) * 1000, 3))
                return None
            if isinstance(exc, (RenderFailure, JsonPageFailure)):
                failure = exc
            elif isinstance(exc, self._timeout):
                failure = RenderFailure("render_timeout", "浏览器打开页面或等待目标元素超时")
            else:
                failure = RenderFailure("browser_error", "Edge 启动或渲染失败")
            self.emit("render_failed", **details, code=failure.code,
                      elapsed_ms=round((perf_counter() - started) * 1000, 3))
            if failure is exc:
                raise
            raise failure from exc
        self.emit("render_stopped" if rendered is None else "rendered", **details,
                  elapsed_ms=round((perf_counter() - started) * 1000, 3))
        return rendered

    async def _render(self, response: Response, rule: Rule, opts: RenderOptions, source,
                      details: dict, load_resource, stop_on_access):
        pager = None
        viewport = {}
        if opts.json_pagination is not None:
            if self.checkpoints is None:
                raise RenderFailure("json_checkpoint_unavailable", "任务未配置 JSON 断点")
            pager = JsonPager(opts.json_pagination, self.checkpoints,
                              response.request.replace(url=str(source)).fingerprint(), self.emit)
            viewport["viewport"] = {"width": 960, "height": 420}
        browser = await self._start()
        context = await browser.new_context(offline=True, service_workers="block",
                                            accept_downloads=False, **viewport)
        blocked = Counter()
        main_served = False
        wait_ms = opts.timeout_seconds * 1000
        script_failures = details["script_failures"]
        try:
            page = await context.new_page()

            async def dispatch(route):
                nonlocal main_served
                request = route.request
                if (not main_served and request.is_navigation_request()
                        and request.method == "GET" and request.frame == page.main_frame
                        and _same_document(request.url, source)):
                    main_served = True
                    await route.fulfill(status=200, headers=_headers(response, "text/html"),
                                        body=response.body)
                    return
                target = None
                resource_types = {"script", "xhr", "fetch"} if pager is not None else {"script"}
                if request.method == "GET" and request.resource_type in resource_types:
                    try:
                        target = request_url(request.url)
                    except ValueError:
                        pass
                if (target is not None and origin_of(target) == origin_of(source)
                        and self.job.permits(str(target))):
                    if request.resource_type == "script" and target.path in opts.script_paths:
                        try:
                            asset = await load_resource(str(target), "script")
                        except FetchError:
                            asset = None
                        if asset is not None:
                            media = asset.headers.get("content-type", "").partition(";")[0].strip().lower()
                            if media in _SCRIPTS:
                                await route.fulfill(status=200, headers=_headers(asset, media),
                                                    body=asset.body)
                                return
                        if target.path not in script_failures:
                            script_failures.append(target.path)
                    elif pager is not None and request.resource_type in {"xhr", "fetch"}:
                        batch = await pager.load(target, load_resource)
                        if batch is not None:
                            await route.fulfill(status=200, content_type=batch.content_type, body=batch.body)
                            return
                blocked[request.resource_type] += 1
                await route.abort()

            async def deny_websocket(socket):
                blocked["websocket"] += 1
                await socket.close()

            await context.route("**/*", dispatch)
            await context.route_web_socket("**/*", deny_websocket)
            await page.goto(str(source), wait_until="domcontentloaded", timeout=wait_ms)
            if script_failures:
                raise RenderFailure("render_script_unavailable", "已声明的页面脚本未能加载")
            if pager is not None:
                return await self._render_json_pages(page, pager, source, response, rule,
                                                     opts, details, stop_on_access)
            try:
                await page.locator(opts.wait_for).first.wait_for(state="attached", timeout=wait_ms)
            except self._timeout as exc:
                if stop_on_access((await page.content()).encode("utf-8")):
                    return None
                raise RenderFailure("render_selector_timeout", "等待声明的渲染元素超时") from exc
            rendered = await self._snapshot(page, source, response, stop_on_access)
            if rendered is not None:
                details["rendered_rows"] = len(rendered.select(rule.rows or "html"))
            return rendered
        finally:
            try:
                await context.unroute_all(behavior="wait")
            finally:
                details["blocked_resources"] = dict(blocked)
                await context.close()

    async def _snapshot(self, page, source, response, stop_on_access) -> Response | None:
        if not _same_document(page.url, source):
            raise RenderFailure("render_page_changed", "浏览器页面地址偏离已检查的文档")
        body = (await page.content()).encode("utf-8")
        if stop_on_access(body):
            return None
        if len(body) > self.job.max_body_bytes:
            raise RenderFailure("render_body_limit", "渲染后 HTML 超过正文大小限制")
        return replace(response, body=body, fetcher="scoped-render",
                       headers={"content-type": "text/html; charset=utf-8"}, encoding="utf-8")

    async def _render_json_pages(self, page, pager, source, response, rule,
                                 opts, details, stop_on_access) -> Response | None:
        prior_records = []
        wait_ms = opts.timeout_seconds * 1000
        while True:
            try:
                batch = await pager.wait(opts.timeout_seconds)
                expected = len(prior_records) + batch.count
                if expected:
                    await page.locator(opts.wait_for).first.wait_for(state="attached", timeout=wait_ms)
                    await page.wait_for_function(
                        "p => document.querySelectorAll(p.selector).length >= p.count",
                        arg={"selector": rule.rows, "count": expected}, timeout=wait_ms,
                    )
            except (self._timeout, JsonPageFailure) as exc:
                if _same_document(page.url, source) and stop_on_access((await page.content()).encode("utf-8")):
                    return None
                if isinstance(exc, JsonPageFailure):
                    raise
                raise RenderFailure("render_json_rows_timeout", "JSON 已响应，等待本页记录进入 DOM 超时") from exc

            rendered = await self._snapshot(page, source, response, stop_on_access)
            if rendered is None:
                return None
            try:
                records = extract(self.job, rendered).records
            except (ValueError, TypeError) as exc:
                raise RenderFailure("render_json_rows_invalid", str(exc)) from exc
            details["rendered_rows"] = len(records)
            if len(records) != expected or records[:len(prior_records)] != prior_records:
                raise RenderFailure("render_json_rows_mismatch", "接口条数与 DOM 不一致或已验证记录发生变化")
            if batch.keys is not None and tuple(key for key, _ in records[len(prior_records):]) != batch.keys:
                raise RenderFailure("json_cursor_dom_keys", "渲染出的业务键与 JSON 分页不一致")
            pager.confirm(batch)
            if not batch.has_next:
                return rendered
            if pager.number >= pager.options.max_pages:
                if batch.snapshot is not None:
                    raise RenderFailure("json_cursor_page_limit", "达到最大页数时快照仍有后续游标")
                return rendered
            prior_records = records
            pager.advance(batch)
            await page.evaluate("""() => {
                const before = window.scrollY;
                window.scrollTo(0, document.documentElement.scrollHeight);
                if (window.scrollY === before) window.dispatchEvent(new Event("scroll"));
            }""")

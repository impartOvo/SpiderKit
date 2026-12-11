"""浏览器触发的同源 JSON 分页及单文档断点。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import sqlite3
from typing import Awaitable, Callable
from urllib.parse import parse_qsl, urlencode

import httpx

from ..core.models import Response
from ..fetch.base import FetchError
from .spec import JsonCursor, JsonPagination


class JsonPageFailure(FetchError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class JsonCheckpoints:
    """在现有任务数据库内保存已核对的 JSON 响应，按文档和 URL 隔离。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS concept_render_json (
                document TEXT NOT NULL, url TEXT NOT NULL, content_type TEXT NOT NULL,
                body BLOB NOT NULL, PRIMARY KEY (document, url)
            )
        """)
        self.db.commit()

    def read(self, document: str, url: str) -> tuple[str, bytes] | None:
        return self.db.execute(
            "SELECT content_type, body FROM concept_render_json WHERE document=? AND url=?",
            (document, url),
        ).fetchone()

    def write(self, document: str, url: str, content_type: str, body: bytes) -> None:
        with self.db:
            self.db.execute("INSERT INTO concept_render_json VALUES (?, ?, ?, ?)",
                            (document, url, content_type, body))


@dataclass
class JsonPage:
    url: str
    content_type: str
    body: bytes
    count: int
    has_next: bool
    replayed: bool
    next_cursor: str | None = None
    snapshot: str | None = None
    keys: tuple[str, ...] | None = None


class JsonPager:
    def __init__(self, options: JsonPagination, checkpoints: JsonCheckpoints,
                 document: str, emit: Callable[..., None]) -> None:
        self.options = options
        self.checkpoints = checkpoints
        self.document = document
        self.emit = emit
        self.number = 1
        self.cursor: str | None = None
        self.snapshot: str | None = None
        self.confirmed_cursors: set[str] = set()
        self.confirmed_keys: set[str] = set()
        self.first_page_keys: set[str] | None = None
        self.page: JsonPage | None = None
        self.error: JsonPageFailure | None = None
        self.ready = asyncio.Event()
        self._lock = asyncio.Lock()

    def _query(self) -> list[tuple[str, str]]:
        if self.options.cursor is None:
            return [(self.options.query_key, str(self.number))]
        return [] if self.cursor is None else [(self.options.query_key, self.cursor)]

    def _matches(self, url: httpx.URL) -> bool:
        if url.path != self.options.path:
            return False
        try:
            query = parse_qsl(url.query.decode("ascii"), keep_blank_values=True,
                              strict_parsing=self.options.cursor is not None, errors="strict")
        except ValueError:
            return False
        return query == self._query()

    def _validate_cursor(self, config: JsonCursor, payload: dict,
                         items: list[dict]) -> tuple[str, str | None, tuple[str, ...]]:
        snapshot = payload.get(config.snapshot_field)
        if not isinstance(snapshot, str) or not snapshot.strip():
            raise JsonPageFailure("json_cursor_snapshot_required", "接口没有可核对的快照版本")
        if self.snapshot is not None and snapshot != self.snapshot:
            raise JsonPageFailure("json_cursor_snapshot_changed", "接口快照版本与已保存断点不同")

        next_cursor = payload.get(config.next_field)
        if config.next_field not in payload or next_cursor is not None and (
            not isinstance(next_cursor, str) or not next_cursor.strip() or not next_cursor.isprintable()
        ):
            raise JsonPageFailure("json_cursor_invalid", "接口须返回后续游标字符串或 null")
        if next_cursor is not None and (next_cursor == self.cursor or next_cursor in self.confirmed_cursors):
            raise JsonPageFailure("json_cursor_loop", "接口返回了已使用的后续游标")
        if next_cursor is not None and not items:
            raise JsonPageFailure("json_shape", "存在后续游标时本页须包含记录")

        keys = []
        for row in items:
            key = row.get(config.key_field)
            if type(key) not in {str, int} or isinstance(key, str) and not key.strip():
                raise JsonPageFailure("json_cursor_item_key", "分页记录缺少稳定业务键")
            keys.append(str(key))
        distinct_keys = set(keys)
        if self.cursor is not None and len(distinct_keys) == len(keys) and distinct_keys == self.first_page_keys:
            raise JsonPageFailure("json_cursor_rewound", "续页返回了已确认的首屏记录，保留原断点")
        if len(keys) != len(distinct_keys) or not self.confirmed_keys.isdisjoint(distinct_keys):
            raise JsonPageFailure("json_cursor_duplicate_key", "分页响应重复返回了同一业务键")

        return snapshot, next_cursor, tuple(keys)

    def _validate(self, url: str, content_type: str, body: bytes, replayed: bool) -> JsonPage:
        media = content_type.partition(";")[0].strip().lower()
        if media != "application/json" and not media.endswith("+json"):
            raise JsonPageFailure("json_media_type", "分页接口未返回 JSON 类型")
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise JsonPageFailure("json_invalid", "分页接口的 JSON 无法解析") from exc
        if not isinstance(payload, dict):
            raise JsonPageFailure("json_shape", "分页接口根节点须为对象")
        items = payload.get(self.options.items_field)
        if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
            raise JsonPageFailure("json_shape", "分页接口的记录须为对象数组")

        if self.options.cursor is not None:
            snapshot, next_cursor, keys = self._validate_cursor(self.options.cursor, payload, items)
            return JsonPage(url, content_type, body, len(items), next_cursor is not None, replayed,
                            next_cursor=next_cursor, snapshot=snapshot, keys=keys)

        number = payload.get(self.options.page_field)
        if type(number) is not int or number != self.number:
            raise JsonPageFailure("json_page_mismatch", "分页响应页码与浏览器请求不符")
        has_next = payload.get(self.options.has_next_field)
        if type(has_next) is not bool or (has_next and not items):
            raise JsonPageFailure("json_shape", "分页接口的记录或后页标记不符合配置")
        return JsonPage(url, content_type, body, len(items), has_next, replayed)

    async def load(self, url: httpx.URL,
                   fetch_resource: Callable[[str, str], Awaitable[Response | None]]) -> JsonPage | None:
        if not self._matches(url):
            return None
        async with self._lock:
            if not self._matches(url):
                return None
            if self.ready.is_set():
                return self.page
            address = str(url)
            checkpoint_url = address
            purpose = "json"
            if self.options.cursor is not None:
                # 检查点以已核准的查询值识别，实际请求保留浏览器原始编码。
                query = urlencode(self._query()).encode("ascii")
                checkpoint_url = str(url.copy_with(path=self.options.path, query=query or None))
                purpose = "json_cursor"
            try:
                saved = self.checkpoints.read(self.document, checkpoint_url)
                if saved is not None:
                    content_type, body = saved
                else:
                    resource = await fetch_resource(address, purpose)
                    if resource is None:
                        raise JsonPageFailure("json_unavailable", "分页接口没有可用响应")
                    content_type = resource.headers.get("content-type", "")
                    body = resource.body
                self.page = self._validate(checkpoint_url, content_type, body, saved is not None)
            except JsonPageFailure as exc:
                self.error = exc
            except FetchError as exc:
                self.error = JsonPageFailure("json_unavailable", str(exc))
            except sqlite3.Error:
                self.error = JsonPageFailure("json_checkpoint_read", "读取 JSON 断点失败")
            self.ready.set()
            return self.page

    async def wait(self, timeout_seconds: float) -> JsonPage:
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=timeout_seconds)
        except TimeoutError as exc:
            raise JsonPageFailure("json_request_timeout", "等待页面 JS 触发分页请求超时") from exc
        if self.error is not None:
            raise self.error
        if self.page is None:
            raise JsonPageFailure("json_unavailable", "分页接口没有可用响应")
        return self.page

    def confirm(self, page: JsonPage) -> None:
        if not page.replayed:
            try:
                self.checkpoints.write(self.document, page.url, page.content_type, page.body)
            except sqlite3.Error as exc:
                raise JsonPageFailure("json_checkpoint_write", "写入 JSON 断点失败") from exc
        self.emit("json_page_replayed" if page.replayed else "json_page_checkpointed",
                  fingerprint=self.document, page=self.number, path=self.options.path,
                  pagination="cursor" if page.snapshot is not None else "page",
                  records=page.count, has_next=page.has_next)

    def advance(self, page: JsonPage) -> None:
        if self.cursor is not None:
            self.confirmed_cursors.add(self.cursor)
        if page.keys is not None:
            if self.number == 1:
                self.first_page_keys = set(page.keys)
            self.confirmed_keys.update(page.keys)
        self.cursor = page.next_cursor
        self.snapshot = page.snapshot
        self.number += 1
        self.page = None
        self.error = None
        self.ready.clear()

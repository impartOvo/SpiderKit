"""可声明的采集范围、运行参数和解析规则。"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from urllib.parse import unquote

import httpx
from cssselect import GenericTranslator

from ..core.request_storage import FrontierError, check_request_url


_LOOPBACK = {"127.0.0.1", "::1"}


def request_url(value: str) -> httpx.URL:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value) or "\\" in value:
        raise ValueError("无效 URL")
    try:
        url = httpx.URL(value).copy_with(fragment=None)
        check_request_url(str(url))
    except (httpx.InvalidURL, FrontierError) as exc:
        raise ValueError("无效 URL 或包含认证信息") from exc
    if url.scheme not in {"https", "http"} or not url.host:
        raise ValueError("只接受绝对 HTTP(S) URL")
    if url.scheme == "http" and url.host not in _LOOPBACK:
        raise ValueError("HTTP 仅用于本机回环测试，其他来源使用 HTTPS")
    raw_path = url.raw_path.partition(b"?")[0].decode("ascii")
    path = unquote(raw_path, errors="strict")
    if ("\\" in path or unquote(path) != path or path.count("/") != raw_path.count("/")
            or any(ord(c) < 32 for c in path) or any(p in {".", ".."} for p in path.split("/"))):
        raise ValueError("URL 路径含歧义编码")
    return url


def origin_of(url: httpx.URL) -> str:
    return f"{url.scheme}://{url.netloc.decode('ascii')}"


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _number(config: dict, name: str, default: int | float, low: int,
            high: int) -> int | float:
    value = config.get(name, default)
    valid_type = type(value) is int if type(default) is int else type(value) in {float, int}
    if not valid_type or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"{name} 必须在 {low} 到 {high} 范围内")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 需要非空字符串")
    return value


def _prefix(value: object) -> str:
    path = _text(value, "路径前缀")
    if not path.startswith("/") or any(c in path for c in "?#\\%") or any(
        part in {"..", "."} for part in path.split("/")
    ):
        raise ValueError("路径前缀需要以 / 开头，且使用明确路径")
    return path.rstrip("/") or "/"


@dataclass(frozen=True)
class JsonCursor:
    next_field: str
    snapshot_field: str
    key_field: str

    @classmethod
    def from_dict(cls, raw: dict, items_field: str) -> JsonCursor:
        if not isinstance(raw, dict) or set(raw) - {"next_field", "snapshot_field", "key_field"}:
            raise ValueError("json_pagination.cursor 包含未知字段")
        next_field = _text(raw.get("next_field", "next_cursor"), "cursor.next_field")
        snapshot_field = _text(raw.get("snapshot_field", "snapshot"), "cursor.snapshot_field")
        if len({items_field, next_field, snapshot_field}) != 3:
            raise ValueError("记录、后续游标、快照字段须分别声明")
        return cls(next_field, snapshot_field, _text(raw.get("key_field", "id"), "cursor.key_field"))


@dataclass(frozen=True)
class JsonPagination:
    path: str
    query_key: str
    page_field: str
    items_field: str
    has_next_field: str
    max_pages: int
    cursor: JsonCursor | None = None

    @classmethod
    def from_dict(cls, raw: dict) -> JsonPagination:
        if not isinstance(raw, dict) or set(raw) - {
            "path", "query_key", "page_field", "items_field", "has_next_field", "max_pages", "cursor",
        }:
            raise ValueError("json_pagination 包含未知字段")
        items_field = _text(raw["items_field"], "json_pagination.items_field")
        cursor = JsonCursor.from_dict(raw["cursor"], items_field) if "cursor" in raw else None
        if cursor is not None and {"page_field", "has_next_field"}.intersection(raw):
            raise ValueError("游标分页通过游标标记继续，不能同时配置页码或后页标记字段")
        query_key = _text(raw.get("query_key", "cursor" if cursor else "page"), "json_pagination.query_key")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", query_key):
            raise ValueError("json_pagination.query_key 需要普通查询参数名")
        return cls(
            _prefix(raw["path"]), query_key,
            _text(raw.get("page_field", "page"), "json_pagination.page_field"),
            items_field, _text(raw.get("has_next_field", "has_next"), "json_pagination.has_next_field"),
            _number(raw, "max_pages", 2, 1, 20), cursor,
        )


@dataclass(frozen=True)
class RenderOptions:
    wait_for: str
    timeout_seconds: float
    script_paths: tuple[str, ...]
    json_pagination: JsonPagination | None = None

    @classmethod
    def from_dict(cls, raw: dict) -> RenderOptions:
        if not isinstance(raw, dict) or set(raw) - {
            "wait_for", "timeout_seconds", "script_paths", "json_pagination",
        }:
            raise ValueError("render 包含未知字段")
        selector = _text(raw.get("wait_for"), "render.wait_for")
        GenericTranslator().css_to_xpath(selector)
        scripts = raw.get("script_paths", [])
        if not isinstance(scripts, list):
            raise ValueError("render.script_paths 需要绝对路径列表")
        pagination = JsonPagination.from_dict(raw["json_pagination"]) if "json_pagination" in raw else None
        return cls(selector, _number(raw, "timeout_seconds", 8.0, 0.1, 60),
                   tuple(dict.fromkeys(_prefix(script) for script in scripts)), pagination)


@dataclass(frozen=True)
class Rule:
    path: str
    kind: str
    rows: str | None
    fields: dict
    key: str
    required: tuple[str, ...]
    follow: str | None
    allow_empty: bool
    render: RenderOptions | None = None

    @classmethod
    def from_dict(cls, raw: dict) -> Rule:
        if not isinstance(raw, dict) or set(raw) - {
            "path", "format", "rows", "fields", "key", "required", "follow", "allow_empty", "render",
        }:
            raise ValueError("规则包含未知字段")
        path = _prefix(raw["path"])
        kind = raw["format"]
        if kind not in ("html", "json"):
            raise ValueError(f"{path} 的 format 应为 html 或 json")
        rows = raw.get("rows")
        follow = raw.get("follow")
        fields = raw["fields"]
        key = _text(raw["key"], "key")
        required = raw.get("required", [])
        if not isinstance(fields, dict) or key not in fields:
            raise ValueError(f"{path} 的 key 必须在 fields 中声明")
        if not isinstance(required, list) or any(
            not isinstance(name, str) or name not in fields for name in required
        ):
            raise ValueError(f"{path} 的 required 必须引用 fields")
        allow_empty = raw.get("allow_empty", False)
        if type(allow_empty) is not bool:
            raise ValueError("allow_empty 必须是布尔值")
        css = GenericTranslator()
        for selector, label in ((rows, "rows"), (follow, "follow")):
            if selector is not None:
                _text(selector, label)
                if kind == "html":
                    css.css_to_xpath(selector)
        for name, field in fields.items():
            _text(name, "字段名")
            if kind == "json":
                _text(field, name)
            else:
                if not isinstance(field, dict) or set(field) - {"css", "attr"}:
                    raise ValueError(f"HTML 字段 {name} 只接受 css、attr")
                if "css" in field:
                    css.css_to_xpath(_text(field["css"], name))
                if "attr" in field:
                    _text(field["attr"], name)
        render = None
        if "render" in raw:
            if kind != "html":
                raise ValueError("render 只能写在 HTML 规则中")
            render = RenderOptions.from_dict(raw["render"])
            if render.json_pagination is not None and rows is None:
                raise ValueError("JSON 分页规则需要 rows 选择器")
        return cls(path, kind, rows, fields, key, tuple(dict.fromkeys([key, *required])),
                   follow, allow_empty, render)


@dataclass(frozen=True)
class Job:
    digest: str
    scope: dict[str, tuple[str, ...]]
    seeds: tuple[str, ...]
    rules: tuple[Rule, ...]
    concurrency: int
    min_interval: float
    max_requests: int
    max_depth: int
    max_redirects: int
    timeout_seconds: float
    max_body_bytes: int

    @classmethod
    def load(cls, path: Path) -> Job:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or set(raw) - {
            "scope", "seeds", "rules", "concurrency", "min_interval", "max_requests",
            "max_depth", "max_redirects", "timeout_seconds", "max_body_bytes",
        }:
            raise ValueError("任务配置包含未知字段")
        scope = {}
        if not isinstance(raw["scope"], dict) or not raw["scope"]:
            raise ValueError("scope 必须声明来源及路径前缀")
        for origin, paths in raw["scope"].items():
            url = request_url(origin)
            if url.raw_path != b"/" or not isinstance(paths, list) or not paths:
                raise ValueError("scope 的键必须是来源地址，值必须是路径前缀列表")
            scope[origin_of(url)] = tuple(_prefix(prefix) for prefix in paths)
        if not isinstance(raw["seeds"], list) or not raw["seeds"]:
            raise ValueError("seeds 需要至少一个种子 URL")
        if not isinstance(raw["rules"], list) or not raw["rules"]:
            raise ValueError("rules 需要至少一条解析规则")
        rules = tuple(sorted((Rule.from_dict(rule) for rule in raw["rules"]),
                             key=lambda rule: len(rule.path), reverse=True))
        if len({rule.path for rule in rules}) != len(rules):
            raise ValueError("rules 的路径前缀需要唯一")
        remote = any(request_url(origin).host not in _LOOPBACK for origin in scope)
        delay = _number(raw, "min_interval", 1.5 if remote else 0.0, 0, 60)
        if remote and delay < 1.0:
            raise ValueError("概念版的非回环来源间隔至少 1 秒")
        digest = sha256(json.dumps(raw, sort_keys=True, allow_nan=False).encode()).hexdigest()
        config = cls(
            digest, scope, tuple(str(request_url(url)) for url in raw["seeds"]), rules,
            _number(raw, "concurrency", 1, 1, 8), delay,
            _number(raw, "max_requests", 100, 1, 5000),
            _number(raw, "max_depth", 12, 0, 1000),
            _number(raw, "max_redirects", 4, 0, 10),
            _number(raw, "timeout_seconds", 8.0, 0.1, 120),
            _number(raw, "max_body_bytes", 2097152, 1024, 16 * 1024 * 1024),
        )
        for seed in config.seeds:
            if not config.permits(seed):
                raise ValueError("种子超出 scope")
            config.rule_for(seed)
        return config

    def permits(self, value: str, *, robots: bool = False) -> bool:
        try:
            url = request_url(value)
        except ValueError:
            return False
        paths = self.scope.get(origin_of(url), ())
        if robots:
            return bool(paths) and url.raw_path == b"/robots.txt"
        return any(_under(url.path, prefix) for prefix in paths)

    def matching_rule(self, value: str) -> Rule | None:
        path = request_url(value).path
        return next((rule for rule in self.rules if _under(path, rule.path)), None)

    def rule_for(self, value: str) -> Rule:
        rule = self.matching_rule(value)
        if rule is None:
            raise ValueError(f"路径 {request_url(value).path} 没有解析规则")
        return rule

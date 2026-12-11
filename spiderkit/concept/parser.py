"""HTML 和 JSON 共用同一个记录与后续 URL 契约。"""
from __future__ import annotations

from dataclasses import dataclass
import json
from urllib.parse import urljoin

from ..core.models import Request, Response
from ..core.spider import Spider
from .http import visible_url
from .spec import Job, Rule, request_url


@dataclass
class Extraction:
    rule: Rule
    records: list[tuple[str, dict]]
    links: list[str]
    empty_page: dict | None = None


class EmptyPage(ValueError):
    def __init__(self, rule: Rule, detail: dict) -> None:
        super().__init__(f"规则 {rule.path} 没有匹配到记录")
        self.detail = detail


def _empty_detail(rule: Rule, response: Response) -> dict:
    detail = {"rule": rule.path, "format": rule.kind, "body_bytes": len(response.body),
              "rows_matched": 0, "allow_empty": rule.allow_empty}
    if not response.body.strip():
        detail["likely_cause"] = "empty_body"
    elif rule.kind == "json":
        detail["likely_cause"] = "empty_collection"
    else:
        scripts = len(response.select("script"))
        detail["script_count"] = scripts
        detail["likely_cause"] = "check_rendering_or_selector" if scripts else "check_selector_or_empty_source"
    return detail


def _cell(row, field: dict) -> str | None:
    nodes = row.css(field["css"]) if "css" in field else [row]
    if not nodes:
        return None
    node = nodes[0]
    text = node.get(field["attr"]) if "attr" in field else node.text_content()
    return " ".join(text.split()) if text is not None else None


def _json_value(data: object, path: str):
    for key in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def extract(job: Job, response: Response) -> Extraction:
    rule = job.rule_for(response.url)
    media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if rule.kind == "html":
        if media and media not in {"text/html", "application/xhtml+xml"}:
            raise ValueError(f"规则 {rule.path} 预期 HTML，实际类型为 {media}")
        if not response.body.strip():
            raise EmptyPage(rule, _empty_detail(rule, response))
        rows = response.select(rule.rows or "html")
        fields = [{name: _cell(row, spec) for name, spec in rule.fields.items()} for row in rows]
        links = [node.get("href") for node in response.select(rule.follow)] if rule.follow else []
    else:
        if media and media != "application/json" and not media.endswith("+json"):
            raise ValueError(f"规则 {rule.path} 预期 JSON，实际类型为 {media}")
        if not response.body.strip():
            raise EmptyPage(rule, _empty_detail(rule, response))
        document = response.json()
        rows = _json_value(document, rule.rows) if rule.rows else document
        if rule.rows and not isinstance(rows, list):
            raise ValueError(f"规则 {rule.path} 的 rows 路径没有返回数组")
        if not isinstance(rows, list):
            rows = [rows]
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"规则 {rule.path} 的记录需要 JSON 对象")
        fields = [{name: _json_value(row, spec) for name, spec in rule.fields.items()} for row in rows]
        following = _json_value(document, rule.follow) if rule.follow else None
        links = following if isinstance(following, list) else [following]
    empty_page = _empty_detail(rule, response) if not fields else None
    if empty_page is not None and not rule.allow_empty:
        raise EmptyPage(rule, empty_page)

    records = []
    seen_keys: dict[str, int] = {}
    for line, data in enumerate(fields, 1):
        missing = [
            name for name in rule.required
            if data.get(name) is None or isinstance(data[name], str) and not data[name].strip()
        ]
        if missing:
            raise ValueError(f"规则 {rule.path} 第 {line} 条缺少必需字段 {missing}")
        key = data[rule.key]
        if type(key) not in {str, int}:
            raise ValueError(f"规则 {rule.path} 第 {line} 条的业务键须为字符串或整数")
        # 业务键必须在本页内唯一。重复时静默去重会悄悄吞掉数据
        # （实测 quotes 页 10 条引用按 author 去重后只剩 8 条，且无任何提示），
        # 这里改为显式报错，把"key 选错"暴露在配置阶段。
        key_text = str(key)
        if key_text in seen_keys:
            raise ValueError(
                f"规则 {rule.path} 第 {line} 条业务键 {key_text!r} 与第 "
                f"{seen_keys[key_text]} 条重复，请改用本页唯一的字段作为 key")
        seen_keys[key_text] = line
        json.dumps(data, ensure_ascii=False, allow_nan=False)  # 校验整页后再交给输出层
        records.append((key_text, data))

    targets = []
    for link in links:
        if link is None or link == "":
            continue
        if not isinstance(link, str):
            raise ValueError(f"规则 {rule.path} 的后续链接须为字符串")
        try:
            targets.append(urljoin(response.url, link.strip()))
        except ValueError:
            targets.append("(invalid URL)")
    return Extraction(rule, records, targets, empty_page)


class JobSpider(Spider):
    name = "concept_v01"

    def __init__(self, job, emit):
        super().__init__()
        self.job = job
        self.emit = emit
        self.start_urls = list(job.seeds)
        self.max_depth = job.max_depth

    def parse(self, response: Response):
        provenance = {"url": visible_url(response.url),
                      "fingerprint": response.request.fingerprint()}
        try:
            result = extract(self.job, response)
        except (ValueError, TypeError) as exc:
            if isinstance(exc, EmptyPage):
                self.emit("empty_page", **provenance, **exc.detail)
            self.emit("parse_error", **provenance, reason=str(exc))
            raise
        if result.empty_page is not None:
            self.emit("empty_page", **provenance, **result.empty_page)
        self.emit("parsed", **provenance, rule=result.rule.path, records=len(result.records),
                  links=len(result.links))
        for key, values in result.records:
            yield self.item(collection=result.rule.path, key=key, values=values,
                            source_url=response.url)
        for url in result.links:
            if self.job.permits(url):
                yield Request(str(request_url(url)))
            else:
                self.emit("scope_skip", url=visible_url(url), source="link",
                          from_url=provenance["url"], fingerprint=provenance["fingerprint"])

    def on_error(self, req, exc):
        self.emit("request_error", url=visible_url(req.url), fingerprint=req.fingerprint(),
                  reason=str(exc), error=type(exc).__name__)

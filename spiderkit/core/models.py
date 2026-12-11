"""核心数据结构：Request / Response / Item。

三者是所有组件之间唯一的数据契约：
  Spider 产出 Request 和 Item，Engine 只认这两个类型，Fetcher 只吃 Request 吐 Response。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

# ---------------------------------------------------------------- Request


@dataclass(slots=True)
class Request:
    url: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] | None = None
    data: Any = None
    json_body: Any = None
    # 透传字段：解析函数从这里拿上下文（页码、父级分类、翻页游标……）
    meta: dict[str, Any] = field(default_factory=dict)
    # 数值越小越先抓；0 最高
    priority: int = 100
    # 置 True 则跳过去重表（翻页递增、需要重放的请求）
    dont_filter: bool = False
    # 置 True 则强制走浏览器链路，忽略 fetch.chain
    need_browser: bool = False
    # 指定 Spider 上哪个方法处理响应，None 用 default_callback
    callback: str | None = None
    # 引擎内部重试计数，用户不用管
    retries: int = 0

    def __post_init__(self) -> None:
        # 合并完立即清空 params。否则 dataclasses.replace() 会再次执行 __post_init__，
        # 把同一组参数重复拼进 URL（实测 https://ex.com/a?p=1 → ?p=1&p=1&p=1）。
        if self.params:
            self.url = _merge_params(self.url, self.params)
            self.params = None

    @property
    def domain(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()

    def fingerprint(self) -> str:
        """去重指纹：method + 规范化 url + 请求体。"""
        body = ""
        if self.data is not None:
            body = json.dumps(self.data, sort_keys=True, default=str) if isinstance(
                self.data, (dict, list)) else str(self.data)
        elif self.json_body is not None:
            body = json.dumps(self.json_body, sort_keys=True, default=str)
        raw = f"{self.method.upper()} {normalize_url(self.url)} {body}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def replace(self, **kw: Any) -> "Request":
        """复制并覆盖部分字段，返回新 Request（不改原地，方便中间件级联）。

        用 dataclasses.replace 而不是手工 `Request(**self.__slots__)`：
          * __slots__ 是存储细节，子类的字段不一定出现在父类 slots 里
          * 手工构造会丢掉子类类型
        另外 headers / meta 必须换一份容器，否则中间件改副本会污染原请求。
        容器内的嵌套可变值由调用方按需自行复制。
        """
        import dataclasses
        if "headers" in kw and kw["headers"] is not None:
            kw["headers"] = dict(kw["headers"])
        if "meta" in kw and kw["meta"] is not None:
            kw["meta"] = dict(kw["meta"])
        if "headers" not in kw:
            kw["headers"] = dict(self.headers)
        if "meta" not in kw:
            kw["meta"] = dict(self.meta)
        return dataclasses.replace(self, **kw)


# ---------------------------------------------------------------- Response


@dataclass(slots=True)
class Response:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    request: Request
    elapsed: float = 0.0
    fetcher: str = ""
    encoding: str | None = None
    _text_cache: str | None = field(default=None, repr=False, compare=False)
    # 惰性构建的解析树。一个 Response 只在一个 worker 内同步使用，不加锁。
    # init=False 让它不参与 dataclasses.replace / 构造参数。
    _tree: Any = field(default=None, repr=False, compare=False, init=False)

    # -------- 基础

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        if self._text_cache is not None:
            return self._text_cache
        enc = self.encoding or self._guess_encoding()
        try:
            self._text_cache = self.body.decode(enc, errors="replace")
        except (LookupError, TypeError):
            self._text_cache = self.body.decode("utf-8", errors="replace")
        return self._text_cache

    def _guess_encoding(self) -> str:
        ctype = ""
        for k, v in self.headers.items():
            if k.lower() == "content-type":
                ctype = v.lower()
                break
        for part in ctype.split(";")[1:]:
            part = part.strip()
            if part.startswith("charset="):
                return part.split("=", 1)[1].strip().strip('"\'')
        # 中文站大量 GBK/GB2312，先让 charset-normalizer 猜
        try:
            from charset_normalizer import from_bytes
            best = from_bytes(self.body[:8192]).best()
            if best and best.encoding:
                return best.encoding
        except Exception:
            pass
        head = self.body[:2048].decode("ascii", errors="ignore").lower()
        if "charset=gb" in head:
            return "gb18030"
        return "utf-8"

    def json(self) -> Any:
        return json.loads(self.text)

    # -------- 解析（惰性导入，缺库不影响其他环节）
    #
    # 返回统一的 Node 包装，屏蔽 selectolax / lxml 的差异。
    # CSS 选择器优先 selectolax（最快）→ lxml+cssselect → 内置转换器（零依赖）。

    def _root(self):
        """惰性构建并缓存解析树。

        修了两件事：
          1. 编码必须与 `.text` 用同一套推断。旧代码固定 utf-8，GBK 页面会直接抛
             UnicodeDecodeError（比"选择器为空"严重得多）。
          2. 缓存。旧代码每次 select() 都重新解析 HTML，一页调 5 次就解析 5 次。
        """
        if self._tree is not None:
            return self._tree
        from lxml import etree
        enc = self.encoding or self._guess_encoding()
        try:
            self._tree = etree.fromstring(
                self.body, etree.HTMLParser(encoding=enc, recover=True))
        except Exception:
            # 编码猜错时兜底：先自己解码（替换非法字节），再交给 lxml
            text = self.body.decode(enc, errors="replace")
            self._tree = etree.fromstring(text, etree.HTMLParser(recover=True))
        return self._tree

    def select(self, css: str) -> list:
        from ..parse import Node
        try:
            from selectolax.parser import HTMLParser
            return [Node(n) for n in HTMLParser(self.body).css(css)]
        except ImportError:
            pass
        root = self._root()
        try:
            return [Node(n) for n in root.cssselect(css)]
        except ImportError:
            # 只有"没装 cssselect"才降级到手写转换器。
            # 其它异常（选择器写错）必须往外抛，不能被静默吞成"空结果"。
            from ..parse import css_to_xpath
            return [Node(n) for n in root.xpath(css_to_xpath(css))]

    def xpath(self, expr: str) -> list:
        from ..parse import Node, _Scalar
        hits = self._root().xpath(expr)
        return [Node(h) if hasattr(h, "xpath") else _Scalar(h) for h in hits]

    def soup(self):
        from bs4 import BeautifulSoup
        return BeautifulSoup(self.body, "lxml")

    def css_text(self, css: str, default: str = "") -> str:
        nodes = self.select(css)
        return nodes[0].text_content() if nodes else default

    def css_attr(self, css: str, attr: str, default: str = "") -> str:
        nodes = self.select(css)
        return (nodes[0].attributes.get(attr) or default) if nodes else default

    def css_attrs(self, css: str) -> list[str]:
        return [n.attributes.get("href", "") for n in self.select(css)]

    def follow(self, css: str, **kw: Any) -> list[Request]:
        """把页面上匹配的链接直接变成 Request 列表，省掉手写 urljoin。"""
        out: list[Request] = []
        for n in self.select(css):
            href = n.attributes.get("href")
            if href and not href.startswith(("javascript:", "mailto:", "#")):
                out.append(Request(urljoin(self.url, href), **kw))
        return out

    def main_text(self) -> dict[str, str]:
        """正文抽取：trafilatura → readability → 粗糙启发式，自动降级。"""
        from ..parse import extract_main_text
        return extract_main_text(self.body, self.url)

    def meta(self) -> dict[str, Any]:
        return self.request.meta


def _decode(body: bytes, encoding: str | None = None) -> str:
    return body.decode(encoding or "utf-8", errors="replace")


# ---------------------------------------------------------------- Item


@dataclass(slots=True)
class Item:
    data: dict[str, Any]
    spider: str = ""
    source_url: str = ""

    def __post_init__(self) -> None:
        # 先拷贝：`Item(data=existing)` 不应该把 `_source` 写进调用方的 dict。
        self.data = dict(self.data)
        if self.source_url and "_source" not in self.data:
            self.data["_source"] = self.source_url


# ---------------------------------------------------------------- helpers

# 注意：`from` 不在这里。不少中文站用 `?from=xxx` 做业务参数，
# 当成跟踪参数删掉会改变页面内容，也会让去重误合并。
_TRACKING = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "scm", "share_token", "gclid", "fbclid", "msclkid", "yclid",
}


def normalize_url(url: str) -> str:
    """去重前规范化：小写 host、去 fragment、去跟踪参数、sort query。"""
    try:
        p = urlsplit(url)
    except ValueError:
        return url
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in _TRACKING]
    q.sort()
    path = p.path or "/"
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urlencode(q), ""))


def _merge_params(url: str, params: dict[str, Any]) -> str:
    p = urlsplit(url)
    old = parse_qsl(p.query, keep_blank_values=True)
    new = [(k, str(v)) for k, v in params.items()]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(old + new), p.fragment))


def ensure_request(x: Any, base_url: str = "") -> Request | None:
    """容错：解析函数里返回 str/dict 也接住。"""
    if isinstance(x, Request):
        return x
    if isinstance(x, str):
        return Request(url=urljoin(base_url, x) if base_url else x)
    return None


def ensure_item(x: Any, spider: str = "") -> Item | None:
    if isinstance(x, Item):
        return x
    if isinstance(x, dict):
        return Item(data=dict(x), spider=spider)
    return None

"""Spider 基类 —— 用户唯一需要继承的类。

约定：
  start_requests()  产出初始 Request
  parse(response)   处理响应，yield Request / Item / dict
  需要的类属性在上面声明，引擎会自动读取（并发、延迟、域名白名单……）

原则：Spider 里不出现 requests / urllib / playwright，
      只出现 Request / Item / Response —— 基础设施全部下沉到框架层。
"""
from __future__ import annotations

from typing import Any, Iterable, Iterator

from .models import Item, Request, Response


class Spider:
    # ---- 身份
    name: str = "spider"
    start_urls: list[str] = []

    # ---- 抓取策略（覆盖全局 settings，None = 用全局）
    concurrency: int | None = None
    per_domain_delay: float | None = None
    timeout: float | None = None
    max_depth: int | None = None

    # ---- 边界
    # 注意：这些是**类属性**，可变容器会被所有子类共享。构造时复制到实例。
    allowed_domains: list[str] = []     # 空 = 不限制（首域名会自动放行）
    deny_patterns: list[str] = []       # 正则，命中即丢弃
    allow_patterns: list[str] = []      # 非空时，只有命中的才抓

    # ---- 行为
    default_callback: str = "parse"
    force_browser: bool = False         # 整站都要渲染

    def __init__(self) -> None:
        # 把类属性上的可变容器搬到实例，避免一个蜘蛛 append 污染整个类
        self.start_urls = list(type(self).start_urls)
        self.allowed_domains = list(type(self).allowed_domains)
        self.deny_patterns = list(type(self).deny_patterns)
        self.allow_patterns = list(type(self).allow_patterns)

    # ---- 生命周期钩子
    def start_requests(self) -> Iterable[Request]:
        for u in self.start_urls:
            yield Request(url=u, meta={"depth": 0}, priority=0)

    def parse(self, response: Response) -> Iterator[Any]:
        raise NotImplementedError(f"{type(self).__name__}.parse 未实现")

    def on_start(self, engine: Any) -> None: ...
    def on_close(self, engine: Any) -> None: ...
    def on_error(self, req: Request, exc: Exception) -> None: ...

    # ---- 工具

    def item(self, **data: Any) -> Item:
        return Item(data=data, spider=self.name)

    def next_page(self, response: Response, css: str = "a.next",
                  max_pages: int = 0) -> Request | None:
        """通用翻页：自动 urljoin + depth+1 + priority 递减。

        默认选择器是 `a.next`，不是 `a.next::attr(href)` —— 后者是**伪元素**写法，
        标准 CSS 选择器引擎（cssselect）会直接报错，手写转换器也会解析成怪东西。
        需要取指定属性时用 `next_page_attr()`。
        """
        depth = int(response.meta().get("depth", 0))
        if max_pages and depth >= max_pages:
            return None
        href = self.next_page_attr(response, css, "href")
        if not href:
            return None
        from urllib.parse import urljoin
        return Request(
            url=urljoin(response.url, href),
            meta={**response.meta(), "depth": depth + 1},
            priority=max(0, 100 - depth - 1),
            headers={"Referer": response.url},
        )

    @staticmethod
    def next_page_attr(response: Response, css: str, attr: str = "href") -> str:
        """取第一个匹配元素的属性值；选择器无匹配时返回空串。"""
        nodes = response.select(css)
        if not nodes:
            return ""
        return (nodes[0].attributes.get(attr) or "").strip()

    def __repr__(self) -> str:
        return f"<Spider {self.name} start={len(self.start_urls)}>"

"""SpiderKit 测试版爬虫框架。

快速上手：

    from spiderkit import Spider, Response, Request, run

    class MySpider(Spider):
        name = "my"
        start_urls = ["https://example.com"]

        def parse(self, response: Response):
            yield self.item(title=response.css_text("h1"))

    run(MySpider)
"""
from __future__ import annotations

from .core.capability import probe, report, tier
from .core.dedup import build_dedup
from .core.engine import Engine
from .core.models import Item, Request, Response, normalize_url
from .core.pipeline import build_pipeline
from .core.settings import Settings
from .core.spider import Spider

__version__ = "0.1.0"

__all__ = [
    "Engine", "Spider", "Request", "Response", "Item",
    "Settings", "run", "probe", "tier", "report", "normalize_url",
    "build_dedup", "build_pipeline", "__version__",
]


def run(spider_cls_or_obj, settings_path: str | None = "settings.toml", **spider_kw) -> dict:
    """一行启动。传入类则自动实例化。"""
    spider = spider_cls_or_obj() if isinstance(spider_cls_or_obj, type) else spider_cls_or_obj
    for k, v in spider_kw.items():
        setattr(spider, k, v)
    return Engine(spider, settings_path=settings_path).run()

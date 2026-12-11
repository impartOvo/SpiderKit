"""蜘蛛注册表。新增蜘蛛在这里挂一行即可被 CLI 发现。"""
from __future__ import annotations

from .demo import BooksSpider, QuotesSpider

SPIDERS = {
    "quotes": QuotesSpider,
    "books": BooksSpider,
}

__all__ = ["SPIDERS", "QuotesSpider", "BooksSpider"]

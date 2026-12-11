"""示例蜘蛛：quotes.toscrape.com

演示框架的四个核心能力：
  1. 翻页（next_page，自动带 depth / priority）
  2. 详情页二段抓取（列表页 -> 详情页，两个 callback）
  3. 结构化抽取（CSS 选择器 + 容错取值）
  4. 边界控制（allowed_domains + allow_patterns 挡住无关链接）
"""
from __future__ import annotations

from ..core.models import Item, Request, Response
from ..core.spider import Spider


class QuotesSpider(Spider):
    name = "quotes"
    start_urls = ["https://quotes.toscrape.com/"]
    allowed_domains = ["quotes.toscrape.com"]

    concurrency = 6
    per_domain_delay = 0.4
    max_depth = 3

    def start_requests(self):
        for u in self.start_urls:
            yield Request(url=u, meta={"depth": 0}, priority=0)

    # 列表页：抽引用摘要，顺手把作者详情页排进队列
    def parse(self, response: Response):
        depth = int(response.meta().get("depth", 0))
        cards = response.select("div.quote")

        for idx, card in enumerate(cards):
            text = _text(card, "span.text")
            author = _text(card, "small.author")
            tags = [t.text_content() for t in card.css("div.tags a.tag")]
            yield self.item(
                kind="quote",
                text=text,
                author=author,
                tags=tags,
                page=depth + 1,
                url=response.url,
            )
            # 只取前 3 条详情，示范二段抓取又不炸对方站
            if idx < 3:
                href = None
                for a in card.css("span a"):
                    h = a.attributes.get("href", "")
                    if h.startswith("/author/"):
                        href = h
                        break
                if href:
                    from urllib.parse import urljoin
                    yield Request(
                        url=urljoin(response.url, href),
                        callback="parse_author",
                        meta={"depth": depth + 1, "author": author, "referer": response.url},
                        priority=50,
                    )

        nxt = self.next_page(response, "li.next a")
        if nxt is not None:
            yield nxt

    # 详情页：作者生日 / 出生地 / 简介
    def parse_author(self, response: Response):
        m = response.meta()
        born = response.css_text("span.author-born-date")
        place = response.css_text("span.author-born-location")
        desc = response.css_text("div.author-description")
        yield self.item(
            kind="author",
            author=m.get("author", ""),
            born=born,
            born_location=place,
            description=desc[:300],
            url=response.url,
        )


class BooksSpider(Spider):
    """第二个示例：商品列表 + 分页，演示 CSV 落库和价格解析。"""

    name = "books"
    start_urls = ["https://books.toscrape.com/"]
    allowed_domains = ["books.toscrape.com"]
    concurrency = 8
    per_domain_delay = 0.3
    max_depth = 2

    def parse(self, response: Response):
        for card in response.select("article.product_pod"):
            title = _attr(card, "h3 a", "title")
            price_raw = _text(card, "p.price_color")
            rating = _attr(card, "p.star-rating", "class")
            link = _attr(card, "h3 a", "href")
            yield self.item(
                kind="book",
                title=title,
                price=_parse_price(price_raw),
                price_raw=price_raw,
                rating=rating.replace("star-rating", "").strip() if rating else "",
                link=link,
                url=response.url,
            )
        nxt = self.next_page(response, "li.next a")
        if nxt is not None:
            yield nxt


# ---------------------------------------------------------------- 抽取小工具


def _text(node, css: str) -> str:
    try:
        hit = node.css(css)
        if not hit:
            return ""
        n = hit[0]
        return (n.text_content() if hasattr(n, "text_content") else n.text or "").strip()
    except Exception:
        return ""


def _attr(node, css: str, attr: str) -> str:
    try:
        hit = node.css(css)
        if not hit:
            return ""
        n = hit[0]
        attrs = n.attributes if hasattr(n, "attributes") else n.attrib
        return (attrs.get(attr) or "").strip()
    except Exception:
        return ""


def _parse_price(raw: str) -> float | None:
    import re
    m = re.search(r"[\d.]+", raw or "")
    return float(m.group()) if m else None

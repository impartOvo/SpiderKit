"""加拿大女士泳装 Best Sellers 低压测试的本地榜单验证。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import csv
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from typing import NamedTuple
from urllib.parse import parse_qs, urljoin, urlsplit

from ..concept.interstitial import softwall_response
from ..core.models import Request, Response


_HEADING = re.compile(
    r"(?:amazon\s+)?best sellers in women['’]s "
    r"(?:recreational swimwear|swimsuits (?:&|and) cover[ -]?ups)",
    re.IGNORECASE,
)
_ASIN = re.compile(r"[A-Z0-9]{10}")
_PRICE = re.compile(r"(?:CA(?:D)?\s*)?\$\s*([0-9]+(?:,[0-9]{3})*\.[0-9]{2})", re.IGNORECASE)
_RATING = re.compile(r"([0-5](?:\.[0-9]+)?) out of 5 stars", re.IGNORECASE)
_RATING_COUNT = re.compile(r",\s*([0-9]+(?:,[0-9]{3})*) ratings?$", re.IGNORECASE)
_PAGES = (1, 2)
_RANKS = range(1, 101)
_CSV_FIELDS = ("rank", "asin", "title", "price_cad", "rating", "rating_count", "image_url",
               "product_url", "page", "observed_at", "source_url")


class BoardRow(NamedTuple):
    rank: int
    asin: str
    title: str
    price_cad: str | None
    rating: float | None
    rating_count: int | None
    image_url: str | None


def _page_ranks(page: int) -> range:
    return range(50 * (page - 1) + 1, 50 * page + 1)


def _rank_ranges(ranks) -> list[list[int]]:
    blocks = []
    for rank in sorted(ranks):
        if blocks and blocks[-1][1] + 1 == rank:
            blocks[-1][1] = rank
        else:
            blocks.append([rank, rank])
    return blocks


def _card_details(card) -> tuple[str | None, float | None, int | None, str | None]:
    amounts = card.css('.a-price .a-offscreen, [class*="p13n-sc-price"]')
    price = next((match[1].replace(",", "") for node in amounts
                  if (match := _PRICE.fullmatch(" ".join(node.text_content().split())))), None)
    stars = card.css(".a-icon-alt")
    rating = _RATING.fullmatch(" ".join(stars[0].text_content().split())) if stars else None
    score = float(rating[1]) if rating and float(rating[1]) <= 5 else None
    count = next((int(match[1].replace(",", "")) for node in card.css(".a-icon-row a[aria-label]")
                  if (match := _RATING_COUNT.search(node.get("aria-label") or ""))), None)
    pictures = card.css("img")
    image = (pictures[0].get("data-src") or pictures[0].get("src")) if pictures else None
    if image:
        try:
            parts = urlsplit(image)
            if parts.scheme != "https" or parts.hostname not in {
                "m.media-amazon.com", "images-na.ssl-images-amazon.com",
            }:
                image = None
        except ValueError:
            image = None
    return price, score, count, image



def _check_url(url: str, node: str, page: int | None) -> None:
    parts = urlsplit(url)
    pg = parse_qs(parts.query, keep_blank_values=True).get("pg", ["1"])
    path = rf"/(?:gp/bestsellers|(?:[^/]+/)?zgbs)/fashion/{node}(?:/ref=[^/]+)?/?"
    if (parts.scheme != "https" or parts.netloc.lower() != "www.amazon.ca"
            or not re.fullmatch(path, parts.path, re.IGNORECASE)
            or page is not None and pg != [str(page)]):
        label = f"第 {page} 页的最终 URL" if page is not None else "页面内 canonical URL"
        raise ValueError(f"{label} 不属于指定的 Amazon.ca 榜单节点或页码")


def _page_rows(url: str, body: bytes, page: int) -> list[BoardRow]:
    response = Response(url, 200, {}, body, Request(url))
    if not body.strip():
        raise ValueError("榜单页面为空")
    if softwall_response(response.status, "", body):
        raise ValueError("页面要求访问确认，停止验证")
    if response.select('form[action*="validateCaptcha"], input#captchacharacters'):
        raise ValueError("页面出现验证码，停止验证")
    headings = (" ".join(item.text_content().split())
                for item in response.select("h1, #zg_banner_text"))
    if not any(_HEADING.fullmatch(heading) for heading in headings):
        raise ValueError("页面标题无法确认是女士泳装 Best Sellers")
    for link in response.select('link[rel="canonical"][href]'):
        node = re.search(r"/fashion/([0-9]+)(?:/|$)", urlsplit(url).path, re.IGNORECASE)
        if node is None:
            raise ValueError("无法核对页面内 canonical 的榜单节点")
        _check_url(urljoin(url, link.get("href")), node[1], page=None)
    selected = response.select(".a-pagination .a-selected")
    if selected and selected[0].text_content().strip() != str(page):
        raise ValueError(f"页面内当前页码与第 {page} 页记录不符")

    observed_ranks = []
    rows = []
    invalid_cards = []
    for index, card in enumerate(response.select("#gridItemRoot"), start=1):
        rank_nodes = card.css(".zg-bdg-text")
        rank_text = rank_nodes[0].text_content().strip() if len(rank_nodes) == 1 else ""
        rank_match = re.fullmatch(r"#?\s*([1-9][0-9]{0,2})", rank_text)
        asins = {card.get("data-asin") or ""}
        asins.update(item.get("data-asin") or "" for item in card.css("[data-asin]"))
        asins.discard("")
        asin = next(iter(asins)) if len(asins) == 1 else ""
        if rank_match:
            observed_ranks.append(int(rank_match[1]))
        if not rank_match or not _ASIN.fullmatch(asin):
            invalid_cards.append(index)
            continue
        title_nodes = card.css('[class*="line-clamp"]')
        title = " ".join(title_nodes[0].text_content().split()) if title_nodes else ""
        rows.append(BoardRow(int(rank_match[1]), asin, title, *_card_details(card)))

    expected = _page_ranks(page)
    lower = expected.start
    actual = {row.rank for row in rows}
    duplicates = sorted(rank for rank, count in Counter(observed_ranks).items() if count > 1)
    repeated_asins = sorted(asin for asin, count in Counter(row.asin for row in rows).items()
                            if count > 1)
    problems = []
    if lower not in actual:
        problems.append(f"缺少起始排名 {lower}")
    in_range = actual.intersection(expected)
    prefix = set(range(lower, max(in_range, default=lower - 1) + 1))
    gaps = sorted(prefix - actual)
    if gaps:
        problems.append(f"缺少排名 {gaps}")
    out_of_range = sorted(set(observed_ranks) - set(expected))
    if out_of_range:
        problems.append(f"越界排名 {out_of_range}")
    if duplicates:
        problems.append(f"重复排名 {duplicates}")
    if repeated_asins:
        problems.append(f"重复 ASIN {repeated_asins}")
    if invalid_cards:
        problems.append(f"排名或 ASIN 无效的卡片序号 {invalid_cards}")
    if problems:
        raise ValueError("，".join(problems))
    return rows


def _accept_page(db: sqlite3.Connection, page: int, record: dict, directory: Path,
                 node: str) -> str:
    url = record["url"]
    _check_url(url, node, page)
    observed_at = record["observed_at"]
    if datetime.fromisoformat(observed_at).utcoffset() is None:
        raise ValueError("observed_at 必须包含时区")
    status = record["status"]
    if status != 200:
        raise ValueError(f"HTTP {status}，当前页未提交")
    body = (directory / record["html"]).read_bytes()
    source = (url, observed_at, sha256(body).hexdigest())
    saved = db.execute("SELECT url, observed_at, sha256 FROM ca_top100_pages WHERE page=?",
                       (page,)).fetchone()
    if saved is not None:
        if saved != source:
            raise ValueError("已提交页面与本次快照不一致，请使用原快照或新库")
        missing_details = db.execute("""
            SELECT 1 FROM ca_top100_items i
            LEFT JOIN ca_top100_details d ON d.rank = i.rank
            WHERE i.page = ? AND d.rank IS NULL LIMIT 1
        """, (page,)).fetchone()
        if missing_details is not None:
            rows = _page_rows(url, body, page)
            stored = set(db.execute("SELECT rank, asin FROM ca_top100_items WHERE page=?", (page,)))
            if stored != {(row.rank, row.asin) for row in rows}:
                raise ValueError("保存的排名与原始快照不一致，停止补填字段")
            with db:
                _write_details(db, rows)
        return "resumed"

    rows = _page_rows(url, body, page)
    prior_asins = {row[0] for row in db.execute("SELECT asin FROM ca_top100_items")}
    duplicated = sorted(prior_asins.intersection(row.asin for row in rows))
    if duplicated:
        raise ValueError(f"跨页重复 ASIN {duplicated}")
    with db:
        db.execute("INSERT INTO ca_top100_pages VALUES (?, ?, ?, ?)", (page, *source))
        db.executemany("INSERT INTO ca_top100_items VALUES (?, ?, ?, ?)",
                       ((row.rank, row.asin, row.title, page) for row in rows))
        _write_details(db, rows)
    return "committed"


def _write_details(db: sqlite3.Connection, rows: list[BoardRow]) -> None:
    db.executemany("INSERT OR IGNORE INTO ca_top100_details VALUES (?, ?, ?, ?, ?)",
                   ((row.rank, row.price_cad, row.rating, row.rating_count, row.image_url)
                    for row in rows))


def _excel_cell(value):
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


def _export_csv(path: Path, items: list[tuple]) -> None:
    temporary = NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", suffix=".tmp",
                                   dir=path.parent, delete=False)
    tmp_path = Path(temporary.name)
    try:
        with temporary as stream:
            writer = csv.writer(stream)
            writer.writerow(_CSV_FIELDS)
            for rank, asin, title, price, rating, count, image, page, observed_at, url in items:
                product = f"https://www.amazon.ca/dp/{asin}"
                writer.writerow(map(_excel_cell, (rank, asin, title, price, rating, count, image,
                                                  product, page, observed_at, url)))
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def verify_snapshot(manifest_path: Path, db_path: Path, *, csv_path: Path | None = None) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    snapshot, node, kind, pages = (manifest[key] for key in ("snapshot", "node", "kind", "pages"))
    if (not isinstance(snapshot, str) or not snapshot.strip() or not isinstance(node, str)
            or not re.fullmatch(r"[0-9]+", node) or kind not in ("captured", "synthetic")
            or not isinstance(pages, list) or len(pages) > len(_PAGES)):
        raise ValueError("需要快照名、数字节点、captured 或 synthetic 来源，以及最多两页的清单")

    if csv_path is not None:
        inputs = {db_path.resolve(), manifest_path.resolve()}
        inputs.update(
            (manifest_path.parent / page["html"]).resolve()
            for page in pages if isinstance(page, dict) and isinstance(page.get("html"), str)
        )
        if csv_path.resolve() in inputs:
            raise ValueError("CSV 路径不能与快照、清单或数据库相同")

    report = {"snapshot": snapshot, "node": node, "kind": kind, "pages": []}
    # 两页各自提交。页标记和该页商品共享一次 SQLite 事务。
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS ca_top100_snapshot (
                id INTEGER PRIMARY KEY CHECK(id=1), name TEXT, node TEXT, kind TEXT
            );
            CREATE TABLE IF NOT EXISTS ca_top100_pages (
                page INTEGER PRIMARY KEY, url TEXT, observed_at TEXT, sha256 TEXT
            );
            CREATE TABLE IF NOT EXISTS ca_top100_items (
                rank INTEGER PRIMARY KEY, asin TEXT UNIQUE NOT NULL, title TEXT, page INTEGER
            );
            CREATE TABLE IF NOT EXISTS ca_top100_details (
                rank INTEGER PRIMARY KEY REFERENCES ca_top100_items(rank),
                price_cad TEXT, rating REAL, rating_count INTEGER, image_url TEXT
            );
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO ca_top100_snapshot VALUES (1, ?, ?, ?)",
                       (snapshot, node, kind))
            identity = db.execute("SELECT name, node, kind FROM ca_top100_snapshot").fetchone()
            if identity != (snapshot, node, kind):
                raise ValueError("数据库已绑定另一份快照，请为当前快照使用新库")
        for page in _PAGES:
            entry = {"page": page}
            report["pages"].append(entry)
            try:
                if page > len(pages):
                    raise ValueError("缺少此页的快照记录")
                record = pages[page - 1]
                entry.update({key: record[key] for key in ("url", "observed_at", "status")})
                entry["result"] = _accept_page(db, page, record, manifest_path.parent, node)
            except KeyboardInterrupt:
                entry["result"] = "interrupted"
                break
            except (KeyError, TypeError, OSError, ValueError) as exc:
                entry.update(result="rejected", reason=str(exc))
                break
        items = db.execute("""
            SELECT i.rank, i.asin, i.title, d.price_cad, d.rating, d.rating_count, d.image_url,
                   i.page, p.observed_at, p.url
            FROM ca_top100_items i
            JOIN ca_top100_pages p ON p.page = i.page
            LEFT JOIN ca_top100_details d ON d.rank = i.rank
            ORDER BY i.rank
        """).fetchall()
        ranks = {item[0] for item in items}
        recorded = {page: {"source_url": url, "observed_at": observed_at, "sha256": digest}
                    for page, url, observed_at, digest in db.execute("SELECT * FROM ca_top100_pages")}
        report["coverage_by_page"] = [
            {"page": page, "row_count": len(ranks.intersection(_page_ranks(page))),
             "missing_ranges": _rank_ranges(set(_page_ranks(page)) - ranks), **recorded.get(page, {})}
            for page in _PAGES
        ]
        report["row_count"] = len(items)
        report["missing_ranks"] = sorted(set(_RANKS) - ranks)
        report["missing_ranges"] = _rank_ranges(report["missing_ranks"])
        report["missing_title_ranks"] = [item[0] for item in items if not item[2]]
        report["field_coverage"] = {
            _CSV_FIELDS[i]: sum(item[i] not in (None, "") for item in items) for i in range(2, 7)
        }
        if csv_path is not None:
            _export_csv(csv_path, items)
            report["csv"] = str(csv_path)
        report["complete"] = len(report["pages"]) == len(_PAGES) and all(
            entry["result"] in ("resumed", "committed") for entry in report["pages"]
        ) and not report["missing_ranks"]
    return report

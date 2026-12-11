"""Offline German Top 100 collection from independent, retained HTML."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from time import monotonic
from urllib.parse import parse_qs, urljoin, urlsplit

from lxml import html, etree

from ..concept.interstitial import softwall_response

NODE = "1981861031"
ASIN = re.compile(r"[A-Z0-9]{10}")
BOARD = re.compile(rf"/(?:gp/bestsellers|(?:[^/]+/)?zgbs)/fashion/{NODE}(?:/ref=[^/]+)?/?")
PDP = re.compile(r"/(?:[^/]+/)?(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)")
MAX_BODY = 16 * 1024 * 1024


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def page_ranks(page):
    return range(50 * (page - 1) + 1, 50 * page + 1)


def amazon_url(value):
    selected = urlsplit(value)
    if selected.scheme != "https" or selected.netloc.lower() != "www.amazon.de":
        raise ValueError("最终 URL 必须来自 https://www.amazon.de")
    return selected


def board_url(value, page=None):
    parsed = amazon_url(value)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if not BOARD.fullmatch(parsed.path) or (page is not None and query.get("pg", ["1"]) != [str(page)]):
        raise ValueError("榜单 URL 与德国节点或页码不符")
    return parsed


def detail_asin(value):
    result = PDP.match(amazon_url(value).path)
    return result[1] if result else None


def load_capture(folder, spec):
    if spec["status"] != 200:
        raise ValueError(f"留存状态 HTTP {spec['status']}")
    stamp = datetime.fromisoformat(spec["observed_at"])
    if stamp.utcoffset() is None:
        raise ValueError("快照时间缺少时区")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", spec["sha256"]):
        raise ValueError("缺少有效的 HTML 文件 SHA-256")
    path = (folder / spec["html"]).resolve()
    if path.suffix.lower() not in {".html", ".htm"} or not path.is_relative_to(folder):
        raise ValueError("HTML 路径须位于同一批次目录")
    with path.open("rb") as stream:
        body = stream.read(MAX_BODY + 1)
    if len(body) > MAX_BODY or sha256(body).hexdigest() != spec["sha256"].lower():
        raise ValueError("HTML 超过本轮上限或与清单摘要不符")
    return body


def first_text(node, selector):
    return next((" ".join(child.text_content().split()) for child in node.cssselect(selector)), None)


def number(value, pattern):
    match = re.search(pattern, value or "")
    if not match:
        return None
    return match[1].replace(".", "").replace(",", ".")


def price(value):
    # A range or conflicting visible amounts must not collapse to one price.
    raw = value or ""
    amounts = re.findall(r"(?<!\d)(\d+(?:\.\d{3})*\s*,\s*\d{2})(?!\d)", raw)
    has_eur = bool(re.search(r"€|(?:^|[^A-Z])EUR(?![A-Z])", raw))
    has_usd = bool(re.search(r"(?:^|[^A-Z])USD(?![A-Z])|US\$", raw))
    if len(set(amounts)) != 1 or has_eur == has_usd:
        return None, None
    return re.sub(r"\s+", "", amounts[0]).replace(".", "").replace(",", "."), "EUR" if has_eur else "USD"


def document(body):
    if not body.strip():
        raise ValueError("HTML 为空")
    try:
        tree = html.fromstring(body, parser=html.HTMLParser(encoding="utf-8"))
    except (ValueError, etree.LxmlError) as exc:
        raise ValueError("无法解析 HTML") from exc
    if softwall_response(200, "text/html", body) or tree.cssselect(
        'form[action*="validateCaptcha"], input#captchacharacters'
    ):
        raise ValueError("留存页面含访问确认或验证码")
    return tree


def parse_board(body, url, page):
    tree = document(body)
    for link in tree.cssselect('link[rel="canonical"][href]'):
        board_url(urljoin(url, link.get("href")))
    selected = first_text(tree, ".a-pagination .a-selected")
    if selected is not None and selected != str(page):
        raise ValueError("HTML 当前页与清单不符")
    cards = []
    for card in tree.cssselect("#gridItemRoot"):
        rank = re.fullmatch(r"#?\s*([1-9]\d{0,2})", first_text(card, ".zg-bdg-text") or "")
        ids = {element.get("data-asin") for element in [card, *card.cssselect("[data-asin]")]
               if element.get("data-asin")}
        title = first_text(card, '[class*="line-clamp"]')
        if rank is None or int(rank[1]) not in page_ranks(page) or len(ids) != 1 or not title:
            raise ValueError("榜单卡片身份、标题或排名无效")
        asin = next(iter(ids))
        if not ASIN.fullmatch(asin):
            raise ValueError("榜单 ASIN 格式无效")
        raw = first_text(card, '.a-price .a-offscreen, [class*="p13n-sc-price"]')
        amount, currency = price(raw)
        rating_raw = first_text(card, ".a-icon-alt")
        count_raw = next((node.get("aria-label") for node in card.cssselect(
            ".a-icon-row a[aria-label], a[aria-label]"
        ) if re.fullmatch(r"[\d.]+(?: (?:Bewertungen|Rezensionen))?", node.get("aria-label") or "")), None)
        rating = number(rating_raw, r"([0-5](?:,\d+)?)\s+von")
        count = number(count_raw, r"^(\d[\d.]*)")
        image = next(iter(card.cssselect("img")), None)
        thumb = (image.get("data-src") or image.get("src")) if image is not None else None
        path = next((a.get("href").split("/ref=")[0] for a in card.cssselect("a[href]")
                     if re.search(r"/(?:dp|gp/product)/" + asin + r"(?:[/?#]|$)", a.get("href"))), None)
        cards.append({"sourcePage": page, "rank": int(rank[1]), "asin": asin, "title": title,
                      "price": amount, "currency": currency, "priceRaw": raw,
                      "rating": float(rating) if rating is not None else None, "ratingRaw": rating_raw,
                      "ratingCount": int(count) if count is not None else None, "ratingCountRaw": count_raw,
                      "thumb": thumb, "pdpPath": path})
    if len({row["rank"] for row in cards}) != len(cards) or len({row["asin"] for row in cards}) != len(cards):
        raise ValueError("同一视图重复排名或 ASIN")
    return cards


def parse_detail(body, spec):
    tree = document(body)
    actual = detail_asin(spec["url"])
    canonical = next(iter(tree.cssselect('link[rel="canonical"][href]')), None)
    linked = detail_asin(urljoin(spec["url"], canonical.get("href"))) if canonical is not None else None
    if not actual or (linked and linked not in {actual, spec["asin"]}):
        raise ValueError("详情最终 URL 与页面身份冲突")
    if actual != spec["asin"]:
        related = {node.get("data-asin") for node in tree.cssselect(
            '#twister [data-asin], [id^="variation_"] [data-asin]')}
        if spec["asin"] not in related:
            raise ValueError("详情重定向到另一 ASIN，留存页面未证实变体关系")
    title = first_text(tree, "#productTitle")
    if not title:
        raise ValueError("详情页缺少标题")
    raw_prices = {" ".join(tag.text_content().split()) for tag in tree.cssselect(
        '#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen, '
        '#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price) .a-offscreen'
    )}
    raw = next(iter(raw_prices)) if len(raw_prices) == 1 else None
    amount, currency = price(raw)
    listed = first_text(tree, "#corePrice_feature_div .a-text-price .a-offscreen")
    rating = number(first_text(tree, "#acrPopover .a-icon-alt"), r"([0-5](?:,\d+)?)\s+von")
    count = number(first_text(tree, "#acrCustomerReviewText"), r"^(\d[\d.]*)")
    bullets = [" ".join(tag.text_content().split()) for tag in tree.cssselect(
        "#feature-bullets li .a-list-item, #productFactsDesktopExpander li .a-list-item") if tag.text_content().strip()]
    return {"asin": spec["asin"], "actual_asin": actual, "status": "ok", "httpStatus": spec["status"],
            "url": spec["url"], "observed_at": spec["observed_at"], "title": title, "price": amount, "priceRaw": raw, "currency": currency,
            "listPrice": price(listed)[0], "rating": float(rating) if rating is not None else None,
            "ratingCount": int(count) if count is not None else None, "bulletsPresent": bool(bullets),
            "bullets": bullets, "description": first_text(tree, "#productDescription")}


@contextmanager
def fixture_browser(enabled):
    if not enabled:
        yield None
        return
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge", headless=True, timeout=15000)
        try:
            yield browser
        finally:
            browser.close()


def views(browser, body, seconds):
    if browser is None:
        yield body
        return
    context = browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                  viewport={"width": 960, "height": 420})
    try:
        context.route("**/*", lambda route: route.abort())
        context.route_web_socket("**/*", lambda socket: socket.close())
        page = context.new_page()
        page.set_content(body.decode("utf-8"), wait_until="domcontentloaded", timeout=10000)
        expires = monotonic() + seconds
        while True:
            yield page.content().encode("utf-8")
            remaining = expires - monotonic()
            if remaining <= 0:
                break
            page.evaluate("""() => {
                scrollTo(0, document.documentElement.scrollHeight);
                dispatchEvent(new Event("scroll"));
            }""")
            page.wait_for_timeout(min(125, max(1, int(remaining * 1000))))
    finally:
        context.close()


def save_batch(db, page, cards):
    existing = {rank: asin for rank, asin in db.execute("SELECT rank, asin FROM board WHERE page=?", (page,))}
    by_asin = dict(db.execute("SELECT asin, rank FROM board"))
    for row in cards:
        rank, asin = row["rank"], row["asin"]
        if existing.get(rank, asin) != asin or by_asin.get(asin, rank) != rank:
            raise ValueError("已确认的排名与 ASIN 冲突，保留断点")
    fresh = [row for row in cards if row["rank"] not in existing]
    if fresh:
        with db:
            db.executemany("INSERT INTO board VALUES (?, ?, ?, ?)",
                           [(row["rank"], row["asin"], page, json.dumps(row, ensure_ascii=False)) for row in fresh])
    return len(fresh), len(existing) + len(fresh)


def collect_page(db, folder, number, spec, browser, seconds):
    board_url(spec["url"], number)
    body = load_capture(folder, spec)
    timeline = []
    with closing(views(browser, body, seconds)) as frames:
        for view in frames:
            cards = parse_board(view, spec["url"], number)
            fresh, saved = save_batch(db, number, cards)
            sample = {"visible": len(cards), "confirmed": saved, "new": fresh}
            if not timeline or (sample["visible"], sample["confirmed"]) != (
                    timeline[-1]["visible"], timeline[-1]["confirmed"]):
                timeline.append(sample)
            if saved == 50:
                with db:
                    db.execute("INSERT INTO confirmed_page VALUES (?)", (number,))
                return {"page": number, "status": "confirmed", "views": timeline}
    return {"page": number, "status": "partial", "views": timeline, "reason": "within_budget_rank_gap" if browser else "capture_rank_gap"}


def collect(manifest_path, output, wait_seconds=3, page_budget=2):
    manifest_path = manifest_path.resolve()
    manifest = read_json(manifest_path)
    if (manifest["node"] != NODE or manifest["kind"] not in {"captured", "fixture"} or
            not isinstance(manifest["snapshot"], str) or not manifest["snapshot"].strip()):
        raise ValueError("清单须指定德国泳装节点、快照 ID 及样本类型")
    pages = {entry["page"]: entry for entry in manifest["pages"]}
    detail_specs = {entry["asin"]: entry for entry in manifest.get("details", [])}
    if (set(pages) != {1, 2} or len(manifest["pages"]) != 2 or
            len(detail_specs) != len(manifest.get("details", []))):
        raise ValueError("两页清单或详情身份重复")
    output.mkdir(parents=True, exist_ok=True)
    signature = sha256(json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    db_path = output / "swimwear.sqlite"
    state = {"snapshot": manifest["snapshot"], "kind": manifest["kind"], "node": NODE,
             "sources": [pages[number] for number in (1, 2)], "input_digest": signature,
             "pages": [], "read_pages": [], "read_details": [], "outbound_requests": 0}
    with closing(sqlite3.connect(output / ".collector-lock.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK(id=1), digest TEXT);
                CREATE TABLE IF NOT EXISTS board (rank INTEGER PRIMARY KEY, asin TEXT UNIQUE, page INTEGER, record TEXT);
                CREATE TABLE IF NOT EXISTS confirmed_page (page INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS detail (asin TEXT PRIMARY KEY, record TEXT);
            """)
            with db:
                db.execute("INSERT OR IGNORE INTO snapshot VALUES (1, ?)", (signature,))
                if db.execute("SELECT digest FROM snapshot").fetchone() != (signature,):
                    raise ValueError("续跑清单改变，请使用原清单或新输出目录")
            done = {row[0] for row in db.execute("SELECT page FROM confirmed_page")}
            to_read = [number for number in sorted(pages) if number not in done][:page_budget]
            with fixture_browser(manifest["kind"] == "fixture" and bool(to_read)) as browser:
                for number in sorted(pages):
                    if number in done:
                        result = {"page": number, "status": "resumed"}
                    elif number not in to_read:
                        result = {"page": number, "status": "pending", "reason": "page_budget"}
                    else:
                        try:
                            state["read_pages"].append(number)
                            result = collect_page(db, manifest_path.parent, number, pages[number], browser, wait_seconds)
                        except (ValueError, OSError, KeyError, TypeError) as exc:
                            result = {"page": number, "status": "rejected", "reason": str(exc)}
                    ranks = {row[0] for row in db.execute("SELECT rank FROM board WHERE page=?", (number,))}
                    result.update(confirmed=len(ranks), missing=sorted(set(page_ranks(number)) - ranks))
                    state["pages"].append(result)
            saved = {row[0] for row in db.execute("SELECT asin FROM detail")}
            failures = {}
            rows = [json.loads(row[0]) for row in db.execute("SELECT record FROM board ORDER BY rank")]
            for card in rows:
                asin = card["asin"]
                if asin not in detail_specs or asin in saved:
                    continue
                try:
                    spec = detail_specs[asin]
                    state["read_details"].append(asin)
                    detail = parse_detail(load_capture(manifest_path.parent, spec), spec)
                    with db:
                        db.execute("INSERT INTO detail VALUES (?, ?)", (asin, json.dumps(detail, ensure_ascii=False)))
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    failures[asin] = str(exc)
            details = {row[0]: json.loads(row[1]) for row in db.execute("SELECT asin, record FROM detail")}
        state.update(board=rows, details=details, detail_errors=failures,
                     details_missing=[row["asin"] for row in rows if row["asin"] not in details],
                     complete=(len(rows) == len(details) == 100 and all(
                         page["status"] in {"confirmed", "resumed"} for page in state["pages"])))
        atomic_json(output / "collected.json", state)
    return state

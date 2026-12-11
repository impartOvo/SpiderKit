#!/usr/bin/env python
"""SpiderKit 命令行入口。

    python run.py check                  # 环境体检 + 战斗力评估
    python run.py list                   # 列出已注册蜘蛛
    python run.py run quotes             # 跑指定蜘蛛
    python run.py run books --limit 40 --pipeline csv+sqlite --delay 0.2
    python run.py crawl --job job.json --out data/concept
    python run.py selftest               # 离线自检（起本地服务器抓自己）
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from spiderkit import Engine, Settings, report, tier          # noqa: E402
from spiderkit.core.models import Request, Response            # noqa: E402
from spiderkit.core.spider import Spider                       # noqa: E402
from spiderkit.spiders import SPIDERS                          # noqa: E402


# ---------------------------------------------------------------- check

def cmd_check(_args: argparse.Namespace) -> int:
    report()
    return 0


# ---------------------------------------------------------------- list

def cmd_list(_args: argparse.Namespace) -> int:
    print(f"{'name':<14}{'start_urls':<40}{'并发':<6}{'延迟':<8}边界")
    print("-" * 92)
    for name, cls in SPIDERS.items():
        s = cls()
        print(f"{name:<14}{(s.start_urls[0] if s.start_urls else '-'):<40}"
              f"{s.concurrency or '-':<6}{s.per_domain_delay or '-':<8}"
              f"{','.join(s.allowed_domains) or '不限'}")
    return 0


# ---------------------------------------------------------------- run

def cmd_run(args: argparse.Namespace) -> int:
    cls = SPIDERS.get(args.spider)
    if cls is None:
        print(f"没有名为 {args.spider} 的蜘蛛。可用: {', '.join(SPIDERS)}")
        return 2

    spider = cls()
    settings = Settings.load(args.config)

    # CLI 覆盖配置
    if args.concurrency:
        settings.engine.concurrency = args.concurrency
    if args.delay is not None:
        settings.engine.per_domain_delay = args.delay
    if args.limit:
        settings.engine.max_urls = args.limit
    if args.pipeline:
        settings.output.pipeline = args.pipeline
    if args.depth is not None:
        settings.engine.max_depth = args.depth
    if args.ua:
        settings.engine.user_agent = args.ua
    if args.proxy:
        settings.proxy.pool = [p.strip() for p in args.proxy.split(",") if p.strip()]
        settings.proxy.enable = bool(settings.proxy.pool)
    settings.log_level = args.log_level

    if args.url:
        spider.start_urls = args.url
        from urllib.parse import urlsplit
        spider.allowed_domains = [urlsplit(u).hostname or "" for u in args.url]

    # 断点续爬是默认行为：想从头重爬必须显式 --fresh
    if args.fresh and os.path.isfile(settings.dedup.path):
        try:
            os.remove(settings.dedup.path)
            print(f"已清空去重库 {settings.dedup.path}")
        except OSError as e:
            print(f"清空去重库失败: {e}")

    stats = Engine(spider, settings).run()

    out_dir = settings.output.dir
    print("-" * 66)
    print(f"请求 {stats['requests']}  响应 {stats['responses']}  条目 {stats['items']}"
          f"  错误 {stats['errors']}  访问暂停 {stats['blocked']}")
    print(f"耗时 {stats.get('elapsed')}s  {stats.get('rps')} rps  "
          f"链路分布 {stats.get('by_fetcher')}")
    if os.path.isdir(out_dir):
        for f in sorted(os.listdir(out_dir)):
            p = os.path.join(out_dir, f)
            print(f"  产出 {p}  {os.path.getsize(p)} bytes")
    return 1 if stats.get("frontier_errors", 0) else 0


# ---------------------------------------------------------------- bikini-ca-top100

def cmd_bikini_ca_top100(args: argparse.Namespace) -> int:
    from spiderkit.spiders.bikini_ca import verify_snapshot
    try:
        outcome = verify_snapshot(args.manifest, args.db, csv_path=args.csv)
    except (KeyError, TypeError, OSError, ValueError, ImportError, sqlite3.Error) as exc:
        print(f"无法验证泳装榜单快照：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    if outcome["pages"][-1]["result"] == "interrupted":
        return 130
    return 0 if outcome["complete"] else 1


def cmd_bikini_de(args: argparse.Namespace) -> int:
    from spiderkit.spiders.bikini_de import collect
    from spiderkit.spiders.bikini_de_audit import audit
    try:
        if args.cmd == "bikini-de-audit":
            result = audit(args.baseline, args.out, args.collected)
            print(json.dumps({key: result[key] for key in (
                "status", "compared_board_ranks", "compared_details"
            )}, ensure_ascii=False))
            return 1 if result["status"] == "differences_or_partial" else 0
        if not 0.1 <= args.wait_seconds <= 60:
            raise ValueError("等待时间须在 0.1 到 60 秒之间")
        result = collect(args.manifest, args.out, args.wait_seconds, args.page_budget)
    except (KeyError, TypeError, ValueError, OSError, ImportError, sqlite3.Error) as exc:
        print(f"德国榜单任务无法完成：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(json.dumps({key: result[key] for key in (
        "snapshot", "complete", "pages", "read_pages", "outbound_requests"
    )}, ensure_ascii=False))
    return 0 if result["complete"] else 2


# ---------------------------------------------------------------- selftest

_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>page {n}</title></head>
<body>
<h1>第 {n} 页</h1>
<ul>
{items}
</ul>
{pager}
</body></html>"""

_ITEM = '<li class="item"><a class="t" href="/item/{i}.html">条目 {i}</a><span class="p">¥{p}</span></li>'
_DETAIL = """<!doctype html><html><head><meta charset="utf-8"><title>item {i}</title></head>
<body><h1 class="name">条目 {i}</h1><div class="price">¥{p}</div>
<p class="desc">这是第 {i} 个条目，用于离线自检。</p></body></html>"""


class _LocalSpider(Spider):
    name = "selftest"
    concurrency = 8
    per_domain_delay = 0.0
    max_depth = 3

    def parse(self, response: Response):
        for node in response.select("li.item"):
            title = node.css("a.t")[0].text_content().strip()
            price = node.css("span.p")[0].text_content().strip()
            href = node.css("a.t")[0].attributes.get("href", "")
            yield self.item(kind="list", title=title, price=price, url=response.url)
            from urllib.parse import urljoin
            yield Request(
                url=urljoin(response.url, href),
                callback="parse_detail",
                meta={"depth": response.meta().get("depth", 0) + 1},
                priority=50,
            )
        nxt = self.next_page(response, "a.next")
        if nxt is not None:
            yield nxt

    def parse_detail(self, response: Response):
        yield self.item(
            kind="detail",
            name=response.css_text("h1.name"),
            price=response.css_text("div.price"),
            desc=response.css_text("p.desc"),
            url=response.url,
        )


def cmd_selftest(args: argparse.Namespace) -> int:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    PAGES, PER = 5, 6

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 静音
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            body = None
            if path in ("/", "/p1.html"):
                n = 1
            elif path.startswith("/p") and path.endswith(".html"):
                try:
                    n = int(path[2:-5])
                except ValueError:
                    n = 0
            else:
                n = 0

            if path.startswith("/item/"):
                try:
                    i = int(path[6:].replace(".html", ""))
                except ValueError:
                    i = 0
                body = _DETAIL.format(i=i, p=f"{i * 10}.00")
            elif n > 0:
                items = "\n".join(
                    _ITEM.format(i=(n - 1) * PER + k + 1, p=f"{((n - 1) * PER + k + 1) * 10}.00")
                    for k in range(PER)
                )
                pager = (f'<a class="next" href="/p{n + 1}.html">下一页</a>'
                         if n < PAGES else "")
                body = _PAGE.format(n=n, items=items, pager=pager)

            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"本地测试服务器: http://127.0.0.1:{port}/  ({PAGES} 页 × {PER} 条)")

    spider = _LocalSpider()
    spider.start_urls = [f"http://127.0.0.1:{port}/"]
    spider.allowed_domains = ["127.0.0.1"]
    spider.max_depth = None          # 交给 settings 控制

    settings = Settings.load(args.config)
    settings.output.pipeline = "jsonl+sqlite"
    settings.output.dir = "data/out"
    settings.dedup.path = "data/selftest_dedup.db"
    settings.engine.max_urls = 0
    settings.engine.max_depth = 10
    settings.engine.per_domain_delay = 0.0
    settings.log_level = args.log_level

    # 自检要可重入：清掉上一轮的去重库和产出
    for f in (settings.dedup.path, os.path.join(settings.output.dir, "items.jsonl")):
        if os.path.isfile(f):
            try:
                os.remove(f)
            except OSError:
                pass

    t0 = time.perf_counter()
    try:
        stats = Engine(spider, settings).run()
    finally:
        srv.shutdown()

    # ---- 断言
    expect_list = PAGES * PER
    expect_detail = expect_list
    expect_items = expect_list + expect_detail
    checks = [
        ("列表页条目数", stats["items"] >= expect_items * 0.9, f">={expect_items}"),
        ("响应数", stats["responses"] >= PAGES + expect_detail, f">={PAGES + expect_detail}"),
        ("零错误", stats["errors"] == 0, "0"),
        ("零被拦", stats["blocked"] == 0, "0"),
    ]
    print("-" * 66)
    print(f"耗时 {time.perf_counter() - t0:.2f}s  条目 {stats['items']} "
          f"响应 {stats['responses']} 去重库 {stats['unique_seen']}")
    ok = True
    for label, passed, target in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {label:<14} 实际 {target}")
        ok = ok and passed

    # 落盘校验
    import json
    p = os.path.join(settings.output.dir, "items.jsonl")
    n_lines = 0
    kinds: dict[str, int] = {}
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                n_lines += 1
                kinds[d.get("kind", "?")] = kinds.get(d.get("kind", "?"), 0) + 1
    print(f"  [{'PASS' if n_lines > 0 else 'FAIL'}] jsonl 落盘     {n_lines} 行 {kinds}")
    ok = ok and n_lines > 0

    print("=" * 66)
    print("SELFTEST " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(prog="run.py", description="SpiderKit CLI")
    ap.add_argument("-c", "--config", default="settings.toml", help="配置文件路径")
    ap.add_argument("--log-level", default="INFO",
                    choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="环境体检")
    sub.add_parser("list", help="列出蜘蛛")

    r = sub.add_parser("run", help="运行蜘蛛")
    r.add_argument("spider", choices=sorted(SPIDERS))
    r.add_argument("-n", "--limit", type=int, default=0, help="最多请求多少个 URL")
    r.add_argument("-t", "--concurrency", type=int, default=0)
    r.add_argument("-d", "--delay", type=float, default=None)
    r.add_argument("--depth", type=int, default=None)
    r.add_argument("-p", "--pipeline", default=None,
                   help="jsonl / csv / sqlite / stdout / 用 + 串联")
    r.add_argument("--proxy", default=None, help="逗号分隔的代理列表")
    r.add_argument("--ua", default=None)
    r.add_argument("--url", nargs="*", default=None, help="覆盖种子 URL")
    r.add_argument("--fresh", action="store_true",
                   help="清空去重库，从头重爬（默认是断点续爬）")

    bikini = sub.add_parser("bikini-ca-top100", help="离线验证加拿大女士泳装榜单快照")
    bikini.add_argument("--manifest", type=Path, required=True)
    bikini.add_argument("--db", type=Path, required=True)
    bikini.add_argument("--csv", type=Path, help="导出已验证记录与快照来源")
    de = sub.add_parser("bikini-de-top100", help="从留存 HTML 离线采集德国泳装 Top 100")
    de.add_argument("--manifest", type=Path, required=True)
    de.add_argument("--out", type=Path, required=True)
    de.add_argument("--wait-seconds", type=float, default=3)
    de.add_argument("--page-budget", type=int, default=2, choices=(1, 2))
    audit = sub.add_parser("bikini-de-audit", help="独立核查 PulsarFetch 同批榜单和详情")
    audit.add_argument("--baseline", type=Path, required=True)
    audit.add_argument("--collected", type=Path)
    audit.add_argument("--out", type=Path, required=True)
    crawl = sub.add_parser("crawl", help="通用概念版，按任务清单采集")
    crawl.add_argument("--job", type=Path, required=True)
    crawl.add_argument("--out", type=Path, required=True)

    replay = sub.add_parser("crawl-replay", help="通用概念版，离线重放一份 HTML 或 JSON")
    replay.add_argument("--job", type=Path, required=True)
    replay.add_argument("--url", required=True)
    replay.add_argument("--body", type=Path, required=True)

    sub.add_parser("selftest", help="离线自检")

    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "list":
        return cmd_list(args)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "bikini-ca-top100":
        return cmd_bikini_ca_top100(args)
    if args.cmd in {"bikini-de-top100", "bikini-de-audit"}:
        return cmd_bikini_de(args)
    if args.cmd in {"crawl", "crawl-replay"}:
        try:
            from spiderkit.concept.commands import cli
        except ModuleNotFoundError as exc:
            if exc.name not in {"httpx", "lxml", "cssselect", "protego"}:
                raise
            print(json.dumps({"version": "0.1", "status": "failed",
                              "message": "请先安装 requirements-concept.txt"},
                             ensure_ascii=True))
            return 1
        return cli(args)
    if args.cmd == "selftest":
        return cmd_selftest(args)
    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

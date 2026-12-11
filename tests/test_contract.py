"""回归测试：把两份评审指出的问题逐个锁死。

只跑本地逻辑，不碰外网。运行：

    py -3.13 -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
from contextlib import closing
from pathlib import Path
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from spiderkit.core.dedup import SqliteDedup
from spiderkit.core.engine import Engine
from spiderkit.core.models import Item, Request, Response, normalize_url
from spiderkit.core.pipeline import CsvPipeline, JsonlPipeline, MultiPipeline, Pipeline, SqlitePipeline
from spiderkit.core.settings import Settings
from spiderkit.core.spider import Spider
from spiderkit.fetch.base import BaseFetcher, FetchError, block_level
from spiderkit.parse import UnsupportedSelector, css_to_xpath


# ---------------------------------------------------------------- 数据契约

class TestRequestContract(unittest.TestCase):
    def test_params_not_duplicated_on_replace(self):
        r = Request("https://ex.com/a", params={"p": 1})
        self.assertEqual(r.url, "https://ex.com/a?p=1")
        self.assertIsNone(r.params, "合并后必须清空 params")
        r2 = r.replace(priority=1)
        r3 = r2.replace(priority=2)
        self.assertEqual(r3.url.count("p=1"), 1, f"params 被重复合并: {r3.url}")

    def test_replace_does_not_share_containers(self):
        a = Request("https://ex.com/1", headers={"X": "1"}, meta={"k": "v"})
        b = a.replace()
        b.headers["X"] = "CHANGED"
        b.meta["k"] = "CHANGED"
        self.assertEqual(a.headers["X"], "1", "headers 被 replace 共享了")
        self.assertEqual(a.meta["k"], "v", "meta 被 replace 共享了")

    def test_dataclasses_replace_works_with_slots(self):
        r = Request("https://ex.com/1")
        r2 = dataclasses.replace(r, priority=7)
        self.assertEqual(r2.priority, 7)
        self.assertEqual(r2.url, r.url)

    def test_item_copies_input_dict(self):
        src = {"title": "x"}
        item = Item(data=src, source_url="https://ex.com/")
        self.assertNotIn("_source", src, "Item 不能改调用方传入的 dict")
        self.assertEqual(item.data["_source"], "https://ex.com/")

    def test_normalize_url_keeps_business_param(self):
        u = normalize_url("https://ex.com/list?from=page2&utm_source=x&id=9")
        self.assertIn("from=page2", u, "`from` 是常见业务参数，不能当跟踪参数删掉")
        self.assertNotIn("utm_source", u)
        self.assertIn("id=9", u)


# ---------------------------------------------------------------- 解析

class TestSelector(unittest.TestCase):
    HTML = (
        b'<html><body>'
        b'<div class="card"><a class="t dl" href="/x.pdf" title="it\'s">A</a>'
        b'<span class="p">1</span></div>'
        b'<div class="card"><a class="t" href="/y" title="Size M">B</a>'
        b'<span class="p">2</span></div>'
        b'<ul><li>one</li><li>two</li><li>three</li></ul>'
        b'</body></html>'
    )

    def _resp(self, body=None):
        return Response(url="https://ex.com/", status=200, headers={},
                        body=body or self.HTML, request=Request("https://ex.com/"))

    def test_attribute_operators_compile(self):
        cases = {
            "a[href*=pdf]": "contains(@href, 'pdf')",
            "a[href^=http]": "starts-with(@href, 'http')",
            "a[href|=en]": "@href='en' or starts-with",
            "a[href~=x]": "normalize-space(@href)",
        }
        out = {k: css_to_xpath(k) for k in cases}
        for sel, frag in cases.items():
            self.assertIn(frag, out[sel], f"{sel} 编译错误: {out[sel]}")

    def test_no_selector_degrades_to_match_all(self):
        """最危险的历史 bug：谓词丢失后变成 `.//a`，静默匹配所有链接。"""
        for sel in ("a[href*=pdf]", "a[href|=en]", "a[href~=x]"):
            self.assertNotEqual(css_to_xpath(sel).strip(), ".//a",
                                f"{sel} 退化成了匹配全部 a")

    def test_pseudo_class_binds_to_own_step(self):
        xp = css_to_xpath("div:first-child span")
        self.assertTrue(xp.startswith(".//div[not(preceding-sibling::*)"),
                        f"伪类被挪到后一个元素上了: {xp}")
        self.assertTrue(xp.endswith("//span"), xp)

    def test_nth_of_type_uses_same_tag(self):
        self.assertIn("preceding-sibling::li", css_to_xpath("li:nth-of-type(2)"))

    def test_quotes_inside_attribute_value(self):
        self.assertIn("it's", css_to_xpath('a[title="it\'s"]'))
        self.assertEqual(len(self._resp().select('a[title="it\'s"]')), 1)

    def test_unsupported_raises_loudly(self):
        for sel in ("a.next::attr(href)", "a:hover", "span:nth-child(2n+1)", "section >"):
            with self.assertRaises(UnsupportedSelector, msg=sel):
                css_to_xpath(sel)

    def test_select_hits_correctly(self):
        r = self._resp()
        self.assertEqual(len(r.select("div.card")), 2)
        self.assertEqual(len(r.select("a[href*=pdf]")), 1)
        self.assertEqual(len(r.select("li:nth-child(3)")), 1)
        self.assertEqual(r.css_text("div.card span.p"), "1")

    def test_gbk_page_does_not_crash(self):
        gbk = ('<html><head><meta charset="gb2312"></head>'
               '<body><h1 class="t">中文标题</h1></body></html>').encode("gbk")
        r = self._resp(gbk)
        self.assertEqual(r.css_text("h1.t"), "中文标题")

    def test_parse_tree_is_cached(self):
        r = self._resp()
        r.select("div.card")
        first = r._tree
        r.select("li")
        self.assertIs(first, r._tree, "解析树没有复用，每次 select 都重新解析")


# ---------------------------------------------------------------- 拦截判定

class TestBlockLevel(unittest.TestCase):
    def test_hard_statuses(self):
        for s in (403, 429, 503):
            self.assertEqual(block_level(s, {}, b"x"), "soft", f"{s}")

    def test_cf_header_is_hard(self):
        self.assertEqual(block_level(403, {"cf-mitigated": "challenge"}, b"x"), "hard")
        self.assertEqual(
            block_level(403, {"server": "cloudflare"}, b"<html>cf-browser-verification"),
            "hard")

    def test_auth_and_method_errors_not_blocked(self):
        for s in (401, 404, 405, 406):
            self.assertEqual(block_level(s, {}, b"nope"), "ok", f"{s} 不该触发升档")

    def test_short_normal_page_is_ok(self):
        self.assertEqual(block_level(200, {}, b"<html>hi</html>"), "ok")


# ---------------------------------------------------------------- 去重与进度

class TestDedup(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "d.db")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_seen_then_done(self):
        d = SqliteDedup(path=self.path)
        self.assertFalse(d.seen("fp1", "spiderA"))
        self.assertTrue(d.seen("fp1", "spiderA"), "同一指纹第二次入队应被去重")
        d.mark_done("fp1", "spiderA")
        d.close()
        self.assertEqual(d.count(), 1)

    def test_namespace_isolated(self):
        d = SqliteDedup(path=self.path)
        d.seen("fp1", "spiderA")
        self.assertFalse(d.seen("fp1", "spiderB"),
                         "不同蜘蛛不应互相吞 URL")
        d.close()

    def test_crash_recovery_reaps_unfinished(self):
        """接收过但没抓完的条目，重启后必须可被重新调度。"""
        d = SqliteDedup(path=self.path)
        d.seen("done_one", "s")
        d.mark_done("done_one", "s")
        d.seen("lost_one", "s")          # 模拟：已入队，进程随后被杀
        d.close()

        d2 = SqliteDedup(path=self.path)
        self.assertEqual(d2.recovered, 1, "未完成的条目没被回收")
        self.assertFalse(d2.seen("lost_one", "s"),
                         "崩溃时未抓完的 URL 被永久跳过了")
        self.assertTrue(d2.seen("done_one", "s"),
                        "已抓完的 URL 应该继续被去重")
        d2.close()


# ---------------------------------------------------------------- 引擎

class FakeFetcher(BaseFetcher):
    """按 URL 返回预设状态，用于验证访问限制与额度。"""

    def __init__(self, name: str, status_map: dict[str, int], default: int = 200):
        super().__init__(None)
        self.name = name
        self.status_map = status_map
        self.default = default
        self.calls: list[str] = []

    def fetch(self, req, *, timeout=20.0, proxy=None, verify_ssl=True):
        self.calls.append(req.url)
        status = self.status_map.get(req.url, self.default)
        body = b"<html><body><p>ok</p></body></html>"
        if status in (403, 429, 503):
            body = b"<html>cf-browser-verification</html>"
        return Response(url=req.url, status=status, headers={}, body=body,
                        request=req, fetcher=self.name)


class GoodFetcher(FakeFetcher):
    def __init__(self):
        super().__init__("good", {}, default=200)


class FlatSpider(Spider):
    name = "flat"
    start_urls = ["https://ex.com/"]
    concurrency = 4

    def parse(self, response):
        yield {"url": response.url, "kind": "dict-output"}
        yield "/next"
        yield self.item(kind="item", url=response.url)


class _EngineHarness:
    def __init__(self, spider, chain):
        d = tempfile.mkdtemp()
        s = Settings()
        s.engine.concurrency = 4
        s.engine.per_domain_delay = 0.0
        s.engine.max_depth = 1
        s.dedup.path = os.path.join(d, "d.db")
        s.output.pipeline = "stdout"
        s.output.dir = os.path.join(d, "out")
        s.fetch.browser = "off"
        self.dir = d
        self.engine = Engine(spider, s)
        self.engine.chain = chain

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class TestEngine(unittest.TestCase):
    def test_output_types_are_accepted(self):
        """yield dict / str 以前会被静默丢掉。"""
        h = _EngineHarness(FlatSpider(), [GoodFetcher()])
        try:
            stats = h.engine.run()
        finally:
            h.close()
        # 1 个 dict + 1 个 item + 1 个绝对化后的 str 请求
        self.assertGreaterEqual(stats["items"], 2, stats)
        self.assertGreaterEqual(stats["requests"], 2, stats)

    def test_access_restrictions_stop_without_switching_client(self):
        class One(Spider):
            name = "one"
            start_urls = ["https://ex.com/a"]

            def parse(self, response):
                yield self.item(url=response.url)

        for status in (401, 403, 407, 429, 451, 503):
            with self.subTest(status=status):
                blocked = FakeFetcher("first", {}, default=status)
                good = GoodFetcher()
                harness = _EngineHarness(One(), [blocked, good])
                try:
                    stats = harness.engine.run()
                finally:
                    harness.close()
                self.assertEqual(len(blocked.calls), 1)
                self.assertEqual(good.calls, [])
                self.assertEqual(stats["items"], 0)
                self.assertEqual(stats["blocked"], 1)

    def test_max_urls_counts_at_enqueue(self):
        class Many(Spider):
            name = "many"
            start_urls = []
            concurrency = 4

            def start_requests(self):
                for i in range(20):
                    yield Request(f"https://ex.com/p{i}", meta={"depth": 0})

            def parse(self, response):
                yield self.item(url=response.url)

        good = GoodFetcher()
        h = _EngineHarness(Many(), [good])
        h.engine.max_urls = 5
        try:
            stats = h.engine.run()
        finally:
            h.close()
        self.assertLessEqual(stats["requests"], 5,
                            f"额度失控: {stats['requests']} > 5")

    def test_zero_seeds_terminates(self):
        class Empty(Spider):
            name = "empty"
            start_urls = []

        h = _EngineHarness(Empty(), [GoodFetcher()])
        try:
            stats = asyncio.run(asyncio.wait_for(h.engine.run_async(), timeout=10))
        finally:
            h.close()
        self.assertEqual(stats["requests"], 0)

    def test_depth_limit_is_respected(self):
        class Deep(Spider):
            name = "deep"
            start_urls = ["https://ex.com/0"]

            def parse(self, response):
                yield self.item(url=response.url)
                depth = int(response.meta().get("depth", 0))
                yield Request(f"https://ex.com/{depth + 1}")   # 不带 depth，靠引擎补

        good = GoodFetcher()
        h = _EngineHarness(Deep(), [good])
        h.engine.max_depth = 1
        try:
            stats = h.engine.run()
        finally:
            h.close()
        # depth 0 和 depth 1 各一页，depth 2 应被挡
        self.assertEqual(stats["responses"], 2, f"depth 限制失效: {stats}")


# ---------------------------------------------------------------- 管道

class TwoItemSpider(Spider):
    name = "two_items"
    start_urls = ["https://example.invalid/seed"]

    def parse(self, response):
        yield self.item(value=1)
        yield self.item(value=2)


class RecordingOutput:
    """A legacy output with no flush method or process_item return value."""

    def __init__(self):
        self.values = []
        self.closed = False

    def open(self):
        pass

    def process_item(self, item):
        self.values.append(item.data["value"])

    def close(self):
        self.closed = True


class TestOutputCompletion(unittest.TestCase):
    def done_rows(self, harness):
        with closing(sqlite3.connect(harness.engine.settings.dedup.path)) as db:
            return db.execute("SELECT COUNT(*) FROM done").fetchone()[0]

    def test_rejected_output_leaves_request_available_next_run(self):
        class RejectSecond(RecordingOutput):
            def process_item(self, item):
                if item.data["value"] == 2:
                    raise OSError("fixture write failed")
                super().process_item(item)

        for combined in (False, True):
            with self.subTest(combined=combined):
                harness = _EngineHarness(TwoItemSpider(), [GoodFetcher()])
                try:
                    accepting = RecordingOutput()
                    rejecting = RejectSecond()
                    harness.engine.pipeline = (
                        MultiPipeline([rejecting, accepting]) if combined else rejecting
                    )
                    stats = harness.engine.run()
                    self.assertEqual(stats["items"], 0)
                    self.assertEqual(stats["pipeline_errors"], 1)
                    self.assertEqual(self.done_rows(harness), 0)
                    self.assertEqual(rejecting.values, [1])
                    if combined:
                        self.assertEqual(accepting.values, [1, 2])

                    retry = Engine(TwoItemSpider(), harness.engine.settings)
                    retry.chain = [GoodFetcher()]
                    retry.pipeline = RecordingOutput()
                    self.assertEqual(retry.run()["items"], 2)
                    self.assertEqual(retry.pipeline.values, [1, 2])
                    self.assertEqual(self.done_rows(harness), 1)
                finally:
                    harness.close()

    def test_sqlite_and_jsonl_visible_before_request_is_marked_done(self):
        harness = _EngineHarness(TwoItemSpider(), [GoodFetcher()])
        try:
            settings = harness.engine.settings
            settings.output.flush_every = 100
            database = Path(harness.dir, "items.db")
            jsonl = Path(harness.dir, "items.jsonl")
            harness.engine.pipeline = MultiPipeline([
                SqlitePipeline(settings, path=str(database)),
                JsonlPipeline(settings, path=str(jsonl)),
            ])
            observed = []
            original_mark_done = harness.engine.dedup.mark_done

            def observe_then_mark(fp, namespace):
                with closing(sqlite3.connect(database)) as db:
                    rows = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                observed.append((rows, len(jsonl.read_text(encoding="utf-8").splitlines())))
                original_mark_done(fp, namespace)

            harness.engine.dedup.mark_done = observe_then_mark
            stats = harness.engine.run()
            self.assertEqual(observed, [(2, 2)])
            self.assertEqual(stats["items"], 2)
            self.assertEqual(self.done_rows(harness), 1)
        finally:
            harness.close()

    def test_flush_failure_prevents_completion(self):
        class FailingFlush(Pipeline):
            def flush(self):
                raise OSError("fixture commit failed")

        harness = _EngineHarness(TwoItemSpider(), [GoodFetcher()])
        try:
            harness.engine.pipeline = FailingFlush()
            stats = harness.engine.run()
            self.assertEqual(stats["items"], 0)
            self.assertEqual(stats["pipeline_errors"], 1)
            self.assertEqual(self.done_rows(harness), 0)
        finally:
            harness.close()

    def test_close_failure_is_reported_without_revoking_confirmed_request(self):
        class FailingClose(RecordingOutput):
            def close(self):
                raise OSError("fixture close failed")

        harness = _EngineHarness(TwoItemSpider(), [GoodFetcher()])
        try:
            other = RecordingOutput()
            harness.engine.pipeline = MultiPipeline([FailingClose(), other])
            stats = harness.engine.run()
            self.assertEqual(stats["items"], 2)
            self.assertEqual(stats["pipeline_errors"], 1)
            self.assertEqual(self.done_rows(harness), 1)
            self.assertTrue(other.closed)
        finally:
            harness.close()


class TestPipeline(unittest.TestCase):
    def test_sqlite_commits_before_close(self):
        d = tempfile.mkdtemp()
        try:
            s = Settings()
            s.output.flush_every = 1
            p = SqlitePipeline(s, path=os.path.join(d, "x.db"))
            p.open()
            p.process_item(Item(data={"url": "https://a"}, spider="t"))
            # 不调 close 就应该已经落盘
            with closing(sqlite3.connect(os.path.join(d, "x.db"))) as db:
                n = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            self.assertEqual(n, 1, "flush_every 没有生效，只在 close 时 commit")
            p.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_csv_rotates_instead_of_double_header(self):
        d = tempfile.mkdtemp()
        try:
            s = Settings()
            p = CsvPipeline(s, path=os.path.join(d, "x.csv"))
            p.open()
            p.process_item(Item(data={"a": 1}))
            p.process_item(Item(data={"a": 2, "b": 3}))
            p.close()
            files = sorted(os.listdir(d))
            self.assertEqual(len(files), 2, f"应在扩列时换新文件，实际: {files}")
            heads = {}
            for f in files:
                with open(os.path.join(d, f), encoding="utf-8-sig") as fh:
                    heads[f] = fh.readline().strip()
            self.assertEqual(sorted(heads.values()), ["a", "a,b"],
                             f"表头不干净: {heads}")
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

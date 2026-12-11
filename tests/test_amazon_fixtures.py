"""窗体确认与部分榜单的离线回归，使用人工构造的 HTML。"""
from __future__ import annotations

import csv
import json
import sqlite3
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from spiderkit.concept.http import softwall_response
from spiderkit.spiders import bikini_ca

FIXTURES = Path(__file__).parent / "fixtures"
NODE = "8792530011"
BASE = f"https://www.amazon.ca/gp/bestsellers/fashion/{NODE}"


class FixtureParseTest(unittest.TestCase):
    """卡片级解析：测试页面能解析出什么。"""

    def test_page1_parses_30_ranks_1_to_30(self):
        body = (FIXTURES / "amazon_ca_bikini_pg1.html").read_bytes()
        rows = bikini_ca._page_rows(BASE, body, 1)

        self.assertEqual(len(rows), 30, "pg=1 首屏应渲染 30 张卡")
        self.assertEqual([r[0] for r in rows], list(range(1, 31)), "rank 应为 1–30 连续")
        self.assertTrue(all(r[1] for r in rows), "每条都应有 ASIN")
        self.assertTrue(all(r[2] for r in rows), "每条都应有标题")

    def test_page2_parses_ranks_51_to_80(self):
        body = (FIXTURES / "amazon_ca_bikini_pg2.html").read_bytes()
        rows = bikini_ca._page_rows(BASE + "?pg=2", body, 2)

        self.assertEqual(len(rows), 30, "pg=2 首屏应渲染 30 张卡")
        # 关键：亚马逊的 pg 按 50 分页，所以第 2 页从 rank 51 开始，不是 31
        self.assertEqual([r[0] for r in rows], list(range(51, 81)),
                         "pg=2 应从第 51 名开始（不是 31）")

    def test_partial_page_is_accepted(self):
        """分页校验必须允许「部分到达」，否则部分样本可能无法复测。"""
        body = (FIXTURES / "amazon_ca_bikini_pg1.html").read_bytes()
        # 能返回就是通过；若被改成硬要求 50 条，这里会抛 ValueError
        rows = bikini_ca._page_rows(BASE, body, 1)
        self.assertLess(len(rows), 50, "首屏不足 50 条是站点事实，不是解析失败")

    def test_asin_and_title_match_across_both_pages(self):
        """两页 ASIN 不应重叠（夹具无跨页重复）。"""
        p1 = bikini_ca._page_rows(BASE, (FIXTURES / "amazon_ca_bikini_pg1.html").read_bytes(), 1)
        p2 = bikini_ca._page_rows(BASE + "?pg=2",
                                  (FIXTURES / "amazon_ca_bikini_pg2.html").read_bytes(), 2)
        self.assertFalse({r[1] for r in p1} & {r[1] for r in p2}, "两页 ASIN 出现交叉")


class SoftwallTest(unittest.TestCase):
    """软墙识别：3.8KB 的 200 响应必须被判为拦截，而不是「没有数据」。"""

    def test_softwall_fixture_is_detected(self):
        body = (FIXTURES / "amazon_ca_softwall.html").read_bytes()
        self.assertLess(len(body), 4000, "保持短页面的判定条件")
        self.assertTrue(softwall_response(200, "text/html", body),
                        "真实软墙页必须被识别")

    def test_normal_page_is_not_flagged(self):
        body = (FIXTURES / "amazon_ca_bikini_pg1.html").read_bytes()
        self.assertFalse(softwall_response(200, "text/html", body),
                         "普通榜单页不能被误判")

    def test_large_page_with_marketing_copy_is_not_flagged(self):
        """大页面里出现 continue shopping 字样不应误判（靠长度阈值挡住）。"""
        body = b"<html><body>" + b"x" * 30000 + b"Continue shopping</body></html>"
        self.assertFalse(softwall_response(200, "text/html", body))

    def test_small_shop_page_with_same_button_is_not_flagged(self):
        body = (b"<html><body><h1>Shopping cart</h1>"
                b"<form><button type='submit'>Continue shopping</button></form></body></html>")
        self.assertFalse(softwall_response(200, "text/html", body))

    def test_non_200_is_not_softwall(self):
        body = (FIXTURES / "amazon_ca_softwall.html").read_bytes()
        self.assertFalse(softwall_response(403, "text/html", body),
                         "403 走 access_denied，不该归到 softwall")

    def test_json_response_is_not_softwall(self):
        body = b'{"msg":"Continue shopping"}'
        self.assertFalse(softwall_response(200, "application/json", body))


class SnapshotEndToEndTest(unittest.TestCase):
    """用两份合成夹具走完整 verify_snapshot 流程。"""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # _accept_page 按 manifest 所在目录解析 html，所以夹具要复制过去
        for name in ("amazon_ca_bikini_pg1.html", "amazon_ca_bikini_pg2.html"):
            copyfile(FIXTURES / name, self.root / name)
        self.manifest_path = self.root / "snapshot.json"
        self.database = self.root / "snapshot.sqlite"
        self.manifest = {
            "snapshot": "synthetic-release-fixture",
            "node": NODE,
            "kind": "synthetic",
            "pages": [
                {"url": BASE, "observed_at": "2026-12-09T23:00:00-04:00",
                 "status": 200, "html": "amazon_ca_bikini_pg1.html"},
                {"url": BASE + "?pg=2", "observed_at": "2026-12-09T23:00:03-04:00",
                 "status": 200, "html": "amazon_ca_bikini_pg2.html"},
            ],
        }
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT rank, asin FROM ca_top100_items ORDER BY rank").fetchall()

    def test_partial_samples_commit_60_items(self):
        report = bikini_ca.verify_snapshot(self.manifest_path, self.database)

        self.assertEqual([p["result"] for p in report["pages"]], ["committed", "committed"],
                         f"两页都应提交，实际: {report['pages']}")
        self.assertEqual(report["row_count"], 60, "纯 HTTP 口径就是 60 条")
        self.assertEqual(report["missing_ranks"], list(range(31, 51)) + list(range(81, 101)),
                         "缺失的正是 31–50 和 81–100 这两段")
        self.assertFalse(report["complete"], "不足 100 条时 complete 必须为 False")
        self.assertEqual(len(self.rows()), 60)

    def test_second_run_resumes_without_reparsing(self):
        bikini_ca.verify_snapshot(self.manifest_path, self.database)
        again = bikini_ca.verify_snapshot(self.manifest_path, self.database)
        self.assertEqual([p["result"] for p in again["pages"]], ["resumed", "resumed"])
        self.assertEqual(len(self.rows()), 60, "重跑不能产生重复")

    def test_csv_is_tied_to_saved_pages_and_preserves_partial_coverage(self):
        out = self.root / "board.csv"
        report = bikini_ca.verify_snapshot(self.manifest_path, self.database, csv_path=out)
        self.assertTrue(out.read_bytes().startswith(b"\xef\xbb\xbf"))
        with out.open(encoding="utf-8-sig", newline="") as stream:
            items = list(csv.DictReader(stream))
        self.assertEqual([int(row["rank"]) for row in items], list(range(1, 31)) + list(range(51, 81)))
        self.assertEqual(len({row["asin"] for row in items}), 60)
        self.assertEqual(report["field_coverage"],
                         {"title": 60, "price_cad": 59, "rating": 60, "rating_count": 60,
                          "image_url": 60})
        self.assertEqual(report["missing_ranges"], [[31, 50], [81, 100]])
        self.assertFalse(report["complete"])
        self.assertEqual(items[0]["source_url"], BASE)
        self.assertEqual(items[-1]["source_url"], BASE + "?pg=2")
        self.assertEqual(items[0]["product_url"], f"https://www.amazon.ca/dp/{items[0]['asin']}")
        pages = report["coverage_by_page"]
        for i, page in enumerate(pages):
            source = self.manifest["pages"][i]
            self.assertEqual(page["sha256"], sha256((self.root / source["html"]).read_bytes()).hexdigest())
            self.assertEqual(page["observed_at"], source["observed_at"])
            self.assertEqual(page["row_count"], 30)

    def test_csv_backfills_earlier_database_using_identical_snapshots(self):
        bikini_ca.verify_snapshot(self.manifest_path, self.database)
        prior_rows = self.rows()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE ca_top100_details")
        out = self.root / "board.csv"
        report = bikini_ca.verify_snapshot(self.manifest_path, self.database, csv_path=out)
        self.assertEqual([page["result"] for page in report["pages"]], ["resumed", "resumed"])
        self.assertEqual(report["field_coverage"]["price_cad"], 59)
        self.assertEqual(self.rows(), prior_rows)
        first = out.read_bytes()
        bikini_ca.verify_snapshot(self.manifest_path, self.database, csv_path=out)
        self.assertEqual(out.read_bytes(), first)

    def test_softwall_snapshot_is_rejected(self):
        """把软墙页当榜单页提交，必须被拒绝。"""
        copyfile(FIXTURES / "amazon_ca_softwall.html", self.root / "softwall.html")
        self.manifest["pages"][0]["html"] = "softwall.html"
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

        report = bikini_ca.verify_snapshot(self.manifest_path, self.database)
        self.assertEqual(report["pages"][0]["result"], "rejected")
        self.assertIn("访问确认", report["pages"][0]["reason"])
        self.assertEqual(report["row_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""加拿大女士泳装低压复测，只使用合成页面。"""
from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spiderkit.spiders import bikini_ca


NODE = "123456"
URL = f"https://www.amazon.ca/gp/bestsellers/fashion/{NODE}"
HEADING = "Amazon Best Sellers in Women's Swimsuits & Cover Ups"


class BikiniCaTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest_path = self.root / "snapshot.json"
        self.database = self.root / "snapshot.sqlite"
        self.manifest = {
            "snapshot": "local-test",
            "node": NODE,
            "kind": "synthetic",
            "pages": [
                {"url": URL, "observed_at": "2026-12-09T09:00:00-04:00",
                 "status": 200, "html": "page1.html"},
                {"url": f"{URL}?pg=2", "observed_at": "2026-12-09T09:00:02-04:00",
                 "status": 200, "html": "page2.html"},
            ],
        }
        self.write_manifest()
        self.write_page(1, range(1, 51))
        self.write_page(2, range(51, 101))

    def write_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def write_page(self, page, ranks, *, heading=HEADING, asin_of=None):
        cards = []
        for rank in ranks:
            asin = asin_of(rank) if asin_of else f"B{rank:09}"
            cards.append(
                f'<div id="gridItemRoot" data-asin="{asin}">'
                f'<span class="zg-bdg-text">#{rank}</span>'
                f'<span class="line-clamp">Product {rank}</span></div>'
            )
        (self.root / f"page{page}.html").write_text(
            f'<html><h1>{heading}</h1>{"".join(cards)}</html>', encoding="utf-8")

    def verify(self):
        return bikini_ca.verify_snapshot(self.manifest_path, self.database)

    def rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT rank, asin FROM ca_top100_items ORDER BY rank").fetchall()

    def test_cli_outputs_exact_ranks_and_is_idempotent(self):
        run_py = Path(__file__).resolve().parents[1] / "run.py"
        cmd = [sys.executable, "-B", str(run_py), "bikini-ca-top100",
               "--manifest", str(self.manifest_path), "--db", str(self.database)]
        first = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=True)
        next_run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertTrue(json.loads(first.stdout)["complete"])
        after = json.loads(next_run.stdout)
        self.assertEqual([page["result"] for page in after["pages"]], ["resumed", "resumed"])
        self.assertEqual(after["row_count"], 100)
        self.assertEqual(after["missing_ranks"], [])
        self.assertEqual(self.rows(), [(rank, f"B{rank:09}") for rank in range(1, 101)])

    def test_search_url_and_wrong_category_heading_are_rejected(self):
        self.manifest["pages"][0]["url"] = "https://www.amazon.ca/s?k=bikini"
        self.write_manifest()
        self.assertIn("最终 URL", self.verify()["pages"][0]["reason"])

        self.manifest["pages"][0]["url"] = URL
        self.write_manifest()
        self.write_page(1, range(1, 51), heading="Best Sellers in Women's Dresses")
        result = self.verify()
        self.assertIn("页面标题", result["pages"][0]["reason"])
        self.assertFalse(result["complete"])
        self.assertEqual(self.rows(), [])

    def test_csv_title_is_literal_and_output_cannot_replace_input(self):
        self.write_page(1, range(1, 51))
        html = self.root / "page1.html"
        html.write_text(html.read_text(encoding="utf-8").replace("Product 1<", "=1+1<", 1),
                        encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CSV 路径"):
            bikini_ca.verify_snapshot(self.manifest_path, self.database, csv_path=html)
        out = self.root / "board.csv"
        result = bikini_ca.verify_snapshot(self.manifest_path, self.database, csv_path=out)
        self.assertTrue(result["complete"])
        with out.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(next(csv.DictReader(stream))["title"], "'=1+1")

    def test_wrong_body_canonical_node_rejects_snapshot(self):
        self.write_page(1, range(1, 51))
        html = self.root / "page1.html"
        body = html.read_text(encoding="utf-8").replace(
            "<h1>", '<link rel="canonical" href="/gp/bestsellers/fashion/999999"><h1>', 1,
        )
        html.write_text(body, encoding="utf-8")
        result = self.verify()
        self.assertFalse(result["complete"])
        self.assertIn("canonical URL", result["pages"][0]["reason"])
        self.assertEqual(result["row_count"], 0)

    def test_reports_missing_and_repeat_even_with_fifty_cards(self):
        self.write_page(1, [rank if rank != 37 else 38 for rank in range(1, 51)])
        result = self.verify()
        self.assertEqual(result["row_count"], 0)
        self.assertIn("缺少排名 [37]", result["pages"][0]["reason"])
        self.assertIn("重复排名 [38]", result["pages"][0]["reason"])

    def test_cross_page_asin_repeat_keeps_only_first_page(self):
        self.write_page(2, range(51, 101),
                        asin_of=lambda rank: f"B{(1 if rank == 51 else rank):09}")
        result = self.verify()
        self.assertEqual(result["row_count"], 50)
        self.assertIn("跨页重复 ASIN", result["pages"][1]["reason"])

    def test_interrupt_and_retry_same_manifest_only_parses_page_two(self):
        original = bikini_ca._page_rows

        def interrupt_page_two(url, body, page):
            if page == 2:
                raise KeyboardInterrupt
            return original(url, body, page)

        with patch.object(bikini_ca, "_page_rows", side_effect=interrupt_page_two):
            before = self.verify()
        self.assertEqual(before["pages"][1]["result"], "interrupted")
        self.assertEqual(before["row_count"], 50)
        with patch.object(bikini_ca, "_page_rows", wraps=original) as parser:
            after = self.verify()
        parser.assert_called_once()
        self.assertEqual(parser.call_args.args[2], 2)
        self.assertTrue(after["complete"])
        self.assertEqual([rank for rank, _ in self.rows()], list(range(1, 101)))

    def test_stop_on_first_refusal_without_reading_another_page(self):
        self.manifest["pages"][0].update(status=429)
        self.write_manifest()
        with patch.object(bikini_ca, "_page_rows") as parser:
            result = self.verify()
        parser.assert_not_called()
        self.assertEqual(len(result["pages"]), 1)
        self.assertIn("HTTP 429", result["pages"][0]["reason"])
        self.assertEqual(result["row_count"], 0)

    def test_modified_committed_page_cannot_mix_with_original(self):
        self.manifest["pages"][1]["status"] = 503
        self.write_manifest()
        self.assertEqual(self.verify()["row_count"], 50)
        self.manifest["pages"][1]["status"] = 200
        self.write_manifest()
        self.write_page(1, range(1, 51), asin_of=lambda rank: f"C{rank:09}")
        result = self.verify()
        self.assertFalse(result["complete"])
        self.assertIn("与本次快照不一致", result["pages"][0]["reason"])
        self.assertEqual(self.rows(), [(rank, f"B{rank:09}") for rank in range(1, 51)])

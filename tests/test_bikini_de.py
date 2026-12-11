"""Acceptance regressions for archived German leaderboard records."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from examples.bikini_de_lab import asin, card, write_html, ORIGIN
from spiderkit.spiders.bikini_de import NODE, atomic_json, board_url, collect, parse_board, parse_detail, price
from spiderkit.spiders.bikini_de_audit import differences


class GermanBoardTests(unittest.TestCase):
    def test_node_comes_from_path_not_referral(self):
        board_url(f"{ORIGIN}/gp/bestsellers/fashion/{NODE}/ref=zg_bs_unv_fashion_5_1981863031_2", 1)
        with self.assertRaises(ValueError):
            board_url(f"{ORIGIN}/gp/bestsellers/fashion/1981863031/ref=zg_bs_unv_fashion_5_{NODE}_2", 1)
        with self.assertRaises(ValueError):
            board_url(f"{ORIGIN}/gp/bestsellers/fashion/{NODE}?pg=2", 1)

    def test_static_resume_skips_confirmed_html_and_keeps_missing_ranks(self):
        with TemporaryDirectory() as temp:
            work = Path(temp)
            pages = [
                {"page": page, **write_html(work, f"board{page}.html", ''.join(map(card, ranks)),
                                           f"{ORIGIN}/gp/bestsellers/fashion/{NODE}?pg={page}")}
                for page, ranks in ((1, range(1, 51)), (2, range(51, 81)))
            ]
            manifest = work / "manifest.json"
            atomic_json(manifest, {"node": NODE, "snapshot": "archive", "kind": "captured", "pages": pages})
            first = collect(manifest, work / "out", page_budget=1)
            self.assertEqual(first["read_pages"], [1])
            self.assertEqual(len(first["board"]), 50)
            (work / "board1.html").unlink()
            second = collect(manifest, work / "out")
            self.assertEqual(second["read_pages"], [2])
            self.assertEqual(second["pages"][1]["missing"], list(range(81, 101)))
            self.assertFalse(second["complete"])
            self.assertEqual(len(second["board"]), 80)
            with closing(sqlite3.connect(work / "out" / "swimwear.sqlite")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM board").fetchone(), (80,))

    def test_repeated_and_out_of_range_rows_fail(self):
        url = f"{ORIGIN}/gp/bestsellers/fashion/{NODE}"
        for content in (card(1) + card(1), card(51), card(1).replace(asin(1), "malformed")):
            with self.subTest(content=content), self.assertRaises(ValueError):
                parse_board(content.encode(), url, 1)

    def test_detail_identity_and_price_are_separate_from_board(self):
        self.assertEqual(price("USD16 ,03"), ("16.03", "USD"))
        self.assertEqual(price("€ 21,50 - € 29,99"), (None, None))
        raw = '<span id="productTitle">Test</span>'
        spec = {"asin": asin(1), "url": f"{ORIGIN}/dp/{asin(2)}", "status": 200,
                "observed_at": "2026-12-10T12:00:00Z"}
        with self.assertRaisesRegex(ValueError, "变体关系"):
            parse_detail(raw.encode(), spec)
        related = f'<div id="twister"><button data-asin="{asin(1)}"></button></div>'
        parsed = parse_detail((raw + related).encode(), spec)
        self.assertEqual((parsed["asin"], parsed["actual_asin"]), (asin(1), asin(2)))
        self.assertIsNone(parsed["price"])

    def test_difference_reports_missing_price_instead_of_zero(self):
        board = parse_board(card(1).encode(), f"{ORIGIN}/gp/bestsellers/fashion/{NODE}", 1)
        changed = [dict(board[0], price=None)]
        matches = differences(board, {asin(1): {}}, {"board": changed, "details": {}})
        amount = next(row for row in matches if row["field"] == "price")
        self.assertEqual((amount["expected"], amount["observed"]), ("21.50", None))
        self.assertIn("missing", [row["state"] for row in matches if row["scope"] == "detail"])

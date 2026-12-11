"""游标分页在变动源上的浏览器、断点和版本回归。"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from examples.concept_lab import Reply, fixture_server
from examples.cursor_catalog_lab import (
    API_PATH, Catalog, FROZEN, INSERTED_AND_DELETED, REORDERED, VERSIONS, catalog_job,
)
from spiderkit.concept.commands import crawl
from test_render import _has_edge


@unittest.skipUnless(_has_edge(), "需要 requirements-render.txt 和本机 Edge")
class CursorRenderTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manifest = self.root / "catalog.json"
        self.result = self.root / "result"

    def job(self, origin, *, max_pages=3):
        config = catalog_job(origin, min_interval=0.04)
        config["rules"][0]["render"]["json_pagination"]["max_pages"] = max_pages
        self.manifest.write_text(json.dumps(config), encoding="utf-8")

    def run_job(self):
        return crawl(self.manifest, self.result)

    def saved_pages(self):
        with closing(sqlite3.connect(self.result / "items.sqlite")) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM concept_render_json ORDER BY url"
            )]

    def first_page(self):
        report = self.run_job()
        self.assertEqual(report["status"], "paused")
        self.assertEqual(report["stop"]["code"], "budget_exhausted")
        self.assertEqual(report["rendering"]["raw_rows"], 0)
        self.assertEqual(report["rendering"]["failed"], 0)
        self.assertEqual(report["rendering"]["json_pages_checkpointed"], 1)
        self.assertEqual(report["network"]["attempts"], 4)
        self.assertEqual(report["items"], 0)
        self.assertEqual(report["pending_requests"], 1)
        self.assertEqual(len(self.saved_pages()), 1)

    def test_two_resumes_keep_frozen_version_after_insert_delete_and_reorder(self):
        catalog = Catalog(probe_scope=True)
        with fixture_server(catalog.reply) as (origin, received):
            self.job(origin)
            self.first_page()
            catalog.live = INSERTED_AND_DELETED
            second = self.run_job()
            self.assertEqual(second["status"], "paused")
            self.assertEqual(second["rendering"]["json_pages_replayed"], 1)
            self.assertEqual(second["rendering"]["json_pages_checkpointed"], 1)
            self.assertEqual(second["items"], 0)
            self.assertEqual(len(self.saved_pages()), 2)
            catalog.live = REORDERED
            third = self.run_job()
            self.assertEqual(third["status"], "completed")
            self.assertEqual(third["rendering"]["json_pages_checkpointed"], 1)
            self.assertEqual(third["rendering"]["json_pages_replayed"], 2)
            self.assertGreaterEqual(third["rendering"]["blocked_resources"]["fetch"], 4)
            self.assertEqual(third["duplicate_items_skipped"], 0)
            self.assertEqual(third["pending_requests"], 0)
            self.assertEqual(len(self.saved_pages()), 3)
            self.assertEqual(self.run_job()["network"]["attempts"], 0)
            self.assertEqual(len(received), 12)
            self.assertEqual([call["status"] for call in catalog.api_calls], [200, 200, 200])
            self.assertEqual([call["live"] for call in catalog.api_calls],
                             [FROZEN, INSERTED_AND_DELETED, REORDERED])
            self.assertEqual([call["snapshot"] for call in catalog.api_calls], [FROZEN] * 3)
            self.assertEqual(len({call["cursor"] for call in catalog.api_calls}), 3)

        rows = [json.loads(line)["values"] for line in
                (self.result / "items.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows, list(VERSIONS[FROZEN]))
        self.assertEqual(third["items"], len(VERSIONS[FROZEN]))
        self.assertIn("B04", {row["id"] for row in rows})
        self.assertNotIn("B07", {row["id"] for row in rows})

    def test_expired_cursor_stops_with_a_durable_reason(self):
        catalog = Catalog()
        with fixture_server(catalog.reply) as (origin, received):
            self.job(origin)
            self.first_page()
            prior = self.saved_pages()
            catalog.live = INSERTED_AND_DELETED
            catalog.fault = "expired"
            report = self.run_job()
            self.assertEqual(report["stop"]["code"], "cursor_expired")
            self.assertEqual(report["stop"]["http_status"], 410)
            self.assertEqual(report["status"], "stopped")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["pending_requests"], 1)
            self.assertEqual(report["rendering"]["json_pages_replayed"], 1)
            self.assertEqual(report["network"]["attempts"], 4)
            self.assertEqual(self.saved_pages(), prior)
            self.assertEqual([call["status"] for call in catalog.api_calls], [200, 410])
            seen_before = len(received)
            held = self.run_job()
            self.assertEqual(held["stop"], report["stop"])
            self.assertEqual(held["status"], "stopped")
            self.assertEqual(held["network"]["attempts"], 0)
            self.assertEqual(len(received), seen_before)

    def test_version_change_preserves_prefix_without_exporting_a_mix(self):
        catalog = Catalog()
        with fixture_server(catalog.reply) as (origin, _):
            self.job(origin)
            self.first_page()
            prior = self.saved_pages()
            catalog.live = INSERTED_AND_DELETED
            catalog.fault = "drift"
            report = self.run_job()
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["rendering"]["failure_codes"], {"json_cursor_snapshot_changed": 1})
            self.assertEqual(self.saved_pages(), prior)
            self.assertEqual([call["snapshot"] for call in catalog.api_calls], [FROZEN, INSERTED_AND_DELETED])

    def test_missing_snapshot_is_unverifiable(self):
        catalog = Catalog()
        catalog.fault = "missing_snapshot"
        with fixture_server(catalog.reply) as (origin, _):
            self.job(origin)
            report = self.run_job()
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["rendering"]["failure_codes"], {"json_cursor_snapshot_required": 1})
            self.assertEqual(self.saved_pages(), [])

    def test_duplicate_key_and_cursor_loop_do_not_commit(self):
        catalog = Catalog()
        with fixture_server(catalog.reply) as (origin, _):
            self.job(origin)
            self.first_page()
            prior = self.saved_pages()
            for fault, code in (("duplicate", "json_cursor_duplicate_key"), ("loop", "json_cursor_loop")):
                with self.subTest(fault=fault):
                    catalog.fault = fault
                    report = self.run_job()
                    self.assertEqual(report["status"], "partial")
                    self.assertEqual(report["items"], 0)
                    self.assertEqual(report["rendering"]["failure_codes"], {code: 1})
                    self.assertEqual(self.saved_pages(), prior)

    def test_first_page_rewind_preserves_checkpoint_and_uses_original_cursor(self):
        catalog = Catalog()
        rewinding = False
        attempts = []

        def respond(target):
            if target.startswith(API_PATH + "?"):
                attempts.append(target)
                if rewinding:
                    body = {"snapshot": FROZEN, "items": list(reversed(VERSIONS[FROZEN][:2])),
                            "next_cursor": "replacement-from-first-page"}
                    return Reply(200, json.dumps(body).encode(), "application/json")
            return catalog.reply(target)

        with fixture_server(respond) as (origin, _):
            self.job(origin)
            self.first_page()
            prior = self.saved_pages()
            rewinding = True
            result = self.run_job()
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["rendering"]["failure_codes"], {"json_cursor_rewound": 1})
            self.assertEqual(result["rendering"]["json_pages_checkpointed"], 0)
            self.assertEqual(result["items"], 0)
            self.assertEqual(self.saved_pages(), prior)
            rewinding = False
            self.assertEqual(self.run_job()["status"], "paused")
            self.assertEqual(self.run_job()["status"], "completed")
            self.assertEqual(attempts[0], attempts[1])
            self.assertFalse(any("replacement-from-first-page" in url for url in attempts))
            rows = [json.loads(line)["values"] for line in
                    (self.result / "items.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows, list(VERSIONS[FROZEN]))

    def test_page_limit_does_not_claim_snapshot_completion(self):
        catalog = Catalog()
        with fixture_server(catalog.reply) as (origin, _):
            self.job(origin, max_pages=1)
            report = self.run_job()
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["rendering"]["failure_codes"], {"json_cursor_page_limit": 1})
            self.assertEqual(len(self.saved_pages()), 1)
            self.assertEqual(len(catalog.api_calls), 1)

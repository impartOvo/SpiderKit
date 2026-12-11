"""本地 SQLite frontier 的恢复验收。"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_contract import GoodFetcher
from spiderkit.core.dedup import SqliteDedup
from spiderkit.core.engine import Engine
from spiderkit.core.models import Request
from spiderkit.core.pipeline import Pipeline
from spiderkit.core.request_storage import FrontierError
from spiderkit.core.settings import Settings
from spiderkit.core.spider import Spider

BASE_URL = "https://example.invalid/"
PARENT = BASE_URL + "parent"
CHILD = BASE_URL + "only-child"


class ParentSpider(Spider):
    name = "parent_job"
    start_urls = [PARENT]

    def parse(self, response):
        yield self.item(url=response.url)
        if response.url == PARENT:
            yield Request(CHILD, callback="parse_child")

    def parse_child(self, response):
        yield self.item(url=response.url, from_child_callback=True)


class CrashAtChild(GoodFetcher):
    def fetch(self, req, **kwargs):
        if req.url == CHILD:
            os._exit(93)
        return super().fetch(req, **kwargs)


class RejectOutput(Pipeline):
    def process_item(self, item):
        raise OSError("fixture output rejected")


def settings_for(path):
    settings = Settings()
    settings.fetch.browser = "off"
    settings.engine.concurrency = 1
    settings.engine.per_domain_delay = 0
    settings.engine.jitter = 0
    settings.dedup.path = str(path / "frontier.db")
    settings.output.dir = str(path)
    settings.output.database = str(path / "items.db")
    settings.output.pipeline = "jsonl+sqlite"
    return settings


def crash_after_parent(path):
    engine = Engine(ParentSpider(), settings_for(Path(path)))
    engine.chain = [CrashAtChild()]
    engine.run()


class TestFrontierResume(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.settings = settings_for(self.folder)
        self.db = self.settings.dedup.path

    def open_queue(self):
        return closing(SqliteDedup(self.db))

    def fetch_with(self, spider, pipeline=None):
        fetcher = GoodFetcher()
        engine = Engine(spider, self.settings)
        engine.chain = [fetcher]
        if pipeline is not None:
            engine.pipeline = pipeline
        return engine.run(), fetcher.calls

    def rows(self, database, sql, parameters=()):
        with closing(sqlite3.connect(database)) as conn:
            return conn.execute(sql, parameters).fetchall()

    def test_killed_process_resumes_only_the_unfinished_child(self):
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); "
             "from test_frontier_resume import crash_after_parent; crash_after_parent(sys.argv[2])",
             str(Path(__file__).resolve().parent), str(self.folder)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 93, result.stdout + result.stderr)
        self.assertEqual(self.rows(self.db, "SELECT fp FROM done"), [(Request(PARENT).fingerprint(),)])
        self.assertEqual(self.rows(self.settings.output.database, "SELECT url FROM items"), [(PARENT,)])

        failed, calls = self.fetch_with(ParentSpider(), RejectOutput())
        self.assertEqual(calls, [CHILD])
        self.assertEqual(failed["pipeline_errors"], 1)
        self.assertEqual(self.rows(self.db, "SELECT fp FROM done"), [(Request(PARENT).fingerprint(),)])

        resumed, calls = self.fetch_with(ParentSpider())
        self.assertEqual(calls, [CHILD])
        self.assertEqual(resumed["resumed"], 1)
        self.assertEqual(resumed["items"], 1)
        items = [json.loads(line) for line in (self.folder / "items.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([item["url"] for item in items], [PARENT, CHILD])
        self.assertTrue(items[1]["from_child_callback"])
        self.assertEqual(self.rows(self.settings.output.database, "SELECT url FROM items ORDER BY id"),
                         [(PARENT,), (CHILD,)])
        self.assertEqual(self.fetch_with(ParentSpider())[1], [])

    def test_recovery_keeps_priority_fifo_namespace_and_total_budget(self):
        class Seeds(Spider):
            name = "budget"

            def start_requests(self):
                yield Request(BASE_URL + "middle")
                yield Request(BASE_URL + "fresh")
                yield Request(BASE_URL + "over-budget")

            def parse(self, response):
                return None

        records = [
            Request(BASE_URL + "last", priority=9),
            Request(BASE_URL + "first", priority=-1),
            Request(BASE_URL + "middle", priority=-1),
        ]
        self.settings.engine.max_urls = 4
        with self.open_queue() as queue:
            for req in records:
                self.assertIsNotNone(queue.add_request(req, Seeds.name))
            self.assertIsNone(queue.add_request(records[2], Seeds.name))
            queue.add_request(Request(BASE_URL + "other-namespace"), "elsewhere")
        stats, urls = self.fetch_with(Seeds())
        self.assertEqual(stats["resumed"], 3)
        self.assertEqual(urls, [records[1].url, records[2].url, records[0].url, BASE_URL + "fresh"])
        self.assertEqual(self.fetch_with(Seeds())[1], [])
        with self.open_queue() as queue:
            self.assertEqual(queue.scheduled_count(Seeds.name), 4)
            self.assertEqual(len(queue.pending_requests("elsewhere")), 1)

    def test_old_fingerprints_stay_intact_and_are_not_replayed(self):
        class Legacy(Spider):
            name = "legacy"
            start_urls = [PARENT, CHILD, BASE_URL + "fresh"]

            def parse(self, response):
                return None

        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE frontier (ns TEXT, fp TEXT, ts INTEGER, PRIMARY KEY(ns,fp));
                CREATE TABLE done (ns TEXT, fp TEXT, ts INTEGER, PRIMARY KEY(ns,fp));
            """)
            db.executemany("INSERT INTO frontier VALUES (?, ?, 1)", [
                (Legacy.name, Request(PARENT).fingerprint()), (Legacy.name, Request(CHILD).fingerprint()),
            ])
            db.execute("INSERT INTO done VALUES (?, ?, 1)", (Legacy.name, Request(PARENT).fingerprint()))
        stats, calls = self.fetch_with(Legacy())
        self.assertEqual(stats["legacy_unrecoverable"], 1)
        self.assertEqual(calls, [BASE_URL + "fresh"])
        self.assertEqual(self.rows(self.db, "SELECT COUNT(*) FROM frontier"), [(2,)])
        self.assertIn((Request(PARENT).fingerprint(), 1), self.rows(self.db, "SELECT fp, ts FROM done"))
        self.assertEqual(self.fetch_with(Legacy())[1], [])

    def test_resume_round_trips_request_parameters_and_binary_body(self):
        request = Request(BASE_URL + "form", method="POST", params={"page": 2},
                          headers={"Accept": "application/json"}, data=b"form=1",
                          meta={"depth": 2, "page": {"items": [1, False, None]}},
                          callback="parse_child", need_browser=True, priority=5)
        with self.open_queue() as queue:
            key = queue.add_request(request, "roundtrip")
        with self.open_queue() as queue:
            saved_key, saved = queue.pending_requests("roundtrip")[0]
            self.assertEqual(saved_key, key)
            self.assertEqual(saved, request)
            self.assertEqual(saved.fingerprint(), request.fingerprint())

    def test_rejected_payload_or_db_write_does_not_hold_slot(self):
        rejected = [
            Request(PARENT, meta={"object": object()}),
            Request(PARENT, headers={"Authorization": "fixture-token"}),
            Request(BASE_URL + "path?api_key=x"),
            Request(PARENT, json_body={"nested": [{"token": "fixture-token"}]}),
            Request(PARENT, meta={"custom": (1, 2)}),
            Request(PARENT, method="POST", data=b"password=fixture",
                    headers={"Content-Type": "application/x-www-form-urlencoded"}),
            Request(PARENT, method="POST", data='{"password":"fixture"}',
                    headers={"Content-Type": "application/json"}),
        ]
        with self.open_queue() as queue:
            for index, request in enumerate(rejected):
                with self.subTest(case=index):
                    with self.assertRaises(FrontierError):
                        queue.add_request(request, "limits")
            self.assertEqual(queue.scheduled_count("limits"), 0)
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("""CREATE TRIGGER reject_request BEFORE INSERT ON frontier_request
                            BEGIN SELECT RAISE(ABORT, 'fixture insert rejected'); END""")
            with self.assertRaises(FrontierError):
                queue.add_request(Request(PARENT), "limits")
            self.assertEqual(queue.scheduled_count("limits"), 0)
            self.assertEqual(self.rows(self.db, "SELECT COUNT(*) FROM frontier"), [(0,)])
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("DROP TRIGGER reject_request")
            self.assertEqual(queue.add_request(Request(PARENT), "limits"), Request(PARENT).fingerprint())

    def test_child_admission_failure_leaves_the_parent_pending(self):
        with self.open_queue():
            pass
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TRIGGER reject_child BEFORE INSERT ON frontier_request
                          WHEN instr(NEW.payload, 'only-child') > 0
                          BEGIN SELECT RAISE(ABORT, 'fixture child rejected'); END""")
        failed, calls = self.fetch_with(ParentSpider())
        self.assertEqual(calls, [PARENT])
        self.assertEqual(failed["frontier_errors"], 1)
        self.assertEqual(self.rows(self.db, "SELECT fp FROM done"), [])
        with self.open_queue() as queue:
            self.assertEqual(queue.scheduled_count(ParentSpider.name), 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TRIGGER reject_child")
        self.assertEqual(self.fetch_with(ParentSpider())[1], [PARENT, CHILD])

    def test_auto_boundaries_use_the_original_seed_after_restart(self):
        class SubdomainSpider(Spider):
            name = "subdomains"

            def parse(self, response):
                return None

        first = Request("https://a.example.invalid/details", priority=1)
        second = Request("https://b.example.invalid/details", priority=2)
        with self.open_queue() as queue:
            seed = queue.add_request(Request(PARENT), SubdomainSpider.name)
            queue.add_request(first, SubdomainSpider.name)
            queue.add_request(second, SubdomainSpider.name)
            queue.mark_done(seed, SubdomainSpider.name)
        self.assertEqual(self.fetch_with(SubdomainSpider())[1], [first.url, second.url])

    def test_explicit_dont_filter_requests_have_separate_completion_keys(self):
        request = Request(PARENT, dont_filter=True)
        with self.open_queue() as queue:
            first = queue.add_request(request, "repeat")
            second = queue.add_request(request, "repeat")
            self.assertNotEqual(first, second)
            queue.mark_done(first, "repeat")
        with self.open_queue() as queue:
            self.assertEqual(queue.pending_requests("repeat"), [(second, request)])

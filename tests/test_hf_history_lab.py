"""Recovery contracts exercised offline, with no requests to the public service."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from examples.hf_archive_source import HubSource, ORIGIN, REPO, REVISION, TREE_PATH, next_native_cursor
from examples.hf_history_lab import API_PATH, CATALOG_PATH, Adapter, _make_job, _project
from spiderkit.concept.commands import ItemStore
from spiderkit.concept.json_paging import JsonCheckpoints
from spiderkit.concept.spec import Job
from spiderkit.core.models import Request


_FILES = {f"file-{key}": {"oid": str(key) * 40, "size": key} for key in range(1, 5)}
_LOCAL = "http://127.0.0.1:54321"


class ExampleSource:
    def __init__(self):
        self.history = _FILES
        self.reopen_calls = 0
        self.page_calls = []

    def reopen(self):
        self.reopen_calls += 1
        return self.history

    def page(self, cursor):
        self.page_calls.append(cursor)
        if cursor is None:
            return dict(list(_FILES.items())[:2]), "native-from-hub"
        if cursor != "native-from-hub":
            raise ValueError("Wrong native continuation.")
        return dict(list(_FILES.items())[2:]), None


class HubRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "baseline.json").write_text(json.dumps({"files": _FILES}), encoding="utf-8")
        self.source = ExampleSource()
        self.adapter = Adapter(self.root, "initial", self.source)
        self.items = self.root / "original" / "items.sqlite"

    def checkpoint(self, stop_code="cursor_expired"):
        with patch("examples.hf_history_lab.time.time", return_value=1000):
            initial = json.loads(self.adapter.reply(API_PATH).body)
        alias = initial["next_cursor"]
        cold = Adapter(self.root, "expired", self.source)
        with patch("examples.hf_history_lab.time.time", return_value=1020):
            self.assertEqual(cold.reply(f"{API_PATH}?cursor={alias}").status, 410)
        _make_job(self.root, _LOCAL)
        self.items.parent.mkdir()
        with closing(sqlite3.connect(self.items)) as db:
            store = ItemStore(db, Job.load(self.root / "job.json"))
            store.save_stop({"code": stop_code, "url": _LOCAL + API_PATH, "http_status": 410,
                             "resume_at": None})
            JsonCheckpoints(db).write(Request(_LOCAL + CATALOG_PATH).fingerprint(), _LOCAL + API_PATH,
                                      "application/json", json.dumps(initial).encode())
        return alias

    def current_gate(self):
        with closing(sqlite3.connect(self.items)) as db:
            row = db.execute("SELECT stop_json FROM concept_job WHERE id=1").fetchone()[0]
            return json.loads(row) if row else None

    def test_cold_adapter_observes_deadline_from_sqlite_and_never_sends_upstream(self):
        alias = self.checkpoint()
        self.assertEqual(self.source.page_calls, [None])
        self.assertEqual(self.adapter.ledger.read(alias)["deadline"], 1018)
        self.assertEqual(self.adapter.ledger.read(alias)["expired_at"], 1020)
        self.assertEqual(self.current_gate()["code"], "cursor_expired")

    def test_restores_only_after_independent_commit_verification(self):
        alias = self.checkpoint()
        restore = Adapter(self.root, "restore", self.source)
        self.source.history = {"different": {"oid": "f" * 40, "size": 2}}
        with self.assertRaisesRegex(ValueError, "does not match"):
            restore.restore(_LOCAL)
        self.assertEqual(self.current_gate()["code"], "cursor_expired")
        self.assertEqual(self.adapter.ledger.read(alias)["deadline"], 1018)

        self.source.history = _FILES
        with patch("examples.hf_history_lab.time.time", return_value=1021):
            restore.restore(_LOCAL)
            renewed = restore.reply(f"{API_PATH}?cursor={alias}")
        self.assertIsNone(self.current_gate())
        self.assertEqual(self.source.reopen_calls, 2)
        self.assertEqual(self.source.page_calls, [None, "native-from-hub"])
        batch = json.loads(renewed.body)
        self.assertEqual(batch["snapshot"], REVISION)
        self.assertEqual(dict((row["id"], row["title"]) for row in batch["items"]),
                         dict(list(_project(_FILES).items())[2:]))
        self.assertIsNone(batch["next_cursor"])

    def test_does_not_clear_a_different_stop_reason(self):
        self.checkpoint("access_denied")
        with self.assertRaisesRegex(ValueError, "cursor-expiry gate"):
            Adapter(self.root, "restore", self.source).restore(_LOCAL)
        self.assertEqual(self.current_gate()["code"], "access_denied")
        self.assertEqual(self.source.reopen_calls, 0)

    def test_native_continuation_cannot_change_version_scope_or_page_options(self):
        query = "?expand=false&recursive=false&limit=2&cursor=value%2B%2F"
        self.assertEqual(next_native_cursor(ORIGIN + TREE_PATH + query), "value+/")
        for url in (ORIGIN + TREE_PATH.replace(REVISION, "main") + query,
                    "https://example.org" + TREE_PATH + query,
                    ORIGIN + TREE_PATH + query + "&cursor=extra",
                    ORIGIN + TREE_PATH + query.replace("limit=2", "limit=3")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                next_native_cursor(url)

    def test_hub_robots_exclusion_blocks_the_archive_read(self):
        calls = []

        def transport(request):
            calls.append(request.url.path)
            return httpx.Response(200, text=f"User-agent: *\nDisallow: {REPO}\n")

        with HubSource(self.root / "upstream.jsonl", "test", transport=httpx.MockTransport(transport)) as source:
            with self.assertRaisesRegex(ValueError, "robots"):
                source.reopen()
        self.assertEqual(calls, ["/robots.txt"])

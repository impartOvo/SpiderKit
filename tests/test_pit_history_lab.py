"""Offline regression of archive PIT recovery contracts. No live service is contacted."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import httpx

from examples.hf_history_lab import API_PATH, CATALOG_PATH, _make_job, _write
from examples.pit_archive_source import INDEX, REVISION, Hit, NativePitExpired, SearchArchive, _expiry_type
from examples.pit_history_lab import NativeAdapter, confirmed_position
from spiderkit.concept.commands import ItemStore
from spiderkit.concept.json_paging import JsonCheckpoints
from spiderkit.concept.spec import Job
from spiderkit.core.models import Request


_FILES = {f"file-{position}": {"oid": str(position) * 40, "size": position} for position in range(1, 5)}
_ORIGIN = "http://127.0.0.1:54321"
_IDENTITY = {"index": INDEX, "uuid": "archive-index", "revision": REVISION, "write_block": True}
_MISSING = "search_context_missing_exception"


class FakeEngine:
    def __init__(self):
        self.identity = _IDENTITY
        self.opens = 0
        self.calls = []
        self.old_expired = False

    def verify(self, _):
        return self.identity

    def open_pit(self):
        self.opens += 1
        return f"pit-{self.opens}"

    def search(self, pit, *, floor=0, after=None):
        self.calls.append((pit, floor, after))
        if self.old_expired and pit == "pit-1":
            raise NativePitExpired(404, _MISSING)
        ordinal = (after[0] if after else floor) + 1
        key = f"file-{ordinal}"
        return Hit(key, _FILES[key], ordinal, [ordinal], pit)


class NativeArchiveTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        _write(self.directory / "baseline.json", {"files": _FILES})
        _write(self.directory / "engine.json", {"archive": _IDENTITY})
        self.original = self.directory / "original"
        self.original.mkdir()
        self.db_path = self.original / "items.sqlite"
        _make_job(self.directory, _ORIGIN, budget=5, max_pages=4)

    def _save_two_pages(self, adapter):
        database = sqlite3.connect(self.db_path)
        with closing(database) as db:
            self.store = ItemStore(db, Job.load(self.directory / "job.json"))
            checkpoints = JsonCheckpoints(db)
            fp = Request(_ORIGIN + CATALOG_PATH).fingerprint()
            page_url = API_PATH
            for _ in range(2):
                reply = adapter.reply(page_url)
                self.assertEqual(reply.status, 200)
                checkpoints.write(fp, _ORIGIN + page_url, "application/json", reply.body)
                page_url = API_PATH + "?cursor=" + json.loads(reply.body)["next_cursor"]
            self.store.save_stop({"code": "cursor_expired", "url": _ORIGIN + API_PATH,
                                  "http_status": 410, "resume_at": None})
        return page_url

    def _gate(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute("SELECT stop_json FROM concept_job WHERE id=1").fetchone()[0]

    def test_engine_expiry_distinguishes_other_http_errors(self):
        error = {"error": {"type": "search_phase_execution_exception",
                           "root_cause": [{"type": _MISSING}]}}
        self.assertEqual(_expiry_type(404, error), _MISSING)
        self.assertIsNone(_expiry_type(403, error))
        self.assertIsNone(_expiry_type(404, {"error": {"type": "index_not_found_exception"}}))
        self.assertIsNone(_expiry_type(404, {"error": "not found"}))

    def test_two_saved_pages_survive_a_cold_native_cursor_recovery(self):
        source = FakeEngine()
        old = NativeAdapter(self.directory, "initial", source)
        expected_next = self._save_two_pages(old)
        cold = NativeAdapter(self.directory, "restore", source)
        with self.assertRaisesRegex(ValueError, "native OpenSearch expiration"):
            cold.restore(_ORIGIN)
        self.assertIsNotNone(self._gate())
        self.assertEqual(source.opens, 1)

        source.old_expired = True
        self.assertEqual(old.reply(expected_next).status, 410)
        source.identity = {**_IDENTITY, "uuid": "another-index"}
        with self.assertRaisesRegex(ValueError, "archive index"):
            cold.restore(_ORIGIN)
        self.assertIsNotNone(self._gate())

        source.identity = _IDENTITY
        cold.restore(_ORIGIN)
        self.assertIsNone(self._gate())
        third = json.loads(cold.reply(expected_next).body)
        self.assertEqual(third["snapshot"], REVISION)
        self.assertEqual(third["items"][0]["id"], "file-3")
        fourth = json.loads(cold.reply(API_PATH + "?cursor=" + third["next_cursor"]).body)
        self.assertEqual(fourth["items"][0]["id"], "file-4")
        self.assertIsNone(fourth["next_cursor"])
        self.assertEqual(source.calls, [
            ("pit-1", 0, None), ("pit-1", 0, [1]), ("pit-1", 0, [2]),
            ("pit-2", 2, None), ("pit-2", 2, [3]),
        ])

    def test_changed_checkpoint_does_not_define_a_resume_position(self):
        adapter = NativeAdapter(self.directory, "initial", FakeEngine())
        self._save_two_pages(adapter)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            _, position, anchor = confirmed_position(db, _ORIGIN, _FILES)
            self.assertEqual((position, anchor), (2, "file-2"))
            url, body = db.execute("SELECT url, body FROM concept_render_json WHERE url LIKE '%?%'").fetchone()
            wrong = json.loads(body)
            wrong["snapshot"] = "latest"
            db.execute("UPDATE concept_render_json SET body=? WHERE url=?", (json.dumps(wrong).encode(), url))
            with self.assertRaisesRegex(ValueError, "archive prefix"):
                confirmed_position(db, _ORIGIN, _FILES)

    def test_wire_uses_stable_range_in_new_pit_and_preserves_actual_error(self):
        sent = []

        def transport(request):
            body = json.loads(request.content)
            sent.append(body)
            if body["pit"]["id"] == "expired-pit":
                return httpx.Response(404, json={"status": 404, "error": {"type": _MISSING}})
            return httpx.Response(200, json={
                "_shards": {"failed": 0}, "hits": {"hits": [{"_index": INDEX, "sort": [3],
                    "_source": {"revision": REVISION, "archive_position": 3,
                                "path": "file-3", **_FILES["file-3"]}}],
                },
            })

        wire = self.directory / "native.jsonl"
        with SearchArchive(_ORIGIN, wire, "test", transport=httpx.MockTransport(transport)) as source:
            with self.assertRaises(NativePitExpired):
                source.search("expired-pit", after=[2])
            self.assertEqual(source.search("new-pit", floor=2).ordinal, 3)
        self.assertEqual(sent[0]["search_after"], [2])
        self.assertNotIn("search_after", sent[1])
        self.assertEqual(sent[1]["query"], {"range": {"archive_position": {"gt": 2}}})
        events = [json.loads(line) for line in wire.read_text("utf-8").splitlines()]
        self.assertEqual(events[0]["engine_response"]["error"]["type"], _MISSING)
        self.assertEqual(events[1]["positions"], [3])
        with self.assertRaisesRegex(ValueError, "loopback"):
            SearchArchive("http://archive.example:9200", wire, "test")

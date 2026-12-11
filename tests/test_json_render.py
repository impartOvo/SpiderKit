"""低压测试 JavaScript 触发的 JSON 分页、冷却和断点。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.concept_lab import Reply, fixture_server
from spiderkit.concept.commands import crawl
from test_render import _has_edge


_APP = "/static/scroll.js"
_API = "/api/items"
_ROBOTS = Reply(body=b"User-agent: *\nDisallow:\n", content_type="text/plain")
_SCRIPT = Reply(content_type="application/javascript; charset=utf-8", body=b"""
let next = 1;
let loading = false;
let more = true;
async function load() {
  if (!more || loading) return;
  loading = true;
  try {
    const result = await fetch("/api/items?page=" + next);
    const body = await result.json();
    for (const item of body.items) {
      const entry = document.createElement("div");
      entry.className = "quote";
      entry.style.minHeight = "230px";
      const text = document.createElement("span");
      text.className = "text";
      text.textContent = item.text;
      entry.append(text);
      document.querySelector("main").append(entry);
    }
    next++;
    more = body.has_next;
  } catch (e) {
    document.querySelector("main").dataset.failed = "yes";
  } finally {
    loading = false;
  }
}
window.addEventListener("scroll", load);
load();
""".strip())


def _batch(number: int, *, mismatched=False) -> Reply:
    ids = (1, 2) if number == 1 else (3, 4)
    body = {"page": 1 if mismatched else number, "has_next": number == 1,
            "items": [{"text": f"Quote {number}"} for number in ids]}
    return Reply(body=json.dumps(body).encode(), content_type="application/json; charset=utf-8")


def _document(extra="") -> Reply:
    return Reply(body=f'<!doctype html><main></main>{extra}<script src="{_APP}"></script>'.encode())


@unittest.skipUnless(_has_edge(), "需要 requirements-render.txt 和本机 Edge")
class JsonRenderTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def job(self, origin, name="scroll", *, enabled=True, budget=7):
        rule = {"path": "/scroll", "format": "html", "rows": ".quote",
                "fields": {"text": {"css": ".text"}}, "key": "text"}
        if enabled:
            rule["render"] = {
                "wait_for": ".quote .text", "timeout_seconds": 3,
                "script_paths": [_APP],
                "json_pagination": {"path": _API, "items_field": "items", "max_pages": 2},
            }
        file = self.root / f"{name}.json"
        file.write_text(json.dumps({
            "scope": {origin: ["/scroll", _APP, _API]}, "seeds": [origin + "/scroll"],
            "rules": [rule], "max_requests": budget, "concurrency": 1,
            "min_interval": 0.04, "max_depth": 0,
        }), encoding="utf-8")
        return file, self.root / name

    def events(self, report, out):
        return [json.loads(line) for line in (out / report["events"]).read_text(encoding="utf-8").splitlines()]

    def checkpoints(self, out):
        with closing(sqlite3.connect(out / "items.sqlite")) as db:
            return [row[0] for row in db.execute("SELECT url FROM concept_render_json ORDER BY url")]

    def test_page_js_two_batches_three_consistent_runs_with_strict_get_scope(self):
        with fixture_server(lambda _: Reply()) as (outside, leaked):
            extra = (
                f'<script>fetch("{outside}{_API}?page=1").catch(()=>{{}});'
                f'fetch("{_API}?page=1", {{method:"POST"}}).catch(()=>{{}});'
                f'fetch("{_API}?page=99").catch(()=>{{}});'
                f'fetch("{_API}?page=1&unused=1").catch(()=>{{}});'
                'fetch("/outside").catch(()=>{});</script>'
            )

            def respond(path):
                return {"/robots.txt": _ROBOTS, "/scroll": _document(extra), _APP: _SCRIPT,
                        _API + "?page=1": _batch(1), _API + "?page=2": _batch(2)}[path]

            with fixture_server(respond) as (origin, seen):
                plain, out = self.job(origin, "raw", enabled=False)
                raw = crawl(plain, out)
                self.assertEqual(raw["items"], 0)
                self.assertEqual(raw["status"], "partial")
                self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/scroll"])
                hashes = set()
                for index in range(3):
                    offset = len(seen)
                    job, out = self.job(origin, f"with-json-{index}")
                    result = crawl(job, out)
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual(result["items"], 4)
                    self.assertEqual(result["rendering"]["raw_rows"], 0)
                    self.assertEqual(result["rendering"]["json_pages_checkpointed"], 2)
                    self.assertEqual(result["rendering"]["json_pages_replayed"], 0)
                    self.assertEqual(result["duplicate_items_skipped"], 0)
                    self.assertEqual(result["network"]["attempts"], 5)
                    requests = seen[offset:]
                    self.assertEqual([row["path"] for row in requests], [
                        "/robots.txt", "/scroll", _APP, f"{_API}?page=1", f"{_API}?page=2",
                    ])
                    wire = [event for event in self.events(result, out) if event["event"] == "http"]
                    self.assertEqual([event["purpose"] for event in wire],
                                     ["robots", "data", "script", "json", "json"])
                    starts = [event["started_monotonic"] for event in wire]
                    self.assertGreaterEqual(min(b - a for a, b in zip(starts, starts[1:])), 0.039)
                    self.assertEqual(result["rendering"]["blocked_resources"].get("fetch"), 5)
                    hashes.add(sha256((out / "items.jsonl").read_bytes()).hexdigest())
                self.assertEqual(len(hashes), 1)
                self.assertEqual(leaked, [])

    def test_request_budget_preserves_first_api_page_across_resume(self):
        def respond(path):
            return {"/robots.txt": _ROBOTS, "/scroll": _document(), _APP: _SCRIPT,
                    _API + "?page=1": _batch(1), _API + "?page=2": _batch(2)}[path]

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin, budget=4)
            first = crawl(job, out)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["stop"]["code"], "budget_exhausted")
            self.assertEqual(first["rendering"]["failed"], 0)
            self.assertEqual(first["events_by_type"]["render_stopped"], 1)
            self.assertEqual(first["network"]["attempts"], 4)
            self.assertEqual(first["rendering"]["json_pages_checkpointed"], 1)
            self.assertEqual(first["pending_requests"], 1)
            self.assertEqual(first["items"], 0)
            self.assertEqual(self.checkpoints(out), [origin + _API + "?page=1"])
            second = crawl(job, out)
            self.assertEqual(second["status"], "completed")
            self.assertEqual(second["items"], 4)
            self.assertEqual(second["rendering"]["json_pages_replayed"], 1)
            self.assertEqual(second["rendering"]["json_pages_checkpointed"], 1)
            self.assertEqual(second["duplicate_items_skipped"], 0)
            self.assertEqual(second["network"]["attempts"], 4)
            self.assertEqual(Counter(row["path"] for row in seen), Counter(
                {"/robots.txt": 2, "/scroll": 2, _APP: 2, _API + "?page=1": 1, _API + "?page=2": 1}
            ))
            self.assertEqual(crawl(job, out)["network"]["attempts"], 0)

    def test_page_two_429_honors_cooldown_and_reuses_checkpoint(self):
        limited = True

        def respond(path):
            if path == _API + "?page=2":
                return Reply(429, headers={"Retry-After": "120"}) if limited else _batch(2)
            return {"/robots.txt": _ROBOTS, "/scroll": _document(), _APP: _SCRIPT,
                    _API + "?page=1": _batch(1)}[path]

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin)
            first = crawl(job, out)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["stop"]["code"], "rate_limited")
            self.assertEqual(first["stop"]["http_status"], 429)
            self.assertEqual(first["rendering"]["failed"], 0)
            self.assertEqual(first["rendering"]["json_pages_checkpointed"], 1)
            self.assertEqual(first["network"]["attempts"], 5)
            count_before = len(seen)
            held = crawl(job, out)
            self.assertEqual(held["network"]["attempts"], 0)
            self.assertEqual(held["stop"]["resume_at"], first["stop"]["resume_at"])
            self.assertEqual(len(seen), count_before)
            limited = False
            with patch("spiderkit.concept.commands.time.time", return_value=first["stop"]["resume_at"] + 1):
                after = crawl(job, out)
            self.assertEqual(after["status"], "completed")
            self.assertEqual(after["items"], 4)
            self.assertEqual(after["rendering"]["json_pages_replayed"], 1)
            self.assertNotIn(_API + "?page=1", [row["path"] for row in seen[count_before:]])

    def test_wrong_json_page_is_not_checkpointed_and_can_resume(self):
        wrong = True

        def respond(path):
            return {"/robots.txt": _ROBOTS, "/scroll": _document(), _APP: _SCRIPT,
                    _API + "?page=1": _batch(1), _API + "?page=2": _batch(2, mismatched=wrong)}[path]

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin)
            first = crawl(job, out)
            self.assertEqual(first["status"], "partial")
            self.assertEqual(first["items"], 0)
            self.assertEqual(first["pending_requests"], 1)
            self.assertEqual(self.checkpoints(out), [origin + _API + "?page=1"])
            codes = [row["code"] for row in self.events(first, out) if row["event"] == "render_failed"]
            self.assertEqual(codes, ["json_page_mismatch"])
            cutoff = len(seen)
            wrong = False
            later = crawl(job, out)
            self.assertEqual(later["items"], 4)
            self.assertEqual(later["status"], "completed")
            self.assertNotIn(_API + "?page=1", [row["path"] for row in seen[cutoff:]])

    def test_json_path_disallowed_by_robots_never_reaches_server(self):
        rules = Reply(body=b"User-agent: *\nDisallow: /api/items\n", content_type="text/plain")
        with fixture_server(lambda path: {"/robots.txt": rules, "/scroll": _document(), _APP: _SCRIPT}[path]) as (
            origin, seen
        ):
            job, out = self.job(origin)
            result = crawl(job, out)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["items"], 0)
            self.assertEqual(result["events_by_type"]["robots_skip"], 1)
            self.assertEqual(result["network"]["attempts"], 3)
            self.assertEqual(self.checkpoints(out), [])
            self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/scroll", _APP])

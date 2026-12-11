"""同一组 JS 分页样本的低压回归，网络只连测试服务器。"""
from __future__ import annotations

from collections import Counter
from importlib.util import find_spec
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.concept_lab import Reply, fixture_server
from spiderkit.concept.commands import crawl


_APP = "/static/quotes.js"
_ROBOTS = Reply(body=b"User-agent: *\nDisallow:\n", content_type="text/plain")
_SCRIPT = Reply(content_type="text/javascript; charset=utf-8", body=b"""
function renderQuotes(ids, next) {
  setTimeout(() => {
    const root = document.querySelector("main");
    for (const id of ids) {
      const entry = document.createElement("div");
      entry.className = "quote";
      const text = document.createElement("span");
      text.className = "text";
      text.textContent = "Quote " + id;
      entry.append(text);
      root.append(entry);
    }
    if (next) {
      const link = document.createElement("a");
      link.className = "next";
      link.href = next;
      root.append(link);
    }
  }, 50);
}
""".strip())


def _html(numbers=(1, 2), next_url=None, extra="", headers=None) -> Reply:
    content = (f'<!doctype html><main></main>{extra}<script src="{_APP}"></script>'
               f'<script>renderQuotes({json.dumps(numbers)}, {json.dumps(next_url)});</script>')
    return Reply(body=content.encode(), headers=headers or {})


def _has_edge():
    locations = (
        Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
        Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
    )
    return find_spec("playwright") is not None and any(location.is_file() for location in locations)


@unittest.skipUnless(_has_edge(), "渲染回归需要 requirements-render.txt 和本机 Edge")
class RenderTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def job(self, origin, name="quotes", *, use_browser=True, budget=8, allow_script=True):
        path = self.root / (name + ".json")
        rule = {"path": "/js", "format": "html", "rows": ".quote", "follow": "a.next",
                "fields": {"text": {"css": ".text"}}, "key": "text"}
        if use_browser:
            rule["render"] = {"wait_for": ".quote .text", "timeout_seconds": 2,
                              "script_paths": [_APP]}
        allowed = ["/js"]
        if allow_script:
            allowed.append(_APP)
        data = {"scope": {origin: allowed}, "seeds": [origin + "/js/"], "rules": [rule],
                "concurrency": 1, "min_interval": 0.04, "max_requests": budget, "max_depth": 1}
        path.write_text(json.dumps(data), encoding="utf-8")
        return path, self.root / name

    def trace(self, data, out):
        return [json.loads(line) for line in (out / data["events"]).read_text(encoding="utf-8").splitlines()]

    def test_http_empty_render_three_consistent_runs_and_no_network_escape(self):
        with fixture_server(lambda _: Reply()) as (other, forbidden):
            def respond(path):
                return {
                    "/robots.txt": _ROBOTS,
                    "/js/": _html(next_url="/js/2",
                                  extra=f'<img src="/outside.png"><script src="{other}{_APP}"></script>'),
                    "/js/2": _html(numbers=(3, 4)),
                    _APP: _SCRIPT,
                }[path]

            with fixture_server(respond) as (origin, seen):
                plain, plain_out = self.job(origin, "http", use_browser=False)
                report = crawl(plain, plain_out)
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["items"], 0)
                self.assertEqual(report["empty_page_causes"], {"check_rendering_or_selector": 1})
                self.assertEqual(report["network"]["attempts"], 2)
                results = []
                for attempt in range(3):
                    offset = len(seen)
                    job, out = self.job(origin, f"render-{attempt}")
                    report = crawl(job, out)
                    self.assertEqual(report["status"], "completed")
                    self.assertEqual(report["items"], 4)
                    self.assertEqual(report["pending_requests"], 0)
                    self.assertEqual(report["network"]["attempts"], 5)
                    self.assertEqual(report["rendering"]["pages"], 2)
                    self.assertEqual(report["rendering"]["raw_rows"], 0)
                    self.assertEqual(report["rendering"]["rendered_rows"], 4)
                    self.assertGreaterEqual(report["rendering"]["blocked_resources"]["image"], 1)
                    self.assertGreaterEqual(report["rendering"]["blocked_resources"]["script"], 1)
                    actual = seen[offset:]
                    self.assertEqual([r["path"] for r in actual], ["/robots.txt", "/js/", _APP, "/js/2", _APP])
                    wire = [event for event in self.trace(report, out) if event["event"] == "http"]
                    self.assertEqual([event["purpose"] for event in wire],
                                     ["robots", "data", "script", "data", "script"])
                    starts = [event["started_monotonic"] for event in wire]
                    self.assertGreaterEqual(min(b - a for a, b in zip(starts, starts[1:])), 0.039)
                    results.append(hashlib.sha256((out / "items.jsonl").read_bytes()).hexdigest())
                self.assertEqual(len(set(results)), 1)
            self.assertEqual(forbidden, [])

    def test_budget_pause_and_resume_skip_confirmed_rendered_page(self):
        with fixture_server(lambda path: {
            "/robots.txt": _ROBOTS, "/js/": _html(next_url="/js/2"),
            "/js/2": _html((3, 4)), _APP: _SCRIPT,
        }[path]) as (origin, seen):
            job, out = self.job(origin, budget=3)
            first = crawl(job, out)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["stop"]["code"], "budget_exhausted")
            self.assertEqual(first["network"]["attempts"], 3)
            self.assertEqual(first["pending_requests"], 1)
            self.assertEqual(first["items"], 2)
            second = crawl(job, out)
            self.assertEqual(second["status"], "completed")
            self.assertEqual(second["network"]["attempts"], 3)
            self.assertEqual(second["items"], 4)
            self.assertEqual(second["duplicate_items_skipped"], 0)
            third = crawl(job, out)
            self.assertEqual(third["network"]["attempts"], 0)
            self.assertEqual(third["rendering"]["pages"], 0)
            self.assertEqual(third["items"], 4)
            self.assertEqual(Counter(row["path"] for row in seen),
                             Counter({"/robots.txt": 2, "/js/": 1, "/js/2": 1, _APP: 2}))

    def test_script_still_obeys_scope_and_robots(self):
        for location in ("scope", "robots"):
            with self.subTest(location=location):
                rules = (b"User-agent: *\nDisallow: " + _APP.encode()) if location == "robots" else _ROBOTS.body
                with fixture_server(lambda path: Reply(body=rules, content_type="text/plain")
                                    if path == "/robots.txt" else _html()) as (origin, seen):
                    job, out = self.job(origin, location, allow_script=location != "scope")
                    report = crawl(job, out)
                    self.assertEqual(report["status"], "partial")
                    self.assertEqual(report["items"], 0)
                    self.assertEqual(report["pending_requests"], 1)
                    self.assertEqual(report["rendering"]["failed"], 1)
                    self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/js/"])
                    if location == "robots":
                        self.assertEqual(report["events_by_type"]["robots_skip"], 1)

    def test_http_denial_stops_before_starting_edge(self):
        with fixture_server(lambda path: _ROBOTS if path == "/robots.txt" else Reply(403)) as (
            origin, seen
        ):
            job, out = self.job(origin)
            with patch("spiderkit.concept.render.OfflineRenderer._start",
                       side_effect=AssertionError("Edge started for a denied page")) as start:
                result = crawl(job, out)
            start.assert_not_called()
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["stop"]["code"], "access_denied")
            self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/js/"])
            self.assertEqual(result["rendering"]["pages"], 0)

    def test_script_429_retains_cooldown(self):
        with fixture_server(lambda path: {
            "/robots.txt": _ROBOTS, "/js/": _html(),
            _APP: Reply(429, headers={"Retry-After": "120"}),
        }[path]) as (origin, seen):
            job, out = self.job(origin)
            result = crawl(job, out)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(result["stop"]["code"], "rate_limited")
            self.assertEqual(result["stop"]["http_status"], 429)
            self.assertEqual(result["items"], 0)
            self.assertEqual(result["pending_requests"], 1)
            self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/js/", _APP])
            self.assertEqual(crawl(job, out)["network"]["attempts"], 0)

    def test_browser_timeout_keeps_request_and_preserves_page_csp(self):
        def respond(path):
            return _ROBOTS if path == "/robots.txt" else Reply(
                body=b'<main></main><script>document.querySelector("main").innerHTML='
                     b'"<div class=quote><span class=text>should be blocked</span></div>"</script>',
                headers={"Content-Security-Policy": "script-src 'none'"},
            )

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin)
            report = crawl(job, out)
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["pending_requests"], 1)
            failed = [row for row in self.trace(report, out) if row["event"] == "render_failed"]
            self.assertEqual([row["code"] for row in failed], ["render_selector_timeout"])
            self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/js/"])

    def test_rendered_confirmation_page_stops_even_without_ready_element(self):
        def respond(path):
            return _ROBOTS if path == "/robots.txt" else Reply(
                body=b'<html><head><title>Initial</title></head><body><script>'
                     b'document.title="Verify you are human";</script></body></html>',
            )

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin)
            report = crawl(job, out)
            self.assertEqual(report["status"], "stopped")
            self.assertEqual(report["stop"]["code"], "challenge")
            self.assertEqual(report["items"], 0)
            self.assertEqual(report["events_by_type"]["render_stopped"], 1)
            self.assertEqual([row["path"] for row in seen], ["/robots.txt", "/js/"])

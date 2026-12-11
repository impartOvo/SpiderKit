"""概念版端到端验证。所有网络地址都是本机测试服务器。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.concept_lab import Reply, fixture_server, html_rows, json_rows, sample_job
from spiderkit.concept.commands import crawl, replay
from spiderkit.concept.http import retry_time


RUN = Path(__file__).resolve().parents[1] / "run.py"
ROBOTS = Reply(body=b"User-agent: *\nDisallow:\n", content_type="text/plain")


class ConceptTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def job(self, origin, pages, name="sample", **settings):
        manifest = self.root / f"{name}.json"
        manifest.write_text(json.dumps(sample_job(origin, pages, **settings)), encoding="utf-8")
        return manifest, self.root / name

    def command(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(RUN), *map(str, args)],
            capture_output=True, encoding="utf-8", timeout=20,
        )

    def test_cli_follows_html_and_json_links_and_replays_both(self):
        def respond(path):
            return {
                "/robots.txt": ROBOTS,
                "/html": html_rows([1, 2], "/html?page=2"),
                "/html?page=2": html_rows([2, 3]),
                "/api": json_rows([1], "/api?page=2"),
                "/api?page=2": json_rows([2]),
            }[path]

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin, ["/html", "/api"], concurrency=2)
            first = self.command("--log-level", "INFO", "crawl", "--job", job, "--out", out)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("scoped downloader", first.stderr)
            report = json.loads(first.stdout)
            self.assertEqual(report["network"]["attempts"], len(seen))
            self.assertEqual(len(seen), 5)
            self.assertEqual(report["pages_committed_this_run"], 4)
            self.assertEqual(report["items"], 5)
            self.assertEqual(report["duplicate_items_skipped"], 1)
            self.assertEqual(report["logical_success_rate"], 1.0)
            self.assertEqual(report["pending_requests"], 0)
            self.assertEqual(json.loads((out / "report.json").read_text(encoding="utf-8")), report)
            events = [json.loads(line) for line in (out / report["events"]).read_text(
                encoding="utf-8").splitlines()]
            self.assertEqual(len([event for event in events if event["event"] == "http"]), len(seen))

            for path, reply, expected in (("/html", respond("/html"), 2), ("/api", respond("/api"), 1)):
                body = self.root / "body"
                body.write_bytes(reply.body)
                result = self.command("crawl-replay", "--job", job, "--url", origin + path, "--body", body)
                self.assertEqual(result.returncode, 0, result.stderr)
                parsed = json.loads(result.stdout)
                self.assertEqual(parsed["network_attempts"], 0)
                self.assertEqual(len(parsed["items"]), expected)
                self.assertEqual(parsed["follow"], [origin + path + "?page=2"])
            self.assertEqual(len(seen), 5)

    def test_scope_checks_discovered_links_and_every_redirect(self):
        with fixture_server(lambda _: html_rows([1])) as (other, leaked):
            def respond(path):
                return {
                    "/robots.txt": ROBOTS,
                    "/html": html_rows([1], "/another-path"),
                    "/html/redirect": Reply(302, headers={"Location": other + "/html"}),
                    "/html/path-redirect": Reply(302, headers={"Location": "/apiculture"}),
                    "/html/same-origin": Reply(302, headers={"Location": "/html/landing"}),
                    "/html/landing": html_rows([2]),
                }[path]

            with fixture_server(respond) as (origin, seen):
                job, out = self.job(origin, [
                    "/html", "/html/redirect", "/html/path-redirect", "/html/same-origin",
                ])
                report = crawl(job, out)
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["events_by_type"]["scope_skip"], 3)
                self.assertEqual(report["pages_committed_this_run"], 2)
                self.assertEqual(report["network"]["attempts"], 6)
                self.assertEqual(Counter(item["path"] for item in seen), Counter({
                    "/robots.txt": 1, "/html": 1, "/html/redirect": 1, "/html/path-redirect": 1,
                    "/html/same-origin": 1, "/html/landing": 1,
                }))
                self.assertEqual(leaked, [])
                invalid_job, invalid_out = self.job(origin, ["/html-extra"], name="invalid")
                with self.assertRaisesRegex(ValueError, "种子超出"):
                    crawl(invalid_job, invalid_out)
                self.assertEqual(len(seen), 6)

    def test_robots_disallow_and_crawl_delay(self):
        def respond(path):
            if path == "/robots.txt":
                return Reply(body=b"User-agent: SpiderKitConcept\nDisallow: /html\n"
                             b"Allow: /html/allowed\nCrawl-delay: 0.05\n",
                             content_type="text/plain")
            return html_rows([1])

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin, ["/html", "/html/allowed"], concurrency=2)
            report = crawl(job, out)
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["events_by_type"]["robots_skip"], 1)
            self.assertEqual([entry["path"] for entry in seen], ["/robots.txt", "/html/allowed"])
            self.assertEqual(report["network"]["attempts"], 2)
            self.assertEqual(report["robots_delays"][origin]["crawl_delay_seconds"], 0.05)
            self.assertEqual(report["robots_delays"][origin]["effective_interval_seconds"], 0.05)
            events = [json.loads(line) for line in
                      (out / report["events"]).read_text(encoding="utf-8").splitlines()]
            starts = [event["started_monotonic"] for event in events if event["event"] == "http"]
            self.assertEqual(len(starts), 2)
            self.assertGreaterEqual(starts[1] - starts[0], 0.049)
            delay_index = next(i for i, event in enumerate(events) if event["event"] == "robots_delay")
            data_index = next(i for i, event in enumerate(events) if event.get("purpose") == "data")
            self.assertLess(delay_index, data_index)

    def test_wire_budget_includes_robots_and_redirect_then_resumes(self):
        def respond(path):
            if path == "/robots.txt":
                return ROBOTS
            if path == "/html/redirect":
                return Reply(302, headers={"Location": "/html/landing"})
            return html_rows([1] if path == "/html" else [2])

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin, ["/html", "/html/redirect"], max_requests=3)
            first = crawl(job, out)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["stop"]["code"], "budget_exhausted")
            self.assertEqual(first["network"]["attempts"], 3)
            self.assertEqual(first["pending_requests"], 1)
            self.assertEqual(first["items"], 1)
            self.assertEqual([item["path"] for item in seen], ["/robots.txt", "/html", "/html/redirect"])
            again = crawl(job, out)
            self.assertEqual(again["status"], "completed")
            self.assertEqual(again["network"]["attempts"], 3)
            self.assertEqual(again["items"], 2)
            self.assertEqual([item["path"] for item in seen[3:]],
                             ["/robots.txt", "/html/redirect", "/html/landing"])
            empty = crawl(job, out)
            self.assertEqual(empty["network"]["attempts"], 0)
            self.assertEqual(empty["items"], 2)

    def test_429_503_hold_across_restarts_and_honor_retry_after(self):
        for status, code in ((429, "rate_limited"), (503, "service_unavailable")):
            with self.subTest(status=status):
                state = {"limited": True}

                def respond(path):
                    if path == "/robots.txt":
                        return ROBOTS
                    if state["limited"]:
                        return Reply(status, headers={"Retry-After": "120"})
                    return html_rows([1] if path == "/html" else [2])

                with fixture_server(respond) as (origin, seen):
                    job, out = self.job(origin, ["/html", "/html/next"], name=str(status))
                    first = crawl(job, out)
                    self.assertEqual(first["status"], "paused")
                    self.assertEqual(first["stop"]["code"], code)
                    self.assertEqual(first["stop"]["http_status"], status)
                    self.assertEqual([item["path"] for item in seen], ["/robots.txt", "/html"])
                    held = crawl(job, out)
                    self.assertEqual(held["network"]["attempts"], 0)
                    self.assertEqual(held["stop"]["resume_at"], first["stop"]["resume_at"])
                    state["limited"] = False
                    with patch("spiderkit.concept.commands.time.time",
                               return_value=first["stop"]["resume_at"] + 1):
                        after = crawl(job, out)
                    self.assertEqual(after["status"], "completed")
                    self.assertEqual(after["items"], 2)
        with patch("spiderkit.concept.http.time.time", return_value=0):
            self.assertEqual(retry_time("Thu, 01 Jan 1970 00:02:00 GMT"), 120)

    def test_denial_and_challenge_stop_without_another_fetch(self):
        cases = (
            ("access_denied", Reply(403)),
            ("challenge", Reply(body=b"<title>Verify you are human</title>")),
        )
        for expected, blocked in cases:
            with self.subTest(expected=expected):
                with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else blocked) as (
                    origin, seen
                ):
                    job, out = self.job(origin, ["/html", "/html/next"], name=expected)
                    first = crawl(job, out)
                    self.assertEqual(first["status"], "stopped")
                    self.assertEqual(first["stop"]["code"], expected)
                    again = crawl(job, out)
                    self.assertEqual(again["network"]["attempts"], 0)
                    self.assertEqual([item["path"] for item in seen], ["/robots.txt", "/html"])
                    self.assertEqual(first["items"], 0)

    def test_confirmation_page_stops_before_extraction_and_stays_stopped(self):
        body = (RUN.parent / "tests" / "fixtures" / "amazon_ca_softwall.html").read_bytes()
        with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else Reply(body=body)) as (
            origin, seen
        ):
            job, out = self.job(origin, ["/html", "/html/next"])
            result = crawl(job, out)
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["stop"]["code"], "softwall")
            self.assertIsNone(result["stop"]["resume_at"])
            self.assertEqual(result["items"], 0)
            self.assertNotIn("parsed", result["events_by_type"])
            self.assertNotIn("parse_error", result["events_by_type"])
            self.assertEqual([item["path"] for item in seen], ["/robots.txt", "/html"])

            # DSH 版可能已写入带截止时间的记录。过期也不能自动恢复。
            legacy_stop = {**result["stop"], "resume_at": time.time() - 10}
            with closing(sqlite3.connect(out / "items.sqlite")) as db, db:
                db.execute("UPDATE concept_job SET stop_json = ?", (json.dumps(legacy_stop),))
            again = crawl(job, out)
            self.assertEqual(again["status"], "stopped")
            self.assertIsNone(again["stop"]["resume_at"])
            self.assertEqual(again["network"]["attempts"], 0)
            snapshot = self.root / "confirm.html"
            snapshot.write_bytes(body)
            checked = replay(job, origin + "/html", snapshot)
            self.assertEqual(checked["status"], "stopped")
            self.assertEqual(checked["network_attempts"], 0)
            self.assertEqual(len(seen), 2)

    def test_zero_rows_report_evidence_and_preserve_explicit_empty_rule(self):
        cases = (
            ("script", "/html", Reply(body=b"<html><script></script><div id='app'></div></html>"),
             False, "check_rendering_or_selector", "partial"),
            ("selector", "/html", Reply(body=b"<html><body><div>nothing found</div></body></html>"),
             False, "check_selector_or_empty_source", "partial"),
            ("permitted", "/api", json_rows([]), True, "empty_collection", "completed"),
        )
        for name, route, payload, allowed, cause, expected_status in cases:
            with self.subTest(name=name):
                with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else payload) as (
                    origin, _
                ):
                    job, out = self.job(origin, [route], name=name)
                    if allowed:
                        config = json.loads(job.read_text(encoding="utf-8"))
                        config["rules"][-1]["allow_empty"] = True
                        job.write_text(json.dumps(config), encoding="utf-8")
                    result = crawl(job, out)
                    self.assertEqual(result["status"], expected_status)
                    self.assertEqual(result["items"], 0)
                    self.assertEqual(result["empty_page_causes"], {cause: 1})
                    events = [json.loads(row) for row in
                              (out / result["events"]).read_text(encoding="utf-8").splitlines()]
                    event = next(row for row in events if row["event"] == "empty_page")
                    self.assertEqual(event["rows_matched"], 0)
                    self.assertEqual(event["body_bytes"], len(payload.body))
                    self.assertEqual(event["allow_empty"], allowed)
                    fixture = self.root / f"{name}.snapshot"
                    fixture.write_bytes(payload.body)
                    checked = replay(job, origin + route, fixture)
                    self.assertEqual(checked["status"], "completed" if allowed else "failed")
                    self.assertEqual(checked["empty_page"]["likely_cause"], cause)
                    self.assertEqual(checked["network_attempts"], 0)

    def test_duplicate_business_key_rejects_entire_page(self):
        with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else html_rows([1, 1])) as (
            origin, _
        ):
            job, out = self.job(origin, ["/html"])
            result = crawl(job, out)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["items"], 0)
            self.assertEqual(result["pending_requests"], 1)
            trace = (out / result["events"]).read_text(encoding="utf-8")
            self.assertIn("第 1 条重复", trace)

    def test_unexpected_robots_document_pauses_with_zero_data_requests(self):
        with fixture_server(lambda _: Reply(body=b"<html><title>Login</title></html>")) as (origin, seen):
            job, out = self.job(origin, ["/html"])
            first = crawl(job, out)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["stop"]["code"], "robots_unavailable")
            held = crawl(job, out)
            self.assertEqual(held["network"]["attempts"], 0)
            self.assertEqual([item["path"] for item in seen], ["/robots.txt"])

    def test_network_failure_retries_once_within_budget(self):
        calls = Counter()

        def respond(path):
            calls[path] += 1
            if path == "/robots.txt":
                return ROBOTS
            return None if calls[path] == 1 else html_rows([1])

        with fixture_server(respond) as (origin, seen):
            job, out = self.job(origin, ["/html"])
            report = crawl(job, out)
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["network"]["attempts"], 3)
            self.assertEqual(report["network"]["transport_failures"], 1)
            self.assertEqual(report["events_by_type"]["retry"], 1)
            self.assertEqual(len(seen), 3)
            self.assertEqual(report["items"], 1)

    def test_bad_json_required_fields_and_body_cap_leave_pending(self):
        for name, reply, event in (
            ("schema", Reply(body=b'{"items":[{"id":1,"name":"kept only on success"},{"id":2}]}', content_type="application/json"), "parse_error"),
            ("invalid-json", Reply(body=b'{"items":', content_type="application/json"), "parse_error"),
            ("large", Reply(body=b"x" * 2048, content_type="application/json"), "request_error"),
        ):
            with self.subTest(name=name):
                with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else reply) as (
                    origin, seen
                ):
                    job, out = self.job(origin, ["/api"], name=name, max_body_bytes=1024)
                    report = crawl(job, out)
                    self.assertEqual(report["status"], "partial")
                    self.assertEqual(report["events_by_type"][event], 1)
                    self.assertEqual(report["pending_requests"], 1)
                    self.assertEqual(report["items"], 0)
                    self.assertEqual(report["network"]["attempts"], len(seen))

    def test_process_exits_after_output_commit_then_resumes_idempotently(self):
        child = """
import os
from pathlib import Path
import sys
from spiderkit.concept.commands import crawl
from spiderkit.core.dedup import SqliteDedup

original = SqliteDedup.mark_done
def exit_before_second_confirmation(self, fp, namespace):
    if self.count() == 1:
        os._exit(73)
    original(self, fp, namespace)

SqliteDedup.mark_done = exit_before_second_confirmation
crawl(Path(sys.argv[1]), Path(sys.argv[2]))
"""
        with fixture_server(lambda path: ROBOTS if path == "/robots.txt" else html_rows(
            [1] if path == "/html" else [2]
        )) as (origin, seen):
            job, out = self.job(origin, ["/html", "/html/two"])
            first = subprocess.run([sys.executable, "-B", "-c", child, str(job), str(out)],
                                   cwd=RUN.parent, capture_output=True, timeout=20)
            self.assertEqual(first.returncode, 73, first.stderr.decode(errors="replace"))
            with closing(sqlite3.connect(out / "items.sqlite")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM concept_items").fetchone()[0], 2)
            report = crawl(job, out)
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["engine"]["resumed"], 1)
            self.assertEqual(report["items"], 2)
            self.assertEqual(report["duplicate_items_skipped"], 1)
            self.assertEqual(Counter(item["path"] for item in seen),
                             Counter({"/robots.txt": 2, "/html": 1, "/html/two": 2}))

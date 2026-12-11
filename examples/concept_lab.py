"""用本机 HTTP 服务器运行概念版演示和分档压力测试。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from spiderkit.concept.commands import crawl


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    content_type: str = "text/html; charset=utf-8"
    headers: dict = field(default_factory=dict)


@contextmanager
def fixture_server(resolve, *, port=0):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        wbufsize = 16384

        def handle(self):
            try:
                super().handle()
            except ConnectionError:
                pass  # 客户端在限流、正文上限或崩溃测试结束时会关闭连接。

        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append({"path": self.path, "at": time.monotonic()})
            reply = resolve(self.path)
            if reply is None:
                self.close_connection = True
                return
            try:
                self.send_response(reply.status)
                self.send_header("Content-Type", reply.content_type)
                self.send_header("Content-Length", str(len(reply.body)))
                for name, value in reply.headers.items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.wfile.write(reply.body)
                self.wfile.flush()
            except (ConnectionError, OSError):
                pass  # 故障场景的客户端可能已经退出。

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def sample_job(origin: str, pages: list[str], **settings) -> dict:
    return {
        "scope": {origin: ["/html", "/api"]},
        "seeds": [origin + page for page in pages],
        "rules": [
            {
                "path": "/html", "format": "html", "rows": ".entry", "key": "id",
                "required": ["title"], "follow": "a.next",
                "fields": {"id": {"attr": "data-id"}, "title": {"css": ".title"}},
            },
            {
                "path": "/api", "format": "json", "rows": "items", "key": "id",
                "required": ["title"], "follow": "next",
                "fields": {"id": "id", "title": "name", "value": "metrics.value"},
            },
        ],
        **settings,
    }


def html_rows(entries: list[int], follow: str = "") -> Reply:
    body = ["<!doctype html><meta charset=utf-8>"]
    body.extend(f'<div class="entry" data-id="{key}"><span class="title">条目 {key}</span></div>'
                for key in entries)
    if follow:
        body.append(f'<a class="next" href="{follow}">下一页</a>')
    return Reply(body="".join(body).encode())


def json_rows(entries: list[int], follow: str | None = None) -> Reply:
    payload = {"items": [{"id": key, "name": f"条目 {key}", "metrics": {"value": key * 2}}
                         for key in entries], "next": follow}
    return Reply(body=json.dumps(payload, ensure_ascii=False).encode(),
                 content_type="application/json; charset=utf-8")


def _case(directory: Path, pages: int, workers: int, server_delay: float, *, paginated: bool) -> dict:
    directory.mkdir()
    seeds = []
    for index in range(pages if not paginated else 2):
        prefix = "/html" if index % 2 == 0 else "/api"
        seeds.append(f"{prefix}?page={index}")

    def resolve(target: str) -> Reply:
        url = urlsplit(target)
        if url.path == "/robots.txt":
            return Reply(body=b"User-agent: *\nDisallow: /test-denied\n", content_type="text/plain")
        time.sleep(server_delay)
        index = int(parse_qs(url.query)["page"][0])
        follow = f"{url.path}?page={index + 2}" if paginated and index + 2 < pages else ""
        entries = [index * 3 + delta for delta in (1, 2, 3)]
        if url.path == "/html":
            return html_rows(entries, follow)
        return json_rows(entries, follow or None)

    with fixture_server(resolve) as (origin, server_requests):
        job_file = directory / "job.json"
        job_file.write_text(json.dumps(sample_job(
            origin, seeds, concurrency=workers, max_requests=pages + 10,
        ), indent=2), encoding="utf-8")
        (directory / "sample.html").write_bytes(resolve("/html?page=0").body)
        (directory / "sample.json").write_bytes(resolve("/api?page=1").body)
        result = crawl(job_file, directory / "result")
        server_count = len(server_requests)
    expected = pages * 3
    summary = {
        "case": directory.name, "seeds": len(seeds), "data_pages_expected": pages,
        "concurrency": workers, "server_delay_ms": round(server_delay * 1000, 3),
        "elapsed_s": result["elapsed_s"], "attempts": result["network"]["attempts"],
        "server_received": server_count, "p95_ms": result["network"]["p95_ms"],
        "attempts_per_second": result["network"]["attempts_per_second"],
        "pages_committed": result["pages_committed_this_run"],
        "logical_success_rate": result["logical_success_rate"],
        "records_expected": expected, "records": result["items"],
        "duplicates": result["duplicate_items_skipped"], "pending": result["pending_requests"],
        "status": result["status"], "replay_html_url": origin + "/html?page=0",
        "replay_json_url": origin + "/api?page=1",
        "passed": result["status"] == "completed" and result["items"] == expected
                  and result["pages_committed_this_run"] == pages
                  and result["network"]["attempts"] == server_count == pages + 1
                  and result["duplicate_items_skipped"] == 0,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--profile", choices=["quick", "pressure"], default="quick")
    args = parser.parse_args()
    run_dir = args.out / ("lab-" + uuid4().hex[:10])
    run_dir.mkdir(parents=True)
    cases = [(6, 2)] if args.profile == "quick" else [(50, 1), (250, 1), (250, 4), (1000, 8)]
    results = [
        _case(run_dir / f"{pages}-pages-{workers}-workers", pages, workers, server_delay=0.012,
              paginated=args.profile == "quick")
        for pages, workers in cases
    ]
    report = {"profile": args.profile, "directory": str(run_dir.resolve()), "cases": results,
              "passed": all(result["passed"] for result in results)}
    data = json.dumps(report, ensure_ascii=False, indent=2)
    (run_dir / "summary.json").write_text(data + "\n", encoding="utf-8")
    print(data)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

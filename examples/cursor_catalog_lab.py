"""可变目录的本机游标演示。页面实际运行 JavaScript，采集进程逐段重启。"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from operator import itemgetter
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qsl, urlsplit

from examples.concept_lab import Reply, fixture_server


CATALOG_PATH = "/catalog"
SCRIPT_PATH = "/static/catalog.js"
API_PATH = "/api/catalog"
FROZEN = "catalog-v1"
INSERTED_AND_DELETED = "catalog-v2"
REORDERED = "catalog-v3"

_V1 = ("B01", "B02", "B03", "B04", "B05", "B06")
_V2 = ("B07", "B01", "B02", "B03", "B05", "B06")
_V3 = ("B06", "B07", "B02", "B05", "B03", "B01")
VERSIONS = {
    version: tuple({"id": key, "title": f"Book {key}"} for key in ids)
    for version, ids in ((FROZEN, _V1), (INSERTED_AND_DELETED, _V2), (REORDERED, _V3))
}
_ROBOTS = Reply(body=b"User-agent: *\nDisallow:\n", content_type="text/plain")
_SCRIPT = Reply(content_type="application/javascript; charset=utf-8", body=b"""
let cursor = null;
let loading = false;
let more = true;
async function load() {
  if (loading || !more) return;
  loading = true;
  try {
    const query = cursor === null ? "" : "?cursor=" + encodeURIComponent(cursor);
    const response = await fetch("/api/catalog" + query);
    if (!response.ok) return;
    const batch = await response.json();
    for (const item of batch.items) {
      const row = document.createElement("article");
      row.className = "book";
      row.dataset.id = item.id;
      row.style.minHeight = "240px";
      const title = document.createElement("span");
      title.className = "title";
      title.textContent = item.title;
      row.append(title);
      document.querySelector("main").append(row);
    }
    cursor = batch.next_cursor;
    more = cursor !== null;
  } finally {
    loading = false;
  }
}
window.addEventListener("scroll", () => load().catch(() => {}));
load().catch(() => {});
""".strip())
_PROBES = """<script>
fetch("/api/catalog?cursor=unknown").catch(()=>{});
fetch("/api/catalog?cursor=unknown&cursor=extra").catch(()=>{});
fetch("/api/catalog?extra=1").catch(()=>{});
fetch("/api/catalog", {method:"POST"}).catch(()=>{});
</script>"""
_PAGE_SIZE = 2


def _json_reply(payload: dict, status: int = 200) -> Reply:
    return Reply(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")


def _cursor(version: str, offset: int) -> str:
    return f"{version} +/{offset}="


class Catalog:
    def __init__(self, *, probe_scope: bool = False) -> None:
        extra = _PROBES if probe_scope else ""
        self.document = Reply(body=(
            f'<!doctype html><meta charset="utf-8"><main></main>{extra}<script src="{SCRIPT_PATH}"></script>'
        ).encode("utf-8"))
        self.live = FROZEN
        self.fault: str | None = None
        self.api_calls: list[dict] = []
        self.positions = {
            _cursor(version, offset): (version, offset)
            for version, rows in VERSIONS.items() for offset in range(_PAGE_SIZE, len(rows), _PAGE_SIZE)
        }

    def reply(self, target: str) -> Reply:
        if target == "/robots.txt":
            return _ROBOTS
        if target == CATALOG_PATH:
            return self.document
        if target == SCRIPT_PATH:
            return _SCRIPT

        url = urlsplit(target)
        if url.path != API_PATH:
            return Reply(404)
        query = parse_qsl(url.query, keep_blank_values=True)
        token = query[0][1] if len(query) == 1 and query[0][0] == "cursor" else None
        if query and token not in self.positions:
            self.api_calls.append({"cursor": token, "status": 400})
            return _json_reply({"error": "unknown_cursor"}, 400)

        version, offset = self.positions[token] if token is not None else (self.live, 0)
        if token is not None and self.fault == "expired":
            self.api_calls.append({"cursor": token, "snapshot": version, "live": self.live, "status": 410})
            return _json_reply({"error": "cursor_expired"}, 410)

        if token is not None and self.fault == "drift":
            version = self.live
        rows = list(VERSIONS[version][offset:offset + _PAGE_SIZE])
        if token is not None and self.fault == "duplicate":
            rows[0] = VERSIONS[version][0]
        following = offset + _PAGE_SIZE
        next_cursor = _cursor(version, following) if following < len(VERSIONS[version]) else None
        if token is not None and self.fault == "loop":
            next_cursor = token
        payload = {"items": rows, "next_cursor": next_cursor}
        if self.fault != "missing_snapshot":
            payload["snapshot"] = version
        self.api_calls.append({"cursor": token, "snapshot": payload.get("snapshot"), "live": self.live,
                               "status": 200, "keys": [row["id"] for row in rows]})
        return _json_reply(payload)


def catalog_job(origin: str, *, budget: int = 4, min_interval: float = 0.15) -> dict:
    return {
        "scope": {origin: [CATALOG_PATH, SCRIPT_PATH, API_PATH]},
        "seeds": [origin + CATALOG_PATH],
        "rules": [{
            "path": CATALOG_PATH, "format": "html", "rows": ".book",
            "fields": {"id": {"attr": "data-id"}, "title": {"css": ".title"}},
            "key": "id", "required": ["title"],
            "render": {
                "wait_for": ".book .title", "timeout_seconds": 5, "script_paths": [SCRIPT_PATH],
                "json_pagination": {"path": API_PATH, "items_field": "items", "cursor": {}, "max_pages": 3},
            },
        }],
        "concurrency": 1, "min_interval": min_interval, "max_requests": budget, "max_depth": 0,
    }


def _values(directory: Path) -> list[dict]:
    return [json.loads(line)["values"] for line in (directory / "items.jsonl").read_text("utf-8").splitlines()]


def _segment(job: Path, directory: Path, catalog: Catalog, received: list[dict]) -> dict:
    previous_calls, previous_received = len(catalog.api_calls), len(received)
    run_script = Path(__file__).resolve().parents[1] / "run.py"
    command = [sys.executable, "-B", str(run_script), "crawl", "--job", str(job), "--out", str(directory)]
    process = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=60)
    result = json.loads(process.stdout)
    status = result.get("status")
    if status not in {"completed", "paused"} or process.returncode != (0 if status == "completed" else 2):
        raise RuntimeError(f"目录实验未完成此段：{result.get('stop') or result.get('message') or process.stderr}")
    wire_receipts = received[previous_received:]
    if result["network"]["attempts"] != len(wire_receipts):
        raise RuntimeError("采集报告与服务器接收次数不一致")
    events = [json.loads(line) for line in (directory / result["events"]).read_text("utf-8").splitlines()]
    sends = [event["started_monotonic"] for event in events if event["event"] == "http"]
    return {
        "status": status, "stop": result["stop"], "actual_requests": len(wire_receipts),
        "smallest_send_interval_seconds": min((b - a for a, b in zip(sends, sends[1:])), default=None),
        "api_calls": catalog.api_calls[previous_calls:],
        "checkpointed": [event["page"] for event in events if event["event"] == "json_page_checkpointed"],
        "replayed": [event["page"] for event in events if event["event"] == "json_page_replayed"],
        "items": result["items"], "pending_requests": result["pending_requests"],
        "result_dir": directory.name, "events": result["events"],
    }


def demo(directory: Path) -> dict:
    directory.mkdir(parents=True)
    catalog = Catalog()
    with fixture_server(catalog.reply) as (origin, received):
        resume_job = directory / "resume-job.json"
        fresh_job = directory / "fresh-job.json"
        resume_job.write_text(json.dumps(catalog_job(origin), indent=2), encoding="utf-8")
        fresh_job.write_text(json.dumps(catalog_job(origin, budget=6), indent=2), encoding="utf-8")
        frozen_result = directory / "frozen"
        fresh_result = directory / "fresh"

        segments = [_segment(resume_job, frozen_result, catalog, received)]
        catalog.live = INSERTED_AND_DELETED
        segments.append(_segment(resume_job, frozen_result, catalog, received))
        catalog.live = REORDERED
        segments.append(_segment(resume_job, frozen_result, catalog, received))
        newer = _segment(fresh_job, fresh_result, catalog, received)

    frozen_rows, fresh_rows = _values(frozen_result), _values(fresh_result)
    sort_key = itemgetter("id")
    if ([segment["status"] for segment in segments] != ["paused", "paused", "completed"]
            or [segment["replayed"] for segment in segments] != [[], [1], [1, 2]]
            or any(len(segment["api_calls"]) != 1 or segment["api_calls"][0]["snapshot"] != FROZEN
                   for segment in segments)
            or frozen_rows != sorted(VERSIONS[FROZEN], key=sort_key)
            or fresh_rows != sorted(VERSIONS[REORDERED], key=sort_key)):
        raise RuntimeError("冻结版本或新任务的结果与目录基准不一致")

    old_ids, new_ids = {row["id"] for row in frozen_rows}, {row["id"] for row in fresh_rows}
    return {
        "initial_snapshot": FROZEN, "current_snapshot": REORDERED,
        "expected_source_order": {version: [row["id"] for row in rows] for version, rows in VERSIONS.items()},
        "frozen_segments": segments, "fresh_current_run": newer,
        "inserted": sorted(new_ids - old_ids), "deleted": sorted(old_ids - new_ids),
        "frozen_output_keys": sorted(old_ids), "fresh_output_keys": sorted(new_ids),
        "frozen_jsonl_sha256": sha256((frozen_result / "items.jsonl").read_bytes()).hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    directory = parser.parse_args().out.resolve()
    result = demo(directory)
    output = json.dumps(result, ensure_ascii=False, indent=2)
    (directory / "对账.json").write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()

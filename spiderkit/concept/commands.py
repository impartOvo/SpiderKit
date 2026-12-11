"""命令行运行入口和可重放的诊断产物。"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import AsyncExitStack, closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from cssselect import SelectorError
import httpx

from ..core.engine import Engine
from ..core.models import Request, Response
from ..core.pipeline import Pipeline
from ..core.request_storage import FrontierError
from ..core.settings import Settings
from .http import ScopedDownloader
from .json_paging import JsonCheckpoints
from .interstitial import softwall_response
from .parser import EmptyPage, JobSpider, extract
from .render import OfflineRenderer
from .spec import Job, request_url


_VERSION = "0.1"


def _json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def _atomic_text(path: Path, chunks) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as stream:
        stream.writelines(chunks)
    temp.replace(path)


class Trace:
    def __init__(self, stream) -> None:
        self.stream = stream
        self.counts: Counter = Counter()
        self.empty_causes: Counter = Counter()
        self.robots_delays: dict[str, dict] = {}
        self.rendered_rows: Counter = Counter()
        self.render_blocked: Counter = Counter()
        self.render_failures: Counter = Counter()

    def emit(self, event: str, **fields) -> None:
        self.counts[event] += 1
        if event == "empty_page":
            self.empty_causes[fields["likely_cause"]] += 1
        if event == "robots_delay":
            self.robots_delays[fields["origin"]] = fields
        if event in {"rendered", "render_failed", "render_stopped"}:
            self.rendered_rows["raw"] += fields["raw_rows"] or 0
            self.rendered_rows["rendered"] += fields["rendered_rows"] or 0
            self.render_blocked.update(fields["blocked_resources"])
        if event == "render_failed":
            self.render_failures[fields["code"]] += 1
        self.stream.write(_json({"at": datetime.now(timezone.utc).isoformat(),
                                 "event": event, **fields}) + "\n")
        self.stream.flush()


class ItemStore(Pipeline):
    def __init__(self, db: sqlite3.Connection, job: Job) -> None:
        self.db = db
        self.duplicates = 0
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS concept_job (
                id INTEGER PRIMARY KEY CHECK (id = 1), digest TEXT NOT NULL, stop_json TEXT
            );
            CREATE TABLE IF NOT EXISTS concept_items (
                collection TEXT NOT NULL, item_key TEXT NOT NULL, record TEXT NOT NULL,
                PRIMARY KEY (collection, item_key)
            );
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO concept_job (id, digest) VALUES (1, ?)", (job.digest,))
            digest, self.saved_stop = db.execute(
                "SELECT digest, stop_json FROM concept_job WHERE id = 1"
            ).fetchone()
            if digest != job.digest:
                raise ValueError("任务配置已变化，请用新的输出目录")

    def cooldown(self) -> dict | None:
        if self.saved_stop is None:
            return None
        stop = json.loads(self.saved_stop)
        if stop["code"] == "softwall" and stop["resume_at"] is not None:
            stop["resume_at"] = None
            self.save_stop(stop)
        if stop["resume_at"] is None or time.time() < stop["resume_at"]:
            return stop
        with self.db:
            self.db.execute("UPDATE concept_job SET stop_json = NULL WHERE id = 1")
        return None

    def save_stop(self, stop: dict) -> None:
        with self.db:
            self.db.execute("UPDATE concept_job SET stop_json = ? WHERE id = 1", (_json(stop),))

    def process_item(self, item):
        data = item.data
        record = {key: data[key] for key in ("collection", "key", "values", "source_url")}
        result = self.db.execute("""
            INSERT INTO concept_items VALUES (?, ?, ?)
            ON CONFLICT(collection, item_key) DO NOTHING
        """, (data["collection"], data["key"], _json(record)))
        self.duplicates += int(result.rowcount == 0)
        return item

    def flush(self) -> None:
        self.db.commit()

    def export(self, path: Path) -> int:
        _atomic_text(path, (row[0] + "\n" for row in self.db.execute(
            "SELECT record FROM concept_items ORDER BY collection, item_key"
        )))
        return self.db.execute("SELECT COUNT(*) FROM concept_items").fetchone()[0]


async def _run(job: Job, out: Path, store: ItemStore, trace: Trace, log_level: str) -> dict:
    start = time.perf_counter()
    settings = Settings()
    render_requested = any(rule.render is not None for rule in job.rules)
    settings.fetch.chain = ["scoped-httpx"]
    settings.fetch.browser = "Edge (offline)" if render_requested else "off"
    settings.dedup.path = str(out / "queue.sqlite")
    settings.engine.concurrency = job.concurrency
    settings.engine.per_domain_delay = job.min_interval
    settings.engine.timeout = job.timeout_seconds
    settings.engine.retry = 0
    settings.log_level = log_level
    async with AsyncExitStack() as resources:
        client = await resources.enter_async_context(httpx.AsyncClient(
            timeout=job.timeout_seconds, trust_env=False, follow_redirects=False,
        ))
        renderer = None
        if render_requested:
            json_pages = any(rule.render and rule.render.json_pagination for rule in job.rules)
            checkpoints = JsonCheckpoints(store.db) if json_pages else None
            renderer = OfflineRenderer(job, trace.emit, checkpoints)
            resources.push_async_callback(renderer.close)
        runner = ScopedDownloader(job, client, trace.emit, store.save_stop, store.cooldown(), renderer)
        engine = Engine(JobSpider(job, trace.emit), settings, downloader=runner, pipeline=store)
        before = engine.dedup.count()
        interrupted = False
        try:
            await engine.run_async()
        except asyncio.CancelledError:
            interrupted = True

    elapsed = time.perf_counter() - start
    stats = engine.stats
    pending = stats["pending_requests"]
    gate = runner.stop
    if interrupted:
        status = "interrupted"
    elif gate:
        status = "paused" if gate["resume_at"] is not None or gate["code"] == "budget_exhausted" else "stopped"
    else:
        status = "partial" if pending or stats["errors"] else "completed"
    latencies = sorted(runner.latencies_ms)
    pages = engine.dedup.count() - before
    logical = stats["requests"]
    return {
        "version": _VERSION, "status": status, "stop": gate,
        "elapsed_s": round(elapsed, 6),
        "logical_started": logical, "pages_committed_this_run": pages, "pending_requests": pending,
        "logical_success_rate": round(pages / logical, 6) if logical else None,
        "network": {
            "attempts": runner.attempts, "statuses": runner.statuses,
            "transport_failures": runner.transport_failures,
            "attempts_per_second": round(runner.attempts / elapsed, 3),
            "p95_ms": round(latencies[math.ceil(len(latencies) * 0.95) - 1], 3) if latencies else None,
        },
        "events_by_type": dict(trace.counts), "empty_page_causes": dict(trace.empty_causes),
        "robots_delays": trace.robots_delays, "duplicate_items_skipped": store.duplicates,
        "rendering": {"pages": trace.counts["rendered"], "failed": trace.counts["render_failed"],
                      "raw_rows": trace.rendered_rows["raw"], "rendered_rows": trace.rendered_rows["rendered"],
                      "blocked_resources": dict(trace.render_blocked),
                      "failure_codes": dict(trace.render_failures),
                      "json_pages_checkpointed": trace.counts["json_page_checkpointed"],
                      "json_pages_replayed": trace.counts["json_page_replayed"]},
        "items": store.export(out / "items.jsonl"), "engine": stats,
    }


def crawl(job_file: Path, out: Path, log_level: str = "WARNING") -> dict:
    job = Job.load(job_file)
    out.mkdir(parents=True, exist_ok=True)
    run_id = uuid4().hex
    events_name = f"events-{run_id}.jsonl"
    # 独立 SQLite 写锁在进程退出时自动释放。同一队列只由一个调用者运行。
    with closing(sqlite3.connect(out / ".run-lock.sqlite", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise ValueError("此输出目录正在运行或暂时不可写") from exc
        with closing(sqlite3.connect(out / "items.sqlite")) as db:
            store = ItemStore(db, job)
            with (out / events_name).open("x", encoding="utf-8") as stream:
                trace = Trace(stream)
                trace.emit("run_start", run_id=run_id, max_requests=job.max_requests)
                report = asyncio.run(_run(job, out, store, trace, log_level))
                trace.emit("run_end", status=report["status"], pending=report["pending_requests"])
            report.update(run_id=run_id, events=events_name, records="items.jsonl")
            _atomic_text(out / "report.json", [_json(report) + "\n"])
    return report


def replay(job_file: Path, url: str, body_path: Path) -> dict:
    job = Job.load(job_file)
    if not job.permits(url):
        raise ValueError("快照 URL 超出 scope")
    url = str(request_url(url))
    with body_path.open("rb") as stream:
        body = stream.read(job.max_body_bytes + 1)
    if len(body) > job.max_body_bytes:
        raise ValueError("快照超过正文大小限制")
    if softwall_response(200, "", body):
        return {"version": _VERSION, "status": "stopped", "mode": "replay",
                "network_attempts": 0, "stop": {"code": "softwall"}}
    try:
        result = extract(job, Response(url, 200, {}, body, Request(url)))
    except EmptyPage as exc:
        return {"version": _VERSION, "status": "failed", "mode": "replay",
                "network_attempts": 0, "message": str(exc), "empty_page": exc.detail}
    report = {
        "version": _VERSION, "status": "completed", "mode": "replay", "network_attempts": 0,
        "rule": result.rule.path,
        "items": [{"key": key, "values": data} for key, data in result.records],
        "follow": [link for link in result.links if job.permits(link)],
        "scope_skips": sum(not job.permits(link) for link in result.links),
    }
    if result.empty_page is not None:
        report["empty_page"] = result.empty_page
    return report


def cli(args) -> int:
    try:
        if args.cmd == "crawl":
            result = crawl(args.job, args.out, args.log_level)
        else:
            result = replay(args.job, args.url, args.body)
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, SelectorError, FrontierError) as exc:
        print(_json({"version": _VERSION, "status": "failed", "message": str(exc)}))
        return 1
    print(_json(result))
    return {"completed": 0, "paused": 2, "stopped": 3, "interrupted": 130}.get(result["status"], 1)

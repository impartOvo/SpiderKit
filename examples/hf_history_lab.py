"""Cold-restart test for an expiring adapter cursor over a historical Hub commit."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Lock
import time
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import httpx

from examples.concept_lab import Reply, fixture_server
from examples.cursor_catalog_lab import API_PATH, CATALOG_PATH, SCRIPT_PATH, _ROBOTS, _SCRIPT, catalog_job
from examples.hf_archive_source import HubSource, MIN_INTERVAL, PAGE_SIZE, REVISION, TREE_PATH
from spiderkit.concept.spec import Job
from spiderkit.core.models import Request


_LEASE_SECONDS = 18.0
_DOCUMENT = Reply(body=(
    f'<!doctype html><meta charset="utf-8"><main></main><script src="{SCRIPT_PATH}"></script>'
).encode())
_RUN = Path(__file__).resolve().parents[1] / "run.py"
_MODULE = "examples.hf_history_lab"
_CHILD_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: dict) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(path)


def _reply(status: int, payload: dict) -> Reply:
    return Reply(status, json.dumps(payload).encode(), "application/json; charset=utf-8")


def _project(files: dict[str, dict]) -> dict[str, str]:
    return {path: f"{file['oid']}:{file['size']}" for path, file in files.items()}


class Leases:
    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS cursor_lease (
                alias TEXT PRIMARY KEY, revision TEXT NOT NULL, native_cursor TEXT NOT NULL,
                anchor TEXT NOT NULL, issued REAL NOT NULL, deadline REAL NOT NULL, expired_at REAL
            )""")

    def issue(self, native_cursor: str, anchor: str) -> tuple[str, float]:
        alias, now = uuid4().hex, time.time()
        deadline = now + _LEASE_SECONDS
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO cursor_lease VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (alias, REVISION, native_cursor, anchor, now, deadline))
        return alias, deadline

    def read(self, alias: str):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM cursor_lease WHERE alias=? AND revision=?",
                              (alias, REVISION)).fetchone()

    def mark_expired(self, alias: str, now: float) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""UPDATE cursor_lease SET expired_at=COALESCE(expired_at, ?)
                          WHERE alias=? AND revision=? AND deadline<=?""", (now, alias, REVISION, now))

    def renew(self, alias: str, anchor: str) -> float:
        deadline = time.time() + _LEASE_SECONDS
        with closing(sqlite3.connect(self.path)) as db, db:
            updated = db.execute("""UPDATE cursor_lease SET deadline=?
                WHERE alias=? AND revision=? AND anchor=? AND expired_at IS NOT NULL""",
                                 (deadline, alias, REVISION, anchor))
            if updated.rowcount != 1:
                raise ValueError("There is no observed expiration for this commit and checkpoint.")
        return deadline


class CatalogAdapter:
    def __init__(self, working: Path, phase: str) -> None:
        self.working = working
        self.phase = phase
        self.files = _read(working / "baseline.json")["files"]
        self.lock = Lock()

    def log(self, event: str, **fields) -> None:
        with (self.working / "adapter-events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "phase": self.phase, "pid": os.getpid(),
                                     "revision": REVISION, "at": time.time(), **fields}) + "\n")

    def reply(self, target: str) -> Reply:
        if target == "/robots.txt":
            return _ROBOTS
        if target == CATALOG_PATH:
            return _DOCUMENT
        if target == SCRIPT_PATH:
            return _SCRIPT
        url = urlsplit(target)
        if url.path != API_PATH:
            return Reply(404)
        try:
            options = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return Reply(400)
        with self.lock:
            if not options and self.phase == "initial":
                return self._page()
            if len(options) == 1 and options[0][0] == "cursor":
                return self._continue(options[0][1])
            return Reply(400)


class Adapter(CatalogAdapter):
    def __init__(self, working: Path, phase: str, source: HubSource) -> None:
        super().__init__(working, phase)
        self.source = source
        self.ledger = Leases(working / "adapter.sqlite")

    def _continue(self, alias: str) -> Reply:
        ticket = self.ledger.read(alias)
        if ticket is None:
            return Reply(400)
        now = time.time()
        if now >= ticket["deadline"]:
            self.ledger.mark_expired(alias, now)
            self.log("adapter_cursor_expired", status=410, issued=ticket["issued"],
                     deadline=ticket["deadline"], observed=now)
            return _reply(410, {"error": "cursor_expired", "issuer": "local_adapter"})

        return self._page(ticket["native_cursor"], anchor=ticket["anchor"])

    def _page(self, native: str | None = None, *, anchor: str | None = None) -> Reply:
        try:
            files, following = self.source.page(native)
            expected = list(sorted(self.files))
            selected = expected[:PAGE_SIZE] if anchor is None else expected[expected.index(anchor) + 1:]
            if list(files) != selected or any(files[key] != self.files[key] for key in files):
                raise ValueError("The upstream page differs from the independent commit manifest.")
            if bool(following) != (anchor is None):
                raise ValueError("The native cursor did not match the two-page manifest.")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            self.log("upstream_page_rejected", error=type(exc).__name__)
            return _reply(502, {"error": "upstream_page_rejected"})

        alias, expires = self.ledger.issue(following, selected[-1]) if following else (None, None)
        self.log("tree_page", page=1 if anchor is None else 2, continuation=native is not None,
                 keys=selected, expires=expires)
        entries = [{"id": key, "title": value} for key, value in _project(files).items()]
        return _reply(200, {"snapshot": REVISION, "next_cursor": alias, "items": entries})

    def restore(self, origin: str) -> None:
        """Reopen the commit, renew only the acknowledged next cursor and clear its specific gate."""
        with _cursor_expiry_recovery(self.working, origin) as db:
            page = _confirmed_page(db, origin, self.files)
            alias, anchor = page["next_cursor"], page["items"][-1]["id"]
            ticket = self.ledger.read(alias)
            if ticket is None or ticket["expired_at"] is None or ticket["anchor"] != anchor:
                raise ValueError("There is no observed expiration matching the committed checkpoint.")
            if self.source.reopen() != self.files:
                raise ValueError("The reopened Hub revision does not match the independent manifest.")
            deadline = self.ledger.renew(alias, anchor)
        self.log("revision_reopened", anchor=anchor, deadline=deadline, files=len(self.files))


@contextmanager
def _cursor_expiry_recovery(working: Path, origin: str):
    """Hold the task lock and release only a validated cursor-expiry stop on success."""
    original = working / "original"
    config = Job.load(working / "job.json")
    gate = {"code": "cursor_expired", "url": origin + API_PATH, "http_status": 410, "resume_at": None}
    with closing(sqlite3.connect(original / ".run-lock.sqlite", timeout=0)) as run_lock:
        run_lock.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(original / "items.sqlite")) as db:
            result = db.execute("SELECT digest, stop_json FROM concept_job WHERE id=1").fetchone()
            if result is None or result[0] != config.digest or not result[1] or json.loads(result[1]) != gate:
                raise ValueError("The existing task does not have the expected cursor-expiry gate.")
            yield db
            with db:
                changed = db.execute("UPDATE concept_job SET stop_json=NULL WHERE id=1 AND stop_json=?",
                                     (result[1],))
                if changed.rowcount != 1:
                    raise ValueError("The crawler gate changed while renewing the exact checkpoint.")


def _confirmed_page(db: sqlite3.Connection, origin: str, expected: dict[str, dict]) -> dict:
    document = Request(origin + CATALOG_PATH).fingerprint()
    rows = db.execute("SELECT url, body FROM concept_render_json WHERE document=?", (document,)).fetchall()
    if len(rows) != 1 or rows[0][0] != origin + API_PATH:
        raise ValueError("The task does not have the expected one-page checkpoint.")
    payload = json.loads(rows[0][1])
    expected_first = sorted(expected)[:PAGE_SIZE]
    actual = [(row["id"], row["title"]) for row in payload["items"]]
    projected = _project(expected)
    if (payload.get("snapshot") != REVISION or not isinstance(payload.get("next_cursor"), str)
            or not payload["next_cursor"] or actual != [(key, projected[key]) for key in expected_first]):
        raise ValueError("The stored page drifted from its pinned commit.")
    return payload


def _serve(directory: Path, phase: str, port: int) -> None:
    with HubSource(directory / "upstream.jsonl", phase) as source:
        adapter = Adapter(directory, phase, source)
        with fixture_server(adapter.reply, port=port) as (origin, _):
            if phase == "restore":
                adapter.restore(origin)
            _write(directory / f"ready-{phase}.json",
                   {"pid": os.getpid(), "parent_pid": os.getppid(), "origin": origin})
            sys.stdin.read()


@contextmanager
def _adapter(directory: Path, phase: str, port: int = 0, *, module: str = _MODULE):
    log_path = directory / f"adapter-{phase}.log"
    ready = directory / f"ready-{phase}.json"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", module, "--out", str(directory), "--serve", phase, "--port", str(port)],
            stdin=subprocess.PIPE, stdout=log, stderr=log, env=_CHILD_ENV, creationflags=_WINDOW,
        )
        try:
            deadline = time.monotonic() + 30
            while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if not ready.is_file():
                raise RuntimeError(f"Adapter did not become ready; see {log_path}.")
            state = _read(ready)
            if process.pid not in {state["pid"], state["parent_pid"]}:
                raise RuntimeError("Unexpected adapter process.")
            yield state
        finally:
            process.stdin.close()
            try:
                code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise RuntimeError(f"Adapter did not exit; see {log_path}.")
            if code:
                raise RuntimeError(f"Adapter exited with {code}; see {log_path}.")


def _collector(directory: Path) -> dict:
    entry = (
        "import os, runpy, sys\n"
        "print(os.getpid(), os.getppid(), file=sys.stderr, flush=True)\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    args = [sys.executable, "-B", "-c", entry, str(_RUN), "crawl", "--job",
            str(directory / "job.json"), "--out", str(directory / "original")]
    with subprocess.Popen(args, text=True, encoding="utf-8", stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=_CHILD_ENV, creationflags=_WINDOW) as process:
        try:
            stdout, stderr = process.communicate(timeout=75)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        report = json.loads(stdout)
        exit_codes = {"completed": 0, "paused": 2, "stopped": 3}
        if process.returncode != exit_codes.get(report.get("status")):
            raise RuntimeError(f"Unexpected collector result: {report.get('status')}: {stderr[-600:]}")
        pid, parent_pid = map(int, stderr.splitlines()[0].split())
        if process.pid not in {pid, parent_pid}:
            raise RuntimeError("Unexpected collector process.")
        return {"pid": pid, "parent_pid": parent_pid, **report}


def _make_job(directory: Path, origin: str, *, budget: int = 4, max_pages: int = 2) -> None:
    config = catalog_job(origin, budget=budget)
    config["timeout_seconds"] = 20
    rule = config["rules"][0]
    rule["render"]["timeout_seconds"] = 20
    rule["render"]["json_pagination"]["max_pages"] = max_pages
    rule["fields"] = {"id": {"attr": "data-id"}, "blob_and_size": {"css": ".title"}}
    rule["required"] = ["blob_and_size"]
    _write(directory / "job.json", config)


def _start(directory: Path, baseline: dict) -> tuple[dict, dict, float]:
    with _adapter(directory, "initial") as process:
        origin = process["origin"]
        _make_job(directory, origin)
        first = _collector(directory)
        if first["status"] != "paused" or first["rendering"]["json_pages_checkpointed"] != 1:
            raise RuntimeError("The first page was not durably acknowledged.")
    with closing(sqlite3.connect(directory / "original" / "items.sqlite")) as db:
        page = _confirmed_page(db, origin, baseline["files"])
    ticket = Leases(directory / "adapter.sqlite").read(page["next_cursor"])
    if ticket is None:
        raise RuntimeError("The adapter did not persist the continuation.")
    return process, first, ticket["deadline"]


def _finish(directory: Path, processes: dict, reports: dict, baseline: dict) -> dict:
    lines = (directory / "original" / "items.jsonl").read_text(encoding="utf-8").splitlines()
    items = [json.loads(line)["values"] for line in lines]
    records = {item["id"]: item["blob_and_size"] for item in items}
    duplicates = len(items) - len(records)
    expected = _project(baseline["files"])
    if reports["restored"]["status"] != "completed" or records != expected or duplicates:
        raise RuntimeError("The recovered output differs from the published commit manifest.")
    wire = [json.loads(row) for row in (directory / "upstream.jsonl").read_text("utf-8").splitlines()]
    tree = [item for item in wire if item["path"] == TREE_PATH]
    if [(row["phase"], row["continuation"], row["status"]) for row in tree] != [
        ("initial", False, 200), ("restore", True, 200),
    ]:
        raise RuntimeError("An already confirmed tree page was downloaded again.")
    completed = reports["restored"]["rendering"]
    if completed["json_pages_replayed"] != 1 or completed["json_pages_checkpointed"] != 1:
        raise RuntimeError("The confirmed page did not replay before the continuation.")
    pids = [entry["pid"] for entry in processes.values()] + [entry["pid"] for entry in reports.values()]
    if len(pids) != len(set(pids)):
        raise RuntimeError("The test requires distinct child process identities.")
    elapsed = [b["sent_monotonic"] - a["sent_monotonic"] for a, b in zip(wire, wire[1:])]
    return {
        "revision": REVISION, "current_commit": baseline["current_commit"],
        "adapters": processes, "results": reports, "source_requests": len(wire),
        "min_source_interval_seconds": min(elapsed), "tree_pages": tree,
        "expiry_issuer": "local_adapter", "provider_native_expiry_observed": False,
        "items": len(records), "missing": 0, "duplicates": duplicates, "confirmed_page_refetches": 0,
    }


def demo(directory: Path) -> dict:
    directory.mkdir(parents=True)
    with HubSource(directory / "upstream.jsonl", "independent") as source:
        baseline = source.baseline()
    _write(directory / "baseline.json", baseline)
    time.sleep(MIN_INTERVAL)

    initial, first, deadline = _start(directory, baseline)
    port = urlsplit(initial["origin"]).port
    time.sleep(max(0, deadline + 1 - time.time()))
    with _adapter(directory, "expired", port) as cold:
        stopped = _collector(directory)
        if stopped["status"] != "stopped" or stopped["stop"]["code"] != "cursor_expired":
            raise RuntimeError("Expired local lease did not stop the restarted collector.")
        held = _collector(directory)
        if held["status"] != "stopped" or held["network"]["attempts"] != 0:
            raise RuntimeError("The saved stop did not hold the closed task.")
    with _adapter(directory, "restore", port) as restored:
        result = _collector(directory)
    return _finish(directory, {"initial": initial, "expired": cold, "restored": restored},
                   {"initial": first, "expired": stopped, "held": held, "restored": result}, baseline)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--serve", choices=("initial", "expired", "restore"), help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = args.out.resolve()
    if args.serve:
        _serve(directory, args.serve, args.port)
        return
    result = demo(directory)
    _write(directory / "对账.json", result)
    print(json.dumps({key: result[key] for key in (
        "revision", "items", "missing", "duplicates", "confirmed_page_refetches", "source_requests",
    )}))


if __name__ == "__main__":
    main()

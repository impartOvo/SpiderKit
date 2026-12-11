"""Exercise native search expiry and a cold, same-revision browser resume."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from examples.concept_lab import Reply, fixture_server
from examples.hf_history_lab import (
    API_PATH, CATALOG_PATH, CatalogAdapter, _adapter, _collector, _cursor_expiry_recovery,
    _make_job, _project, _read, _reply, _write,
)
from examples.opensearch_runtime import engine_identity, run_engine
from examples.pit_archive_source import (
    INDEX, KEEP_ALIVE, KEEP_ALIVE_SECONDS, REVISION, NativePitExpired, SearchArchive,
    fingerprint, read_public_archive,
)
from spiderkit.core.models import Request


_MODULE = "examples.pit_history_lab"
_ALIAS = re.compile(r"[0-9a-f]{32}")
_INITIAL_PAGES = 2


class CursorLedger:
    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS native_cursor (
                alias TEXT PRIMARY KEY, revision TEXT NOT NULL, index_uuid TEXT NOT NULL,
                anchor TEXT NOT NULL, position INTEGER NOT NULL, pit TEXT NOT NULL,
                sort_values TEXT NOT NULL, floor INTEGER NOT NULL,
                expired_http INTEGER, expired_type TEXT, expired_pit_hash TEXT, replacement_pit TEXT
            )""")

    def issue(self, index_uuid: str, hit, floor: int) -> str:
        alias = uuid4().hex
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO native_cursor
                (alias, revision, index_uuid, anchor, position, pit, sort_values, floor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (
                alias, REVISION, index_uuid, hit.path, hit.ordinal, hit.pit,
                json.dumps(hit.sort_values), floor,
            ))
        return alias

    def read(self, alias: str):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM native_cursor WHERE alias=? AND revision=?",
                              (alias, REVISION)).fetchone()

    def mark_native_expiry(self, alias: str, pit: str, error: NativePitExpired) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            recorded = db.execute("""UPDATE native_cursor SET expired_http=?, expired_type=?, expired_pit_hash=?
                 WHERE alias=? AND revision=? AND COALESCE(replacement_pit,pit)=?""",
                                  (error.status, error.error_type, fingerprint(pit), alias, REVISION, pit))
            if recorded.rowcount != 1:
                raise ValueError("An expired native PIT does not belong to this checkpoint.")

    def replace_expired_pit(self, alias: str, index_uuid: str, pit: str) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("""UPDATE native_cursor SET replacement_pit=?
                WHERE alias=? AND revision=? AND index_uuid=? AND expired_http=404
                  AND expired_type='search_context_missing_exception' AND expired_pit_hash IS NOT NULL""",
                                 (pit, alias, REVISION, index_uuid))
            if changed.rowcount != 1:
                raise ValueError("The matching native expiration must be observed before reopening.")


def confirmed_position(db: sqlite3.Connection, origin: str, files: dict[str, dict]) -> tuple[str, int, str]:
    key = Request(origin + CATALOG_PATH).fingerprint()
    rows = db.execute("SELECT url, body FROM concept_render_json WHERE document=?", (key,)).fetchall()
    pages = dict(rows)
    first = origin + API_PATH
    current = first
    order = sorted(files)
    expected = _project(files)
    if not 0 < len(pages) < len(order) or len(rows) != len(pages):
        raise ValueError("Expected a nonempty partial checkpoint from this document.")
    for position in range(1, len(pages) + 1):
        try:
            page = json.loads(pages.pop(current))
        except KeyError as exc:
            raise ValueError("The stored cursor chain is discontinuous.") from exc
        anchor = order[position - 1]
        alias = page.get("next_cursor")
        if (page.get("snapshot") != REVISION or page.get("items") != [{"id": anchor, "title": expected[anchor]}]
                or not isinstance(alias, str) or not _ALIAS.fullmatch(alias)):
            raise ValueError("The confirmed positions do not match the immutable archive prefix.")
        current = f"{first}?cursor={alias}"
    if pages:
        raise ValueError("The checkpoint contains a disconnected page.")
    return alias, position, anchor


class NativeAdapter(CatalogAdapter):
    def __init__(self, working: Path, phase: str, source: SearchArchive) -> None:
        super().__init__(working, phase)
        self.source = source
        self.identity = _read(working / "engine.json")["archive"]
        self.ledger = CursorLedger(working / "adapter.sqlite")

    def _page(self) -> Reply:
        try:
            self._verify_revision()
            pit = self.source.open_pit()
            return self._deliver(pit, prior_position=0)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return self._failure(exc)

    def _continue(self, alias: str) -> Reply:
        ticket = self.ledger.read(alias)
        if ticket is None or ticket["index_uuid"] != self.identity["uuid"]:
            return Reply(400)
        replacement = ticket["replacement_pit"]
        pit = replacement or ticket["pit"]
        floor = ticket["position"] if replacement else ticket["floor"]
        after = None if replacement else json.loads(ticket["sort_values"])
        try:
            return self._deliver(pit, prior_position=ticket["position"], floor=floor, after=after)
        except NativePitExpired as exc:
            self.ledger.mark_native_expiry(alias, pit, exc)
            self.log("native_cursor_expired", upstream_status=exc.status, error_type=exc.error_type,
                     mapped_status=410, confirmed_position=ticket["position"])
            return _reply(410, {"error": "cursor_expired", "issuer": "opensearch",
                                "upstream_status": exc.status, "upstream_error_type": exc.error_type})
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return self._failure(exc)

    def _failure(self, exc: Exception) -> Reply:
        self.log("upstream_error", error=type(exc).__name__)
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403, 429, 503}:
            headers = {}
            retry = exc.response.headers.get("retry-after")
            if retry:
                headers["Retry-After"] = retry
            return Reply(status=exc.response.status_code, headers=headers)
        return _reply(502, {"error": "upstream_page_rejected"})

    def _deliver(self, pit: str, *, prior_position: int, floor: int = 0, after: list | None = None) -> Reply:
        hit = self.source.search(pit, floor=floor, after=after)
        keys = sorted(self.files)
        if (hit.ordinal != prior_position + 1 or not 1 <= hit.ordinal <= len(keys)
                or hit.path != keys[hit.ordinal - 1] or hit.file != self.files[hit.path]):
            raise ValueError("The native page does not follow the confirmed archive position.")
        alias = self.ledger.issue(self.identity["uuid"], hit, floor) if hit.ordinal < len(keys) else None
        self.log("native_page", position=hit.ordinal, query_floor=floor)
        title = f"{hit.file['oid']}:{hit.file['size']}"
        return _reply(200, {"snapshot": REVISION, "next_cursor": alias,
                            "items": [{"id": hit.path, "title": title}]})

    def _verify_revision(self) -> None:
        if self.source.verify(self.files) != self.identity:
            raise ValueError("The archive index or immutable revision has changed.")

    def restore(self, origin: str) -> None:
        with _cursor_expiry_recovery(self.working, origin) as db:
            alias, position, anchor = confirmed_position(db, origin, self.files)
            ticket = self.ledger.read(alias)
            if (ticket is None or ticket["position"] != position or ticket["anchor"] != anchor
                    or ticket["index_uuid"] != self.identity["uuid"] or ticket["expired_http"] != 404
                    or ticket["expired_type"] != "search_context_missing_exception"
                    or not ticket["expired_pit_hash"]):
                raise ValueError("The pending checkpoint has no corresponding native OpenSearch expiration.")
            self._verify_revision()
            replacement = self.source.open_pit()
            if fingerprint(replacement) == ticket["expired_pit_hash"]:
                raise ValueError("The engine reused the expired native context.")
            self.ledger.replace_expired_pit(alias, self.identity["uuid"], replacement)
        self.log("same_revision_reopened", position=position, anchor=anchor, index_uuid=self.identity["uuid"])


def _serve(directory: Path, phase: str, port: int) -> None:
    engine = _read(directory / "engine.json")
    with SearchArchive(engine["origin"], directory / "native-requests.jsonl", phase) as source:
        adapter = NativeAdapter(directory, phase, source)
        with fixture_server(adapter.reply, port=port) as (origin, _):
            if phase == "restore":
                adapter.restore(origin)
            _write(directory / f"ready-{phase}.json",
                   {"pid": os.getpid(), "parent_pid": os.getppid(), "origin": origin})
            sys.stdin.read()


def _events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _wait_for_native_timeout(directory: Path) -> None:
    searches = [event for event in _events(directory / "native-requests.jsonl")
                if event["action"] == "native_search" and event["status"] == 200]
    if [event["positions"] for event in searches] != [[1], [2]]:
        raise RuntimeError("The first two upstream pages were not both acknowledged.")
    last = searches[-1]
    after = last["received_monotonic"]
    time.sleep(max(0, after + KEEP_ALIVE_SECONDS + 3 - time.monotonic()))
    engine = _read(directory / "engine.json")
    stop_at = time.monotonic() + 140
    with SearchArchive(engine["origin"], directory / "native-requests.jsonl", "expiry_observation") as source:
        while source.pit_present(last["returned_pit_sha256"]):
            if time.monotonic() >= stop_at:
                raise RuntimeError("The engine still lists the issued PIT after the observed window.")
            time.sleep(8)


def _crawl_archive(directory: Path) -> tuple[dict, dict]:
    with _adapter(directory, "initial", module=_MODULE) as initial:
        origin = initial["origin"]
        _make_job(directory, origin, budget=5, max_pages=4)
        first = _collector(directory)
        if (first["status"] != "paused" or first["stop"]["code"] != "budget_exhausted"
                or first["rendering"]["json_pages_checkpointed"] != _INITIAL_PAGES):
            raise RuntimeError("The collector did not commit the expected two pages before pausing.")
        _wait_for_native_timeout(directory)
        expired = _collector(directory)
        if (expired["status"] != "stopped" or expired["stop"]["code"] != "cursor_expired"
                or expired["rendering"]["json_pages_replayed"] != _INITIAL_PAGES):
            raise RuntimeError("The old native cursor did not trigger a persistent stop.")
        held = _collector(directory)
        if held["status"] != "stopped" or held["network"]["attempts"] != 0:
            raise RuntimeError("The stopped task issued more requests without a checked restart.")

    with _adapter(directory, "restore", urlsplit(origin).port, module=_MODULE) as restarted:
        recovered = _collector(directory)
    return {"initial": initial, "restored": restarted}, {
        "initial": first, "expired": expired, "held": held, "restored": recovered,
    }


def _verify_run(directory: Path, baseline: dict, adapters: dict, reports: dict) -> dict:
    expected = _project(baseline["files"])
    lines = _events(directory / "original" / "items.jsonl")
    records = {row["values"]["id"]: row["values"]["blob_and_size"] for row in lines}
    duplicates = len(lines) - len(records)
    if records != expected or duplicates or reports["restored"]["status"] != "completed":
        raise RuntimeError("Output differs from the independently fetched historical manifest.")
    rendering = reports["restored"]["rendering"]
    if rendering["json_pages_replayed"] != _INITIAL_PAGES or rendering["json_pages_checkpointed"] != 2:
        raise RuntimeError("Expected the two confirmed local pages and only two new pages.")

    events = _events(directory / "native-requests.jsonl")
    attempts = [row for row in events if row["action"] == "native_search"]
    if [(event["status"], event.get("positions"), event["position_gt"]) for event in attempts] != [
        (200, [1], 0), (200, [2], 0), (404, None, 0), (200, [3], 2), (200, [4], 2),
    ]:
        raise RuntimeError("Native pagination did not resume at the verified position.")
    lost = attempts[2]
    if (lost["error_type"] != "search_context_missing_exception" or not lost["search_after"]
            or lost["pit_sha256"] == attempts[3]["pit_sha256"] or attempts[3]["search_after"] is not None):
        raise RuntimeError("The old PIT was not rejected before resuming via the stable position.")

    pids = [value["pid"] for value in adapters.values()] + [value["pid"] for value in reports.values()]
    if len(set(pids)) != len(pids):
        raise RuntimeError("The double restart did not use fresh process identities.")
    return {
        "revision": REVISION, "latest": baseline["current_commit"], "keep_alive": KEEP_ALIVE,
        "waited_seconds": lost["sent_monotonic"] - attempts[1]["received_monotonic"],
        "native_expiry": {"http": lost["status"], "type": lost["error_type"], "phase": lost["phase"]},
        "adapters": adapters, "collectors": reports, "native_searches": attempts,
        "hub_requests": len(_events(directory / "hub-requests.jsonl")),
        "records": len(records), "missing": 0, "duplicates": 0, "confirmed_page_refetches": 0,
    }


def run(directory: Path, home: Path) -> dict:
    directory.mkdir(parents=True)
    baseline, files = read_public_archive(directory)
    _write(directory / "baseline.json", baseline)
    with run_engine(home, directory / "opensearch-console.log") as (origin, identity):
        journal = directory / "native-requests.jsonl"
        with SearchArchive(origin, journal, "ingest") as archive:
            index = archive.load(files)
        proof = {"origin": origin, "engine": identity, "archive": index}
        _write(directory / "engine.json", proof)
        adapters, reports = _crawl_archive(directory)
        with httpx.Client(base_url=origin, timeout=15, trust_env=False, follow_redirects=False) as client:
            if engine_identity(client) != identity:
                raise RuntimeError("The upstream engine changed during the collector/adapter restart.")
        result = _verify_run(directory, baseline, adapters, reports)
        result["upstream_engine"] = identity
        result["archive_index"] = index
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--opensearch-home", type=Path)
    parser.add_argument("--serve", choices=("initial", "restore"), help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = args.out.resolve()
    if args.serve:
        _serve(directory, args.serve, args.port)
        return
    if args.opensearch_home is None:
        parser.error("--opensearch-home is required for a live test")
    result = run(directory, args.opensearch_home)
    _write(directory / "对账.json", result)
    print(json.dumps({key: result[key] for key in (
        "revision", "keep_alive", "waited_seconds", "native_expiry",
        "records", "missing", "duplicates", "confirmed_page_refetches",
    )}))


if __name__ == "__main__":
    main()

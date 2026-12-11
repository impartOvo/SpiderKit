"""Exercise a naturally expired Alchemy page key on a finalized block range."""
from argparse import ArgumentParser, SUPPRESS
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4
import json
import os
import sqlite3
import sys
import time

from examples.alchemy_browser_relay import BrowserRelay, browser_console
from examples.concept_lab import Reply, fixture_server
from examples.hf_history_lab import (
    API_PATH, CATALOG_PATH, CatalogAdapter, _adapter, _collector, _cursor_expiry_recovery,
    _make_job, _read, _reply, _write,
)
from spiderkit.core.models import Request


_MODULE = "examples.alchemy_history_lab"
_TTL = 600
_PAGE = 5


def _digest(token):
    return sha256(token.encode()).hexdigest()


def _projection(row):
    identifier = f"{row['block']}:{row['tx']}:{row['log_index']}"
    detail = f"{row['from']} {row['to']} {row['raw_value']}"
    return {"id": identifier, "title": detail}


def _normalize(event, contract):
    tx, tag, index = event["uniqueId"].split(":")
    raw = event["rawContract"]
    if tx != event["hash"] or tag != "log" or event["category"] != "erc20" or raw["address"] != contract:
        raise ValueError("Unexpected transfer identity.")
    return {"block": int(event["blockNum"], 16), "tx": tx, "log_index": int(index),
            "from": event["from"], "to": event["to"], "raw_value": str(int(raw["value"], 16))}


def _is_expired(body, seconds):
    error = body.get("error")
    if seconds < _TTL or "result" in body or not isinstance(error, dict) or not isinstance(error.get("code"), int):
        return False
    message = error.get("message")
    if not isinstance(message, str):
        return False
    message = message.lower().replace("pagekey", "page key")
    return "page key" in message and any(term in message for term in ("expired", "invalid", "not found", "does not exist"))


def _parameters(baseline, start, token):
    params = {"fromBlock": hex(start), "toBlock": hex(baseline["end"]), "category": ["erc20"],
              "contractAddresses": [baseline["contract"]], "excludeZeroValue": False, "withMetadata": False,
              "maxCount": hex(_PAGE), "order": "asc"}
    if token is not None:
        params["pageKey"] = token
    return params


def _check_baseline(data):
    blocks = data["blocks"]
    start, end = data["begin"], data["end"]
    if (data["chain"] != "ETH_MAINNET" or end != start + 2
            or [int(block["number"], 16) for block in blocks] != list(range(start, end + 1))
            or data["version"] != "ETH_MAINNET:" + blocks[-1]["hash"]
            or int(data["finalized_observed"]["number"], 16) <= end
            or any(child["parentHash"] != parent["hash"] for parent, child in zip(blocks, blocks[1:]))
            or [r["block"] for r in data["rows"]] != [start] * _PAGE + [end] * 2
            or any(r["block_hash"] != blocks[r["block"]-start]["hash"] for r in data["rows"])
            or len({_projection(r)["id"] for r in data["rows"]}) != 7):
        raise ValueError("Expected the independent finalized three-block manifest and its seven transfers.")


class AlchemyAdapter(CatalogAdapter):
    def __init__(self, directory, phase):
        self.working = directory
        self.phase = phase
        self.lock = Lock()
        self.baseline = _read(directory / "baseline.json")
        _check_baseline(self.baseline)
        self.version = self.baseline["version"]
        self.checkpoint = directory / "provider-checkpoint.json"
        self.relay = BrowserRelay(directory)

    def _query(self, start, token=None):
        at = datetime.now(timezone.utc).isoformat()
        body, sent = self.relay.query(self.phase, _parameters(self.baseline, start, token))
        if body.get("jsonrpc") != "2.0":
            raise ValueError("Missing JSON-RPC envelope.")
        result = body.get("result")
        rows = [] if result is None else [_normalize(item, self.baseline["contract"]) for item in result["transfers"]]
        next_key = result.get("pageKey") if result else None
        proof = {"at": at, "sent": sent, "received": time.monotonic(), "phase": self.phase,
                 "version": self.version, "adapter_pid": os.getpid(), "from_block": start,
                 "to_block": self.baseline["end"], "page_size": _PAGE,
                 "request_key_sha256": _digest(token) if token else None,
                 "response_key_sha256": _digest(next_key) if next_key else None,
                 "rows": rows, "error_response": body if result is None else None}
        with (self.working / "provider-requests.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(proof) + "\n")
        return rows, next_key, proof

    def _page(self):
        start = self.baseline["begin"]
        rows, token, proof = self._query(start)
        if not token or len(rows) != _PAGE or any(row["block"] != start for row in rows):
            return _reply(502, {"error": "upstream_first_page_rejected"})
        cursor = uuid4().hex
        items = [_projection(row) for row in rows]
        _write(self.checkpoint, {"version": self.version, "cursor": cursor, "token": token,
                                 "anchor": start, "committed_items": items, "observed_at": proof["received"]})
        return _reply(200, {"snapshot": self.version, "items": items, "next_cursor": cursor})

    def _continue(self, cursor):
        current = _read(self.checkpoint)
        if cursor != current["cursor"] or current["version"] != self.version:
            return Reply(400)
        if self.phase in {"restore", "seek"}:
            floor = current["anchor"] + 1
            rows, next_key, proof = self._query(floor)
            if proof["error_response"] or next_key or not rows or any(row["block"] < floor for row in rows):
                return _reply(502, {"error": "restored_page_rejected"})
            return _reply(200, {"snapshot": self.version, "items": [_projection(r) for r in rows], "next_cursor": None})
        rows, next_key, proof = self._query(self.baseline["begin"], current["token"])
        confirmed = current["committed_items"]
        if (next_key and next_key != current["token"] and len(rows) == len(confirmed)
                and {_projection(row)["id"] for row in rows} == {item["id"] for item in confirmed}):
            return _reply(502, {"error": "native_cursor_rewound"})
        error = proof["error_response"] or {}
        age = proof["sent"] - current["observed_at"]
        if not _is_expired(error, age):
            return _reply(502, {"error": "native_expiry_unconfirmed"})
        current["expiry"] = {"age": age, "body": error, "key_sha256": _digest(current["token"])}
        _write(self.checkpoint, current)
        return _reply(410, {"error": "cursor_expired", "issuer": "Alchemy"})

    def _check_page(self, db, origin):
        current = _read(self.checkpoint)
        expected = [_projection(row) for row in self.baseline["rows"][:_PAGE]]
        if (current["version"] != self.version or current["anchor"] != self.baseline["begin"]
                or current["committed_items"] != expected):
            raise ValueError("The checkpoint does not match the fixed release.")
        document = Request(origin + CATALOG_PATH).fingerprint()
        pages = db.execute("SELECT url, body FROM concept_render_json WHERE document=?", (document,)).fetchall()
        body = {"snapshot": self.version, "items": expected, "next_cursor": current["cursor"]}
        if len(pages) != 1 or pages[0][0] != origin + API_PATH or json.loads(pages[0][1]) != body:
            raise ValueError("The confirmed page does not match the independent first block.")
        return current

    def restore(self, origin):
        with _cursor_expiry_recovery(self.working, origin) as db:
            current = self._check_page(db, origin)
            expiry = current["expiry"]
            if not _is_expired(expiry["body"], expiry["age"]) or expiry["key_sha256"] != _digest(current["token"]):
                raise ValueError("Missing expiry evidence for this provider key.")

    def seek(self, origin):
        original = self.working / "original"
        with closing(sqlite3.connect(original / "items.sqlite")) as db:
            state = db.execute("SELECT stop_json FROM concept_job WHERE id=1").fetchone()
            if state != (None,):
                raise ValueError("A stop cannot be cleared by the independent position check.")
            self._check_page(db, origin)


def _serve(directory, phase, port):
    adapter = AlchemyAdapter(directory, phase)
    with fixture_server(adapter.reply, port=port) as (origin, _):
        if phase == "restore":
            adapter.restore(origin)
        elif phase == "seek":
            adapter.seek(origin)
        _write(directory / f"ready-{phase}.json", {"pid": os.getpid(), "parent_pid": os.getppid(), "origin": origin})
        sys.stdin.read()


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _verify(directory, baseline, adapters, collectors):
    queries = _events(directory / "provider-requests.jsonl")
    if len(queries) != 3:
        raise RuntimeError("Expected exactly three public sandbox requests.")
    before, expired, after = queries
    delay = expired["sent"] - before["received"]
    keys = {row["id"] for row in map(_projection, before["rows"])}
    expected = {row["id"]: row["title"] for row in map(_projection, baseline["rows"])}
    lines = _events(directory / "original" / "items.jsonl")
    actual = {line["values"]["id"]: line["values"]["blob_and_size"] for line in lines}
    pids = [record["pid"] for record in [*adapters.values(), *collectors.values()]]
    if (not before["response_key_sha256"] or expired["request_key_sha256"] != before["response_key_sha256"]
            or not _is_expired(expired["error_response"] or {}, delay)
            or after["request_key_sha256"] or after["from_block"] != baseline["begin"] + 1
            or any(q["version"] != baseline["version"] or q["to_block"] != baseline["end"] for q in queries)
            or keys & {row["id"] for row in map(_projection, after["rows"])}
            or actual != expected or len(lines) != len(actual) or len(set(pids)) != len(pids)):
        raise RuntimeError("Native expiry, version, cursor boundary, output, or process identities did not verify.")
    return {"version": baseline["version"], "adapters": adapters, "collectors": collectors, "upstream": queries,
            "waited_seconds": delay, "records": len(actual), "missing": 0, "duplicates": 0,
            "confirmed_page_refetches": 0}


def _observe_expiry(directory):
    expired = _collector(directory)
    if (expired["status"] != "stopped" or expired["stop"]["code"] != "cursor_expired"
            or expired["rendering"]["json_pages_replayed"] != 1):
        raise RuntimeError("Expected a persistent stop based on genuine provider expiry.")
    held = _collector(directory)
    if held["status"] != "stopped" or held["network"]["attempts"] != 0:
        raise RuntimeError("The stopped task unexpectedly sent traffic.")
    return expired, held


def _resume(directory, origin):
    with _adapter(directory, "restore", urlsplit(origin).port, module=_MODULE) as restarted:
        final = _collector(directory)
    if (final["status"] != "completed" or final["rendering"]["json_pages_replayed"] != 1
            or final["rendering"]["json_pages_checkpointed"] != 1):
        raise RuntimeError("The restarted processes did not replay one confirmed page and add one new page.")
    return restarted, final


def retry_confirmed(directory):
    baseline = _read(directory / "baseline.json")
    _check_baseline(baseline)
    checkpoint = _read(directory / "provider-checkpoint.json")
    searches = _events(directory / "provider-requests.jsonl")
    if (len(searches) != 1 or "expiry" in checkpoint
            or searches[0]["response_key_sha256"] != _digest(checkpoint["token"])
            or time.monotonic() < checkpoint["observed_at"] + _TTL + 12):
        raise ValueError("Expected a previously confirmed page, with no relayed continuation so far.")
    original = _read(directory / "ready-initial.json")
    origin = original["origin"]
    with browser_console(directory) as console:
        print(f"Browser relay: {console}", flush=True)
        with _adapter(directory, "retry", urlsplit(origin).port, module=_MODULE) as retry:
            expired, held = _observe_expiry(directory)
        restarted, restored = _resume(directory, origin)
    return _verify(directory, baseline, {"first": original, "retry": retry, "restored": restarted},
                   {"expired": expired, "held": held, "restored": restored})


def run(directory, baseline, idle_seconds):
    _check_baseline(baseline)
    directory.mkdir(parents=True)
    _write(directory / "baseline.json", baseline)
    with browser_console(directory) as console:
        print(f"Browser relay: {console}", flush=True)
        with _adapter(directory, "initial", module=_MODULE) as original:
            origin = original["origin"]
            job = directory / "job.json"
            _make_job(directory, origin)
            settings = _read(job)
            settings["timeout_seconds"] = 58
            settings["rules"][0]["render"]["timeout_seconds"] = 58
            _write(job, settings)
            first = _collector(directory)
            if first["status"] != "paused" or first["rendering"]["json_pages_checkpointed"] != 1:
                raise RuntimeError("The first upstream page was not checkpointed.")
            retry_at = _read(directory / "provider-checkpoint.json")["observed_at"] + idle_seconds
            wait = max(0, retry_at - time.monotonic())
            print(f"First page committed. Wait {wait:.0f}s before sending the old key.", flush=True)
            time.sleep(wait)
            expired, held = _observe_expiry(directory)
        restarted, final = _resume(directory, origin)
    return _verify(directory, baseline, {"first": original, "restored": restarted},
                   {"first": first, "expired": expired, "held": held, "restored": final})


def check_cold_seek(directory, source):
    """Verify same-version cold seek separately from the native-expiry arm."""
    baseline = _read(source / "baseline.json")
    _check_baseline(baseline)
    initial = _read(source / "ready-initial.json")
    origin = initial["origin"]
    (directory / "original").mkdir(parents=True)
    for name in ("baseline.json", "job.json", "provider-checkpoint.json"):
        _write(directory / name, _read(source / name))
    old_db = source / "original" / "items.sqlite"
    with closing(sqlite3.connect(old_db.as_uri() + "?mode=ro", uri=True)) as old:
        with closing(sqlite3.connect(directory / "original" / "items.sqlite")) as new:
            old.backup(new)
    with browser_console(directory) as console:
        print(f"Browser relay: {console}", flush=True)
        with _adapter(directory, "seek", urlsplit(origin).port, module=_MODULE) as adapter:
            collector = _collector(directory)
    queries = _events(directory / "provider-requests.jsonl")
    lines = _events(directory / "original" / "items.jsonl")
    expected = {r["id"]: r["title"] for r in map(_projection, baseline["rows"])}
    actual = {line["values"]["id"]: line["values"]["blob_and_size"] for line in lines}
    if (len(queries) != 1 or queries[0]["request_key_sha256"] is not None
            or queries[0]["from_block"] != baseline["begin"] + 1 or queries[0]["to_block"] != baseline["end"]
            or actual != expected or len(lines) != len(actual)
            or collector["status"] != "completed" or collector["rendering"]["json_pages_replayed"] != 1
            or collector["rendering"]["json_pages_checkpointed"] != 1 or adapter["pid"] == initial["pid"]):
        raise RuntimeError("The independent cold seek did not match the version, boundary, or manifest.")
    return {"verification": "cold_seek_without_expiry", "version": baseline["version"],
            "source": str(source), "adapter_before": initial, "restarted_adapter": adapter, "collector": collector,
            "upstream": queries, "records": len(actual), "missing": 0, "duplicates": 0,
            "confirmed_page_refetches": 0}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--idle-seconds", type=int, default=_TTL + 12)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--retry-confirmed", action="store_true")
    modes.add_argument("--check-cold-seek", type=Path)
    parser.add_argument("--serve", choices=("initial", "retry", "restore", "seek"), help=SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help=SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        _serve(args.out, args.serve, args.port)
        return
    if args.check_cold_seek:
        data = check_cold_seek(args.out.resolve(), args.check_cold_seek.resolve())
    elif args.retry_confirmed:
        data = retry_confirmed(args.out.resolve())
    else:
        if args.baseline is None:
            parser.error("--baseline is required")
        if args.idle_seconds < _TTL + 12:
            parser.error("--idle-seconds must exceed the documented lifetime and timing margin.")
        data = run(args.out.resolve(), _read(args.baseline), args.idle_seconds)
    _write(args.out / "对账.json", data)
    print(json.dumps({key: data[key] for key in (
        "version", "verification", "waited_seconds", "records", "missing", "duplicates", "confirmed_page_refetches",
    ) if key in data}))


if __name__ == "__main__":
    main()

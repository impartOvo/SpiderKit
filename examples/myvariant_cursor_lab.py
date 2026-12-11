"""Low-impact browser test using MyVariant.info's public, expiring PIT cursor."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock
import time
from urllib.parse import parse_qsl, urlsplit

import httpx
from protego import Protego

from examples.concept_lab import Reply, fixture_server
from examples.cursor_catalog_lab import API_PATH, CATALOG_PATH, SCRIPT_PATH, _ROBOTS, _SCRIPT, catalog_job


ORIGIN = "https://myvariant.info"
QUERY_PATH = "/v1/query"
METADATA_PATH = "/v1/metadata"
_QUERY = "dbsnp.rsid:(rs58991260 OR rs2500 OR rs1205 OR rs10830963 OR rs7903146 OR rs9939609)"
_AGENT = "SpiderKitCursorLab/0.1"
_MIN_INTERVAL = 1.5
_BUDGET = 16
_PAGE_SIZE = 2
_SAMPLE_SIZE = 7
_SHORT_WAIT = 18.0
_EXPIRY_WAIT = 150.0
_DOCUMENT = Reply(body=(
    f'<!doctype html><meta charset="utf-8"><main></main><script src="{SCRIPT_PATH}"></script>'
).encode())


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _json_reply(status: int, data: dict, headers: dict | None = None) -> Reply:
    return Reply(status, json.dumps(data).encode(), "application/json; charset=utf-8", headers or {})


def _rows(payload: dict) -> list[dict[str, str]]:
    hits = payload.get("hits")
    if payload.get("total") != _SAMPLE_SIZE or not isinstance(hits, list):
        raise ValueError("The exact upstream query no longer yields the verified seven-record sample.")
    rows = []
    for hit in hits:
        key, rsid = hit["_id"], hit["dbsnp"]["rsid"]
        if not isinstance(key, str) or not key or not isinstance(rsid, str) or not rsid:
            raise ValueError("Missing stable variant identifier or public rsID.")
        rows.append({"id": key, "rsid": rsid})
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("The same variant identifier was returned twice in one response.")
    return rows


class Upstream:
    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.requests: list[dict] = []
        self.phase = "preflight"
        self._last_start: float | None = None
        self._robots: Protego | None = None
        self._interval = _MIN_INTERVAL

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        if path not in {"/robots.txt", METADATA_PATH, QUERY_PATH}:
            raise ValueError("Undeclared upstream path.")
        if path != "/robots.txt" and (
            self._robots is None or not self._robots.can_fetch(ORIGIN + path, _AGENT)
        ):
            raise RuntimeError("No affirmative access check for this API path.")
        if len(self.requests) >= _BUDGET:
            raise RuntimeError("The upstream request budget is exhausted.")
        if self._last_start is not None:
            time.sleep(max(0, self._last_start + self._interval - time.monotonic()))
        self._last_start = time.monotonic()
        evidence = {
            "phase": self.phase, "method": "GET", "path": path,
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "started_monotonic": self._last_start, "status": None,
        }
        self.requests.append(evidence)
        try:
            response = self.http.get(path, params=params)
        except httpx.HTTPError as exc:
            evidence["transport_error"] = type(exc).__name__
            raise
        evidence.update(status=response.status_code, received_monotonic=time.monotonic())
        return response

    def load_robots(self) -> int:
        response = self._get("/robots.txt")
        if response.status_code not in {200, 404, 410}:
            raise RuntimeError(f"Upstream robots.txt returned {response.status_code}.")
        self._robots = Protego.parse(response.text if response.status_code == 200 else "")
        crawl_delay = self._robots.crawl_delay(_AGENT)
        if crawl_delay is not None:
            self._interval = max(_MIN_INTERVAL, crawl_delay)
        return response.status_code

    def release(self) -> dict[str, str]:
        response = self._get(METADATA_PATH)
        response.raise_for_status()
        data = response.json()
        version, date = data.get("build_version"), data.get("build_date")
        if not isinstance(version, str) or not version or not isinstance(date, str) or not date:
            raise ValueError("The upstream release cannot be identified.")
        return {"version": version, "date": date}

    def query(self, cursor: str | None, size: int) -> httpx.Response:
        params = {"q": _QUERY, "assembly": "hg19", "fields": "dbsnp.rsid", "size": size}
        if cursor is not None:
            params["search_after"] = cursor
        return self._get(QUERY_PATH, params)

    def baseline(self) -> dict[str, str]:
        response = self.query(None, _SAMPLE_SIZE)
        response.raise_for_status()
        rows = _rows(response.json())
        if len(rows) != _SAMPLE_SIZE:
            raise ValueError("The independent, one-response census is incomplete.")
        return {row["id"]: row["rsid"] for row in rows}


class SnapshotCatalog:
    """Same-origin JS fixture backed by one real upstream PIT at a time."""

    def __init__(self, source: Upstream, baseline: dict[str, str], snapshot: str) -> None:
        self.source = source
        self.baseline = baseline
        self.snapshot = snapshot
        self._token = "*"
        self._expected: list[tuple[str, str]] = []
        self._closed = False
        self._lock = Lock()
        self.received: dict[str, str] = {}
        self.pages: list[dict] = []

    def reply(self, target: str) -> Reply:
        if target == "/robots.txt":
            return _ROBOTS
        if target == CATALOG_PATH:
            return _DOCUMENT
        if target == SCRIPT_PATH:
            return _SCRIPT
        parsed = urlsplit(target)
        if parsed.path != API_PATH:
            return Reply(404)
        try:
            query = parse_qsl(parsed.query, strict_parsing=True, keep_blank_values=True)
        except ValueError:
            return Reply(400)
        with self._lock:
            if self._closed or query != self._expected:
                return Reply(400)
            return self._page()

    def _page(self) -> Reply:
        try:
            response = self.source.query(self._token, _PAGE_SIZE)
        except (RuntimeError, httpx.TransportError) as exc:
            self._closed = True
            return _json_reply(502, {"error": type(exc).__name__})
        if response.status_code != 200:
            return self._upstream_failure(response)

        try:
            data = response.json()
            rows = _rows(data)
            next_token = data.get("_search_after")
            after = len(self.received) + len(rows)
            if not rows or any(
                row["id"] in self.received or self.baseline.get(row["id"]) != row["rsid"] for row in rows
            ):
                raise ValueError("Page differs from the independent roster or overlaps an accepted page.")
            if (after < len(self.baseline) and (
                not isinstance(next_token, str) or not next_token or next_token == self._token
            )) or (after == len(self.baseline) and next_token is not None):
                raise ValueError("Continuation does not match the expected end of the verified roster.")
        except (KeyError, TypeError, ValueError) as exc:
            self._closed = True
            self.pages.append({"upstream_status": 200, "local_status": 409, "error": str(exc)})
            return _json_reply(409, {"error": "independent_baseline_mismatch"})

        self.received.update({row["id"]: row["rsid"] for row in rows})
        alias = _digest(next_token) if next_token else None
        self.pages.append({
            "upstream_status": 200, "local_status": 200,
            "page": len(self.pages) + 1, "ids": [row["id"] for row in rows], "next_alias": alias,
        })
        if alias is not None:
            self._token = next_token
            self._expected = [("cursor", alias)]
        else:
            self._closed = True
        items = [{"id": row["id"], "title": row["rsid"]} for row in rows]
        return _json_reply(200, {"snapshot": self.snapshot, "next_cursor": alias, "items": items})

    def _upstream_failure(self, response: httpx.Response) -> Reply:
        self._closed = True
        status = response.status_code
        provider_message = ""
        if self._token != "*" and status in {400, 404, 410}:
            try:
                body = response.json()
            except ValueError:
                body = {}
            if isinstance(body, dict):
                # MyVariant wraps ValueError in "error" and puts the reason in "details".
                for field in ("details", "error"):
                    detail = body.get(field)
                    if isinstance(detail, str) and detail.startswith("Invalid or expired search_after value"):
                        provider_message = detail
                        break
        expired = bool(provider_message)
        if expired:
            local_status = 410
        elif status in {401, 403, 407, 429, 451, 503}:
            local_status = status
        else:
            local_status = 502
        self.pages.append({
            "upstream_status": status, "local_status": local_status,
            "provider_message": provider_message if expired else None,
        })
        headers = {}
        if "retry-after" in response.headers:
            headers["Retry-After"] = response.headers["retry-after"]
        return _json_reply(local_status, {"error": "cursor_expired" if expired else "upstream_error"}, headers)


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_job(path: Path, origin: str, budget: int) -> None:
    config = catalog_job(origin, budget=budget)
    config["timeout_seconds"] = 20
    rule = config["rules"][0]
    rule["fields"] = {"id": {"attr": "data-id"}, "rsid": {"css": ".title"}}
    rule["required"] = ["rsid"]
    rule["render"]["timeout_seconds"] = 20
    rule["render"]["json_pagination"]["max_pages"] = 4
    _write_json(path, config)


def _segment(job: Path, directory: Path) -> dict:
    run = Path(__file__).resolve().parents[1] / "run.py"
    args = [sys.executable, "-B", str(run), "crawl", "--job", str(job), "--out", str(directory)]
    process = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=120)
    result = json.loads(process.stdout)
    expected_codes = {"completed": 0, "partial": 1, "paused": 2, "stopped": 3}
    if result.get("status") not in expected_codes or process.returncode != expected_codes[result["status"]]:
        raise RuntimeError(f"Crawl command did not return a usable report: {result.get('message')}")
    selected = ("status", "stop", "network", "items", "pending_requests", "rendering",
                "duplicate_items_skipped", "events")
    return {key: result[key] for key in selected}


def _after_source_idle(source: Upstream, seconds: float) -> None:
    last = source.requests[-1]["received_monotonic"]
    time.sleep(max(0, last + seconds - time.monotonic()))


def _initial_attempt(directory: Path, source: Upstream, catalog: SnapshotCatalog) -> dict:
    job = directory / "original-job.json"
    output = directory / "original"
    with fixture_server(catalog.reply) as (origin, _):
        _write_job(job, origin, 4)
        result = {}
        for phase, delay in (("initial", 0), ("delayed_resume", _SHORT_WAIT), ("expired_resume", _EXPIRY_WAIT)):
            if delay:
                _after_source_idle(source, delay)
            print(f"MyVariant phase: {phase}", file=sys.stderr, flush=True)
            source.phase = phase
            previous_count = len(source.requests)
            result[phase] = report = _segment(job, output)
            _write_json(directory / "original-stages.json", result)
            _write_json(directory / "original-upstream-pages.json", catalog.pages)
            if len(source.requests) - previous_count != 1:
                raise RuntimeError(f"{phase} did not have exactly one upstream request.")
            expected_status = "stopped" if phase == "expired_resume" else "paused"
            reason = "cursor_expired" if phase == "expired_resume" else "budget_exhausted"
            if report["status"] != expected_status or report["stop"]["code"] != reason:
                raise RuntimeError(f"Unexpected stop in {phase}: {report['status']} / {report['stop']}")
        source.phase = "expired_recheck"
        previous_count = len(source.requests)
        result["expired_recheck"] = _segment(job, output)
        check = result["expired_recheck"]
        if (check["stop"]["code"] != "cursor_expired" or check["network"]["attempts"] != 0
                or len(source.requests) != previous_count):
            raise RuntimeError("The expired task tried to send requests again.")
    _write_json(directory / "original-stages.json", result)
    return result


def demo(directory: Path) -> dict:
    directory.mkdir(parents=True)
    headers = {"User-Agent": _AGENT, "Cache-Control": "no-cache", "Accept": "application/json"}
    with httpx.Client(base_url=ORIGIN, trust_env=False, follow_redirects=False,
                      timeout=14, headers=headers) as client:
        source = Upstream(client)
        try:
            return _run(directory, source)
        finally:
            _write_json(directory / "upstream-requests.json", source.requests)


def _run(directory: Path, source: Upstream) -> dict:
    robots_status = source.load_robots()
    release = source.release()
    source.phase = "independent_baseline"
    baseline = source.baseline()
    if source.release() != release:
        raise RuntimeError("Provider build changed while capturing the independent baseline.")
    fingerprint = _digest(json.dumps(baseline, sort_keys=True))
    snapshot = f"{release['version']}:{fingerprint}"
    _write_json(directory / "baseline.json", {
        "source": ORIGIN + QUERY_PATH, "query": _QUERY, "assembly": "hg19",
        "fields": ["_id", "dbsnp.rsid"], "release": release, "snapshot": snapshot, "records": baseline,
        "attribution": "MyVariant.info data from dbSNP, accessed through the public MyVariant.info API.",
    })

    first_catalog = SnapshotCatalog(source, baseline, snapshot)
    stages = _initial_attempt(directory, source, first_catalog)
    source.phase = "before_recovery"
    if source.release() != release:
        raise RuntimeError("The original build is no longer available for a checked restart.")

    source.phase = "recovery"
    new_catalog = SnapshotCatalog(source, baseline, snapshot)
    job = directory / "recovery-job.json"
    output = directory / "recovered"
    with fixture_server(new_catalog.reply) as (origin, _):
        _write_job(job, origin, 7)
        recovery = _segment(job, output)

    if recovery["status"] != "completed" or recovery["items"] != len(baseline):
        raise RuntimeError("Opening a new PIT did not finish the verified roster.")
    if first_catalog.pages[0]["next_alias"] == new_catalog.pages[0]["next_alias"]:
        raise RuntimeError("Opening a new PIT returned the same previous continuation.")
    source.phase = "independent_recheck"
    if source.baseline() != baseline or source.release() != release:
        raise RuntimeError("Upstream build or sampled data moved before independent recheck.")
    lines = (output / "items.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line)["values"] for line in lines]
    keys = {row["id"] for row in records}
    missing = sorted(set(baseline) - keys)
    duplicates = len(records) - len(keys)
    if missing or duplicates or {row["id"]: row["rsid"] for row in records} != baseline:
        raise RuntimeError("Recovered data differs from the independent baseline.")

    queries = {
        item["phase"]: item for item in source.requests if item["path"] == QUERY_PATH
    }
    return {
        "source": ORIGIN, "release": release, "sample_size": len(baseline), "robots_status": robots_status,
        "snapshot": snapshot, "stages": stages, "recovery": recovery,
        "original_upstream_pages": first_catalog.pages, "recovery_upstream_pages": new_catalog.pages,
        "short_idle_seconds": queries["delayed_resume"]["started_monotonic"]
        - queries["initial"]["received_monotonic"],
        "expiry_idle_seconds": queries["expired_resume"]["started_monotonic"]
        - queries["delayed_resume"]["received_monotonic"],
        "confirmed_records_before_expiry": len(first_catalog.received),
        "recovered_missing": len(missing), "recovered_duplicates": duplicates,
        "upstream_requests": len(source.requests),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    data = demo(args.out)
    _write_json(args.out / "对账.json", data)
    print(json.dumps({
        "source": data["source"], "sample_size": data["sample_size"], "release": data["release"],
        "short_idle_seconds": data["short_idle_seconds"], "expiry_idle_seconds": data["expiry_idle_seconds"],
        "confirmed_records_before_expiry": data["confirmed_records_before_expiry"],
        "recovered_missing": data["recovered_missing"], "recovered_duplicates": data["recovered_duplicates"],
        "upstream_requests": data["upstream_requests"],
    }))


if __name__ == "__main__":
    main()

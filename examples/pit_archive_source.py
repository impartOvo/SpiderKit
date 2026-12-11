"""Use OpenSearch's native PIT on a write-blocked public Git revision."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx

from examples.hf_archive_source import HubSource, MIN_INTERVAL, REVISION


INDEX = f"spiderkit-wikitext-{REVISION}"
KEEP_ALIVE = "16s"
KEEP_ALIVE_SECONDS = 16
PAGE_SIZE = 1
_MIN_SOURCE_INTERVAL = 0.2


def fingerprint(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def manifest_hash(files: dict[str, dict]) -> str:
    return fingerprint(json.dumps(files, sort_keys=True, separators=(",", ":")))


def read_public_archive(directory: Path) -> tuple[dict, dict]:
    journal = directory / "hub-requests.jsonl"
    with HubSource(journal, "independent_manifest") as source:
        baseline = source.baseline()
    time.sleep(MIN_INTERVAL)
    with HubSource(journal, "archive_ingest") as source:
        first, cursor = source.page(None)
        if not cursor:
            raise ValueError("The fixed Hub revision has no expected continuation.")
        second, following = source.page(cursor)
    archive = first | second
    if following or set(first) & set(second) or archive != baseline["files"]:
        raise ValueError("The public Git tree differs from the separate version-manifest API.")
    return baseline, archive


def _expiry_type(status: int, payload: dict) -> str | None:
    error = payload.get("error")
    if status != 404 or not isinstance(error, dict):
        return None
    causes = [error, *error.get("root_cause", [])]
    causes.extend(shard.get("reason", {}) for shard in error.get("failed_shards", []) if isinstance(shard, dict))
    if any(isinstance(cause, dict) and cause.get("type") == "search_context_missing_exception"
           for cause in causes):
        return "search_context_missing_exception"
    return None


class NativePitExpired(RuntimeError):
    def __init__(self, status: int, error_type: str) -> None:
        super().__init__(error_type)
        self.status = status
        self.error_type = error_type


@dataclass(frozen=True)
class Hit:
    path: str
    file: dict
    ordinal: int
    sort_values: list
    pit: str


class SearchArchive:
    def __init__(self, origin: str, journal: Path, phase: str, *, transport=None) -> None:
        endpoint = urlsplit(origin)
        if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or endpoint.port is None
                or endpoint.username is not None or endpoint.path or endpoint.query or endpoint.fragment):
            raise ValueError("Use the dedicated loopback search instance.")
        self.journal = journal
        self.phase = phase
        self.client = httpx.Client(base_url=origin, timeout=15, trust_env=False,
                                   follow_redirects=False, transport=transport)
        self.previous = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def _request(self, method: str, path: str, *, label: str, summary: dict | None = None, **kwargs):
        if self.previous is not None:
            time.sleep(max(0, self.previous + _MIN_SOURCE_INTERVAL - time.monotonic()))
        self.previous = time.monotonic()
        event = {
            "phase": self.phase, "action": label, "method": method, "path": path,
            "revision": REVISION, "sent_monotonic": self.previous,
            "at": datetime.now(timezone.utc).isoformat(), **(summary or {}),
        }
        response = self.client.request(method, path, **kwargs)
        event.update(status=response.status_code, received_monotonic=time.monotonic())
        return response, event

    def _record(self, event: dict) -> None:
        with self.journal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")

    def load(self, files: dict[str, dict]) -> dict:
        schema = {
            "settings": {"number_of_shards": 1, "number_of_replicas": 0},
            "mappings": {
                "dynamic": "strict",
                "_meta": {"revision": REVISION, "sha256": manifest_hash(files), "count": len(files),
                          "repository": "Salesforce/wikitext"},
                "properties": {"archive_position": {"type": "integer"}, "path": {"type": "keyword"},
                               "oid": {"type": "keyword"}, "size": {"type": "long"},
                               "revision": {"type": "keyword"}},
            },
        }
        reply, event = self._request("PUT", f"/{INDEX}", label="create_version_index", json=schema)
        self._record(event)
        reply.raise_for_status()
        rows = []
        for position, (path, file) in enumerate(sorted(files.items()), 1):
            rows.append(json.dumps({"create": {"_id": path}}))
            rows.append(json.dumps({"archive_position": position, "path": path, "revision": REVISION, **file}))
        response, event = self._request("POST", f"/{INDEX}/_bulk", label="ingest_archive",
                                        params={"refresh": "true"}, content="\n".join(rows) + "\n",
                                        headers={"Content-Type": "application/x-ndjson"})
        self._record(event)
        response.raise_for_status()
        if response.json()["errors"]:
            raise ValueError("Failed to load the approved public snapshot into OpenSearch.")
        response, event = self._request("PUT", f"/{INDEX}/_settings", label="block_version_writes",
                                        json={"index.blocks.write": True})
        self._record(event)
        response.raise_for_status()
        return self.verify(files)

    def verify(self, files: dict[str, dict]) -> dict:
        response, event = self._request("GET", f"/{INDEX}", label="read_version_identity")
        response.raise_for_status()
        metadata = response.json()[INDEX]
        identity = metadata["settings"]["index"]
        proof = {
            "index": INDEX, "uuid": identity["uuid"], "revision": metadata["mappings"]["_meta"]["revision"],
            "sha256": metadata["mappings"]["_meta"]["sha256"], "write_block": identity["blocks"]["write"] == "true",
        }
        self._record({**event, **proof})
        if proof["revision"] != REVISION or proof["sha256"] != manifest_hash(files) or not proof["write_block"]:
            raise ValueError("OpenSearch did not reopen the same write-blocked revision.")
        return proof

    def open_pit(self) -> str:
        response, event = self._request(
            "POST", f"/{INDEX}/_search/point_in_time", label="open_native_pit",
            params={"keep_alive": KEEP_ALIVE, "allow_partial_pit_creation": "false"},
            summary={"keep_alive": KEEP_ALIVE},
        )
        response.raise_for_status()
        data = response.json()
        token = data["pit_id"]
        if not isinstance(token, str) or not token or data["_shards"]["failed"]:
            raise ValueError("OpenSearch did not open a complete native PIT.")
        self._record({**event, "pit_sha256": fingerprint(token)})
        return token

    def pit_present(self, expected_hash: str) -> bool:
        response, event = self._request("GET", "/_search/point_in_time/_all", label="list_native_pits")
        response.raise_for_status()
        current = response.json()["pits"]
        is_present = any(fingerprint(item["pit_id"]) == expected_hash for item in current)
        self._record({**event, "requested_pit_present": is_present, "pit_sha256": expected_hash})
        return is_present

    def search(self, pit: str, *, floor: int = 0, after: list | None = None) -> Hit:
        plan = {
            "pit": {"id": pit, "keep_alive": KEEP_ALIVE}, "size": PAGE_SIZE,
            "query": {"range": {"archive_position": {"gt": floor}}},
            "sort": [{"archive_position": "asc"}],
        }
        if after is not None:
            plan["search_after"] = after
        response, event = self._request(
            "POST", "/_search", label="native_search", json=plan,
            params={"allow_partial_search_results": "false"},
            summary={"position_gt": floor, "search_after": after, "size": PAGE_SIZE,
                     "pit_sha256": fingerprint(pit)},
        )
        payload = response.json()
        if response.status_code != 200:
            expiry = _expiry_type(response.status_code, payload)
            body = json.loads(response.text.replace(pit, "[pit]"))
            self._record({**event, "error_type": expiry, "engine_response": body})
            if expiry:
                raise NativePitExpired(response.status_code, expiry)
            response.raise_for_status()
            raise ValueError("Unexpected successful response status from the engine.")
        hits = payload["hits"]["hits"]
        positions = [row["_source"]["archive_position"] for row in hits]
        live_pit = payload.get("pit_id") or pit
        self._record({**event, "positions": positions, "returned_pit_sha256": fingerprint(live_pit)})
        if payload["_shards"]["failed"] or len(hits) != PAGE_SIZE or hits[0]["_index"] != INDEX:
            raise ValueError("Native search returned an incomplete or unexpected page.")
        result = hits[0]
        record = result["_source"]
        if record["revision"] != REVISION:
            raise ValueError("Native page returned a different version.")
        return Hit(record["path"], {"oid": record["oid"], "size": record["size"]},
                   record["archive_position"], result["sort"], live_pit)

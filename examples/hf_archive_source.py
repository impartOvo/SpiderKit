"""Read a small, commit-pinned public WikiText manifest from Hugging Face."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl, urlsplit

import httpx
from protego import Protego


ORIGIN = "https://huggingface.co"
REPO = "/api/datasets/Salesforce/wikitext"
REVISION = "f5562967961a45407fa15044c5535a607200983f"
REVISION_PATH = f"{REPO}/revision/{REVISION}"
TREE_PATH = f"{REPO}/tree/{REVISION}"
PAGE_SIZE = 2
MIN_INTERVAL = 1.5
_AGENT = "SpiderKitArchiveLab/0.1"
_PAGE_PARAMS = {"expand": "false", "recursive": "false", "limit": str(PAGE_SIZE)}
_OID = re.compile(r"[0-9a-f]{40}")


def file_metadata(path: str, oid: str, size: int) -> tuple[str, dict]:
    if (not isinstance(path, str) or not path or "/" in path or
            not isinstance(oid, str) or not _OID.fullmatch(oid) or type(size) is not int or size < 0):
        raise ValueError("Unexpected Git root file metadata.")
    return path, {"oid": oid, "size": size}


def published_files(document: dict) -> dict[str, dict]:
    if document.get("sha") != REVISION:
        raise ValueError("Hub did not reopen the requested commit.")
    records = [file_metadata(row["rfilename"], row["blobId"], row["size"]) for row in document["siblings"]]
    files = dict(records)
    if len(records) != len(files) or len(files) != 4:
        raise ValueError("The pinned manifest is no longer the expected four-file snapshot.")
    return files


def next_native_cursor(link: str) -> str:
    target = urlsplit(link)
    if (target.scheme, target.netloc, target.path) != ("https", "huggingface.co", TREE_PATH) or target.fragment:
        raise ValueError("Hub continuation changed the origin or historical revision.")
    pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
    keys = Counter(name for name, _ in pairs)
    if len(pairs) != 4 or keys != Counter([*_PAGE_PARAMS, "cursor"]):
        raise ValueError("Unexpected parameters in Hub continuation.")
    params = dict(pairs)
    if not params["cursor"] or {key: params[key] for key in _PAGE_PARAMS} != _PAGE_PARAMS:
        raise ValueError("Hub continuation changed the fixed page options.")
    return params["cursor"]


class HubSource:
    def __init__(self, journal: Path, phase: str, *, transport=None) -> None:
        self.journal = journal
        self.phase = phase
        self.http = httpx.Client(base_url=ORIGIN, trust_env=False, follow_redirects=False,
                                 transport=transport, timeout=14, headers={
                                     "User-Agent": _AGENT, "Accept": "application/json",
                                     "Cache-Control": "no-cache",
                                 })
        self.rules = None
        self.interval = MIN_INTERVAL
        self.previous = None
        self.requests = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.http.close()

    def _wire(self, path: str, params: dict | None = None) -> httpx.Response:
        if self.requests >= 4:
            raise ValueError("Archive lab exceeded its four-request budget for this process.")
        if self.previous is not None:
            time.sleep(max(0, self.previous + self.interval - time.monotonic()))
        self.previous = time.monotonic()
        self.requests += 1
        entry = {
            "phase": self.phase, "path": path, "method": "GET",
            "continuation": bool(params and "cursor" in params),
            "at": datetime.now(timezone.utc).isoformat(), "sent_monotonic": self.previous,
        }
        try:
            response = self.http.get(path, params=params)
            entry["status"] = response.status_code
            return response
        except httpx.TransportError as exc:
            entry["transport_error"] = type(exc).__name__
            raise
        finally:
            with self.journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry) + "\n")

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        if path not in {REPO, REVISION_PATH, TREE_PATH}:
            raise ValueError("Undeclared Hub path.")
        if self.rules is None:
            robots = self._wire("/robots.txt")
            if robots.status_code not in {200, 404, 410}:
                raise ValueError(f"Unable to check Hub robots.txt ({robots.status_code}).")
            self.rules = Protego.parse(robots.text if robots.status_code == 200 else "")
            delay = self.rules.crawl_delay(_AGENT)
            if delay is not None:
                self.interval = max(self.interval, delay)
        if not self.rules.can_fetch(ORIGIN + path, _AGENT):
            raise ValueError("Hub robots.txt excludes the declared path.")
        response = self._wire(path, params)
        response.raise_for_status()
        return response

    def baseline(self) -> dict:
        latest = self._get(REPO).json()["sha"]
        if not isinstance(latest, str) or not _OID.fullmatch(latest) or latest == REVISION:
            raise ValueError("A distinct current commit could not be verified.")
        return {"provider": ORIGIN, "repository": "Salesforce/wikitext", "release": REVISION,
                "current_commit": latest, "files": self.reopen()}

    def reopen(self) -> dict[str, dict]:
        return published_files(self._get(REVISION_PATH, {"blobs": "true"}).json())

    def page(self, cursor: str | None) -> tuple[dict[str, dict], str | None]:
        params = dict(_PAGE_PARAMS)
        if cursor is not None:
            params["cursor"] = cursor
        response = self._get(TREE_PATH, params)
        document = response.json()
        if not isinstance(document, list) or any(
            not isinstance(row, dict) or row.get("type") != "file" for row in document
        ):
            raise ValueError("Unexpected entry in the pinned root tree.")
        pairs = [file_metadata(row["path"], row["oid"], row["size"]) for row in document]
        if not pairs or len(pairs) > PAGE_SIZE or len(dict(pairs)) != len(pairs):
            raise ValueError("Empty, oversized or duplicate Hub tree page.")
        link = response.links.get("next", {}).get("url")
        return dict(pairs), next_native_cursor(link) if link else None

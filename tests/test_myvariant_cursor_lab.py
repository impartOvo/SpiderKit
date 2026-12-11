"""Local contract checks for the real MyVariant cursor adapter."""
from __future__ import annotations

import json
import unittest

import httpx

from examples.myvariant_cursor_lab import (
    API_PATH, METADATA_PATH, ORIGIN, SnapshotCatalog, Upstream,
)


_BASELINE = {f"row-{i}": f"rs{i}" for i in range(1, 8)}


def _batch(ids, next_token=None, *, rsid=None):
    data = {"total": len(_BASELINE), "hits": [
        {"_id": key, "dbsnp": {"rsid": rsid if rsid is not None else _BASELINE[key]}} for key in ids
    ]}
    if next_token is not None:
        data["_search_after"] = next_token
    return httpx.Response(200, json=data)


class Source:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def query(self, cursor, size):
        self.calls.append((cursor, size))
        return next(self.replies)


class LiveSnapshotAdapterTest(unittest.TestCase):
    def test_consumes_only_issued_cursors_and_returns_baseline_roster(self):
        source = Source(_batch(["row-2", "row-1"], "private-token-1"),
                        _batch(["row-3", "row-4"], "private-token-2"),
                        _batch(["row-6", "row-5"], "private-token-3"),
                        _batch(["row-7"]))
        catalog = SnapshotCatalog(source, _BASELINE, "version:fingerprint")
        self.assertEqual(catalog.reply(API_PATH + "?cursor=unknown").status, 400)
        self.assertEqual(source.calls, [])
        target = API_PATH
        for page_no in range(1, 5):
            reply = catalog.reply(target)
            self.assertEqual(reply.status, 200)
            self.assertNotIn(b"private-token", reply.body)
            data = json.loads(reply.body)
            self.assertEqual(data["snapshot"], "version:fingerprint")
            cursor = data["next_cursor"]
            if page_no != 4:
                self.assertIsNotNone(cursor)
                self.assertEqual(catalog.reply(f"{API_PATH}?cursor={cursor}&extra=1").status, 400)
                target = f"{API_PATH}?cursor={cursor}"
            else:
                self.assertIsNone(cursor)
        self.assertEqual(source.calls,
                         [("*", 2), ("private-token-1", 2), ("private-token-2", 2), ("private-token-3", 2)])
        self.assertEqual(catalog.received, _BASELINE)

    def test_normalizes_expiry_without_misclassifying_other_failures(self):
        cases = (
            (400, {"error": "ValueError", "details": "Invalid or expired search_after value."}, 410),
            (400, {"error": "Invalid or expired search_after value, start again."}, 410),
            (400, {"error": "ValueError", "details": "The search query is invalid."}, 502),
            (410, {"error": "The endpoint was withdrawn."}, 502),
            (429, {"error": "Slow down."}, 429),
        )
        for status, body, expected in cases:
            with self.subTest(status=status, expected=expected):
                source = Source(_batch(["row-1", "row-2"], "next"),
                                httpx.Response(status, json=body, headers={"Retry-After": "10"}))
                catalog = SnapshotCatalog(source, _BASELINE, "stable")
                cursor = json.loads(catalog.reply(API_PATH).body)["next_cursor"]
                reply = catalog.reply(f"{API_PATH}?cursor={cursor}")
                self.assertEqual(reply.status, expected)
                self.assertEqual(reply.headers["Retry-After"], "10")
                self.assertEqual(catalog.pages[-1]["upstream_status"], status)
                self.assertEqual(catalog.reply(f"{API_PATH}?cursor={cursor}").status, 400)
                self.assertEqual(len(source.calls), 2)

    def test_conflicting_page_preserves_the_previously_validated_records(self):
        for page in (_batch(["row-3", "row-4"], "following", rsid="other"),
                     _batch(["row-1", "row-3"], "following")):
            with self.subTest(payload=page.json()):
                source = Source(_batch(["row-1", "row-2"], "next"), page)
                catalog = SnapshotCatalog(source, _BASELINE, "stable")
                cursor = json.loads(catalog.reply(API_PATH).body)["next_cursor"]
                reply = catalog.reply(f"{API_PATH}?cursor={cursor}")
                self.assertEqual(reply.status, 409)
                self.assertEqual(catalog.received, {"row-1": "rs1", "row-2": "rs2"})

    def test_upstream_robots_prevents_all_disallowed_calls(self):
        seen = []

        def transport(request):
            seen.append(str(request.url))
            return httpx.Response(200, text="User-agent: *\nDisallow: /v1/\n")

        with httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(transport)) as client:
            upstream = Upstream(client)
            with self.assertRaisesRegex(RuntimeError, "access check"):
                upstream.release()
            self.assertEqual(upstream.load_robots(), 200)
            with self.assertRaisesRegex(RuntimeError, "access check"):
                upstream.query("*", 2)
            with self.assertRaisesRegex(RuntimeError, "access check"):
                upstream._get(METADATA_PATH)
        self.assertEqual(seen, [ORIGIN + "/robots.txt"])

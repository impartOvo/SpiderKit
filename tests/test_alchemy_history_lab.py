import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import httpx

from examples.alchemy_browser_relay import BrowserRelay, browser_console, sandbox_link
from examples.hf_history_lab import _write
from examples.alchemy_history_lab import _check_baseline, _is_expired, _normalize, _parameters, _projection


class AlchemyHistoryTest(unittest.TestCase):
    def test_expiry_requires_elapsed_time_and_specific_provider_error(self):
        expired = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid page key"}}
        self.assertFalse(_is_expired(expired, 599))
        self.assertTrue(_is_expired(expired, 610))
        self.assertFalse(_is_expired({"error": {"code": -32602, "message": "Invalid block"}}, 610))
        self.assertFalse(_is_expired({"error": {"code": 429, "message": "Rate limited"}}, 610))
        self.assertFalse(_is_expired({**expired, "result": {"transfers": []}}, 610))

    def test_original_key_and_resumed_block_use_distinct_native_requests(self):
        baseline = {"end": 102, "contract": "0x123"}
        first = _parameters(baseline, 100, "key-from-first-page")
        recovered = _parameters(baseline, 101, None)
        self.assertEqual(first["pageKey"], "key-from-first-page")
        self.assertNotIn("pageKey", recovered)
        self.assertEqual(first["toBlock"], recovered["toBlock"])
        self.assertEqual(recovered["fromBlock"], "0x65")
        url = urlsplit(sandbox_link(recovered))
        params = parse_qs(url.query)
        self.assertEqual(url.netloc, "sandbox.alchemy.com")
        self.assertEqual(params["body.params[0].fromBlock"], ["0x65"])
        self.assertEqual(params["body.params[0].contractAddresses[0]"], ["0x123"])
        self.assertEqual(params["body.params[0].excludeZeroValue"], ["false"])

    def test_normalization_preserves_transfer_identity_and_integer_value(self):
        address = "0x123"
        raw = {"uniqueId": "0x456:log:14", "hash": "0x456", "category": "erc20", "blockNum": "0x64",
               "from": "0x1", "to": "0x2", "rawContract": {"value": "0x10203040506070809", "address": address}}
        row = _normalize(raw, address)
        self.assertEqual(_projection(row), {"id": "100:0x456:14", "title": "0x1 0x2 18591708106338011145"})
        with self.assertRaises(ValueError):
            _normalize(raw, "0xbeef")

    def test_manifest_checks_block_hash_and_complete_unique_page(self):
        hashes = ("old", "mid", "end")
        blocks = [{"number": hex(block), "hash": hashes[i], "parentHash": ("genesis", "old", "mid")[i]}
                  for i, block in enumerate(range(100, 103))]
        rows = [{"block": block, "block_hash": hashes[block-100], "tx": f"tx{i}", "log_index": i,
                 "from": "0xa", "to": "0xb", "raw_value": "7"}
                for i, block in enumerate((100, 100, 100, 100, 100, 102, 102))]
        manifest = {"chain": "ETH_MAINNET", "finalized_observed": {"number": "0x70"}, "version": "ETH_MAINNET:end",
                    "begin": 100, "end": 102, "blocks": blocks, "rows": rows}
        _check_baseline(manifest)
        rows[-1]["block_hash"] = "different"
        with self.assertRaises(ValueError):
            _check_baseline(manifest)

    def test_relay_hides_a_form_after_its_response_was_accepted(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            relay = BrowserRelay(root)
            _write(relay.pending, {"id": "request", "phase": "initial", "parameters": {"fromBlock": "0x64"}})
            with browser_console(root) as url, httpx.Client(trust_env=False) as client:
                self.assertIn("Open official sandbox request", client.get(url).text)
                response = client.post(url, data={"id": "request", "data": '{"jsonrpc":"2.0"}'},
                                       follow_redirects=True)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Waiting for the crawler request", response.text)
                self.assertNotIn("Open official sandbox request", response.text)

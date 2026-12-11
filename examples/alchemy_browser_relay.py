"""A local relay for the official Alchemy public browser sandbox."""
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlencode
from uuid import uuid4
import json
import time

from examples.hf_history_lab import _read, _write


def sandbox_link(parameters):
    method = "alchemy_getAssetTransfers"
    query = {"network": "ETH_MAINNET", "method": method, "body.id": 1,
             "body.jsonrpc": "2.0", "body.method": method}
    for name, value in parameters.items():
        prefix = "body.params[0]." + name
        if isinstance(value, list):
            query.update({f"{prefix}[{i}]": item for i, item in enumerate(value)})
        else:
            query[prefix] = str(value).lower() if isinstance(value, bool) else value
    return "https://sandbox.alchemy.com/?" + urlencode(query)


class BrowserRelay:
    def __init__(self, directory):
        self.pending = directory / "browser-pending.json"
        self.answer = directory / "browser-answer.json"

    def query(self, phase, parameters):
        ticket = uuid4().hex
        start = time.monotonic()
        _write(self.pending, {"id": ticket, "phase": phase, "parameters": parameters,
                              "at": datetime.now(timezone.utc).isoformat()})
        try:
            while time.monotonic() < start + 47:
                if self.answer.is_file():
                    reply = _read(self.answer)
                    if reply["id"] == ticket:
                        return reply["data"], start
                time.sleep(0.1)
            raise TimeoutError("The public browser response did not arrive in time.")
        finally:
            self.pending.unlink(missing_ok=True)


@contextmanager
def browser_console(directory):
    relay = BrowserRelay(directory)
    route = "/" + uuid4().hex

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path != route:
                self.send_error(404)
                return
            try:
                event = _read(relay.pending)
            except FileNotFoundError:
                content = '<meta http-equiv="refresh" content="2"><p>Waiting for the crawler request.</p>'
            else:
                try:
                    accepted = _read(relay.answer)["id"] == event["id"]
                except FileNotFoundError:
                    accepted = False
                if accepted:
                    content = '<meta http-equiv="refresh" content="2"><p>Waiting for the crawler request.</p>'
                else:
                    url = escape(sandbox_link(event["parameters"]))
                    content = (f'<p id="phase">{escape(event["phase"])}</p>'
                               f'<a href="{url}">Open official sandbox request</a>'
                               f'<form method="POST"><input type="hidden" name="id" value="{event["id"]}">'
                               '<label for="response">Official sandbox response JSON</label>'
                               '<textarea id="response" name="data" rows="12" cols="65" required></textarea>'
                               '<button type="submit">Accept response</button></form>')
            page = ('<!doctype html><meta charset="utf-8"><title>SpiderKit Browser Relay</title>' + content).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if self.path != route:
                self.send_error(404)
                return
            try:
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 64000:
                    raise ValueError("Response body outside size budget.")
                fields = parse_qs(self.rfile.read(count).decode(), strict_parsing=True)
                ticket, = fields["id"]
                raw, = fields["data"]
                data = json.loads(raw)
                pending = _read(relay.pending)
                if pending["id"] != ticket or not isinstance(data, dict):
                    raise ValueError("Response does not belong to the current request.")
                if relay.answer.is_file() and _read(relay.answer)["id"] == ticket:
                    raise ValueError("The current request already has a response.")
            except (ValueError, KeyError, TypeError, FileNotFoundError):
                self.send_error(400, "Invalid or obsolete response.")
                return
            _write(relay.answer, {"id": ticket, "data": data})
            self.send_response(303)
            self.send_header("Location", route)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{route}"
        finally:
            server.shutdown()
            worker.join()

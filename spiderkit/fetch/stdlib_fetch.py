"""零依赖兜底：标准库 urllib。任何环境都能跑，永远排在链尾。"""
from __future__ import annotations

import gzip
import io
import time
import urllib.error
import urllib.request
import zlib

from ..core.models import Request, Response
from .base import BaseFetcher, FetchError


class StdlibFetcher(BaseFetcher):
    name = "stdlib"
    strength = 10

    def fetch(self, req: Request, *, timeout: float = 20.0,
              proxy: str | None = None, verify_ssl: bool = True) -> Response:
        t0 = time.perf_counter()
        data = None
        if req.data is not None:
            import json
            if isinstance(req.data, (dict, list)):
                data = json.dumps(req.data).encode()
                req.headers.setdefault("Content-Type", "application/json")
            elif isinstance(req.data, str):
                data = req.data.encode()
            else:
                data = req.data
        elif req.json_body is not None:
            import json
            data = json.dumps(req.json_body).encode()
            req.headers.setdefault("Content-Type", "application/json")

        r = urllib.request.Request(req.url, data=data, method=req.method.upper())
        for k, v in req.headers.items():
            r.add_header(k, v)
        r.add_header("Accept-Encoding", "gzip, deflate")

        handlers: list = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if not verify_ssl:
            import ssl
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))

        opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
        try:
            with opener.open(r, timeout=timeout) as resp:
                raw = resp.read()
                headers = {k: v for k, v in resp.headers.items()}
                status = resp.status
                final_url = resp.geturl()
        except urllib.error.HTTPError as e:
            raw = e.read()
            headers = {k: v for k, v in e.headers.items()}
            status = e.code
            final_url = e.geturl()
        except Exception as e:  # noqa: BLE001
            raise FetchError(f"stdlib: {type(e).__name__}: {e}") from e

        body = _decompress(raw, headers)
        return self._finish(req, status=status, headers=headers, body=body,
                            t0=t0, final_url=final_url)


def _decompress(raw: bytes, headers: dict[str, str]) -> bytes:
    enc = ""
    for k, v in headers.items():
        if k.lower() == "content-encoding":
            enc = v.lower()
            break
    try:
        if "gzip" in enc:
            return gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        if "deflate" in enc:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:
        return raw
    return raw

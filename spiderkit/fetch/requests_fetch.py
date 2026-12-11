"""requests 抓取器：同步、稳定、生态最全。

线程约定：`requests.Session` **不是线程安全的**（连接池 + cookie jar 都是共享状态），
而引擎会在多个线程里并发调用同一个 fetcher 实例。所以 Session 必须按线程隔离。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from ..core.models import Request, Response
from .base import BaseFetcher, FetchError


class RequestsFetcher(BaseFetcher):
    name = "requests"
    strength = 20

    def __init__(self, settings: Any = None) -> None:
        super().__init__(settings)
        import requests
        self._requests = requests
        self._local = threading.local()
        self._all: list[Any] = []
        self._all_lock = threading.Lock()

    @classmethod
    def available(cls) -> bool:
        try:
            import requests  # noqa: F401
            return True
        except ImportError:
            return False

    @property
    def _session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._requests.Session()
            # 只声明"真正能解"的编码：没装 brotli 却要 br，服务端会给压缩体，
            # requests 解不开就悄悄返回二进制垃圾 —— 页面 200，选择器全空。
            s.headers.update({"Accept-Encoding": _supported_encodings()})
            self._local.session = s
            with self._all_lock:
                self._all.append(s)
        return s

    def fetch(self, req: Request, *, timeout: float = 20.0,
              proxy: str | None = None, verify_ssl: bool = True) -> Response:
        t0 = time.perf_counter()
        kw: dict[str, Any] = {"timeout": timeout, "allow_redirects": True, "verify": verify_ssl}
        if proxy:
            kw["proxies"] = {"http": proxy, "https": proxy}
        if req.json_body is not None:
            kw["json"] = req.json_body
        elif req.data is not None:
            kw["data"] = req.data
        try:
            r = self._session.request(req.method.upper(), req.url, headers=req.headers, **kw)
        except Exception as e:  # noqa: BLE001
            raise FetchError(f"requests: {type(e).__name__}: {e}") from e

        return self._finish(
            req,
            status=r.status_code,
            headers=dict(r.headers),
            body=r.content,
            t0=t0,
            encoding=r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else None,
            final_url=str(r.url),
        )

    def close(self) -> None:
        with self._all_lock:
            for s in self._all:
                try:
                    s.close()
                except Exception:
                    pass
            self._all.clear()
        super().close()


def _supported_encodings() -> str:
    enc = ["gzip", "deflate"]
    try:
        import brotli  # noqa: F401
        enc.append("br")
    except ImportError:
        pass
    try:
        import zstandard  # noqa: F401
        enc.append("zstd")
    except ImportError:
        pass
    return ", ".join(enc)

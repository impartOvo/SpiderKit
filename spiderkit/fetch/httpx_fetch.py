"""httpx 抓取器。

同时提供同步接口（给引擎的线程池用）和原生 async 接口（给纯异步 Spider 用）。
httpx 支持 HTTP/2，对部分只认 h2 的站点比 requests 强一档。

线程约定：`httpx.Client` 官方声明可跨线程共享（内部有锁），但连接池状态
在并发下仍会增加出错面，这里与 requests 保持一致做线程隔离。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from ..core.models import Request, Response
from .base import BaseFetcher, FetchError


class HttpxFetcher(BaseFetcher):
    name = "httpx"
    strength = 30

    def __init__(self, settings: Any = None) -> None:
        super().__init__(settings)
        import httpx
        self._httpx = httpx
        # `http2=True` 需要 h2 包。缺了它 httpx 会在**建 client 时**抛 ImportError，
        # 放在懒初始化里就会变成"每个请求都静默失败一次再降级"。
        # 这里启动阶段就判定，并立刻建一个 client 做 fail-fast 检查。
        try:
            import h2  # noqa: F401
            self._http2 = True
        except ImportError:
            self._http2 = False
        self._local = threading.local()
        self._all: list[Any] = []
        self._all_lock = threading.Lock()
        # httpx 的 verify 是 **Client 构造参数**，不是 request() 的参数。
        self._verify = bool(getattr(getattr(settings, "fetch", None), "verify_ssl", True))
        self._client  # 立即构建，问题在这里暴露给 build_chain

    @classmethod
    def available(cls) -> bool:
        try:
            import httpx  # noqa: F401
            return True
        except ImportError:
            return False

    @property
    def _client(self):
        c = getattr(self._local, "client", None)
        if c is None:
            c = self._httpx.Client(
                http2=self._http2,
                follow_redirects=True,
                verify=self._verify,
                headers={"Accept-Encoding": _supported_encodings()},
                limits=self._httpx.Limits(max_connections=100, max_keepalive_connections=20),
            )
            self._local.client = c
            with self._all_lock:
                self._all.append(c)
        return c

    def fetch(self, req: Request, *, timeout: float = 20.0,
              proxy: str | None = None, verify_ssl: bool = True) -> Response:
        t0 = time.perf_counter()
        kw: dict[str, Any] = {"timeout": timeout}
        if proxy:
            kw["proxy"] = proxy
        if req.json_body is not None:
            kw["json"] = req.json_body
        elif req.data is not None:
            kw["data"] = req.data
        try:
            r = self._client.request(req.method.upper(), req.url, headers=req.headers, **kw)
        except Exception as e:  # noqa: BLE001
            raise FetchError(f"httpx: {type(e).__name__}: {e}") from e

        enc = None
        if "charset=" in r.headers.get("content-type", "").lower():
            enc = r.encoding
        return self._finish(
            req, status=r.status_code, headers=dict(r.headers),
            body=r.content, t0=t0, encoding=enc, final_url=str(r.url),
        )

    # 原生异步路径：纯 async 场景直接 await，不占线程
    async def afetch(self, req: Request, *, timeout: float = 20.0,
                     proxy: str | None = None, verify_ssl: bool = True) -> Response:
        t0 = time.perf_counter()
        kw: dict[str, Any] = {"timeout": timeout}
        if proxy:
            kw["proxy"] = proxy
        if req.json_body is not None:
            kw["json"] = req.json_body
        elif req.data is not None:
            kw["data"] = req.data
        async with self._httpx.AsyncClient(http2=self._http2, follow_redirects=True,
                                           verify=self._verify) as c:
            r = await c.request(req.method.upper(), req.url, headers=req.headers, **kw)
        return self._finish(req, status=r.status_code, headers=dict(r.headers),
                            body=r.content, t0=t0, final_url=str(r.url))

    def close(self) -> None:
        with self._all_lock:
            for c in self._all:
                try:
                    c.close()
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

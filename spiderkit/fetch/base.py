"""Fetcher 抽象层。

每个 fetcher 只做一件事：把 Request 变成 Response。
不认识 Spider，不做调度，不做解析 —— 这样才能随手换实现（同一份 Spider
在 requests / httpx / urllib 上跑，结果应该一样）。
"""
from __future__ import annotations

import time
from typing import Any

from ..core.models import Request, Response


class FetchError(Exception):
    """网络层失败，可重试。"""


class BlockedError(FetchError):
    """被反爬拦下（403 / 429 / JS challenge / 验证码页）。

    引擎收到这个异常会做两件事：
      1) 同一个请求升级到下一档 fetcher（普通 HTTP -> 指纹伪装 -> 真浏览器）
      2) 若已在最高档，计入失败并记录该域名
    """


class BaseFetcher:
    name = "base"
    # 是否是浏览器类（引擎里决定并发额度）
    is_browser = False
    # 该类 fetcher 能打的强度，仅用于日志展示
    strength = 0

    @classmethod
    def available(cls) -> bool:
        return True

    def __init__(self, settings: Any = None) -> None:
        self.settings = settings
        self._closed = False

    # ---- 子类实现

    def fetch(self, req: Request, *, timeout: float = 20.0,
              proxy: str | None = None, verify_ssl: bool = True) -> Response:
        raise NotImplementedError

    # ---- 公共工具

    def _finish(self, req: Request, *, status: int, headers: dict[str, str],
                body: bytes, t0: float, encoding: str | None = None,
                final_url: str | None = None) -> Response:
        """收尾。

        `final_url` 是重定向之后的真实地址。缺了它，`response.follow()` 和
        `urljoin` 会基于原始请求 URL 拼链接，重定向站点上全是错链。
        """
        return Response(
            url=final_url or req.url,
            status=status,
            headers=headers,
            body=body,
            request=req,
            elapsed=round(time.perf_counter() - t0, 3),
            fetcher=self.name,
            encoding=encoding,
        )

    def close(self) -> None:
        self._closed = True

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name}>"


# ---------------------------------------------------------------- 拦截判定
# 分成 hard / soft 两级：
#   hard = 明确的访问限制，停止处理当前请求
#   soft = 可能是限制，也可能是普通响应
# 旧版把 401/405/406 也算拦截，结果一个"方法不对"的请求会被升级到浏览器；
# 旧版只扫 len(body) < 4096，大体积挑战页会漏判。

HARD_STATUS = {403, 429, 503}
HARD_HEADERS = ("cf-mitigated", "x-datadome-cid", "x-datadome")
HARD_BODY = (
    b"cf-browser-verification", b"cf-chl", b"/cdn-cgi/challenge",
    b"px-captcha", b"datadome", b"just a moment", b"attention required",
    b"enable javascript and cookies",
)
SOFT_BODY = (
    b"captcha", b"are you a robot", b"unusual traffic", b"access denied",
    b"ddos protection", b"rate limit",
    b"\xe8\xae\xbf\xe9\x97\xae\xe8\xbf\x87\xe4\xba\x8e\xe9\xa2\x91\xe7\xb9\x81",  # 访问过于频繁
    b"\xe9\xaa\x8c\xe8\xaf\x81\xe7\xa0\x81",                                       # 验证码
)

_SCAN_WINDOW = 65536


def block_level(status: int, headers: dict[str, str], body: bytes) -> str:
    """返回 'hard' / 'soft' / 'ok'。"""
    low_headers = {k.lower(): (v or "").lower() for k, v in headers.items()}
    if any(k in low_headers for k in HARD_HEADERS):
        return "hard"
    if "cloudflare" in low_headers.get("server", "") and status in HARD_STATUS:
        return "hard"

    head = body[:_SCAN_WINDOW].lower()
    if any(s in head for s in HARD_BODY):
        return "hard"
    if status in HARD_STATUS:
        return "soft"
    if any(s in head for s in SOFT_BODY):
        return "soft"
    return "ok"


def looks_blocked(status: int, headers: dict[str, str], body: bytes) -> bool:
    """兼容旧接口，只有明确的访问限制返回真。"""
    return block_level(status, headers, body) == "hard"

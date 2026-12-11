"""配置加载：TOML > 环境变量 > 代码默认值。

优先级：settings.toml 里的值 > 环境变量 > 内置默认。
不引入 pydantic，保持零依赖。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, fields
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    tomllib = None  # type: ignore


@dataclass
class FetchCfg:
    chain: list[str] = field(default_factory=lambda: ["httpx", "requests", "stdlib"])
    browser: str = "off"
    verify_ssl: bool = True


@dataclass
class EngineCfg:
    concurrency: int = 8
    per_domain_delay: float = 1.0
    per_domain_override: dict[str, float] = field(default_factory=dict)
    jitter: float = 0.3
    timeout: float = 20.0
    retry: int = 2
    retry_backoff: float = 1.5
    max_depth: int = 3
    max_urls: int = 0               # 0 = 不限
    respect_robots: bool = False
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"


@dataclass
class ProxyCfg:
    enable: bool = False
    pool: list[str] = field(default_factory=list)
    mode: str = "per_request"       # per_request | per_domain | sticky


@dataclass
class DedupCfg:
    backend: str = "sqlite"         # memory | sqlite | redis
    path: str = "data/dedup.db"


@dataclass
class OutputCfg:
    pipeline: str = "jsonl"         # jsonl | csv | sqlite | stdout | multi
    dir: str = "data/out"
    database: str = "data/items.db"
    flush_every: int = 100


@dataclass
class Settings:
    fetch: FetchCfg = field(default_factory=FetchCfg)
    engine: EngineCfg = field(default_factory=EngineCfg)
    proxy: ProxyCfg = field(default_factory=ProxyCfg)
    dedup: DedupCfg = field(default_factory=DedupCfg)
    output: OutputCfg = field(default_factory=OutputCfg)
    log_level: str = "INFO"

    # ---------------------------------------------------------- 加载

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Settings":
        raw: dict[str, Any] = {}
        if path and os.path.isfile(path):
            raw = _read_toml(str(path))
        s = cls()
        s._apply(raw)
        s._apply_env()
        return s

    def _apply(self, raw: dict[str, Any]) -> None:
        for name in ("fetch", "engine", "proxy", "dedup", "output"):
            section = raw.get(name)
            if not isinstance(section, dict):
                continue
            target = getattr(self, name)
            valid = {f.name for f in fields(target)}
            for k, v in section.items():
                if k in valid:
                    setattr(target, k, v)
        if "log_level" in raw:
            self.log_level = str(raw["log_level"])

    def _apply_env(self) -> None:
        env = os.environ
        if v := env.get("SPIDERKIT_CONCURRENCY"):
            self.engine.concurrency = int(v)
        if v := env.get("SPIDERKIT_DELAY"):
            self.engine.per_domain_delay = float(v)
        if v := env.get("SPIDERKIT_PROXY"):
            self.proxy.pool = [p.strip() for p in v.split(",") if p.strip()]
            self.proxy.enable = bool(self.proxy.pool)
        if v := env.get("SPIDERKIT_USER_AGENT"):
            self.engine.user_agent = v
        if v := env.get("SPIDERKIT_LOG_LEVEL"):
            self.log_level = v.upper()

    # ---------------------------------------------------------- 展示

    def describe(self) -> str:
        return (
            f"concurrency={self.engine.concurrency} "
            f"delay={self.engine.per_domain_delay}s "
            f"timeout={self.engine.timeout}s retry={self.engine.retry} "
            f"chain={' > '.join(self.fetch.chain)} "
            f"browser={self.fetch.browser} "
            f"proxy={'on(' + str(len(self.proxy.pool)) + ')' if self.proxy.enable else 'off'} "
            f"dedup={self.dedup.backend} output={self.output.pipeline}"
        )


def _read_toml(path: str) -> dict[str, Any]:
    if tomllib is not None:
        with open(path, "rb") as f:
            return tomllib.load(f)
    return {}  # pragma: no cover

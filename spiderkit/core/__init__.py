"""core 子包：数据结构、配置、调度支撑件。"""
from .capability import has, probe, report, tier
from .dedup import SqliteDedup, MemoryDedup, build_dedup
from .models import Item, Request, Response, ensure_item, ensure_request, normalize_url
from .pipeline import build_pipeline
from .ratelimit import DomainRateLimiter, ProxyPool
from .settings import Settings
from .spider import Spider

__all__ = [
    "Item", "Request", "Response", "normalize_url", "ensure_item", "ensure_request",
    "Spider", "Settings", "build_dedup", "build_pipeline",
    "SqliteDedup", "MemoryDedup", "DomainRateLimiter", "ProxyPool",
    "probe", "tier", "report", "has",
]

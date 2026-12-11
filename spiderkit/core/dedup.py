"""请求去重与进度。SQLite 保存待处理请求，其他后端沿用指纹去重。"""
from __future__ import annotations

import os
import sqlite3
import threading
from uuid import uuid4

from .models import Request
from .request_storage import FrontierError, decode_request, encode_request

_SCHEMA = """
CREATE TABLE IF NOT EXISTS frontier (
    ns TEXT NOT NULL, fp TEXT NOT NULL,
    ts INTEGER DEFAULT (strftime('%s','now')),
    PRIMARY KEY (ns, fp)
);
CREATE TABLE IF NOT EXISTS done (
    ns TEXT NOT NULL, fp TEXT NOT NULL,
    ts INTEGER DEFAULT (strftime('%s','now')),
    PRIMARY KEY (ns, fp)
);
CREATE INDEX IF NOT EXISTS idx_frontier_ts ON frontier(ts);
CREATE TABLE IF NOT EXISTS frontier_request (
    sequence INTEGER PRIMARY KEY,
    ns TEXT NOT NULL,
    fp TEXT NOT NULL,
    priority INTEGER NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (ns, fp)
);
"""

_LEGACY_UNFINISHED = """
FROM frontier f
WHERE NOT EXISTS (SELECT 1 FROM done d WHERE d.ns = f.ns AND d.fp = f.fp)
"""

_SCHEDULED_UNFINISHED = """
FROM frontier_request r
WHERE r.ns = ?
AND NOT EXISTS (SELECT 1 FROM done d WHERE d.ns = r.ns AND d.fp = r.fp)
"""


def _key(fp: str, ns: str) -> str:
    return f"{ns}:{fp}" if ns else fp


class MemoryDedup:
    """最轻量，重启即失效。适合一次性任务。"""

    backend = "memory"

    def __init__(self, path: str | None = None, **_: object) -> None:
        self._accepted: set[str] = set()
        self._done: set[str] = set()
        self._lock = threading.Lock()

    def seen(self, fp: str, ns: str = "") -> bool:
        k = _key(fp, ns)
        with self._lock:
            if k in self._accepted:
                return True
            self._accepted.add(k)
            return False

    def seen_request(self, req: Request, ns: str = "") -> bool:
        return False if req.dont_filter else self.seen(req.fingerprint(), ns)

    def mark_done(self, fp: str, ns: str = "") -> None:
        k = _key(fp, ns)
        with self._lock:
            self._done.add(k)

    def count(self) -> int:
        return len(self._done)

    def close(self) -> None:
        pass


class SqliteDedup:
    """SQLite 队列按 Spider 名隔离。一个数据库由一个爬虫进程负责调度。"""

    backend = "sqlite"

    def __init__(self, path: str = "data/dedup.db", **_: object) -> None:
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
        except sqlite3.Error:
            self._conn.close()
            raise
        self._legacy_seen: set[tuple[str, str]] = set()
        self._closed = False
        self._done_count = 0

    def _known(self, ns: str, fp: str, *, include_legacy: bool) -> bool:
        tables = ("done", "frontier_request", "frontier") if include_legacy else (
            "done", "frontier_request"
        )
        return any(
            self._conn.execute(
                f"SELECT 1 FROM {table} WHERE ns = ? AND fp = ?", (ns, fp)
            ).fetchone()
            for table in tables
        )

    def seen(self, fp: str, ns: str = "") -> bool:
        """兼容只登记指纹的调用者。原始指纹可重新提交，历史行仍留在库中。"""
        key = (ns, fp)
        with self._lock:
            if key in self._legacy_seen or self._known(ns, fp, include_legacy=False):
                return True
            with self._conn:
                self._conn.execute("INSERT OR IGNORE INTO frontier(ns, fp) VALUES (?, ?)", key)
            self._legacy_seen.add(key)
            return False

    def seen_request(self, req: Request, ns: str = "") -> bool:
        return False if req.dont_filter else self.add_request(req, ns) is None

    def add_request(self, req: Request, ns: str) -> str | None:
        try:
            fp = f"unfiltered:{uuid4().hex}" if req.dont_filter else req.fingerprint()
        except (TypeError, ValueError, RecursionError) as exc:
            raise FrontierError("frontier 请求无法计算指纹") from exc
        try:
            with self._lock, self._conn:
                if not req.dont_filter and self._known(ns, fp, include_legacy=True):
                    return None
                payload = encode_request(req)
                if type(req.priority) is not int:
                    raise FrontierError("frontier 优先级必须是整数")
                self._conn.execute(
                    "INSERT INTO frontier_request(ns, fp, priority, payload) VALUES (?, ?, ?, ?)",
                    (ns, fp, req.priority, payload),
                )
        except (sqlite3.Error, OverflowError) as exc:
            raise FrontierError("SQLite frontier 无法提交请求") from exc
        return fp

    def scheduled_count(self, ns: str) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM frontier_request WHERE ns = ?", (ns,)
            ).fetchone()[0]

    def earliest_request(self, ns: str) -> Request | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM frontier_request WHERE ns = ? ORDER BY sequence LIMIT 1",
                (ns,),
            ).fetchone()
        return decode_request(row[0]) if row else None

    def pending_requests(self, ns: str) -> list[tuple[str, Request]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.fp, r.payload " + _SCHEDULED_UNFINISHED + " ORDER BY r.priority, r.sequence",
                (ns,),
            ).fetchall()
        return [(fp, decode_request(payload)) for fp, payload in rows]

    @property
    def recovered(self) -> int:
        """旧指纹 API 的兼容计数，表示无载荷的遗留未完成记录数。"""
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) " + _LEGACY_UNFINISHED).fetchone()[0]

    def legacy_pending_count(self, ns: str) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) " + _LEGACY_UNFINISHED + " AND f.ns = ?", (ns,)
            ).fetchone()[0]

    def mark_done(self, fp: str, ns: str = "") -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute("INSERT OR IGNORE INTO done(ns, fp) VALUES (?, ?)", (ns, fp))
        except sqlite3.Error as exc:
            raise FrontierError("SQLite frontier 无法确认请求完成") from exc

    def count(self) -> int:
        with self._lock:
            if self._closed:
                return self._done_count
            return self._conn.execute("SELECT COUNT(*) FROM done").fetchone()[0]

    def pending(self) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM frontier_request r WHERE NOT EXISTS ("
                "SELECT 1 FROM done d WHERE d.ns = r.ns AND d.fp = r.fp)"
            ).fetchone()[0]

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._done_count = self._conn.execute("SELECT COUNT(*) FROM done").fetchone()[0]
            finally:
                self._conn.close()
                self._closed = True


class RedisDedup:
    """分布式去重：多机共享一套集合。需要 redis 包 + 一个 Redis 实例。"""

    backend = "redis"

    def __init__(self, path: str = "dedup", **kw: object) -> None:
        import redis
        self.key_a = f"spiderkit:frontier:{path}"
        self.key_d = f"spiderkit:done:{path}"
        url = kw.get("url") or os.environ.get("REDIS_URL") or "redis://127.0.0.1:6379/0"
        self._r = redis.Redis.from_url(str(url), decode_responses=True)

    def seen(self, fp: str, ns: str = "") -> bool:
        return self._r.sadd(self.key_a, _key(fp, ns)) == 0

    def seen_request(self, req: Request, ns: str = "") -> bool:
        return False if req.dont_filter else self.seen(req.fingerprint(), ns)

    def mark_done(self, fp: str, ns: str = "") -> None:
        self._r.sadd(self.key_d, _key(fp, ns))

    def count(self) -> int:
        return int(self._r.scard(self.key_d))

    def pending(self) -> int:
        return max(0, int(self._r.scard(self.key_a)) - int(self._r.scard(self.key_d)))

    def close(self) -> None:
        try:
            self._r.close()
        except Exception:
            pass


_BACKENDS = {
    "memory": MemoryDedup,
    "sqlite": SqliteDedup,
    "redis": RedisDedup,
}


def build_dedup(backend: str = "sqlite", path: str = "data/dedup.db", **kw: object):
    """工厂：配置里写了 redis 但环境没有，自动退回 sqlite。"""
    cls = _BACKENDS.get(backend, SqliteDedup)
    try:
        return cls(path=path, **kw)
    except Exception:
        if cls is SqliteDedup:
            raise
        return SqliteDedup(path=path)

"""输出管道：Item 落地。支持多管道串联（比如同时写 jsonl + sqlite）。"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import threading
from typing import Any, Iterable, Literal

from .models import Item


class Pipeline:
    name = "base"

    def open(self) -> None: ...
    def process_item(self, item: Item) -> Item | Literal[False] | None: return item

    def flush(self) -> None:
        """确认待写入数据。批量缓冲的自定义输出应在此提交并传播错误。"""

    def close(self) -> None: ...


class StdoutPipeline(Pipeline):
    name = "stdout"

    def __init__(self, settings: Any = None) -> None:
        self._lock = threading.Lock()

    def process_item(self, item: Item) -> Item:
        with self._lock:
            print(json.dumps(item.data, ensure_ascii=False), flush=True)
        return item


class JsonlPipeline(Pipeline):
    """一行一条 JSON。最适合后续丢给 pandas / duckdb 处理。"""

    name = "jsonl"

    def __init__(self, settings: Any = None, path: str | None = None) -> None:
        out_dir = getattr(getattr(settings, "output", None), "dir", "data/out")
        self.path = path or os.path.join(out_dir, "items.jsonl")
        self._fh = None
        self._lock = threading.Lock()
        self._n = 0

    def open(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".", exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8", newline="\n")

    def process_item(self, item: Item) -> Item:
        line = json.dumps(item.data, ensure_ascii=False, default=str)
        with self._lock:
            self._fh.write(line + "\n")
            self._n += 1
            if self._n % 200 == 0:
                self._fh.flush()
        return item

    def flush(self) -> None:
        with self._lock:
            self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()

    @property
    def count(self) -> int:
        return self._n


class CsvPipeline(Pipeline):
    """CSV 输出。

    列在文件里是固定的，中途追加列会让旧行缺字段、新行多字段。
    旧版直接在文件中间再写一次表头，结果是一个文件里两个表头。
    现在改为：出现新字段就**换一个新文件**（旧的保持原样），并打日志。
    """

    name = "csv"

    def __init__(self, settings: Any = None, path: str | None = None) -> None:
        out_dir = getattr(getattr(settings, "output", None), "dir", "data/out")
        self.path = path or os.path.join(out_dir, "items.csv")
        self._base_path = self.path
        self._fh = None
        self._writer = None
        self._fields: list[str] = []
        self._lock = threading.Lock()
        self._seq = 0

    def open(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".", exist_ok=True)
        new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        self._fh = open(self.path, "a", encoding="utf-8-sig", newline="")
        if not new:
            with open(self.path, encoding="utf-8-sig", newline="") as f:
                head = next(csv.reader(f), [])
                self._fields = [h for h in head if h]
        self._writer = csv.DictWriter(self._fh, fieldnames=self._fields, extrasaction="ignore")
        if new and self._fields:
            self._writer.writeheader()

    def _rotate(self, fields: list[str]) -> None:
        """换文件而不是改表头。"""
        self._seq += 1
        if self._fh:
            self._fh.close()
        root, ext = os.path.splitext(self._base_path)
        self.path = f"{root}.{self._seq}{ext}"
        self._fields = fields
        self._fh = open(self.path, "w", encoding="utf-8-sig", newline="")
        self._writer = csv.DictWriter(self._fh, fieldnames=self._fields, extrasaction="ignore")
        self._writer.writeheader()

    def process_item(self, item: Item) -> Item:
        with self._lock:
            new_fields = [k for k in item.data if k not in self._fields]
            if new_fields:
                # 第一条就建表头；之后出现新字段才换文件
                if not self._fields:
                    self._fields = list(item.data)
                    self._writer = csv.DictWriter(
                        self._fh, fieldnames=self._fields, extrasaction="ignore")
                    self._writer.writeheader()
                else:
                    self._rotate(list(self._fields) + new_fields)
            self._writer.writerow({k: _flat(v) for k, v in item.data.items()})
        return item

    def flush(self) -> None:
        with self._lock:
            self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()


class SqlitePipeline(Pipeline):
    """单表 kv 存储：fields 为 JSON 列，核心字段另外拉平做索引列。"""

    name = "sqlite"
    INDEX_KEYS = ("url", "title", "price")

    def __init__(self, settings: Any = None, path: str | None = None) -> None:
        self.path = path or getattr(getattr(settings, "output", None), "database", "data/items.db")
        # 旧版只在 close() 里 commit：进程被 kill 时这一轮全丢，
        # 而 settings.output.flush_every 根本没被读过。
        self.flush_every = max(1, int(getattr(
            getattr(settings, "output", None), "flush_every", 100) or 100))
        self._lock = threading.Lock()
        self._conn = None
        self._n = 0

    def open(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".", exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        cols = ", ".join(f"{k} TEXT" for k in self.INDEX_KEYS)
        self._conn.execute(
            f"""CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    spider TEXT, ts INTEGER DEFAULT (strftime('%s','now')),
                    {cols}, fields TEXT)"""
        )
        self._conn.commit()

    def process_item(self, item: Item) -> Item:
        with self._lock:
            vals = [str(item.data.get(k, "")) for k in self.INDEX_KEYS]
            cols = ["spider", *self.INDEX_KEYS, "fields"]
            self._conn.execute(
                f"INSERT INTO items ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                (item.spider, *vals, json.dumps(item.data, ensure_ascii=False, default=str)),
            )
            self._n += 1
            if self._n % self.flush_every == 0:
                self._conn.commit()
        return item

    def flush(self) -> None:
        with self._lock:
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.commit()
                finally:
                    self._conn.close()
                    self._conn = None


class MultiPipeline(Pipeline):
    """逐个执行所有输出，随后向调用方报告失败。

    已写入的输出不会回滚。重跑失败请求时，这些输出可能出现重复记录。
    """

    name = "multi"

    def __init__(self, pipes: Iterable[Pipeline], logger=None) -> None:
        self.pipes = list(pipes)
        self.errors: dict[str, int] = {}
        self._log = logger
        self._warned: set[str] = set()

    def open(self) -> None:
        self._run_all("open")

    def process_item(self, item: Item) -> Item:
        self._run_all("process_item", item)
        return item

    def flush(self) -> None:
        self._run_all("flush")

    def close(self) -> None:
        try:
            self._run_all("close")
        finally:
            if self.errors and self._log:
                self._log.warning("pipeline 部分失败: %s", self.errors)

    def _run_all(self, operation: str, *args: Any) -> None:
        failures: list[Exception] = []
        for pipe in self.pipes:
            try:
                if operation == "flush" and not hasattr(pipe, "flush"):
                    continue  # 兼容未实现可选 flush 的旧输出
                result = getattr(pipe, operation)(*args)
                if operation == "process_item" and result is False:
                    raise RuntimeError("输出端拒绝写入条目")
            except Exception as exc:
                self._note(pipe, exc)
                failures.append(exc)
        if failures:
            raise ExceptionGroup(f"pipeline {operation} failed", failures)

    def _note(self, pipe: Pipeline, exc: Exception) -> None:
        name = getattr(pipe, "name", type(pipe).__name__)
        self.errors[name] = self.errors.get(name, 0) + 1
        key = f"{name}:{type(exc).__name__}"
        if self._log and key not in self._warned:
            self._warned.add(key)
            self._log.warning("pipeline %s 出错（后续同类不再重复）: %s", name, exc)


_PIPES = {
    "stdout": StdoutPipeline,
    "jsonl": JsonlPipeline,
    "csv": CsvPipeline,
    "sqlite": SqlitePipeline,
}


def build_pipeline(settings: Any, logger=None) -> Pipeline:
    spec = str(getattr(settings.output, "pipeline", "jsonl")).strip()
    names = [s.strip() for s in spec.split("+") if s.strip()]
    pipes: list[Pipeline] = []
    for n in names:
        cls = _PIPES.get(n)
        if cls:
            pipes.append(cls(settings))
    if not pipes:
        pipes.append(JsonlPipeline(settings))
    if len(pipes) == 1:
        return pipes[0]
    return MultiPipeline(pipes, logger=logger)


def _flat(v: Any) -> Any:
    if isinstance(v, (list, dict, tuple, set)):
        return json.dumps(list(v) if isinstance(v, set) else v, ensure_ascii=False, default=str)
    return v

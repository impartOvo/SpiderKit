"""探测本机可用的 HTTP、解析和渲染组件。"""
from __future__ import annotations

import importlib
import importlib.util
import platform
import shutil
import sys
from typing import Any

# 名字 -> (import 目标, 人类可读说明)
_SPECS: dict[str, tuple[str, str]] = {
    # HTTP 层
    "requests":   ("requests",            "同步 HTTP 基础层"),
    "httpx":      ("httpx",               "同步/异步 HTTP"),
    "aiohttp":    ("aiohttp",             "纯异步 HTTP"),
    "pycurl":     ("pycurl",              "libcurl 绑定"),
    # 解析层
    "lxml":       ("lxml",                "HTML/XML 解析"),
    "bs4":        ("bs4",                 "BeautifulSoup 容错解析"),
    "selectolax": ("selectolax",          "极速 C 解析 ★"),
    "parsel":     ("parsel",              "Scrapy 同款选择器"),
    "trafilatura": ("trafilatura",        "正文抽取 ★"),
    "readability": ("readability",        "readability-lxml 正文抽取"),
    "jmespath":   ("jmespath",            "JSON 查询"),
    # 浏览器层
    "playwright": ("playwright",          "CDP 浏览器自动化 ★"),
    "nodriver":   ("nodriver",            "不依赖 webdriver 的 Chrome 控制"),
    "DrissionPage": ("DrissionPage",      "国产双模浏览器控制"),
    "selenium":   ("selenium",            "老牌 WebDriver"),
    "pyppeteer":  ("pyppeteer",           "Puppeteer 的 Python 移植"),
    # 支撑
    "charset_normalizer": ("charset_normalizer", "编码猜测"),
    "tenacity":   ("tenacity",            "重试策略"),
    "orjson":     ("orjson",              "高速 JSON"),
    "msgpack":    ("msgpack",             "二进制序列化"),
    "redis":      ("redis",               "分布式队列/去重"),
    "pymongo":    ("pymongo",             "Mongo 落库"),
    "sqlalchemy": ("sqlalchemy",          "ORM 落库"),
    "pandas":     ("pandas",              "数据处理"),
    "brotli":     ("brotli",              "br 压缩解码"),
    "zstandard":  ("zstandard",           "zstd 压缩解码"),
}

# 外部可执行文件
_EXES = {
    "chrome": [
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
        r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
    ],
    "edge": [
        r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
        r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
    ],
    "firefox": [r"%PROGRAMFILES%\Mozilla Firefox\firefox.exe"],
}

_cache: dict[str, Any] | None = None


def _find_exe(paths: list[str]) -> str | None:
    import os
    for p in paths:
        expanded = os.path.expandvars(p)
        if os.path.isfile(expanded):
            return expanded
    return None


def probe(refresh: bool = False) -> dict[str, Any]:
    """探测一次并缓存。"""
    global _cache
    if _cache is not None and not refresh:
        return _cache

    mods: dict[str, dict[str, Any]] = {}
    for key, (target, desc) in _SPECS.items():
        try:
            spec = importlib.util.find_spec(target)
            present = spec is not None
        except (ImportError, ValueError, ModuleNotFoundError):
            present = False
        ver = ""
        if present:
            try:
                m = importlib.import_module(target)
                ver = str(getattr(m, "__version__", "") or "")
            except Exception:
                ver = "?"
        mods[key] = {"ok": present, "version": ver, "desc": desc}

    browsers = {name: _find_exe(paths) for name, paths in _EXES.items()}
    # playwright 自带内核
    import os
    pw_root = os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright")
    pw_bundled = False
    if os.path.isdir(pw_root):
        try:
            pw_bundled = any(
                os.path.isdir(os.path.join(pw_root, d)) and d.startswith("chromium")
                for d in os.listdir(pw_root)
            )
        except OSError:
            pw_bundled = False

    _cache = {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": f"{platform.system()} {platform.release()}",
        "modules": mods,
        "browsers": browsers,
        "playwright_browsers": pw_bundled,
        "playwright_cache": pw_root,
    }
    return _cache


def has(name: str) -> bool:
    return bool(probe()["modules"].get(name, {}).get("ok"))


def tier() -> dict[str, str]:
    """汇总常用运行组件。"""
    p = probe()
    m = p["modules"]

    if m["playwright"]["ok"] and p["browsers"]["edge"]:
        browser = "Playwright + Microsoft Edge"
    elif m["playwright"]["ok"]:
        browser = "Playwright 已安装，未发现 Microsoft Edge"
    else:
        browser = "未安装 Playwright"

    http = "HTTPX / Requests" if m["httpx"]["ok"] or m["requests"]["ok"] else "标准库 urllib"

    if m["selectolax"]["ok"]:
        parser = "selectolax + lxml"
    elif m["lxml"]["ok"]:
        parser = "lxml"
    elif m["bs4"]["ok"]:
        parser = "bs4"
    else:
        parser = "标准库 html.parser"

    return {"http": http, "browser": browser, "parser": parser}


def report(stream=None) -> None:
    p = probe()
    t = tier()
    out = stream or sys.stdout
    print("=" * 66, file=out)
    print(f"Python {p['python']}  ({p['platform']})", file=out)
    print(f"  {p['executable']}", file=out)
    print("-" * 66, file=out)

    groups = {
        "HTTP": ["requests", "httpx", "aiohttp", "pycurl"],
        "解析": ["lxml", "bs4", "selectolax", "parsel", "trafilatura", "readability", "jmespath"],
        "浏览器": ["playwright", "nodriver", "DrissionPage",
                   "selenium", "pyppeteer"],
        "支撑": ["charset_normalizer", "tenacity", "orjson", "msgpack",
                 "redis", "pymongo", "sqlalchemy", "pandas", "brotli", "zstandard"],
    }
    for g, keys in groups.items():
        on = [f"{k}({p['modules'][k]['version']})" for k in keys if p["modules"][k]["ok"]]
        off = [k for k in keys if not p["modules"][k]["ok"]]
        print(f"[{g}]", file=out)
        print(f"  已装: {', '.join(on) if on else '（无）'}", file=out)
        print(f"  缺失: {', '.join(off) if off else '（无）'}", file=out)

    print("-" * 66, file=out)
    for k, v in p["browsers"].items():
        print(f"  浏览器 {k:<8} {v or '未找到'}", file=out)
    print(f"  playwright 内核 {p['playwright_cache']} -> "
          f"{'已下载' if p['playwright_browsers'] else '未下载'}", file=out)
    print("-" * 66, file=out)
    print(f"  实际战斗力   HTTP: {t['http']}", file=out)
    print(f"               浏览器: {t['browser']}", file=out)
    print(f"               解析: {t['parser']}", file=out)
    print("=" * 66, file=out)

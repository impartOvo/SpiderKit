"""统一日志。控制台彩色 + 可选文件滚动。"""
from __future__ import annotations

import logging
import os
import sys

_LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO,
           "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}

_COLORS = {
    "DEBUG": "\033[38;5;245m", "INFO": "\033[38;5;39m",
    "WARNING": "\033[38;5;214m", "ERROR": "\033[38;5;203m",
    "CRITICAL": "\033[48;5;203m\033[38;5;231m",
}
_RESET = "\033[0m"
_SUPPORT_COLOR = sys.platform != "win32" or os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM")


class _Fmt(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%H:%M:%S")
        lvl = record.levelname
        if _SUPPORT_COLOR:
            color = _COLORS.get(lvl, "")
            head = f"\033[38;5;240m{ts}\033[0m {color}{lvl:<7}{_RESET}"
        else:
            head = f"{ts} {lvl:<7}"
        msg = record.getMessage()
        if record.exc_info:
            msg = msg + "\n" + self.formatException(record.exc_info)
        return f"{head} {msg}"


_configured: dict[str, logging.Logger] = {}


def get_logger(name: str = "spiderkit", level: str = "INFO",
               logfile: str | None = None, *, stream=None) -> logging.Logger:
    key = f"{name}:{level}:{logfile}:{id(stream)}"
    if key in _configured:
        return _configured[key]

    log = logging.getLogger(name)
    log.setLevel(_LEVELS.get(level.upper(), logging.INFO))
    log.propagate = False
    log.handlers.clear()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

    sh = logging.StreamHandler(sys.stdout if stream is None else stream)
    sh.setFormatter(_Fmt())
    log.addHandler(sh)

    if logfile:
        os.makedirs(os.path.dirname(os.path.abspath(logfile)) or ".", exist_ok=True)
        fh = logging.FileHandler(logfile, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)

    _configured[key] = log
    return log

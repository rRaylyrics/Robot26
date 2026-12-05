#!/usr/bin/env python3
"""平台结构化日志（2026-09-15 生产站点 事故后建立）。

现场问题：平台 315,015 行 stdout 日志没有时间戳/级别/请求号，混在 docker
json-file（200MB×3）里，关键时段（12:38 内存耗尽、15:11 Chrome SIGTRAP）想按
时间检索却无从下手；容器被压死时日志跟着整段丢。本模块给平台一条独立、有界、
可检索的日志面：

* 按天落 <log_dir>/platform.log，保留 N 天，单文件超限再轮转；
* 每行带时间、级别、组件、pid/tid、request_id、task_id；
* request_id 由 HTTP 层从 X-Request-Id 注入（页面 uiJournal 的 id 同源），
  两端可按 id 对账——直接回答「按钮到底有没有到后台」；
* 顺带装 sys.excepthook / threading.excepthook，未捕获异常也落文件；
* 全部 best-effort：磁盘满/权限不足只降级为 stdout，绝不影响控制面。

默认目录 /data/cerebellum/logs（容器内共享卷，换容器不丢）；
CEREBELLUM_LOG_DIR=0 可完全关闭，CEREBELLUM_LOG_LEVEL 默认 INFO。
"""
from __future__ import annotations

import contextvars
import logging
import os

from data_sources.data_root import data_path
import sys
import threading
from logging.handlers import TimedRotatingFileHandler

DEFAULT_DIR = data_path("logs")
DEFAULT_LEVEL = "INFO"
DEFAULT_RETAIN_DAYS = 7
DEFAULT_MAX_BYTES = 128 * 1024 * 1024

_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "xr_request_id", default="-")
_task_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "xr_task_id", default="-")

_FORMAT = ("%(asctime)s | %(levelname)-7s | %(name)s | "
           "pid=%(process)d tid=%(thread)d | req=%(request_id)s "
           "task=%(task_id)s | %(message)s")
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_configured = False
_lock = threading.Lock()
_log_path: str | None = None


class _ContextFilter(logging.Filter):
    """把 contextvar 里的 request_id/task_id 贴到每条记录上。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id.get()
        record.task_id = _task_id.get()
        return True


def set_request_id(value: str | None) -> contextvars.Token:
    return _request_id.set(str(value or "-")[:64] or "-")


def set_task_id(value: str | None) -> contextvars.Token:
    return _task_id.set(str(value or "-")[:64] or "-")


def reset_request_id(token: contextvars.Token) -> None:
    # Token 只能 reset 一次；重复/跨上下文 reset 抛 RuntimeError——对诊断设施
    # 而言这只是一次清理失败，静默即可。
    try:
        _request_id.reset(token)
    except (ValueError, LookupError, RuntimeError):
        pass


class _MaxBytesHandler(TimedRotatingFileHandler):
    """按天轮转 + 单文件超限再轮转的日志文件（两条边界都要）。

    TimedRotatingFileHandler 只管日期，不管单日在高负载下被写爆；现场
    http-timing.jsonl 就吃过这个亏。这里额外按字节轮转。"""

    def __init__(self, filename, *, when="midnight", backup_count=7,
                 max_bytes=DEFAULT_MAX_BYTES, encoding="utf-8"):
        super().__init__(filename, when=when, backupCount=backup_count,
                         encoding=encoding, delay=True)
        self.max_bytes = max(0, int(max_bytes))

    def shouldRollover(self, record: logging.LogRecord) -> int:  # noqa: N802
        if super().shouldRollover(record):
            return 1
        if self.max_bytes <= 0:
            return 0
        try:
            return 1 if os.path.getsize(self.baseFilename) >= self.max_bytes else 0
        except OSError:
            return 0


def resolve_log_dir(log_dir: str | None = None) -> str | None:
    """日志目录：显式参数 > CEREBELLUM_LOG_DIR > 默认。0/空串 = 关闭。"""
    raw = log_dir if log_dir is not None else os.environ.get(
        "CEREBELLUM_LOG_DIR", DEFAULT_DIR)
    raw = str(raw or "").strip()
    if raw in ("0", "off", "false", "no"):
        return None
    return raw or DEFAULT_DIR


def build_handlers(log_dir: str, *, level: int = logging.INFO,
                   retain_days: int = DEFAULT_RETAIN_DAYS,
                   max_bytes: int = DEFAULT_MAX_BYTES) -> list[logging.Handler]:
    """构造文件 + stdout 两个 handler；目录建不出来时只给 stdout。"""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "platform.log")
        handler = _MaxBytesHandler(path, backup_count=max(1, retain_days),
                                   max_bytes=max_bytes)
        handler.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
        handlers.append(handler)
    except OSError:
        pass
    for handler in handlers:
        handler.addFilter(_ContextFilter())
        handler.setLevel(level)
    return handlers


def setup_platform_logging(log_dir: str | None = None, *,
                           level: str | None = None,
                           retain_days: int = DEFAULT_RETAIN_DAYS,
                           max_bytes: int = DEFAULT_MAX_BYTES) -> str | None:
    """幂等配置根 logger；返回落盘文件路径（关闭/失败时 None）。

    绝不抛：配置失败只意味着退回 stdout，控制面照常。
    """
    global _configured, _log_path
    with _lock:
        if _configured:
            return _log_path
        _configured = True
        resolved = resolve_log_dir(log_dir)
        level_name = str(level or os.environ.get("CEREBELLUM_LOG_LEVEL",
                                                 DEFAULT_LEVEL)).upper()
        numeric = getattr(logging, level_name, logging.INFO)
        root = logging.getLogger()
        root.setLevel(numeric)
        for handler in list(root.handlers):
            root.removeHandler(handler)
        chosen = (build_handlers(resolved, level=numeric,
                                 retain_days=retain_days,
                                 max_bytes=max_bytes)
                  if resolved else [logging.StreamHandler(sys.stdout)])
        for handler in chosen:
            if not handler.formatter:
                handler.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
            root.addHandler(handler)
        _log_path = os.path.join(resolved, "platform.log") if resolved else None
        install_excepthooks(root)
        return _log_path


def install_excepthooks(logger: logging.Logger | None = None) -> None:
    """未捕获异常（主线程/子线程）也进日志，而不是只打到 stderr 后消失。"""
    log = logger or logging.getLogger("xr.uncaught")

    def _hook(exc_type, exc, tb):
        log.error("uncaught exception", exc_info=(exc_type, exc, tb))

    def _thread_hook(args):
        log.error("uncaught thread exception in %s",
                  getattr(args.thread, "name", "?"),
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    try:
        sys.excepthook = _hook
    except Exception:  # noqa: BLE001
        pass
    try:
        threading.excepthook = _thread_hook
    except Exception:  # noqa: BLE001
        pass


def heartbeat_line(**fields) -> str:
    """一行结构化心跳（假死前的「最后遗言」）。

    例：logging.getLogger("xr.heartbeat").info(heartbeat_line(rss_mb=...,
    finalize_inflight=1, ...))。字段值全部 str 化并裁长，保证单行可解析。
    """
    parts = [f"{key}={str(value)[:64]}" for key, value in sorted(fields.items())
             if value is not None]
    return "[heartbeat] " + " ".join(parts)


def reset_platform_logging() -> None:
    """测试用：拆掉 handler 并允许再次 setup。"""
    global _configured, _log_path
    with _lock:
        _configured = False
        _log_path = None
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass
        root.addHandler(logging.NullHandler())

"""Low-overhead, opt-in timing trace for XR Harness request/runtime paths.

The recorder is deliberately dependency-free and never participates in control
flow: a failed trace write must not affect robot execution.  Set
``XR_TIMING=0`` to disable it.  Run traces are written beside ``run.json`` as
``timing.jsonl``; requests without a run id go to ``http-timing.jsonl`` under
the configured runs root.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from data_sources.data_root import data_path
from typing import Any, Mapping


_LOCK = threading.RLock()
_PROCESS_ID = f"p-{os.getpid()}"

# 体积轮转（2026-09-11 磁盘盘点）：http-timing.jsonl 是「无 run 归属」的请求计时
# 落点，控制台的 healthz 轮询 + human-dialog 长轮询每秒几十次，实测 5 天涨到
# 4.4 GB / 1310 万行，且原来没有任何上限。审计价值在最近几天而不在「永远」，按
# 体积轮转成 .1/.2/…、最多留 _KEEP 份（0 = 关闭轮转，回到旧行为）。
_MAX_BYTES = max(0, int(float(os.environ.get(
    "XR_TIMING_MAX_BYTES", str(64 * 1024 * 1024)))))
_KEEP = max(1, int(os.environ.get("XR_TIMING_KEEP", "3")))
# 纯存活探针不进计时账：实测占总量约 1/3，延迟恒为亚毫秒，没有归因价值。逗号
# 分隔；置空（XR_TIMING_SKIP_PATHS=）可关掉这条过滤。
_SKIP_PATHS = {
    part.strip() for part in str(os.environ.get(
        "XR_TIMING_SKIP_PATHS", "/cerebellum/healthz,/healthz")).split(",")
    if part.strip()
}


def _rotate_if_needed(path: Path) -> None:
    """到顶就把 path 轮转成 .1（旧的依次后移，超出 _KEEP 份的丢弃）。

    调用点在 _LOCK 内：多进程/多线程并发写同一条日志时，轮转与 append 必须
    互斥，否则会出现「刚 rename 完又被打开写」的空档。"""
    if _MAX_BYTES <= 0:
        return
    try:
        if path.stat().st_size < _MAX_BYTES:
            return
    except OSError:
        return
    for index in range(_KEEP - 1, 0, -1):
        older = path.with_name(f"{path.name}.{index}")
        newer = path.with_name(f"{path.name}.{index + 1}")
        try:
            if older.exists():
                os.replace(older, newer)
        except OSError:
            pass
    try:
        os.replace(path, path.with_name(f"{path.name}.1"))
    except OSError:
        pass


def enabled() -> bool:
    return str(os.environ.get("XR_TIMING", "1")).strip().lower() not in {
        "0", "false", "off", "no"
    }


def _root() -> Path:
    configured = str(os.environ.get("CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs")))
    return Path(configured)


def record(kind: str, *, run_id: str | None = None,
           request_id: str | None = None, start_ns: int | None = None,
           end_ns: int | None = None, **fields: Any) -> dict[str, Any] | None:
    """Append one timing sample and return the JSON-safe sample.

    ``start_ns``/``end_ns`` use ``perf_counter_ns`` and are therefore suitable
    for latency deltas, while ``created_at_unix_ms`` makes the trace correlate
    with browser/server logs after a restart.
    """
    if not enabled():
        return None
    # 存活探针不记账（只在无 run 归属的请求流上过滤，run 内 trace 一律保留）。
    if run_id is None and _SKIP_PATHS and str(fields.get("path") or "") in _SKIP_PATHS:
        return None
    now_ns = time.perf_counter_ns()
    end_ns = now_ns if end_ns is None else int(end_ns)
    start_ns = end_ns if start_ns is None else int(start_ns)
    # perf_counter is process-monotonic, not Unix time.  Translate its
    # interval onto the wall clock only for human/log correlation; retain the
    # monotonic fields for accurate latency analysis.
    wall_now_ms = time.time_ns() / 1_000_000
    mono_now_ns = time.perf_counter_ns()
    sample: dict[str, Any] = {
        "trace_id": request_id or f"t-{uuid.uuid4().hex[:16]}",
        "process_id": _PROCESS_ID,
        "kind": str(kind),
        "run_id": str(run_id) if run_id else None,
        "started_at_unix_ms": wall_now_ms - (mono_now_ns - start_ns) / 1_000_000,
        "ended_at_unix_ms": wall_now_ms - (mono_now_ns - end_ns) / 1_000_000,
        "started_at_mono_ns": start_ns,
        "ended_at_mono_ns": end_ns,
        "duration_ms": round((end_ns - start_ns) / 1_000_000, 3),
        "created_at_unix_ms": wall_now_ms,
        **fields,
    }
    try:
        path = _root() / (str(run_id) if run_id else "") / "timing.jsonl" if run_id else _root() / "http-timing.jsonl"
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_if_needed(path)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(sample, ensure_ascii=False, separators=(",", ":")) + "\n")
                handle.flush()
    except (OSError, TypeError, ValueError):
        return sample
    return sample


def mark(kind: str, *, run_id: str | None = None, request_id: str | None = None,
         **fields: Any) -> dict[str, Any] | None:
    return record(kind, run_id=run_id, request_id=request_id, **fields)


def now_ns() -> int:
    return time.perf_counter_ns()

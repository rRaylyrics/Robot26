#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""帧环形缓存（2026-10-26）：按机器时间回查最近 N 秒的三路画面。

为什么需要它（用户定调）：Agent 调 `look` 不能只会「看现在」——真实复盘/纠错
往往是「刚才那 10 秒发生了什么」「刚才夹住那一下的画面」，而最新的观测缓存只留
一帧（0.75s 过期）。这里做一个**有界环形缓存**：

* 采样：独立的轻量线程按 `hz`（默认 5Hz）读一次三路观测（GetObs），每路各存一份
  JPEG + 机器时间戳（相机 header 时刻，没有就用读取时刻并如实标注）；
* 容量：`window_s`（平台设置，默认 **300 秒 = 5 分钟**）按「秒数×hz」换算成条目上限，
  同时有字节上限（`max_mb`，默认 256）——两个上限先到先管，永不无界增长；
* 查询：给时间窗（`last_s` / `since_ms` / `until_ms`）和**目标帧率**（`fps`），
  每路各取最接近目标时刻的帧（「最近邻」而不是按序跳采），返回 N 路 × M 帧；
* 只读：不动机器人，不持 run 闸。

存储形态：环形 deque 里放 `_Entry`（三路 frame_id/时刻/JPEG bytes + observation_id），
查询时把选中的帧转成 base64 供 MCP 出原生图片块。
"""
from __future__ import annotations

import base64
import collections
import math
import os
import threading
import time

__all__ = ["FrameRing", "get_frame_ring"]

#: 默认窗口与容量（平台设置可改；这里是缺省值）。
DEFAULT_WINDOW_S = 300.0
DEFAULT_HZ = 5.0
DEFAULT_MAX_MB = 256.0
_MAX_HZ = 15.0
_MAX_WINDOW_S = 1800.0
MAX_FRAMES_PER_CAMERA = 120


def history_sample_times(start_ms: int, end_ms: int, fps: float | None, limit: int) -> tuple[list[int], float]:
    """Plan bounded targets before either cache starts encoding or decoding."""
    if not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
        fps = 1.0
    rate = min(1000.0, max(0.05, fps))
    limit = max(1, min(limit, MAX_FRAMES_PER_CAMERA))
    span_ms = end_ms - start_ms
    step_ms = 1000.0 / rate
    if int(limit * step_ms) <= span_ms:
        if limit == 1:
            return [start_ms + span_ms // 2], 0.0
        targets = [start_ms + index * span_ms // (limit - 1) for index in range(limit)]
        return targets, (limit - 1) * 1000.0 / span_ms
    return [start_ms + int(index * step_ms) for index in range(limit)
            if int(index * step_ms) <= span_ms], rate


def _float_env(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    if value != value or value < low or value > high:  # NaN / 越界
        return default
    return value


# ---- 进程内单例（平台观察缓存已在跑，这里只加一个轻量环）------------------
_RING_LOCK = threading.Lock()
_RING = None


def get_frame_ring(capture=None):
    """取（必要时创建并启动）帧环单例；没有 capture 且尚未创建 → None。"""
    global _RING
    with _RING_LOCK:
        if _RING is None:
            if capture is None:
                return None
            _RING = FrameRing(
                capture,
                window_s=_float_env("CEREBELLUM_FRAME_RING_WINDOW_S", DEFAULT_WINDOW_S,
                                    1.0, _MAX_WINDOW_S),
                hz=_float_env("CEREBELLUM_FRAME_RING_HZ", DEFAULT_HZ, 0.2, _MAX_HZ),
                max_mb=_float_env("CEREBELLUM_FRAME_RING_MAX_MB", DEFAULT_MAX_MB, 16.0, 8192.0),
            ).start()
        return _RING


class _Entry:
    """一拍的缓存：各路 JPEG 字节 + 机器时间戳 + observation_id。"""

    __slots__ = ("at_ms", "observation_id", "frames", "bytes")

    def __init__(self, at_ms: int, observation_id: str, frames: dict):
        self.at_ms = int(at_ms)
        self.observation_id = observation_id or ""
        self.frames = frames  # {stream_id: {"jpeg": bytes, "t_ms": int, "frame_id": str, "source": str}}
        self.bytes = sum(len(item["jpeg"]) for item in frames.values())


class FrameRing:
    """有界环形帧缓存（线程安全；只读观测，不动机器人）。"""

    def __init__(self, capture, *, window_s=DEFAULT_WINDOW_S, hz=DEFAULT_HZ,
                 max_mb=DEFAULT_MAX_MB):
        self._capture = capture
        self._lock = threading.RLock()
        self._entries: collections.deque = collections.deque()
        self._stop = threading.Event()
        self._thread = None
        self._captured = 0
        self._errors = 0
        self._last_error = ""
        self._bytes = 0
        self._capacity = 4
        self.window_s = DEFAULT_WINDOW_S
        self.hz = DEFAULT_HZ
        self.max_mb = DEFAULT_MAX_MB
        self.configure(window_s=window_s, hz=hz, max_mb=max_mb)

    # ---- 配置（平台设置热改时调用）----
    def configure(self, *, window_s=None, hz=None, max_mb=None):
        with self._lock:
            if window_s is not None:
                self.window_s = max(1.0, min(_MAX_WINDOW_S, float(window_s)))
            if hz is not None:
                self.hz = max(0.2, min(_MAX_HZ, float(hz)))
            if max_mb is not None:
                self.max_mb = max(16.0, float(max_mb))
            capacity = max(4, int(self.window_s * self.hz) + 2)
            if capacity != self._capacity:
                self._capacity = capacity
                # 缩容时立刻丢弃过老的条目
                while len(self._entries) > capacity:
                    entry = self._entries.popleft()
                    self._bytes -= entry.bytes
            self._trim()
        return self.stats()

    def _trim(self) -> None:
        """按时间窗与字节上限剪枝（调用方持锁）。"""
        deadline = time.time() - self.window_s
        while self._entries and self._entries[0].at_ms < deadline * 1000:
            entry = self._entries.popleft()
            self._bytes -= entry.bytes
        while self._entries and (len(self._entries) > self._capacity
                                 or self._bytes > self.max_mb * 1024 * 1024):
            entry = self._entries.popleft()
            self._bytes -= entry.bytes

    # ---- 采样线程 ----
    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="frame-ring",
                                            daemon=True)
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None

    def _run(self):
        while not self._stop.is_set():
            started = time.monotonic()
            self.capture_once()
            period = 1.0 / max(0.2, self.hz)
            self._stop.wait(max(0.0, period - (time.monotonic() - started)))

    def capture_once(self) -> bool:
        """抓一拍进环（失败只记错误，不抛；返回是否成功）。"""
        try:
            payload = self._capture()
        except Exception as exc:  # noqa: BLE001 - 缓存是增强，失败不影响平台
            with self._lock:
                self._errors += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
            return False
        frames = {}
        read_ms = int(time.time() * 1000)
        for image in (payload or {}).get("images") or []:
            if not isinstance(image, dict):
                continue
            stream_id = str(image.get("stream_id") or "")
            raw = image.get("base64")
            if not stream_id or not raw:
                continue
            try:
                jpeg = base64.b64decode(raw, validate=True)
            except Exception:  # noqa: BLE001 - 单路坏图跳过
                continue
            stamp = image.get("timestamp_unix_ms")
            frames[stream_id] = {
                "jpeg": jpeg,
                "t_ms": int(stamp) if isinstance(stamp, (int, float)) and stamp > 0 else read_ms,
                "frame_id": image.get("frame_id") or "",
                "source": "frame_header" if isinstance(stamp, (int, float)) and stamp > 0
                          else "read_clock",
            }
        if not frames:
            with self._lock:
                self._errors += 1
                self._last_error = (payload or {}).get("error") or "empty observation"
            return False
        at_ms = max(item["t_ms"] for item in frames.values())
        entry = _Entry(at_ms, (payload or {}).get("observation_id") or "", frames)
        with self._lock:
            self._entries.append(entry)
            self._bytes += entry.bytes
            self._captured += 1
            self._last_error = ""
            self._trim()
        return True

    # ---- 查询 ----
    def window(self, *, last_s=None, since_ms=None, until_ms=None,
               fps=1.0, max_frames=MAX_FRAMES_PER_CAMERA) -> dict:
        """时间窗 + 目标帧率 → 每路若干帧（最近邻取样）。

        `last_s`：最近多少秒（缺省 10）；`since_ms`/`until_ms`：显式绝对区间
        （给了就优先于 last_s）。`fps`：目标取样率。`max_frames`：每路上限。
        返回 {frames: [{stream_id, t_ms, frame_id, base64}], timestamps, ...}。
        """
        now_ms = int(time.time() * 1000)
        end_ms = int(until_ms) if isinstance(until_ms, (int, float)) and until_ms else now_ms
        if isinstance(since_ms, (int, float)) and since_ms:
            start_ms = int(since_ms)
        else:
            span_s = float(last_s if isinstance(last_s, (int, float)) and last_s > 0 else 10.0)
            span_s = max(0.2, min(self.window_s, span_s))
            start_ms = end_ms - int(span_s * 1000)
        if start_ms >= end_ms:
            start_ms = end_ms - 1000
        targets, rate = history_sample_times(start_ms, end_ms, fps, max_frames)
        with self._lock:
            entries = [entry for entry in self._entries
                       if start_ms - 1000 <= entry.at_ms <= end_ms + 250]
            streams = sorted({stream for entry in entries for stream in entry.frames})
            picked = []
            for stream in streams:
                timeline = [(entry.at_ms, entry) for entry in entries
                            if stream in entry.frames]
                if not timeline:
                    continue
                for target in targets:
                    # 最近邻：取时间上最接近目标的那一拍（不按序跳采）
                    at_ms, entry = min(timeline, key=lambda pair: abs(pair[0] - target))
                    info = entry.frames[stream]
                    if any(row["stream_id"] == stream and row["t_ms"] == info["t_ms"]
                           for row in picked):
                        continue
                    picked.append({
                        "stream_id": stream,
                        "t_ms": info["t_ms"],
                        "frame_id": info["frame_id"],
                        "timestamp_source": info["source"],
                        "observation_id": entry.observation_id,
                        "base64": base64.b64encode(info["jpeg"]).decode("ascii"),
                    })
            stats = self._stats_locked()
        picked.sort(key=lambda row: (row["t_ms"], row["stream_id"]))
        return {
            "window": {"since_ms": start_ms, "until_ms": end_ms,
                       "span_s": round((end_ms - start_ms) / 1000.0, 3),
                       "fps": rate, "planned_per_stream": len(targets)},
            "streams": streams,
            "frames": picked,
            "cached": stats,
        }

    def frame(self, stream_id, frame_id) -> dict | None:
        """Return the exact retained frame, never a newer neighbour.

        The ring is already bounded by time/bytes; this lookup adds no storage
        and reuses the JPEG bytes captured for the same entry.
        """
        key = str(stream_id or "")
        identity = str(frame_id or "")
        if not key or not identity:
            return None
        with self._lock:
            for entry in reversed(self._entries):
                info = entry.frames.get(key)
                if not isinstance(info, dict):
                    continue
                if str(info.get("frame_id") or "") != identity:
                    continue
                return {
                    "stream_id": key,
                    "t_ms": info["t_ms"],
                    "frame_id": info["frame_id"],
                    "timestamp_source": info["source"],
                    "observation_id": entry.observation_id,
                    "byte_length": len(info["jpeg"]),
                    "base64": base64.b64encode(info["jpeg"]).decode("ascii"),
                }
        return None

    # ---- 统计 ----
    def _stats_locked(self) -> dict:
        first = self._entries[0].at_ms if self._entries else None
        last = self._entries[-1].at_ms if self._entries else None
        return {
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "hz": self.hz,
            "window_s": self.window_s,
            "max_mb": self.max_mb,
            "entries": len(self._entries),
            "capacity": self._capacity,
            "bytes": self._bytes,
            "captured": self._captured,
            "errors": self._errors,
            "last_error": self._last_error,
            "span_s": round((last - first) / 1000.0, 2) if first and last else 0.0,
            "oldest_unix_ms": first,
            "newest_unix_ms": last,
        }

    def stats(self) -> dict:
        with self._lock:
            return self._stats_locked()

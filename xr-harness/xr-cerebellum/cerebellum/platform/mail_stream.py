#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Outbox 尾随与游标：给「订阅式拉取」提供一个 durable 位点。

为什么需要它：平台的结果邮件落在 append-only 的 outbox JSONL 里（进程崩溃也不丢），
但消费方（Agent Harness）没有「订阅」概念——只能每次读全量再自己 diff。这里把
「按游标读增量 + 有界长轮询」收敛成一处实现：

* cursor：已消费到的行号（单调递增），客户端保存它、下次带回来即可；
* generation：文件被重建（同 task_id 重跑会截断/换文件）时的世代标记，
  客户端看到它变化就知道游标失效、应从 0 重新对齐；
* tail_rows(wait_s=...)：没有新行时最多等 wait_s，有新行立即返回——这是
  「订阅」在 HTTP/MCP 上的等价物（长轮询），不需要对方装邮件系统或暴露端口。

依赖纪律：stdlib only（平台镜像与子进程都可安全导入）。
"""
from __future__ import annotations

import json
import os
import time

__all__ = ["outbox_cursor", "tail_rows", "read_generation"]

#: 单次最多返回的行数（消费方按游标继续拉，不在这里截断历史）。
MAX_ROWS = 500

#: 长轮询的默认/最大等待（秒）。
DEFAULT_WAIT_S = 25.0
MAX_WAIT_S = 300.0


class RelayCursor:
    """Process-owned incremental reader for the live relay, including image mail.

    Start after existing complete rows (no historical replay on service restart).
    Keep byte and logical cursors, not parsed image-bearing envelopes. Public
    history queries retain their existing cursor contract below.
    """

    def __init__(self, path):
        self.path = path
        self.offset = self.cursor = 0
        self.fingerprint = None
        self._read(skip=True)

    def _read(self, *, skip=False):
        rows = []
        reset = False
        try:
            with open(self.path, "rb") as handle:
                stat = os.fstat(handle.fileno())
                fingerprint = (stat.st_dev, stat.st_ino)
                if self.fingerprint != fingerprint or stat.st_size < self.offset:
                    reset = self.fingerprint is not None
                    self.offset = self.cursor = 0
                    self.fingerprint = fingerprint
                handle.seek(self.offset)
                while skip or len(rows) < MAX_ROWS:
                    line = handle.readline()
                    if not line or not line.endswith(b"\n"):
                        break  # leave a partial line to the next poll
                    self.offset = handle.tell()
                    parsed = _parse_lines(line)
                    if not parsed:
                        continue
                    if not skip:
                        rows.append({"cursor": self.cursor, "mail": parsed[0]})
                    self.cursor += 1
        except OSError:
            return {"rows": [], "cursor": self.cursor, "reset": False}
        return {"rows": rows, "cursor": self.cursor, "reset": reset}

    def poll(self):
        return self._read()


def read_generation(path: str) -> str:
    """Cheap fingerprint of the current outbox file (truncate/replace detector)."""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    return f"{stat.st_ino}-{stat.st_mtime_ns}-{stat.st_size}"


def _parse_lines(blob: bytes):
    rows = []
    for line in blob.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            rows.append(record)
    return rows


def _scan(path: str):
    """Read the whole outbox once; returns (rows, byte_offset)."""
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError:
        return [], 0
    return _parse_lines(blob), len(blob)


def outbox_cursor(path: str) -> int:
    """Current number of rows (= the cursor a fresh subscriber should start at)."""
    rows, _ = _scan(path)
    return len(rows)


def tail_rows(path: str, since: int = 0, wait_s: float = 0.0) -> dict:
    """Return outbox rows after ``since``; long-poll up to ``wait_s`` for new ones.

    无新行时按 200ms 轮询文件大小（廉价 stat），一旦出现新行立即返回：
    这就是「订阅」的语义——调用方不必空转，也不会错过（游标持久）。
    """
    try:
        since = max(0, int(since))
    except (TypeError, ValueError):
        since = 0
    try:
        wait_s = max(0.0, min(float(wait_s or 0.0), MAX_WAIT_S))
    except (TypeError, ValueError):
        wait_s = 0.0
    started = time.monotonic()
    deadline = started + wait_s
    generation = read_generation(path)
    while True:
        rows, offset = _scan(path)
        new_generation = read_generation(path)
        # 文件被截断/替换（同 task_id 重跑）→ 游标失效，从 0 重新对齐。
        reset = False
        if new_generation != generation:
            generation = new_generation
        # 游标比现有行数还大 = 文件被截断/换掉了（同 task_id 重跑），从 0 重对齐。
        if since > len(rows):
            reset = True
        pending = rows[since:] if not reset else rows
        if pending or wait_s <= 0 or time.monotonic() >= deadline:
            return {
                "rows": [{"cursor": since + index, "mail": record}
                         for index, record in enumerate(pending[:MAX_ROWS])],
                "cursor": (0 if reset else since) + min(len(pending), MAX_ROWS),
                "total": len(rows),
                "generation": generation,
                "reset": reset,
                "waited_ms": round((time.monotonic() - started) * 1000, 1),
                "size": offset,
            }
        time.sleep(0.2)

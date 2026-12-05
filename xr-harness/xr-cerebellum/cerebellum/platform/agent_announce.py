#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent 操作公告（agent_announce，2026-10-27）：MCP / Agent 的写操作 → 页面吐司。

## 为什么要有

用户现场发现：Agent 通过 MCP 调 `platform_write` 把「录制视频」关掉了，**后端
确实生效**（/settings recording=false、磁盘文件也改了），但页面上那个开关还是
亮的——因为页面显示的是浏览器本地草稿（localStorage 优先于服务端默认），而且
平台没有任何「刚刚有人（不是人）改了配置」的推送。

用户原话：「能不能出个吐司气泡，网页右上角提示。如果是 MCP Agent 调用的一些
操作，可以实时联动的在页面上立马显示，并且提示做了什么」。

所以本模块只做三件事：
1. **记**：任何 Agent/MCP 写操作成功落盘后，追加一条公告（进程内环形，有界）；
2. **推**：页面轮询 `GET /agent-announcements?since=<seq>` 增量拉（复用现有
   1–3 s 轮询节奏，不新开 WebSocket——控制台已经有一条 /control 长连，再加一条
   只为了低频公告不值当，而且轮询天然支持「页面晚开了也能补看到最近几条」）；
3. **说清楚**：每条公告带 `path` / `before` / `after` / `applies` / `actor`，
   页面直接渲染成人话，不用前端猜是哪一块变了。

## 纪律

* **写不进去也不影响主流程**：公告是旁路，任何异常都吞掉（主操作已经成功了，
  不能因为「提示失败」把成功报成失败）；
* **有界**：环形最多 `MAX_ENTRIES` 条，长班次不会涨内存；
* **只记成功**：validate_only / 回滚掉的不算（页面不该提示一个没生效的改动）；
* **seq 单调**：页面按 `since` 取增量，重复拉不会重复弹（前端也按 id 去重）。
"""
from __future__ import annotations

import collections
import threading
import time

__all__ = [
    "announce",
    "snapshot",
    "since",
    "MAX_ENTRIES",
]

#: 环形上限。公告是「刚才发生了什么」的短期提示，不是审计账本——
#: 持久审计在 action_journal.jsonl / settings revision 里，这里只服务页面吐司
#: 与右上角的「Agent 消息中心」下拉。2026-10-27 从 200 抬到 500：消息中心要能
#: 往回翻一段，200 条在高频调参的班次里半天就转没了。条目本身很小（<1KB）。
MAX_ENTRIES = 500

_LOCK = threading.Lock()
_ITEMS: collections.deque = collections.deque(maxlen=MAX_ENTRIES)
_SEQ = 0

#: 值的人类可读前缀（页面自己也会格式化，这里只留兜底）
_MAX_VALUE_CHARS = 400


def _short(value):
    """把改动值裁到可展示长度（长 JSON 绝不整段塞进吐司）。"""
    if isinstance(value, (dict, list)):
        text = repr(value)
        return text if len(text) <= _MAX_VALUE_CHARS else text[:_MAX_VALUE_CHARS] + "…"
    if isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
        return value[:_MAX_VALUE_CHARS] + "…"
    return value


def announce(entries, *, actor="", source="mcp", tool="", note="", task_id=None):
    """登记一批改动。``entries`` 形如 ``[{path, before, after, applies}, ...]``。

    返回本次登记的公告列表（含分配到的 seq），失败返回空表——**从不抛异常**。
    """
    global _SEQ
    if not entries:
        return []
    try:
        if isinstance(entries, dict):
            entries = [entries]
        now_ms = int(time.time() * 1000)
        out = []
        with _LOCK:
            for item in entries:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "").strip()
                if not path:
                    continue
                _SEQ += 1
                row = {
                    "seq": _SEQ,
                    "at_unix_ms": now_ms,
                    "path": path,
                    "before": _short(item.get("before")),
                    "after": _short(item.get("after")),
                    "applies": item.get("applies") or "now",
                    "actor": str(actor or "agent"),
                    "source": str(source or "mcp"),
                    "tool": str(tool or ""),
                    "note": str(note or ""),
                    "task_id": task_id,
                }
                _ITEMS.append(row)
                out.append(row)
        return out
    except Exception:  # noqa: BLE001 - 公告是旁路，绝不能影响主操作结果
        return []


def snapshot(limit=20):
    """最近 limit 条（新的在后，页面按列表顺序依次弹出）。

    消息中心要「最新在上」，所以额外给一份 `entries_desc`（新→旧）——让页面
    直接拿现成顺序，不用在前端再翻一遍（翻错了很容易把时间轴搞反）。
    """
    try:
        limit = max(1, min(int(limit or 20), MAX_ENTRIES))
    except (TypeError, ValueError):
        limit = 20
    with _LOCK:
        rows = list(_ITEMS)[-limit:]
        return {"ok": True, "cursor": _SEQ, "total": len(_ITEMS),
                "entries": rows, "entries_desc": list(reversed(rows))}


def since(seq, limit=20):
    """seq 之后的增量。页面轮询用：`since=<上次拿到的 cursor>`。"""
    try:
        seq = int(seq or 0)
    except (TypeError, ValueError):
        seq = 0
    try:
        limit = max(1, min(int(limit or 20), MAX_ENTRIES))
    except (TypeError, ValueError):
        limit = 20
    with _LOCK:
        rows = [row for row in _ITEMS if row["seq"] > seq][:limit]
        return {"ok": True, "cursor": _SEQ, "entries": rows,
                # 页面首次接入时不知道 cursor：给最近 20 条做「刚打开就有东西看」
                "latest": _SEQ}

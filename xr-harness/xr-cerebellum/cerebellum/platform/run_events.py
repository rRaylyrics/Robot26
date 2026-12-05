#!/usr/bin/env python3
"""统一系统事件流（run_events）：一次 run 期间所有子系统的事件 → 一条时间轴。

判定头（watcher）、运动环（action，旧名 VLA）、监视进程（monitor）、接管、权威/运行时
事件、邮件收发、人工输入（实体按键 / 键盘 / 弹窗 / 语音）、指令切换与改签，原本各写各
的文件（watcher.log / vla.log / monitor.log / takeover.jsonl / runtime-events.jsonl /
events.jsonl / 各信箱），复盘要在四五个页签之间对时间。这里把它们按统一时钟归并成
一条流：GET /events 一次拿全，UI「系统事件流」与回放同一份。

设计取舍：
* 读时归并（不是写时汇总）：各子系统落盘格式与写入者零改动，历史 run 也能直接看。
* 统一时钟：watcher / vla / monitor 三个日志行原先没有时间戳（跨文件没法排序），
  2026-09-11 起由各自 log() 打 ts（epoch 秒）。旧 run 里没有 ts 的行按文件内顺序 + 源序
  排，不发明时间。
* 增量读：按 (path, offset) 缓存，只读追加部分；重跑截断（size < offset）自动重置。
* 原始行原样带上（data）：详情面板 / 回放仍按各自源的字段渲染，不改上游语义。
"""

import json
import os

from data_sources.data_root import data_path
import threading
import time

# 源序：同一时刻（或都无时间戳）时的稳定次序——人做的事在最前，机器次之，邮件最后。
SOURCE_ORDER = ("input", "voice", "runtime", "takeover", "plan", "action",
                "direct", "watcher", "monitor", "mail", "system")

# 每个源对应 run 目录下的若干文件（mail 是聚合源，单独处理）。
FILE_SOURCES = {
    "action": ("vla.log",),              # 运动环（VLA 与后续其它运动模型统一落这里）
    # 直驱动作（motion_run(action/infer/execute)/action_execute 的每一条台账）。
    # 2026-10-27：直驱原先只有 sections="actions" 一个旁路台账，收结果方式与队列
    # 的 mail/events 两套——现在它同时进统一事件流（同一个 task_id 可见）。
    "direct": ("action_journal.jsonl",),
    "watcher": ("watcher.log",),         # 判定头（模型判定 / 人工辅助 / 规则判定）
    "monitor": ("monitor.log",),         # Monitor 监视进程
    "takeover": ("takeover.jsonl",),     # 接管会话（人工接管全程）
    "runtime": ("runtime-events.jsonl",),  # 权威 / 运行时事件（授权、暂停、停哨兵）
    "input": ("events.jsonl",),          # 平台侧与客户端上报的输入类事件
    # 语音：录音窗口边界（markers）+ 每次识别透传（used，含文本/语言/时延）。
    "voice": ("asr_used.jsonl", "asr_markers.jsonl"),
}

# 各源的时间戳候选键（按优先级）；带 _unix_ms 的是毫秒，统一折成秒。
TS_KEYS = {
    "action": ("ts", "triggered_ts_unix_ms", "snap_ts", "exec_first_unix_ms"),
    "direct": ("at_unix_ms", "ts_unix_ms", "ts"),
    "watcher": ("ts", "triggered_ts_unix_ms", "confirmed_at_unix_ms", "snap_ts"),
    "monitor": ("ts", "triggered_ts_unix_ms"),
    "takeover": ("timestamp_unix_ms", "requested_at_unix_ms"),
    "runtime": ("created_at", "at"),
    "input": ("at", "ts"),
    "plan": ("at", "ts"),
    "voice": ("ts", "timestamp_unix_ms", "received_ms"),
    # 信封本体带 ts_unix_ms（Mailer 盖章的发送时刻）；at_ms 是 /mails 视图的派生字段。
    "mail": ("ts_unix_ms", "at_ms"),
    "system": ("at", "ts"),
}

_MAX_CACHED_EVENTS = 4000     # 每源缓存的事件条数上限
_MAX_CACHED_FILES = 24        # 缓存的文件数上限

_lock = threading.RLock()
_files = {}   # path -> {"offset": int, "size": int, "events": list, "bad": int}


def runs_root():
    return os.environ.get("CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs"))


def events_path(task_id, *, root=None):
    return os.path.join(root or runs_root(), str(task_id or ""), "events.jsonl")


def emit_event(task_id, *, kind, text="", source="input", actor="operator",
               level="info", data=None, at=None, root=None):
    """把一条事件追加到本 run 的统一流（平台侧输入/弹窗/语音/指令/生命周期都用它）。

    单行 write 追加；写失败不抛——事件流是审计面，绝不因为记录失败打断业务路径。
    返回落盘的事件 dict（没有 task_id 或写失败时 None）。
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        return None
    event = {
        "at": float(at if at is not None else time.time()),
        "source": str(source or "input"),
        "kind": str(kind or "event")[:80],
        "actor": str(actor or "operator")[:32],
        "level": str(level or "info")[:16],
        "text": str(text or "")[:400],
        "task_id": task_id,
    }
    if isinstance(data, dict) and data:
        event["data"] = data
    path = events_path(task_id, root=root)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        return None
    with _lock:
        _files.pop(path, None)   # 下一次读重新取尾部，避免漏掉刚写的行
    return event


def _coerce_ts(value):
    """行内时间戳 → epoch 秒（毫秒/微秒自动折算）；非法/缺失 → None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number > 1e14:      # 微秒
        return number / 1e6
    if number > 1e11:      # 毫秒
        return number / 1e3
    return number


def _row_time(source, row):
    for key in TS_KEYS.get(source, ("ts",)):
        if key in row:
            value = _coerce_ts(row.get(key))
            if value is not None:
                return value
    return None


def _actor_of(source, kind, row):
    if source == "input":
        return str(row.get("actor") or "operator")
    if source == "watcher":
        judge = str(row.get("judge") or "model")
        return "operator" if judge in ("human", "human_assist") else "model"
    if source == "takeover":
        return "operator"
    if source == "runtime":
        return "operator" if str(row.get("source") or "") == "human" else "system"
    if source == "mail":
        return "brain" if str(row.get("direction") or "") == "in" else "cerebellum"
    if source == "monitor":
        return "monitor"
    return "system"


_ERROR_HINTS = ("error", "failed", "failure", "abort", "timeout", "rejected",
                "stale", "unavailable")


def _level_of(source, kind, row):
    if source == "input":
        return str(row.get("level") or "info")
    if str(row.get("error") or "").strip():
        return "error"
    text = (str(kind) + " " + str(row.get("state") or "")
            + " " + str(row.get("verdict") or "")).lower()
    for hint in _ERROR_HINTS:
        if hint in text:
            return "warn"
    return "info"


def _join(*parts):
    out = []
    for part in parts:
        if part is None:
            continue
        text = str(part).strip()
        if text:
            out.append(text)
    return " · ".join(out)


def _ms(value):
    try:
        return str(int(round(float(value)))) + "ms"
    except (TypeError, ValueError):
        return None


def _clip(value, width):
    text = str(value or "").strip()
    if not text:
        return None
    return text if len(text) <= width else text[:width] + "…"


def _summary(source, kind, row):
    """一行人类可读摘要：在时间轴上一眼认出「发生了什么事」，细节仍看 data。"""
    if source in ("input", "plan", "system"):
        return str(row.get("text") or kind)
    if source == "action":
        if kind == "cycle_complete":
            return _join(
                "第 " + str(row.get("cycle")) + " 拍",
                _clip(row.get("detail") or row.get("task"), 60),
                ("动作 " + str(row.get("actions")) + "/"
                 + str(row.get("actions_raw"))) if row.get("actions_raw") else None,
                ("执行 " + str(_ms(row.get("motion_ms")))) if row.get("motion_ms") else None,
                ("整拍 " + str(_ms(row.get("cycle_ms")))) if row.get("cycle_ms") else None,
            )
        if kind == "cycle_failed":
            return _join("第 " + str(row.get("cycle")) + " 拍失败",
                         _clip(row.get("error"), 160))
        if kind == "cycle_preempted":
            return _join("第 " + str(row.get("cycle")) + " 拍被抢占",
                         _clip(row.get("reason"), 80))
        return _join(kind, _clip(row.get("detail") or row.get("instruction"), 60))
    if source == "watcher":
        if kind in ("watcher_judge", "watcher_candidate"):
            return _join(
                row.get("state"),
                _clip(row.get("reason"), 140),
                (str(row.get("count")) + "/" + str(row.get("need")))
                if row.get("need") else None,
                ("步 " + str(row.get("step"))) if row.get("step") else None,
                _clip(row.get("note"), 80),
            )
        if kind == "watcher_step_advance":
            return ("指令切换：第 " + str(row.get("completed_step")) + " 步完成 → 第 "
                    + str(row.get("step")) + "/" + str(row.get("total")) + " 步「"
                    + str(_clip(row.get("instruction"), 60)) + "」")
        if kind == "watcher_stale_event":
            return _join("迟到/过期判定已忽略", _clip(row.get("reason"), 80),
                         ("当前步 " + str(row.get("active_step")))
                         if row.get("active_step") else None)
        return _join(kind, _clip(row.get("note") or row.get("reason"), 120))
    if source == "voice":
        phase = str(row.get("phase") or "")
        if phase in ("asr_start", "asr_end"):
            return "录音" + ("开始" if phase == "asr_start" else "结束") + "（语音输入）"
        said = _clip(row.get("text"), 140)
        bits = _join(_clip(row.get("language"), 12),
                     ("时延 " + _ms(row.get("duration_ms")))
                     if row.get("duration_ms") is not None else None)
        if said:
            return _join("语音指令：「" + said + "」", bits)
        if row.get("retained"):
            return _join("语音请求只留存未识别", bits)
        return _join("语音识别无结果", _clip(row.get("error"), 80), bits)
    if source == "monitor":
        return _join(kind, _clip(row.get("summary") or row.get("instruction"), 140))
    if source == "takeover":
        return _join(kind, _clip(row.get("reason"), 100),
                     ("源 " + str(row.get("source"))) if row.get("source") else None)
    if source == "runtime":
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        return _join(kind, _clip(payload.get("reason"), 100),
                     ("步 " + str(row.get("step"))) if row.get("step") else None)
    if source == "mail":
        route = (str(row.get("from_name") or row.get("from") or "?") + " → "
                 + str(row.get("to_name") or row.get("to") or "?"))
        return _join(route, _clip(row.get("subject"), 80),
                     _clip(row.get("digest"), 100))
    return kind


def _normalize(source, row, *, index, at, default_kind=None):
    # 没有 phase/event/kind 的行（如 asr_used.jsonl 的透传台账）用**文件名**当类型，
    # 免得整源只剩一个没有信息量的 "event"。
    kind = str(row.get("phase") or row.get("event") or row.get("kind")
               or default_kind or "event")
    return {
        "at": at,
        "index": index,
        "source": source,
        "kind": kind,
        "actor": _actor_of(source, kind, row),
        "level": _level_of(source, kind, row),
        "text": _summary(source, kind, row),
        "data": row,
    }


def _read_file_source(source, path, *, default_kind=None):
    """增量读一个 JSONL 源：返回 (events, bad_lines)。按 (offset, size) 缓存。"""
    with _lock:
        entry = _files.get(path)
    offset = int(entry["offset"]) if entry else 0
    events = list(entry["events"]) if entry else []
    bad = int(entry["bad"]) if entry else 0
    try:
        size = os.path.getsize(path)
        if size < offset:      # 重跑截断：从头再来
            offset, events, bad = 0, [], 0
        if entry is not None and size == offset:
            return events, bad
        with open(path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
            offset = handle.tell()
    except OSError:
        return events, bad
    index = len(events)
    for raw_line in chunk.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            bad += 1
            continue
        if not isinstance(row, dict):
            bad += 1
            continue
        normalized = _normalize(source, row, index=index,
                                at=_row_time(source, row),
                                default_kind=default_kind)
        # 旁路源（直驱动作台账）是全平台的，不是按 run 分目录：把台账里的
        # task_id 一并带出，collect_events 才能按 run 过滤。
        if source == "direct":
            normalized["task_id"] = row.get("task_id")
        events.append(normalized)
        index += 1
    if len(events) > _MAX_CACHED_EVENTS:
        events = events[-_MAX_CACHED_EVENTS:]
    with _lock:
        _files[path] = {"offset": offset, "size": size, "events": events,
                        "bad": bad}
        while len(_files) > _MAX_CACHED_FILES:
            _files.pop(next(iter(_files)), None)
    return events, bad


def _mail_source_kind(task_id, path, direction):
    """一个信箱文件的信封 → 事件（按本 run 归属过滤）。"""
    events, _bad = _read_file_source("mail", path)
    out = []
    for event in events:
        row = event["data"]
        if direction == "out":
            owner = str(row.get("in_reply_to") or row.get("task_id") or "")
            if owner != str(task_id):
                continue
            actor = "cerebellum"
            kind = "mail_out"
        else:
            actor = "brain"
            kind = "mail_in"
        out.append({**event, "kind": kind, "actor": actor,
                    "text": _summary("mail", kind, row)})
    return out


def _read_mail_events(task_id, *, root, limit=400):
    """邮件收发：outbox（本 run 发出）+ 本 run 自留信箱（抄送本机收到）。

    外部投递给节点信箱的件不在 run 目录里（全机共享），本视图只收这两路；
    要看全机收发用 GET /mails。
    """
    outbox = os.environ.get("CEREBELLUM_MAIL_OUTBOX",
                            data_path("cerebellum_mail.jsonl"))
    items = _mail_source_kind(task_id, outbox, "out")
    items += _mail_source_kind(
        task_id, os.path.join(root, task_id, "monitor_inbox.jsonl"), "in")
    items.sort(key=lambda item: (item["at"] is None, item["at"] or 0.0))
    return items[-limit:]


def collect_events(task_id, *, limit=600, sources=None, since=None, root=None):
    """归并本 run 的系统事件流（时间升序，取最后 limit 条）。"""
    task_id = str(task_id or "").strip()
    wanted = tuple(sources) if sources else SOURCE_ORDER
    root = root or runs_root()
    run_dir = os.path.join(root, task_id)
    merged = []
    counts = {}
    bad_lines = 0
    for source in SOURCE_ORDER:
        if source not in wanted:
            continue
        if source == "mail":
            items = _read_mail_events(task_id, root=root)
        else:
            filenames = FILE_SOURCES.get(source)
            if not filenames:
                continue
            items = []
            for filename in filenames:
                part, bad = _read_file_source(
                    source, os.path.join(run_dir, filename),
                    default_kind=os.path.splitext(filename)[0])
                bad_lines += bad
                items.extend(part)
        if source == "direct" and items:
            # 直驱台账混着所有 run：只保留挂在本 run 上的（以及没写 task_id 的
            # 纯直驱动作——它们本来就是「不隶属任何 run」的独立操作）。
            items = [item for item in items
                     if (item.get("task_id") or "") in {"", task_id}]
        if since is not None:
            try:
                floor = float(since)
            except (TypeError, ValueError):
                floor = None
            if floor is not None:
                items = [item for item in items
                         if item["at"] is None or item["at"] >= floor]
        counts[source] = len(items)
        merged.extend(items)
    merged.sort(key=lambda item: (
        item["at"] is None,
        item["at"] or 0.0,
        SOURCE_ORDER.index(item["source"])
        if item["source"] in SOURCE_ORDER else 99,
        item["index"]))
    truncated = len(merged) > limit
    tail = merged[-limit:]
    for seq, item in enumerate(tail):
        item["seq"] = seq
    return {
        "ok": True,
        "task_id": task_id or None,
        "sources": [source for source in SOURCE_ORDER if source in counts],
        "counts": counts,
        "bad_lines": bad_lines,
        "truncated": truncated,
        "events": tail,
    }


# 客户端可上报的事件 kind 前缀（POST /events）：只收交互类，避免变成任意写入口。
CLIENT_KIND_PREFIXES = ("ui.", "voice.", "operator.")


def client_event_payload(body, *, task_id=None):
    """校验并落盘一条客户端上报的事件（键盘 / 按钮 / 弹窗 / 语音）。"""
    if not isinstance(body, dict):
        return {"ok": False, "error": "invalid json"}, 400
    kind = str(body.get("kind") or "").strip()
    if not kind or not kind.startswith(CLIENT_KIND_PREFIXES):
        return {"ok": False,
                "error": "kind 需以 ui. / voice. / operator. 开头"}, 400
    if not str(task_id or "").strip():
        return {"ok": False, "error": "没有进行中的 run，事件未记录"}, 409
    event = emit_event(
        task_id, kind=kind, text=str(body.get("text") or ""), source="input",
        actor=str(body.get("actor") or "operator"),
        level=str(body.get("level") or "info"),
        data=body.get("data") if isinstance(body.get("data"), dict) else None)
    if event is None:
        return {"ok": False, "error": "事件写入失败"}, 500
    return {"ok": True, "event": event}, 200

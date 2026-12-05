"""L1 收据与默认不接入判定的纯历史投影，不调用模型或控制接口。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
import uuid
from pathlib import Path


SCHEMA_VERSION = 1
HISTORY_NOTICE = "历史提示，不是当前证据。仅表示此前曾判定结束；完成与否仍依据当前画面、遥测和 gate。"
TARGET_FIELDS = ("task_id", "goal_id", "plan_revision", "correction_episode",
                 "authority_epoch", "runtime_revision", "watcher_instance")
STATE_FIELDS = ("named_objects_located", "current_held_object",
                "outside_target_count", "direct_placement_evidence", "action_match",
                "target", "held", "confidence", "goal_checks")


def clipped(value, budget):
    """按 UTF-8 字节硬截断，保留完整字符。"""
    return str(value or "").encode("utf-8")[:budget].decode("utf-8", errors="ignore")


def target_context(document, task_id=None):
    document = document or {}
    step = next((s for s in document.get("steps", [])
                 if s.get("id") == document.get("active")), {})
    return {"task_id": task_id, "goal_id": step.get("goal_id"),
            "step_id": step.get("id"), "plan_revision": document.get("revision"),
            "correction_episode": (document.get("correction") or {}).get("episode")}


def latest_monitor(path, *, task_id, before, step_id=None, goal_id=None,
                   step_started_at=None):
    """限量读取本步已发布的 Monitor 叙述；旧信封必须有不早于步开始的观测窗口。"""
    try:
        with open(Path(path).with_name("monitor_inbox.jsonl"), "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            lines = handle.read(65536).splitlines()
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict) or row.get("event") != "progress" or row.get("tier") != "mid":
                continue
            if (row.get("in_reply_to") or row.get("task_id")) != task_id:
                continue
            if row.get("step_id") is not None:
                if step_id is None or row["step_id"] != step_id:
                    continue
                if goal_id is not None and row.get("goal_id") not in (None, goal_id):
                    continue
            else:
                observed_from = row.get("observed_from")
                if (not isinstance(step_started_at, (int, float)) or not math.isfinite(step_started_at)
                        or not isinstance(observed_from, (int, float)) or not math.isfinite(observed_from)
                        or observed_from < step_started_at or observed_from > before):
                    continue
            stamp = row.get("ts_unix_ms")
            if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp / 1000 > before:
                continue
            text = row.get("summary")
            if not isinstance(text, str) or not text:
                continue
            return {"message_id": row.get("message_id"), "mid_seq": row.get("mid_seq"),
                    "produced_at": stamp / 1000, "observed_from": row.get("observed_from"),
                    "observed_at": row.get("observed_at"), "text": clipped(text, 2048),
                    "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "truncated": len(text.encode("utf-8")) > 2048}
    except OSError:
        pass
    return None


def snapshot_close_evidence(path, document, evidence, *, step_started_at=None):
    """调用方在 plan 锁外读取叙述，并把证据绑定到此前取得的目标快照。"""
    evidence = dict(evidence or {})
    target = target_context(document, evidence.get("task_id"))
    for key in ("step_id", "goal_id", "plan_revision", "correction_episode"):
        evidence.setdefault(key, target[key])
    step = next((s for s in (document or {}).get("steps", [])
                 if s.get("id") == target["step_id"]), {})
    if "monitor_narration" not in evidence:
        evidence["monitor_narration"] = latest_monitor(
            path, task_id=evidence.get("task_id"), before=time.time(),
            step_id=target["step_id"], goal_id=target["goal_id"],
            step_started_at=step.get("started_at", step_started_at))
    return evidence


def make_close_record(step, *, verdict, evidence, closed_at, plan_revision, task_id):
    """归一化已有证据，不推断夹持或物体状态。"""
    evidence = evidence or {}
    output = evidence.get("output") or evidence.get("fields") or {}
    state = {k: copy.deepcopy(evidence.get(k, output.get(k))) for k in STATE_FIELDS
             if k in evidence or k in output}
    correction_count = evidence.get("correction_count")
    if correction_count is None:
        correction_count = step.get("corrections", 0)
    counters = {
        "judge_attempts": evidence.get("judge_attempts"),
        "motion_cycles": evidence.get("motion_cycles"),
        "correction_count": correction_count,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "close_id": str(uuid.uuid4()), "task_id": task_id,
        "goal_id": step.get("goal_id"), "step_id": step.get("id"),
        "instruction": clipped(step.get("instruction"), 600),
        **({"instruction_zh": clipped(step["instruction_zh"], 600)} if step.get("instruction_zh") else {}),
        "verdict": verdict, "reason": clipped(evidence.get("reason"), 2048),
        # 候选来源（judge）之外，谁批准了这次结束、依据是什么；大脑依据为中文自然语言。
        **({"review": copy.deepcopy(evidence["review"])} if evidence.get("review") else {}),
        "closed_at": closed_at, "plan_revision": plan_revision,
        "target_plan_revision": evidence.get("plan_revision"),
        "correction_episode": evidence.get("correction_episode"),
        "judge": evidence.get("judge") or evidence.get("source") or "unknown",
        "provenance": evidence.get("provenance", "judge"),
        "judge_id": evidence.get("judge_id"), "request_id": evidence.get("request_id"),
        "source_event_id": evidence.get("event_id"),
        **({"missing_source": True} if evidence.get("missing_source") else {}),
        "authority_epoch": evidence.get("authority_epoch"),
        "runtime_revision": evidence.get("runtime_revision"),
        "observation": {
            "id": evidence.get("observation_id"),
            "refs": copy.deepcopy(evidence.get("observation_refs") or []),
            "snap_ts": evidence.get("snap_ts"), "snap_md5": evidence.get("snap_md5"),
            "snap_ts_source": evidence.get("snap_ts_source"),
            "left_ts_unix_ms": evidence.get("snap_left_ts_unix_ms"),
            "right_ts_unix_ms": evidence.get("snap_right_ts_unix_ms"),
            "observed_at": evidence.get("observed_at"),
            "triggered_at_unix_ms": evidence.get("triggered_at_unix_ms"),
            "confirmed_at_unix_ms": evidence.get("confirmed_at_unix_ms"),
        },
        "structured_state": state,
        "monitor_narration": copy.deepcopy(evidence.get("monitor_narration")),
        "counters": counters,
        # 保留扁平兼容字段，供已有报告消费者使用。
        "corrections": correction_count,
    }


def close_event(record):
    """event_id 固定为收据 close_id；source_event_id 是产生判定的原事件 id。"""
    return {"phase": "watcher_step_close", "event_id": record["close_id"],
            "source_event_id": record.get("source_event_id"),
            "task_id": record["task_id"], "step_id": record["step_id"],
            "goal_id": record["goal_id"], "plan_revision": record["plan_revision"],
            "target_plan_revision": record["target_plan_revision"],
            "correction_episode": record["correction_episode"],
            "judge": record["judge"], "judge_id": record["judge_id"],
            "request_id": record["request_id"], "observation_id": record["observation"]["id"],
            "ts": record["closed_at"], "verdict": record["verdict"],
            "reason": record["reason"], "close": copy.deepcopy(record)}


def effective_close(step):
    """原收据不可变；有显式覆盖时，最后一份追加收据表示当前人工裁定。"""
    overrides = step.get('close_overrides') or []
    return overrides[-1] if overrides else step.get('close')


DEFAULT_FIELDS = frozenset({"active_step", "completed_steps", "recent_events"})
VERDICT_ZH = {"complete": "此前判定完成", "error": "此前判定出错"}
PROJECTION_FIELDS = DEFAULT_FIELDS | {"task"}


def estimate_tokens(value):
    """确定性预算估算：中文每字 1，其他文本按空白分词；JSON 容器及键值分隔计开销。

    这是稳定的预算单位，不冒充任一模型 tokenizer 的精确结果。
    """
    if isinstance(value, dict):
        return 2 + sum(estimate_tokens(k) + estimate_tokens(v) + 2 for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return 2 + sum(estimate_tokens(v) + 1 for v in value)
    if isinstance(value, str):
        return len(re.findall(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]|[^\s\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]+", value))
    return 1


def working_memory(document, events=(), *, fields=DEFAULT_FIELDS,
                   max_steps=3, max_events=20, max_bytes=4096, max_tokens=1024):
    """按字段装配历史投影；task 仅供显式启用的 M1 消融臂使用。

    当前 goal 不带 verdict/reason。双预算包含 notice 和 budget 本身；先删事件，
    再删最旧已结束步骤，必要字段仍放不下时明确报错，不悄悄超预算。
    """
    if min(max_steps, max_events, max_bytes, max_tokens) < 0:
        raise ValueError("memory budgets must be nonnegative")
    fields = frozenset(fields)
    if fields - PROJECTION_FIELDS:
        raise ValueError("unknown memory fields: " + ", ".join(sorted(fields - PROJECTION_FIELDS)))
    budget = {"limit_tokens": max_tokens, "limit_bytes": max_bytes, "truncated": [], "missing": []}
    def mark(kind, field):
        if field not in budget[kind]:
            budget[kind].append(field)
    def text(value, field):
        result = clipped(value, 600)
        if result != str(value or ""):
            mark("truncated", field)
        return result
    if not document:
        mark("missing", "document")
    document = document or {}
    steps = document.get("steps") or []
    active = next((s for s in steps if s.get("id") == document.get("active")), {})
    ended = [s for s in steps if s.get("status") in ("complete", "error")
             and s.get("id") != active.get("id")
             and (not active.get("goal_id") or s.get("goal_id") != active.get("goal_id"))]
    goals = {s.get("goal_id") for s in ended if s.get("goal_id")}
    surface = {"memory_notice": HISTORY_NOTICE}
    if "task" in fields:
        surface["task"] = text(document.get("task"), "task")
        if not document.get("task"):
            mark("missing", "task")
    if "active_step" in fields:
        # 当前步保留 VLA 实际执行的英文原文，中文对照并列给出。
        surface["active_step"] = {"step_id": active.get("id"), "goal_id": active.get("goal_id"),
                                  "instruction": text(active.get("instruction"), "active_step.instruction"),
                                  **({"instruction_zh": text(active["instruction_zh"], "active_step.instruction_zh")}
                                     if active.get("instruction_zh") else {}),
                                  "status": active.get("status"),
                                  "correction_episode": (document.get("correction") or {}).get("episode")}
        if not active:
            mark("missing", "active_step")
    if "completed_steps" in fields:
        selected = ended[-max_steps:] if max_steps else []
        if len(selected) < len(ended):
            mark("truncated", "completed_steps")
        surface["completed_steps"] = [
            {"step_id": s.get("id"), "goal_id": s.get("goal_id"),
             # 已结束步骤只需说明做过什么：中文对照优先，旧计划没有时回退英文原文。
             "instruction": text(s.get("instruction_zh") or s.get("instruction"), "completed_steps.instruction"),
             "verdict": VERDICT_ZH.get(s["status"], "此前判定结束"),
             "close_id": (effective_close(s) or {}).get("close_id")}
            for s in selected]
        if any(not s.get("close") for s in selected):
            mark("missing", "completed_steps.close")
    if "recent_events" in fields:
        recent, seen = [], set()
        if events is None:
            mark("missing", "recent_events")
        for item in events or ():
            if not isinstance(item, dict):
                continue
            row = item.get("data", item)
            if not isinstance(row, dict):
                continue
            record = row.get("close") or {}
            event_id = row.get("event_id")
            # 只投影 close 溯源，reward 与 takeover 不能作完成证明。
            if (row.get("phase") != "watcher_step_close" or row.get("goal_id") not in goals
                    or not event_id or event_id in seen):
                continue
            seen.add(event_id)
            recent.append({"event_id": event_id, "goal_id": row.get("goal_id"),
                           "kind": "step_close", "closed_at": record.get("closed_at"),
                           "plan_revision": row.get("plan_revision")})
        surface["recent_events"] = recent[-max_events:] if max_events else []
        if len(surface["recent_events"]) < len(recent):
            mark("truncated", "recent_events")
    surface["budget"] = budget
    while (len(json.dumps(surface, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > max_bytes
           or estimate_tokens(surface) > max_tokens):
        if surface.get("recent_events"):
            surface["recent_events"].pop(0)
            mark("truncated", "recent_events")
        elif surface.get("completed_steps"):
            surface["completed_steps"].pop(0)
            mark("truncated", "completed_steps")
        else:
            raise ValueError("memory budget cannot fit the required fields and history notice")
    return surface

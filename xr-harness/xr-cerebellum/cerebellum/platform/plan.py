#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Instruction plan (指令清单) — the run-local step-sequencer state file.

One JSON file per run (<RUNS_ROOT>/<task_id>/plan.json): the server creates it
at launch; the JUDGE process advances steps and injects/clears corrections,
while the runtime API may atomically edit the active/pending instruction queue
under a revision-checked sidecar lock. motion_loop is a pure reader that
re-loads it at every cycle boundary to resolve which instruction governs the
next VLA inference — the "hot swap" channel. The VLA infer call is stateless per
cycle, so swapping the instruction text mid-run costs nothing and restarts
nothing.

Wire format (schema_version 1):

    {
      "schema_version": 1,
      "task": "把香蕉放进碗里",          # overall goal (context-only); may be ""
      "has_motion": true,                # false in run_mode=watcher (no loop reads back:
                                         #  correction injection is judge-side log-only)
      "steps": [
        {"id": 1, "instruction": "抓取香蕉", "status": "active", "corrections": 0},
        {"id": 2, "instruction": "放进碗里", "status": "pending", "corrections": 0}
      ],
      "active": 1,                        # 1-based id of the step being executed
      "correction": null,                 # or {"instruction", "reason", "episode",
                                          #      "depth", "budget_cycles", "step",
                                          #      "applied_at"}; a nested correction
                                          #      replaces this entry (no stack)
      "updated_at": 1700000000.0
    }

Invariants:
  - at most one step is "active"; steps before it are "complete" (or "error" on
    the terminal one), steps after it are "pending";
  - exactly-one correction entry at a time; it belongs to the active step. A
    correction raised while another correction is active replaces the overlay
    in place (the depth is diagnostic only), so clearing any correction always
    restores the original active-step instruction directly. The judge clears
    it after a confirmed correction ``complete`` or when its cycle budget is
    spent (motion_loop never clears it — single writer);
  - every write is ATOMIC (tmp file + os.replace), so the loop's lock-free
    reads either see a complete old version or a complete new one.  Runtime
    Agent edits additionally use ``plan.lock`` and a monotonic ``revision``
    compare-and-swap field;
  - every reader treats absent/corrupt as None and falls back to its launch
    instruction — the plan file is an optimization channel, never a hard
    dependency.
"""
from __future__ import annotations

import json
import copy
import contextlib
import file_lock
import os
import tempfile
import time
import uuid

import memory_l1

PLAN_SCHEMA_VERSION = 1
PLAN_MAX_STEPS = 20
PLAN_MAX_STEP_LEN = 200
STEP_STATUSES = ("pending", "active", "complete", "error")

# A plan is normally read by the motion loop and the watcher while an operator
# (or another Agent) may edit it through the platform API.  ``os.replace`` keeps
# individual reads tear-free, while this sidecar lock serializes read/modify/
# write transactions across those independent processes.  The lock is kept in
# a stable sibling file rather than on ``plan.json`` itself because replacing
# the JSON inode would otherwise release the lock for a concurrent writer.
def lock_path(path):
    """Return the sidecar lock path for a plan file."""
    path = os.fspath(path)
    if path.endswith(".json"):
        return path[:-5] + ".lock"
    return path + ".lock"


@contextlib.contextmanager
def locked(path):
    """Cross-process exclusive plan lock.

    The lock file is deliberately never removed: a stale lock file is harmless
    and an interrupted process releases the kernel lock automatically.
    """
    sidecar = lock_path(path)
    parent = os.path.dirname(os.path.abspath(sidecar))
    os.makedirs(parent, exist_ok=True)
    with open(sidecar, "a", encoding="utf-8") as handle:
        file_lock.flock(handle, file_lock.LOCK_EX)
        try:
            yield
        finally:
            file_lock.flock(handle, file_lock.LOCK_UN)


def revision(plan):
    """Return a normalized integer revision (old plans default to zero)."""
    try:
        value = int(plan.get("revision") or 0)
    except (AttributeError, TypeError, ValueError):
        value = 0
    return max(0, value)


def validate_instructions(raw, max_steps=PLAN_MAX_STEPS):
    """Normalize a /run `instructions` payload into a list of step strings.

    Raises ValueError (→ 400) on anything outside: an array of 1..max_steps
    non-empty strings, each ≤ PLAN_MAX_STEP_LEN characters after stripping.
    """
    if not isinstance(raw, (list, tuple)) or isinstance(raw, str):
        raise ValueError("instructions 需为字符串数组（收到 %s）" % type(raw).__name__)
    if not 1 <= len(raw) <= max_steps:
        raise ValueError(f"instructions 需含 1~{max_steps} 条指令（收到 {len(raw)} 条）")
    steps = []
    for i, item in enumerate(raw, 1):
        text = str(item or "").strip()
        if not text:
            raise ValueError(f"instructions[{i}] 为空")
        if len(text) > PLAN_MAX_STEP_LEN:
            raise ValueError(
                f"instructions[{i}] 过长（≤{PLAN_MAX_STEP_LEN} 字符，收到 {len(text)}）")
        steps.append(text)
    return steps


STEP_META_FIELDS = ("expected_container", "scene_notes", "completion_conditions", "completion_kind",
                    "instruction_zh", "success_condition", "effect")
COMPLETION_KINDS = ("place", "grasp")   # 证据门的锚点类型（松开 / 抓取）


def validate_step_meta(raw, count):
    """校验 /run 的 ``step_meta``：与 instructions 等长的对象数组，每项可含
    expected_container（目标容器与完成时应有的同类数量）、scene_notes、completion_conditions、completion_kind（place / grasp，证据门锚点）、
    instruction_zh（该步中文对照，只进记忆与回放，不下发 VLA）。
    这些是大脑给 Agent Monitor 的验收声明，不影响执行；缺省返回 None。"""
    if raw in (None, ""):
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != count:
        raise ValueError(f"step_meta 需为与 instructions 等长（{count}）的对象数组")
    result = []
    for index, item in enumerate(raw, 1):
        if item is None:
            result.append({}); continue
        if not isinstance(item, dict):
            raise ValueError(f"step_meta[{index}] 必须是对象")
        unknown = set(item) - set(STEP_META_FIELDS)
        if unknown:
            raise ValueError(f"step_meta[{index}] 含未知字段: " + ", ".join(sorted(unknown)))
        meta = {}
        ec = item.get("expected_container")
        if ec is not None:
            if not isinstance(ec, dict):
                raise ValueError(f"step_meta[{index}].expected_container 必须是对象")
            container = str(ec.get("container") or "").strip()
            if not container or len(container) > 80:
                raise ValueError(f"step_meta[{index}].expected_container.container 需为 1~80 字符")
            try:
                total = int(ec.get("same_class_total")); expected = int(ec.get("expected_count_when_complete"))
            except (TypeError, ValueError):
                raise ValueError(f"step_meta[{index}].expected_container 的数量必须是整数")
            if not 1 <= total <= 20 or not 1 <= expected <= total:
                raise ValueError(f"step_meta[{index}].expected_container 数量越界（1 ≤ expected ≤ total ≤ 20）")
            members = ec.get("members")
            if members is not None and (not isinstance(members, list) or any(not isinstance(m, str) or not m.strip() for m in members)):
                raise ValueError(f"step_meta[{index}].expected_container.members 必须是非空描述字符串数组")
            if members and any(len(m) > 160 for m in members):
                raise ValueError(f"step_meta[{index}].expected_container.members 每条描述 ≤160 字符")
            meta["expected_container"] = {"container": container, "same_class_total": total, "expected_count_when_complete": expected,
                                          "remaining_allowed_outside": total - expected, **({"members": [m.strip() for m in members]} if members else {})}
        notes = item.get("scene_notes")
        if notes is not None:
            notes = str(notes).strip()
            if len(notes) > 500:
                raise ValueError(f"step_meta[{index}].scene_notes 过长（≤500 字符）")
            if notes:
                meta["scene_notes"] = notes
        zh = item.get("instruction_zh")
        if zh is not None:
            zh = str(zh).strip()
            if len(zh) > 200:
                raise ValueError(f"step_meta[{index}].instruction_zh 过长（≤200 字符）")
            if zh:
                meta["instruction_zh"] = zh
        kind = item.get("completion_kind")
        if kind is not None:
            if kind not in COMPLETION_KINDS:
                raise ValueError(f"step_meta[{index}].completion_kind 需为 " + " / ".join(COMPLETION_KINDS))
            meta["completion_kind"] = kind
        conds = item.get("completion_conditions")
        if conds is not None:
            if not isinstance(conds, list) or any(not isinstance(c, dict) for c in conds) or len(conds) > 8:
                raise ValueError(f"step_meta[{index}].completion_conditions 必须是对象数组（≤8）")
            meta["completion_conditions"] = conds
        criterion = item.get("success_condition")
        if criterion is not None:
            if not isinstance(criterion, str) or not 1 <= len(criterion.strip()) <= 400:
                raise ValueError(f"step_meta[{index}].success_condition 需为 1~400 字符")
            meta["success_condition"] = criterion.strip()
        effect = item.get("effect")
        if effect is not None:
            if (not isinstance(effect, dict) or not 1 <= len(effect) <= 4
                    or any(not isinstance(key, str) or not 1 <= len(key.strip()) <= 80
                           or not isinstance(value, str) or not 1 <= len(value.strip()) <= 160
                           for key, value in effect.items())):
                raise ValueError(f"step_meta[{index}].effect 需为有效的任务事实对象")
            meta["effect"] = {key.strip(): value.strip() for key, value in effect.items()}
        result.append(meta)
    return result



# --------------------- 相邻子步重叠提示（2026-09 判定复核） ---------------------
# 真实 run 里出现过这样的计划："把香蕉放到盘子里 → 把香蕉放到桌子上"，而那个盘子
# 就摆在桌上——两条子步的目标关系其实是同一个。判定被迫在两条等价指令之间横跳
# （实测 34s complete、35s mistake、41s complete…），连续票永远凑不够，最后靠人工
# 点完成收尾。计划是操作员的输入，平台不替他们拒绝，但**要把这件事说出来**：
# 创建计划时算一次相邻重叠提示，落进 plan JSON 的 step_warnings，并打一条日志。
PLAN_STOPWORDS = ("the", "a", "an", "把", "到", "在", "the ")



PLAN_VERBS = ("放到", "放入", "放进", "移到", "摆在", "置于",
              "place", "put", "move", "into", "onto")


def _split_at_verb(value):
    """(object part, verb, destination part) - verbs keep the sentence shape."""
    for verb in PLAN_VERBS:
        index = value.find(verb)
        if index > 0:
            return value[:index], verb, value[index + len(verb):]
    return value, "", ""


def _normalize_instruction(text):
    """Lowercase, drop punctuation and spaces - enough for a shape comparison."""
    value = str(text or "").strip().lower()
    for ch in "，。、；：！？,.;:!?()（）\"'“”‘’":
        value = value.replace(ch, "")
    for word in ("把", "onto", "into", "to ", "on ", "the "):
        value = value.replace(word, "")
    return value.replace(" ", "")


def instruction_overlap(first, second):
    """True when two step instructions look like the same goal relation.

    Two shapes are flagged: identical after normalization, and one being a subset
    of the other (same object and nearly the same destination phrase). Genuinely
    different steps - "把香蕉放到盘子里" vs "把所有马克笔放到白色盒子里" - share
    no such prefix and are never flagged.
    """
    a = _normalize_instruction(first)
    b = _normalize_instruction(second)
    if not a or not b:
        return False
    if a == b:
        return True
    if a == b:
        return True
    # 同动作 + 同物体、只有目的地不同：「把香蕉放到盘子里 → 把香蕉放到桌子上」。
    # 这类**不一定是错的**（先把香蕉放盘、再把香蕉放桌是合理顺序），但当前一步的
    # 目的地就在后一步的目的地里/上时（盘子摆在桌上），后一步在第一步完成的那一刻
    # 就已经被满足了——实测那条 run 里判定因此横跳、最后靠人工收尾。所以标出来给
    # 操作员看，由人决定是拆分合理还是重复。
    head_a, verb_a, tail_a = _split_at_verb(a)
    head_b, verb_b, tail_b = _split_at_verb(b)
    if head_a and head_a == head_b and verb_a and verb_b and tail_a != tail_b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 4 and longer.startswith(shorter)


def overlap_warnings(instructions):
    """[(index_of_first_step_1based, first, second)] for overlapping neighbours."""
    steps = [str(text or "") for text in (instructions or [])]
    warnings = []
    for i in range(len(steps) - 1):
        if instruction_overlap(steps[i], steps[i + 1]):
            warnings.append((i + 1, steps[i], steps[i + 1]))
    return warnings


def overlap_note(instructions):
    """Operator-facing one-liner, or "" when nothing overlaps."""
    warnings = overlap_warnings(instructions)
    if not warnings:
        return ""
    parts = ["第 %d 步与第 %d 步的目标关系可能是同一个：%s → %s"
             % (i, i + 1, a, b) for i, a, b in warnings]
    return ("相邻子步可能重复（判定会在两条等价指令之间反复横跳，建议合并或改写）："
            + "；".join(parts))

def new_plan(task, instructions, has_motion, step_meta=None, *, task_is_goal=None):
    now = time.time()
    metas = step_meta or []
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        # Monotonic, client-visible revision used by runtime queue edits.  It
        # is intentionally additive so plans written by older deployments
        # (which have no revision key) remain readable.
        "revision": 0,
        "task": str(task or "").strip(),
        **({"task_is_goal": task_is_goal} if task_is_goal is not None else {}),
        "has_motion": bool(has_motion),
        "steps": [
            {"id": i, "goal_id": str(uuid.uuid4()), "original_order": i, "instruction": text,
             "status": "active" if i == 1 else "pending", "corrections": 0,
             **({"started_at": now} if i == 1 else {}),
             **(metas[i - 1] if i - 1 < len(metas) and metas[i - 1] else {})}
            for i, text in enumerate(instructions, 1)
        ],
        "active": 1,
        "correction": None,
        # 相邻子步重叠提示（可空）：计划照建，只把这个观察摆给操作员与复盘。
        "step_warnings": [note for note in (overlap_note(instructions),) if note],
        "updated_at": now,
    }


def _load_unlocked(path):
    """Read a plan while the caller already owns :func:`locked`."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _write_unlocked(path, plan):
    """Atomic writer used inside a plan lock."""
    ensure_goal_ids(plan)
    fd, tmp = tempfile.mkstemp(
        prefix=".plan-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(plan, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _refresh_snapshot(plan, fresh):
    """按顶层键替换快照，steps 整体赋值，避免无锁读侧遇到空清单。"""
    plan.update(fresh)
    for key in tuple(plan):
        if key not in fresh:
            del plan[key]


def rewrite(path, plan, *, force=False):
    """ATOMIC single-writer write: tmp file in the same dir + os.replace.

    The motion loop reads without locks; a torn write would surface as a None
    load and one cycle of fallback instruction. os.replace makes that impossible.
    Best-effort by contract: returns True/False, never raises."""
    # Keep the existing in-memory object in sync with the durable revision.
    # A watcher can hold a plan snapshot for a few milliseconds while an Agent
    # edits the file through ``mutate``.  Refuse that stale whole-document write
    # instead of letting the old snapshot overwrite the Agent's new instruction;
    # the caller will reload on the next mtime poll.  ``force`` is reserved for
    # launch creation, where reusing a task id intentionally bypasses the stale
    # check for a new run generation.
    try:
        with locked(path):
            current = _load_unlocked(path)
            prior = revision(current) if current is not None else 0
            requested = revision(plan)
            if (current is not None and not force and requested < prior):
                # Refresh the caller's object when possible.  This makes a
                # subsequent watcher operation immediately operate on the
                # winning snapshot even before its next mtime check.
                if isinstance(plan, dict):
                    _refresh_snapshot(plan, current)
                return False
            plan["revision"] = max(prior, requested) + 1
            plan["updated_at"] = time.time()
            _write_unlocked(path, plan)
        return True
    except OSError:
        return False


def create(path, task, instructions, has_motion, step_meta=None, *, task_is_goal=None):
    """Server-side launch creation. Returns the plan (also persisted)."""
    plan = new_plan(task, instructions, has_motion, step_meta=step_meta, task_is_goal=task_is_goal)
    # A task id may be deliberately rerun.  This is a new generation, so allow
    # the launch writer to replace the old document while still advancing the
    # revision past the previous generation (old clients cannot accidentally
    # pass a stale CAS token into the new run).
    rewrite(path, plan, force=True)
    return plan


def load(path):
    """Best-effort read for consumers (loop per cycle / watchers per judgment).

    None for absent/corrupt/wrong-schema — callers fall back to their launch
    instruction. Correctness lives with the writer; readers never repair."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(plan, dict) or plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        return None
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    ensure_goal_ids(plan)
    return plan


class PlanMutationError(ValueError):
    """A requested runtime plan edit cannot be applied safely."""


class PlanRevisionConflict(PlanMutationError):
    """The caller edited an out-of-date plan snapshot."""

    def __init__(self, expected, actual):
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"plan revision conflict: expected {expected}, current {actual}")


class PlanCloseConflict(PlanMutationError):
    """目标已有不可变收据；与没有成功提交的 CAS 失败分开报告。"""

    def __init__(self, record):
        self.close_id = record['close_id']
        self.verdict = record['verdict']
        self.judge = record['judge']
        super().__init__(f"step already closed: {self.close_id}")

    def payload(self):
        return {'ok': False, 'code': 'plan_close_conflict', 'error': str(self),
                'close_id': self.close_id, 'verdict': self.verdict, 'judge': self.judge}


def close_conflict(document, evidence=None):
    """检查明确请求的目标（或 active）的有效收据，不修改文档。"""
    evidence = evidence or {}
    goal_id = evidence.get('goal_id')
    step_id = evidence.get('step_id', evidence.get('step'))
    for step in (document or {}).get('steps', []):
        if goal_id is not None:
            if step.get('goal_id') != goal_id:
                continue
        elif step.get('id') != (step_id if step_id is not None else document.get('active')):
            continue
        record = memory_l1.effective_close(step)
        if record:
            return PlanCloseConflict(record)
    return None


def mutate(path, callback, *, expected_revision=None):
    """Run one atomic read/modify/write transaction on a plan.

    ``callback`` receives the freshly loaded plan and may mutate it in place;
    its return value is returned alongside the persisted plan.  A callback may
    raise :class:`PlanMutationError` to abort without writing.  The optional
    revision check gives remote Agents a compare-and-swap guard against
    accidentally overwriting a newer step transition.

    Returns ``(plan, callback_result)``.  Missing/corrupt plans return
    ``(None, None)`` so callers can map that to a clean 404/409 response.
    """
    with locked(path):
        plan = _load_unlocked(path)
        if plan is None or plan.get("schema_version") != PLAN_SCHEMA_VERSION:
            return None, None
        actual = revision(plan)
        if expected_revision is not None and int(expected_revision) != actual:
            raise PlanRevisionConflict(int(expected_revision), actual)
        ensure_goal_ids(plan)
        result = callback(plan)
        ensure_goal_ids(plan)
        # Callback returning False is a convenient no-op signal; still return
        # the current snapshot without bumping its revision.
        if result is False:
            return plan, result
        plan["revision"] = actual + 1
        plan["updated_at"] = time.time()
        _write_unlocked(path, plan)
        return plan, result


def validate_edit_instructions(raw, *, allow_empty=False):
    """Validate step text supplied by the runtime queue API.

    Unlike :func:`validate_instructions`, this helper can accept an empty list
    for ``replace_pending``/``clear_pending``.  Empty strings are never silently
    discarded: an Agent editing a queue should get a deterministic 400 rather
    than accidentally dropping a step.
    """
    if not isinstance(raw, (list, tuple)) or isinstance(raw, str):
        raise PlanMutationError("instructions 需为字符串数组")
    if not allow_empty and not raw:
        raise PlanMutationError("instructions 不能为空")
    if len(raw) > PLAN_MAX_STEPS:
        raise PlanMutationError(
            f"instructions 最多 {PLAN_MAX_STEPS} 条（收到 {len(raw)} 条）")
    result = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, str):
            raise PlanMutationError(f"instructions[{index}] 必须是字符串")
        text = item.strip()
        if not text:
            raise PlanMutationError(f"instructions[{index}] 不能为空")
        if len(text) > PLAN_MAX_STEP_LEN:
            raise PlanMutationError(
                f"instructions[{index}] 过长（≤{PLAN_MAX_STEP_LEN} 字符）")
        result.append(text)
    return result


def _step_index(plan, step_id):
    """Resolve the public 1-based step id to an index, or raise cleanly."""
    steps = plan.get("steps") or []
    try:
        value = int(step_id)
    except (TypeError, ValueError):
        raise PlanMutationError("step_id 必须是正整数")
    if value < 1 or value > len(steps):
        raise PlanMutationError(f"step_id 不存在: {value}")
    return value - 1


def edit(plan, operation, *, step_id=None, instruction=None,
         instructions=None, task=None):
    """Apply one safe queue edit to an already loaded plan.

    Supported operations:

    ``update``/``switch``
        Replace one active or pending step's instruction.  When ``step_id`` is
        omitted, the current active step is selected (the common seamless
        switch path).
    ``append``
        Append one or more pending steps, preserving all existing ids.
    ``replace_pending``/``clear_pending``
        Replace (or clear) the not-yet-executed suffix while retaining completed
        history and the current active step.
    ``replace``
        Replace the active instruction and the entire pending suffix in one
        operation; completed history remains immutable.
    ``remove``
        Remove one pending step (or the last pending step when omitted).

    The function deliberately refuses edits to completed steps and to a plan
    with an active correction overlay.  The latter avoids an Agent racing the
    human correction channel and silently losing the operator's detour.
    It returns a small change descriptor for audit/UI use.
    """
    op = str(operation or "").strip().lower().replace("-", "_")
    aliases = {"set": "update", "replace_step": "update",
               "hot_swap": "switch", "add": "append",
               "replace_queue": "replace", "clear": "clear_pending"}
    op = aliases.get(op, op)
    allowed = {"update", "switch", "append", "replace_pending",
               "clear_pending", "replace", "remove"}
    if op not in allowed:
        raise PlanMutationError(
            "operation 需为 update、switch、append、replace_pending、replace、remove")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PlanMutationError("plan 没有可编辑步骤")
    active = plan.get("active")
    if not isinstance(active, int) or not 1 <= active <= len(steps):
        raise PlanMutationError("plan 的 active 步无效")
    if plan.get("correction") is not None:
        raise PlanMutationError("纠偏进行中，暂不能修改任务队列；请先结束纠偏")

    # Preserve the old task text unless explicitly changed.  This is useful for
    # Agents that only know the instruction they are switching.
    if task is not None:
        if not isinstance(task, str):
            raise PlanMutationError("task 必须是字符串")
        task_text = task.strip()[:300]
        plan["task"] = task_text
        plan["task_is_goal"] = bool(task_text)

    def text_arg(value=None):
        value = instruction if value is None else value
        if not isinstance(value, str) or not value.strip():
            raise PlanMutationError("instruction 不能为空")
        text = value.strip()
        if len(text) > PLAN_MAX_STEP_LEN:
            raise PlanMutationError(
                f"instruction 过长（≤{PLAN_MAX_STEP_LEN} 字符）")
        return text

    if op in ("update", "switch"):
        idx = active - 1 if step_id is None else _step_index(plan, step_id)
        status = str(steps[idx].get("status") or "pending")
        if status not in ("active", "pending"):
            raise PlanMutationError("已完成步骤不可修改")
        before = str(steps[idx].get("instruction") or "")
        after = text_arg()
        steps[idx]["instruction"] = after
        if after != before:
            steps[idx].pop("success_condition", None)
            steps[idx].pop("effect", None)
        return {"operation": op, "step_id": idx + 1,
                "before": before, "instruction": after}

    if op == "append":
        raw = instructions
        if raw is None:
            raw = [instruction]
        additions = validate_edit_instructions(raw)
        if len(steps) + len(additions) > PLAN_MAX_STEPS:
            raise PlanMutationError(
                f"步骤总数不能超过 {PLAN_MAX_STEPS}")
        for text in additions:
            steps.append({"id": len(steps) + 1, "goal_id": str(uuid.uuid4()), "original_order": None, "instruction": text,
                          "status": "pending", "corrections": 0})
        return {"operation": op, "added": additions,
                "step_ids": list(range(len(steps) - len(additions) + 1,
                                        len(steps) + 1))}

    if op in ("replace_pending", "clear_pending"):
        raw = [] if op == "clear_pending" else instructions
        pending = validate_edit_instructions(raw, allow_empty=True)
        completed_and_active = steps[:active]
        # Existing completed/active ids are immutable; rebuild only the suffix
        # so IDs stay positional for the motion/watcher consumers.
        new_steps = list(completed_and_active)
        for text in pending:
            new_steps.append({"id": len(new_steps) + 1, "goal_id": str(uuid.uuid4()), "original_order": None, "instruction": text,
                              "status": "pending", "corrections": 0})
        plan["steps"] = new_steps
        return {"operation": op, "removed": max(0, len(steps) - active),
                "added": pending}

    if op == "replace":
        raw = instructions
        if raw is None:
            raise PlanMutationError("replace 需要 instructions 字符串数组")
        replacement = validate_edit_instructions(raw)
        # The first replacement text is the currently executing step; the rest
        # become pending.  Completed history remains as-is.
        old_prefix = steps[:max(0, active - 1)]
        if len(old_prefix) + len(replacement) > PLAN_MAX_STEPS:
            raise PlanMutationError(f"步骤总数不能超过 {PLAN_MAX_STEPS}")
        new_steps = list(old_prefix)
        for index, text in enumerate(replacement, len(new_steps) + 1):
            new_steps.append({"id": index, "goal_id": str(uuid.uuid4()), "original_order": None, "instruction": text,
                              "status": "active" if index == active else "pending",
                              "corrections": 0})
        # If the old active index was beyond the new list, put the first new
        # step at the old active position; validate_edit_instructions guarantees
        # at least one replacement.
        plan["steps"] = new_steps
        plan["active"] = active
        return {"operation": op, "replacement": replacement}

    # remove: only pending steps are removable.  Removing a middle pending step
    # renumbers the suffix, while active/completed ids remain stable.
    pending_ids = list(range(active + 1, len(steps) + 1))
    if not pending_ids:
        raise PlanMutationError("当前没有未执行步骤可删除")
    idx = len(steps) - 1 if step_id is None else _step_index(plan, step_id)
    if idx < active:
        raise PlanMutationError("当前执行中或已完成步骤不可删除")
    removed = steps.pop(idx)
    for number, step in enumerate(steps, 1):
        step["id"] = number
    return {"operation": op, "removed": removed.get("id")}


# ------------------------------ read helpers --------------------------------
def active_step(plan):
    act = plan.get("active")
    steps = plan.get("steps") or []
    if isinstance(act, int) and 1 <= act <= len(steps):
        return steps[act - 1]
    return None


def step_confirmed(step):
    return (step.get("status") == "complete"
            and (memory_l1.effective_close(step) or {}).get("verdict") == "complete")


def confirmed_effects(document):
    """Project task-local facts from canonical step close receipts."""
    facts = {}
    for step in (document or {}).get("steps", []):
        effect = step.get("effect")
        if isinstance(effect, dict) and step_confirmed(step):
            facts.update(effect)
    return facts


def step_count(plan):
    return len(plan.get("steps") or [])


def is_last_step(plan):
    act = plan.get("active")
    return isinstance(act, int) and act >= step_count(plan)


def current_instruction(plan, fallback=""):
    """The text governing the NEXT VLA cycle: the correction overlay wins over
    the active step. mode = correction | step | fallback (plan unreadable)."""
    corr = plan.get("correction")
    if isinstance(corr, dict) and str(corr.get("instruction") or "").strip():
        return str(corr["instruction"]).strip(), "correction"
    step = active_step(plan)
    if step is not None:
        return str(step.get("instruction") or "").strip(), "step"
    return fallback, "fallback"


def judged_instruction(plan, fallback=""):
    """What the JUDGE scores against: ALWAYS the active step's own goal — never
    the correction overlay (a correction is a detour toward the same goal)."""
    step = active_step(plan)
    if step is not None:
        return str(step.get("instruction") or "").strip()
    return fallback


def effective_judged_instruction(plan, fallback=""):
    """The instruction whose state the JUDGE must classify *now*.

    Normal runs are judged against the active step. During a Link correction
    episode the temporary overlay becomes the judge target as well as the VLA
    target. Keeping this helper separate from :func:`judged_instruction`
    preserves the latter's backwards-compatible "base step" meaning for
    callers that need the original goal (reports, plan UI, and correction
    generation context).

    A pending human correction has no instruction yet, so it deliberately
    falls back to the active step; the human watcher owns that hold state.
    """
    current, _mode = current_instruction(plan, fallback)
    return current


# ----------------------------- writer helpers -------------------------------
def close_step(path, plan, verdict, *, evidence=None, advance=False,
               update_status=True, clear_correction=True, emit=None):
    """在已有确认边界通过 CAS 同写状态和收据，不负责判定完成。

    围栏或写入失败返回 (None, None)，已有收据抛 PlanCloseConflict。
    evidence 中已有 monitor_narration（包括 None）时不会再读文件。
    """
    if verdict not in ("complete", "error"):
        return None, None
    staged = copy.deepcopy(plan)
    ensure_goal_ids(staged)
    steps = staged.get("steps") or []
    act = staged.get("active")
    if not isinstance(act, int) or not 1 <= act <= len(steps):
        return None, None
    completed = steps[act - 1]
    evidence = dict(evidence or {})
    conflict = close_conflict(staged, evidence)
    if conflict:
        raise conflict
    # CAS 刷新后的重试仍须指向原判定目标。
    if ((evidence.get("goal_id") is not None and evidence["goal_id"] != completed.get("goal_id"))
            or (evidence.get("step_id", evidence.get("step")) is not None
                and evidence.get("step_id", evidence.get("step")) != act)
            or (evidence.get("plan_revision") is not None
                and evidence["plan_revision"] != revision(staged))
            or ("correction_episode" in evidence
                and evidence["correction_episode"] != (staged.get("correction") or {}).get("episode"))):
        return None, None
    task_id = evidence.get("task_id") or os.path.basename(os.path.dirname(os.path.abspath(path)))
    closed_at = time.time()
    if "monitor_narration" not in evidence:
        evidence["monitor_narration"] = memory_l1.latest_monitor(
            path, task_id=task_id, before=closed_at,
            step_id=completed.get("id"), goal_id=completed.get("goal_id"),
            step_started_at=completed.get("started_at"))
    completed["close"] = memory_l1.make_close_record(
        completed, verdict=verdict, evidence=evidence, closed_at=closed_at,
        plan_revision=revision(staged) + 1, task_id=task_id)
    if update_status:
        completed["status"] = verdict
    if clear_correction:
        staged["correction"] = None
    has_next = advance and verdict == "complete" and act < len(steps)
    if has_next:
        steps[act]["status"] = "active"
        steps[act]["started_at"] = closed_at
        staged["active"] = act + 1
    if not rewrite(path, staged):
        fresh = load(path)
        if fresh is not None:
            _refresh_snapshot(plan, fresh)
            conflict = close_conflict(fresh, {**evidence, 'goal_id': completed.get('goal_id')})
            if conflict:
                raise conflict
        return None, None
    _refresh_snapshot(plan, staged)
    if emit is not None:
        try:
            emit(memory_l1.close_event(completed["close"]))
        except OSError:
            # 审计追加失败时，已提交的 plan 收据仍然保留。
            pass
    return completed, steps[act] if has_next else None


def advance(path, plan, *, evidence=None, emit=None):
    """兼容入口：步骤关闭统一经原子写者提交。"""
    return close_step(path, plan, "complete", advance=True, evidence=evidence, emit=emit)


def override_close(path, plan, verdict, evidence=None, *, emit=None):
    """显式人工覆盖：经 CAS 提交新 revision 和 supersedes 收据后，发布一条关闭事件。

    原 close 保留不动，新收据追加到 close_overrides；不回退 active 或修改纠偏。
    事件沿用 close_event，另带 kind、supersedes、override_event_id 区别普通关闭。
    """
    if verdict not in ('complete', 'error'):
        raise PlanMutationError('override verdict must be complete or error')
    evidence = dict(evidence or {})
    step_id = evidence.get('step_id', plan.get('active'))
    goal_id = evidence.get('goal_id')
    def publish(row):
        if emit is not None:
            emit(row)
        else:
            with open(os.path.join(os.path.dirname(os.path.abspath(path)), 'watcher.log'), 'a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    def apply(current):
        step = next((s for s in current['steps']
                     if (s.get('goal_id') == goal_id if goal_id is not None else s.get('id') == step_id)), None)
        previous = memory_l1.effective_close(step or {})
        if not previous:
            raise PlanMutationError('override requires an existing close receipt')
        now = time.time()
        override_id = str(uuid.uuid4())
        record = memory_l1.make_close_record(
            step, verdict=verdict, closed_at=now, plan_revision=revision(current) + 1,
            task_id=evidence.get('task_id') or previous['task_id'],
            evidence={**evidence, 'judge': 'human', 'plan_revision': revision(current),
                      'event_id': evidence.get('event_id') or override_id})
        record['supersedes'] = previous['close_id']
        record['override_event_id'] = override_id
        step.setdefault('close_overrides', []).append(record)
        step['status'] = verdict
        return step
    try:
        updated, completed = mutate(path, apply, expected_revision=revision(plan))
    except (PlanRevisionConflict, OSError):
        fresh = load(path)
        if fresh is not None:
            _refresh_snapshot(plan, fresh)
        return None, None
    if updated is None:
        return None, None
    _refresh_snapshot(plan, updated)
    record = memory_l1.effective_close(completed)
    try:
        publish({**memory_l1.close_event(record), 'kind': 'human.close_override',
                 'supersedes': record['supersedes'], 'override_event_id': record['override_event_id']})
    except OSError:
        # 审计追加失败时保留已提交收据；事件与 plan 尚未构成同一事务。
        pass
    return completed, None


def corrections_used(plan, step_id=None):
    """How many correction episodes this step (default: the active one) has
    already consumed — the per-step guardrail against correction loops."""
    steps = plan.get("steps") or []
    if step_id is None:
        step_id = plan.get("active")
    if isinstance(step_id, int) and 1 <= step_id <= len(steps):
        return int(steps[step_id - 1].get("corrections") or 0)
    return 0


def inject_pending_correction(path, plan, reason, judge="human"):
    """Attach a PENDING correction overlay (no instruction yet) — the human
    correction's hold state: the motion loop cancels its in-flight chunk and idles
    (no inference) until the operator either fills the instruction (fill_correction)
    or cancels (clear_correction). Counts as one episode on the active step."""
    step = active_step(plan)
    if step is None:
        return None
    previous = plan.get("correction")
    try:
        depth = int(previous.get("depth") or 0) + 1 \
            if isinstance(previous, dict) else 1
    except (TypeError, ValueError):
        depth = 1
    step["corrections"] = int(step.get("corrections") or 0) + 1
    episode = {
        "instruction": "",
        "reason": str(reason or "").strip()[:200],
        "episode": step["corrections"],
        "depth": depth,
        "step": step["id"],
        "budget_cycles": None,       # human-decided: no cycle cap, 恢复 click clears
        "pending": True,
        "judge": judge,
        "applied_at": time.time(),
    }
    plan["correction"] = episode
    if not rewrite(path, plan):
        return None
    return episode


def fill_correction(path, plan, instruction):
    """Fill a pending overlay with the operator's correction instruction — the
    motion loop's next cycle hot-swaps to it (same channel as Link's inject).

    An empty instruction is legal (correction_reason_required=false commits a
    "" overlay): it is marked ``empty`` so downstream readers can tell a
    deliberate no-detour episode from one still being typed.
    """
    corr = plan.get("correction")
    if not isinstance(corr, dict):
        return None
    text = str(instruction or "").strip()[:PLAN_MAX_STEP_LEN]
    corr["instruction"] = text
    corr["pending"] = False
    corr["empty"] = not text
    corr["applied_at"] = time.time()
    if not rewrite(path, plan):
        return None
    return corr


def correction_pending(plan):
    """True while an overlay waits for the operator's instruction (hold state).

    Only a *pending* overlay holds: one explicitly committed empty
    (pending=False, see fill_correction) is a completed no-detour episode, not
    a hold.
    """
    corr = plan.get("correction")
    return (isinstance(corr, dict)
            and corr.get("pending") is not False
            and not str(corr.get("instruction") or "").strip())


def inject_correction(path, plan, instruction, reason, budget_cycles):
    """Attach (or replace) a correction overlay to the ACTIVE step and persist.

    ``budget_cycles=None`` leaves completion to an explicit harness decision.
    Replacement is intentional: if a correction itself is judged ``mistake``,
    the newly generated detour supersedes the old one. Once any detour is
    complete, clearing this single overlay therefore returns directly to the
    original active-step instruction instead of unwinding a nested stack.
    """
    step = active_step(plan)
    if step is None:
        return None
    previous = plan.get("correction")
    try:
        depth = int(previous.get("depth") or 0) + 1 \
            if isinstance(previous, dict) else 1
    except (TypeError, ValueError):
        depth = 1
    step["corrections"] = int(step.get("corrections") or 0) + 1
    episode = {
        "instruction": str(instruction).strip()[:PLAN_MAX_STEP_LEN],
        "reason": str(reason or "").strip()[:200],
        "episode": step["corrections"],
        "depth": depth,
        "step": step["id"],
        "budget_cycles": None if budget_cycles is None else max(1, int(budget_cycles or 1)),
        "applied_at": time.time(),
    }
    plan["correction"] = episode
    if not rewrite(path, plan):
        return None
    return episode


def clear_correction(path, plan):
    """Remove the overlay (back-on-track or budget spent). Returns the removed
    entry or None when there was nothing to clear."""
    episode = plan.get("correction")
    if episode is None:
        return None
    plan["correction"] = None
    if not rewrite(path, plan):
        return None
    return episode


def ensure_goal_ids(document):
    """Keep stable goal identities separate from the executor's positional step IDs."""
    for step in document.get("steps", []):
        step.setdefault("goal_id", f"legacy-{step['id']}")
        step.setdefault("original_order", step["id"])


def reconcile_goals(document, completed, remaining, *, evidence, reason, operation_id):
    """Confirm goals and rebuild the remaining queue in one Plan transaction.

    Existing completed history is immutable. Every unfinished goal must occur
    exactly once in completed or remaining; dependencies refer to goal IDs.
    """
    ensure_goal_ids(document)
    steps = document["steps"]
    by_id = {s["goal_id"]: s for s in steps}
    if len(by_id) != len(steps):
        raise PlanMutationError("duplicate goal IDs")
    if any(s["status"] == "error" for s in steps):
        raise PlanMutationError("cannot reconcile a failed Plan")
    if not isinstance(completed, list) or not isinstance(remaining, list):
        raise PlanMutationError("completed_goal_ids and remaining_goal_ids must be arrays")
    ids = completed + remaining
    if any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
        raise PlanMutationError("goal IDs must be unique strings")
    pending = {s["goal_id"] for s in steps if s["status"] != "complete"}
    if set(ids) != pending:
        raise PlanMutationError("every unfinished goal must appear exactly once")
    current = active_step(document)
    if (document.get("correction") and not correction_pending(document)
            and current and current["goal_id"] not in completed):
        raise PlanMutationError("active correction must be verified complete before reconciliation")
    previous_correction = dict(document["correction"]) if document.get("correction") else None
    history = [s for s in steps if s["status"] == "complete"]
    satisfied = {s["goal_id"] for s in history}
    for goal_id in ids:
        deps = by_id[goal_id].get("depends_on", [])
        if not isinstance(deps, list) or not set(deps) <= satisfied:
            raise PlanMutationError("goal dependency is not satisfied in requested order")
        satisfied.add(goal_id)
    before = [{"goal_id": s["goal_id"], "id": s["id"], "status": s["status"], "instruction": s["instruction"]} for s in steps]
    now = time.time()
    for goal_id in completed:
        step = by_id[goal_id]
        step["status"] = "complete"
        step["completion"] = {"confirmed_at": now, "observed_at": evidence["observed_at"],
                              "evidence_id": evidence["id"], "reason": reason,
                              "while_goal_id": current["goal_id"] if current else None,
                              "kind": "reviewed" if current and goal_id == current["goal_id"] else "early"}
        history.append(step)
    queue = [by_id[i] for i in remaining]
    for i, step in enumerate(queue):
        step["status"] = "active" if i == 0 else "pending"
        if i == 0 and (current is None or step['goal_id'] != current['goal_id']):
            step['started_at'] = now
    document["steps"] = history + queue
    for i, step in enumerate(document["steps"], 1):
        step["id"] = i
    document["active"] = len(history) + 1 if queue else len(history)
    document["correction"] = None
    document["execution_epoch"] = int(document.get("execution_epoch", 0)) + 1
    change = {"operation_id": operation_id, "confirmed_at": now, "reason": reason,
              "evidence": evidence, "before": before, "previous_correction": previous_correction,
              "completed_goal_ids": completed, "remaining_goal_ids": remaining,
              "active_goal_id": remaining[0] if remaining else None,
              "steps": [dict(s) for s in document["steps"]]}
    document.setdefault("reconciliations", []).append(change)
    return change

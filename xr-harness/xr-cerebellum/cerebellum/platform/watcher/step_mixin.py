#!/usr/bin/env python3
'''子步推进（StepMixin）：确认 complete 后原子推进 plan，不改 stop 哨兵。

从 watcher.py（2026-09 拆分）平移。非最后一步 → 原子推进并重置判定窗口；最后一步 →返回 False 交调用方走常规终局。影子模式（--no-enforce-stop）不推进——观察者无物理影响。
'''

import copy
import memory_l1
import threading
import time

from . import core

import plan as instruction_plan

class StepMixin:
    '''指令清单子步推进与逐步邮件（原 watcher.py 1459-1536 段）。'''

    def _advance_step(self, res, reason):
        """contract §4.2：确认 complete 且非最后一步 → 原子推进 plan 的 active 步，
        **不写 stop 哨兵、不停 VLA**。返回 True = 已推进（run 继续）；False = 最后
        一步（caller 走常规终局路径，同步把最后一步标 complete）。"""
        # CAS 失败后最多重试一次；证据始终保留首次读取的目标身份。
        completed = nxt = None
        total = 0
        evidence = dict(res or {})
        evidence.setdefault("task_id", getattr(self.args, "task_id", ""))
        evidence.setdefault("judge", "model")
        evidence.setdefault("reason", reason)
        for _attempt in range(2):
            self._refresh_plan_if_changed()
            with self._plan_lock:
                snapshot = copy.deepcopy(self._plan)
            if snapshot is None:
                return False
            evidence = memory_l1.snapshot_close_evidence(
                self.plan_file, snapshot, evidence,
                step_started_at=self._step_started_at)
            with self._plan_lock:
                plan = self._plan
                if plan is None:
                    return False
                total = core.instruction_plan.step_count(plan)
                last = core.instruction_plan.is_last_step(plan)
                try:
                    completed, nxt = core.instruction_plan.close_step(
                        self.plan_file, plan, "complete", evidence=evidence,
                        advance=not last, emit=core.log)
                except instruction_plan.PlanCloseConflict as exc:
                    core.log({'phase': 'watcher_close_conflict', **exc.payload()})
                    return False
            if completed is not None and last:
                return False
            if completed is not None and nxt is not None:
                break
            # 重新载入胜出的版本，旧判定的目标身份仍由 evidence 围栏约束。
            fresh = core.instruction_plan.load(self.plan_file)
            if fresh is not None:
                with self._plan_lock:
                    self._plan = fresh
        if completed is None or nxt is None:
            return False
        self._step_history.append({
            "id": completed["id"], "instruction": completed["instruction"],
            "verdict": "complete", "reason": reason,
            "elapsed_s": round(time.time() - self._step_started_at, 1),
            "corrections": completed.get("corrections") or 0,
        })
        self._step_started_at = time.time()
        self._episode = None
        self._prev_judge_snap = None  # no cross-target temporal-release evidence
        self._mistake_latched = False
        self._rearm_streak = None  # 新子步重新武装（纠偏预算本身按步计）
        # New sub-step: arm the capture producer.  The next physical frame after
        # the transition is the step's INITIAL; latching ``_latest_snapshot`` here
        # would accidentally use the previous step's terminal frame.
        self._set_initial_target(nxt.get("id"), None, capture=True)
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.set_instruction(nxt["instruction"], instruction_context={
                "step_id": nxt.get("id"), "goal_id": nxt.get("goal_id")})
        advance_event = {
            "phase": "watcher_step_advance", "seq": res["seq"],
            "completed_step": completed["id"], "step": nxt["id"], "total": total,
            "instruction": nxt["instruction"], "reason": reason,
        }
        # Model-driven advancement keeps its historical immediate emission.
        # Human-assist advancement is deferred until the preceding
        # watcher_judge event has been emitted, so the timeline reads cause →
        # effect and not the other way around.
        for key in ("judge", "source", "assist_seq", "triggered_by"):
            if key in res and res[key] is not None:
                advance_event[key] = res[key]
        if res.get("_defer_event"):
            queue = getattr(self, "_deferred_assist_events", None)
            if queue is None:
                queue = self._deferred_assist_events = []
            queue.append(advance_event)
        else:
            core.log(advance_event)
        self._send_step_mail(completed, nxt, total)
        return True

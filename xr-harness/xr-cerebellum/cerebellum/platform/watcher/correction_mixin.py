#!/usr/bin/env python3
'''纠偏车道（CorrectionMixin）：确认 mistake 后生成并注入一条短纠偏指令。

从 watcher.py（2026-09 拆分）平移。纠偏是独立快路径（thinking 关、小预算），只由收集侧在穿越点触发，不进判定 worker 池；纠偏 episode 用 cycle 预算 + 时间兜底收口，完成即恢复原步，无嵌套栈。
'''

import json
import string
import time
import urllib.error

from . import core
from .prompting import _labeled_img

CORRECTION_PROMPT = """You are the QUICK-CORRECTION lane of a dual-arm robot runtime.
Overall task (context): "$task".
Original active sub-step goal: "$original_instruction".
The temporary instruction currently being executed is: "$instruction".
But judging keeps reporting a MISTAKE — the current action does not fit the
instruction's goal: $reason

Structured evidence from the triggering judge vote:
$evidence_json

Look at the CURRENT camera views and write ONE short physical correction command
that puts the scene back on track for the sub-step (e.g. release the wrong
object back onto the table; take the object out of the wrong container).

Rules:
- Output STRICT JSON only: {"correction": "<one short action sentence>"}.
- The correction is a single pick / place / release / move action the robot can
  start executing RIGHT NOW, in the SAME language as the sub-step text.
- Under 30 characters. No explanation, no alternatives, no reasoning.
- Only correct a positively identified wrong object or wrong destination. If the
  evidence is uncertain, the object is merely hidden, or no safe physical
  correction is supported by CURRENT views, answer {"correction": ""}.
- If the images show the mistake is already resolved, or no physical correction
  exists (the scene is truly broken), answer {"correction": ""}.
"""


class CorrectionMixin:
    '''mistake 确认后的纠偏生成/注入/收口（原 watcher.py 1235-1457 段）。'''

    def _generate_correction(self, reason, evidence=None):
        """K3 纠偏 lane（contract §4.2）：确认 mistake → 用当前三路画面生成一条短小的
        物理纠偏指令。快路径：thinking 关、小预算、判决独立；**任何失败返回空串，判定
        循环不受影响**。单次调用是昂贵的（~1-4s），因此只由 collector 在穿越点触发，
        不进 judge worker 池。

        整个函数体裹在 try 里：纠偏是附加能力，它的任何一步（画面标注 / prompt 拼装 /
        模型往返）都不许把 judge collector 线程带下水。2026-09 实测崩过一次——
        画面标注函数少传 label 抛 TypeError 逃出本函数，collector 线程死，整条 run
        后半程再无判定。
        """
        try:
            return self._generate_correction_inner(reason, evidence)
        except Exception as exc:
            self._correction_unavailable(reason, evidence, "internal_error",
                                         "纠偏准备失败", error=type(exc).__name__)
            return ""

    @staticmethod
    def _correction_unavailable(reason, evidence, code, note, *, skipped=False, **details):
        event = "watcher_correction_skipped" if skipped else "watcher_correction_failed"
        if code == "internal_error":
            event = "watcher_correction_error"
        core.log({"phase": event, "reason_code": code, "note": note, "reason": reason,
                  "seq": (evidence or {}).get("seq"), **details})
        return ""

    def _generate_correction_inner(self, reason, evidence=None):
        def unavailable(code, note, **details):
            return self._correction_unavailable(reason, evidence, code, note, **details)

        snap = self._latest()
        if snap is None:
            return unavailable("no_snapshot", "没有可用的当前画面", skipped=True)
        current = self._judged_text()
        base = self._base_judged_text()
        prompt_text = string.Template(CORRECTION_PROMPT).safe_substitute(
            instruction=current,
            original_instruction=base,
            task=self.args.task or base,
            reason=reason,
            evidence_json=json.dumps({
                "state": (evidence or {}).get("state", "mistake"),
                "action_match": (evidence or {}).get("action_match"),
                "current_held_object": (evidence or {}).get("current_held_object", "uncertain"),
                "named_objects_located": (evidence or {}).get("named_objects_located", ""),
                "outside_target_count": (evidence or {}).get("outside_target_count"),
                "direct_placement_evidence": (
                    evidence or {}).get("direct_placement_evidence")},
                ensure_ascii=False, separators=(",", ":")))
        # 与判定 lane 同款：角色烧进像素（模型能分清哪张是前视、哪张是腕部）；
        # 时间标签留空——纠偏只看「现在怎么救」，不看相对时刻。
        content = [_labeled_img(snap["front"], "CURRENT / FRONT / NOW", current=True),
                   _labeled_img(snap["left"], "CURRENT / LEFT WRIST / NOW", current=True),
                   _labeled_img(snap["right"], "CURRENT / RIGHT WRIST / NOW", current=True),
                   {"type": "text", "text": prompt_text}]
        try:
            text, infer_s, finish = core.k3_call(
                self.args.vlm_base_url, self.args.vlm_model, self.args.vlm_api_key,
                content, budget=512, thinking=False,
                timeout=self.args.judge_timeout)
        except urllib.error.HTTPError as exc:
            return unavailable("model_http_error", "K3 接口返回错误", http_status=exc.code)
        except Exception as exc:
            return unavailable("model_request_error", "K3 请求失败", error=type(exc).__name__)
        timing = {"infer_s": infer_s, "finish_reason": finish}
        if not text.strip():
            return unavailable("empty_model_response", "K3 未返回可见文本", **timing)
        try:
            corr = core.parse_json(text).get("correction")
        except (TypeError, ValueError, AttributeError):
            corr = None
        if not isinstance(corr, str):
            return unavailable("invalid_correction_response", "K3 返回缺少文本纠偏字段", **timing)
        corr = corr.strip()
        if not corr:
            return unavailable("no_applicable_correction", "模型未找到可执行的纠偏动作",
                               skipped=True, **timing)
        # Keep the command single-line and within the existing execution limit.
        corr = corr.splitlines()[0].strip().strip("\"'")
        if not corr or (getattr(self.task, "strict_correction", False) and len(corr) > 30):
            return unavailable("invalid_correction_instruction", "纠偏动作不符合单行或长度要求",
                               **timing)
        return corr[:120]

    def _rearm_guard_need(self):
        """纠偏轮回抑制的解锁门槛：episode 收口后须连判 N 次非 mistake 才开新
        episode（0/1 = 不抑制）。int 强转容错：裸测试 fixture 的 Mock args 会让
        getattr 取到 Mock 而非默认。"""
        try:
            return max(0, int(getattr(self.args, "correction_rearm_n", 3) or 0))
        except (TypeError, ValueError, AttributeError):
            return 3

    def _on_mistake_confirmed(self, res, reason):
        """mistake 票达阈值（穿越点）的处理。返回 None（已处理/已记录）或一个升级
        字符串（纠偏超限 → caller 按确认 error 走终局路径）。

        eligible（可注入）= 纠错运行时开 + plan 存在 + has_motion + 已过 re-arm
        抑制期。若当前已经在纠偏 episode 中，新的 correction 会原地替换旧
        overlay（不建立栈）；因此该函数同样处理“纠偏中的 mistake”，实现递归
        纠偏并保证任意 episode 完成后都能直接恢复原始 active step。"""
        # An Agent may have edited the queue since the previous judge tick.
        # Refresh before taking a writer snapshot so correction bookkeeping does
        # not race a runtime hot-swap.
        self._refresh_plan_if_changed()
        with self._plan_lock:
            plan = self._plan
            episode_active = bool(plan and plan.get("correction"))
            # 可注入 = 纠错运行时开 + plan 存在 + 有运动通道。纠偏进行中也允许
            # 注入，但新 overlay 会替换旧 overlay，而不是嵌套保存父指令。
            eligible = (
                plan is not None and self._correction_enabled()
                and bool(plan.get("has_motion")))
            step_id = plan.get("active") if plan else None
        if self._mistake_latched:
            return None
        self._mistake_latched = True
        if not eligible:
            core.log({"phase": "watcher_mistake", "seq": res["seq"], "step": step_id,
                 "reason": reason,
                 "note": "correction off / no motion channel — record only",
                 # F4: mistake 车道同样带帧指纹/时钟——回放时间轴帧绑定直接命
                 # 中(历史包这些行裸奔,靠同 seq judge 行继承兜底)。
                 "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                 "snap_ts": res.get("snap_ts"), "snap_md5": res.get("snap_md5")})
            return None
        streak = getattr(self, "_rearm_streak", None)
        if streak is not None and not episode_active:
            # 纠偏轮回抑制：上一次 episode 刚收口、判定脉冲噪声还没沉淀——这一次
            # 确认 mistake 只记录，不注入、不计纠偏集数（避免纠偏抖动互相点火）。
            core.log({"phase": "watcher_mistake", "seq": res["seq"], "step": step_id,
                 "reason": reason,
                 "note": f"re-arm 抑制：上次纠偏收口后仅连判 {streak} 次非 mistake"
                         f"（需 {self._rearm_guard_need()}）—— record only",
                 "triggered_ts_unix_ms": res.get("triggered_ts_unix_ms"),
                 "snap_ts": res.get("snap_ts"), "snap_md5": res.get("snap_md5")})
            return None
        # 纠偏超限护栏：同一步的纠偏集数用尽，说明策略反复在同一错误上打转且纠不
        # 回来——升级为 error（这是唯一会送达大脑的 mistake 路径，符合「只有 error
        # 才打扰大脑」的产品语义）。
        try:
            limit = max(1, int(getattr(self.args, "max_corrections_per_step", 3)))
        except (TypeError, ValueError, AttributeError):
            limit = 3
        used = core.instruction_plan.corrections_used(plan) if plan else 0
        if used >= limit:
            return (f"纠偏已达上限（本步第 {used} 次纠偏后仍在做错：{reason}）——"
                    f"小错误无法自动纠正，升级为任务失败")
        corr_text = self._generate_correction(reason, res)
        if not corr_text:
            return None
        try:
            budget = max(1, int(getattr(self.args, "correction_cycles", 5)))
        except (TypeError, ValueError, AttributeError):
            budget = 5
        with self._plan_lock:
            episode = core.instruction_plan.inject_correction(
                self.plan_file, self._plan, corr_text, reason, budget)
        if episode is None:
            core.log({"phase": "watcher_correction_failed", "seq": res["seq"],
                 "step": step_id, "reason": reason, "note": "plan 写入失败"})
            return None
        self._episode = {
            "start_cycles": self._vla_cycles(),
            "start_ts": time.time(),
            "budget_cycles": episode["budget_cycles"],
            "episode": episode["episode"],
            "step": episode["step"],
            "depth": episode.get("depth", 1),
            "nonmistake_streak": 0,
        }
        # Correction is a new effective instruction.  Its INITIAL frame is the
        # first capture after this injection (not the base step's frame).
        self._set_initial_target(episode["step"], episode["episode"], capture=True)
        core.log({"phase": "watcher_correction_start", "seq": res["seq"],
             "step": episode["step"], "episode": episode["episode"],
             "depth": episode.get("depth", 1),
             "mistake_reason": reason})
        core.log({"phase": "watcher_correction_apply", "seq": res["seq"],
             "step": episode["step"], "episode": episode["episode"],
             "depth": episode.get("depth", 1),
             "instruction": corr_text, "budget_cycles": episode["budget_cycles"]})
        return None

    def _episode_tick(self, res, state):
        """Apply only the correction budget failsafe.

        ``ongoing`` is deliberately not a completion signal: the correction
        instruction has its own normal watcher state machine, so only a
        confirmed ``complete`` closes it. A cycle/time budget still prevents a
        bad detour from holding the robot forever; that path restores the base
        instruction with ``resolved=false`` and lets the normal judge continue.
        """
        self._refresh_plan_if_changed()
        ep = getattr(self, "_episode", None)
        if ep is None:
            return False
        cycles_now = self._vla_cycles()
        cycles_used = (
            cycles_now - ep["start_cycles"]
            if ep["start_cycles"] is not None and cycles_now is not None else None)
        budget_done = (cycles_used is not None
                       and cycles_used >= ep["budget_cycles"])
        # 无运动时钟（极少：plan.has_motion 保证有 log）时给时间兜底≈8s/cycle。
        timed_out = time.time() - ep["start_ts"] >= ep["budget_cycles"] * 8
        if not (budget_done or timed_out):
            return False
        with self._plan_lock:
            cleared = core.instruction_plan.clear_correction(self.plan_file, self._plan)
        self._episode = None
        self._mistake_latched = False  # 允许后续 mistake 穿越开启新 episode
        # 进入 re-arm 抑制期：从这一判开始累计连判非 mistake 次数。
        if self._rearm_guard_need() > 1:
            self._rearm_streak = 0
        # Return to the original active step and its retained start frame.
        self._set_initial_target(ep.get("step"), None, capture=False)
        core.log({"phase": "watcher_correction_done", "seq": res["seq"],
             "step": ep["step"], "episode": ep["episode"],
             "depth": ep.get("depth", 1), "resolved": False,
             "note": "budget_exhausted",
             "instruction": (cleared or {}).get("instruction")})
        return True

    def _finish_correction(self, res, reason):
        """Close a confirmed correction ``complete`` and restore the base step.

        There is intentionally no parent-correction stack. ``plan.correction``
        is a replaceable overlay, so this one clear operation always returns to
        the original active-step instruction even after arbitrarily many nested
        mistake → correction transitions.
        """
        self._refresh_plan_if_changed()
        ep = getattr(self, "_episode", None) or {}
        with self._plan_lock:
            cleared = core.instruction_plan.clear_correction(self.plan_file, self._plan)
        if cleared is None and not ep:
            return False
        episode = cleared or ep
        self._episode = None
        self._mistake_latched = False
        if self._rearm_guard_need() > 1:
            self._rearm_streak = 0
        # A completed correction overlays the same step; restore that step's
        # original INITIAL frame rather than the correction's final frame.
        self._set_initial_target(episode.get("step"), None, capture=False)
        correction_event = {
            "phase": "watcher_correction_done", "seq": res["seq"],
            "step": episode.get("step"), "episode": episode.get("episode"),
            "depth": episode.get("depth", 1), "resolved": True,
            "note": "complete", "reason": reason,
            "instruction": episode.get("instruction")}
        for key in ("judge", "source", "assist_seq", "triggered_by"):
            if key in res and res[key] is not None:
                correction_event[key] = res[key]
        if res.get("_defer_event"):
            queue = getattr(self, "_deferred_assist_events", None)
            if queue is None:
                queue = self._deferred_assist_events = []
            queue.append(correction_event)
        else:
            core.log(correction_event)
        return True

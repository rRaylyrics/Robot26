#!/usr/bin/env python3
'''终局报告与终局邮件（FinalizeMixin）：不调模型的收尾。

从 watcher.py（2026-09 拆分）平移。报告由内存中的长期/最近中期记忆与判定历史拼装——终局路径要快且可靠，K3 综合会超出回收窗口；归因级联/envelope 骨架/结果标记统一在watcher_contract（与 human_watcher 同一份实现，§1/§4）。
'''

from output_language import fixed_output_locale
import copy
import time

import memory_l1

from . import core

import plan as instruction_plan

from watcher_contract import attribute_stopped_by, send_task_result, shadow_reason
from watcher_contract import stop_sentinel_reason

class FinalizeMixin:
    '''终局报告组装与 task_result 邮件（原 watcher.py 2947-3077 段）。'''

    def _report_from_memory(self, verdict, reason):
        """Assemble the final report from state already in memory — the compressed long-term
        summary, the recent un-compressed mid summaries, and the recent judge verdicts. NO LLM
        call: this runs in the terminal path where reliability matters. A K3 synthesis here took
        5-13s and could be killed by the cerebellum's reap before the mail landed; the long-term
        memory is already a compressed narrative, so the report stays meaningful without it."""
        locale = fixed_output_locale(getattr(self.args, "output_locale", None))
        english = locale == "en-US"
        japanese = locale == "ja-JP"
        empty = {"en-US": "(none)", "ja-JP": "（なし）"}.get(locale, "(无)")
        segment = {"en-US": "Segment ", "ja-JP": "区間 "}.get(locale, "段")
        long_term = self._long_snapshot() or empty
        mids_block = ("\n---\n".join(f"[{segment}{i+1}] {m}"
                                     for i, m in enumerate(self._mids_snapshot(30)))
                      or empty)
        history_block = ("\n".join(
            f'  #{h["seq"]} (+{h["elapsed"]:.0f}s): {h["state"]} | {h["reason"]}'
            for h in self.history[-12:]) or f"  {empty}")
        # 子步台账（§4.2）：清单 run 的逐步结果（含 _finalize 追加的收尾条目）；
        # 单指令 run 无此段。
        plan_block = ""
        steps = getattr(self, "_step_history", [])
        plan = self._plan_view()
        if steps:
            lines = []
            for s in steps:
                corrections = s.get("corrections") or 0
                if english:
                    corr = f", corrections: {corrections}" if corrections else ""
                    lines.append(f'  Step {s["id"]} {s["verdict"]}: {s["instruction"]}'
                                 f' ({s["reason"]}, {s["elapsed_s"]}s{corr})')
                elif japanese:
                    corr = f"、修正 {corrections} 回" if corrections else ""
                    lines.append(f'  手順 {s["id"]} {s["verdict"]}：{s["instruction"]}'
                                 f'（{s["reason"]}、{s["elapsed_s"]} 秒{corr}）')
                else:
                    corr = f"，纠偏{corrections}次" if corrections else ""
                    lines.append(f'  第{s["id"]}步 {s["verdict"]}：{s["instruction"]}'
                                 f'（{s["reason"]}；{s["elapsed_s"]}s{corr}）')
            if plan is not None:
                remaining = sum(1 for s in (plan.get("steps") or [])
                                if s.get("status") == "pending")
                act = plan.get("active")
                cur = next((s for s in (plan.get("steps") or []) if s.get("id") == act), None)
                if cur is not None and cur.get("status") not in ("complete", "error"):
                    remaining += 1  # active 但未结论（预算/终止打断）
                labels = {"en-US": "Remaining steps", "ja-JP": "残りの手順"}
                lines.append(f'  {labels[locale]}: {remaining}' if locale in labels
                             else f'  未达成子步：{remaining} 个')
            heading = {"en-US": "Step record", "ja-JP": "手順の記録"}.get(locale, "【子步台账】")
            plan_block = heading + "\n" + "\n".join(lines) + "\n\n"
        if english:
            return (f"Verdict: {verdict} ({reason})\n"
                    f"Action loop: {self.vla.prompt_line()}\n\n"
                    f"{plan_block}"
                    f"Long-term summary\n{long_term}\n\n"
                    f"Recent observations\n{mids_block}\n\n"
                    f"Recent judgments\n{history_block}")
        if japanese:
            return (f"判定：{verdict}（{reason}）\n"
                    f"Action ループ：{self.vla.prompt_line()}\n\n"
                    f"{plan_block}"
                    f"全体のまとめ\n{long_term}\n\n"
                    f"直近の観察\n{mids_block}\n\n"
                    f"直近の判定\n{history_block}")
        return (f"判定：{verdict}（{reason}）\n"
                f"VLA 循环：{self.vla.report_line()}\n\n"
                f"{plan_block}"
                f"【长期记忆·全程压缩摘要】\n{long_term}\n\n"
                f"【最近中期记忆】\n{mids_block}\n\n"
                f"【最近主判断记录】\n{history_block}")

    def _finalize(self, verdict, reason):
        """Always run at judge_loop exit — for a reached verdict OR for none (budget
        exhausted / cancelled; mail-layer spelling stays "incomplete" per MAIL_PROTOCOL,
        while the judge states are complete/ongoing/error). Mails the brain a task_result
        with a report assembled from
        memory (no LLM call -> fast, reliably beats the cerebellum's reap). Writes the
        result-marker iff the POST truly reached the brain, so the cerebellum's fallback mail
        fires only when this never reported (exactly-once to the inbox).

        With --no-enforce-stop a confirmed verdict still rides the mail as the watcher's
        last judgment (verdict/success fields), but stopped_by belongs to the PHYSICAL
        end — cycle budget, /terminate, or the VLA/control link dying first.

        契约收尾样板（归因级联 / envelope 骨架 / exactly-once marker）统一在
        watcher_contract——与 human_watcher 同一份实现（§1/§4）。"""
        locale = fixed_output_locale(getattr(self.args, "output_locale", None))
        final_verdict = verdict if verdict else "incomplete"
        # 哨兵文本只在 watcher 没有自己驱动停止时才有意义：/terminate 把原因写进
        # 哨兵（enforced 判定停止只是空 touch；预算耗尽根本不产生哨兵）。
        enforced = self.args.enforce_stop
        cancel_reason = "" if (verdict and enforced) else stop_sentinel_reason(self.stop_file)
        # 终局归因（最特异优先）：判定成立且停机权开才算 watcher 停的；显式
        # /terminate 带自己的文本；否则由 VLA 循环的退出记录决定——异常 rc（或
        # 日志尾 traceback）= run 死在 VLA/控制侧，不是预算内悄悄没做完。
        vla = self.vla.snapshot()
        stopped_by = attribute_stopped_by(
            judged=bool(verdict), enforced=enforced,
            cancel_reason=cancel_reason, vla=vla, stopper="watcher")
        if verdict:
            # 影子模式：判定照常进邮件，物理收尾归因他方（统一的后缀文案）。
            final_reason = reason if enforced else shadow_reason(reason, stopped_by)
        else:
            final_reason = cancel_reason or {
                "en-US": "Stopped before a verdict (budget exhausted or cancelled).",
                "ja-JP": "判定前に停止しました（実行上限に達したか、キャンセルされました）。",
            }.get(locale, "任务停止前未形成判定结果（已耗尽预算或被取消）。")
        # §4.2 台账收尾：清单 run 的最后一次判定补进步骤历史，并把 plan 里 active
        # 步的终局状态落盘（error 判定 = 当前步 error；预算/终止不收尾——状态停在
        # 当时的进度，这正是「进度即真相」的语义）。
        if getattr(self, "_plan", None) is not None and verdict:
            with self._plan_lock:
                snapshot = copy.deepcopy(self._plan)
            evidence = {}
            history = getattr(self, "history", [])
            if history and isinstance(history[-1], dict):
                evidence.update(history[-1])
            evidence.update({"task_id": getattr(self.args, "task_id", ""),
                             "judge": evidence.get("judge") or "model",
                             "reason": final_reason})
            evidence = memory_l1.snapshot_close_evidence(
                self.plan_file, snapshot, evidence,
                step_started_at=self._step_started_at)
            with self._plan_lock:
                try:
                    closed, _ = core.instruction_plan.close_step(
                        self.plan_file, self._plan, final_verdict,
                        evidence=evidence, advance=False, emit=core.log)
                except instruction_plan.PlanCloseConflict as exc:
                    core.log({'phase': 'watcher_close_conflict', **exc.payload()})
                    # 最后一步可能已在推进边界提交；只复用同目标同结论的实际收据。
                    closed = next((s for s in self._plan['steps']
                                   if s.get('goal_id') == evidence.get('goal_id')
                                   and (memory_l1.effective_close(s) or {}).get('close_id') == exc.close_id
                                   and exc.verdict == final_verdict), None)
            # 只有成功提交的收据才能进入成功历史；围栏或 CAS 失败留待重试。
            if closed is not None and not any(s['id'] == closed['id'] for s in self._step_history):
                self._step_history.append({
                    "id": closed["id"], "instruction": closed.get("instruction", ""),
                    "verdict": memory_l1.effective_close(closed)["verdict"], "reason": memory_l1.effective_close(closed)["reason"],
                    "elapsed_s": round(time.time() - self._step_started_at, 1),
                    "corrections": closed.get("corrections") or 0,
                })
        report = self._report_from_memory(final_verdict, final_reason)
        if getattr(self, "_mail_enabled", True):
            send_task_result(
                # 2026-09-10 修正：拆分前这里是模块级 log()，拆到 mixin 后必须走
                # core.log（同一函数，watcher/core.py 的单一绑定点），否则终局
                # 邮件路径 NameError——pyflakes 在部署验证里抓到。
                self.mailer, core.log,
                task_id=self.args.task_id,
                instance_id=self.args.instance_id,
                brain_id=self.args.brain_id,
                instruction=self.args.instruction,
                verdict=final_verdict,
                reason=final_reason,
                report=report,
                started_at=self.start_time,
                stopped_by=stopped_by,
                watcher_type="vlm",
                watcher_scheme=getattr(self.args, "watcher_scheme", "link"),
                group_id=getattr(self.args, "group_id", "") or "",
                card_id=getattr(self.args, "card_id", "") or "",
                operator_id=getattr(self.args, "operator_id", "") or "",
                result_marker=getattr(self.args, "result_marker", "") or "",
                # §4.2：清单 run 的逐步台账（大脑据此知道整段任务推进到哪儿、纠错几次）；
                # 单指令 run 为 None，envelope 兼容旧消费方。
                extra={"progress": None,
                       "steps": getattr(self, "_step_history", None) or None,
                       "subject": ({"en-US": "Task result: ", "ja-JP": "タスク結果："}
                                   .get(locale, "任务回复：") + self.args.instruction[:60]),
                       "vla": vla},
            )
        else:
            core.log({"phase": "watcher_mail", "status": "suppressed",
                 "reason": "state_actions excludes mail", "verdict": final_verdict})

    def _monitor_evidence(self, limit, *, step_id=None, correction_episode=None,
                          cutoff=None, goal_id=None):
        """Decision-context records, bounded to the task/step/episode frontier."""
        inbox = getattr(self, "_monitor_inbox", None)
        if not inbox:
            rows = self._mids_snapshot(limit)
            return [{"text": row, "structured": row, "kind": "in_process_memory"}
                    for row in rows]
        task_id = getattr(self.args, "task_id", "")
        if not task_id:
            return []
        try:
            cutoff = float(cutoff if cutoff is not None else time.time())
            rows = core._monitor_records(inbox, task_id=task_id, before=cutoff,
                                         target_step=step_id,
                                         correction_episode=correction_episode)
            active_goal = goal_id
            if active_goal is None and step_id is not None:
                plan = self._plan_view()
                step = next((s for s in (plan or {}).get("steps", [])
                             if s.get("id") == step_id), {})
                active_goal = step.get("goal_id")
            if active_goal:
                rows = [row for row in rows if row.get("goal_id") in (None, active_goal)]
            return rows[-limit:]
        except (TypeError, ValueError) as exc:
            core.log({"phase": "monitor_mail_skip", "reason": "invalid_observation_metadata",
                      "task_id": task_id, "error": type(exc).__name__})
            return []

    def _mids_snapshot(self, limit):
        """判定用中期证据的唯一读口：Monitor 模式读自留信箱（最新 N 封），
        否则照旧读进程内 lane。轻量构造的旧测试桩可能没有 __init__ 全量
        属性——getattr 兜底按进程内 lane。"""
        inbox = getattr(self, "_monitor_inbox", None)
        if inbox:
            return core._monitor_inbox_mids(inbox, limit)
        return self.memory.mid_term_snapshot(limit)

    def _long_sources(self):
        """Read Brain's scoped text and this run's latest Monitor summary."""
        sources = {}
        memory = getattr(self, "memory", None)
        if memory is not None:
            bridge_text = memory.long_term_snapshot()
            if bridge_text:
                sources["brain"] = bridge_text
        inbox = getattr(self, "_monitor_inbox", None)
        if inbox:
            builtin_text = core._monitor_inbox_long(inbox)
            if builtin_text:
                sources["monitor"] = builtin_text
        return sources

    def _long_snapshot(self):
        """Preserve the original text of both sources in the final report."""
        return "\n".join(self._long_sources().values())

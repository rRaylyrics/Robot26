#!/usr/bin/env python3
'''人工辅助注入层（AssistMixin）：五动作在本判定头的后端差异。

从 watcher.py（2026-09 拆分）平移。分支结构/连击读数/pending_reason 门统一在human_assist.apply_assist_action；这里只注入后端差异：plan 单写者（写操作持_plan_lock）、悬停只写 hold 哨兵（pause 归 server）、注入门 = plan 存在 AND 纠错开关。
'''

from output_language import fixed_output_locale
import os
import threading
import time

from . import core
from human_assist import ADVANCE_PENDING, AssistCtx, apply_assist_action

class AssistMixin:
    '''人工辅助五动作的注入后端（原 watcher.py 1538-1767 段）。'''

    # ------------------ 人工辅助注入层（AI 头，contract human_assist）------------------
    # 五动作的分支结构/连击读数/pending_reason 门统一在 human_assist.apply_assist_action；
    # 这里只注入本头的后端差异：plan 单写者（写操作一律持 _plan_lock）、悬停只写
    # hold 哨兵（pause 归 server）、注入门 = plan 存在 AND 纠错开关 AND 停机权。
    def _touch_hold(self):
        """落人工辅助 hold 悬停哨兵（server 确认 error/mistake 时也写同一文件，
        这里只是手写 drop 场景的兜底；幂等 touch）。"""
        hold = getattr(self, "hold_file", None)
        if hold is None:
            return
        try:
            hold.touch(exist_ok=True)
        except OSError:
            pass

    def _clear_hold(self):
        """解除 hold 悬停哨兵（幂等；single-cleaner：只由纠偏提交/记录-only 回退调用）。"""
        hold = getattr(self, "hold_file", None)
        if hold is None:
            return
        try:
            hold.unlink()
        except OSError:
            pass

    def _assist_ctx(self, seq, need):
        """构造本头的人工辅助注入层上下文（骨架 apply_assist_action 的后端）。"""
        return AssistCtx(
            need=need, enforce_stop=bool(self.args.enforce_stop), seq=seq,
            set_hold=self._touch_hold, clear_hold=self._clear_hold,
            finish_correction=self._assist_finish_correction,
            try_advance=self._assist_try_advance,
            inject_pending=self._assist_inject,
            commit_correction=self._assist_commit,
            clear_correction=self._assist_clear,
            stop_run=self._assist_stop,
            reason_complete="人工辅助确认完成", reason_error="人工辅助确认失败",
            divert_error=self._assist_divert_takeover,
            # 步戳围栏：本头是 base 子步的唯一写者，plan 现读即权威（见 human_assist）。
            current_step=self._assist_current_step)

    def _assist_finish_correction(self, seq, reason, drop_episode=None):
        """complete 收口纠偏 overlay：overlay 激活即收口（内部打 done 事件），
        收口后不推进子步——直接回原步。drop_episode 非空且与当前 overlay
        不同号 = 点击目标已被先行收口（模型判定回轨/预算兜底）或被新一轮
        纠偏换药——绝不碰当前 overlay，返回 False 交骨架走陈票丢弃；
        无 overlay 同样返回 False（drop 目标为基础步时照旧走推进/终局去处）。"""
        current = self._correction_episode()
        if current is None:
            return False
        if drop_episode is not None and current != drop_episode:
            return False
        self._finish_correction({"seq": seq, "judge": "human_assist",
                                 "source": "human_assist",
                                 "assist_seq": getattr(self, "_active_assist_seq", None),
                                 "_defer_event": True}, reason)
        # F3：纠偏结束回到父步 = 新归位周期（WATCHER_CONTRACT「子步推进/纠偏
        # 结束」条款覆盖人工确认收口——判定道纠偏收口与规则道收口同款复位，
        # 见 verdict_mixin 两处 _finish_correction 调用尾）。先消费锁置位再
        # 复位：上一周期（含纠偏绕行）的武装/消费锁/落稳计数不带回父步，
        # 父步必须重新实测「离带→归位落稳」。
        self._home_judge_confirmed("complete")
        self._home_judge_reset_cycle()
        return True

    def _assist_current_step(self):
        """本头当前权威活动子步（步戳围栏用）：plan 文件是单写者真经，refresh 后现读。"""
        self._refresh_plan_if_changed()
        plan = getattr(self, "_plan", None)
        active = plan.get("active") if isinstance(plan, dict) else None
        return active if isinstance(active, int) else None

    def _assist_try_advance(self, seq, reason):
        """complete 推进子步。

        False is reserved for a real terminal boundary (no plan or last step).
        A non-final plan write that loses a concurrent revision race is reported
        as ``ADVANCE_PENDING`` so human completion cannot terminate the whole run.
        """
        self._refresh_plan_if_changed()
        plan = getattr(self, "_plan", None)
        if not self.args.enforce_stop:
            return False
        # /human-assist on the Link path may have already advanced the durable
        # plan synchronously.  Consume its immutable ledger as a projection
        # only; calling _advance_step here would skip the next instruction.
        ledger = getattr(self, "_assist_advance_ledger", None)
        if isinstance(ledger, dict) and ledger.get("next_id"):
            fresh = core.instruction_plan.load(self.plan_file) if self.plan_file else None
            if fresh is not None:
                self._plan = fresh
                plan = fresh
            completed = {
                "id": ledger.get("completed_id"),
                "instruction": str(ledger.get("completed_instruction") or ""),
                "corrections": int(ledger.get("completed_corrections") or 0),
            }
            nxt = {"id": ledger.get("next_id"),
                   "instruction": str(ledger.get("next_instruction") or "")}
            total = int(ledger.get("total") or core.instruction_plan.step_count(plan)) if plan else int(ledger.get("total") or 0)
            self._step_history.append({
                "id": completed["id"], "instruction": completed["instruction"],
                "verdict": "complete", "reason": reason,
                "elapsed_s": round(time.time() - self._step_started_at, 1),
                "corrections": completed["corrections"],
            })
            self._step_started_at = time.time()
            self._episode = None
            self._set_initial_target(nxt.get("id"), None, capture=True)
            self._send_step_mail(completed, nxt, total)
            self._assist_advance_ledger = None
            # F3：人工辅助确认推进 = 新归位周期（WATCHER_CONTRACT「子步推进」
            # 条款覆盖人工通道：武装/消费锁/落稳计数全复位）——先消费锁置位
            # 再复位周期，与判定道推进（verdict_mixin._advance_step 成功处）
            # 同序；旧步的归位周期状态不得带进新步。
            self._home_judge_confirmed("complete")
            self._home_judge_reset_cycle()
            return True
        if plan is None:
            # A configured plan that is temporarily unreadable is not a
            # single-instruction run.  Keep the run alive until the snapshot
            # can be reconciled; only an actually absent plan is terminal.
            if getattr(self, "plan_file", None):
                return ADVANCE_PENDING
            return False
        if core.instruction_plan.is_last_step(plan):
            return False
        if self._advance_step({"seq": seq, "judge": "human_assist",
                               "source": "human_assist",
                               "assist_seq": getattr(self, "_active_assist_seq", None),
                               "_defer_event": True}, reason):
            # F3：同上台账投影支路——人工辅助确认推进 = 新归位周期（先消费锁
            # 置位再复位，与判定道/台账投影支路同序）。
            self._home_judge_confirmed("complete")
            self._home_judge_reset_cycle()
            return True
        return ADVANCE_PENDING

    def _assist_inject(self, reason):
        """mistake 注入 pending 纠偏 overlay。注入门（本头差异）：plan 存在 AND
        纠错运行时开关（--correction AND 停机权）——比人工头多一层纠错开关。"""
        self._refresh_plan_if_changed()
        if getattr(self, "_plan", None) is None or not self._correction_enabled():
            return None
        with self._plan_lock:
            return core.instruction_plan.inject_pending_correction(
                self.plan_file, self._plan, reason)

    def _assist_commit(self, note):
        """correction 提交：把操作员输入的纠偏指令填进 pending overlay。空指令
        合法（correction_reason_required=false 的立即空提交路径）——fill_correction
        会打 empty 标记，下发面回落活动步指令。"""
        self._refresh_plan_if_changed()
        if getattr(self, "_plan", None) is None:
            return None
        with self._plan_lock:
            if not core.instruction_plan.correction_pending(self._plan):
                return None
            return core.instruction_plan.fill_correction(self.plan_file, self._plan, note)

    def _assist_clear(self):
        """cancel：清掉未提交的纠偏 overlay（幂等）。"""
        self._refresh_plan_if_changed()
        if getattr(self, "_plan", None) is None:
            return None
        with self._plan_lock:
            return core.instruction_plan.clear_correction(self.plan_file, self._plan)

    def _assist_stop(self):
        """终局停机（停机权开才被骨架调用）：停判定派发 + 空 touch stop 哨兵。"""
        self._stop_dispatch.set()
        try:
            self.stop_file.touch(exist_ok=True)
        except OSError:
            pass

    def _reset_vote_lane(self, window):
        """清判定投票道：滑窗 + mistake 穿越锁存 + mistake 升级转接管锁存；
        返回 None 供调用方复位 voted_state（穿越锁存本身是 judge_loop 局部
        变量）。两条调用路都是「旧证据作废」语义：人工辅助收口/注入
        （reset_votes——人工判定绝不掺进 VLM 滑窗）、接管交回沿（人交回模型
        = 显式新开始；否则持续存在的那次失败会被「同一次失败只发一次接管
        请求」的穿越锁存永久吞掉，交回后再确认 error 也不发接管请求）。"""
        window.clear()
        self._mistake_latched = False
        self._takeover_escalate_latched = False
        return None  # voted_state

    def _takeover_judging_suppressed(self) -> bool:
        """人工接管期间恒抑制模型判定（接管就是接管，无开关）：接管系相位
        中不派发新 VLM 判定、在飞收集只留痕不投票——接管期间的画面是人工
        操作的中间态，模型判定既烧钱又可能拿接管前的陈旧帧凑出确认票/纠偏
        注入；这段时间只认人工判断。"""
        return self._takeover_active()

    def _takeover_active(self) -> bool:
        """接管哨兵在 = 本 run 已处于接管系相位（回放/交接/遥操）。路径约定与
        server._sentinel_file("takeover", task_id) 同（/tmp/vla_takeover_<id>）。
        getattr 兜底：裸测试 fixture 的 task_id 可能是 Mock。"""
        task_id = getattr(self.args, "task_id", "")
        if not isinstance(task_id, str) or not task_id:
            return False
        return os.path.exists(f"/tmp/vla_takeover_{task_id}")

    def _assist_divert_takeover(self, reason) -> bool:
        """人工辅助确认 error 的失败转接管（--takeover-on-error）：与本头模型
        滑窗确认 error 同等待遇——不停机、不落停止哨兵，touch 接管请求哨兵由
        server 按接管设定转人工接管，判定继续。已在接管系相位（接管哨兵在）时
        返回 False：server 侧 enter_only 幂等会让这次终局点击毫无反应——照常
        停机，给人一个确定的出口。"""
        if not (self.args.enforce_stop
                and getattr(self.args, "takeover_on_error", False)
                and getattr(self, "takeover_request_file", None) is not None):
            return False
        if self._takeover_active():
            return False
        try:
            self.takeover_request_file.touch()
        except OSError:
            pass
        return True

    def _send_step_mail(self, completed, nxt, total):
        """逐步复核通道：--step-mail 时把「这一步确认完成、下步已热切换」寄给大脑，
        **非终局、非阻塞**（daemon 线程投递；失败的代价只是一条 log，不影响执行）。
        大脑据此并行复核并握否决权（/plan/patch 改签 pending / terminate 叫停）。"""
        if not getattr(self.args, "step_mail", False):
            return
        step = completed["id"]
        instruction = completed["instruction"][:50]
        locale = fixed_output_locale(getattr(self.args, "output_locale", None))
        if locale == "en-US":
            subject = f"Step {step}/{total} done: {instruction}"
        elif locale == "ja-JP":
            subject = f"手順 {step}/{total} 完了：{instruction}"
        else:
            subject = f"第 {step}/{total} 步已完成：{instruction}"
        mail = {
            "in_reply_to": self.args.task_id,
            "from": f"cerebellum:{self.args.instance_id}",
            "to": self.args.brain_id,
            "subject": subject,
            "event": "task_step",
            "task_id": self.args.task_id,
            "instruction": self.args.instruction,
            "completed_step": completed["id"],
            "completed_instruction": completed["instruction"],
            "next_step": nxt["id"],
            "next_instruction": nxt["instruction"],
            "total": total,
            # 台账增量（与终局 task_result.steps 同构），大脑免拉取直接对账。
            "steps": list(self._step_history),
            "elapsed_s": round(time.time() - self.start_time, 1),
            "watcher_type": "vlm",
            "watcher_scheme": getattr(self.args, "watcher_scheme", "link"),
        }

        def _deliver(m=mail):
            mailed = self.mailer.send(m)
            core.log({"phase": "watcher_step_mail", "completed_step": m["completed_step"],
                 "step": m["next_step"], "total": m["total"],
                 "status": mailed["status"]})

        threading.Thread(target=_deliver, daemon=True,
                         name=f"step-mail-{completed['id']}").start()

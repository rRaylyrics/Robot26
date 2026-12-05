#!/usr/bin/env python3
'''线程编排（LoopMixin）：可中断睡眠、三线程启动。

从 watcher.py（2026-09 拆分）平移。进程内 mid/long 总结线程已随车道退役删除
（2026-10 解耦）：观察/压缩归独立 Monitor 进程，watcher 只保留采集/判定派发/
判定收集；长期记忆桥经 self.memory（MemoryLane 桥读取面）照旧。
'''

from watcher_registry import is_link_p12a
import math  # 2026-09-10 补：拆分漏搬的模块级 import（home_judge 容差度转角度用）
import threading
import time

from . import core

class LoopMixin:
    '''睡眠与 run()（原 watcher.py 3079-3174 段）。'''

    def _sleep_or_stop(self, seconds, pause_aware=False):
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_file.exists():
                return True
            if pause_aware and self._pause_active():
                end += 0.5  # a paused tick doesn't count toward the budget
            # 至多睡 0.5s（保持 stop 哨兵的轮询粒度），尾巴按剩余量睡——否则
            # 0.1s/0.3s 这类判定间隔会被无条件向上取整到 0.5s 的倍数。剩余量夹
            # 0 下限：哨兵检查耗时可能刚好越过 end，sleep(负数) 会 ValueError。
            time.sleep(min(0.5, max(0.0, end - time.time())))
        return False


    def run(self):
        self.stop_file.unlink(missing_ok=True)  # re-arm: a stale sentinel can't abort this run
        _scheme = getattr(self.args, "watcher_scheme", "")
        if not isinstance(_scheme, str):
            _scheme = ""
        core.log({"phase": "watcher_start", "instruction": self.args.instruction,
             # 判定头口径：vlm = Link 模型判定；rules = 规则合成票（不调模型，
             # model/vlm_base_url 两键随之为空）——读日志先知道票从哪来。
             "judge_mode": "rules" if self._rules_mode() else "vlm",
             "judge_protocol": ("link_p12a" if is_link_p12a(self.args) else "wallbrain_choice" if self._wallbrain_mode()
                                else "json"),
             "watcher_scheme": _scheme or None,
             "model": self.args.vlm_model, "vlm_base_url": self.args.vlm_base_url,
             "task": self.task.name,
             "stop_states": self.task.stop_states, "judge_thinking": self.task.judge_thinking,
             "thinking": self.args.thinking,
             # The RESOLVED judge switch (lane flag, else master; additionally ORs
             # the task definition's judge_thinking) — what the judge lane runs with.
             # 进程内 mid/long 车道已退役：思考轴只剩 judge（Monitor 的思考见其
             # 自己的 memory_start 日志）。
             "thinking_effective": {"judge": self._thinking("judge") or self.task.judge_thinking},
             # 有效判定间隔（秒）：interval 优先、否则 1/judge_hz，已钳到 [0.1, 10]。
             # 平台一律 --judge-interval-s 拉起，raw args.judge_hz 只剩 argparse 缺省
             # （判 5s/次会误记成 0.4Hz=2.5s），所以这里记实际跑的那个数。
             "judge_interval_s": round(self._judge_interval(), 3),
             "judge_concurrency": self.args.judge_concurrency,
             "confirm_n": self.args.confirm_n, "confirm_window": self.args.confirm_window,
             "judge_timeout": self.args.judge_timeout,
             "judge_initial_frame": self.args.judge_initial_frame,
             "enforce_stop": self.args.enforce_stop,
             # 归位判断（数采/调试快线）：开关到位与否 + 本 run 实际容差——
             # 「开关没下发」与「开关到位但始终不触发」两类故障一眼可辨。
             "home_judge": self._home_monitor is not None,
             "home_judge_tolerance_deg": (
                 round(math.degrees(self._home_monitor.tolerance_rad), 2)
                 if self._home_monitor is not None else None),
             # 标定的 home 球心（米扁平表 双臂末端 xyz，恒 6 元）与球半径；
             # null = 关节零位模式（未标定）。
             "home_judge_ref_pos": (
                 list(self._home_monitor.pos_ref)
                 if self._home_monitor is not None
                 and self._home_monitor.pos_ref is not None else None),
             "home_judge_pos_tol_m": (
                 self._home_monitor.pos_tol_m
                 if self._home_monitor is not None
                 and self._home_monitor.pos_ref is not None else None),
             # 判定状态圈选（null = 全量词表，旧语义）。
             "watcher_states": (sorted(self.active_states)
                                if self.active_states is not None else None),
             # §4.2：instruction-plan sequencer + 纠错的 RUNTIME 生效状态——
             # 影子模式下请求了纠错也会被统一停机权关掉，日志说清真正生效的那一个。
             "plan_steps": core.instruction_plan.step_count(self._plan) if getattr(self, "_plan", None) else None,
             "correction": bool(getattr(self.args, "correction", False)),
             "correction_effective": self._correction_enabled(),
             "mistake_confirm_n": getattr(self.args, "mistake_confirm_n", 2),
             "correction_cycles": getattr(self.args, "correction_cycles", 5),
             "max_corrections_per_step": getattr(self.args, "max_corrections_per_step", 3),
             "correction_rearm_n": getattr(self.args, "correction_rearm_n", 3),
             # 判据参数 = Link 内置那一套（预设层 2026-09 取消）：过程记忆纵深、
             # 纠偏严格措辞直接读内置定义。原先随预设存在的
             # strict_mistake_contract / recover_missing_target 两个平台改写已删除，
             # 不再落进本行（落成恒 false 会让人以为旋钮还在）。
             "judge_mid_term_limit": getattr(self.task, "judge_mid_term_limit", 12),
             "strict_correction": getattr(self.task, "strict_correction", True),
             "brain_url": self.args.brain_url or None,
             "monitor_inbox": self._monitor_inbox or None})
        tc = threading.Thread(target=self.capture_loop, name="capture", daemon=True)
        td = threading.Thread(target=self._dispatch_loop, name="judge-dispatch", daemon=True)
        tj = threading.Thread(target=self.judge_loop, name="judge-collect", daemon=True)
        tc.start(); td.start(); tj.start()
        # 进程内总结线程已随 mid/long 车道退役删除（2026-10）：中期上下文唯一
        # 来源是 Monitor 自留信箱（--monitor-inbox 给定时），监视关 = 判定只看
        # 当前信息；长期记忆桥仍经 self.memory.long_term_snapshot 读桥文件。
        tj.join()
        core.log({"phase": "watcher_exit", "reason": "judge collector finished"})

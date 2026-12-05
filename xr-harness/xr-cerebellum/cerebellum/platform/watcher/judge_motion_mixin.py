#!/usr/bin/env python3
'''无运动判失败（JudgeMotionMixin）：墙钟拍粒度的双臂运动监测采样（2026-09-19
与判定节拍解耦，与归位判断同一套——见 judge_home_mixin 头注释）。

2026-10 建制（与归位判断 JudgeHomeMixin 同款建制）：持续无运动达到判定时长的轮
把该轮判定替换为 error（滑窗 confirm_n 等本道防抖原样，不开第二套闸）；读数失
败本拍中立跳过；error 未圈选则整个功能就地无效。

相位门（2026-10）：暂停/悬停/弹窗/接管期不计时——不喂拍 + 静止计数清零，
恢复后需重新连续攒满判定时长才触发（静止预算是「运行时间」预算，契约见
motion_judge.py 模块头）；门只加在 _motion_tick_one 内——home 侧照喂墙钟拍
是刻意的（不漏离带窗），不得把门挪到 _rules_tick_due 全局。
'''

from . import core


class JudgeMotionMixin:
    '''无运动采样、probe 分带日志与监测喂回。'''

    def _motion_judge_tick(self, seq=0, probe=None):
        """无运动判失败·判定轮的触发读取（--motion-judge，默认关）：先补齐
        到期的墙钟拍，再返回触发锁存（采样节拍解耦 2026-09-19，与归位判断
        同一套——见 judge_home_mixin 头注释）。True = 双臂持续无运动累计达
        到判定时长——judge_loop 据此把该轮判定替换为 error（归位完成票同轮
        优先）。probe 参数废弃保留（签名兼容老调用）。"""
        self._rules_tick_due(seq)
        return bool(getattr(self, "_motion_trigger_latch", False))

    def _motion_tick_one(self, seq, resp, read_err):
        """无运动监测喂一拍（墙钟拍；probe 由 _rules_tick_due 共享探测）。

        读数失败本拍中立（不累计静止、也不清零静止）。error 未圈选时整个
        功能就地无效（不触监测——圈选没这词判它没意义）。暂停/悬停/弹窗/
        接管相位不计时（相位门见下）——判定派发在这类相位全面暂停，本拍
        不喂 monitor 且静止计数清零。

        观测：每抽看都成 motion_judge_probe 行（运动↔静止翻转沿、静止计数
        每 10 看一发、触发置位沿必发 motion_judge_trigger）。
        """
        monitor = getattr(self, "_motion_monitor", None)
        if monitor is None:
            return False
        # error 未圈选 → 不替换（原判原样；监测也不推进——被圈外属本 run
        # 自证关闭，不留隐藏状态）。
        active_states = getattr(self, "active_states", None)
        if active_states is not None and "error" not in active_states:
            return False
        # 相位门（F1，契约 motion_judge.py 模块头：暂停/接管期不计时）：暂停/
        # 悬停/弹窗/接管期间本道不喂拍且静止计数清零——否则墙钟拍把接管/暂停
        # 墙的钟算进「运行时间」，接管超过判定时长即置触发锁存、恢复后直接把
        # run 判死。清零后恢复需连续又攒满判定时长才触发（接管期遥操把臂挪走
        # 的位移也不留成旧证据：恢复后相对旧定格的偏差自会记一次运动并重新定
        # 格）。已置位的触发锁存 = 暂停前有效运行时间的证据，本门不清。
        if self._pause_active() or self._takeover_active():
            monitor._still = 0
            return False
        n = getattr(self, "_motion_probe_n", 0) + 1
        self._motion_probe_n = n
        try:
            if read_err is not None:
                raise read_err
            left = list(resp.left.joints_pos)
            right = list(resp.right.joints_pos)
        except Exception as exc:  # 失联中立：探头行写出，监测不动
            fails = getattr(self, "_motion_probe_fail", 0) + 1
            self._motion_probe_fail = fails
            if fails in (1, 20, 100) or fails % 500 == 0:
                core.log({"phase": "motion_judge_probe", "n": n, "ok": False,
                          "seq": seq,
                          "error": f"{type(exc).__name__}: {exc}",
                          "fail_row": fails})
            return False
        trigger = False
        try:
            trigger = bool(monitor.tick(left, right))
        except Exception:
            trigger = False
        still = monitor._still
        # 运动↔静止翻转沿（静止归零 = 有运动）必发；静止计数期间每 10 看一发；
        # 触发必发。
        moving = still == 0
        interesting = (trigger
                       or moving != getattr(self, "_motion_last_moving", None)
                       or (not moving and n % 10 == 0))
        self._motion_last_moving = moving
        if interesting:
            core.log({"phase": "motion_judge_probe", "n": n, "ok": True,
                      "seq": seq, "moving": moving, "still": still,
                      "need": monitor._still_need, "trigger": trigger})
        prev = bool(getattr(self, "_motion_trigger_latch", False))
        self._motion_trigger_latch = bool(trigger)
        if trigger and not prev:
            core.log({"phase": "motion_judge_trigger", "seq": seq,
                      "note": core.motion_judge.VOTE_NOTE,
                      "timeout_s": round(monitor.timeout_s, 2)})
        return bool(trigger)

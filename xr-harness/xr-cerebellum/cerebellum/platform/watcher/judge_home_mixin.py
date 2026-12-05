#!/usr/bin/env python3
'''归位判断（JudgeHomeMixin）：墙钟拍粒度的双臂归位状态机采样（2026-09-19
与判定节拍解耦，见类 docstring）。

从 watcher.py（2026-09 拆分）平移。触发时把该轮 VLM 判定替换为 complete（滑窗 confirm_n等防抖原样，不开第二套闸）；读数失败本拍中立跳过；complete 未圈选则整个功能就地无效。
（持物否决：模型自报仍持物的轮保留模型票不替换——见 verdict_mixin 判据复核。）
'''

import math
import time

from . import core

class JudgeHomeMixin:
    '''归位采样、分带日志与状态机喂回（原 watcher.py 2138-2285 段）。

    2026-09-19 采样节拍解耦（run-65d49c13e56a 事故）：状态机采样从「判定轮
    粒度」改为墙钟拍（core.home_judge.RULE_TICK_S）——判定节拍会被 shed/
    跨步陈票/慢推理拉垮（实测 7-10s/票），绑定判定轮的采样把整个「离带→
    回带」窗口漏看：消费锁永不解锁（臂进 home 区停再久也不触发）、用户旋钮
    的「停留判定时长（秒）」膨胀数倍。现在 _rules_tick_due 在判定循环的各
    空转/收集等待点按墙钟喂拍；判定轮方法只「补到期的拍 + 读触发锁存」。
    '''

    def _rules_now(self):
        """墙钟源（测试可替换为可控钟）。"""
        return time.monotonic()

    def _rules_tick_due(self, seq=0):
        """墙钟到期的规则状态机采样（归位/无运动共享一次 GetState——F10
        探针去重从「判定拍」迁到「墙钟拍」）。断档不补拍：漏掉的墙钟对
        「落稳/静止」语义无意义，状态机只认新鲜读数。"""
        now = self._rules_now()
        if now < getattr(self, "_rules_next_tick_at", 0.0):
            return
        self._rules_next_tick_at = now + core.home_judge.RULE_TICK_S
        # 圈选门前置（_rules_toggle_actives，与合成票措辞同一口径）：圈外
        # 连探测都不做——「圈选没这词判它没意义」的老行为逐字节保持。
        home_active, motion_active = self._rules_toggle_actives()
        if not home_active and not motion_active:
            return
        resp, read_err = self._probe_robot_state()
        if home_active:
            self._home_tick_one(seq, resp, read_err)
        if motion_active:
            self._motion_tick_one(seq, resp, read_err)

    def _home_latch(self, seq, trigger, **fields):
        """触发锁存：置位沿落一行 home_judge_trigger（老行为是每拍必发——
        墙钟拍下那是 5 行/秒的噪音）；锁存由 _home_judge_confirmed /
        _home_judge_reset_cycle 清零，失联拍不动锁存（失联中立）。置位沿
        给锁存盖「当前活动子步」章——子步一切换（任何路径：规则/模型/人工
        辅助推进）旧章即废，不得跨步生效。"""
        prev = bool(getattr(self, "_home_trigger_latch", False))
        self._home_trigger_latch = bool(trigger)
        if trigger and not prev:
            plan_view = getattr(self, "_plan_view", None)
            self._home_trigger_step = ((plan_view() or {}).get("active")
                                       if plan_view else None)
            core.log({"phase": "home_judge_trigger", "seq": seq,
                      "note": core.home_judge.VOTE_NOTE, **fields})
        if not trigger:
            self._rule_lane_suppressed = False
        return bool(trigger)

    def _home_latch_fresh(self):
        """触发锁存的子步新鲜度：盖章时的活动步与当前一致才作数；跨步废章
        并清零。"""
        if not getattr(self, "_home_trigger_latch", False):
            return False
        plan_view = getattr(self, "_plan_view", None)
        current = (plan_view() or {}).get("active") if plan_view else None
        stamped = getattr(self, "_home_trigger_step", None)
        if stamped is None or current is None or stamped == current:
            return True
        self._home_trigger_latch = False
        self._rule_lane_suppressed = False
        return False

    def _home_judge_tick(self, seq=0, probe=None):
        """归位判断·判定轮的触发读取（--home-judge，默认关）：先补齐到期的
        墙钟拍，再返回触发锁存。True = 双臂零位带内落稳已达成——judge_loop
        据此把该轮判定替换为 complete。probe 参数废弃保留（签名兼容老调用）。"""
        self._rules_tick_due(seq)
        return self._home_latch_fresh()

    def _home_tick_one(self, seq, resp, read_err):
        """归位监测喂一拍（墙钟拍；probe 由 _rules_tick_due 共享探测）。"""
        monitor = getattr(self, "_home_monitor", None)
        if monitor is None:
            return False
        # complete 未圈选 → 不替换（模型票原样；状态机也不推进——被圈外属
        # 本 run 自证关闭，不留隐藏状态）。
        active_states = getattr(self, "active_states", None)
        if active_states is not None and "complete" not in active_states:
            return False
        n = getattr(self, "_home_probe_n", 0) + 1
        self._home_probe_n = n
        try:
            if read_err is not None:
                raise read_err
            left = list(resp.left.joints_pos)
            right = list(resp.right.joints_pos)
        except Exception as exc:  # 失联中立：探头行写出，状态机不动
            fails = getattr(self, "_home_probe_fail", 0) + 1
            self._home_probe_fail = fails
            if fails in (1, 20, 100) or fails % 500 == 0:
                core.log({"phase": "home_judge_probe", "n": n, "ok": False, "seq": seq,
                     "error": f"{type(exc).__name__}: {exc}", "fail_row": fails})
            return False
        pos_ref = getattr(monitor, "pos_ref", None)
        if pos_ref is not None:
            # 位姿球模式（v7）：判定/展示全走 end_pose 前 3 分量（米）——
            # 「两臂末端位置各落球心 ± 半径」，朝向/夹爪/各关节读数均不进
            # 判定（IK 散射在位姿空间结构免疫）。分带：≤半径 at_home，
            # >far_m far，其间 tween。
            left_pos = list(getattr(resp.left, "end_pose", []) or ())[:3]
            right_pos = list(getattr(resp.right, "end_pose", []) or ())[:3]
            err_left = core.home_judge.position_error_m(left_pos, pos_ref[:3])
            err_right = core.home_judge.position_error_m(right_pos, pos_ref[3:])
            errs = [("left", err_left), ("right", err_right)]
            errs = [(s, e) for s, e in errs if e is not None]
            max_err_m = max((e for _, e in errs), default=0.0)
            worst = ({"side": max(errs, key=lambda kv: kv[1])[0],
                      "pos_err_cm": round(max_err_m * 100.0, 1)}
                     if errs else {"side": None, "pos_err_cm": None})
            # 武装位移（2026-10，run-6a83229ec825 诊断面）：相对本周期基线的
            # 最大单臂位移（cm）——「为什么不武装/为什么武装」的落点。
            ref = getattr(monitor, "_arm_ref", None)
            disp_cm = None
            if ref is not None:
                disps = [d for d in
                         (core.home_judge.position_error_m(left_pos, ref[0]),
                          core.home_judge.position_error_m(right_pos, ref[1]))
                         if d is not None]
                disp_cm = round(max(disps, default=0.0) * 100.0, 1) if disps else None
            zone = ("at_home" if max_err_m <= monitor.pos_tol_m
                    else "far" if max_err_m > monitor.pos_far_m
                    else "tween")
            trigger = False
            try:
                trigger = bool(monitor.tick(left_pos, right_pos))
            except Exception:
                trigger = False
            consumed = bool(getattr(monitor, "_consumed", False))
            armed = bool(getattr(monitor, "_armed", False))
            need = monitor._settle_need
            settling = monitor._return_run
            interesting = (trigger
                           or zone != getattr(self, "_home_last_zone", None)
                           or consumed != getattr(self, "_home_last_consumed", None)
                           or armed != getattr(self, "_home_last_armed", None)
                           or n % 10 == 0)
            self._home_last_zone = zone
            self._home_last_consumed = consumed
            self._home_last_armed = armed
            if interesting:
                # armed=False + zone=at_home =「蹲守 home 区但未实测离带」——
                # v8 武装门：本行即「为什么在带内却不触发」的现场解释。
                row = {"phase": "home_judge_probe", "n": n, "ok": True, "seq": seq,
                     "max_err_cm": round(max_err_m * 100.0, 1), "zone": zone,
                     "settling": settling, "need": need, "consumed": consumed,
                     "armed": armed,
                     "worst": worst, "trigger": trigger, "ref": "pos"}
                if disp_cm is not None:
                    row["disp_cm"] = disp_cm
                core.log(row)
            return self._home_latch(seq, trigger,
                                    max_err_cm=round(max_err_m * 100.0, 1))
        # 关节零位模式（未标定）：判定口径 = 判定函数——底座电机（各自 joint1）
        # 豁免（给朝向不改变臂的折叠形态），偏差对编码器零位取绝对值，带只看
        # 臂身；底座角度独立展示在 probe 里（豁免链在运行台照见性）。
        degs = [math.degrees(v) for v in left + right]
        n_left = len(left)
        judged = [(i, abs(degs[i]))
                  for i in range(len(degs)) if i != 0 and i != n_left]
        max_deg = max((d for _, d in judged), default=0.0)
        # 根因电机：哪一臂哪一电机拖后腿（底座豁免后仍不触发的判别证据）。
        if judged:
            worst_i, _ = max(judged, key=lambda kv: kv[1])
        else:
            worst_i = 0
        worst_dev = dict(judged).get(worst_i, 0.0)
        worst = {
            "side": "left" if worst_i < n_left else "right",
            "joint": worst_i + 1 if worst_i < n_left else worst_i - n_left + 1,
            "deg": round(worst_dev, 1)}
        base_deg = {
            "left": round(abs(degs[0]), 1) if degs else None,
            "right": round(abs(degs[n_left]), 1) if n_left < len(degs) else None}
        # 武装位移（run-6a83229ec825 诊断面）：相对本周期基线的最大臂身
        # 位移（度）——残摆位移 vs 远带阈值的落点。
        ref = getattr(monitor, "_arm_ref", None)
        disp_deg = None
        if ref is not None:
            disps = [d for d in
                     (core.home_judge.joints_displacement_rad(left, ref[0]),
                      core.home_judge.joints_displacement_rad(right, ref[1]))
                     if d is not None]
            disp_deg = round(math.degrees(max(disps, default=0.0)), 1) if disps else None
        zone = ("at_home" if max_deg <= math.degrees(monitor.tolerance_rad)
                else "far" if max_deg > math.degrees(monitor.far_rad)
                else "tween")
        trigger = False
        try:
            trigger = bool(monitor.tick(left, right))
        except Exception:
            trigger = False
        consumed = bool(getattr(monitor, "_consumed", False))
        armed = bool(getattr(monitor, "_armed", False))
        need = monitor._settle_need
        settling = monitor._return_run
        interesting = (trigger
                       or zone != getattr(self, "_home_last_zone", None)
                       or consumed != getattr(self, "_home_last_consumed", None)
                       or armed != getattr(self, "_home_last_armed", None)
                       or n % 10 == 0)
        self._home_last_zone = zone
        self._home_last_consumed = consumed
        self._home_last_armed = armed
        if interesting:
            row = {"phase": "home_judge_probe", "n": n, "ok": True, "seq": seq,
                 "max_deg": round(max_deg, 1), "zone": zone,
                 "settling": settling, "need": need, "consumed": consumed,
                 "armed": armed,
                 "worst": worst, "base_deg": base_deg, "trigger": trigger,
                 "ref": False}
            if disp_deg is not None:
                row["disp_deg"] = disp_deg
            core.log(row)
        # 判定行 reason/源打点在 judge_loop，锁存置位沿在本法落行溯源。
        return self._home_latch(seq, trigger, max_deg=round(max_deg, 1))

    def _home_judge_confirmed(self, state):
        """complete 终局确认后喂回状态机：本归位周期已消费 → disarm 等再次离位。
        只挂 complete 道（mistake/error 与归位无关；模型自判的 complete 确认也
        disarm——armed 会在下一次离位照体重武装，无副作用）。"""
        if state == "complete":
            monitor = getattr(self, "_home_monitor", None)
            if monitor is not None:
                monitor.confirmed(True)
            self._home_trigger_latch = False

    def _home_judge_reset_cycle(self):
        """子步推进/纠偏结束 = 新归位周期（run-65d49c13e56a 事故：消费锁只在
        「实测出带」时解锁，判定轮漏看窗口后锁焊死）。状态机复位 + 触发锁存
        清零 + 立刻重采（新周期从新鲜读数起）。"""
        monitor = getattr(self, "_home_monitor", None)
        if monitor is not None:
            monitor.reset_cycle()
        self._home_trigger_latch = False
        self._home_trigger_step = None
        self._rule_lane_suppressed = False
        self._rules_next_tick_at = 0.0

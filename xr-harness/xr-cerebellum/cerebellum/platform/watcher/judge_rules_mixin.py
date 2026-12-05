#!/usr/bin/env python3
'''规则判定头（JudgeRulesMixin）：不调模型的合成票。

从 watcher.py（2026-09 拆分）平移。watcher_scheme=rules 时判定轮由本模块合成 ongoing 票，形状与 VLM 判定结果完全同构——收集侧/滑窗/日志管道零分叉；归位规则触发在收集侧把该轮换成 complete（与 Link 的规则兜底同一通道）。
'''

import hashlib
import time

from watcher_contract import watcher_judge_id

from . import core

RULES_VOTE_REASON = "规则判定中（归位未触发）"
# 合成票进行中理由随本 run 生效的规则槽位措辞（2026-09-19 文案归位，F9）：
# 只开无运动判失败的规则 run（无归位规则）同样合成 ongoing 票，一律写
# 「归位未触发」是误述——按 home/motion 两规则的生效度（规则启用 + 依赖
# 状态已圈选，与两条 tick 的弃权门同一口径）选文案。home 默认句保留
# RULES_VOTE_REASON 原名对外兼容（泳道面板/home 场景文案锁）。
RULES_VOTE_REASON_MOTION = "规则判定中（无运动超时未触发）"
RULES_VOTE_REASON_BOTH = "规则判定中（归位未触发且无运动超时未到）"


def rules_vote_reason(home_active, motion_active):
    """规则合成票的进行中理由：按本 run 生效的规则槽位措辞。

    - 仅归位规则生效（或两规则均未生效——发车门禁已防此组合，裸启动/老
      启动器兜底）：沿用 home 默认句（RULES_VOTE_REASON 兼容锚）；
    - 仅无运动判失败生效：无运动句；
    - 两规则同开：齐全句。"""
    if home_active and motion_active:
        return RULES_VOTE_REASON_BOTH
    if motion_active:
        return RULES_VOTE_REASON_MOTION
    return RULES_VOTE_REASON


# 规则模式的默认判定节奏（秒）：无显式 --judge-interval-s / VLM_WATCHER_JUDGE_*
# 环境时 0.2s/拍——纯本地读数（GetState 一路由 10Hz 观测缓存供帧，不新增相机
# 拉流）。2026-09 v3 建制：采样节奏是探针实现细节，不是面板参数——用户语义
# 只有「进入归位区 + 连续停留达到停留判定时长（默认 1s）即触发」：0.2s 采样
# 让触发时延咬在 判定时长 内（5 连看），滑窗 2 件确认再补 ~0.4s 防抖。
# 显式给定的间隔/Hz 环境链照常生效（wire 兼容保留，非用户参数）。
RULES_JUDGE_INTERVAL_S = 0.2

# 纠错 lane 的 prompt（通用、固定——与中期/长期 prompt 一样不属于任务库；模型只回答
# 一条短纠偏动作，任务相关上下文由模板变量注入）。


class JudgeRulesMixin:
    '''规则判定合成票与有效判定节奏（原 watcher.py 1769-1810 / 2120-2136 段）。'''

    def _probe_robot_state(self):
        """规则探针共享体（2026-09-19 探针去重，F10；同日采样节拍解耦后随
        _rules_tick_due 迁到墙钟拍）：一次 GetState 返回 (resp, None)；读
        失败返回 (None, exc)。judge_home/judge_motion 两条探针曾近乎逐行
        克隆——两规则共开的判定拍曾在同一拍背靠背发两次相同 RPC。现在唯一
        调用点是 _rules_tick_due 的墙钟到期拍：该拍一次探测，结果同喂本拍
        生效的全部规则（含单规则情形——tick 永不自探测，判定轮的规则方法
        只补到期墙钟拍 + 读触发锁存，见 judge_home_mixin 头注释）。读失败
        的中性语义——监测不推进、各规则自记失败计数与探头行——由各 tick
        自理，逐字节保持。"""
        try:
            _, GetStateRequest = core._motion()
            resp = core.motion_client.call(
                "GetState", GetStateRequest(), 1.0,
                retry_once=True, address=self.args.robot_address)
            err = getattr(resp, "error", "")
            if err:
                raise RuntimeError(err)
            return resp, None
        except Exception as exc:
            return None, exc

    def _rules_toggle_actives(self):
        """(home_active, motion_active)：本 run 两条规则槽位的生效度——monitor
        在场（开关开）且依赖的判定状态已圈选（complete / error），与
        judge_home/judge_motion 两条 tick 的弃权门同一口径。合成票的进行中
        理由按它措辞（rules_vote_reason），motion-only 与 assist+rules run
        不再被「归位未触发」误述。"""
        active_states = getattr(self, "active_states", None)
        home_active = getattr(self, "_home_monitor", None) is not None and (
            active_states is None or "complete" in active_states)
        motion_active = getattr(self, "_motion_monitor", None) is not None and (
            active_states is None or "error" in active_states)
        return home_active, motion_active

    def _rules_mode(self):
        """规则判定头（watcher_scheme=rules）：本 run 不调模型，判定轮由
        _rules_vote 合成。scheme 是 launcher 下发的元数据（parse_known_args
        兼容旧启动器：缺省按 "" → 非规则模式，老行为不变）。"""
        return str(getattr(self.args, "watcher_scheme", "") or "") \
            .strip().lower() == "rules"

    def _rules_vote(self, seq, snap, triggered_at, target_instruction=None,
                    target_correction_episode=None, target_step=None):
        """规则判定头的合成票：形状与 VLM 判定结果完全同构（收集侧/滑窗/日志
        管道零分叉），只是没有模型往返——state 恒 ongoing、infer_s=0、无
        prompt 落盘（没有模型被问）；归位规则触发在 judge_loop 的既有
        「触发替换」点把本轮换成 complete（VOTE_NOTE + source=home_judge
        溯源，与 Link 兜底同一口径）。快照指纹照常取本拍 snap——判定点的
        画面绑定不因无模型而缺席。"""
        elapsed = time.time() - self.start_time
        judged_text = (target_instruction if target_instruction is not None
                       else self._judged_text())
        _plan_dispatch = self._plan_view()
        dispatch_step = (target_step if target_step is not None else
                         (_plan_dispatch.get("active") if _plan_dispatch else None))
        snap_md5 = hashlib.md5(
            snap.get("front", "").encode("ascii")).hexdigest()[:8]
        return {"seq": seq, "elapsed": elapsed, "state": "ongoing",
                "states": ["ongoing"],
                "reason": rules_vote_reason(*self._rules_toggle_actives()),
                "judge_id": watcher_judge_id(
                    getattr(self.args, "task_id", ""), seq),
                "infer_s": 0.0, "finish": "", "step": dispatch_step,
                "target_instruction": judged_text,
                "correction_episode": target_correction_episode,
                "action_match": None,
                "named_objects_located": "",
                "current_held_object": "uncertain",
                "outside_target_count": None,
                "direct_placement_evidence": None,
                "triggered_ts_unix_ms": int(triggered_at * 1000),
                "snap_ts": snap.get("ts"), "snap_md5": snap_md5,
                "snap_ts_source": snap.get("ts_source") or None,
                "snap_frame_id": snap.get("front_frame_id") or None,
                "snap_left_frame_id": snap.get("left_frame_id") or None,
                "snap_right_frame_id": snap.get("right_frame_id") or None,
                "initial_ts": None, "initial_md5": None,
                "snap_left_ts_unix_ms": snap.get("left_ts_unix_ms") or 0,
                "snap_right_ts_unix_ms": snap.get("right_ts_unix_ms") or 0}

    def _judge_interval(self):
        """EFFECTIVE judge cadence in seconds: --judge-interval-s wins and clamps into
        [0.1, 10]; 0/unset falls back to 1/--judge-hz (the Hz value clamped to the same
        band). The platform always launches with --judge-interval-s, so the raw
        args.judge_hz is usually just the argparse default — log THIS value, not that."""
        self._refresh_runtime_overrides()
        try:
            interval = float(self.args.judge_interval_s)
        except (AttributeError, TypeError, ValueError):
            interval = 0.0
        if interval > 0:
            return min(max(interval, 0.1), 10.0)
        try:
            hz = float(self.args.judge_hz)
        except (AttributeError, TypeError, ValueError):
            hz = 0.4
        return 1.0 / max(min(hz, 10.0), 0.1)

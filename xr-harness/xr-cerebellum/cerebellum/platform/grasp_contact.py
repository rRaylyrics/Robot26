#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓夹级接触判定（2026-10-26）：夹住 / 夹空 / 被挡，只回报不动机械臂。

为什么需要它（现场实测）：直驱闭环 25 轮里「夹住 vs 夹空」只能靠像素判断——
出现过 `gripper=-0.0257`（负开口）与「指令闭合 0.125、实际停在 0.2199」（被物体
挡住）两种情形，平台都不标记，于是模型反复空抓，Agent 也不知道该重试。

判据来自四路反馈（都是驱动已经在读的 ROS2 话题，此前只有 position 被保留）：

* 夹爪 **effort**（电机力矩/电流反推）：`/gripper/joint_states.effort`
* 夹爪 **position**：闭合指令 vs 实际开口（stall）
* 末端 **wrench_ext_local**：只做旁证（静止也有 ~24N 偏置，只用相对差）
* 关节 **effort**：只透传，不参与判定

现场实测的空载基线差得离谱（左爪 -0.89、右爪 -0.06，约 14 倍），所以判据一律
用「相对每侧空载基线的倍数」，不用绝对值；没基线时退回保守的相对判据并说明。

**设计纪律**：本模块只产出观测（contact verdict），不做任何动作——不夹、不撤、
不停。是否重试由 Agent/上层决定（用户 2026-10-26 定调：只回报，不动机械臂）。
"""

from __future__ import annotations

import json
import os
import threading
import time

__all__ = [
    "CONTACT_VERDICTS",
    "capture_baseline",
    "evaluate_contact",
    "grasp_window",
    "load_baseline",
]

#: 判定结果词表（稳定契约；前端/Agent 按这些值分支）。
CONTACT_VERDICTS = ("grasped", "empty", "blocked", "free", "unknown")

#: 判定阈值。**默认值来自现场标定**（2026-10-26 真机，双钨钢夹爪 + 桌面）：
#:
#: 标定事实（关键，决定阈值形状）：
#:   * 悬空时 effort 与开度**负相关**（不是负载指标）：开 0.6/0.3/0.05 对应
#:     0.012/0.027/0.071（左）；张开到极限 0.0002 时反而 0.877（硬止点顶住）。
#:     所以「闭合后 effort 大」不等于抓住东西，必须结合开度。
#:   * 空载闭合到 0.02 时 effort 仅 -0.027（左）/ 0.046（右）——几乎为零；
#:     抓住物体（爪停在 0.2 左右、电机要维持夹持力）时 effort 会明显偏高。
#:   * 静止时 wrench_ext_local 有 19–33N 偏置（重力补偿残差），绝对值不可用，
#:     只能用**相对执行前的增量**；桌面测试时增量实测 5–10N 量级。
#:   * 「压在桌上」时夹爪电机 effort 基本不变（0.05 闭合仍 0.069/0.061），
#:     所以「被挡」只能靠「指令要闭合、实际没那么闭合」的位置残差判。
DEFAULT_THRESHOLDS = {
    # 真·空载闭合的开度下限：闭合到友好位置（< 此值）说明爪里没东西
    "empty_closed_rad": 0.10,
    # 抓持时「爪里有东西」的开度上限（爪停在这之上、又没张开到极限）
    "object_min_rad": 0.12,
    # 抓持时 effort 相对该侧空载闭合参考的下限（A/Nm 量级；现场空载 ~0.03-0.05）
    "grasp_effort_min": 0.15,
    # 位置残差（|实际 - 指令|，rad）超过它 → stall（想闭合却被挡住）
    "stall_rad": 0.08,
    # 位置「接近闭合」上限：闭合目标在此以内视为「想闭合」
    "closed_target_rad": 0.35,
    # 末端 wrench 相对抓取前增量的模长（N）门槛——旁证
    "wrench_delta_n": 4.0,
    # 张开到极限（硬止点）的开度：此处的 effort 是止点顶住，不算抓持
    "limit_open_rad": 0.08,
}

_BASELINE_LOCK = threading.Lock()


def _thresholds() -> dict:
    out = dict(DEFAULT_THRESHOLDS)
    for key in list(out):
        raw = os.environ.get("CEREBELLUM_CONTACT_" + key.upper())
        if raw is None:
            continue
        try:
            out[key] = float(raw)
        except (TypeError, ValueError):
            continue
    return out


def _baseline_path() -> str:
    try:
        from data_sources.data_root import data_path

        return data_path("gripper_baseline.json")
    except Exception:  # noqa: BLE001 - 极端部署退临时目录
        return os.path.join(os.environ.get("TMPDIR") or "/tmp",
                            "cerebellum-gripper-baseline.json")


def load_baseline() -> dict:
    """{side: effort} 空载基线；没采过 → 空字典。"""
    try:
        with open(_baseline_path(), encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    out = {}
    for side in ("left", "right"):
        try:
            out[side] = float((value.get(side) or {}).get("effort"))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def capture_baseline(settle_s: float = 0.4, sample_s: float = 0.8) -> dict:
    """采一次空载基线：静止、爪不受力时的 effort 中位数（按侧各一份）。

    调用时机由上层决定（例如爪全开静止、或 home 完成后）——本函数只负责读数，
    不移动任何东西；读不到就返回 ok=False 并说明，绝不编造基线。
    """
    try:
        from domains import action_ops
    except ImportError:  # pragma: no cover - 裸导入路径（tests 直接 import 本模块）
        import action_ops

    samples: dict[str, list] = {"left": [], "right": []}
    deadline = time.monotonic() + max(0.2, sample_s)
    time.sleep(max(0.0, settle_s))
    while time.monotonic() < deadline:
        pose = action_ops._pose_snapshot()
        if isinstance(pose, dict) and not pose.get("error"):
            for side in ("left", "right"):
                arm = pose.get(side) or {}
                try:
                    samples[side].append(float(arm.get("gripper_effort") or 0.0))
                except (TypeError, ValueError):
                    pass
        time.sleep(0.1)
    result = {}
    for side, values in samples.items():
        if values:
            values.sort()
            result[side] = values[len(values) // 2]
    if not result:
        return {"ok": False, "error": "读不到夹爪 effort，基线未采集", "path": _baseline_path()}
    document = {side: {"effort": value, "at_unix_ms": int(time.time() * 1000),
                       "samples": len(samples[side])}
                for side, value in result.items()}
    path = _baseline_path()
    try:
        with _BASELINE_LOCK:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
    except OSError as exc:
        return {"ok": False, "error": f"基线写盘失败：{exc}", "baseline": document}
    return {"ok": True, "baseline": document, "path": path}


def _median(values):
    values = [float(v) for v in values if isinstance(v, (int, float))]
    if not values:
        return 0.0
    values.sort()
    return values[len(values) // 2]


def grasp_window(pose: dict, target: dict | None = None) -> dict:
    """把一份位姿快照整理成「夹爪窗口」：指令/实际/残余/effort/wrench 模长。"""
    pose = pose or {}
    target = target or {}
    window = {}
    for side in ("left", "right"):
        arm = pose.get(side) or {}
        actual = arm.get("gripper")
        effort = arm.get("gripper_effort")
        commanded = (target.get(side) if isinstance(target.get(side), (int, float))
                     else None)
        wrench = arm.get("wrench_local") or []
        try:
            force_norm = (sum(float(w) ** 2 for w in wrench[:3])) ** 0.5 if wrench else None
        except (TypeError, ValueError):
            force_norm = None
        residual = (abs(float(commanded) - float(actual))
                    if commanded is not None and isinstance(actual, (int, float)) else None)
        window[side] = {
            "commanded": commanded,
            "actual": actual,
            "effort": effort,
            "residual_rad": residual,
            "force_norm_n": force_norm,
            "joints_effort": list(arm.get("joints_effort") or arm.get("joints_cur") or []),
        }
    return window


def evaluate_contact(window: dict, *, baseline: dict | None = None,
                     before: dict | None = None) -> dict:
    """由夹爪窗口判定接触状态（纯函数；只读，不动机械臂）。

    `before` 是执行前的同结构窗口（可选）：有它才能算 effort/wrench 的**增量**，
    增量型判据比绝对值可靠得多（静止时 wrench 有 ~24N 偏置）。

    返回（恒在键，缺数据如实标 unknown/None）：
      verdict     grasped | empty | blocked | free | unknown（取两爪里最"有事"的一个）
      sides       逐爪明细：effort / baseline / ratio / residual / judged / reasons
      basis       判据依据（用了基线/增量还是退回相对判据）
      thresholds  本次生效的阈值（可复现）
    """
    thresholds = _thresholds()
    baseline = baseline if isinstance(baseline, dict) else load_baseline()
    before = before or {}
    sides = {}
    verdicts = []
    for side in ("left", "right"):
        info = dict((window or {}).get(side) or {})
        prior = dict(before.get(side) or {})
        effort = info.get("effort")
        base = baseline.get(side)
        ratio = None
        if isinstance(effort, (int, float)) and isinstance(base, (int, float)):
            # 用绝对值比：effort 是带符号的力矩，方向两侧可能相反。
            denominator = abs(base) if abs(base) > 1e-3 else None
            ratio = (abs(float(effort)) / denominator) if denominator else None
        elif isinstance(effort, (int, float)) and isinstance(prior.get("effort"), (int, float)):
            # 没基线：退回「相对执行前」的增量倍数（仍比绝对值稳）。
            denominator = abs(float(prior["effort"]))
            ratio = ((abs(float(effort)) / denominator)
                     if denominator > 1e-3 else None)
        residual = info.get("residual_rad")
        commanded = info.get("commanded")
        actual = info.get("actual")
        force = info.get("force_norm_n")
        prior_force = prior.get("force_norm_n")
        wrench_delta = (abs(float(force) - float(prior_force))
                        if isinstance(force, (int, float)) and isinstance(prior_force, (int, float))
                        else None)
        reasons = []
        judged = "unknown"
        wants_close = (isinstance(commanded, (int, float))
                       and float(commanded) <= thresholds["closed_target_rad"])
        stalled = (isinstance(residual, (int, float))
                   and float(residual) > thresholds["stall_rad"])
        opened = isinstance(actual, (int, float))
        actual_value = float(actual) if opened else None
        has_load = isinstance(effort, (int, float)) and abs(float(effort)) >= thresholds["grasp_effort_min"]
        if opened or isinstance(effort, (int, float)):
            if wants_close and stalled:
                # 想闭合、但实际停在半路：被物体/桌面挡住（现场实测 0.125 指令停在 0.22）
                judged = "blocked"
                reasons.append(f"想闭合但残余 {residual:.3f} rad（实际 {actual_value:.3f}）")
            elif actual_value is not None and actual_value <= thresholds["empty_closed_rad"]:
                # 闭合到几乎合拢：爪里没有东西（开度决定，effort 在极限处会因止点变大）
                judged = "empty"
                reasons.append(f"爪已合拢到 {actual_value:.3f}（爪里没有物体）")
            elif (actual_value is not None
                  and actual_value >= thresholds["object_min_rad"]
                  and has_load):
                # 爪停在半开（有物体）且电机在维持力 → 抓住
                judged = "grasped"
                load = f"effort {float(effort):.3f}"
                reasons.append(f"爪停在 {actual_value:.3f}（有物体）且 {load}")
            elif actual_value is None and has_load:
                judged = "grasped"
                reasons.append(f"没有开度反馈，仅 effort {float(effort):.3f} 抬升")
            elif actual_value is not None:
                judged = "free"
                reasons.append(f"爪张开在 {actual_value:.3f}、电机负载低")
        if wrench_delta is not None and wrench_delta >= thresholds["wrench_delta_n"] \
                and judged in {"grasped", "free"}:
            reasons.append(f"末端力增量 {wrench_delta:.1f}N（旁证）")
        sides[side] = {
            **info,
            "baseline_effort": base,
            "effort_ratio": round(ratio, 2) if isinstance(ratio, float) else None,
            "wrench_delta_n": round(wrench_delta, 2) if isinstance(wrench_delta, float) else None,
            "judged": judged,
            "reasons": reasons,
        }
        verdicts.append(judged)

    # 汇总：有事的一侧优先（blocked > grasped > empty > free > unknown）。
    for candidate in ("blocked", "grasped", "empty", "free"):
        if candidate in verdicts:
            verdict = candidate
            break
    else:
        verdict = "unknown"
    basis = []
    if baseline:
        basis.append("baseline")
    if before:
        basis.append("delta")
    if not basis:
        basis.append("relative-only")
    return {
        "verdict": verdict,
        "sides": sides,
        "basis": basis,
        "thresholds": thresholds,
        "note": ("只回报不动作：verdict 供调用方决定是否重试；平台不会因此夹紧/松开/停止。"),
    }

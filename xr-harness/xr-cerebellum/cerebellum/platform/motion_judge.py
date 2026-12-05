#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无运动判失败（motion judge）纯逻辑——规则判定方案的失败判定规则，与线程/IO
解耦以便单测直接驱动（与 home_judge.py 同款建制）。

语义（2026-10 建制，用户定调）：
- run 开了「无运动判失败」后，判定头按**本方案自身的判定节奏**逐轮核对双臂——
  任一关节相对「最近一次运动定格」的累计位移超阈值即记一次运动；连续无运动
  累计达到判定时长（motion_judge_timeout_s，默认 10s）的判定轮把本轮判定
  **替换为 error**（与归位触发同一通道：走本道滑窗 confirm_n 确认，不开第二
  套闸）；未超时 = 原判原递。
- 仅规则判定方案支持（Link 的失败判定由模型给出、人工判定人判终局）；依赖
  「失败」（error）判定状态圈选——error 未圈选时整个功能就地无效（与归位
  判断「complete 未圈选不替换」同款弃权门）。
- 累计口径（参考定格，而非相邻两拍差分）：伺服保持位置的编码器底噪来回抖动
  不累计（相对定格的偏差始终压不进阈值）；缓慢爬行（每拍位移都小于阈值）
  相对定格累计超阈值照样记运动——「没有任何运动」按几何位移判，不按速度判。
- 失联中立：GetState 读数缺失的拍既不累计静止、也不清零静止（读数无效 ≠
  静止证据，也不是运动证据）——与归位判断的失联中立同款哲学。
- 暂停/悬停/弹窗/接管期间不计时：判定派发在这类相位全面暂停（dispatch 门），
  监测也只在运行相位喂拍（与归位判断同一套墙钟拍采样、与判定节拍解耦）——
  静止预算是「运行时间」预算，恢复后需连续又攒满判定时长才触发。实现锚
  （F1）：watcher/judge_motion_mixin
  ._motion_tick_one 的相位门（不喂拍 + 静止计数清零一步到位）——曾靠墙钟
  拍共享通道照喂，接管超判定时长即置触发、恢复后把 run 判死（与本契约直接
  冲突）；门只加在 motion 侧，home 侧照喂墙钟拍是刻意的（不漏离带窗）。

反误判常量级（刻意不做用户参数）：
- 运动阈值 MOTION_EPSILON_DEG = 1°：实机伺服保持位置的编码器底噪（±0.1° 量级）
  与 IK 轻微漂移压不进 1°；任何真实动作（含最慢速接近）累计 1° 很快到达。
- 静止所需连看看数：判定时长按判定节奏折算（ceil(timeout/拍间隔)），且 ≥2
  看兜底（与归位落稳同一折算口径）。
"""

from __future__ import annotations

import math

# 秒→判定看数折算是两个 monitor 的同一份规则（曾逐行重复）——home_judge 是
# 纯逻辑叶子模块（仅 stdlib），这里复用其 seconds_to_rule_ticks，无循环依赖。
import home_judge

# 无运动判定时长（秒）默认值与合法带。
DEFAULT_TIMEOUT_S = 10.0
TIMEOUT_BAND_S = (1.0, 300.0)

# 「算运动」的任一关节累计位移阈值（度；刻意内置，不是面板参数）。
MOTION_EPSILON_DEG = 1.0
# 无节奏提示时的兜底看数（与 home_judge.RETURN_TICKS_REQUIRED 同一口径）。
MIN_TICKS = 2

# 自动票随判定携带的说明文本与溯源标签（落 watcher 日志/邮件/回放判定事件，
# 让复盘一眼分辨「这笔 error 是无运动规则记的」；source 口径同 home_judge）。
VOTE_NOTE = "机械臂长时间无运动自动判失败"
VOTE_SOURCE = "motion_judge"


def _flatten_valid(left, right):
    """双臂关节读数拉平成弧度扁平表；读数缺失/非有限数返回 None（失联中立：
    整拍无证据力——不累计静止、也不清零静止）。"""
    if not left or not right:
        return None
    try:
        values = [float(v) for v in list(left) + list(right)]
    except (TypeError, ValueError):
        return None
    if not values or any(not math.isfinite(v) for v in values):
        return None
    return values


def joints_moved(reference, current, epsilon_rad):
    """任一关节相对参考定格的位移 > 阈值即「有运动」。形状不齐（电机数变了）
    由调用方重锁定格，这里不做形状裁决。读数在 flatten 层已验有限。"""
    if reference is None or current is None:
        return False
    if len(reference) != len(current):
        return False
    return any(abs(b - a) > epsilon_rad for a, b in zip(reference, current))


class MotionJudgeMonitor:
    """单 run 的无运动监测（无线程、无 IO；由调用方按本头判定节奏逐轮喂读数）。

      - 首拍定格参考（从未触发——没有「上一次运动」就没有静止可算）；
      - 任一关节相对参考累计位移 > 阈值 → 记一次运动：参考重锁到本拍、静止
        计数清零；
      - 无运动拍静止计数累加，凑满 still_need（判定时长按节奏折算，≥2 看）
        → 触发（调用方据此把本轮判定替换为 error）；
      - 读数缺失拍中立：计数原样定格（既不加也不清）。
    """

    def __init__(self, timeout_s=DEFAULT_TIMEOUT_S, tick_interval_s=None,
                 epsilon_rad=None):
        self.timeout_s = float(timeout_s)
        self.epsilon_rad = (math.radians(MOTION_EPSILON_DEG)
                            if epsilon_rad is None else float(epsilon_rad))
        self._reference = None
        self._still = 0
        # 静止看数折算（与归位落稳同一份 seconds_to_rule_ticks）：双下限——
        # 物理墙钟结算（timeout_s）+ 至少 2 连看（慢节奏头单看只是瞬时采样）。
        self._still_need = home_judge.seconds_to_rule_ticks(
            self.timeout_s, tick_interval_s, MIN_TICKS)

    def tick(self, left, right):
        """喂一拍本头判定的双臂关节读数（弧度表）。返回 True = 连续无运动已
        累计达到判定时长（本轮应替换为 error）。"""
        values = _flatten_valid(left, right)
        if values is None:
            return False  # 失联中立
        if self._reference is None or len(values) != len(self._reference):
            # 首拍 / 电机数变化：重锁定格，静止从零起算。
            self._reference = values
            self._still = 0
            return False
        if joints_moved(self._reference, values, self.epsilon_rad):
            self._reference = values
            self._still = 0
            return False
        self._still += 1
        return self._still >= self._still_need

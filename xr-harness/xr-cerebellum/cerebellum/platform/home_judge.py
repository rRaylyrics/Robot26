#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归位判断（home judge）纯逻辑——三判定头共用的归位状态机，与线程/IO 解耦
以便单测直接驱动。

语义（用户定调，第三版 = 替换模型；2026-09 建制补记）：
- run 开了「归位判断」后，判定头按**本方案自身的判定节奏**逐轮核对双臂——
  Link = --judge-interval-s（规则兜底）；规则判定头（watcher_type=rules）同
  一道（归位规则即判定来源，未触发 = 合成 ongoing 票）。节奏与确认次数
  （滑窗 confirm_n）不再单开参数，全跟方案走。**人工判定不提供规则兜底**
  （用户定调：人判的就是终局，自动票不入场——0.8s/票平台合成支路已整链移除，
  /run 对显式 human+home_judge 直接 400）。
- 「归位 = 双臂全部关节 |pos| ≤ 容差（缺省 5°）」——量程/伺服抖动下不要求
  绝对零位，带内都算归位。读数缺失那一看按「不归位」处理且不计为离开。
- 触发时把该轮判定**替换为 complete**（Link 换 VLM 票、规则头换合成票），
  走被替换道本有的确认防抖；未触发 = 原判原递。
- 语义补记（v8，用户现场实测定调，反转 v4）：**先离带才算归位**——监控
  构造即 disarmed，必须实测到一拍「在带外」（读数有效且出带）才武装；未
  武装的带内蹲守不累计落稳、永不触发。动机：机器人平时就停在 home 区，
  run 一发车第一拍就带内，v4「蹲守零位同样记完成」会让 run 一秒自动
  complete、任务根本没跑（用户实测：发车即结束）。消费锁照旧由
  「离带 → 回落稳」解除（离带同时也是再武装，多步 plan 每步归位各自记
  一笔）。失联拍不武装（读数无效 ≠ 离位证据）。
- 双臂口径（2026-10 用户定调补记，语义自 v8 起未变）：**触发 = 双臂同时
  处于归位带内**（任一臂出带即不算归位，落稳清零）；**武装 = 任一臂实测
  离开判断带即可**（不用双臂都离开——另一臂全程蹲守 home 区也照常用它
  开启判定）。操作台「归位带」行按臂分行显示实时状态与距离
  （status.py active_home_arms；web 当前任务卡同口径渲染）。
- **「离开判断带」= 实质位移（v11，run-6a83229ec825 事故）**：武装门从
  「任拍出带即武装」升级为**任一臂相对本归位周期基线的位移过「真实
  离位」远带**（位姿 = max(15cm, 3×半径)；关节 = max(15°, 2×容差)）——
  基线定格在本周期（发车 / 每步子步推进 reset_cycle 后）的首个有效读
  数首拍位置（发车即刻处于带外者照样可用其后「真离开的下一拍」武装，
  不拿自己把自己已经带外的第一拍当基线位移 0）。事故机理：步进复位后
  机械臂残摆让末端在 home 球附近 ±几厘米甩进甩出，一拍 tween 即复武装，
  摆回球内落稳 1 秒连带把从未执行的步 4/5 双双判完成。**带内微挪/伺服
  残摆不算离开**——相应也意味步动作幅度须超过远带尺度（位姿 15cm 级 /
  关节 15° 级）才算一次离开，仅做微挪的局部半步不适用归位判完成。
- 反误判两件套（用户实测：真机归位有轻微挪动/小范围移动，伺服也会瞬时抖动）：
  1. **落稳要连续在带内约 SETTLE_S 秒**（换算成看数：SETTLE_S/判定间隔，不足
     1 看按 1 看）——任务轨迹瞬穿零位带、落地弹跳、伺服跳变单拍一律滤掉；
     far 带只作日志分带显示（far/tween/at_home），不参与判定。
  2. 确认后本归位周期即消费——同窗口蹲守零位不重复计；离带再回落稳才会
     再来一票。
- 语义补记（v7，用户定调）：**home 区域 = 末端位姿球**。平台「归零」
  (ReturnHome) 归零到的是笛卡尔 home 位姿，IK 稳态解不唯一——同一 home
  位姿的合法关节分配里 joint4/joint5 能漂 ±9~12°，关节空间判定拿容差
  怎么调都糊不住（5° 漏判、15° 误判）。位姿球与归零目标同一空间：
  「两臂末端各自落进球心 ± 半径」（只看位置 xyz，不看朝向，不看夹爪），
  IK 散射在结构上不可见（实机归零落地位置散布实测 ≤4mm，默认半径 6.66cm
  ≈ 16× 裕量）。标定（/home-judge/calibrate 存当前双臂 end_pose xyz 为
  球心）后进入位姿模式；未标定 = 按关节编码器零位判定（老行为）。
  （v6 关节基准方案在合入前被本版取代——同一「标定」按钮语义整体换轨。）
- 持物否决（v9，2026-09-19 判据复核，run-93d542e73413 事故）：归位位置只
  证明「臂到了 home」，证明不了「已释放」——被替换票的模型自报仍持物
  （current_held_object）时，verdict 层保留模型票不替换（谓词同判定道释
  放门，放置类子步生效）。事故链：香蕉全程未离开夹爪而归位照判 complete，
  步 1 误判推进后步 2/3 连环误判（用户现场实测定调）。
"""
from __future__ import annotations

import math

# 容差（度）：关节模式 /run 与 settings 的唯一旋钮（节奏/确认次数跟随判定
# 方案本身）。
DEFAULT_TOLERANCE_DEG = 5.0
TOLERANCE_BAND_DEG = (0.5, 45.0)

# 位姿模式（v7）：球半径（米）与球心形状。球心 = 双臂末端 xyz 扁平表
# [lx, ly, lz, rx, ry, rz]，恒 6（存在即位姿模式，None = 关节零位模式）。
# 半径默认 6.66cm（2026-09-24 放宽：实机归零落地位置散布 ≤4mm，≈16× 裕量），
# 该量级的球在工作空间里仍算「贴着 home」。
DEFAULT_POS_TOLERANCE_M = 0.0666
POS_TOLERANCE_BAND_M = (0.005, 0.5)
POS_REF_LEN = 6
# 球心坐标量级护栏（标定值合法性，非工作空间定义）：单轴 |v| ≤ 3m。
POS_REF_ABS_MAX_M = 3.0
# 位姿模式的远带（只作 probe 分带显示）：≥15cm 明确不是落点散布。
POS_LEAVE_FAR_MIN_M = 0.15
POS_LEAVE_FAR_FACTOR = 3.0

# 反误拍常量级（刻意不做用户参数）：
# 「真实离位」远带下限：任意关节甩出 15° 明确不是伺服轻微抽动；且始终 ≥
# 2× 归位容差（用户把容差调大时门槛如实随行）。
LEAVE_FAR_MIN_DEG = 15.0
LEAVE_FAR_FACTOR = 2.0
# 回零「落稳」需连续带内的墙钟时长（秒）：换算成各头的判定看数，不足 1
# 看按 1 看——Link(按判定间隔)、规则头(默认 1s/拍) 都是同一
# 物理口径：轨迹瞬穿带/落地弹跳一律滤掉。2026-09 起成为用户旋钮
# （home_judge_settle_s，「停留判定时长」）——归位判断有自己的判断逻辑：
# 连续在带内达到本时长即判 complete，不再跟随宿主方案的判定参数。
SETTLE_S = 1.0
SETTLE_BAND_S = (0.2, 10.0)   # 停留判定时长的合法带（秒）
RETURN_TICKS_REQUIRED = 2  # 无节奏提示时的兜底看数（老 fixture 兼容）
# 规则状态机的墙钟采样拍（2026-09-19，run-65d49c13e56a 事故复盘）：归位/无
# 运动监测的 tick 曾与「判定轮」绑定——判定节拍会被 shed/跨步陈票/慢推理
# 拉垮（实测 7-10s/票），「离带→回带」窗口整个漏看、消费锁焊死、1s 落稳
# 膨胀成十几秒。现在监测按本拍长墙钟采样（判定循环的空转/收集等待点都喂），
# 落稳/静止看数按本拍长折算 = 用户旋钮的秒数就是墙钟秒数。
RULE_TICK_S = 0.2
# （人工判定头 0.8s 平台合成票支路 HUMAN_HEAD_VOTE_S 已随「人工不需要规则
# 兜底」建制整链移除；节奏提示一律来自判定头自身的判定间隔。）

# 自动票随判定携带的说明文本——落 watcher 日志、邮件与回放判断事件，让复盘
# 一眼分辨「这步 complete 是归位判断自动记的，不是模型/人判的」。
VOTE_NOTE = "机械臂归位自动判定"
VOTE_SOURCE = "home_judge"

# 底座旋转电机（joint index 0）不计入零位带判定（用户定调）：它给整条臂
# 的「朝向」，绕铅垂轴转动本身不改变臂的折叠形态——「折叠对齐收回」由
# joint2 起的臂身电机描述。豁免的是唯一一台底座电机；臂身电机仍要各自
# 落带。（仅关节模式适用；位姿模式里底座转向天然移动末端位置，无需豁免。）
BASE_JOINT_SKIP = 1


def seconds_to_rule_ticks(value_s, tick_interval_s, min_ticks):
    """秒 → 判定看数的共享换算（2026-09-19 提取：归位落稳与无运动静止两段
    折算曾逐行重复，只换名字）。语义逐字节保持两处原实现：
    - 节奏提示缺失/非法（None/非数/≤0）→ 回 min_ticks 兜底看数（无节奏提示
      时慢节奏头单看只是瞬时采样，至少 min_ticks 连看）；
    - 正节奏 → ceil(value_s / period) 物理墙钟折算，且双下限 min_ticks
      （判定时长短于拍间隔时仍至少 min_ticks 连看，防单拍瞬穿误判）。
    ≤0/出带的 value_s 由发车侧（watcher.py 构造前带检）回默认，本函数只
    做折算不动取值。"""
    try:
        period = float(tick_interval_s or 0.0)
    except (TypeError, ValueError):
        period = 0.0
    if period > 0:
        return max(min_ticks, int(math.ceil(float(value_s) / period)))
    return min_ticks


def normalize_pos_ref(ref):
    """home 球心（米扁平表 [lx, ly, lz, rx, ry, rz]，恒 6）。None/空 =
    未标定，按关节编码器零位判定（老行为）。返回 tuple 或 None；长度错/
    非数/NaN 抛 ValueError——end_pose 恒 3 分量，不存在关节模式那种「实机
    电机数不一致」的运行时场景，形状错 = 配置错，构造期就该响。"""
    if ref is None:
        return None
    values = tuple(float(v) for v in ref)
    if not values:
        return None
    if len(values) != POS_REF_LEN:
        raise ValueError(
            f"home_judge pos ref 需为 {POS_REF_LEN} 元（双臂 xyz），实收 {len(values)}")
    if any(not math.isfinite(v) for v in values):
        raise ValueError("home_judge pos ref 含非有限数")
    return values


def joints_at_home(joints, tolerance_rad):
    """单臂是否「在零位带内」（关节模式）：臂身关节（joint2 起，见
    BASE_JOINT_SKIP）|pos| 全部 ≤ 容差。读数缺失（None/空列表/不足 2 电机）
    返回 False（不算「离开」的证据，只算「这次没确认归位」）。"""
    if not joints or len(joints) <= BASE_JOINT_SKIP:
        return False
    try:
        return all(abs(float(value)) <= tolerance_rad
                   for i, value in enumerate(joints) if i >= BASE_JOINT_SKIP)
    except (TypeError, ValueError):
        return False


def positions_at_home(xyz, ref_xyz, tolerance_m):
    """单臂是否「在 home 球内」（位姿模式，v7）：末端位置到球心的欧氏距离
    ≤ 半径。只看位置 xyz（取前 3 分量）——朝向/夹爪不进判定（用户定调）。
    读数缺失（None/不足 3 分量/非有限数）返回 False，同关节模式的失联中立。"""
    if not xyz or len(xyz) < 3:
        return False
    try:
        dx = float(xyz[0]) - float(ref_xyz[0])
        dy = float(xyz[1]) - float(ref_xyz[1])
        dz = float(xyz[2]) - float(ref_xyz[2])
    except (TypeError, ValueError, IndexError):
        return False
    if not all(math.isfinite(v) for v in (dx, dy, dz)):
        return False
    return math.sqrt(dx * dx + dy * dy + dz * dz) <= float(tolerance_m)


def position_error_m(xyz, ref_xyz):
    """末端位置到球心的距离（米；probe/归位带展示用）。读数缺失/非有限
    返回 None。"""
    if not xyz or len(xyz) < 3:
        return None
    try:
        dx = float(xyz[0]) - float(ref_xyz[0])
        dy = float(xyz[1]) - float(ref_xyz[1])
        dz = float(xyz[2]) - float(ref_xyz[2])
    except (TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) for v in (dx, dy, dz)):
        return None
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def joints_any_far(joints, far_rad):
    """单臂某关节是否甩出远带（|pos| > far_rad）。读数缺失返回 False。"""
    if not joints:
        return False
    try:
        return any(abs(float(value)) > far_rad for value in joints)
    except (TypeError, ValueError):
        return False


def joints_worst_dev(joints):
    """单臂臂身电机（joint2 起，底座豁免）中偏差最重的电机：(电机号 1 基,
    绝对偏差弧度)——操作台「每个臂还差多少进带」的显示用。读数缺失/
    非数/非有限 → None（与 joints_at_home 的失联口径一致：不算证据，
    只算「这次没读准」）。"""
    if not joints or len(joints) <= BASE_JOINT_SKIP:
        return None
    worst = None
    for i, value in enumerate(joints):
        if i < BASE_JOINT_SKIP:
            continue
        try:
            dev = abs(float(value))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(dev):
            return None
        if worst is None or dev > worst[1]:
            worst = (i + 1, dev)
    return worst


def joints_displacement_rad(joints, ref_joints):
    """单臂臂身电机**相对基线姿态**的最大位移（弧度；底座豁免）——武装
    门 v11 的位移面（run-6a83229ec825：微挪不算离开，位移须过远带才武装）。
    读数缺失/长度不齐/非数/非有限 → None（失联中立）。"""
    if (not joints or not ref_joints
            or len(joints) <= BASE_JOINT_SKIP
            or len(ref_joints) <= BASE_JOINT_SKIP):
        return None
    n = min(len(joints), len(ref_joints))
    worst = None
    for i in range(BASE_JOINT_SKIP, n):
        try:
            disp = abs(float(joints[i]) - float(ref_joints[i]))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(disp):
            return None
        worst = disp if worst is None else max(worst, disp)
    return worst


class HomeJudgeMonitor:
    """单 run 的归位状态机（无线程、无 IO；由调用方按本头判定节奏逐轮喂读数）。

    两种模式（v7，按是否带 pos_ref 静态分派，一 run 内不切换）：
      - pos_ref = None → **关节模式**：tick（双臂关节弧度表），双臂臂身电机全落
        零位容差带 = 在带内（老行为）；
      - pos_ref 6 元 → **位姿模式**：tick（双臂末端 xyz 米表，end_pose 前 3 分量），
        两臂末端全落「球心 ± pos_tol_m」 = 在带内。IK 关节散射在该空间不可见。

    语义（用户定调）——「打开归位判断 = 归位即认完成」，武装门（v11，
    run-6a83229ec825 位移口径）：
      - **实质离位才武装**：构造即 disarmed；「归位周期基线」定格落在本
        周期首个有效读数姿态（发车或每步子步推进 reset_cycle 后），任一
        臂相对基线的位移过「真实离位」远带（位姿 = pos_far_m；关节 =
        far_rad）→ armed。未武装的带内蹲守不累计落稳、永不触发——机器人
        平时就停在 home 区，run 发车即带内是常态；而步进复位后的 home 区
        残摆/wobble 也不复武装——微挪/伺服抖动不算离开（老式「任拍出带
        即武装」在 run-6a83229ec825 把从未执行的步 4/5 连带判完成；失联
        拍不武装——读数无效 ≠ 离位证据）。
      - 武装后，双臂均在带内：连看带内累加落稳计数，凑满 settle 看数 →
        触发（调用方据此替换/合成本轮判定）。
      - 离带（关节模式=任意关节超出容差；位姿模式=任一末端出球）或读数缺失：
        落稳清零、消费锁解除，不触发（过渡带如实判定「还没归位落稳」）。
      - 消费锁：一次触发经本头本道确认（confirmed(True)）后锁定——同一落稳
        窗口内不再反复触发；离开带再回来清除锁定，凑满落稳照次再触发
        （多步 plan 每步归位各自记一笔；离带本身亦保持 armed）。
    confirmed(done) 在触发轮确认后喂回：终局/子步推进都意味本归位周期已被
    消费 → 锁定等下次离带；连判未满的候选不确认，窗口内落稳计数定格、继续
    凑票（每轮都是触发轮直到确认）。

    settle 看数：tick_interval_s 提示给定时按 SETTLE_S/间隔上取整（物理墙钟
    口径随判定节奏自适应）；不给提示回落 RETURN_TICKS_REQUIRED（2 看）。
    far 带（far_rad / pos_far_m）不作判定依据——仅作观测分带
    （far/tween/at_home 的日志显示）。
    """

    def __init__(self, tolerance_rad, settle_s=SETTLE_S, tick_interval_s=None,
                 pos_ref=None, pos_tol_m=None):
        self.tolerance_rad = float(tolerance_rad)
        self.far_rad = max(math.radians(LEAVE_FAR_MIN_DEG),
                           LEAVE_FAR_FACTOR * self.tolerance_rad)
        # home 球心（米扁平表 双臂 xyz，恒 6；None = 关节零位模式）。形状错
        # 在构造期就抛 ValueError（配置错），不会拖到运行时。
        self.pos_ref = normalize_pos_ref(pos_ref)
        self.pos_tol_m = (float(pos_tol_m) if pos_tol_m is not None
                          else DEFAULT_POS_TOLERANCE_M)
        self.pos_far_m = max(POS_LEAVE_FAR_MIN_M,
                             POS_LEAVE_FAR_FACTOR * self.pos_tol_m)
        self._armed = False      # 武装门：实质离位（相对基线位移过远带）
        self._consumed = False   # 消费锁：确认后真到离带才解锁
        self._return_run = 0
        # 归位周期基线（2026-10，run-6a83229ec825）：本周期首个有效读数姿态，
        # 武装位移相对它度量——home 区残摆 vs 基线位移 ≈0 不武装；任务动作
        # （取放路径远带尺度）必然过关。reset_cycle 归零重等定格。
        self._arm_ref = None
        # 落稳看数折算（与无运动判失败同一份 seconds_to_rule_ticks）：双下限——
        # 物理墙钟结算（SETTLE_S）+ 至少 2 连看（慢节奏头如 Link 1s/判 单看只是
        # 瞬时采样，瞬穿带会被误读成「落稳」）。
        self._settle_need = seconds_to_rule_ticks(
            settle_s, tick_interval_s, RETURN_TICKS_REQUIRED)

    @staticmethod
    def _read_valid(values, min_len):
        """本臂读数是否「有效到可当证据」：够长且参与判定的前 min_len 分量
        均为有限数。失联/残缺/非数 = 中立（既不算在带内，也不算离位证据）。"""
        if not values or len(values) < min_len:
            return False
        try:
            return all(math.isfinite(float(v)) for v in values[:min_len])
        except (TypeError, ValueError):
            return False

    def _in_band(self, left, right):
        if self.pos_ref is not None:
            return (positions_at_home(left, self.pos_ref[:3], self.pos_tol_m)
                    and positions_at_home(right, self.pos_ref[3:], self.pos_tol_m))
        return (joints_at_home(left, self.tolerance_rad)
                and joints_at_home(right, self.tolerance_rad))

    def _valid_readings(self, left, right):
        if self.pos_ref is not None:
            return (self._read_valid(left, 3) and self._read_valid(right, 3))
        # 关节模式：判定看臂身（底座豁免）——有效 = 有臂身读数且臂身分量
        # 均有限（底座位不参与，坏了也不影响证据力）。
        def one(arm):
            if not arm or len(arm) <= BASE_JOINT_SKIP:
                return False
            return self._read_valid(arm[BASE_JOINT_SKIP:],
                                    len(arm) - BASE_JOINT_SKIP)
        return one(left) and one(right)

    def _displacement(self, arm, ref_arm):
        """单臂**相对归位周期基线**的最大位移（位姿 = 末端 xyz 欧氏距离（米）;
        关节 = 臂身电机位移（弧度））。读数失联 → None（失联中立）。"""
        if arm is None or ref_arm is None:
            return None
        if self.pos_ref is not None:
            return position_error_m(arm, ref_arm)
        return joints_displacement_rad(arm, ref_arm)

    def _leave_far(self, disp):
        """位移是否过「真实离位」远带（位姿 = pos_far_m; 关节 = far_rad）。"""
        if disp is None:
            return False
        far = self.pos_far_m if self.pos_ref is not None else self.far_rad
        return disp > far

    def tick(self, left, right):
        """喂一拍本头判定的双臂读数（关节模式 = 关节弧度表；位姿模式 = 末端
        xyz 米表）。返回 True = 本拍「已武装 + 在带内落稳凑满」触发。"""
        if not self._armed:
            # 武装门 v11（run-6a83229ec825）：相对本周期基线的实质位移过远带
            # 才是「离开判断带」——带内微挪/伺服残摆不复武装。基线定格于
            # 本周期首个有效读数；失联拍不定格不武装（失联中立）。
            if self._valid_readings(left, right):
                if self._arm_ref is None:
                    self._arm_ref = (tuple(map(float, left)),
                                     tuple(map(float, right)))
                dl = self._displacement(left, self._arm_ref[0])
                dr = self._displacement(right, self._arm_ref[1])
                if self._leave_far(dl) or self._leave_far(dr):
                    self._armed = True
            self._return_run = 0
            return False
        if not self._in_band(left, right):
            # 离带/读数缺失：落稳要求连看带内——清零；消费锁一并解除
            # （离开带再回来凑满落稳照次再触发，对应多步 plan 每步归位）。
            self._return_run = 0
            self._consumed = False
            return False
        if self._consumed:
            # 本次落稳周期已消费：带内保持不触发，直到下一次离带解锁（落稳
            # 计数定格，窗口内候选继续凑票语义由「不触发」前那轮保留）。
            self._return_run = self._settle_need
            return False
        self._return_run += 1
        return self._return_run >= self._settle_need

    def reset_cycle(self):
        """子步推进/纠偏结束时开新归位周期（2026-09-19，run-65d49c13e56a 事故）：
        武装/消费锁/落稳计数/周期基线全复位——新子步是新物理任务，必须重新
        实测「离开（相对新基线实质位移过远带）→ 归位落稳」才作数。旧实现
        只有「实测出带」一条路解锁消费锁；判定轮把出带窗口漏看时锁从此焊死
        ——臂进了 home 区停再久也不触发（该 run 步 2 全程：consumed 定格
        True、触发永不发）；复位后 home 区残摆立即复武装则隔壁事故
        （run-6a83229ec825：从未执行的步被连带判完成）。"""
        self._armed = False
        self._consumed = False
        self._return_run = 0
        self._arm_ref = None

    def confirmed(self, done=True):
        """触发轮已确认：终局/陈旧都意味本归位周期已被消费——锁定重触发
        （窗口保持）；离开带再回才解除。连判未满的候选不调用本函数。"""
        if done:
            self._consumed = True

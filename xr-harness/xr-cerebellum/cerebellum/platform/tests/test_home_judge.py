# -*- coding: utf-8 -*-
"""归位判断（home_judge）单测——纯逻辑/参数解析/settings 清洗/标定端点四层。

覆盖口径：
- home_judge.py：关节零位判定（容差边界/读数缺失）、位姿球判定（v7：球心/
  半径/端点球外）、HomeJudgeMonitor 状态机（v11 武装门——相对周期基线
  实质位移过远带才算离开、微挪不复武装、失联不武装、离带清看、消费锁）
  与位置误差函数；
- run_request.parse_run_request：开关/容差/球心/球半径的合并与带外 400；
- settings_store._sanitize_settings：三态合并与带外 ValueError；
- server._home_judge_calibrate_payload：当前位姿存仓 / 清除 / 读失败；
- launch argv 源码扫描：球心/半径 argv 恒 --flag=value 等号形式（负数球心
  分开两 token 会被 argparse 当 flag——现场实锤的 watcher 秒退）。
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import home_judge  # noqa: E402
import run_request  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402


class JointsAtHomeTests(unittest.TestCase):
    def test_all_within_tolerance_is_home(self):
        tol = math.radians(5.0)
        self.assertTrue(home_judge.joints_at_home([0.0, 0.01, -0.01], tol))

    def test_boundary_inclusive(self):
        tol = math.radians(5.0)
        self.assertTrue(home_judge.joints_at_home([tol, -tol], tol))

    def test_any_joint_beyond_tolerance_not_home(self):
        tol = math.radians(5.0)
        self.assertFalse(home_judge.joints_at_home([0.0, 0.0, 0.2], tol))

    def test_missing_readings_not_home(self):
        tol = math.radians(5.0)
        self.assertFalse(home_judge.joints_at_home(None, tol))
        self.assertFalse(home_judge.joints_at_home([], tol))

    def test_non_numeric_readings_not_home(self):
        tol = math.radians(5.0)
        # 非数值要落在臂身（底座位已被豁免跳过）
        self.assertFalse(home_judge.joints_at_home([0.0, "x", 0.0], tol))

    def test_base_joint_exempt_folded_arm_is_home(self):
        """底座电机（joint1）豁免判定：底座任意转向 + 臂身带内 = 归位
        （朝向不改变折叠形态）。"""
        tol = math.radians(5.0)
        self.assertTrue(home_judge.joints_at_home(
            [math.radians(120.0), 0.01, -0.02, 0.0, 0.03], tol))

    def test_base_exempt_does_not_rescue_unfolded_body(self):
        """底座豁免不捞臂身偏差：joint2 出带 → 仍判不归位。"""
        tol = math.radians(5.0)
        self.assertFalse(home_judge.joints_at_home(
            [math.radians(90.0), math.radians(20.0), 0.0, 0.0], tol))

    def test_insufficient_joint_count_not_home(self):
        """<2 电机的读数兜不回判定（豁免底座后臂身无一可信读数）。"""
        tol = math.radians(5.0)
        self.assertFalse(home_judge.joints_at_home([0.0], tol))


class JointsWorstDevTests(unittest.TestCase):
    """arm 分行显示的度能源：臂身偏差最重的电机（底座豁免同判定）。"""

    def test_worst_joint_and_dev(self):
        item = home_judge.joints_worst_dev(
            [math.radians(90.0),   # 底座（豁免）——再大也不进报告
             math.radians(-12.0), math.radians(3.5)])
        joint_no, dev = item
        self.assertEqual(joint_no, 2)
        self.assertAlmostEqual(math.degrees(dev), 12.0, places=4)

    def test_missing_and_bad_readings_none(self):
        self.assertIsNone(home_judge.joints_worst_dev(None))
        self.assertIsNone(home_judge.joints_worst_dev([]))
        self.assertIsNone(home_judge.joints_worst_dev([0.0]))
        self.assertIsNone(home_judge.joints_worst_dev([0.0, "x", 0.0]))
        self.assertIsNone(home_judge.joints_worst_dev([0.0, float("nan"), 0.0]))


class PositionsAtHomeTests(unittest.TestCase):
    """位姿球模式（v7）：「末端位置落球心 ± 半径 = 归位」——只看位置 xyz，
    朝向/夹爪不进判定，IK 关节散射在本空间不可见。"""

    CENTER = (-0.0007, 0.0005, 0.0022)   # 实机 home 位姿量级（米）
    TOL = 0.02

    def test_parked_at_center_is_home(self):
        parked = (-0.0005, 0.0005, 0.0036)   # 实机归零落点（≈1.4mm 偏差）
        self.assertTrue(home_judge.positions_at_home(
            parked, self.CENTER, self.TOL))

    def test_boundary_inclusive(self):
        on_edge = (self.CENTER[0] + self.TOL, self.CENTER[1], self.CENTER[2])
        self.assertTrue(home_judge.positions_at_home(
            on_edge, self.CENTER, self.TOL))
        # 立体对角 √3 分量的边界
        d = self.TOL / math.sqrt(3.0)
        diag = tuple(c + d for c in self.CENTER)
        self.assertTrue(home_judge.positions_at_home(
            diag, self.CENTER, self.TOL * 1.0001))  # 浮点噪声裕量内

    def test_outside_sphere_not_home(self):
        away = (self.CENTER[0] + 0.05, self.CENTER[1], self.CENTER[2])  # 5cm
        self.assertFalse(home_judge.positions_at_home(
            away, self.CENTER, self.TOL))

    def test_extra_components_ignored(self):
        """end_pose 7 元组原样喂入也只看前 3 分量（朝向四元数不进判定）。"""
        full7 = [self.CENTER[0], self.CENTER[1], self.CENTER[2],
                 0.0, 0.0, 0.707, 0.707]
        self.assertTrue(home_judge.positions_at_home(
            full7, self.CENTER, self.TOL))

    def test_missing_readings_not_home(self):
        self.assertFalse(home_judge.positions_at_home(
            None, self.CENTER, self.TOL))
        self.assertFalse(home_judge.positions_at_home(
            [], self.CENTER, self.TOL))
        self.assertFalse(home_judge.positions_at_home(
            [0.0, 0.0], self.CENTER, self.TOL))

    def test_non_finite_readings_not_home(self):
        self.assertFalse(home_judge.positions_at_home(
            [float("nan"), 0.0, 0.0], self.CENTER, self.TOL))
        self.assertFalse(home_judge.positions_at_home(
            [0.0, "x", 0.0], self.CENTER, self.TOL))

    def test_position_error_m(self):
        parked = (self.CENTER[0], self.CENTER[1], self.CENTER[2] + 0.004)
        self.assertAlmostEqual(
            home_judge.position_error_m(parked, self.CENTER), 0.004, places=6)
        self.assertIsNone(home_judge.position_error_m(None, self.CENTER))
        self.assertIsNone(home_judge.position_error_m([0.0], self.CENTER))
        self.assertIsNone(
            home_judge.position_error_m([float("nan"), 0, 0], self.CENTER))

    def test_normalize_pos_ref(self):
        self.assertIsNone(home_judge.normalize_pos_ref(None))
        self.assertIsNone(home_judge.normalize_pos_ref([]))
        ref = home_judge.normalize_pos_ref([1, 2, 3, 4, 5, 6])
        self.assertEqual(ref, (1.0, 2.0, 3.0, 4.0, 5.0, 6.0))
        # 恒 6 元：长度错在归一化期就抛（end_pose 恒 3 分量，无运行时变数）
        for bad in ([0.0] * 5, [0.0] * 7,
                    [0.0, float("nan"), 0.0, 0.0, 0.0, 0.0]):
            with self.assertRaises(ValueError, msg=f"ref {bad!r}"):
                home_judge.normalize_pos_ref(bad)


class HomeJudgeMonitorTests(unittest.TestCase):
    """rad 5° 容差档（far = max(15°, 2×tol) = 15°）；H 形喂法 tick((双臂关节…), (右臂…))。
    v11 武装门：构造即 disarmed；基线 = 本周期首个有效读数，任一臂相对
    基线的位移须过 far_rad 远带才武装（微挪/残摆不复武装——机器人平时
    就停在 home 区，run 发车即带内是常态）。"""

    def _monitor(self, tol_deg=5.0):
        return home_judge.HomeJudgeMonitor(math.radians(tol_deg))

    def _home(self, off=0.0):
        # off 挂 joint2（臂身电机）：底座（joint1/I0）豁免后臂身偏差才
        # 决定带内外。底座角度用例单独挂到 index 0。
        return ([0.0, off, 0.0], [0.0, 0.0, 0.0])

    def _arm(self, monitor):
        """武装门 v11：定格本周期基线（带内读数）→ 任一臂甩出 30°（过
        far_rad=15° 的「真实离位」远带）→ 武装。"""
        self.assertFalse(monitor.tick(*self._home()))           # 定格基线
        self.assertFalse(monitor.tick([0.0, math.radians(30.0), 0.0],
                                      [0.0, 0.0, 0.0]))         # 远带离开
        self.assertTrue(monitor._armed)

    def test_disarmed_parking_never_triggers(self):
        """v11 现场语义：发车即蹲守 home 区（没实质离开过带）→ 永不触发——否则
        run 一秒自动完成、任务根本没跑。"""
        monitor = self._monitor()
        for _ in range(5):
            self.assertFalse(monitor.tick(*self._home()))
        self.assertFalse(monitor._armed)
        # 离带一次武装后，同样的蹲守落稳才作数。
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._home()))  # 落稳 1/2
        self.assertTrue(monitor.tick(*self._home()))   # 2/2 → 票

    def test_single_arm_leave_arms(self):
        """2026-10 用户定调确认：初次武装是「任一臂实测实质离开判断带」即可
        （位移过 far 远带）——不用双臂都离开（另一臂全程蹲守 home 区照常开判）。"""
        left_only = self._monitor()
        self.assertFalse(left_only.tick(*self._home()))           # 定格基线
        self.assertFalse(left_only.tick([0.0, math.radians(20.0), 0.0],
                                        [0.0, 0.0, 0.0]))   # 仅左臂离开
        self.assertTrue(left_only._armed)
        right_only = self._monitor()
        self.assertFalse(right_only.tick(*self._home()))          # 定格基线
        self.assertFalse(right_only.tick([0.0, 0.0, 0.0],
                                         [0.0, math.radians(20.0), 0.0]))  # 仅右臂离开
        self.assertTrue(right_only._armed)

    def test_home_wobble_never_rearms(self):
        """run-6a83229ec825 事故回归锁（关节模式）：步进复位后机械臂在
        home 区残摆（±7° ~ 13°，都是「带外微挪」<far=15°）——老式「任拍出
        带即武装」会在残摆后立即复武装、落稳 1 秒把从未执行的子步连带判
        完成。位移武装门下残摆位移不过远带，永不复武装。"""
        monitor = self._monitor()
        # 发车即蹲守 home 区（基线定格），residual 摆幅 7°~13°：全带外微挪。
        wobbles = [7.0, 13.0, 5.5, 12.0, 8.0, 4.0, 11.0, 6.5]
        for deg in wobbles:
            self.assertFalse(monitor.tick(
                [0.0, math.radians(deg), 0.0], [0.0, 0.0, 0.0]))
        self.assertFalse(monitor._armed)
        # 带内蹲守同样不触发（未武装）。
        self.assertFalse(monitor.tick(*self._home()))
        self.assertFalse(monitor.tick(*self._home()))
        # 任务级动作（取放 30°）才解锁判定。
        self.assertFalse(monitor.tick([0.0, math.radians(30.0), 0.0],
                                      [0.0, 0.0, 0.0]))
        self.assertTrue(monitor._armed)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertTrue(monitor.tick(*self._home()))

    def test_displacement_is_relative_to_cycle_anchor(self):
        """基线=本周期首拍（不必带内）：发车就在 20° 处蹲守，任务把臂开到
        40°+再回——位移相对基线达 20° +（≥far）即正常武装与触发流程。"""
        monitor = self._monitor()
        parked = ([0.0, math.radians(20.0), 0.0], [0.0, 0.0, 0.0])
        self.assertFalse(monitor.tick(*parked))   # 基线 = 20°
        self.assertFalse(monitor.tick(*parked))
        self.assertFalse(monitor._armed)          # 原位蹲守不算离开
        self.assertFalse(monitor.tick([0.0, math.radians(45.0), 0.0],
                                      [0.0, 0.0, 0.0]))  # +25° vs 基线 → 武装
        self.assertTrue(monitor._armed)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertTrue(monitor.tick(*self._home()))

    def test_trigger_requires_both_arms_in_band(self):
        """2026-10 用户定调确认（语义自 v8 未变）：触发须双臂同时处于归位
        带内——「带内臂 + 带外臂」混合拍落稳不累计、永不触发；双臂同时带
        内、落稳凑满才出票（位姿球模式同款锁见 PoseSphereTests）。"""
        monitor = self._monitor()
        self._arm(monitor)
        left_out = ([0.0, math.radians(20.0), 0.0], [0.0, 0.0, 0.0])
        right_out = ([0.0, 0.0, 0.0], [0.0, math.radians(20.0), 0.0])
        self.assertFalse(monitor.tick(*left_out))
        self.assertFalse(monitor.tick(*right_out))
        self.assertEqual(monitor._return_run, 0)     # 混合拍不累计落稳
        self.assertFalse(monitor.tick(*self._home()))    # 双臂带内 1/2
        self.assertFalse(monitor.tick(*right_out))       # 又混合 → 清零
        self.assertEqual(monitor._return_run, 0)
        self.assertFalse(monitor.tick(*self._home()))    # 1/2
        self.assertTrue(monitor.tick(*self._home()))     # 2/2 → 票

    def test_missing_read_never_arms(self):
        """失联/残缺/非数拍 ≠ 离位证据：不武装（之后蹲守仍不触发）。"""
        monitor = self._monitor()
        self.assertFalse(monitor.tick(None, None))
        self.assertFalse(monitor.tick([], []))
        self.assertFalse(monitor.tick([0.0, "x", 0.0], [0.0, 0.0, 0.0]))
        self.assertFalse(monitor._armed)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertFalse(monitor.tick(*self._home()))  # 仍未武装 → 不触发
        self.assertFalse(monitor._armed)

    def test_rotated_base_still_votes_after_settle(self):
        """底座转向任意角度落带：臂身带内落稳满窗照样触发（豁免底座=簇
        向即归位）。"""
        monitor = self._monitor()
        self._arm(monitor)
        base = math.radians(78.0)
        self.assertFalse(monitor.tick([base, 0.01, 0.0], [0.0, 0.0, 0.0]))  # 1/2
        self.assertTrue(monitor.tick([base, -0.01, 0.0], [0.0, 0.01, 0.0]))  # 2/2 → 票

    def test_park_at_home_votes_after_settle(self):
        """武装后蹲守带内落稳（2 看）即触发；确认前每看都是触发票
        （confirm_n 窗口自然凑满）。"""
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._home()))  # 落稳 1/2
        self.assertTrue(monitor.tick(*self._home()))   # 2/2 → 票
        self.assertTrue(monitor.tick(*self._home()))   # 候选期持续出票凑连击

    def test_reset_cycle_restarts_a_fresh_cycle(self):
        """reset_cycle（2026-09-19 步推进新周期，run-65d49c13e56a 事故）：武装/
        消费锁/落稳计数全复位。事故形态：消费锁只靠「实测出带」解锁，判定节拍
        漏看出带窗口后焊死——臂进 home 区停再久也不触发。复位后带内蹲守不
        触发（武装门重新生效），重新实测「离带→归位落稳」才再出票。"""
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertTrue(monitor.tick(*self._home()))   # 落稳 2/2 → 票
        monitor.confirmed(True)                        # 消费锁扣上
        self.assertFalse(monitor.tick(*self._home()))  # 带内保持不再触发
        monitor.reset_cycle()
        self.assertFalse(monitor._armed)
        self.assertFalse(monitor._consumed)
        self.assertEqual(monitor._return_run, 0)
        self.assertFalse(monitor.tick(*self._home()))  # 未实测离带：武装门挡
        self.assertFalse(monitor.tick(*self._home()))
        self._arm(monitor)                             # 重新实测离带
        self.assertFalse(monitor.tick(*self._home()))
        self.assertTrue(monitor.tick(*self._home()))   # 新周期落稳再触发

    def test_tiny_wiggle_counts_as_home(self):
        """容差带内的轻微挪动/伺服抖动（≤5°）：按带内处理——落稳照常累计并
        触发（不归位的是中间带，不是带内小挪）。"""
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._home(0.02)))
        self.assertTrue(monitor.tick(*self._home(-0.03)))
        self.assertTrue(monitor.tick(*self._home(0.07)))

    def test_midband_is_not_home(self):
        """中间带（5°~15°）判「未归位」：不触发、清落稳；回到带内重新计。
        另注（武装门 v11）：首发中间带位移 <far 远带 = 微挪，不复武装
        （armed 走 _arm 助手过远带）。"""
        monitor = self._monitor()
        deg8 = math.radians(8.0)
        self.assertFalse(monitor.tick([0, deg8, 0], [0, 0, 0]))   # 未武装（微挪）
        self._arm(monitor)                                        # 过小位移武装
        self.assertFalse(monitor.tick(*self._home()))  # 落稳 1/2
        self.assertFalse(monitor.tick([0, deg8, 0], [0, 0, 0]))  # 中间带 → 清
        self.assertFalse(monitor.tick(*self._home()))  # 重计 1/2
        self.assertTrue(monitor.tick(*self._home()))   # 2/2 → 票

    def test_far_leave_then_settled_return_votes(self):
        """远带离位＋归位落稳 —— 落稳凑满即触发（武装门 v11：远带位移
        即「真实离位」，天然过武装门）。"""
        monitor = self._monitor()
        deg20 = math.radians(20.0)
        self.assertFalse(monitor.tick(*self._home()))            # 定格基线
        self.assertFalse(monitor.tick([0, deg20, 0], [0, 0, 0]))  # 20°>15° → 武装
        self.assertTrue(monitor._armed)
        self.assertFalse(monitor.tick(*self._home()))             # 落稳 1/2
        self.assertTrue(monitor.tick(*self._home()))              # 2/2 → 票

    def test_settle_run_requires_consecutive_insights(self):
        """落稳必须连看带内：中间带一拍即清零——弹跳/瞬离不早投。"""
        monitor = self._monitor()
        self._arm(monitor)                    # 先过武装门（中间带小位移不复武装）
        deg10 = math.radians(10.0)
        self.assertFalse(monitor.tick(*self._home()))             # 落稳 1/2
        self.assertFalse(monitor.tick([0, deg10, 0], [0, 0, 0]))  # 过渡带 → 清
        self.assertFalse(monitor.tick(*self._home()))             # 重新落稳 1/2
        self.assertTrue(monitor.tick(*self._home()))              # 2/2 → 票

    def test_transit_through_home_band_single_tick_no_vote(self):
        """任务轨迹中途瞬穿零位带一拍：单拍不算收回。"""
        monitor = self._monitor()
        deg20 = math.radians(20.0)
        self.assertFalse(monitor.tick(*self._home()))             # 1/2 落稳
        self.assertFalse(monitor.tick([0, deg20, 0], [0, 0, 0]))  # 又飞出去 → 清
        self.assertFalse(monitor.tick(*self._home()))             # 重计 1/2
        self.assertTrue(monitor.tick(*self._home()))              # 2/2 → 票

    def test_confirm_locks_until_band_left(self):
        """消费锁：确认上销本窗口（带内保持不触发）；离带再回——凑满落稳照样
        再触发（多步 plan 每步归位各自记一笔）。"""
        monitor = self._monitor()
        self._arm(monitor)
        deg20 = math.radians(20.0)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertTrue(monitor.tick(*self._home()))   # 第 1 票（落稳凑满）
        monitor.confirmed(False)                       # 候选 → 继续凑票
        self.assertTrue(monitor.tick(*self._home()))   # 第 2 票
        monitor.confirmed(True)                        # 确认 → 锁
        self.assertFalse(monitor.tick(*self._home()))  # 锁内带内不触发
        self.assertFalse(monitor.tick(*self._home()))
        self.assertFalse(monitor.tick([0, deg20, 0], [0, 0, 0]))  # 离带 → 解锁
        self.assertFalse(monitor.tick(*self._home()))             # 重计 1/2
        self.assertTrue(monitor.tick(*self._home()))              # 重触发

    def test_missing_readings_break_settle(self):
        """读数缺失：清落稳并解除消费锁（证据缺失当「不在带内」处理；武装
        状态不受失联影响）。"""
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._home()))
        self.assertFalse(monitor.tick(None, None))      # 失联看：清看
        self.assertFalse(monitor.tick(*self._home()))   # 重新落稳 1/2
        self.assertTrue(monitor.tick(*self._home()))

    def test_settle_counts_scale_with_tick_interval(self):
        """落稳看数随判定节奏自适应：0.25s/拍快节奏头需 4 连看（≥1 秒墙钟），
        1s/判慢节奏头至少 2 连看（单调采样下限）。"""
        fast = home_judge.HomeJudgeMonitor(
            math.radians(5.0), tick_interval_s=0.25)
        self._arm(fast)
        for _ in range(3):  # 0.75 秒落在带内——墙钟不足，不得触发
            self.assertFalse(fast.tick(*self._home()))
        self.assertTrue(fast.tick(*self._home()))  # 第 4 看 ≈ 1.0 秒 → 触发
        slow = home_judge.HomeJudgeMonitor(
            math.radians(5.0), tick_interval_s=1.0)
        self._arm(slow)
        self.assertFalse(slow.tick(*self._home()))  # 慢节奏仍至少 2 连看
        self.assertTrue(slow.tick(*self._home()))

    def test_tolerance_scaling_far_band_observability_only(self):
        """far 带仍是武装位移面（v11），但不参与归位判定本身：19°带内凑稳
        即票——far_rad 同时作 probe 分带显示与武装位移阈值。"""
        monitor = self._monitor(tol_deg=20.0)
        self.assertFalse(monitor.tick(*self._home()))            # 定格基线
        deg45 = math.radians(45.0)
        self.assertFalse(monitor.tick([0, deg45, 0], [0, 0, 0]))  # 45°>40° → 武装
        self.assertTrue(monitor._armed)
        deg19 = math.radians(19.0)
        self.assertFalse(monitor.tick([0, deg19, 0], [0, 0, 0]))  # 带内 1/2
        self.assertTrue(monitor.tick([0, deg19, 0], [0, 0, 0]))   # 2/2 → 票
        self.assertAlmostEqual(monitor.far_rad, math.radians(40.0))  # 显示带值

    def test_settle_s_knob_scales_dwell(self):
        """停留判定时长旋钮（2026-09 v2 建制）直接定墙钟落稳：settle_s=3.5s
        @1s/拍 → 4 连看（上取整 ≥3.5s）；settle_s=0.5s @1s/拍 → 仍 ≥2 连看
        （单调采样安全下限，不被低设缩掉）；settle_s=0.2s @0.1s/拍 → 2 连看
        =0.2s 墙钟兑现。"""
        m_long = home_judge.HomeJudgeMonitor(
            math.radians(5.0), settle_s=3.5, tick_interval_s=1.0)
        self._arm(m_long)
        self.assertEqual(m_long._settle_need, 4)
        for _ in range(3):
            self.assertFalse(m_long.tick(*self._home()))  # 3 看 ≈3s 墙钟不足
        self.assertTrue(m_long.tick(*self._home()))       # 第 4 看 ≥3.5s → 票
        m_floor = home_judge.HomeJudgeMonitor(
            math.radians(5.0), settle_s=0.5, tick_interval_s=1.0)
        self._arm(m_floor)
        self.assertEqual(m_floor._settle_need, 2)  # 安全下限不被低设缩掉
        self.assertFalse(m_floor.tick(*self._home()))
        self.assertTrue(m_floor.tick(*self._home()))
        m_fast = home_judge.HomeJudgeMonitor(
            math.radians(5.0), settle_s=0.2, tick_interval_s=0.1)
        self._arm(m_fast)
        self.assertEqual(m_fast._settle_need, 2)   # 2 看 ×0.1s = 0.2s 墙钟兑现
        self.assertFalse(m_fast.tick(*self._home()))
        self.assertTrue(m_fast.tick(*self._home()))

    def test_default_settle_keeps_legacy_dwell(self):
        """不传 settle_s = 老行为（SETTLE_S=1.0）：0.25s/拍 → 4 看；1s/拍 → 2 看。"""
        m_fast = home_judge.HomeJudgeMonitor(
            math.radians(5.0), tick_interval_s=0.25)
        self.assertEqual(m_fast._settle_need, 4)
        m_slow = home_judge.HomeJudgeMonitor(
            math.radians(5.0), tick_interval_s=1.0)
        self.assertEqual(m_slow._settle_need, 2)


class HomeJudgeMonitorPosModeTests(unittest.TestCase):
    """位姿球模式（v7）状态机：喂双臂末端 xyz——IK 散射免疫（同一 home 位姿
    的 ±9~12° 关节漂在本空间是毫米级），反例由「臂身展开末端必然出球」兜。"""

    CENTER = (-0.0007, 0.0005, 0.0022, -0.0002, 0.0002, -0.0001)

    def _monitor(self, tol_m=0.02):
        return home_judge.HomeJudgeMonitor(
            math.radians(5.0), pos_ref=self.CENTER, pos_tol_m=tol_m)

    def _parked(self, off_m=0.0):
        # off 挂左臂 x：球内小挪（实机归零落点散布 ≈mm 级）
        return ([self.CENTER[0] + off_m, self.CENTER[1], self.CENTER[2]],
                [self.CENTER[3], self.CENTER[4], self.CENTER[5]])

    def _away(self, off_m=0.20):
        # 默认 20cm：过「真实离位」远带（max(15cm, 3×2cm)=15cm）——武装门
        # v11 下微挪不复武装（run-6a83229ec825），离开必须够分量。
        return ([self.CENTER[0] + off_m, self.CENTER[1], self.CENTER[2]],
                [self.CENTER[3], self.CENTER[4], self.CENTER[5]])

    def _arm(self, monitor):
        """武装门 v11：定格本周期基线（球内读数）→ 实测离球 20cm（过远带）。"""
        self.assertFalse(monitor.tick(*self._parked()))  # 定格基线
        self.assertFalse(monitor.tick(*self._away()))    # 远带离开
        self.assertTrue(monitor._armed)

    def test_disarmed_parking_in_sphere_never_triggers(self):
        """v11 现场语义（位姿球）：发车即蹲守球内（臂没实质离开过 home 区）→
        永不触发——否则 run 一秒自动完成、任务根本没跑（发车即收工的
        实测反转）。离球一次后，同样的蹲守落稳才作数。"""
        monitor = self._monitor()
        for _ in range(5):
            self.assertFalse(monitor.tick(*self._parked(0.003)))
        self.assertFalse(monitor._armed)
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._parked()))  # 落稳 1/2
        self.assertTrue(monitor.tick(*self._parked()))   # 2/2 → 票

    def test_missing_end_pose_never_arms(self):
        """end_pose 缺/残缺拍 ≠ 离球证据：不武装。"""
        monitor = self._monitor()
        self.assertFalse(monitor.tick([], []))
        self.assertFalse(monitor.tick(None, None))
        self.assertFalse(monitor.tick([0.0, "x"], [0.0, 0.0, 0.0]))
        self.assertFalse(monitor._armed)
        self.assertFalse(monitor.tick(*self._parked()))
        self.assertFalse(monitor.tick(*self._parked()))
        self.assertFalse(monitor._armed)

    def test_home_wobble_never_rearms(self):
        """run-6a83229ec825 事故回归锁（位姿球模式）：步进复位后末端在
        home 球附近 ±几厘米残摆（球外微挪 <far=max(15cm, 3×半径)）——老式
        「任拍出带即武装」立即复武装、落稳 1 秒连带判完成未执行的步 4/5；
        位移武装门下残摆位移不过远带，永不复武装。"""
        monitor = self._monitor()
        self.assertFalse(monitor.tick(*self._parked()))      # 基线定格（球内）
        for off in (0.04, 0.06, 0.05, 0.03, 0.055):   # 4~6cm 残摆（3×2cm=6cm球带内缘微进微出）
            self.assertFalse(monitor.tick(*self._parked(off)))
        self.assertFalse(monitor._armed)
        for off in (0.008, 0.012, 0.006):
            self.assertFalse(monitor.tick(*self._parked(off)))
        self.assertFalse(monitor._armed)
        # 任务级动作（拾放 ≥20cm）才解锁判定。
        self.assertFalse(monitor.tick(*self._away()))
        self.assertTrue(monitor._armed)
        self.assertFalse(monitor.tick(*self._parked()))
        self.assertTrue(monitor.tick(*self._parked()))

    def test_parked_in_sphere_votes_after_settle(self):
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._parked(0.004)))   # 球内 1/2
        self.assertTrue(monitor.tick(*self._parked(-0.003)))   # 2/2 → 票

    def test_outside_sphere_clears_settle(self):
        """任一臂末端出球即离带：落稳清零、消费锁解除（离球拍同时武装）。
        2026-10 用户定调确认：单臂离开即武装（不用双臂都离开）。"""
        monitor = self._monitor()
        self.assertFalse(monitor.tick(*self._parked()))  # 未武装，不计
        self.assertFalse(monitor.tick(*self._away()))    # 离球 → 武装（单臂在座）
        self.assertFalse(monitor.tick(*self._parked()))  # 落稳 1/2
        self.assertTrue(monitor.tick(*self._parked()))   # 2/2 → 票

    def test_one_arm_outside_blocks_trigger(self):
        """必须双臂同落球：左球内+右 5cm 外 = 不在带。"""
        monitor = self._monitor()
        mixed = ([self.CENTER[0], self.CENTER[1], self.CENTER[2]],
                 [self.CENTER[3] + 0.05, self.CENTER[4], self.CENTER[5]])
        self.assertFalse(monitor.tick(*mixed))
        self.assertFalse(monitor.tick(*mixed))

    def test_radius_knob_changes_band(self):
        """球半径是唯一判定宽（本模式下关节容差不参与）：2cm 球外的 4cm 姿态
        在 5cm 球里反落带。"""
        far_park = ([self.CENTER[0] + 0.04, self.CENTER[1], self.CENTER[2]],
                    [self.CENTER[3], self.CENTER[4], self.CENTER[5]])
        tight = self._monitor(tol_m=0.02)
        self.assertFalse(tight.tick(*far_park))     # 0.04>2cm 离带（同时武装）
        loose = self._monitor(tol_m=0.05)
        self._arm(loose)                            # 10cm 拍武装
        self.assertFalse(loose.tick(*far_park))     # 0.04<5cm 球内 1/2
        self.assertTrue(loose.tick(*far_park))      # 2/2 → 票
        # far 显示带如实随行（3× 半径，下限 15cm）
        self.assertAlmostEqual(tight.pos_far_m, 0.15)
        self.assertAlmostEqual(loose.pos_far_m, 0.15)

    def test_missing_or_short_end_pose_breaks_settle(self):
        """end_pose 缺/残缺按失联中立：清看不触票（武装不受失联影响）。"""
        monitor = self._monitor()
        self._arm(monitor)
        self.assertFalse(monitor.tick(*self._parked()))       # 1/2
        self.assertFalse(monitor.tick([], []))                # 失联 → 清
        self.assertFalse(monitor.tick(*self._parked()))       # 重计 1/2
        self.assertTrue(monitor.tick(*self._parked()))        # 2/2 → 票

    def test_confirm_locks_and_releases_on_leave(self):
        monitor = self._monitor()
        self._arm(monitor)
        away = ([self.CENTER[0] + 0.20, self.CENTER[1], self.CENTER[2]],
                [self.CENTER[3], self.CENTER[4], self.CENTER[5]])
        self.assertFalse(monitor.tick(*self._parked()))
        self.assertTrue(monitor.tick(*self._parked()))   # 票
        monitor.confirmed(True)
        self.assertFalse(monitor.tick(*self._parked()))  # 锁内不触发
        self.assertFalse(monitor.tick(*away))            # 离球 → 解锁
        self.assertFalse(monitor.tick(*self._parked()))  # 重计 1/2
        self.assertTrue(monitor.tick(*self._parked()))   # 重触发

    def test_bad_ref_shape_raises_at_construction(self):
        """球心恒 6 元：形状错在构造期抛（配置错），轮不到 tick。"""
        with self.assertRaises(ValueError):
            home_judge.HomeJudgeMonitor(math.radians(5.0), pos_ref=[0.0] * 5)


def _fake_vla_backends():
    return {
        "default": "sim",
        "by_id": {"sim": {}, "pi0": {}},
        "options": [{"id": "sim"}, {"id": "pi0"}],
    }


BASE_REQ = {
    "instruction": "把香蕉放进碗里",
    "vlm_base_url": "http://vlm.local:8000",
    "vlm_model": "kimi-vlm",
    "monitor_vlm_base_url": "http://monitor.local:8000",
    "monitor_vlm_model": "monitor-vlm",
}


class RunRequestHomeJudgeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_defaults_when_unsent(self):
        spec = self._parse(BASE_REQ)
        self.assertFalse(spec.home_judge)
        self.assertEqual(spec.home_judge_tolerance_deg, home_judge.DEFAULT_TOLERANCE_DEG)
        self.assertIsNone(spec.home_judge_ref_pos)
        self.assertEqual(spec.home_judge_pos_tol_m,
                         home_judge.DEFAULT_POS_TOLERANCE_M)

    def test_switch_and_knobs_accepted(self):
        spec = self._parse({**BASE_REQ, "home_judge": True,
                            "home_judge_tolerance_deg": 8.0})
        self.assertTrue(spec.home_judge)
        self.assertEqual(spec.home_judge_tolerance_deg, 8.0)

    def test_settings_default_merges_with_explicit_winning(self):
        spec = self._parse(BASE_REQ, snapshot={"home_judge": True,
                                               "home_judge_tolerance_deg": 7.5})
        self.assertTrue(spec.home_judge)
        self.assertEqual(spec.home_judge_tolerance_deg, 7.5)
        # 显式 false 也要赢过保存默认：null 视同未发回落默认。
        spec = self._parse({**BASE_REQ, "home_judge": False},
                           snapshot={"home_judge": True})
        self.assertFalse(spec.home_judge)
        spec = self._parse({**BASE_REQ, "home_judge": None},
                           snapshot={"home_judge": True})
        self.assertTrue(spec.home_judge)

    def test_non_bool_switch_rejected(self):
        result = self._parse({**BASE_REQ, "home_judge": "yes"})
        self.assertEqual(getattr(result, "status", None), 400)

    def test_tolerance_out_of_band_rejected(self):
        for bad in (0.4, 45.1, float("nan"), float("inf")):
            result = self._parse({**BASE_REQ, "home_judge_tolerance_deg": bad})
            self.assertEqual(getattr(result, "status", None), 400,
                             f"tolerance {bad} 应 400")

    def test_ref_pos_from_settings_snapshot(self):
        ref = [0.00012345678] * 6
        spec = self._parse({**BASE_REQ, "home_judge": True},
                           snapshot={"home_judge_ref_pos": ref})
        self.assertEqual(spec.home_judge_ref_pos, (0.0001,) * 6)  # 0.1mm 取整

    def test_ref_pos_explicit_request_wins(self):
        snapshot = {"home_judge": True, "home_judge_ref_pos": [1.0] * 6}
        spec = self._parse({**BASE_REQ, "home_judge": True,
                            "home_judge_ref_pos": [2.0] * 6},
                           snapshot=snapshot)
        self.assertEqual(spec.home_judge_ref_pos, (2.0,) * 6)
        # 合并层约定：显式 null 视同未发，仓内球心照常生效（与 cycles/home_judge
        # 等其余参数同一条按值合并纪律）。
        spec = self._parse({**BASE_REQ, "home_judge": True,
                            "home_judge_ref_pos": None},
                           snapshot=snapshot)
        self.assertEqual(spec.home_judge_ref_pos, (1.0,) * 6)

    def test_ref_pos_forced_none_when_switch_off(self):
        spec = self._parse({**BASE_REQ, "home_judge": False},
                           snapshot={"home_judge": True,
                                     "home_judge_ref_pos": [1.0] * 6})
        self.assertIsNone(spec.home_judge_ref_pos)

    def test_settle_s_default_and_explicit(self):
        spec = self._parse({**BASE_REQ, "home_judge": True})
        self.assertEqual(spec.home_judge_settle_s, home_judge.SETTLE_S)  # 默认 1s
        spec = self._parse({**BASE_REQ, "home_judge": True,
                            "home_judge_settle_s": 2.5})
        self.assertEqual(spec.home_judge_settle_s, 2.5)
        # settings 铺底可被显式覆盖（三态合并同纪律）。
        spec = self._parse({**BASE_REQ, "home_judge_settle_s": 3.0},
                           snapshot={"home_judge_settle_s": 1.5})
        self.assertEqual(spec.home_judge_settle_s, 3.0)
        spec = self._parse({**BASE_REQ, "home_judge_settle_s": None},
                           snapshot={"home_judge_settle_s": 1.5})
        self.assertEqual(spec.home_judge_settle_s, 1.5)

    def test_settle_s_out_of_band_rejected(self):
        for bad in (0.1, 10.1, float("nan"), float("inf"), "abc"):
            result = self._parse({**BASE_REQ, "home_judge": True,
                                  "home_judge_settle_s": bad})
            self.assertEqual(getattr(result, "status", None), 400,
                             f"settle_s {bad} 应 400")

    def test_ref_pos_bad_shapes_rejected(self):
        for bad in ([0.0] * 5, [0.0] * 7, "not-a-list",
                    [float("nan")] * 6, [4.0] * 6):
            result = self._parse({**BASE_REQ, "home_judge": True,
                                  "home_judge_ref_pos": bad})
            self.assertEqual(getattr(result, "status", None), 400,
                             f"ref {bad!r} 应 400")

    def test_pos_tol_merge_and_band(self):
        spec = self._parse({**BASE_REQ, "home_judge": True,
                            "home_judge_pos_tol_m": 0.0345})
        self.assertEqual(spec.home_judge_pos_tol_m, 0.0345)  # 0.1mm 取整，0.0345 无损保留
        spec = self._parse({**BASE_REQ, "home_judge": True},
                           snapshot={"home_judge_pos_tol_m": 0.05})
        self.assertEqual(spec.home_judge_pos_tol_m, 0.05)
        for bad in (0.001, 0.6, float("nan"), "x"):
            result = self._parse({**BASE_REQ, "home_judge": True,
                                  "home_judge_pos_tol_m": bad})
            self.assertEqual(getattr(result, "status", None), 400,
                             f"pos_tol {bad} 应 400")


class RulesHomeCompleteGateTests(unittest.TestCase):
    """归位判完成的镜像弃权门（2026-09-19 活锁门禁，F2）：规则方案下
    home_judge 是唯一的 complete 来源——未圈 complete 且未启用
    motion_judge 的组合被接受后，规则头永远投不出终局票（归位弃权、合成
    票恒 ongoing），run 只能靠外部手段结束。
    放行组合：home+complete / motion+error / home+motion+complete /
    home+motion 只圈 error（motion 超时 error 票可终结 run）。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        patcher = mock.patch.object(
            run_request, "GROUPS_ROOT", str(Path(self.tmpdir.name) / "_groups"))
        patcher.start()
        self.addCleanup(patcher.stop)
        backend_patcher = mock.patch.object(
            run_request, "_vla_backends", _fake_vla_backends)
        backend_patcher.start()
        self.addCleanup(backend_patcher.stop)

    RULES_HOME_REQ = {
        "instruction": "把香蕉放进碗里",
        "watcher_type": "rules",
        "watcher_scheme": "rules",
        "home_judge": True,
        "motion_judge": False,
    }

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_home_with_complete_circled_ok(self):
        spec = self._parse({**self.RULES_HOME_REQ,
                            "watcher_states": ["complete"]})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, True)

    def test_home_and_motion_full_states_ok(self):
        spec = self._parse({**self.RULES_HOME_REQ, "motion_judge": True,
                            "watcher_states": ["complete", "mistake", "error"]})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, True)
        self.assertIs(spec.motion_judge, True)

    def test_home_only_error_circled_explicit_400(self):
        # 活锁组合：rules + home=true + 只圈 error——归位弃权、无 motion 失败
        # 票 → run 永无终局来源，显式请求直接 400 教学。
        err = self._parse({**self.RULES_HOME_REQ,
                           "watcher_states": ["error"]})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("home_judge", err.body["error"])
        self.assertIn("complete", err.body["error"])

    def test_home_and_motion_error_only_ok(self):
        # home+motion 只圈 error：motion 超时 error 票可终结 run——放行
        # （home 规则在 complete 圈外自证关闭，不构成活锁）。
        spec = self._parse({**self.RULES_HOME_REQ, "motion_judge": True,
                            "watcher_states": ["error"]})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, True)
        self.assertIs(spec.motion_judge, True)

    def test_saved_home_default_silently_dropped_then_generic_gate(self):
        # 保存的 home=true 默认 + 本次显式圈选只含 error + 未启用 motion：
        # 幽灵值静默丢弃，落进「规则方案至少启用一项规则」通用门 → 400。
        merged = dict(self.RULES_HOME_REQ)
        merged.pop("home_judge")
        merged["watcher_states"] = ["error"]
        err = run_request.parse_run_request(merged, {"home_judge": True})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        # 同款埋线但本次圈选含 complete：幽灵值保留、正常放行。
        merged["watcher_states"] = ["complete"]
        spec = run_request.parse_run_request(merged, {"home_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.home_judge, True)


class SettingsSanitizeTests(unittest.TestCase):
    def test_home_judge_bool(self):
        self.assertTrue(settings_store._sanitize_settings(
            {"home_judge": True})["home_judge"])
        self.assertFalse(settings_store._sanitize_settings(
            {"home_judge": False})["home_judge"])

    def test_none_skips(self):
        self.assertNotIn("home_judge",
                         settings_store._sanitize_settings({"home_judge": None}))

    def test_tolerance_band(self):
        self.assertEqual(settings_store._sanitize_settings(
            {"home_judge_tolerance_deg": 6.25})["home_judge_tolerance_deg"], 6.2)
        for bad in (0.2, 60, "x"):
            with self.assertRaises((ValueError, TypeError), msg=f"tol {bad}"):
                settings_store._sanitize_settings({"home_judge_tolerance_deg": bad})

    def test_ref_pos_sanitize(self):
        out = settings_store._sanitize_settings(
            {"home_judge_ref_pos": [0.000123456] * 6})
        self.assertEqual(out["home_judge_ref_pos"], [0.0001] * 6)
        # 显式 null = 清除球心（回按关节零位判定）
        self.assertIsNone(settings_store._sanitize_settings(
            {"home_judge_ref_pos": None})["home_judge_ref_pos"])
        for bad in ([1.0] * 5, [1.0] * 7, "x", [float("inf")] * 6,
                    [3.5] * 6):
            with self.assertRaises((ValueError, TypeError), msg=f"ref {bad!r}"):
                settings_store._sanitize_settings(
                    {"home_judge_ref_pos": bad})

    def test_pos_tol_sanitize(self):
        self.assertEqual(settings_store._sanitize_settings(
            {"home_judge_pos_tol_m": 0.0345})["home_judge_pos_tol_m"], 0.0345)  # 0.1mm 粒度无损
        for bad in (0.001, 0.6, "x"):
            with self.assertRaises((ValueError, TypeError), msg=f"tol {bad}"):
                settings_store._sanitize_settings({"home_judge_pos_tol_m": bad})

    def test_settle_s_sanitize(self):
        self.assertEqual(settings_store._sanitize_settings(
            {"home_judge_settle_s": 1.456})["home_judge_settle_s"], 1.46)
        for bad in (0.01, 10.5, "x"):
            with self.assertRaises((ValueError, TypeError), msg=f"settle {bad}"):
                settings_store._sanitize_settings({"home_judge_settle_s": bad})


class LaunchArgvRegressionTests(unittest.TestCase):
    """现场实锤的退化护栏：球心分量可为负（-0.0005…），argv 必须以
    --flag=value 等号形式下发——分开两 token 时 argparse 把「-」开头的值
    当成新 flag，watcher 启动即 "expected one argument" 秒退，run 0.3s
    僵尸完成。等号形式保单 token，负数不再触发解析歧义。"""

    # 拆分后锚点随实现走（2026-11）：归位 argv 的打包区已下沉
    # launch/providers/watcher/automatic.py（host 只传显式上下文）。
    LAUNCH_SRC = (ROOT / "launch" / "providers" / "watcher" /
                  "automatic.py")

    def test_ref_pos_argv_uses_equals_form(self):
        text = self.LAUNCH_SRC.read_text(encoding="utf-8")
        self.assertIn('f"--home-judge-ref-pos=', text,
                      "球心 argv 必须 --flag=value 等号形式（负分量安全）")
        self.assertNotIn('"--home-judge-ref-pos",', text,
                         "分开两 token 的球心 argv 会在负数时炸 argparse")

    def test_pos_tol_argv_uses_equals_form(self):
        text = self.LAUNCH_SRC.read_text(encoding="utf-8")
        self.assertIn('f"--home-judge-pos-tol-m=', text)
        self.assertNotIn('"--home-judge-pos-tol-m",', text)

    def test_settle_s_argv_uses_equals_form(self):
        text = self.LAUNCH_SRC.read_text(encoding="utf-8")
        self.assertIn('f"--home-judge-settle-s=', text)
        self.assertNotIn('"--home-judge-settle-s",', text)


sys.path.append(str(ROOT.parent / "motion"))
import server  # noqa: E402  端点测试（容器环境；motion_pb2 由上一行路径提供）


class CalibrateEndpointTests(unittest.TestCase):
    """POST /home-judge/calibrate 的载荷函数（位姿球 v7）：当前双臂末端位置
    （end_pose 前 3 分量，米）存仓 / 清除 / 读失败。球心随 run 发车快照生效，
    对已在场 run 不回推。"""

    def _mock_stub(self, left_end_pose, right_end_pose, error=""):
        resp = mock.Mock()
        resp.error = error
        resp.left.end_pose = left_end_pose
        resp.right.end_pose = right_end_pose
        stub = mock.Mock()
        stub.GetState.return_value = resp
        return stub

    def test_calibrate_stores_current_end_positions(self):
        stub = self._mock_stub(
            [-0.00051, 0.00047, 0.00361, 0.0029, -0.0035, 0.0048, 1.0],
            [-0.00052, -0.00013, 0.00392, 0.0108, -0.0022, 0.0008, 0.9999])
        settings = {"home_judge_pos_tol_m": 0.03}
        with mock.patch.object(server, "_settings", settings), \
                mock.patch.object(server, "_stub", return_value=(stub, 1.0)), \
                mock.patch.object(server, "_write_settings") as ws:
            payload, code = server._home_judge_calibrate_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        ref = payload["home_judge_ref_pos"]
        self.assertEqual(len(ref), 6)
        self.assertEqual(ref[0], -0.0005)   # 米 + 0.1mm 取整
        self.assertEqual(ref[2], 0.0036)
        self.assertEqual(ref[5], 0.0039)
        # 只存前 3 分量——朝向四元数不落仓
        self.assertEqual(payload["left"], ref[:3])
        self.assertEqual(payload["right"], ref[3:])
        self.assertEqual(payload["pos_tol_m"], 0.03)
        # settings 仓已写入
        self.assertEqual(settings["home_judge_ref_pos"], ref)
        ws.assert_called_once()

    def test_calibrate_defaults_pos_tol_echo(self):
        stub = self._mock_stub([0.0, 0.0, 0.0], [0.0, 0.0, 0.0])
        with mock.patch.object(server, "_settings", {}), \
                mock.patch.object(server, "_stub", return_value=(stub, 1.0)), \
                mock.patch.object(server, "_write_settings"):
            payload, code = server._home_judge_calibrate_payload()
        self.assertEqual(code, 200)
        self.assertEqual(payload["pos_tol_m"],
                         home_judge.DEFAULT_POS_TOLERANCE_M)

    def test_calibrate_read_failure_is_502(self):
        with mock.patch.object(server, "_settings", {}), \
                mock.patch.object(
                    server, "_stub", side_effect=RuntimeError("link down")), \
                mock.patch.object(server, "_write_settings") as ws:
            payload, code = server._home_judge_calibrate_payload()
        self.assertEqual(code, 502)
        self.assertFalse(payload["ok"])
        ws.assert_not_called()

    def test_calibrate_empty_or_short_readings_is_502(self):
        stub = self._mock_stub([], [0.0, 0.0, 0.0])
        with mock.patch.object(server, "_settings", {}), \
                mock.patch.object(server, "_stub", return_value=(stub, 1.0)), \
                mock.patch.object(server, "_write_settings") as ws:
            payload, code = server._home_judge_calibrate_payload()
        self.assertEqual(code, 502)
        ws.assert_not_called()

    def test_clear_restores_joint_zero_baseline(self):
        settings = {"home_judge_ref_pos": [0.001] * 6}
        with mock.patch.object(server, "_settings", settings), \
                mock.patch.object(server, "_write_settings") as ws:
            payload, code = server._home_judge_calibrate_payload(clear=True)
        self.assertEqual(code, 200)
        self.assertIsNone(payload["home_judge_ref_pos"])
        self.assertIsNone(settings["home_judge_ref_pos"])
        ws.assert_called_once()


class AutoCalibrateTests(unittest.TestCase):
    """关节归零自动标定（home_judge_auto_calibrate，2026-09 建制）：自研归零
    后台线程到位后自动把当前位姿重标为 home 球心。

    建制约束锁：
    - 挂钩点在 `_auto_home_internal._run` 成功支尾部——ReturnHome 的 RPC 是
      同步的（返回即关节已到位），标定跑在同一后台线程尾部，主链路
      （run 线程/HTTP 受理）从不被等；
    - 开关按现行 settings 仓读（不是 run 发车快照——平台行为联动开关）；
    - best-effort：读位姿失败/读数为空/落盘失败/任何意外都只记日志，
      绝不反伤已完成的归零。
    """

    def _mock_stub(self, left_end_pose, right_end_pose, error=""):
        resp = mock.Mock()
        resp.error = error
        resp.left.end_pose = left_end_pose
        resp.right.end_pose = right_end_pose
        stub = mock.Mock()
        stub.GetState.return_value = resp
        return stub

    END_L = [-0.0005, 0.0005, 0.0036, 0.003, -0.004, 0.005, 1.0]
    END_R = [-0.0005, -0.0001, 0.0039, 0.011, -0.002, 0.0008, 0.9999]

    def _patch_settings(self, settings):
        """开关读取链事实锁：联动点读 _settings_snapshot()——settings_store
        模块全局（server._settings 是 import 别名，patch server 名空间不影响
        snapshot 读取）；两边同名同字典 patch 上，读/写口径一致。"""
        return (mock.patch.object(server, "_settings", settings),
                mock.patch.object(settings_store, "_settings", settings))

    def _drive_auto_home(self, settings, returned_ok=True):
        """同步驱动 _auto_home_internal 的 _run（本测试不需要真实后台线索——
        直接替换捕获的 _run target 在调用线程跑;「不阻塞主链路」由
        函数本身的开线程结构保证 + 源码锁场景测试锁其联动点）。"""
        captured = {}

        def fake_thread_factory(target=None, name=None, daemon=None):
            captured.update(target=target, name=name, daemon=daemon)

            class _T:
                def start(self):
                    captured["target"]()

            return _T()

        with self._patch_settings(settings)[0], self._patch_settings(settings)[1], \
                mock.patch.object(
                    server, "_motion_return_home",
                    return_value={"ok": returned_ok}), \
                mock.patch.object(server, "_stub",
                                  return_value=(self._mock_stub(self.END_L, self.END_R), 2.0)), \
                mock.patch.object(server, "_write_settings") as ws, \
                mock.patch.object(server.threading, "Thread",
                                  side_effect=fake_thread_factory):
            server._auto_home_internal("run-test001")
        return ws, captured

    def test_toggle_on_recalibrates_after_home(self):
        settings = {"home_judge_auto_calibrate": True,
                    "home_judge_ref_pos": [0.0] * 6}
        ws, captured = self._drive_auto_home(settings)
        # 后台线程形态锁：daemon + 名字带 task_id（主进程不等待零延迟）。
        self.assertTrue(captured["daemon"])
        self.assertIn("run-test001", captured["name"])
        # 球心已按当前位姿重标（settings 仓单一写入点生效）。
        ws.assert_called_once()
        ref = settings["home_judge_ref_pos"]
        self.assertEqual(len(ref), 6)
        self.assertAlmostEqual(ref[2], 0.0036, places=4)

    def test_toggle_off_does_not_calibrate(self):
        settings = {"home_judge_auto_calibrate": False,
                    "home_judge_ref_pos": [0.1] * 6}
        ws, _ = self._drive_auto_home(settings)
        ws.assert_not_called()
        self.assertEqual(settings["home_judge_ref_pos"], [0.1] * 6)

    def test_toggle_absent_defaults_off(self):
        settings = {"home_judge_ref_pos": [0.2] * 6}
        ws, _ = self._drive_auto_home(settings)
        ws.assert_not_called()

    def test_home_rejected_never_calibrates(self):
        # 归零被 motion 拒绝 → 不读位姿、不标定（标定只在归零结束后）。
        settings = {"home_judge_auto_calibrate": True,
                    "home_judge_ref_pos": [0.3] * 6}
        with self._patch_settings(settings)[0], self._patch_settings(settings)[1], \
                mock.patch.object(server, "_motion_return_home",
                                  return_value={"ok": False, "error": "busy"}), \
                mock.patch.object(server, "_capture_home_ref") as cap, \
                mock.patch.object(server, "_write_settings") as ws, \
                mock.patch.object(server.threading, "Thread",
                                  side_effect=lambda target=None, name=None, daemon=None:
                                      type("_T", (), {"start": lambda self: target()})()):
            server._auto_home_internal("run-test002")
        cap.assert_not_called()
        ws.assert_not_called()

    def test_capture_failure_keeps_old_ref_and_never_raises(self):
        settings = {"home_judge_auto_calibrate": True,
                    "home_judge_ref_pos": [0.4] * 6}
        with self._patch_settings(settings)[0], self._patch_settings(settings)[1], \
                mock.patch.object(server, "_motion_return_home",
                                  return_value={"ok": True}), \
                mock.patch.object(server, "_capture_home_ref",
                                  side_effect=RuntimeError("GetState down")), \
                mock.patch.object(server, "_write_settings") as ws, \
                mock.patch.object(server.threading, "Thread",
                                  side_effect=lambda target=None, name=None, daemon=None:
                                      type("_T", (), {"start": lambda self: target()})()):
            # 读位姿炸 → 只在日志里记一笔，旧球心保留，归零完成事实不变。
            server._auto_home_internal("run-test003")
        ws.assert_not_called()
        self.assertEqual(settings["home_judge_ref_pos"], [0.4] * 6)

    def test_write_failure_swallowed(self):
        settings = {"home_judge_auto_calibrate": True,
                    "home_judge_ref_pos": None}
        good_stub = self._mock_stub(self.END_L, self.END_R)
        with self._patch_settings(settings)[0], self._patch_settings(settings)[1], \
                mock.patch.object(server, "_motion_return_home",
                                  return_value={"ok": True}), \
                mock.patch.object(server, "_stub", return_value=(good_stub, 2.0)), \
                mock.patch.object(server, "_write_home_ref",
                                  side_effect=OSError("disk full")), \
                mock.patch.object(server.threading, "Thread",
                                  side_effect=lambda target=None, name=None, daemon=None:
                                      type("_T", (), {"start": lambda self: target()})()):
            server._auto_home_internal("run-test004")  # 不得抛出让归零线程半途炸
        self.assertIsNone(settings["home_judge_ref_pos"])

    def test_capture_home_ref_none_on_short_readings(self):
        stub = self._mock_stub([0.1, 0.2], [0.1] * 6)
        with mock.patch.object(server, "_stub", return_value=(stub, 2.0)):
            self.assertIsNone(server._capture_home_ref())

    def test_capture_home_ref_none_on_non_finite(self):
        stub = self._mock_stub([0.1, float("nan"), 0.3], [0.1] * 6)
        with mock.patch.object(server, "_stub", return_value=(stub, 2.0)):
            self.assertIsNone(server._capture_home_ref())

    def test_capture_home_ref_raises_on_rpc_error(self):
        stub = self._mock_stub(self.END_L, self.END_R, error="servo fault")
        with mock.patch.object(server, "_stub", return_value=(stub, 2.0)):
            with self.assertRaises(RuntimeError):
                server._capture_home_ref()

    def test_write_home_ref_single_sink(self):
        settings = {"home_judge_ref_pos": [0.9] * 6}
        with mock.patch.object(server, "_settings", settings), \
                mock.patch.object(server, "_write_settings") as ws:
            server._write_home_ref([0.1, 0.2, 0.3, 0.4, 0.5, 0.6])
            ws.assert_called_once()
            self.assertEqual(settings["home_judge_ref_pos"],
                             [0.1, 0.2, 0.3, 0.4, 0.5, 0.6])
            server._write_home_ref(None)
            self.assertIsNone(settings["home_judge_ref_pos"])


if __name__ == "__main__":
    unittest.main()

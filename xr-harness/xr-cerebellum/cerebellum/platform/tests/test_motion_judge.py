# -*- coding: utf-8 -*-
"""无运动判失败（motion_judge）单测——纯逻辑 / 参数解析 / settings 清洗 /
argv 发射锚定四层（2026-10 建制，与 test_home_judge.py 同款分层）。

覆盖口径：
- motion_judge.py：joints_moved（阈值边界/形状不齐）、_flatten_valid（读数
  缺失/非有限数 → 失联中立）、MotionJudgeMonitor 状态机（首拍定格永不触发、
  亚阈值抖动不累计、缓慢爬行累计超阈值记运动、静止时长折算 ≥2 看、失联
  中立不清静止）；
- run_request.parse_run_request：仅规则方案（非规则显式 true → 400、保存
  默认静默丢弃）、依赖 error 圈选（未圈显式 true → 400、保存丢弃）、规则
  方案两规则至少启用一项、判定时长带外 400；
- settings_store._sanitize_settings：三态合并与带外 ValueError；
- watcher argv 源码扫描：判定时长 argv 用 --flag=value 等号形式（与归位
  球心同款纪律——分开两 token 时负数/滑点值会被 argparse 当新 flag）。
"""

from __future__ import annotations

import math
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import home_judge  # noqa: E402
import motion_judge  # noqa: E402
import run_request  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402

EPS = math.radians(motion_judge.MOTION_EPSILON_DEG)
STILL = [0.0] * 7

from watcher.judge_home_mixin import JudgeHomeMixin  # noqa: E402
from watcher.judge_motion_mixin import JudgeMotionMixin  # noqa: E402
from watcher.judge_rules_mixin import JudgeRulesMixin  # noqa: E402


def _fake_vla_backends():
    # 与 test_run_request 同款固定假注册表（/run 校验只读 default/by_id）。
    return {
        "default": "sim",
        "by_id": {"sim": {}, "pi0": {}},
        "options": [{"id": "sim"}, {"id": "pi0"}],
    }


class JointsMovedTests(unittest.TestCase):
    def test_within_epsilon_is_not_motion(self):
        ref = list(STILL)
        cur = list(STILL)
        cur[2] = EPS * 0.5
        self.assertFalse(motion_judge.joints_moved(ref, cur, EPS))

    def test_any_joint_beyond_epsilon_is_motion(self):
        ref = list(STILL)
        cur = list(STILL)
        cur[0] = EPS * 2
        self.assertTrue(motion_judge.joints_moved(ref, cur, EPS))

    def test_shape_or_none_not_motion(self):
        self.assertFalse(motion_judge.joints_moved(None, STILL, EPS))
        self.assertFalse(motion_judge.joints_moved(STILL, None, EPS))
        self.assertFalse(motion_judge.joints_moved(STILL, STILL[:-1], EPS))


class FlattenValidTests(unittest.TestCase):
    def test_valid_pair_flattens_left_then_right(self):
        values = motion_judge._flatten_valid([0.1, 0.2], [0.3])
        self.assertEqual(values, [0.1, 0.2, 0.3])

    def test_missing_readings_is_none(self):
        self.assertIsNone(motion_judge._flatten_valid(None, STILL))
        self.assertIsNone(motion_judge._flatten_valid(STILL, []))
        self.assertIsNone(motion_judge._flatten_valid(STILL, [float("nan")]))


class MotionJudgeMonitorTests(unittest.TestCase):
    def test_first_tick_never_triggers(self):
        # 首拍只定格参考（没有「上一次运动」就没有静止可算）——即使判定时长
        # 只需 2 看也不可能首拍触发。
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        self.assertFalse(mon.tick(STILL, STILL))

    def test_stillness_triggers_after_timeout_ticks(self):
        # 0.4s @ 0.2s/拍 → need = 2 看：首拍定格、随后 2 连看触发。
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        self.assertEqual(mon._still_need, 2)
        self.assertFalse(mon.tick(STILL, STILL))  # 定格
        self.assertFalse(mon.tick(STILL, STILL))  # still=1
        self.assertTrue(mon.tick(STILL, STILL))   # still=2 → 触发

    def test_tick_count_scales_with_cadence(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=10.0,
                                              tick_interval_s=0.2)
        self.assertEqual(mon._still_need, 50)
        slow = motion_judge.MotionJudgeMonitor(timeout_s=10.0,
                                               tick_interval_s=8.0)
        self.assertEqual(slow._still_need, 2)  # ≥2 看兜底

    def test_motion_resets_stillness_and_relocks_reference(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        mon.tick(STILL, STILL)
        self.assertFalse(mon.tick(STILL, STILL))   # still=1
        moved = list(STILL)
        moved[4] = EPS * 3
        self.assertFalse(mon.tick(STILL, moved))   # 运动 → 清零重锁到新姿态
        self.assertEqual(mon._still, 0)
        self.assertFalse(mon.tick(STILL, moved))   # 新定格起 still=1
        self.assertTrue(mon.tick(STILL, moved))    # still=2 → 触发

    def test_sub_epsilon_wiggle_does_not_count_as_motion(self):
        # 伺服底噪：相对定格来回 ±0.5×阈值的风摆永不记运动。
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        wig = list(STILL)
        wig[1] = EPS * 0.5
        mon.tick(STILL, STILL)
        for tick in range(10):
            frame = wig if tick % 2 == 0 else STILL
            mon.tick(STILL, frame)
        self.assertTrue(mon._still >= 1)

    def test_slow_creep_accumulates_to_motion(self):
        # 缓慢爬行：每拍 1/3 阈值，相对定格累计超阈值 → 记运动清零。
        mon = motion_judge.MotionJudgeMonitor(timeout_s=60.0,
                                              tick_interval_s=0.2)
        mon.tick(STILL, STILL)
        cur = list(STILL)
        step = EPS / 3.0
        triggered_motion = False
        for _ in range(30):
            cur[0] += step
            was_still = mon._still
            mon.tick(STILL, cur)
            if mon._still < was_still or mon._still == 0:
                triggered_motion = True
                break
        self.assertTrue(triggered_motion)

    def test_invalid_reading_is_neutral(self):
        # 失联中立：静止计数原样定格（不清零也不累计）。
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        mon.tick(STILL, STILL)
        self.assertFalse(mon.tick(None, None))
        self.assertEqual(mon._still, 0)
        self.assertFalse(mon.tick(STILL, STILL))  # still=1
        self.assertFalse(mon.tick(None, STILL))
        self.assertEqual(mon._still, 1)
        self.assertTrue(mon.tick(STILL, STILL))   # still=2 → 触发


class RunRequestMotionJudgeTests(unittest.TestCase):
    """无运动判失败的 /run 纯验证门（规则方案格局与门控）。

    建制语义：仅规则判定方案支持；依赖 error 判定状态圈选；保存的冲突
    默认两处静默丢弃（correction/home_judge 同款合并哲学）。
    """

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

    RULES_REQ = {
        "instruction": "把香蕉放进碗里",
        "watcher_type": "rules",
        "watcher_scheme": "rules",
        "home_judge": False,
        "motion_judge": True,
        "watcher_states": ["error"],
    }

    def _parse(self, req, snapshot=None):
        return run_request.parse_run_request(dict(req), snapshot or {})

    def test_motion_only_rules_ok(self):
        spec = self._parse(self.RULES_REQ)
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.motion_judge, True)
        self.assertIs(spec.home_judge, False)
        self.assertAlmostEqual(spec.motion_judge_timeout_s, 10.0)

    def test_both_rules_three_states_ok(self):
        spec = self._parse({**self.RULES_REQ, "home_judge": True,
                            "watcher_states": ["complete", "mistake", "error"]})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.motion_judge, True)
        self.assertEqual(spec.watcher_states, ["complete", "mistake", "error"])

    def test_error_state_missing_explicit_400(self):
        err = self._parse({**self.RULES_REQ,
                           "watcher_states": ["complete", "mistake"]})
        self.assertIsInstance(err, run_request.RequestError)
        self.assertEqual(err.status, 400)
        self.assertIn("error", err.body["error"])

    def test_error_state_missing_saved_dropped(self):
        # 保存的 motion_judge=True 默认 + 本次显式圈选未含 error → 静默丢弃
        # （不挡发车——归位规则仍可当判定来源）。
        merged = dict(self.RULES_REQ)
        merged.update({"watcher_states": ["complete"], "home_judge": True,
                       "motion_judge": None})
        spec = run_request.parse_run_request(merged, {"motion_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.motion_judge, False)

    def test_link_explicit_true_400_saved_dropped(self):
        link = {"instruction": "把香蕉放进碗里", "watcher_type": "vlm",
                "watcher_scheme": "link", "home_judge": True,
                "motion_judge": True,
                "vlm_base_url": "http://127.0.0.1:9999", "vlm_model": "m",
                "monitor_vlm_base_url": "http://monitor.local:8000",
                "monitor_vlm_model": "monitor-vlm"}
        err = self._parse(link)
        self.assertEqual(err.status, 400)
        self.assertIn("motion_judge", err.body["error"])
        saved = dict(link)
        saved.pop("motion_judge")
        # Link 缺省 monitor=mid_term：监视模型与判定解耦后需带齐才过监视门。
        saved.update(monitor_vlm_base_url="http://monitor.local:8000",
                    monitor_vlm_model="monitor-vlm")
        spec = run_request.parse_run_request(saved, {"motion_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.motion_judge, False)

    def test_human_explicit_true_400_saved_dropped(self):
        human = {"instruction": "把香蕉放进碗里", "watcher_type": "human",
                 "watcher_scheme": "human", "motion_judge": True}
        err = self._parse(human)
        self.assertEqual(err.status, 400)
        self.assertIn("motion_judge", err.body["error"])
        saved = dict(human)
        saved.pop("motion_judge")
        spec = run_request.parse_run_request(saved, {"motion_judge": True})
        self.assertIsInstance(spec, run_request.RunSpec)
        self.assertIs(spec.motion_judge, False)

    def test_timeout_band_400(self):
        err = self._parse({**self.RULES_REQ, "motion_judge_timeout_s": 999.0})
        self.assertEqual(err.status, 400)
        self.assertIn("motion_judge_timeout_s", err.body["error"])
        err = self._parse({**self.RULES_REQ, "motion_judge_timeout_s": 0.0})
        self.assertEqual(err.status, 400)

    def test_timeout_rounds_and_carries(self):
        spec = self._parse({**self.RULES_REQ, "motion_judge_timeout_s": 12.345})
        self.assertAlmostEqual(spec.motion_judge_timeout_s, 12.35)

    def test_bool_validation_400(self):
        err = self._parse({**self.RULES_REQ, "motion_judge": "yes"})
        self.assertEqual(err.status, 400)
        self.assertIn("motion_judge", err.body["error"])


class _FakeWatcher(JudgeMotionMixin, JudgeHomeMixin, JudgeRulesMixin):
    """最小判定头替身：只挂 _motion_judge_tick 消费的槽位（与测试替身同源纪律——
    判定循环骨架另起文件，替身隔离真实 watcher 线程哨兵）。带上
    JudgeRulesMixin 是为共享探针 _probe_robot_state（F10 去重后
    tick 的自探测走它）。"""

    def __init__(self, monitor, active_states=("error",), home_monitor=None):
        self._motion_monitor = monitor
        self._home_monitor = home_monitor
        self.active_states = active_states
        self.args = types.SimpleNamespace(robot_address="127.0.0.1:9")
        self._clock = [1000.0]
        # 可控相位探针（F1 相位门用）：与生产端 _pause_active/_takeover_active
        # （capture_mixin/assist_mixin）同签名——门按这两针判定「暂停/接管期」。
        self.paused = False
        self.in_takeover = False

    def _rules_now(self):
        """可控墙钟（2026-09-19 墙钟拍建制：规则监测采样由时间驱动）。"""
        return self._clock[0]

    def advance(self, dt=0.25):
        """推进可控墙钟越过一个采样拍（RULE_TICK_S=0.2）。"""
        self._clock[0] += dt

    def _pause_active(self):
        return bool(self.paused)

    def _takeover_active(self):
        return bool(self.in_takeover)


def joint_resp(left, right, error=""):
    arm_left = types.SimpleNamespace(joints_pos=list(left))
    arm_right = types.SimpleNamespace(joints_pos=list(right))
    return types.SimpleNamespace(error=error, left=arm_left, right=arm_right)


def _fake_motion():
    """core._motion() 替身：(client类, GetStateRequest)——第二元必须可实例化。"""
    return (None, types.SimpleNamespace)


class MotionJudgeTickTests(unittest.TestCase):
    def test_no_monitor_no_trigger(self):
        self.assertFalse(_FakeWatcher(None)._motion_judge_tick())

    def test_error_state_unselected_no_trigger_no_probe(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        fake = _FakeWatcher(mon, active_states=("complete",))
        self.assertFalse(fake._motion_judge_tick())
        # error 未圈选 → 整个功能就地无效：probe 计数都没走（不触监测）。
        self.assertEqual(getattr(fake, "_motion_probe_n", 0), 0)
        self.assertEqual(mon._still, 0)

    def test_tick_feeds_monitor_and_triggers(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        fake = _FakeWatcher(mon)
        from watcher import core as watcher_core
        resp = joint_resp(STILL, STILL)
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               return_value=resp):
            self.assertFalse(fake._motion_judge_tick())  # 首拍定格（到期即采）
            fake.advance()
            self.assertFalse(fake._motion_judge_tick())  # still=1（need=2）
            fake.advance()
            self.assertTrue(fake._motion_judge_tick())   # still=2 → 触发
        self.assertEqual(mon._still, 2)

    def test_motion_between_ticks_resets_stillness(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        fake = _FakeWatcher(mon)
        moved = list(STILL)
        moved[3] = EPS * 2
        from watcher import core as watcher_core
        frames = [joint_resp(STILL, STILL), joint_resp(STILL, STILL),
                  joint_resp(STILL, moved)]
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               side_effect=frames):
            self.assertFalse(fake._motion_judge_tick())
            fake.advance()
            self.assertFalse(fake._motion_judge_tick())  # still=1
            fake.advance()
            self.assertFalse(fake._motion_judge_tick())  # 运动 → 清 still
        self.assertEqual(mon._still, 0)

    def test_read_failure_neutral(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        fake = _FakeWatcher(mon)
        from watcher import core as watcher_core
        with mock.patch.object(watcher_core, "_motion",
                               side_effect=RuntimeError("boom")):
            self.assertFalse(fake._motion_judge_tick())
        self.assertEqual(mon._still, 0)  # 失联不累计不清零


class MotionJudgePhaseGateTests(unittest.TestCase):
    """相位门（F1，契约 motion_judge.py 模块头）：暂停/悬停/弹窗/接管期间
    motion 监测不计时——判定派发在这类相位全面暂停，静止预算是「运行时间」
    预算；恢复后需连续又攒满判定时长才触发。曾靠墙钟拍共享通道照喂
    （_rules_tick_due 无相位门），接管/暂停超过判定时长即置触发锁存、恢复
    后把 run 判死——本类钉住修复后的门语义。"""

    def _still_ticks(self, fake, n):
        for _ in range(n):
            fake.advance()
            yield fake._motion_judge_tick()

    def _run_ticks(self, fake, calls):
        """在共享探针 mock 下执行一串 (advance 后) tick 调用。"""
        from watcher import core as watcher_core
        resp = joint_resp(STILL, STILL)
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               return_value=resp):
            return calls()

    def test_pause_or_takeover_window_never_accumulates(self):
        # 两种相位针同一道门（门条件 = _pause_active() or _takeover_active()）。
        for probe in ("paused", "in_takeover"):
            with self.subTest(phase_probe=probe):
                mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                                      tick_interval_s=0.2)
                fake = _FakeWatcher(mon)

                def calls():
                    self.assertFalse(fake._motion_judge_tick())  # 首拍定格
                    hits = list(self._still_ticks(fake, 2))
                    self.assertEqual((hits[0], hits[1]), (False, True),
                                     "运行时间照计：2 连看触发（need=2）")
                    return mon._still
                still = self._run_ticks(fake, calls)
                self.assertEqual(still, 2)

                # 重走同样的前置，但中途进入相位：相位窗内一拍都不累计。
                mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                                      tick_interval_s=0.2)
                fake = _FakeWatcher(mon)

                def calls():
                    fake._motion_judge_tick()                    # 定格
                    fake.advance()
                    fake._motion_judge_tick()                    # still=1
                    self.assertEqual(mon._still, 1)
                    setattr(fake, probe, True)                   # 进入暂停/接管
                    fake.advance()
                    self.assertFalse(fake._motion_judge_tick())  # 门：不喂拍、清静止
                    fake.advance()
                    self.assertFalse(fake._motion_judge_tick())  # 持续相位继续清
                    return mon._still
                still = self._run_ticks(fake, calls)
                self.assertEqual(still, 0, "相位期内墙钟拍不得累计静止（且旧静止清零）")
                # 相位门拍连探针行都不发（监测本拍不在场）——probe 计数定格
                # 在进入相位前。
                self.assertEqual(getattr(fake, "_motion_probe_n", 0), 2)

    def test_resume_must_reaccumulate_full_timeout(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        self.assertEqual(mon._still_need, 2)
        fake = _FakeWatcher(mon)

        def calls():
            fake._motion_judge_tick()                    # 定格
            fake.advance()
            fake._motion_judge_tick()                    # still=1（差 1 看就触发）
            self.assertEqual(mon._still, 1)
            fake.paused = True
            fake.advance()
            fake._motion_judge_tick()                    # 暂停门：清零
            fake.advance()
            fake._motion_judge_tick()
            fake.paused = False                          # 恢复运行
            fake.advance()
            first = fake._motion_judge_tick()            # 恢复第 1 拍：still=1
            fake.advance()
            second = fake._motion_judge_tick()           # 恢复第 2 拍：still=2 → 触发
            return first, second
        first, second = self._run_ticks(fake, calls)
        self.assertFalse(first,
                         "恢复后第 1 拍绝不能触发——须连续又攒满全额判定时长")
        self.assertTrue(second, "恢复后攒满全额判定时长（2 连看）才触发")

    def test_latch_set_before_pause_survives(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4, tick_interval_s=0.2)
        fake = _FakeWatcher(mon)

        def calls():
            fake._motion_judge_tick()                    # 定格
            fake.advance()
            fake._motion_judge_tick()                    # still=1
            fake.advance()
            self.assertTrue(fake._motion_judge_tick())   # 有效运行时间内触发
            self.assertTrue(fake._motion_trigger_latch)
            fake.paused = True                           # 触发后才进入暂停
            fake.advance()
            during = fake._motion_judge_tick()           # 暂停拍：不喂拍、不清证据
            fake.advance()
            during2 = fake._motion_judge_tick()
            return during, during2
        during, during2 = self._run_ticks(fake, calls)
        self.assertTrue(during, "暂停前有效运行时间已置位的触发锁存 = 有效证据，不得清")
        self.assertTrue(during2)
        self.assertTrue(fake._motion_trigger_latch)
        # 暂停拍仍然清了静止：恢复后要重新攒（锁存存续与静止清零并存——锁存
        # 记的是「暂停前已经达成」这个事实）。
        self.assertEqual(mon._still, 0)


class SharedProbeTests(unittest.TestCase):
    """F10 探针去重（2026-09-19 起从「判定拍」迁到「墙钟拍」）：一拍一次
    GetState 同喂两条规则监测——成功共享时一拍一次 RPC、失败共享时两规则
    同走失联中立（各规则失败计数/弃权门各行其是）。"""

    def _dual_fake(self):
        mon = motion_judge.MotionJudgeMonitor(timeout_s=0.4,
                                              tick_interval_s=0.2)
        home_mon = home_judge.HomeJudgeMonitor(0.1, tick_interval_s=0.2)
        fake = _FakeWatcher(mon, active_states=("complete", "error"),
                            home_monitor=home_mon)
        return fake, mon, home_mon

    def test_shared_probe_serves_both_ticks_with_one_rpc(self):
        fake, mon, home_mon = self._dual_fake()
        from watcher import core as watcher_core
        resp_home = joint_resp([0.0] * 7, STILL)   # 带内蹲守：定格周期基线
        resp_away = joint_resp([1.0] * 7, STILL)   # 带外：归位门位移武装
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               return_value=resp_home):
            fake._home_judge_tick(1)  # 到期墙钟拍：定格基线（带内）
        self.assertFalse(getattr(home_mon, "_armed", False),
                         "基线定格拍不算离开（2026-10 位移武装门）")
        fake.advance()  # 推进可控墙钟越过下一个采样拍
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               return_value=resp_away) as call:
            home_hit = fake._home_judge_tick(2)     # 到期墙钟拍：一次 RPC 同喂两条
            motion_hit = fake._motion_judge_tick(2)  # 同一墙钟瞬间：不再探测
        self.assertEqual(call.call_count, 1, "两规则共一份探测：一拍一次 RPC")
        self.assertFalse(home_hit)    # 57° 位移 → 武装，不触发
        self.assertFalse(motion_hit)  # 相对参考移动 → 静息清零
        self.assertTrue(getattr(home_mon, "_armed", False))
        self.assertEqual(mon._still, 0)

    def test_shared_probe_failure_keeps_both_neutral(self):
        fake, mon, home_mon = self._dual_fake()
        from watcher import core as watcher_core
        with mock.patch.object(watcher_core, "_motion",
                               return_value=_fake_motion()), \
             mock.patch.object(watcher_core.motion_client, "call",
                               side_effect=RuntimeError("boom")):
            self.assertFalse(fake._home_judge_tick(1))
            self.assertFalse(fake._motion_judge_tick(1))
        # 失联中立：两监测都不推进；各规则失败计数各自 +1。
        self.assertEqual(mon._still, 0)
        self.assertEqual(home_mon._return_run, 0)
        self.assertEqual(getattr(fake, "_home_probe_fail", 0), 1)
        self.assertEqual(getattr(fake, "_motion_probe_fail", 0), 1)


class SettingsMotionJudgeTests(unittest.TestCase):
    def test_sanitize_bool_and_timeout(self):
        out = settings_store._sanitize_settings(
            {"motion_judge": True, "motion_judge_timeout_s": 12.345})
        self.assertIs(out["motion_judge"], True)
        self.assertAlmostEqual(out["motion_judge_timeout_s"], 12.35)

    def test_sanitize_timeout_out_of_band(self):
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings({"motion_judge_timeout_s": 0.5})
        with self.assertRaises(ValueError):
            settings_store._sanitize_settings(
                {"motion_judge_timeout_s": 999.0})


class MotionArgvAnchorTests(unittest.TestCase):
    """argv 发射锚定（与 test_home_judge.MotionArgvAnchorTests 同款图源）：
    timeout 用 --flag=value 等号形式下发（分开两 token 时 argparse 对负数
    或滑点值报 expected one argument——现场实锤的 watcher 秒退纪律）。"""

    def test_launch_argv_emission_equals_form(self):
        text = (ROOT / "launch" / "providers" / "watcher" /
                "automatic.py").read_text(encoding="utf-8")
        self.assertIn("if ctx.motion_judge_enabled:", text)
        self.assertIn('"--motion-judge",', text)
        self.assertIn(
            'f"--motion-judge-timeout-s={float(ctx.motion_judge_timeout_s):g}"',
            text)

    def test_launch_argv_flag_is_explicit_two_pole(self):
        # 2026-09-19 env 旁路修复（F3）：开关无条件显式两极下发——未启用也
        # 显式发 --no-motion-judge，请求成为唯一事实源；watcher 侧开关不读
        # CEREBELLUM_MOTION_JUDGE env（容器烘 env 曾对一切 run 静默生效）。
        text = (ROOT / "launch" / "providers" / "watcher" /
                "automatic.py").read_text(encoding="utf-8")
        self.assertIn('watcher_cmd += ["--no-motion-judge"]', text)
        main_text = (ROOT / "watcher" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn('_env_flag("CEREBELLUM_MOTION_JUDGE"', main_text)


if __name__ == "__main__":
    unittest.main()

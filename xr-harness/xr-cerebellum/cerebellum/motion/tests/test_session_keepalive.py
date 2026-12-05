"""会话热待机（hot standby）：停一个任务立刻起下一个，不该再等厂商切模式。

现场（2026-09-11 部署实测，两次）：操作员停掉上一个 run 后马上起下一个，
cycle 0 报 "failed to activate vendor_sdk control: ... DEADLINE_EXCEEDED"。
机器人侧日志证明厂商其实做成了，只是答得晚——SetWorkMode 6.5s、
SetManipulatorControlMode 3.2–6.8s 才返回（正常 0.02–1.3s），厂商自己的
task operation 超时也是 10s。而我们的通用 RPC deadline 只有 3s。

本文件锁住修复后的两条语义：
1. 空闲宽限到期不再立刻交还会话，而是进「热待机」——SDK 会话/心跳保持，
   只退主臂镜像（见 ControlMixin._enter_hot_standby）；
2. 热待机期间 begin_control 直接复用活会话：一条厂商 RPC 都不发，
   下一次 run 的第一个动作零等待（_resume_hot_session）。
"""

from __future__ import annotations

import ast
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from backend.control_mixin import ControlMixin  # noqa: E402
from backend.session_mixin import SessionMixin  # noqa: E402
from controller.action_mixin import ActionMixin  # noqa: E402


class _FakeHeartbeatThread:
    """心跳线程占位：只要能被 join，并且不等于当前线程。"""

    def __init__(self):
        self.joins = 0

    def join(self, timeout=None):  # noqa: D102 - 与 threading.Thread 同形状
        self.joins += 1


class _StandbyHarness(ControlMixin, SessionMixin):
    """只装 begin/end_control 与定时器需要的骨架；厂商 RPC 全换成可计数的假 call。"""

    def __init__(
        self,
        *,
        idle_grace_s: float = 0.02,
        keepalive_s: float = 5.0,
        activation_timeout_s: float = 12.0,
    ):
        self._control_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._closed = False
        self._control_active = False
        self._control_client_id = ""
        self._control_idle_timer = None
        self._control_generation = 0
        self._control_idle_grace_s = idle_grace_s
        self._control_keepalive_s = keepalive_s
        self._control_keepalive_timer = None
        self._control_standby = False
        self._heartbeat_thread = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_error = ""
        self._heartbeat_interval_s = 60.0
        self._rpc_timeout_s = 3.0
        self._activation_timeout_s = activation_timeout_s
        self._activation_retry_attempts = 2
        self._activation_retry_delay_s = 0.0
        self._mode_settle_s = 0.0
        self._replay_master_follow_active = False
        self._state_cache = None
        self._state_cache_unix_ms = 0.0
        self.work_mode_calls = 0
        self.manipulator_calls = 0
        self.heartbeat_calls = 0
        self.timeouts: list[float | None] = []
        self.mirror_engages = 0
        self.mirror_disengages: list[str] = []

    # ── 假厂商 RPC（签名与 grpc 一元调用一致：call(request, timeout=...)）──
    def _heartbeat(self, request, timeout=None):
        self.heartbeat_calls += 1
        return SimpleNamespace(success=True)

    def _set_work_mode(self, request, timeout=None):
        self.work_mode_calls += 1
        self.timeouts.append(timeout)
        return SimpleNamespace(is_success=True, error_message="", error_code=0)

    def _set_manipulator_mode(self, request, timeout=None):
        self.manipulator_calls += 1
        self.timeouts.append(timeout)
        return SimpleNamespace(is_success=True, error_message="", error_code=0)

    # ── begin_control / 热待机依赖的其余骨架 ──
    def _ensure_sdk_task_running(self, timeout_s=6.0):
        return None

    def _build_state_snapshot(self):
        return None

    def _ensure_state_refresher(self):
        return None

    def _master_follow_engage(self, force=False):
        self.mirror_engages += 1
        self._master_follow_active = True

    def _master_follow_disengage(self, reason="", switch_mode=True):
        self.mirror_disengages.append(reason)
        self._master_follow_active = False

    # ── 场景助手 ──
    def hold_session(self):
        """装一个「已经激活」的会话（心跳线程用占位对象表示活着）。"""
        self._control_active = True
        self._control_client_id = "agent-control-test"
        self._heartbeat_thread = _FakeHeartbeatThread()
        self._heartbeat_stop = threading.Event()
        self._master_follow_active = False

    def wait_until(self, predicate, timeout_s: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())


class HotStandbyTest(unittest.TestCase):
    def test_idle_grace_enters_hot_standby_instead_of_releasing(self):
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=30.0)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(
            h.wait_until(lambda: h._control_standby), "宽限到期应进热待机"
        )
        self.assertTrue(h._control_active, "热待机必须保住会话（不退控制权）")
        self.assertIsNotNone(h._control_keepalive_timer)
        self.assertEqual(h.mirror_disengages, ["idle_grace_expired"])
        self.assertEqual(h.heartbeat_calls, 0, "复用会话不重启心跳")

    def test_reuse_after_standby_sends_no_vendor_rpc(self):
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=30.0)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(h.wait_until(lambda: h._control_standby))

        started = time.monotonic()
        h.begin_control("rpc-motion")
        elapsed_ms = (time.monotonic() - started) * 1000.0

        self.assertEqual(h.work_mode_calls, 0, "复用路径不得再发 SetWorkMode")
        self.assertEqual(h.manipulator_calls, 0, "复用路径不得再发 END_POSE 切换")
        self.assertEqual(h.heartbeat_calls, 0, "复用路径不得重建心跳")
        self.assertFalse(h._control_standby, "复用后不再处于热待机")
        self.assertIsNone(h._control_keepalive_timer)
        self.assertEqual(h.mirror_engages, 1, "空闲期退掉的镜像要补回来")
        self.assertLess(elapsed_ms, 500.0, "复用必须接近零等待")
        h.end_control("test_done")

    def test_live_session_reuse_does_not_touch_mirror(self):
        """运行中的 chunk（会话一直活着）复用时不碰镜像——与旧行为一致。"""
        h = _StandbyHarness()
        h.hold_session()
        h.begin_control("rpc-motion")
        self.assertEqual(h.mirror_engages, 0)
        self.assertEqual(h.work_mode_calls, 0)
        h.end_control("test_done")

    def test_keepalive_expiry_releases_the_session(self):
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=0.05)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(
            h.wait_until(lambda: not h._control_active), "热待机到期必须真退出"
        )
        self.assertIn("keepalive_expired", h.mirror_disengages)
        self.assertFalse(h._control_standby)

    def test_keepalive_disabled_keeps_old_behaviour(self):
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=0.0)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(h.wait_until(lambda: not h._control_active))
        self.assertEqual(h.mirror_disengages, ["idle_grace_expired"])
        self.assertFalse(h._control_standby)

    def test_explicit_release_is_still_immediate(self):
        h = _StandbyHarness(idle_grace_s=30.0, keepalive_s=30.0)
        h.hold_session()
        h.end_control("activation_failed")
        self.assertFalse(h._control_active)
        self.assertIsNone(h._control_keepalive_timer)
        self.assertFalse(h._control_standby)

    def test_activation_uses_dedicated_timeout_not_rpc_timeout(self):
        h = _StandbyHarness(activation_timeout_s=12.0)
        h.begin_control("rpc-motion")
        self.assertEqual(
            h.timeouts,
            [12.0, 12.0],
            "激活 RPC（SetWorkMode + END_POSE）都用专属 deadline，厂商自己的超时就是 10s",
        )
        h.end_control("test_done")
        h.timeouts.clear()
        h._call(h._set_work_mode, object())
        self.assertEqual(h.timeouts, [3.0], "通用 _call 仍用 3s 的 _rpc_timeout_s")

    def test_dead_heartbeat_session_is_rebuilt_not_wedged(self):
        """热待机期间心跳看护线程死了：下一个动作要重新激活，不能永久卡住。"""
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=30.0)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(h.wait_until(lambda: h._control_standby))
        h._heartbeat_error = "RuntimeError: native SDK heartbeat was rejected"

        h.begin_control("rpc-motion")

        self.assertEqual(h.work_mode_calls, 1, "会话已死必须重新 SetWorkMode")
        self.assertEqual(h.manipulator_calls, 1, "END_POSE 也要重新投入")
        self.assertTrue(h._control_active)
        self.assertFalse(h._control_standby)
        self.assertEqual(h._heartbeat_error, "")
        self.assertIn("heartbeat_lost", h.mirror_disengages)
        h.end_control("test_done")

    def test_standby_session_still_serves_motion(self):
        """热待机不该把会话变成「不活跃」：motion 仍须认为控制权在手。"""
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=30.0)
        h.hold_session()
        h.end_control("motion_complete")
        self.assertTrue(h.wait_until(lambda: h._control_standby))
        h._require_control()  # 不抛 = 会话有效
        h.end_control("test_done")


class KeepSessionHandoffTest(unittest.TestCase):
    """交接场景：收尾时别放掉会话（回放确认 → 遥操接管的那 200–400ms）。"""

    def test_keep_session_defers_even_for_non_motion_reason(self):
        h = _StandbyHarness(idle_grace_s=0.01, keepalive_s=30.0)
        h.hold_session()
        h.end_control("replay_confirmed", keep_session=True)
        self.assertTrue(h.wait_until(lambda: h._control_standby))
        self.assertTrue(h._control_active, "keep_session=True 必须保住会话")

    def test_keep_session_false_releases_immediately(self):
        h = _StandbyHarness(idle_grace_s=30.0, keepalive_s=30.0)
        h.hold_session()
        h.end_control("motion_complete", keep_session=False)
        self.assertFalse(h._control_active)
        self.assertIsNone(h._control_keepalive_timer)

    def test_takeover_after_replay_confirm_reuses_session(self):
        """回放确认后的遥操接管必须复用活会话：0 条厂商 RPC（今天的 400ms 就在这）。"""
        h = _StandbyHarness(idle_grace_s=0.02, keepalive_s=30.0)
        h.hold_session()
        h.end_control("replay_confirmed", keep_session=True)
        self.assertTrue(h.wait_until(lambda: h._control_standby))

        h.begin_control("teleop-takeover")

        self.assertEqual(h.work_mode_calls, 0)
        self.assertEqual(h.manipulator_calls, 0)
        self.assertEqual(h.heartbeat_calls, 0)
        h.end_control("teleop_takeover")

    def test_end_motion_forwards_keep_session(self):
        backend = SimpleNamespace(end_control=mock.Mock())
        harness = object.__new__(ActionMixin)
        harness.backend = backend
        harness._state_lock = threading.RLock()
        harness._busy = True
        harness._backend_control_active = True
        harness._logger = SimpleNamespace(write=mock.Mock())

        harness._end_motion("replay_confirmed", keep_session=True)
        backend.end_control.assert_called_once_with(
            "replay_confirmed", keep_session=True)
        backend.end_control.reset_mock()
        harness._backend_control_active = True
        harness._end_motion("motion_complete")
        backend.end_control.assert_called_once_with("motion_complete")

    def test_duplicate_end_motion_copies_do_not_drift(self):
        """action.py 的 ActionController._end_motion 会遮蔽 ActionMixin 的同名方法
        （拆分遗留的重复实现）——两份必须逐字一致，否则改一份等于没改。"""

        def method_dump(rel_path: str, class_name: str, method: str) -> str:
            tree = ast.parse(
                (RPC_ROOT / rel_path).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == class_name:
                    for item in node.body:
                        if (isinstance(item, ast.FunctionDef)
                                and item.name == method):
                            return ast.dump(item)
            raise AssertionError(f"{rel_path}:{class_name}.{method} not found")

        self.assertEqual(
            method_dump("controller/action.py", "ActionController", "_end_motion"),
            method_dump("controller/action_mixin.py", "ActionMixin", "_end_motion"),
        )


if __name__ == "__main__":
    unittest.main()

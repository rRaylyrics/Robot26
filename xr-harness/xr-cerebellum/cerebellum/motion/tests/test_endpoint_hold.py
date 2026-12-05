"""Regression tests for post-interpolation endpoint pose publishing."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from backend import MockBackend  # noqa: E402
from controller import (  # noqa: E402
    ActionController,
    Command,
    JsonlActionLogger,
    MotionAborted,
    SafetyConfig,
)


class _FilteredBackend:
    """Emulate the QPIK callback filter: state advances only per new pose."""

    def __init__(self, alpha: float = 0.2, frozen: bool = False):
        self.alpha = alpha
        self.frozen = frozen
        self.left = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]
        self.right = list(self.left)
        self.arm_command_count = 0
        self.gripper_command_count = 0
        self.timestamp = 0

    def send_arm_end_pose(self, left_pose, right_pose):
        self.arm_command_count += 1
        if self.frozen:
            return
        for current, target in ((self.left, left_pose), (self.right, right_pose)):
            for index in range(3):
                current[index] += self.alpha * (target[index] - current[index])

    def send_grippers(self, *_args, **_kwargs):
        self.gripper_command_count += 1

    def get_state(self):
        self.timestamp += 1
        arm = lambda pose: SimpleNamespace(end_pose=list(pose))
        return SimpleNamespace(
            timestamp_unix_ms=self.timestamp,
            left=arm(self.left),
            right=arm(self.right),
        )


def _bare_controller(backend, config):
    controller = object.__new__(ActionController)
    controller.backend = backend
    controller.config = config
    controller._state_lock = threading.Lock()
    controller._closed = False
    controller._stop_sequence = 0
    controller._last_stop_reason = ""
    controller._logger = mock.Mock(spec=JsonlActionLogger)
    return controller


def make_controller(temp, backend=None, **config_overrides):
    """标准 ActionController 构造块：临时目录 SafetyConfig + pose-track 关补丁。
    各用例只写差异参数；backend 缺省为 MockBackend。"""
    config_kwargs = {
        "control_dt_default_s": 0.005,
        "endpoint_hold_timeout_s": 0.0,
        **config_overrides,
    }
    config = SafetyConfig(
        log_path=str(Path(temp) / "actions.jsonl"),
        replay_root=str(Path(temp) / "replay"),
        **config_kwargs,
    )
    if backend is None:
        backend = MockBackend()
    with mock.patch.dict(
        os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}
    ):
        return ActionController(backend, config)


class EndpointHoldTests(unittest.TestCase):
    def test_republishes_pose_until_filtered_feedback_converges(self):
        config = SafetyConfig(
            endpoint_hold_timeout_s=0.2,
            endpoint_hold_position_tolerance_m=0.003,
            endpoint_hold_rotation_tolerance_rad=0.03,
            endpoint_hold_stable_samples=3,
        )
        backend = _FilteredBackend(alpha=0.2)
        controller = _bare_controller(backend, config)
        target = (0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
        command = Command(target, target, 1.0, 1.0)

        result = controller._hold_endpoint_until_reached(
            command=command,
            control_dt_s=0.001,
            lease_token="",
            stop_sequence=0,
            is_active=lambda: True,
            request_id="filtered",
        )

        self.assertGreater(result["endpoint_hold_steps"], 3)
        self.assertLessEqual(result["endpoint_position_error_m"], 0.003)
        self.assertEqual(backend.gripper_command_count, 0)

    def test_timeout_is_nonfatal_when_feedback_does_not_move(self):
        config = SafetyConfig(endpoint_hold_timeout_s=0.01)
        backend = _FilteredBackend(frozen=True)
        controller = _bare_controller(backend, config)
        target = (0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)

        result = controller._hold_endpoint_until_reached(
            command=Command(target, target, 1.0, 1.0),
            control_dt_s=0.001,
            lease_token="",
            stop_sequence=0,
            is_active=lambda: True,
            request_id="frozen",
        )
        self.assertFalse(result["endpoint_hold_reached"])
        self.assertNotEqual(result.get("endpoint_hold_reason"), "near_target_plateau")
        self.assertIn("position_error=", result["endpoint_hold_warning"])
        self.assertGreater(backend.arm_command_count, 1)
        self.assertEqual(backend.gripper_command_count, 0)

    def test_near_target_plateau_exits_before_three_second_timeout(self):
        config = SafetyConfig(
            endpoint_hold_timeout_s=1.0,
            endpoint_hold_position_tolerance_m=0.01,
            endpoint_hold_rotation_tolerance_rad=0.05,
        )
        backend = _FilteredBackend(frozen=True)
        controller = _bare_controller(backend, config)
        target = (0.011, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)

        result = controller._hold_endpoint_until_reached(
            command=Command(target, target, 1.0, 1.0),
            control_dt_s=0.005,
            lease_token="",
            stop_sequence=0,
            is_active=lambda: True,
            request_id="near-plateau",
        )

        self.assertFalse(result["endpoint_hold_reached"])
        self.assertEqual(result["endpoint_hold_reason"], "near_target_plateau")
        self.assertGreaterEqual(result["endpoint_hold_elapsed_ms"], 500)
        self.assertLess(result["endpoint_hold_elapsed_ms"], 800)

    def test_endpoint_hold_precedes_delivery_ledger_wait(self):
        with tempfile.TemporaryDirectory(prefix="hold-before-ledger-") as temp:
            backend = MockBackend()
            controller = make_controller(
                temp, backend=backend, endpoint_hold_timeout_s=0.1
            )
            calls = []
            hold = controller._hold_endpoint_until_reached
            ledger = controller._resolve_pose_delivery

            def record_hold(**kwargs):
                calls.append("hold")
                return hold(**kwargs)

            def record_ledger(*args, **kwargs):
                calls.append("ledger")
                return ledger(*args, **kwargs)

            try:
                with mock.patch.object(controller, "_hold_endpoint_until_reached",
                                       side_effect=record_hold), mock.patch.object(
                    controller, "_resolve_pose_delivery", side_effect=record_ledger
                ):
                    result = controller.execute_action_chunk(
                        lease_token="",
                        request_id="hold-first",
                        instruction="test ledger order",
                        actions=[[
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        ]],
                        control_dt_s=0.005,
                        interpolation=1,
                        interpolation_mode="linear",
                    )
                self.assertTrue(result["ok"])
                self.assertEqual(calls, ["hold", "ledger"])
            finally:
                controller.close()

    def test_execute_action_holds_pose_but_not_gripper(self):
        with tempfile.TemporaryDirectory(prefix="endpoint-hold-test-") as temp:
            backend = MockBackend()
            controller = make_controller(
                temp, backend=backend,
                endpoint_hold_timeout_s=0.1,
                endpoint_hold_stable_samples=3,
            )
            try:
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="integration",
                    instruction="test endpoint hold",
                    actions=[
                        [
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        ]
                    ],
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                )
                self.assertTrue(result["ok"])
                self.assertGreaterEqual(result["endpoint_hold_steps"], 3)
                self.assertEqual(backend.gripper_command_count, 1)
            finally:
                controller.close()

    def test_scoped_rpc_cancel_uses_hot_session_grace_not_failure_teardown(self):
        with tempfile.TemporaryDirectory(prefix="takeover-preempt-test-") as temp:
            backend = MockBackend()
            backend.end_control = mock.Mock(wraps=backend.end_control)
            controller = make_controller(temp, backend=backend)
            try:
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="takeover-cancel",
                    instruction="preempt for takeover",
                    actions=[[
                        0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                    ]],
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                    is_active=lambda: False,
                )
                self.assertFalse(result["ok"])
                self.assertIn("RPC was cancelled", result["error"])
                backend.end_control.assert_called_once_with("motion_complete")
                self.assertEqual(controller._last_stop_reason, "")
            finally:
                controller.close()


class HoldSettleTest(unittest.TestCase):
    """就地保持「停稳即止」：机械臂在第一帧就停住了，不该再空转 250ms。

    现场（2026-09-11）：点击终止 → runner 报停 379ms，其中 250ms 是
    hold_duration_s 的保持帧序列在重复同一个目标（+60ms 空闲确认）。这段
    空转把「终止 → 归零」和终局事件整体推后，所以停稳就提前收工。
    """

    def _controller(self, backend, temp, *, dt=0.005, hold_s=0.25):
        return make_controller(
            temp, backend=backend,
            control_dt_default_s=dt,
            hold_duration_s=hold_s,
        )

    def test_hold_exits_early_when_the_arm_is_already_stopped(self):
        with tempfile.TemporaryDirectory(prefix="hold-settle-") as temp:
            backend = MockBackend()
            with mock.patch("time.sleep", return_value=None):
                controller = self._controller(backend, temp)
            try:
                with mock.patch("time.sleep", return_value=None):
                    controller._hold_current_locked()
                frames = backend.arm_command_count
                full = int(0.25 / 0.005)
                self.assertLess(frames, full, "停稳后不许再空转满 hold_duration_s")
                self.assertGreaterEqual(frames, 5, "至少要真的保持过几帧")
            finally:
                controller.close()

    def test_hold_runs_full_when_the_arm_is_still_moving(self):
        with tempfile.TemporaryDirectory(prefix="hold-moving-") as temp:
            backend = MockBackend()
            moving = SimpleNamespace(
                left=SimpleNamespace(end_pose=[0.0] * 7, joints_vel=[3.0] * 6),
                right=SimpleNamespace(end_pose=[0.0] * 7, joints_vel=[3.0] * 6),
            )
            with mock.patch("time.sleep", return_value=None):
                controller = self._controller(backend, temp)
            try:
                with mock.patch.object(backend, "get_state", return_value=moving),                      mock.patch("time.sleep", return_value=None):
                    controller._hold_current_locked()
                self.assertEqual(backend.arm_command_count, int(0.25 / 0.005),
                                 "还在动就必须走满保持时长")
            finally:
                controller.close()


class OperatorStopHandoffTest(unittest.TestCase):
    """WebUI「终止任务」→ SafeStop 推进 stop 序列：交接，不是故障。

    现场（2026-09-11 16:21）：终止本身 42ms 返回、runner 13ms 看到哨兵，但
    「终止完成 → 关节归零开始动」之间要等 1–2s——chunk 以 motion_failed 收尾时
    把控制会话立刻还了回去，归零于是重付一整轮厂商 SDK/END_POSE 模式切换
    （那次实测 3.38s）。停止路径必须请求 keep_session，归零/下一轮才能复用热会话。
    """

    def test_stop_abort_keeps_session_for_follow_on_homing(self):
        with tempfile.TemporaryDirectory(prefix="stop-handoff-") as temp:
            class _StoppingBackend(MockBackend):
                """第一次发令后推进 stop 序列——等价于操作员按了终止。"""

                def __init__(self):
                    super().__init__()
                    self.controller = None
                    self.stop_issued = False

                def send_arm_end_pose(self, left_pose, right_pose):
                    if not self.stop_issued:
                        self.stop_issued = True
                        self.controller.request_stop("operator terminate")
                    super().send_arm_end_pose(left_pose, right_pose)

            backend = _StoppingBackend()
            backend.end_control = mock.Mock(wraps=backend.end_control)
            controller = make_controller(temp, backend=backend)
            backend.controller = controller
            try:
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="stop-handoff",
                    instruction="operator terminate",
                    # 多步：停止落在第一拍，下一拍的 _ensure_active 才看得见
                    # stop 序列推进（单步 chunk 会正常跑完，测不到这条路径）。
                    actions=[[
                        0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                    ]] * 4,
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                )
                self.assertFalse(result["ok"])
                # _ensure_active 抛的是停止理由本身（不是 "... was stopped"）。
                self.assertIn("operator terminate", result["error"])
                backend.end_control.assert_called_once_with(
                    "motion_failed", keep_session=True)
            finally:
                controller.close()


class ExecuteWindowTest(unittest.TestCase):
    """F3.3 (replay-alignment-audit.md): chunk 回执携带首/末条命令真墙钟。"""

    def test_result_carries_first_last_command_wall_clock(self):
        with tempfile.TemporaryDirectory(prefix="exec-window-test-") as temp:
            controller = make_controller(temp)
            try:
                before = int(time.time() * 1000)
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="window",
                    instruction="test window",
                    actions=[
                        [
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        ]
                    ],
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                )
                after = int(time.time() * 1000)
                self.assertTrue(result["ok"])
                # 窗口 = 轨迹点打点时刻：首 ≤ 末，且都在调用墙钟窗内。
                self.assertTrue(
                    before <= result["first_command_unix_ms"]
                    <= result["last_command_unix_ms"] <= after)
                # 轨迹点本体同样带 ts（F3.1），与回执一致。
                points = controller.trajectory.snapshot()
                self.assertEqual(
                    [point.timestamp_unix_ms for point in points if
                     point.source_chunk == "window"],
                    [result["first_command_unix_ms"]])
            finally:
                controller.close()


    def test_startup_failure_returns_error_result_with_zero_window(self):
        """pre-MR 回归:chunk 启动失败路径不得把真实错误换成 UnboundLocalError。"""
        with tempfile.TemporaryDirectory(prefix="exec-window-fail-") as temp:
            class _DeadSdkBackend(MockBackend):
                def begin_control(self, client_id: str) -> None:
                    raise OSError("vendor sdk activation failed")

            controller = make_controller(temp, backend=_DeadSdkBackend())
            try:
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="window-fail",
                    instruction="startup failure",
                    actions=[
                        [
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        ]
                    ],
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                )
                # 真实错误原样返回,窗口键按契约恒在且为 0(未知)。
                self.assertFalse(result["ok"])
                self.assertIn("ControlError", result["error"])
                self.assertEqual(result["first_command_unix_ms"], 0)
                self.assertEqual(result["last_command_unix_ms"], 0)
            finally:
                controller.close()

    def test_hold_resends_extend_last_command_wall_clock(self):
        """F3.3:hold 重发也是真实到达后端的命令,执行窗口须覆盖到它们。"""
        with tempfile.TemporaryDirectory(prefix="exec-window-hold-") as temp:
            backend = MockBackend()
            send_times_ms: list[int] = []
            native_send = backend.send_arm_end_pose

            def _stamped_send(left_pose, right_pose):
                send_times_ms.append(int(time.time() * 1000))
                return native_send(left_pose, right_pose)

            backend.send_arm_end_pose = _stamped_send
            controller = make_controller(
                temp, backend=backend,
                endpoint_hold_timeout_s=0.1,
                endpoint_hold_stable_samples=3,
            )
            try:
                result = controller.execute_action_chunk(
                    lease_token="",
                    request_id="window-hold",
                    instruction="test hold window",
                    actions=[
                        [
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                            0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                        ]
                    ],
                    control_dt_s=0.005,
                    interpolation=1,
                    interpolation_mode="linear",
                )
                self.assertTrue(result["ok"])
                self.assertGreaterEqual(result["endpoint_hold_steps"], 1)
                # 最后一次物理发送发生在 hold 段;窗口末值不得早于它。
                self.assertLess(
                    len(send_times_ms), 10_000)  # sanity: 确有发送被记录
                self.assertGreaterEqual(
                    result["last_command_unix_ms"], send_times_ms[-1])
                # hold 段自己的墙钟也随回执带出,便于对账。
                self.assertGreater(result["last_hold_unix_ms"], 0)
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""POST /gripper-zero/calibrate 端点载荷测试（2026-09-19 夹爪零点漂移事故
修复链·平台层）：server._gripper_zero_calibrate_payload 的四种结局——

- motion 回报 ok=True：200，双侧停点位置/电机电流透传，detail 组装可读行；
- motion 回报 ok=False（闭合验证出带等）：仍 200（不是 HTTP 故障），error
  与双侧读数如实带出；
- 控制器忙（grpc RESOURCE_EXHAUSTED）：409，提示「有其它运动/校准在跑」；
- 链路类 RpcError（UNAVAILABLE 等）：502。

另钉 request_id 命名（平台前缀，日志可对账）与域映射：control_plane
path_domains("/gripper-zero/calibrate") == ("system0",)——run 持锁期间
（锁域不含 system0）本端点必被通用门拒（实体压止绝不能与 run 并发）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import grpc

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT.parent / "motion"))

import control_plane  # noqa: E402
import server  # noqa: E402


def _side(stop_position, stop_effort):
    side = mock.Mock()
    side.stop_position = stop_position
    side.stop_effort = stop_effort
    return side


def _response(ok, error="", request_id="rq-1", elapsed_ms=23456.0,
              left=None, right=None):
    resp = mock.Mock()
    resp.ok = ok
    resp.error = error
    resp.request_id = request_id
    resp.elapsed_ms = elapsed_ms
    resp.left = left if left is not None else _side(-0.038, -0.71)
    resp.right = right if right is not None else _side(-0.041, -0.05)
    return resp


class _RpcError(grpc.RpcError):
    def __init__(self, code, details=""):
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


class GripperZeroCalibrateEndpointTests(unittest.TestCase):
    def _call(self, stub):
        # 2026-10-27：实现从 `_stub()` 改为按机器寻址的
        # `motion_client.stub(_system0_motion_addr(system0_id))`——这是每台 RAP 机
        # 自己的能力，要能指定在哪台机上校准。测试跟着改打点位置。
        with mock.patch.object(server.motion_client, "stub", return_value=stub), \
                mock.patch.object(server, "_system0_motion_addr",
                                  return_value="10.0.0.9:50055"):
            return server._gripper_zero_calibrate_payload()

    def test_success_maps_sides_and_detail(self):
        stub = mock.Mock()
        stub.CalibrateGripperZero.return_value = _response(
            ok=True, left=_side(-0.038, -0.71), right=_side(0.002, -0.04))
        payload, code = self._call(stub)
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["request_id"], "rq-1")
        self.assertNotIn("left", payload)
        self.assertNotIn("right", payload)
        self.assertEqual(payload["detail"], "校准完成")
        # 请求语义：平台前缀 request_id + 同步长超时（校准最坏 ~60s+）。
        request = stub.CalibrateGripperZero.call_args.args[0]
        self.assertTrue(request.request_id.startswith("platform-gripper-zero-"))
        kwargs = stub.CalibrateGripperZero.call_args.kwargs
        self.assertGreaterEqual(kwargs.get("timeout", 0), 60.0)

    def test_motion_failure_is_200_with_error_and_readings(self):
        stub = mock.Mock()
        stub.CalibrateGripperZero.return_value = _response(
            ok=False, error="闭合验证出带: right pos=+0.3310 cur=-0.05A")
        payload, code = self._call(stub)
        self.assertEqual(code, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("出带", payload["error"])
        self.assertNotIn("right", payload)
        self.assertEqual(payload["detail"], payload["error"])

    def test_controller_busy_maps_to_409(self):
        stub = mock.Mock()
        stub.CalibrateGripperZero.side_effect = _RpcError(
            grpc.StatusCode.RESOURCE_EXHAUSTED, "another motion operation is active")
        payload, code = self._call(stub)
        self.assertEqual(code, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["error"], "有其它运动/校准在跑，抓夹零点校准被拒")
        self.assertIn("another motion operation", payload["detail"])

    def test_link_failure_maps_to_502(self):
        stub = mock.Mock()
        stub.CalibrateGripperZero.side_effect = _RpcError(
            grpc.StatusCode.UNAVAILABLE, "connection refused")
        payload, code = self._call(stub)
        self.assertEqual(code, 502)
        self.assertFalse(payload["ok"])
        self.assertIn("connection refused", payload["detail"])


class GripperZeroDomainMapTests(unittest.TestCase):
    def test_path_domain_is_system0(self):
        # 实体校准工作流与 hand-eye start/cancel 同域：run 持有 ("run",) 租约
        # 时通用门必须拒掉本端点。
        self.assertEqual(
            control_plane.path_domains("/gripper-zero/calibrate"),
            ("system0",))
        self.assertEqual(
            control_plane.path_domains("/gripper-zero/calibrate/"),
            ("system0",))
        # 未知后缀不进映射（只认精确校准路径）。
        self.assertEqual(control_plane.path_domains("/gripper-zero"), ())


if __name__ == "__main__":
    unittest.main()


class GripperZeroTargetedMachineTests(unittest.TestCase):
    """2026-10-27：抓夹零点校准是**每台 RAP 机自己的能力**，不是平台能力。

    用户定调：入口从「平台设置」挪到「System 0 执行层 → 每台机详情」，并且要
    能指定在哪台机上做（现场有 2 台注册机：133 与 132）。老行为（不给 system0 =
    当前选中执行端）必须继续可用。
    """

    def _stub_and_addr(self, **kwargs):
        stub = mock.Mock()
        stub.CalibrateGripperZero.return_value = _response(ok=True)
        calls: list = []

        def _addr(system0_id=None):
            calls.append(system0_id)
            return f"10.0.0.{1 if system0_id is None else 2}:50055"

        with mock.patch.object(server.motion_client, "stub", return_value=stub), \
                mock.patch.object(server, "_system0_motion_addr", side_effect=_addr):
            server._gripper_zero_calibrate_payload(**kwargs)
        return calls

    def test_explicit_system0_is_addressed(self):
        calls = self._stub_and_addr(system0_id="desktop2")
        self.assertEqual(calls, ["desktop2"])

    def test_missing_system0_falls_back_to_selected(self):
        self.assertEqual(self._stub_and_addr(), [None])

"""Unit tests for VendorSdkBackend.teleoperation takeover behavior.

Master-arm 人工遥操 (平台 运动执行方案=人工 runs) 与模型 run 的接管是同一条
入口：保留/自建 SDK 会话+心跳，热切厂商 ENDPOSE_TELEOP 矩阵（模式 13）。
执行通路由 CEREBELLUM_MOTION_TAKEOVER_ACTUATOR 决定：

- **databridge（默认，2026-09-17 用户决策「全套与厂商一致」）**：打开
  `/databridge/enable_control`，双臂与夹爪整条走厂商 databridge 的进程内 C++
  直通（与 webUI 遥操模式同一条路）；小脑桥只订阅（轨迹录制/诊断/存活观察），
  publish=False，不再做夹爪软离合、System0 抓夹反转不生效。
- **bridge（逃生门）**：小脑桥自己转发（旧行为），保留夹爪软离合与反转开关。

绝不 START 厂商 PURE：该固件的 PURE START 会无条件插入 ALL_HOMING。
Only non-master-arm teleoperators (手套/摇杆) or the
CEREBELLUM_MOTION_PURE_DIRECT=0 escape hatch still use the vendor PURE
task path: those STARTs must release a stale idle-grace SDK control hold
first, retry across the vendor heartbeat-timeout settle window, and wait for
RUNNING (type=1, status=3). Model-run takeover with a native vendor
inference task uses INFERENCE_TAKEOVER; with this platform's SDK/VLA task it
hot-switches the same entry under kind "takeover_direct".
"""

from __future__ import annotations

import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

import backend as backend_mod  # noqa: E402


class _TaskOperationRequestBody:
    def __init__(self):
        self.tele_operation_task_request = SimpleNamespace(
            type=0, tele_mode=0, teleoperator_type=0,
            take_over_request=SimpleNamespace(
                request_type=0, reason="", score=0.0, score_available=False),
        )
        self.need_homing = False


class _TaskOpRequest:
    def __init__(self):
        self.operation_type = 0
        self.task_type = 0
        self.task_operation_request = _TaskOperationRequestBody()
        self.is_from_remote = False


def _fake_srv_module():
    protocol = types.ModuleType("protocol")
    srv = types.ModuleType("protocol.srv")
    srv.TaskOperation = SimpleNamespace(Request=_TaskOpRequest)
    srv.GetCurrentTaskInfo = SimpleNamespace(Request=type("Req", (), {}))
    protocol.srv = srv
    return {"protocol": protocol, "protocol.srv": srv}


def _ok_op():
    return SimpleNamespace(res=True)


def _reject_op(error_code: int = 42):
    return SimpleNamespace(res=False, error_code=error_code)


def _info(task_type: int, task_status: int):
    return SimpleNamespace(task_info=SimpleNamespace(type=task_type, status=task_status))


class TeleoperationTakeoverTests(unittest.TestCase):
    def setUp(self):
        self._saved_modules = {}
        for name, mod in _fake_srv_module().items():
            self._saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod

        self.op_client = object()
        self.info_client = object()
        self.task_calls = []
        self.scripted = list()
        self.requests = []
        self.info_steps = [  # consumed in order by the info client
            _info(1, 3),  # RUNNING-confirm read
            _info(1, 3),  # trailing read
        ]

        be = object.__new__(backend_mod.VendorSdkBackend)
        be._control_lock = threading.Lock()
        be._control_generation = 0
        be._control_idle_timer = None
        be._control_active = True
        be._control_client_id = "agent-control-test"
        be._heartbeat_stop = threading.Event()
        # Truthy placeholder: marks a held session; end_control is mocked so it
        # is never dereferenced.
        be._heartbeat_thread = object()
        be.end_control = mock.Mock()
        be.begin_control = mock.Mock()
        be._master_follow = False
        be._master_follow_active = False
        be._master_follow_failed = ""
        be._teleop_task_kind = "pure"
        be._takeover_bridge_ctx = None

        def fake_ensure_task_ros():
            be._task_op_client = self.op_client
            be._task_info_client = self.info_client

        def fake_task_call(client, request, timeout_s):
            self.task_calls.append(client)
            if client is self.op_client:
                self.requests.append(request)
                if self.scripted:
                    return self.scripted.pop(0)
                return _ok_op()
            if len(self.info_steps) > 1:
                return self.info_steps.pop(0)
            return self.info_steps[0]

        be._ensure_task_ros = fake_ensure_task_ros
        be._task_call = fake_task_call
        # 主臂映射对齐：常规 START/STOP 测试把它 mock 掉（真实行为由
        # MasterAlignTests 用专属造假环境单独验）。
        be._master_align_begin = mock.Mock(return_value=None)
        be._takeover_request_alive = mock.Mock(return_value=True)
        be._master_follow_disengage = mock.Mock()
        be._master_follow_engage = mock.Mock()
        be._switch_realtime_mode = mock.Mock()
        be._set_databridge_control = mock.Mock()
        self.bridge_ctx = {"active": mock.Mock()}
        be._takeover_bridge_begin = mock.Mock(return_value=self.bridge_ctx)
        be._takeover_bridge_finish = mock.Mock()
        be._stop_sdk_task = mock.Mock()
        self.backend = be

    def tearDown(self):
        for name, previous in self._saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def test_pure_master_arm_start_uses_cerebellum_bridge(self):
        # 逃生门 CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge：纯人工遥操（主臂）
        # 与接管同一条小脑桥——自己持 SDK 会话+心跳、切 ENDPOSE_TELEOP、
        # 关 databridge 控制、起 soft-pickup 桥；不给厂商发 PURE 任务
        # （无回零、夹爪方向遵循 System0 反转开关）。
        # 默认（厂商一致）路径见 test_pure_master_arm_start_uses_vendor_databridge。
        self.info_steps = [_info(5, 3)]
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_ACTUATOR": "bridge",
        }):
            info = self.backend.teleoperation(1)
        self.backend.begin_control.assert_called_once_with("teleop-pure")
        self.backend._master_follow_disengage.assert_called_once_with(
            "teleop_takeover_direct", switch_mode=False)
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_ENDPOSE_TELEOP)
        self.backend._takeover_bridge_begin.assert_called_once_with(None)
        self.backend._set_databridge_control.assert_called_once_with(False)
        self.bridge_ctx["active"].set.assert_called_once_with()
        self.assertEqual(self.requests, [])  # no TaskOperation/PURE request
        self.assertEqual(self.backend._teleop_task_kind, "pure_direct")
        self.backend.end_control.assert_not_called()
        self.assertEqual(info, {"task_type": 5, "task_status": 3})

    def test_pure_master_arm_start_uses_vendor_databridge(self):
        # 默认通路（2026-09-17 用户决策「全套与厂商一致」）：打开
        # /databridge/enable_control，双臂与夹爪整条走厂商进程内直通（与 webUI
        # 遥操模式同一条路）；小脑桥只订阅不发布（publish=False），不再有夹爪
        # 软离合，也不再做 System0 抓夹反转。
        self.info_steps = [_info(5, 3)]
        info = self.backend.teleoperation(1)
        self.backend.begin_control.assert_called_once_with("teleop-pure")
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_ENDPOSE_TELEOP)
        self.backend._takeover_bridge_begin.assert_called_once_with(None)
        self.backend._set_databridge_control.assert_called_once_with(True)
        self.assertFalse(self.backend._takeover_bridge_publish)
        self.bridge_ctx["active"].set.assert_called_once_with()
        self.assertEqual(self.requests, [])
        self.assertEqual(self.backend._teleop_task_kind, "pure_direct")
        self.assertEqual(info, {"task_type": 5, "task_status": 3})

    def test_pure_start_env_off_falls_back_to_vendor_pure_task(self):
        # CEREBELLUM_MOTION_PURE_DIRECT=0 逃生门：回落厂商 PURE 任务链路
        # （释放陈旧 SDK 把持、重试厂商心跳窗口、等 RUNNING）。
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_PURE_DIRECT": "0"}):
            info = self.backend.teleoperation(1)
        self.backend.begin_control.assert_not_called()
        self.backend.end_control.assert_called_once_with("teleop_op1_takeover")
        req = self.requests[0]
        self.assertEqual(req.operation_type, 1)
        self.assertEqual(req.task_type, 1)
        self.assertTrue(req.is_from_remote)
        tor = req.task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 1)   # TELE_OPERATION_TYPE_PURE
        self.assertEqual(tor.tele_mode, 1)          # 主臂关节控制（默认）
        self.assertEqual(tor.teleoperator_type, 1)  # 机械臂主臂（默认）
        self.assertEqual(self.backend._teleop_task_kind, "pure")
        self.assertEqual(info, {"task_type": 1, "task_status": 3})

    def test_pure_non_master_arm_start_sends_vendor_pure_request(self):
        # 非主臂遥操设备（手套/摇杆，teleoperator_type != 1）仍走厂商
        # PURE 路径——小脑桥只管主臂的扳机→夹爪映射。
        self.backend.teleoperation(1, tele_mode=2, teleoperator_type=4)
        tor = self.requests[0].task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 1)   # PURE
        self.assertEqual(tor.take_over_request.request_type, 0)
        self.assertEqual(tor.tele_mode, 2)
        self.assertEqual(tor.teleoperator_type, 4)
        self.backend.begin_control.assert_not_called()
        self.assertEqual(self.backend._teleop_task_kind, "pure")

    def test_start_retries_through_settle_window(self):
        self.scripted = [_reject_op(7), _ok_op()]
        with mock.patch.object(backend_mod.time, "sleep"):
            info = self.backend.teleoperation(1, teleoperator_type=2)
        self.assertEqual(info["task_type"], 1)

    def test_start_reports_vendor_state_when_still_occupied(self):
        self.scripted = [_reject_op(9)]
        self.info_steps = [_info(5, 3)]
        clock = mock.Mock(side_effect=[100.0, 200.0])  # deadline exhausted
        with mock.patch.object(backend_mod.time, "time", clock):
            with self.assertRaisesRegex(
                RuntimeError,
                r"error_code=9 vendor_task\(type=5,status=3\)",
            ):
                self.backend.teleoperation(1, teleoperator_type=2)

    def test_start_waits_for_running_before_ok(self):
        self.info_steps = [_info(1, 2), _info(1, 3)]  # INITING -> RUNNING
        with mock.patch.object(backend_mod.time, "sleep"):
            info = self.backend.teleoperation(1, teleoperator_type=2)
        self.assertEqual(info, {"task_type": 1, "task_status": 3})

    def test_stop_releases_control_but_never_retries_settle(self):
        self.scripted = [_reject_op(3)]
        self.info_steps = [_info(1, 3)]
        clock = mock.Mock(side_effect=[100.0, 200.0])
        with mock.patch.object(backend_mod.time, "time", clock):
            with self.assertRaisesRegex(RuntimeError, "error_code=3"):
                self.backend.teleoperation(2)
        self.backend.end_control.assert_called_once_with("teleop_op2_takeover")
        # STOP sends no tele_operation_task_request payload fields.
        tor = self.requests[0].task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 0)
        self.assertEqual(tor.tele_mode, 0)

    def test_query_never_releases_control(self):
        self.info_steps = [_info(1, 3)]
        info = self.backend.teleoperation(3)
        self.backend.end_control.assert_not_called()
        self.assertEqual(self.task_calls, [self.info_client])
        self.assertEqual(info, {"task_type": 1, "task_status": 3})

    def test_start_does_not_release_when_idle(self):
        self.backend._control_active = False
        self.backend._heartbeat_thread = None
        info = self.backend.teleoperation(1, teleoperator_type=2)
        self.backend.end_control.assert_not_called()
        self.assertEqual(info["task_type"], 1)

    def test_pure_start_begins_control_then_aligns_then_bridges(self):
        # pure-direct 衔接顺序：先持 SDK 会话（主从跟随可用时顺便镜像），
        # 再主臂映射对齐，最后起桥——顺序反过来会在交接处留悬空帧。
        calls = []
        self.backend.begin_control.side_effect = \
            lambda *_a, **_k: calls.append("control")
        self.backend._master_align_begin.side_effect = \
            lambda *a, **k: calls.append("align") or None
        self.backend._takeover_bridge_begin.side_effect = \
            lambda *a, **k: calls.append("bridge") or self.bridge_ctx
        self.backend.teleoperation(1)
        self.assertEqual(calls[:3], ["control", "align", "bridge"])
        # 默认请求解析为主臂遥操（teleoperator_type=1），对齐才有主臂可对
        self.backend._master_align_begin.assert_called_once_with(1)

    def test_vendor_path_runs_master_align_before_releasing_control(self):
        # 厂商 PURE 路径（非主臂设备）：先主臂映射对齐（让主臂物理收敛到
        # 从臂位姿），再释放旧 SDK 把持、交权遥操——反过来会让从臂在遥操
        # RUNNING 瞬间跳向主臂的外界位姿。
        calls = []
        self.backend._master_align_begin.side_effect = \
            lambda *a, **k: calls.append("align") or None
        self.backend.end_control.side_effect = \
            lambda *a, **k: calls.append("release")
        self.backend.teleoperation(1, teleoperator_type=1)
        # 主臂设备默认走 pure-direct，不释放陈旧把持。
        self.assertEqual(calls, ["align"])
        calls.clear()
        self.backend._master_align_begin.reset_mock()
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_PURE_DIRECT": "0"}):
            self.backend.teleoperation(1, teleoperator_type=1)
        self.assertEqual(calls[:2], ["align", "release"])

    def test_stop_and_query_do_not_align(self):
        self.backend.teleoperation(2)
        self.backend.teleoperation(3)
        self.backend._master_align_begin.assert_not_called()

    def _align_ctx(self):
        return {
            "publishers": {},
            "stop": threading.Event(),
            "thread": mock.Mock(),
            "hold_s": 1.0,
        }

    def test_align_stream_keeps_publishing_until_running(self):
        # START 成功路径：对齐投送在整个 START/RUNNING 等待之后才收尾，
        # 且不回退 realtime 模式（restore=False）——交接无悬空帧。
        ctx = self._align_ctx()
        self.backend._master_align_begin.return_value = ctx
        self.backend._master_align_finish = mock.Mock()
        self.backend.teleoperation(1)
        self.backend._master_align_finish.assert_called_once()
        args, kwargs = self.backend._master_align_finish.call_args
        self.assertIs(args[0], ctx)
        self.assertFalse(args[1] if len(args) > 1 else kwargs.get("restore"))

    def test_align_rolls_back_and_retries_when_start_rejected(self):
        # 对齐矩阵下 START 被拒：先收尾对齐并回退 realtime 模式（restore=True），
        # 再按原路径（无对齐）重试一次。
        ctx = self._align_ctx()
        self.backend._master_align_begin.return_value = ctx
        self.backend._master_align_finish = mock.Mock()
        attempts = []
        real_rpc = backend_mod.VendorSdkBackend._teleop_op_rpc

        def flaky_rpc(operation, tele_mode, teleoperator_type, **kwargs):
            attempts.append(operation)
            if len(attempts) == 1:
                raise RuntimeError("teleop task_operation(1,1) rejected error_code=5")
            return real_rpc(self.backend, operation, tele_mode, teleoperator_type,
                            **kwargs)

        self.backend._teleop_op_rpc = flaky_rpc
        with mock.patch.object(backend_mod.time, "sleep"):
            info = self.backend.teleoperation(1, teleoperator_type=2)
        self.assertEqual(attempts, [1, 1])
        self.backend._master_align_finish.assert_called_once()
        args, kwargs = self.backend._master_align_finish.call_args
        self.assertIs(args[0], ctx)
        self.assertTrue(args[1] if len(args) > 1 else kwargs.get("restore"))
        self.assertEqual(info, {"task_type": 1, "task_status": 3})

    def test_takeover_start_uses_native_inference_takeover_type(self):
        # 模型 run 接管：走厂商原生 INFERENCE_TAKEOVER + REALTIME_START（跳过
        # 厂商主臂对齐与接管后全身回零），且明确 need_homing=False。
        self.backend._teleop_task_kind = "pure"
        self.info_steps = [
            _info(2, 3),  # 启动前：厂商真 inference 任务在跑
            _info(1, 3),  # takeover RUNNING confirm
            _info(1, 3),  # trailing read
        ]
        self.backend.teleoperation(1, takeover=True)
        tor = self.requests[0].task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 3)  # TELE_OPERATION_TYPE_INFERENCE_TAKEOVER
        self.assertEqual(tor.take_over_request.request_type, 2)  # REALTIME_START
        self.assertEqual(tor.tele_mode, 1)
        self.assertEqual(tor.teleoperator_type, 1)
        self.assertFalse(self.requests[0].task_operation_request.need_homing)
        self.assertEqual(self.backend._teleop_task_kind, "takeover_native")

    def test_takeover_start_keeps_inference_session_on_first_attempt(self):
        # 厂商「从推理会话接管」语义：首次 START 不释放 SDK 心跳会话；成功后的
        # 会话对账只做本地收尾（teleop_takeover），不触碰遥操矩阵。
        self.backend._teleop_task_kind = "pure"
        self.info_steps = [
            _info(2, 3), _info(1, 3), _info(1, 3),
        ]
        self.backend.teleoperation(1, takeover=True)
        release_calls = [c for c in self.backend.end_control.call_args_list
                         if c.args and c.args[0] == "teleop_op1_takeover"]
        self.assertEqual(release_calls, [])
        self.backend.end_control.assert_any_call("teleop_takeover")
        # 主臂镜像收尾禁止回切 realtime（矩阵已归厂商遥操任务）
        self.backend._master_follow_disengage.assert_called_once_with(
            "teleop_takeover", switch_mode=False)

    def test_takeover_stop_mirrors_vendor_exit_takeover(self):
        # 接管态的 STOP 携带 INFERENCE_TAKEOVER 类型（厂商 UI 的「退出接管，
        # 继续推理」语义）；STOP 后种类归 pure。
        self.backend._teleop_task_kind = "takeover_native"
        self.backend.teleoperation(2)
        tor = self.requests[0].task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 3)
        self.assertEqual(tor.take_over_request.request_type, 2)
        self.assertEqual(self.backend._teleop_task_kind, "pure")
        # 纯摇操的 STOP 不携带接管类型
        self.requests.clear()
        self.backend.teleoperation(2)
        tor = self.requests[0].task_operation_request.tele_operation_task_request
        self.assertEqual(tor.type, 0)

    def test_sdk_vla_takeover_stays_in_sdk_and_enables_direct_control(self):
        # 小脑 VLA 是 TASK_TYPE_SDK：厂商 INFERENCE_TAKEOVER 不接受。
        # 保留 SDK task/心跳，切 ENDPOSE_TELEOP 后**交权厂商 databridge**
        # （enable_control=true：双臂+夹爪走厂商进程内直通，与 webUI 遥操模式
        # 同一条路）；不发 PURE，因为此固件的 PURE START 会无条件插入
        # ALL_HOMING。
        self.info_steps = [
            _info(5, 3),  # preflight: SDK/VLA 在跑
            _info(5, 3),  # trailing read: 仍是同一 SDK task
        ]
        info = self.backend.teleoperation(1, takeover=True)
        self.backend.begin_control.assert_called_once_with("teleop-takeover")
        self.backend._master_follow_disengage.assert_called_once_with(
            "teleop_takeover_direct", switch_mode=False)
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_ENDPOSE_TELEOP)
        self.backend._takeover_bridge_begin.assert_called_once_with(None)
        self.backend._set_databridge_control.assert_called_once_with(True)
        self.assertFalse(self.backend._takeover_bridge_publish)
        self.bridge_ctx["active"].set.assert_called_once_with()
        self.backend.end_control.assert_not_called()
        self.backend._stop_sdk_task.assert_not_called()
        self.assertEqual(self.requests, [])  # no TaskOperation/PURE request
        self.assertEqual(self.backend._teleop_task_kind, "takeover_direct")
        self.assertEqual(info, {"task_type": 5, "task_status": 3})

    def test_takeover_button_switches_control_without_waiting_for_triggers(self):
        calls = []
        self.info_steps = [_info(5, 3), _info(5, 3)]
        self.backend._master_align_begin.side_effect = (
            lambda _operator: calls.append("align") or None)
        self.backend._master_follow_disengage.side_effect = (
            lambda *_a, **_k: calls.append("switch"))
        self.backend.teleoperation(
            1, takeover=True, request_id="platform-takeover-t-1")
        self.assertEqual(calls, ["align", "switch"])
        self.backend._takeover_bridge_begin.assert_called_once_with(None)

    def test_idle_between_vla_chunks_reopens_sdk_for_direct_takeover(self):
        # 心跳窗口已收尾、厂商 task 已 IDLE 时，begin_control
        # 重建 SDK 会话后原地接管，仍不误发 PURE/SDK STOP。
        self.info_steps = [
            _info(0, 1), _info(5, 3),
        ]
        self.backend.teleoperation(1, takeover=True)
        self.backend.begin_control.assert_called_once_with("teleop-takeover")
        self.backend._stop_sdk_task.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_direct_takeover_stop_disables_control_then_restores_model_mode(self):
        self.backend._teleop_task_kind = "takeover_direct"
        self.info_steps = [_info(5, 3)]
        info = self.backend.teleoperation(2)
        self.assertEqual(
            self.backend._set_databridge_control.call_args_list,
            [mock.call(False)],
        )
        self.backend._takeover_bridge_finish.assert_called_once_with()
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_SLAVE_END_POSE)
        self.assertEqual(self.backend._teleop_task_kind, "pure")
        self.assertEqual(self.requests, [])
        self.assertEqual(info, {"task_type": 5, "task_status": 3})

    def test_direct_takeover_stop_restores_master_follow_when_configured(self):
        self.backend._teleop_task_kind = "takeover_direct"
        self.backend._master_follow = True

        def engage():
            self.backend._master_follow_active = True

        self.backend._master_follow_engage.side_effect = engage
        self.info_steps = [_info(5, 3)]
        self.backend.teleoperation(2)
        self.backend._master_follow_engage.assert_called_once_with()
        self.backend._switch_realtime_mode.assert_not_called()

    def test_direct_takeover_start_failure_closes_input_and_restores_model(self):
        # 小脑桥路径（逃生门）上 databridge 关闭失败：局部成功也必须收成单一
        # 控制源——先关设备通道、收桥、恢复模型矩阵，异常交给上层保持悬停。
        self.info_steps = [_info(5, 3)]
        self.backend._set_databridge_control.side_effect = [
            RuntimeError("disable failed"), None,
        ]
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_ACTUATOR": "bridge",
        }):
            with self.assertRaisesRegex(RuntimeError, "disable failed"):
                self.backend.teleoperation(1, takeover=True)
        self.assertEqual(
            self.backend._set_databridge_control.call_args_list,
            [mock.call(False), mock.call(False)],
        )
        self.backend._takeover_bridge_finish.assert_called_once_with(
            self.bridge_ctx)
        self.assertEqual(
            self.backend._switch_realtime_mode.call_args_list,
            [mock.call(backend_mod.REALTIME_MODE_ENDPOSE_TELEOP),
             mock.call(backend_mod.REALTIME_MODE_SLAVE_END_POSE)],
        )
        self.assertEqual(self.backend._teleop_task_kind, "pure")

    def test_databridge_enable_failure_falls_back_to_cerebellum_bridge(self):
        # 默认（厂商一致）路径上 enable_control 不可达/被拒：同一次接管内回落
        # 小脑桥——重建带发布器的桥并关掉 databridge，绝不留「臂无人驱动」。
        self.info_steps = [_info(5, 3), _info(5, 3)]
        self.backend._set_databridge_control.side_effect = [
            RuntimeError("enable rejected"), None,
        ]
        info = self.backend.teleoperation(1, takeover=True)
        self.assertEqual(
            self.backend._set_databridge_control.call_args_list,
            [mock.call(True), mock.call(False)],
        )
        self.assertEqual(self.backend._takeover_bridge_begin.call_count, 2)
        self.assertTrue(self.backend._takeover_bridge_publish)
        self.assertEqual(self.backend._takeover_bridge_finish.call_count, 1)
        self.assertEqual(self.backend._teleop_task_kind, "takeover_direct")
        self.assertEqual(info, {"task_type": 5, "task_status": 3})

    def test_direct_takeover_stop_failure_keeps_direct_kind(self):
        self.backend._teleop_task_kind = "takeover_direct"
        self.backend._set_databridge_control.side_effect = RuntimeError(
            "disable failed")
        with self.assertRaisesRegex(RuntimeError, "disable failed"):
            self.backend.teleoperation(2)
        self.assertEqual(self.backend._teleop_task_kind, "takeover_direct")
        self.backend._takeover_bridge_finish.assert_called_once_with()
        self.backend._switch_realtime_mode.assert_not_called()

    def test_pure_direct_stop_restores_idle_and_releases_session(self):
        # 纯人工遥操 STOP：关 databridge（best-effort 收桥优先）、realtime
        # 回 IDLE、放下 SDK 会话——底下没有可恢复的模型矩阵。不发厂商
        # TaskOperation（厂商任务管理器里本就没有 PURE）。
        self.backend._teleop_task_kind = "pure_direct"
        self.info_steps = [_info(1, 3)]
        info = self.backend.teleoperation(2)
        self.backend._set_databridge_control.assert_called_once_with(False)
        self.backend._takeover_bridge_finish.assert_called_once_with()
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_IDLE)
        self.backend.end_control.assert_called_once_with("teleop_pure")
        self.assertEqual(self.backend._teleop_task_kind, "pure")
        self.assertEqual(self.requests, [])
        self.assertEqual(info, {"task_type": 1, "task_status": 3})

    def test_pure_direct_stop_failure_keeps_direct_kind_for_retry(self):
        # databridge 关闭失败：桥已收（finally 语义），kind 保持
        # "pure_direct"——STOP 可重试，会话不被半释放。
        self.backend._teleop_task_kind = "pure_direct"
        self.backend._set_databridge_control.side_effect = RuntimeError(
            "disable failed")
        with self.assertRaisesRegex(RuntimeError, "disable failed"):
            self.backend.teleoperation(2)
        self.assertEqual(self.backend._teleop_task_kind, "pure_direct")
        self.backend._takeover_bridge_finish.assert_called_once_with()
        self.backend.end_control.assert_not_called()
        self.backend._switch_realtime_mode.assert_not_called()

    def test_pure_direct_start_failure_releases_session_without_vendor_retry(self):
        # 起桥失败：先收掉刚建的 SDK 会话（纯遥操底下没有模型可退回），
        # 且绝不回落厂商 PURE（会带回零、夹爪方向也不受开关管）。
        self.backend._takeover_bridge_begin.side_effect = TimeoutError(
            "主臂位姿数据未就绪，未启动接管桥")
        with self.assertRaises(TimeoutError):
            self.backend.teleoperation(1)
        self.backend.end_control.assert_called_once_with(
            "teleop_pure_start_failed")
        self.assertEqual(self.requests, [])  # 未发任何厂商 TaskOperation
        self.assertEqual(self.backend._teleop_task_kind, "pure")

    def test_pure_direct_align_failure_releases_session_and_never_starts_vendor_task(self):
        self.backend._master_align_begin.side_effect = RuntimeError(
            "switch rejected")
        with self.assertRaisesRegex(RuntimeError, "主臂映射对齐失败"):
            self.backend.teleoperation(1)
        self.backend.end_control.assert_called_once_with(
            "teleop_pure_align_failed")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.backend._teleop_task_kind, "pure")


class TriggerGateTests(unittest.TestCase):
    """主扳机量程与双侧满扣门：1.53=松开，0=完全扣下。
    （旧双扳机交权门 _wait_takeover_triggers 及 pickup 快照消费已随
    platform 侧死链一并移除，2026-08 死链清理。）"""

    def test_vendor_trigger_range_is_mapped_in_pressed_direction(self):
        percent = backend_mod.VendorSdkBackend._master_trigger_percent
        self.assertEqual(percent(1.53), 0.0)
        self.assertEqual(percent(0.0), 100.0)
        self.assertAlmostEqual(percent(0.765), 50.0)
        self.assertEqual(percent(-0.1), 100.0)
        self.assertEqual(percent(2.0), 0.0)

    def test_gripper_soft_pickup_mapping_matches_vendor_config(self):
        to_gripper = backend_mod.VendorSdkBackend._trigger_percent_to_gripper
        to_trigger = backend_mod.VendorSdkBackend._gripper_to_trigger_percent
        # 当前 G-gripper（cx002）配置：0..80% -> 0..50% stroke；
        # 80..100% -> 50..100% stroke，有效控制器上限=1.53。主从双臂
        # System0 默认 reverse=false，跟随厂商人工遥操：满扣=闭合。
        self.assertEqual(to_gripper(0.0), 1.53)
        self.assertAlmostEqual(to_gripper(80.0), 0.765)
        self.assertAlmostEqual(to_gripper(100.0), 0.0)
        self.assertAlmostEqual(to_trigger(0.0), 100.0)
        self.assertAlmostEqual(to_trigger(0.765), 80.0)
        self.assertAlmostEqual(to_trigger(1.53), 0.0)
        for trigger in (0.0, 20.0, 79.0, 80.0, 90.0, 100.0):
            self.assertAlmostEqual(
                to_trigger(to_gripper(trigger)), trigger, places=7)
        # 显式开启反转后：满扣=打开，保持旧的相反方向。
        self.assertEqual(to_gripper(0.0, reverse=True), 0.0)
        self.assertEqual(to_gripper(100.0, reverse=True), 1.53)
        self.assertEqual(to_trigger(1.53, reverse=True), 100.0)
        self.assertEqual(to_trigger(0.0, reverse=True), 0.0)

    def test_gripper_joy_split_env_override(self):
        """A3（2026-09-16）：G-gripper 映射折点环境化 + 双变换仍互逆。

        折点 0.8 → 0.5 后，50% 扣压落到半行程；非法值回默认。"""
        import backend.standby_mixin as standby_mod
        to_gripper = backend_mod.VendorSdkBackend._trigger_percent_to_gripper
        to_trigger = backend_mod.VendorSdkBackend._gripper_to_trigger_percent
        self.assertEqual(standby_mod._gripper_joy_split(), 0.8)
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT": "0.5",
        }):
            self.assertEqual(standby_mod._gripper_joy_split(), 0.5)
            self.assertAlmostEqual(to_gripper(50.0), 0.765)
            for trigger in (0.0, 25.0, 50.0, 75.0, 100.0):
                self.assertAlmostEqual(
                    to_trigger(to_gripper(trigger)), trigger, places=7)
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT": "not-a-number",
        }):
            self.assertEqual(standby_mod._gripper_joy_split(), 0.8)

    def test_system0_gripper_reverse_defaults_off_and_reads_boolean(self):
        backend = object.__new__(backend_mod.VendorSdkBackend)
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_SYSTEM0_PATH": "/missing/system0-test.json",
        }):
            self.assertFalse(backend._system0_gripper_reverse())
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "system0.json"
            path.write_text('{"gripper_reverse": true}', encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "CEREBELLUM_SYSTEM0_PATH": str(path),
            }):
                self.assertTrue(backend._system0_gripper_reverse())

    def test_platform_takeover_request_uses_existing_sentinel_as_cancel_gate(self):
        task_id = f"trigger-test-{os.getpid()}"
        path = f"/tmp/vla_takeover_{task_id}"
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w", encoding="utf-8"):
            pass
        request_id = f"platform-takeover-{task_id}"
        self.assertTrue(
            backend_mod.VendorSdkBackend._takeover_request_alive(request_id))
        os.remove(path)
        self.assertFalse(
            backend_mod.VendorSdkBackend._takeover_request_alive(request_id))
        # 非平台调用没有哨兵协议，靠确认超时兜底。
        self.assertTrue(
            backend_mod.VendorSdkBackend._takeover_request_alive("direct-call"))


class SoftPickupBridgeTests(unittest.TestCase):
    """SDK/VLA 接管桥：双臂立即可动，夹爪回扫到原值才接通。"""

    def setUp(self):
        self._saved_modules = {
            name: sys.modules.get(name) for name in (
                "geometry_msgs", "geometry_msgs.msg", "sensor_msgs",
                "sensor_msgs.msg", "std_msgs", "std_msgs.msg")
        }

        class PoseStamped:
            def __init__(self):
                self.header = SimpleNamespace(stamp=None)
                self.pose = SimpleNamespace(
                    position=SimpleNamespace(x=0.0, y=0.0, z=0.0),
                    orientation=SimpleNamespace(
                        x=0.0, y=0.0, z=0.0, w=1.0),
                )

        class JointState:
            def __init__(self, position=None):
                self.position = list(position or [])

        class Float64MultiArray:
            def __init__(self, data=None):
                self.data = list(data or [])

        geometry_msgs = types.ModuleType("geometry_msgs")
        geometry_msgs_msg = types.ModuleType("geometry_msgs.msg")
        geometry_msgs_msg.PoseStamped = PoseStamped
        geometry_msgs.msg = geometry_msgs_msg
        sensor_msgs = types.ModuleType("sensor_msgs")
        sensor_msgs_msg = types.ModuleType("sensor_msgs.msg")
        sensor_msgs_msg.JointState = JointState
        sensor_msgs.msg = sensor_msgs_msg
        std_msgs = types.ModuleType("std_msgs")
        std_msgs_msg = types.ModuleType("std_msgs.msg")
        std_msgs_msg.Float64MultiArray = Float64MultiArray
        std_msgs.msg = std_msgs_msg
        sys.modules.update({
            "geometry_msgs": geometry_msgs,
            "geometry_msgs.msg": geometry_msgs_msg,
            "sensor_msgs": sensor_msgs,
            "sensor_msgs.msg": sensor_msgs_msg,
            "std_msgs": std_msgs,
            "std_msgs.msg": std_msgs_msg,
        })
        self.PoseStamped = PoseStamped
        self.JointState = JointState

        class FakeNode:
            def __init__(node_self):
                node_self.callbacks = {}
                node_self.publishers = {}
                node_self.sub_depths = {}
                node_self.pub_depths = {}
                node_self.destroyed_subscriptions = []
                node_self.destroyed_publishers = []

            def create_publisher(node_self, _kind, topic, _depth):
                publisher = SimpleNamespace(topic=topic, published=[])
                publisher.publish = lambda message: publisher.published.append(message)
                node_self.publishers[topic] = publisher
                node_self.pub_depths[topic] = _depth
                return publisher

            def create_subscription(node_self, _kind, topic, callback, _depth):
                token = SimpleNamespace(topic=topic)
                node_self.callbacks[topic] = callback
                node_self.sub_depths[topic] = _depth
                # Bridge readiness is based on both master pose samples. Feed
                # those synchronously, like an already-live ROS graph would.
                if topic.endswith("/end_pose"):
                    callback(PoseStamped())
                elif "master_" in topic and "gripper" in topic:
                    callback(JointState([0.0]))  # confirmation remains full
                return token

            def destroy_subscription(node_self, token):
                node_self.destroyed_subscriptions.append(token)

            def destroy_publisher(node_self, publisher):
                node_self.destroyed_publishers.append(publisher)

            def get_clock(node_self):
                return SimpleNamespace(
                    now=lambda: SimpleNamespace(to_msg=lambda: None))

        backend = object.__new__(backend_mod.VendorSdkBackend)
        backend._task_node = FakeNode()
        # B5（2026-09-16）：桥迁独立节点/executor——测试同样给一颗 FakeNode；
        # 自旋与线程优先级交给 Mock，订阅回调由测试线程同步驱动。
        backend._bridge_node = FakeNode()
        backend._ensure_bridge_ros = mock.Mock()
        backend._bridge_spin = mock.Mock()
        backend._raise_publish_thread_priority = mock.Mock()
        backend._takeover_bridge_ctx = None
        # _task_bridge_demand 机制保留但桥已不再使用（B5 前它防按需 spin
        # 饿死桥回调）；这里留着实例只为断言「桥确实不再登记」。
        backend._task_bridge_demand = threading.Event()
        backend._ensure_task_ros = mock.Mock()
        backend._ensure_gripper_ros = mock.Mock()
        backend._system0_gripper_reverse = mock.Mock(return_value=True)
        backend.get_state = lambda: SimpleNamespace(
            left=SimpleNamespace(gripper=1.2),
            right=SimpleNamespace(gripper=0.4),
        )
        self.backend = backend

    def tearDown(self):
        for name, previous in self._saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def _last_gripper(self, side):
        topic = f"/{side}_gripper_controller/commands"
        return self.backend._bridge_node.publishers[topic].published[-1].data[0]

    def test_bridge_uses_dedicated_node_and_spin(self):
        """B5（2026-09-16 跟手整改）：桥的 4 订阅/4 发布器挂独立节点、
        自旋随桥生灭；不再占用任务节点 executor，也不再登记
        _task_bridge_demand。"""
        self.assertFalse(self.backend._task_bridge_demand.is_set())
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        self.assertFalse(
            self.backend._task_bridge_demand.is_set(),
            "桥不应再向任务节点登记需求（独立 executor 常转）",
        )
        self.assertEqual(len(ctx["subscriptions"]), 4)
        # 桥的订阅/发布全在桥节点上；任务节点保持干净。
        self.assertEqual(
            sorted(self.backend._bridge_node.callbacks),
            ["/master_left_arm/end_pose",
             "/master_left_gripper/joint_states",
             "/master_right_arm/end_pose",
             "/master_right_gripper/joint_states"])
        self.assertEqual(len(self.backend._bridge_node.publishers), 4)
        self.assertFalse(self.backend._task_node.publishers)
        self.backend._takeover_bridge_finish(ctx)
        self.assertTrue(ctx["spin_stop"].is_set())
        self.assertEqual(
            len(self.backend._bridge_node.destroyed_subscriptions), 4)
        self.assertEqual(
            len(self.backend._bridge_node.destroyed_publishers), 4)

    def test_subscriptions_and_publishers_keep_only_latest(self):
        """A1（2026-09-16）：位姿/扳机订阅与夹爪发布都只留最新一帧。

        扳机旧深度 10 会让快速扣压时顺序消化积压样本——「快速转抓夹
        不跟手」最直接的来源；厂商 teleoperation 同链路只留最新（T1）。"""
        ctx = self.backend._takeover_bridge_begin()
        self.addCleanup(self.backend._takeover_bridge_finish, ctx)
        sub_depths = self.backend._bridge_node.sub_depths
        for topic in ("/master_left_arm/end_pose",
                      "/master_right_arm/end_pose",
                      "/master_left_gripper/joint_states",
                      "/master_right_gripper/joint_states"):
            self.assertEqual(sub_depths[topic], 1, topic)
        pub_depths = self.backend._bridge_node.pub_depths
        self.assertEqual(
            pub_depths["/left_gripper_controller/commands"], 1)
        self.assertEqual(
            pub_depths["/right_gripper_controller/commands"], 1)

    def test_vendor_actuator_mode_subscribes_but_never_publishes(self):
        """厂商一致模式（publish=False）：桥只订阅不发布。

        双臂与夹爪由厂商 databridge 的进程内直通驱动（与 webUI 遥操模式同一
        条路），小脑桥若再发就是两个写者抢同一条话题。因此：4 个主臂订阅 +
        2 个夹爪指令旁听（录制保真）= 6 个订阅保留（轨迹录制/诊断/存活观察），
        0 个发布器、无夹爪线程，`_on_pose` 喂帧也不得产生任何出流。"""
        self.backend._takeover_bridge_publish = False
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            self.assertFalse(ctx["publish"])
            self.assertEqual(ctx["actuator"], "databridge")
            self.assertEqual(len(ctx["subscriptions"]), 6)
            self.assertEqual(self.backend._bridge_node.publishers, {})
            self.assertIsNone(ctx["threads"][1])
            ctx["active"].set()
            time.sleep(0.04)
            self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"](self.PoseStamped())
            time.sleep(0.04)
            self.assertEqual(self.backend._bridge_node.publishers, {})
            self.assertEqual(ctx["stats"]["pose_published"]["left"], 0)
            self.assertEqual(ctx["stats"]["watchdog_resends"]["left"], 0)
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_gripper_publishes_only_on_change(self):
        """A2（2026-09-16）变化才发：hold 每侧只发一帧；接通后扳机静止
        零出流，样本真变化才出新帧（满速直通）。"""
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            time.sleep(0.04)
            left_topic = "/left_gripper_controller/commands"
            right_topic = "/right_gripper_controller/commands"
            pubs = self.backend._bridge_node.publishers
            # hold 冻结期：恰好一帧 hold，之后静止不灌流（旧的 160Hz 恒定
            # 双发是 DDS 背压主凶之一）。
            self.assertEqual(len(pubs[left_topic].published), 1)
            self.assertEqual(len(pubs[right_topic].published), 1)
            self.assertAlmostEqual(
                pubs[left_topic].published[-1].data[0], 1.2)
            time.sleep(0.03)
            self.assertEqual(len(pubs[left_topic].published), 1)

            # 接通（±5% 内）：latch 当拍不跟（防步进），下一拍起跟扳机。
            left_match = ctx["pickup"]["left"]
            left_raw = 1.53 * (1.0 - (left_match + 4.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([left_raw]))
            time.sleep(0.03)
            self.assertTrue(ctx["latched"]["left"])
            self.assertAlmostEqual(
                pubs[left_topic].published[-1].data[0],
                self.backend._trigger_percent_to_gripper(
                    left_match + 4.0, reverse=ctx["gripper_reverse"]),
                places=6)
            stable = len(pubs[left_topic].published)
            # 同一扳机样本重复到达 → 零新增帧。
            for _ in range(5):
                self.backend._bridge_node.callbacks[
                    "/master_left_gripper/joint_states"](
                        self.JointState([left_raw]))
            time.sleep(0.03)
            self.assertEqual(len(pubs[left_topic].published), stable)
            # 扳机真动了 → 立刻出新帧。
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([1.53 * 0.4]))  # 60% pressed
            time.sleep(0.03)
            self.assertGreater(len(pubs[left_topic].published), stable)
            self.assertAlmostEqual(
                pubs[left_topic].published[-1].data[0],
                self.backend._trigger_percent_to_gripper(
                    60.0, reverse=ctx["gripper_reverse"]), places=6)
            # 打点计数与可见行为一致：跳过数 = 未变样本数。
            self.assertGreaterEqual(ctx["stats"]["gripper_skipped"]["left"], 4)
            self.assertEqual(
                ctx["stats"]["gripper_published"]["left"],
                len(pubs[left_topic].published))
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_pose_shaper_passes_through_when_slow_and_clips_when_fast(self):
        """C1（2026-09-16 指令整形）：旋钮显式打开时——慢速样本数值原样
        直通；快速样本每拍步长钳在 v_max·dt。默认关闭（见
        test_pose_shaper_disabled_by_default）：对齐厂商直通语义。"""
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX": "0.4",
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG": "180",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            topic = "/left_arm_cartesian_controller/pose_cmd"
            pub = self.backend._bridge_node.publishers[topic]

            def _send(x, y=0.0):
                message = self.PoseStamped()
                message.pose.position.x = x
                message.pose.position.y = y
                callback(message)
                return pub.published[-1]

            # 首帧：以目标为起点（无附加跳变）。
            first = _send(0.0)
            self.assertAlmostEqual(first.pose.position.x, 0.0)
            self.assertEqual(ctx["stats"]["pose_shaped_clipped"]["left"], 0)
            # 慢速（0.003m 单步）：测试线程两次 _send 之间的墙钟间隔不可控
            # （可能只有 ~0.1ms，预算 << 步长 → 判限幅）。用统计前后的
            # clipped 计数与输出步长共同断言语义：输出要么等于目标（直通）、
            # 要么是有限的预算内推进——绝不放大、绝不发散。
            clipped_before = ctx["stats"]["pose_shaped_clipped"]["left"]
            slow = _send(0.003)
            self.assertLessEqual(slow.pose.position.x, 0.003 + 1e-9)
            self.assertGreater(slow.pose.position.x, -1e-9)
            # 快速（单帧跳 197mm）：shaped 只走 v_max·dt 量级——步长有限
            # 且明显小于需求（帧间隔不定，只断言量级与方向）。
            fast = _send(0.2)
            self.assertLess(fast.pose.position.x, 0.2)
            self.assertGreater(
                fast.pose.position.x, slow.pose.position.x)
            self.assertGreater(
                ctx["stats"]["pose_shaped_clipped"]["left"],
                clipped_before)
            # 目标停在 0.2：后续帧持续收敛（不发散、不冻结）。200 帧
            # 墙钟时长不定，收敛下界放宽到 0.08（实测 ~0.08-0.2）。
            for _ in range(200):
                msg = _send(0.2)
            self.assertGreater(msg.pose.position.x, 0.08)
            self.assertLessEqual(msg.pose.position.x, 0.2 + 1e-9)
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_pose_shaper_orientation_clip_and_antipodal_shortest_arc(self):
        """C1 姿态侧：快速转腕被 ω_max 限幅、slerp 走最短弧（反向四元数
        表示同一姿态时不绕远路）。"""
        import math as _math
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX": "0.4",
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG": "180",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            topic = "/left_arm_cartesian_controller/pose_cmd"
            pub = self.backend._bridge_node.publishers[topic]

            def _send(x, qw=1.0, qy=0.0):
                message = self.PoseStamped()
                message.pose.position.x = x
                message.pose.orientation.y = qy
                message.pose.orientation.w = qw
                callback(message)
                return pub.published[-1]

            # 首帧 identity。
            _send(0.0)
            # 反向四元数（-1 分量 = 同一姿态）：角距按最短弧 ≈ 0 → 直通，
            # 输出即目标（数值意义上一致）。
            flip = _send(0.0, qw=-1.0)
            self.assertAlmostEqual(flip.pose.orientation.w, -1.0)
            self.assertEqual(ctx["stats"]["pose_shaped_clipped"]["left"], 0)
            # 快速转腕 90°（需求 >> 180°/s @ 帧间隔）：首拍角步有限。
            _send(0.0, qw=_math.sqrt(0.5), qy=_math.sqrt(0.5))
            msg = pub.published[-1]
            w = msg.pose.orientation.w
            angle = _math.degrees(2 * _math.acos(min(1.0, abs(w))))
            self.assertLess(angle, 90.0)
            self.assertGreater(
                ctx["stats"]["pose_shaped_clipped"]["left"], 0)
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_pose_shaper_disabled_by_default_aligns_vendor_passthrough(self):
        """C1 默认语义（2026-09-16 对账后改判）：默认 v_max=0 → 整形器为
        None，帧帧直通——对齐厂商 databridge/teleoperation。台账
        20260916-200430：从臂能力 p99≈0.5m/s 高于合理钳位，0.4 限幅把
        主臂→从臂 p90 滞后 44→120mm（「体感延迟高」根因）；厂商网页遥操
        直通实测「非常顺」。旋钮保留给现场限速场景。"""
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            self.assertIsNone(ctx["shapers"])
            ctx["active"].set()
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            topic = "/left_arm_cartesian_controller/pose_cmd"
            pub = self.backend._bridge_node.publishers[topic]

            def _send(x):
                message = self.PoseStamped()
                message.pose.position.x = x
                callback(message)
                return pub.published[-1]

            _send(0.0)
            jump = _send(0.5)  # 500mm 单帧跳变——直通
            self.assertAlmostEqual(jump.pose.position.x, 0.5)
            self.assertEqual(
                ctx["stats"]["pose_shaped_clipped"]["left"], 0)
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_pose_shaper_disabled_by_env_zero(self):
        """C1 关闭语义（显式）：v_max=0 → 直通（与默认同路径）。"""
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX": "0",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            self.assertIsNone(ctx["shapers"])
            ctx["active"].set()
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            topic = "/left_arm_cartesian_controller/pose_cmd"
            pub = self.backend._bridge_node.publishers[topic]

            def _send(x):
                message = self.PoseStamped()
                message.pose.position.x = x
                callback(message)
                return pub.published[-1]

            _send(0.0)
            jump = _send(0.5)  # 500mm 单帧跳变——直通
            self.assertAlmostEqual(jump.pose.position.x, 0.5)
            self.assertEqual(
                ctx["stats"]["pose_shaped_clipped"]["left"], 0)
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_watchdog_resends_shaped_value(self):
        """C1 看门狗同源：主臂断流时重发的也是 shaped 值（有整形状态时），
        与回调路径一致；整形关闭时直发最新目标。"""
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX": "0.4",
            "CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG": "180",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            time.sleep(0.04)
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            topic = "/left_arm_cartesian_controller/pose_cmd"
            pub = self.backend._bridge_node.publishers[topic]
            # 造一次远目标，让 shaper 停在中途值。
            message = self.PoseStamped()
            message.pose.position.x = 0.2
            callback(message)
            shaped_now = ctx["shapers"]["left"]._shaped
            # 不再喂主臂：_arm_stream 的 watchdog 路径接管重发。
            time.sleep(0.15)
            resend = pub.published[-1]
            self.assertAlmostEqual(resend.pose.position.x, shaped_now[0])
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_watchdog_window_adapts_to_master_period(self):
        """D3（2026-09-17 跟手整改）：看门狗窗口按实测主臂周期放大。

        旧实现固定 period*1.5≈9.4ms：主臂实测 ~100Hz（10ms 一帧）时每一帧
        都会被判「停流」，于是每拍多一路重发（重复帧）。这里用 ~40ms 的
        慢主臂验证：窗口被放大到上限 100ms —— 250ms 静默里只应补发个位数，
        旧行为会按 160Hz 补发数十次（安全语义不变：仍必有补发）。"""
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_WATCHDOG_FACTOR": "8",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            callback = self.backend._bridge_node.callbacks[
                "/master_left_arm/end_pose"]
            pub = self.backend._bridge_node.publishers[
                "/left_arm_cartesian_controller/pose_cmd"]
            for _ in range(4):
                callback(self.PoseStamped())
                time.sleep(0.04)
            before = len(pub.published)
            time.sleep(0.25)
            resends = len(pub.published) - before
            self.assertGreaterEqual(
                resends, 1, "静默超过窗口上限后看门狗必须补发")
            self.assertLessEqual(
                resends, 6,
                "实测主臂周期 40ms 时窗口应为 100ms；按 160Hz 每拍补发"
                "（旧行为）会产出数十次")
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_gripper_latch_is_decided_on_trigger_callback(self):
        """D4（2026-09-17）：软离合命中在扳机回调里即时判定。

        旧实现要等 160Hz 夹爪线程下一拍才判 latch（≤1 拍 + 1 帧）；
        现在回调内即判定——不等任何 tick，latched 已为真。判定语义不变
        （命中当拍仍发 hold，下一拍才跟随扳机，见
        test_gripper_publishes_only_on_change）。"""
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            left_match = ctx["pickup"]["left"]
            raw = 1.53 * (1.0 - (left_match + 4.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](self.JointState([raw]))
            self.assertTrue(ctx["latched"]["left"])
            self.assertFalse(ctx["latched"]["right"])
            # 未命中的一侧保持冻结。
            outside = 1.53 * (1.0 - (ctx["pickup"]["right"] + 20.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_right_gripper/joint_states"](self.JointState([outside]))
            self.assertFalse(ctx["latched"]["right"])
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_pickup_tolerance_env_override(self):
        """A3（2026-09-16）：软离合匹配死区环境化——2% 挡下 ±4% 样本。"""
        with mock.patch.dict(os.environ, {
            "CEREBELLUM_MOTION_TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT":
                "2.0",
        }):
            ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            time.sleep(0.03)
            left_match = ctx["pickup"]["left"]
            close_but_outside = 1.53 * (
                1.0 - (left_match + 4.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([close_but_outside]))
            time.sleep(0.03)
            self.assertFalse(ctx["latched"]["left"])
            within = 1.53 * (1.0 - (left_match + 1.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([within]))
            time.sleep(0.03)
            self.assertTrue(ctx["latched"]["left"])
        finally:
            self.backend._takeover_bridge_finish(ctx)

    def test_arms_stream_immediately_while_grippers_pick_up_independently(self):
        ctx = self.backend._takeover_bridge_begin()
        self.backend._takeover_bridge_ctx = ctx
        try:
            ctx["active"].set()
            time.sleep(0.04)
            # 满扣确认不改变接管前 1.2 / 0.4 的夹爪位置。
            self.assertAlmostEqual(self._last_gripper("left"), 1.2)
            self.assertAlmostEqual(self._last_gripper("right"), 0.4)
            self.assertEqual(ctx["latched"], {"left": False, "right": False})
            # 夹爪尚未匹配时，双臂位姿已经持续投送；夹爪门不允许阻塞双臂。
            for side in ("left", "right"):
                pose_topic = f"/{side}_arm_cartesian_controller/pose_cmd"
                self.assertTrue(
                    self.backend._bridge_node.publishers[pose_topic].published)

            left_match = ctx["pickup"]["left"]
            left_outside = 1.53 * (1.0 - (left_match + 6.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([left_outside]))
            time.sleep(0.03)
            self.assertFalse(ctx["latched"]["left"])

            # 满扣确认只负责启动双臂接管；夹爪本身要等扳机
            # 真正回到本侧目标 ±5% 内才软接通。
            left_raw = 1.53 * (1.0 - (left_match + 4.0) / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([left_raw]))
            time.sleep(0.03)
            self.assertTrue(ctx["latched"]["left"])
            self.assertFalse(ctx["latched"]["right"])
            self.assertAlmostEqual(
                self._last_gripper("left"),
                self.backend._trigger_percent_to_gripper(
                    left_match + 4.0, reverse=ctx["gripper_reverse"]),
                places=6)
            self.assertAlmostEqual(self._last_gripper("right"), 0.4, places=6)

            # 左侧接通后连续跟随；右侧仍冻结，互不牵连。
            self.backend._bridge_node.callbacks[
                "/master_left_gripper/joint_states"](
                    self.JointState([1.53 * 0.4]))  # 60% pressed
            time.sleep(0.03)
            self.assertAlmostEqual(
                self._last_gripper("left"),
                self.backend._trigger_percent_to_gripper(
                    60.0, reverse=ctx["gripper_reverse"]), places=6)
            self.assertAlmostEqual(self._last_gripper("right"), 0.4, places=6)

            right_match = ctx["pickup"]["right"]
            right_raw = 1.53 * (1.0 - right_match / 100.0)
            self.backend._bridge_node.callbacks[
                "/master_right_gripper/joint_states"](
                    self.JointState([right_raw]))
            time.sleep(0.03)
            self.assertTrue(ctx["latched"]["right"])
            self.assertAlmostEqual(
                self._last_gripper("right"), 0.4, places=6)
        finally:
            self.backend._takeover_bridge_finish(ctx)


class MasterAlignTests(unittest.TestCase):
    """遥操接管前的主臂映射对齐（_master_align_begin/_master_align_finish）
    本身的行为：投送线程贯穿 START、收尾只在失败路径回退 realtime 模式。"""

    def _fake_geometry_msgs(self):
        """geometry_msgs.PoseStamped 的最小替身（嵌套 position/orientation）——
        开发机无 ROS 环境，与 _fake_srv_module 同款注入 sys.modules。"""
        geometry_msgs = types.ModuleType("geometry_msgs")
        msg = types.ModuleType("geometry_msgs.msg")

        class PoseStamped:
            def __init__(self):
                self.header = SimpleNamespace(stamp=None)
                self.pose = SimpleNamespace(
                    position=SimpleNamespace(x=0.0, y=0.0, z=0.0),
                    orientation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
                )

        msg.PoseStamped = PoseStamped
        geometry_msgs.msg = msg
        self._saved_geo = {n: sys.modules.get(n)
                           for n in ("geometry_msgs", "geometry_msgs.msg")}
        sys.modules["geometry_msgs"] = geometry_msgs
        sys.modules["geometry_msgs.msg"] = msg
        self.addCleanup(self._restore_geometry_msgs)

    def _restore_geometry_msgs(self):
        for name, previous in self._saved_geo.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def setUp(self):
        self.created = []  # 造过的 publisher（按构造顺序，topic 也留了）
        self._fake_geometry_msgs()

        be = object.__new__(backend_mod.VendorSdkBackend)
        be._master_follow_active = False
        be._control_active = False
        be._task_node = SimpleNamespace(
            create_publisher=self._create_pub,
            destroy_publisher=mock.Mock(),
            get_clock=lambda: SimpleNamespace(
                now=lambda: SimpleNamespace(to_msg=lambda: None)),
        )
        be._switch_realtime_mode = mock.Mock()
        be._ensure_task_ros = mock.Mock()
        self.backend = be

    def _create_pub(self, msg_type, topic, depth):
        pub = SimpleNamespace(topic=topic, published=[])

        def _publish(msg, pub=pub):
            pub.published.append(msg)

        pub.publish = _publish
        self.created.append(pub)
        return pub

    def test_skips_when_master_follow_already_engaged(self):
        self.backend._master_follow_active = True
        ctx = backend_mod.VendorSdkBackend._master_align_begin(self.backend, 1)
        self.assertIsNone(ctx)
        self.backend._switch_realtime_mode.assert_not_called()
        self.assertEqual(self.created, [])

    def test_skips_for_non_master_teleoperator(self):
        ctx = backend_mod.VendorSdkBackend._master_align_begin(self.backend, 3)
        self.assertIsNone(ctx)
        self.backend._switch_realtime_mode.assert_not_called()

    def test_zero_hold_disables_align(self):
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_TELEOP_ALIGN_S": "0"}):
            ctx = backend_mod.VendorSdkBackend._master_align_begin(self.backend, 1)
        self.assertIsNone(ctx)
        self.backend._switch_realtime_mode.assert_not_called()

    def _begin_align(self, hold_s="0.15"):
        pose_l = [0.1, 0.2, 0.3, 0.0, 0.0, 0.0, 1.0]
        pose_r = [-0.1, -0.2, 0.5, 0.0, 0.0, 0.0, 1.0]
        self.backend.get_state = lambda: SimpleNamespace(
            left=SimpleNamespace(end_pose=list(pose_l)),
            right=SimpleNamespace(end_pose=list(pose_r)),
        )
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_TELEOP_ALIGN_S": hold_s}):
            ctx = backend_mod.VendorSdkBackend._master_align_begin(self.backend, 1)
        self.assertIsNotNone(ctx)
        return ctx, pose_l, pose_r

    def test_begin_engages_follow_matrix_and_streams_slave_pose(self):
        ctx, pose_l, pose_r = self._begin_align()
        try:
            # 全局 realtime 切 INFERENCE_FOLLOW(21)（此时仅此一次——不收尾）。
            self.assertEqual(
                [c.args[0] for c in self.backend._switch_realtime_mode.call_args_list],
                [backend_mod.REALTIME_MODE_POSE_INFERENCE_FOLLOW],
            )
            self.assertEqual(
                [p.topic for p in self.created],
                ["/master_left_arm_cartesian_controller/pose_cmd",
                 "/master_right_arm_cartesian_controller/pose_cmd"],
            )
            # 后台线程在投送：发出的笛卡尔目标正是从臂当前位姿（xyz + xyzw）。
            time.sleep(0.1)
            for pub, pose in zip(self.created, (pose_l, pose_r)):
                self.assertGreaterEqual(len(pub.published), 1)
                msg = pub.published[-1]
                self.assertAlmostEqual(msg.pose.position.x, pose[0])
                self.assertAlmostEqual(msg.pose.position.y, pose[1])
                self.assertAlmostEqual(msg.pose.position.z, pose[2])
                self.assertAlmostEqual(msg.pose.orientation.x, pose[3])
                self.assertAlmostEqual(msg.pose.orientation.y, pose[4])
                self.assertAlmostEqual(msg.pose.orientation.z, pose[5])
                self.assertAlmostEqual(msg.pose.orientation.w, pose[6])
        finally:
            backend_mod.VendorSdkBackend._master_align_finish(
                self.backend, ctx, restore=False, reason="test")
        # 收尾：投送线程停了、publisher 回收，publisher 不再增长
        for pub in self.created:
            self.backend._task_node.destroy_publisher.assert_any_call(pub)
        time.sleep(0.05)
        counts = [len(p.published) for p in self.created]
        time.sleep(0.1)
        self.assertEqual(counts, [len(p.published) for p in self.created])

    def test_finish_without_restore_keeps_vendor_matrix(self):
        # 遥操 RUNNING 后的收尾：绝不回退 realtime——厂商遥操任务已接管矩阵，
        # 回退会让主臂在交接瞬间失保持回落（操作员看到的“自动归零”）。
        ctx, _pose_l, _pose_r = self._begin_align()
        backend_mod.VendorSdkBackend._master_align_finish(
            self.backend, ctx, restore=False, reason="RUNNING")
        self.assertEqual(
            [c.args[0] for c in self.backend._switch_realtime_mode.call_args_list],
            [backend_mod.REALTIME_MODE_POSE_INFERENCE_FOLLOW],
        )

    def test_finish_with_restore_returns_idle_without_session(self):
        ctx, _pose_l, _pose_r = self._begin_align()
        backend_mod.VendorSdkBackend._master_align_finish(
            self.backend, ctx, restore=True, reason="failed")
        self.assertEqual(
            self.backend._switch_realtime_mode.call_args_list[-1].args[0],
            backend_mod.REALTIME_MODE_IDLE,
        )

    def test_finish_with_restore_returns_slave_mode_with_session(self):
        self.backend._control_active = True
        ctx, _pose_l, _pose_r = self._begin_align()
        backend_mod.VendorSdkBackend._master_align_finish(
            self.backend, ctx, restore=True, reason="failed")
        self.assertEqual(
            self.backend._switch_realtime_mode.call_args_list[-1].args[0],
            backend_mod.REALTIME_MODE_SLAVE_END_POSE,
        )


class TeleopFrameGateTests(unittest.TestCase):
    """F5.2（replay-alignment-audit.md 症状 3）：遥操桥记点门从「双臂都发新帧」
    放宽到「任一臂发新帧」——单臂静止的会话不再 0 轨迹点。"""

    def test_single_arm_advance_records(self):
        # 左臂在动、右臂源停发：右序号停在旧值，仍必须记点。
        self.assertTrue(backend_mod._teleop_frame_worth_recording(
            {"left": 5, "right": 3}, {"left": 3, "right": 3}))
        self.assertTrue(backend_mod._teleop_frame_worth_recording(
            {"left": 3, "right": 7}, {"left": 3, "right": 3}))

    def test_both_stale_does_not_record(self):
        # 两侧都没新帧：不记（避免 160Hz 空转重发刷满轨迹缓冲）。
        self.assertFalse(backend_mod._teleop_frame_worth_recording(
            {"left": 3, "right": 3}, {"left": 3, "right": 3}))

    def test_missing_side_treated_as_zero(self):
        # 单侧缺号（源从未发帧）按 0：另一侧一有帧即记。
        self.assertTrue(backend_mod._teleop_frame_worth_recording(
            {"left": 1}, {"left": 0, "right": 0}))
        self.assertFalse(backend_mod._teleop_frame_worth_recording(
            {}, {"left": 0, "right": 0}))


if __name__ == "__main__":
    unittest.main()

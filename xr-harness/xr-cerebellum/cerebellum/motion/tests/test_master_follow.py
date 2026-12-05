"""Unit tests for 主从跟随 (master-slave follow) — software mirror.

Verified live on this firmware: TASK_TYPE_SDK's SDKHandler ignores
task_operation_request entirely (master_arm_mode is only consumed by vendor
INFERENCE tasks), so FOLLOW is implemented by the cerebellum as a Cartesian
mirror: during a motion control session the same relative-to-neutral pose
targets that drive the slave are also published to
``/master_<side>_arm_cartesian_controller/pose_cmd``. Realtime modes are
globally exclusive on this firmware: master SetControlMode(END_POSE)
forces master-only mode 19 and kills slave pose control (mode 6) — verified
live 2026-08-27. The working path is the vendor INFERENCE_FOLLOW mode:
engage switches the whole machine to CONTROLLER_MODE_POSE_INFERENCE_FOLLOW(21),
whose matrix keeps BOTH slave and master Cartesian QPIK controllers active
(live ListControllers probe); disengage returns to slave-only mode 6 while
the session lives, or IDLE(1) after it ends.

set_master_follow stores the desired state; with an active control session it
engages/disengages the mirror immediately, otherwise it reports pending and
the next ``begin_control`` applies it.
"""

from __future__ import annotations

import sys
import threading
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
        self.tele_operation_task_request = SimpleNamespace(type=0, tele_mode=0,
                                                           teleoperator_type=0)
        self.inference_task_request = SimpleNamespace(master_arm_mode=0)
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


def _info(task_type: int, task_status: int):
    return SimpleNamespace(task_info=SimpleNamespace(
        type=task_type, status=task_status,
    ))


def _fake_pose_module():
    pose_mod = types.ModuleType("geometry_msgs.msg")

    class _PoseStamped:
        def __init__(self):
            self.header = SimpleNamespace(stamp=None)
            self.pose = SimpleNamespace(
                position=SimpleNamespace(), orientation=SimpleNamespace())

    pose_mod.PoseStamped = _PoseStamped
    return pose_mod


class MasterFollowTests(unittest.TestCase):
    def setUp(self):
        self._saved_modules = {}
        for name, mod in _fake_srv_module().items():
            self._saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod

        self.op_client = object()
        self.info_client = object()
        self.requests = []
        self.scripted = []
        self.info_steps = [_info(5, 3)]  # consumed in order by the info client

        be = object.__new__(backend_mod.VendorSdkBackend)
        be._control_lock = threading.Lock()
        be._control_generation = 0
        be._control_idle_timer = None
        be._control_active = True
        be._control_client_id = "agent-control-test"
        be._heartbeat_stop = threading.Event()
        be._heartbeat_thread = object()  # truthy placeholder = held session
        be._master_follow = False
        be._master_follow_supported = True
        be._master_follow_active = False
        be._master_follow_failed = ""
        be._master_pose_pubs = {}
        be._sdk_started_mode = None
        be.end_control = mock.Mock()
        be._master_follow_engage_ref = be._master_follow_engage
        be._master_follow_disengage_ref = be._master_follow_disengage
        be._master_follow_engage = mock.Mock(side_effect=be._master_follow_engage_ref)
        be._master_follow_disengage = mock.Mock(
            side_effect=be._master_follow_disengage_ref)
        be._switch_ros_controllers = mock.Mock()
        be._switch_realtime_mode = mock.Mock()
        be._call = mock.Mock(
            return_value=SimpleNamespace(is_success=True, error_message=""))
        be._master_calls = {"left": object(), "right": object()}

        def fake_ensure_task_ros():
            be._task_op_client = self.op_client
            be._task_info_client = self.info_client

        def fake_task_call(client, request, timeout_s):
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
        self.backend = be

    def tearDown(self):
        for name, previous in self._saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    # --- set_master_follow ---

    def test_pending_when_no_control_session(self):
        self.backend._control_active = False
        result = self.backend.set_master_follow(True)
        self.assertTrue(result["enabled"])
        self.assertTrue(result["pending"])
        self.assertFalse(result["applied"])
        self.backend._master_follow_engage.assert_not_called()
        self.assertTrue(self.backend._master_follow)
        self.assertEqual(result["task_type"], 5)  # 信息层面仍回带任务状态

    def test_enable_engage_live_during_control_session(self):
        # engage 真实现里需要 ROS 发布器——打桩会话版
        def fake_engage():
            self.backend._master_follow_active = True

        self.backend._master_follow_engage = mock.Mock(side_effect=fake_engage)
        result = self.backend.set_master_follow(True)
        self.backend._master_follow_engage.assert_called_once_with()
        self.assertTrue(result["applied"])
        self.assertFalse(result["pending"])
        self.assertIn("主臂镜像已投入", result["detail"])

    def test_engage_failure_reports_applied_false(self):
        self.backend._master_follow_engage = mock.Mock(
            side_effect=lambda: None)  # engage 未置 active（内部失败已兜底）
        result = self.backend.set_master_follow(True)
        self.assertFalse(result["applied"])
        self.assertIn("主臂镜像投入失败", result["detail"])

    def test_disable_disengage_live_during_control_session(self):
        self.backend._master_follow_active = True
        self.backend._master_pose_pubs = {}
        result = self.backend.set_master_follow(False)
        self.backend._master_follow_disengage.assert_called_once_with(
            "toggle_off")
        self.assertTrue(result["applied"])
        self.assertFalse(self.backend._master_follow)

    # --- mirror engage / disengage ---

    def test_engage_switches_to_follow_mode_then_publishers(self):
        node = mock.Mock()
        node.create_publisher = mock.Mock(return_value=mock.Mock())

        def fake_ensure_task_ros():
            self.backend._task_node = node

        self.backend._ensure_task_ros = fake_ensure_task_ros
        self.backend._master_follow = True
        saved = sys.modules.get("geometry_msgs.msg")
        sys.modules["geometry_msgs.msg"] = _fake_pose_module()
        try:
            self.backend._master_follow_engage()
        finally:
            if saved is None:
                sys.modules.pop("geometry_msgs.msg", None)
            else:
                sys.modules["geometry_msgs.msg"] = saved
        self.assertTrue(self.backend._master_follow_active)
        # 唯一硬件动作：整机切 INFERENCE_FOLLOW（mode 21），绝不走
        # MasterSetControlMode（那会顶掉从臂的 mode 6）。
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_POSE_INFERENCE_FOLLOW)
        self.backend._call.assert_not_called()
        self.assertEqual(node.create_publisher.call_count, 2)
        self.assertEqual(len(self.backend._master_pose_pubs), 2)

    def test_disengage_returns_to_slave_mode_while_session_lives(self):
        pub = mock.Mock()
        node = mock.Mock()
        self.backend._task_node = node
        self.backend._master_follow_active = True
        self.backend._master_pose_pubs = {"left": pub}
        self.backend._master_follow_disengage("test")
        node.destroy_publisher.assert_called_once_with(pub)
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_SLAVE_END_POSE)  # mode 6，不打断从臂
        self.assertFalse(self.backend._master_follow_active)
        self.assertEqual(self.backend._master_pose_pubs, {})

    def test_disengage_returns_to_idle_after_session_ends(self):
        self.backend._control_active = False
        self.backend._task_node = mock.Mock()
        self.backend._master_follow_active = True
        self.backend._master_pose_pubs = {"left": mock.Mock()}
        self.backend._master_follow_disengage("session_end")
        self.backend._switch_realtime_mode.assert_called_once_with(
            backend_mod.REALTIME_MODE_IDLE)

    def test_engage_failure_restores_slave_mode(self):
        self.backend._switch_realtime_mode.side_effect = [
            RuntimeError("switch failed"), None]

        def fake_ensure_task_ros():
            self.backend._task_node = mock.Mock()

        self.backend._ensure_task_ros = fake_ensure_task_ros
        self.backend._master_follow = True
        self.backend._master_follow_engage()
        self.assertFalse(self.backend._master_follow_active)
        self.assertEqual(self.backend._switch_realtime_mode.call_count, 2)
        self.assertEqual(
            self.backend._switch_realtime_mode.call_args_list[1][0][0],
            backend_mod.REALTIME_MODE_SLAVE_END_POSE)  # 会话还在→回 mode 6
        self.assertIn("switch failed", self.backend._master_follow_failed)

    def test_disengage_without_engagement_touches_nothing(self):
        self.backend._master_follow_disengage("never_engaged")
        self.backend._switch_ros_controllers.assert_not_called()
        self.backend._switch_realtime_mode.assert_not_called()

    # --- mirror in _publish_pose ---

    def test_publish_pose_mirrors_to_master_when_engaged(self):
        saved = sys.modules.get("geometry_msgs.msg")
        sys.modules["geometry_msgs.msg"] = _fake_pose_module()
        try:
            be = self.backend
            slave_pub = mock.Mock()
            master_pub = mock.Mock()
            be._pose_pubs = {"left": slave_pub}
            be._master_pose_pubs = {"left": master_pub}
            be._task_node = SimpleNamespace(
                get_clock=lambda: SimpleNamespace(
                    now=lambda: SimpleNamespace(to_msg=lambda: None)))
            be._pose_message = lambda values: SimpleNamespace(
                position=SimpleNamespace(x=1, y=2, z=3),
                orientation=SimpleNamespace(x=0, y=0, z=0, w=1))
            be._publish_pose("left", [1, 2, 3, 0, 0, 0, 1])
            slave_pub.publish.assert_called_once()
            master_pub.publish.assert_called_once()
            self.assertIs(slave_pub.publish.call_args[0][0],
                          master_pub.publish.call_args[0][0])
        finally:
            if saved is None:
                sys.modules.pop("geometry_msgs.msg", None)
            else:
                sys.modules["geometry_msgs.msg"] = saved

    def test_publish_pose_does_not_mirror_when_disengaged(self):
        saved = sys.modules.get("geometry_msgs.msg")
        sys.modules["geometry_msgs.msg"] = _fake_pose_module()
        try:
            be = self.backend
            slave_pub = mock.Mock()
            be._pose_pubs = {"left": slave_pub}
            be._master_pose_pubs = {}
            be._task_node = SimpleNamespace(
                get_clock=lambda: SimpleNamespace(
                    now=lambda: SimpleNamespace(to_msg=lambda: None)))
            be._pose_message = lambda values: SimpleNamespace(
                position=SimpleNamespace(x=0, y=0, z=0),
                orientation=SimpleNamespace(x=0, y=0, z=0, w=1))
            be._publish_pose("left", [0, 0, 0, 0, 0, 0, 1])
            slave_pub.publish.assert_called_once()  # 仅从臂，无 exception
        finally:
            if saved is None:
                sys.modules.pop("geometry_msgs.msg", None)
            else:
                sys.modules["geometry_msgs.msg"] = saved

    # --- _ensure_sdk_task_running（不参与跟随时序对账） ---

    def test_ensure_noop_when_running_any_mode(self):
        self.backend._sdk_started_mode = 0  # 即便账本-期望不符
        self.info_steps = [_info(5, 3)]
        self.backend._ensure_sdk_task_running()
        self.assertEqual(self.requests, [])  # 从不 STOP/START 翻转
        self.assertEqual(self.backend._sdk_started_mode, 0)

    def test_ensure_start_carries_desired_mode_forward_compat(self):
        self.backend._master_follow = True
        self.info_steps = [_info(0, 1), _info(5, 3)]
        self.backend._ensure_sdk_task_running()
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual((req.operation_type, req.task_type), (1, 5))
        self.assertEqual(
            req.task_operation_request.inference_task_request.master_arm_mode, 1)
        self.assertEqual(self.backend._sdk_started_mode, 1)

    def test_ledger_cleared_when_session_gone(self):
        self.backend._sdk_started_mode = 1
        self.info_steps = [_info(0, 1), _info(5, 3)]  # 无会话 -> 直接重启
        self.backend._ensure_sdk_task_running()
        self.assertEqual(self.backend._sdk_started_mode, 0)  # follow 默认 False

    def test_start_retries_through_settle_window(self):
        self.backend._master_follow = True
        self.scripted = [SimpleNamespace(res=False, error_code=7), _ok_op()]
        self.info_steps = [_info(0, 1), _info(5, 3)]
        with mock.patch.object(backend_mod.time, "sleep"):
            self.backend._ensure_sdk_task_running()
        self.assertEqual(len(self.requests), 2)


if __name__ == "__main__":
    unittest.main()

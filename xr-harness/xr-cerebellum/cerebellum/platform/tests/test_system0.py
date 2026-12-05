"""System 0 执行层：注册表 / 选择持久化 / 连通自检 / HTTP 端点。

自检的 deps 全部注入 fake——真实 gRPC 探测在 server._system0_deps，这里只验证
编排逻辑（pass/warn/fail/skip 归一、planned 拦截、异常不外漏、选择存取）。
"""

from __future__ import annotations

import grpc
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
os.environ["CEREBELLUM_SYSTEM0_LEGACY"] = "1"

import server  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402
import system0  # noqa: E402
import data_sources.system0_registry as system0_registry  # noqa: E402
import motion_loop  # noqa: E402


def _state_cap(instance_id, **semantics):
    base = {"position_unit": "m", "angle_unit": "rad", "gripper_unit": "rad",
            "pose_format": "xyz_xyzw", "max_rate_hz": 20}
    base.update(semantics)
    return {"instance_id": instance_id, "capability": "state",
            "definition": {"kind": "state", "profile": "rap://state/arm/v1",
                           "semantics": base}}


def _trajectory_cap(instance_id, group):
    return {"instance_id": instance_id, "capability": "follow_trajectory",
            "definition": {"kind": "action", "profile": "rap://motion/arm-ee-trajectory/v1",
                           "semantics": {"layout": "xyz_rpy_gripper",
                                         "max_position_step_m": .08,
                                         "max_rotation_step_rad": 1.04,
                                         "gripper_range": [0, 4], "target_groups": [group]},
                           "input": {"properties": {
                               "control_dt_s": {"minimum": .005},
                               "interpolation": {"maximum": 9}}}}}


def _hand_guiding_cap(instance_id):
    return {"instance_id": instance_id, "capability": "hand_guiding",
            "definition": {"kind": "action",
                           "profile": "rap://motion/arm-hand-guiding/v1"}}


def probe_description():
    """完整主/从契约的 Description，走 /system0/probe 的 MessageToDict 路径。"""
    from cerebellum_robot.rap_protocol import rap_pb2
    from cerebellum_robot.rap_transport import struct

    result = rap_pb2.Description(protocol_version="1", runtime_id="robot-runtime")

    def add(name, capability, profile, kind, semantics=None, schema=None):
        device, cap = name.rsplit(".", 1)
        result.capabilities.add(
            instance_id=device, capability=cap,
            definition=rap_pb2.CapabilityDefinition(
                profile=f"rap://{profile}/v1", kind=kind,
                semantics=struct(semantics or {}), input=struct(schema or {})))

    for arm in ("master_left", "master_right"):
        add(f"{arm}.state", capability="state", profile="state/arm", kind="state",
            semantics={"pose_format": "xyz_xyzw", "position_unit": "m",
                       "angle_unit": "rad", "gripper_unit": "rad", "max_rate_hz": 30})
        add(f"{arm}.hand_guiding", capability="hand_guiding",
            profile="motion/arm-hand-guiding", kind="action")
    slave_arms = ["slave_left", "slave_right"]
    for arm in slave_arms:
        add(f"{arm}.follow_trajectory", capability="follow_trajectory",
            profile="motion/arm-ee-trajectory", kind="action",
            semantics={"layout": "xyz_rpy_gripper", "max_position_step_m": .08,
                       "max_rotation_step_rad": 1.04, "gripper_range": [0, 4],
                       "target_groups": [slave_arms]},
            schema={"properties": {"control_dt_s": {"minimum": .005},
                                   "interpolation": {"maximum": 9}}})
        add(f"{arm}.state", capability="state", profile="state/arm", kind="state",
            semantics={"pose_format": "xyz_xyzw", "position_unit": "m",
                       "angle_unit": "rad", "gripper_unit": "rad", "max_rate_hz": 20})
    return result


def _now_ms():
    return int(time.time() * 1000)


def healthy_deps(**overrides):
    """全绿的 fake 探测组；overrides 逐项替换。"""
    deps = {
        "health": lambda: {"healthy": True, "version": "1.0", "backend": "vendor-sdk",
                           "robot_ready": True, "busy": False, "error": ""},
        "get_state": lambda: {
            "timestamp_unix_ms": _now_ms(), "backend": "vendor-sdk", "busy": False,
            "error": "", "left_joints": 7, "right_joints": 7,
            "left_pose": 7, "right_pose": 7,
        },
        "get_obs": lambda: {"views": {"camera_front": 12000, "camera_left": 12000,
                                      "camera_right": 12000}},
        "teleop_query": lambda: {"ok": True, "task_type": 0, "task_status": 0,
                                 "error": ""},
        "platform_teleop_active": lambda: False,
    }
    deps.update(overrides)
    return deps


class RegistryTests(unittest.TestCase):
    def test_default_profile_deployed(self):
        self.assertEqual(system0.DEFAULT_SYSTEM0_ID, "dual-arm-master-slave")
        profile = system0.PROFILE_BY_ID[system0.DEFAULT_SYSTEM0_ID]
        self.assertEqual(profile["status"], "deployed")
        self.assertGreater(len(profile["checks"]), 0)

    def test_public_profile_strips_check_functions(self):
        for payload in system0.profiles_payload():
            self.assertNotIn("checks", payload)
            json.dumps(payload)  # 必须可序列化（注册表直接进 HTTP 响应）

    def test_planned_profiles_registered(self):
        statuses = {p["id"]: p["status"] for p in system0.profiles_payload()}
        self.assertIn("humanoid-full-body", statuses)
        self.assertEqual(statuses["humanoid-full-body"], "planned")
        self.assertEqual(statuses["armless-mobile"], "planned")

    def test_manaenv_profile_is_deployed(self):
        profile = system0.PROFILE_BY_ID["manaenv"]
        self.assertEqual(profile["status"], "deployed")
        self.assertEqual(profile["kind"], "simulation")
        self.assertFalse(profile["teleop_available"])

    def test_manaenv_capabilities_are_explicit(self):
        profile = system0.public_profile(system0.PROFILE_BY_ID["manaenv"])
        self.assertTrue(profile["reset_before_run"])
        self.assertTrue(profile["recording_available"])
        self.assertFalse(profile["vendor_recording_available"])
        self.assertFalse(profile["joint_zero_available"])
        self.assertFalse(profile["hand_eye_available"])
        self.assertFalse(profile["takeover_replay_available"])

    def test_simulators_disable_action_interpolation(self):
        self.assertEqual(
            system0.resolve_action_interpolation("manaenv", 10), 0)

    def test_hardware_keeps_requested_action_interpolation(self):
        self.assertEqual(
            system0.resolve_action_interpolation(
                "dual-arm-master-slave", 10),
            10,
        )
        self.assertEqual(
            system0.resolve_action_interpolation(
                "dual-arm-master-slave", 0),
            0,
        )

    def test_action_chunk_alignment_is_system0_aware(self):
        self.assertTrue(
            system0.resolve_action_chunk_alignment("manaenv", True))
        self.assertFalse(
            system0.resolve_action_chunk_alignment("manaenv", False))
        self.assertTrue(
            system0.resolve_action_chunk_alignment(
                "dual-arm-master-slave", None))

    def test_action_chunk_alignment_rejects_unknown_system0(self):
        with self.assertRaises(ValueError):
            system0.resolve_action_chunk_alignment("missing", True)

    def test_action_interpolation_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            system0.resolve_action_interpolation("manaenv", 21)
        with self.assertRaises(ValueError):
            system0.resolve_action_interpolation("missing", 0)

    def test_server_timing_resolution_is_system0_aware(self):
        self.assertEqual(
            server._vla_execution_timing(
                {"model_control_hz": 16, "interpolation": 10}, "manaenv"),
            (16.0, 10, 0),
        )
        self.assertEqual(
            server._vla_execution_timing(
                {"model_control_hz": 16, "interpolation": 10},
                "dual-arm-master-slave",
            ),
            (16.0, 10, 10),
        )

    def test_dense_command_rate_preserves_model_time_axis(self):
        for interpolation in (0, 1, 7, 10, 20):
            with self.subTest(interpolation=interpolation):
                rate = motion_loop.dense_command_control_hz(16.0, interpolation)
                # 32 model steps must span 2 seconds, including after densifying.
                intervals = 32 * max(1, interpolation)
                self.assertAlmostEqual(intervals / rate, 2.0)


class SelftestTests(unittest.TestCase):
    def test_all_green_passes(self):
        result = system0.run_selftest("dual-arm-master-slave", healthy_deps())
        self.assertTrue(result["ok"])
        self.assertEqual(result["overall"], "pass")
        self.assertEqual([c["status"] for c in result["checks"]],
                         ["pass"] * len(result["checks"]))
        self.assertEqual(result["profile"]["id"], "dual-arm-master-slave")

    def test_hand_adapter_uses_its_joint_state_shape(self):
        profile_id = "test-wuji-hand"
        try:
            system0.install_adapter_profile({
                "id": profile_id,
                "descriptor_source": "adapter",
                "descriptor": {
                    "motion_contract": "cerebellum.motion.v1/wuji-hand-v1-joint20",
                },
            })
            state_check = system0.PROFILE_BY_ID[profile_id]["checks"][1][2]
            detail = state_check(healthy_deps(get_state=lambda: {
                "timestamp_unix_ms": _now_ms(), "error": "",
                "right_joints": 20, "right_pose": 7,
            }), {"now_ms": _now_ms()})
            self.assertIn("20 关节", detail)
        finally:
            system0.PROFILE_BY_ID.pop(profile_id, None)

    def test_unknown_profile_raises(self):
        with self.assertRaises(ValueError):
            system0.run_selftest("no-such-thing", healthy_deps())

    def test_planned_profile_reports_unavailable(self):
        result = system0.run_selftest("humanoid-full-body", healthy_deps())
        self.assertFalse(result["ok"])
        self.assertEqual(result["overall"], "fail")
        self.assertEqual(result["checks"], [])
        self.assertIn("尚未接入", result["error"])

    def test_motion_link_failure_gates_rest(self):
        def dead_health():
            raise grpc_error()
        deps = healthy_deps(health=dead_health)
        result = system0.run_selftest("dual-arm-master-slave", deps)
        self.assertFalse(result["ok"])
        self.assertEqual(result["overall"], "fail")
        self.assertEqual(result["checks"][0]["status"], "fail")
        for entry in result["checks"][1:]:
            self.assertEqual(entry["status"], "skip")

    def test_health_not_ready_fails(self):
        deps = healthy_deps(health=lambda: {"healthy": True, "version": "1.0",
                                            "backend": "vendor-sdk", "robot_ready": False,
                                            "busy": False, "error": ""})
        result = system0.run_selftest("dual-arm-master-slave", deps)
        self.assertEqual(result["overall"], "fail")

    def test_stale_state_stream_fails(self):
        stale = lambda: {  # noqa: E731
            "timestamp_unix_ms": _now_ms() - 60_000, "backend": "vendor-sdk",
            "busy": False, "error": "", "left_joints": 7, "right_joints": 7,
            "left_pose": 7, "right_pose": 7,
        }
        result = system0.run_selftest("dual-arm-master-slave",
                                      healthy_deps(get_state=stale))
        arms = next(c for c in result["checks"] if c["id"] == "slave_arms")
        self.assertEqual(arms["status"], "fail")
        self.assertIn("过期", arms["detail"])

    def test_missing_arm_joints_fail(self):
        half = lambda: {  # noqa: E731
            "timestamp_unix_ms": _now_ms(), "backend": "vendor-sdk", "busy": False,
            "error": "", "left_joints": 7, "right_joints": 0,
            "left_pose": 7, "right_pose": 7,
        }
        result = system0.run_selftest("dual-arm-master-slave",
                                      healthy_deps(get_state=half))
        arms = next(c for c in result["checks"] if c["id"] == "slave_arms")
        self.assertEqual(arms["status"], "fail")

    def test_foreign_running_task_warns_sdk_channel(self):
        busy_gateway = lambda: {"ok": True, "task_type": 1, "task_status": 3,  # noqa: E731
                                "error": ""}
        result = system0.run_selftest("dual-arm-master-slave",
                                      healthy_deps(teleop_query=busy_gateway))
        gateway = next(c for c in result["checks"] if c["id"] == "sdk_gateway")
        self.assertEqual(gateway["status"], "warn")
        self.assertEqual(result["overall"], "warn")

    def test_platform_own_sdk_session_not_occupation(self):
        # control-grace：平台自己的 type=5 SDK 会话 RUNNING 不算外部占用。
        result = system0.run_selftest("dual-arm-master-slave", healthy_deps())
        gateway = next(c for c in result["checks"] if c["id"] == "sdk_gateway")
        self.assertEqual(gateway["status"], "pass")

    def test_foreign_teleop_warns_but_platform_owned_passes(self):
        foreign = lambda: {"ok": True, "task_type": 1, "task_status": 3, "error": ""}  # noqa: E731
        result = system0.run_selftest(
            "dual-arm-master-slave", healthy_deps(teleop_query=foreign))
        tele = next(c for c in result["checks"] if c["id"] == "teleop_link")
        self.assertEqual(tele["status"], "warn")

        owned = healthy_deps(teleop_query=foreign,
                             platform_teleop_active=lambda: True)
        result = system0.run_selftest("dual-arm-master-slave", owned)
        tele = next(c for c in result["checks"] if c["id"] == "teleop_link")
        self.assertEqual(tele["status"], "pass")

    def test_camera_failure_warns_not_fails(self):
        def no_cameras():
            raise grpc_error()
        result = system0.run_selftest("dual-arm-master-slave",
                                      healthy_deps(get_obs=no_cameras))
        cam = next(c for c in result["checks"] if c["id"] == "camera_feed")
        self.assertEqual(cam["status"], "warn")
        self.assertEqual(result["overall"], "warn")
        self.assertTrue(result["ok"])

    def test_partial_cameras_warn(self):
        partial = lambda: {"views": {"camera_front": 1000, "camera_left": 0,  # noqa: E731
                                     "camera_right": 1000}}
        result = system0.run_selftest("dual-arm-master-slave",
                                      healthy_deps(get_obs=partial))
        cam = next(c for c in result["checks"] if c["id"] == "camera_feed")
        self.assertEqual(cam["status"], "warn")
        self.assertIn("2/3", cam["detail"])

    def test_manaenv_selftest_uses_simulation_checks(self):
        result = system0.run_selftest("manaenv", healthy_deps())
        self.assertTrue(result["ok"])
        self.assertEqual(result["overall"], "pass")
        self.assertEqual(
            [check["id"] for check in result["checks"]],
            ["motion_link", "simulation_state", "camera_feed"],
        )


class grpc_error(Exception):
    pass


class status_error(grpc.RpcError):
    """带 gRPC 状态码的探测失败，用于验证错误文案与重试策略。"""

    def __init__(self, code, details=""):
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = str(Path(self.tmpdir.name) / "system0.json")
        original_system0 = dict(server._system0)
        self.addCleanup(lambda: (
            server._system0.clear(),
            server._system0.update(original_system0),
        ))
        server._system0 = {
            "system0": system0.DEFAULT_SYSTEM0_ID,
            "gripper_reverse": False,
            "scene_by_system0": {},
            "updated_at": None,
        }
        patcher = mock.patch.object(server, "SYSTEM0_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings_path = str(Path(self.tmpdir.name) / "settings.json")
        settings_patcher = mock.patch.object(
            settings_store, "SETTINGS_PATH", settings_path)
        settings_patcher.start()
        self.addCleanup(settings_patcher.stop)
        original_settings = dict(server._settings)
        self.addCleanup(lambda: (
            server._settings.clear(),
            server._settings.update(original_settings),
        ))
        reset_patcher = mock.patch.object(server.motion_client, "reset")
        reset_patcher.start()
        self.addCleanup(reset_patcher.stop)
        replay_patcher = mock.patch.object(
            server, "_takeover_replay_axis_sender_stop")
        replay_patcher.start()
        self.addCleanup(replay_patcher.stop)

    def test_defaults_to_registry_default(self):
        snap = server._system0_snapshot()
        self.assertEqual(snap["selected"], system0.DEFAULT_SYSTEM0_ID)
        self.assertEqual(snap["selected_profile"]["id"], system0.DEFAULT_SYSTEM0_ID)
        self.assertFalse(snap["gripper_reverse"])
        self.assertIsNone(snap["selected_scene"])
        self.assertEqual(snap["scene_options"], [])
        self.assertTrue(all(option["connection"]["configured"] or option["id"] == snap["selected"]
                            for option in snap["options"]))

    def connected_profile(self, key="input-rap", side="master"):
        """注册一台完整满足 `side` 侧契约的 RAP 机（instance-id 前缀定身份）。"""
        arms = [f"{side}_{arm}" for arm in ("left", "right")]
        caps = [_state_cap(arm) for arm in arms]
        if side == "master":
            caps += [_hand_guiding_cap(arm) for arm in arms]
        else:
            caps += [_trajectory_cap(arm, arms) for arm in arms]
        profile = {**server.SYSTEM0_BY_ID[system0.DEFAULT_SYSTEM0_ID], "id": key, "label": key,
                   "connection": {"configured": True, "motion_addr": key + ":50055"},
                   "descriptor": {"runtime_id": key, "rap_capabilities": caps}}
        patcher = mock.patch.dict(server.SYSTEM0_BY_ID, {key: profile})
        patcher.start()
        self.addCleanup(patcher.stop)
        return key

    def isolated_registry(self):
        """换上以测试 tmpdir 为后端的连接注册表，保护 live var 状态。"""
        path = Path(self.tmpdir.name) / "system0-connections.json"
        path.write_text('{"schema_version": 1, "connections": []}\n')
        registry = system0_registry.Registry(str(path))
        patcher = mock.patch.object(server, "SYSTEM0_REGISTRY", registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        return registry

    def test_master_slave_registration_survives_partial_save_restart_and_switch(self):
        master = self.connected_profile()
        slave = self.connected_profile("output-rap", "slave")
        with mock.patch.object(server, "_discover_system0") as discover:
            payload, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": master})
            self.assertEqual(code, 200)
            self.assertEqual(payload["master"]["system0"], master)
            _, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, slave={"system0": slave})
            self.assertEqual(code, 200)
            discover.assert_not_called()
        self.assertEqual(server._load_system0()["master"], {"system0": master})
        payload, code = server._system0_save_payload("manaenv")
        self.assertEqual(code, 200)
        self.assertEqual(payload["motion_addr"], slave+":50055")
        self.assertEqual(server._load_system0()["master"], {"system0": master})
        self.assertEqual(server._load_system0()["slave"], {"system0": slave})

    def test_invalid_device_registration_does_not_change_saved_state(self):
        before = dict(server._system0)
        for patch in ({"system0": "unknown"}, {"device": "unknown"}, {"endpoint": "robot:70000"},
                      {"endpoint": "http://robot/path"}, {"endpoint": None}, [],
                      {"endpoint": "http://user:secret@robot"}):
            with self.subTest(patch=patch):
                _, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master=patch)
                self.assertEqual(code, 400)
                self.assertEqual(server._system0, before)
        _, code = server._system0_save_payload("manaenv", master={"device": "vr-controller"})
        self.assertEqual(code, 409)
        self.assertFalse(Path(self.path).exists())

    def test_registration_write_failure_and_busy_leave_selection_intact(self):
        key = self.connected_profile()
        before = dict(server._system0)
        with mock.patch.object(server.json_store, "write_json", side_effect=OSError("disk full")):
            _, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": key})
        self.assertEqual(code, 500)
        self.assertEqual(server._system0, before)
        self.assertTrue(server._run_lock.acquire(blocking=False))
        try:
            _, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": key})
            self.assertEqual(code, 409)
            self.assertEqual(server._system0, before)
        finally:
            server._run_lock.release()

    def test_device_options_match_requirements_and_group_by_arm_identity(self):
        key = self.connected_profile()
        payload = server._system0_snapshot()
        master = next(option for option in payload["master"]["options"] if option["id"] == key)
        self.assertEqual(master["capabilities"],
                         ["master_left.state", "master_right.state",
                          "master_left.hand_guiding", "master_right.hand_guiding"])
        self.assertTrue(master["available"])
        self.assertTrue(master["match"]["ok"])
        # 主端机不出现在从端可用项：下拉仍列出（供对照）但禁用并给出缺失清单。
        slave_option = next(option for option in payload["slave"]["options"] if option["id"] == key)
        self.assertFalse(slave_option["available"])
        self.assertIn("trajectory.left", slave_option["match"]["missing"])
        self.assertEqual(server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, slave={"system0": key})[1], 400)
        # 撤掉 hand_guiding：它只是可选的原生手引导，主端仍然可用（平台自己
        # 读主臂 state 转发），保存也要成功；缺失只作为 optional 展示。
        caps = server.SYSTEM0_BY_ID[key]["descriptor"]["rap_capabilities"]
        caps[:] = [cap for cap in caps if cap["capability"] != "hand_guiding"]
        payload = server._system0_snapshot()
        master = next(option for option in payload["master"]["options"] if option["id"] == key)
        # 与 main / 本测试上一段注释一致：hand_guiding 只是可选增强，主端仍可用。
        self.assertTrue(master["available"])
        self.assertTrue(master["match"]["ok"])
        self.assertFalse(master["match"]["missing"])
        saved, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": key})
        self.assertEqual(code, 200)
        caps.extend(_hand_guiding_cap(arm) for arm in ("master_left", "master_right"))
        saved, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": key})
        self.assertEqual(code, 200)
        with mock.patch.dict(server.SYSTEM0_BY_ID[key], {"discovery_error": "offline"}):
            self.assertEqual(server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": key})[1], 400)

    def test_machines_payload_lists_registered_connections_with_capability_flags(self):
        master = self.connected_profile("input-rap", "master")
        slave = self.connected_profile("output-rap", "slave")
        registry = self.isolated_registry()
        registry.upsert({"id": master, "motion_addr": master + ":50055"})
        registry.upsert({"id": slave, "motion_addr": slave + ":50055"})
        machines = {machine["id"]: machine for machine in server._system0_snapshot()["machines"]}
        self.assertEqual(set(machines), {master, slave})
        self.assertTrue(machines[master]["online"])
        self.assertTrue(machines[master]["master_ok"])
        self.assertFalse(machines[master]["slave_ok"])
        self.assertFalse(machines[master]["master_follow_ok"])
        self.assertFalse(machines[master]["gripper"])
        self.assertEqual(machines[master]["capabilities_count"], 4)
        # 详情弹窗要看到 Adapter 声明的全量清单，且与计数同源
        # （主侧 fixture = 两条 state + 两条 hand_guiding）。
        self.assertEqual(len(machines[master]["rap_capabilities"]), 4)
        self.assertEqual({cap["definition"]["kind"] for cap in machines[master]["rap_capabilities"]},
                         {"action", "state"})
        # 从侧同理：state + follow_trajectory，action 不能被过滤掉。
        self.assertEqual({cap["definition"]["kind"] for cap in machines[slave]["rap_capabilities"]},
                         {"action", "state"})
        self.assertTrue(machines[slave]["slave_ok"])
        self.assertTrue(machines[slave]["master_ok"])
        self.assertEqual(machines[slave]["runtime_id"], slave)
        # Describe 失败的机器在线位为否并透出错误。
        registry.errors[master] = "Describe failed"
        machines = {machine["id"]: machine for machine in server._system0_snapshot()["machines"]}
        self.assertFalse(machines[master]["online"])
        self.assertEqual(machines[master]["error"], "Describe failed")

    def test_saving_master_autosubscribes_its_state_streams(self):
        master = self.connected_profile("input-rap", "master")
        registry = self.isolated_registry()
        registry.upsert({"id": master, "motion_addr": master + ":50055"})
        payload, code = server._system0_save_payload(
            system0.DEFAULT_SYSTEM0_ID, master={"system0": master})
        self.assertEqual(code, 200)
        connection = registry.connections[master]
        self.assertEqual(connection["input_targets"],
                         [{"instance_id": "master_left", "capability": "state"},
                          {"instance_id": "master_right", "capability": "state"}])
        self.assertEqual(connection["input_rate_hz"], 20)
        # 可读从侧状态也可用作应用主端，角色名不能造成假缺口。
        broken = self.connected_profile("input-rap-2", "slave")
        registry.upsert({"id": broken, "motion_addr": broken + ":50055"})
        _, code = server._system0_save_payload(system0.DEFAULT_SYSTEM0_ID, master={"system0": broken})
        self.assertEqual(code, 200)
        self.assertEqual(registry.connections[broken]['input_targets'],
                         [{'instance_id': 'slave_left', 'capability': 'state'},
                          {'instance_id': 'slave_right', 'capability': 'state'}])
        self.assertEqual(registry.connections[broken]['input_rate_hz'], 20)
        # 换主端：旧主连接的订阅被清空，新主端自动订阅。
        other = self.connected_profile("input-rap-3", "master")
        registry.upsert({"id": other, "motion_addr": other + ":50055"})
        payload, code = server._system0_save_payload(
            system0.DEFAULT_SYSTEM0_ID, master={"system0": other})
        self.assertEqual(code, 200)
        self.assertEqual(payload["master"]["system0"], other)
        self.assertEqual(registry.connections[master]["input_targets"], [])
        self.assertEqual(registry.connections[other]["input_targets"][0]["instance_id"], "master_left")

    def test_probe_resolves_default_ports_and_reports_matches(self):
        description = probe_description()
        with mock.patch("rap_discovery.fetch_description",
                        return_value=(description, None)) as read:
            payload, code = server._system0_probe_payload({"address": "10.0.0.8"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["address"], "10.0.0.8:50055")
        self.assertEqual(payload["runtime_id"], "robot-runtime")
        read.assert_called_once_with(
            {"id": "probe", "motion_addr": "10.0.0.8:50055"}, timeout=3.0)
        self.assertTrue(payload["master_match"]["ok"])
        self.assertEqual(payload["master_match"]["rate_hz"], 20)
        self.assertTrue(payload["slave_match"]["ok"])
        # 主端没有 follow_trajectory 输出：跟随模式如实缺项。
        self.assertFalse(payload["master_follow_match"]["ok"])
        self.assertFalse(payload["gripper_supported"])
        capabilities = payload["capabilities"]
        self.assertEqual(len(capabilities), 8)
        self.assertEqual(capabilities[0]["instance_id"], "master_left")
        self.assertEqual(capabilities[0]["kind"], "state")
        self.assertEqual(capabilities[0]["max_rate_hz"], 30)

    def test_probe_uses_declared_arm_classes_and_sides_for_v3(self):
        from google.protobuf.json_format import MessageToDict, ParseDict
        from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3

        projected = probe_description()
        projected.protocol_version = "3"
        wire = MessageToDict(projected, preserving_proto_field_name=True)
        names = {"master_left": "m1", "master_right": "m2",
                 "slave_left": "f1", "slave_right": "f2"}
        wire["devices"] = []
        for legacy, instance_id in names.items():
            role, side = legacy.split("_")
            wire["devices"].append({"instance_id": instance_id, "type": "arm", "semantics": {
                "side": side, "class": "haptic" if role == "master" else "follower",
            }})
        for capability in wire["capabilities"]:
            capability["instance_id"] = names[capability["instance_id"]]
            if capability["capability"] == "follow_trajectory":
                capability["definition"]["semantics"]["target_groups"] = [["f1", "f2"]]
        native = ParseDict(wire, v3.Description())

        with mock.patch("rap_discovery.fetch_description", return_value=(projected, native)) as read:
            payload, code = server._system0_probe_payload({"address": "192.0.2.25"})

        self.assertEqual(code, 200)
        self.assertTrue(payload["master_match"]["ok"])
        self.assertTrue(payload["slave_match"]["ok"])
        self.assertEqual({item["instance_id"] for item in payload["master_match"]["state_targets"]}, {"m1", "m2"})
        self.assertEqual({item["instance_id"] for item in payload["slave_match"]["state_targets"]}, {"f1", "f2"})
        read.assert_called_once()

    def test_probe_falls_back_to_the_local_mock_port(self):
        tried = []

        def read(connection, timeout=3):
            tried.append(connection["motion_addr"])
            if connection["motion_addr"].endswith(":50055"):
                raise grpc_error("unreachable")
            return probe_description(), None

        with mock.patch("rap_discovery.fetch_description", side_effect=read):
            payload, code = server._system0_probe_payload({"address": "10.0.0.8"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["address"], "10.0.0.8:50054")
        self.assertEqual(tried, ["10.0.0.8:50055", "10.0.0.8:50054"])

    def test_probe_reports_both_candidate_ports_when_unreachable(self):
        with mock.patch("rap_discovery.fetch_description",
                        side_effect=grpc_error("down")):
            payload, code = server._system0_probe_payload({"address": "robot:9"})
        self.assertEqual(code, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("robot:9", payload["error"])
        self.assertIn("grpc_error", payload["error"])

    def test_probe_retries_transient_failure_once(self):
        deadline = status_error(grpc.StatusCode.DEADLINE_EXCEEDED, "deadline exceeded")
        with mock.patch("rap_discovery.fetch_description",
                        side_effect=[deadline, (probe_description(), None)]) as read:
            payload, code = server._system0_probe_payload({"address": "10.0.0.8:50055"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["runtime_id"], "robot-runtime")
        self.assertEqual(read.call_count, 2)

    def test_probe_timeout_is_reported_readably(self):
        deadline = status_error(grpc.StatusCode.DEADLINE_EXCEEDED, "deadline exceeded")
        with mock.patch("rap_discovery.fetch_description", side_effect=deadline) as read:
            payload, code = server._system0_probe_payload({"address": "10.0.0.8:50055"})
        self.assertEqual(code, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(read.call_count, 2)  # 瞬时失败重试一次
        self.assertIn("探测超时", payload["error"])
        self.assertIn("DEADLINE_EXCEEDED", payload["error"])
        self.assertIn("10.0.0.8:50055", payload["error"])

    def test_probe_unreachable_is_reported_readably(self):
        unavailable = status_error(grpc.StatusCode.UNAVAILABLE,
                                   "failed to connect to all addresses")
        with mock.patch("rap_discovery.fetch_description", side_effect=unavailable):
            payload, _ = server._system0_probe_payload({"address": "robot:9"})
        self.assertFalse(payload["ok"])
        self.assertIn("连接不可达", payload["error"])
        self.assertIn("UNAVAILABLE", payload["error"])
        self.assertIn("failed to connect", payload["error"])

    def test_probe_unimplemented_is_not_retried(self):
        unimplemented = status_error(grpc.StatusCode.UNIMPLEMENTED, "Method not found!")
        with mock.patch("rap_discovery.fetch_description", side_effect=unimplemented) as read:
            payload, _ = server._system0_probe_payload({"address": "robot:9"})
        self.assertFalse(payload["ok"])
        self.assertEqual(read.call_count, 1)  # 方法不存在重试也没用
        self.assertIn("不是 RAP 服务", payload["error"])
        self.assertIn("UNIMPLEMENTED", payload["error"])
        self.assertIn("Method not found!", payload["error"])

    def test_probe_protocol_error_is_reported_as_is(self):
        def read(connection, timeout=3):
            raise ValueError("unsupported RAP protocol: 2")
        with mock.patch("rap_discovery.fetch_description", side_effect=read):
            payload, _ = server._system0_probe_payload({"address": "robot:9"})
        self.assertFalse(payload["ok"])
        self.assertIn("unsupported RAP protocol: 2", payload["error"])

    def test_probe_stops_after_host_timeout(self):
        deadline = status_error(grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded")
        with mock.patch("rap_discovery.fetch_description", side_effect=deadline) as read:
            payload, _ = server._system0_probe_payload({"address": "10.0.0.8"})
        self.assertFalse(payload["ok"])
        self.assertEqual(read.call_count, 2)  # 只对 :50055 重试一次，不再等 :50054
        self.assertIn("10.0.0.8:50055", payload["error"])
        self.assertIn("跳过", payload["error"])
        self.assertNotIn("10.0.0.8:50054：", payload["error"])

    def test_probe_rejects_malformed_requests(self):
        for req in ({}, {"address": ""}, {"address": "a b"}, {"address": 5},
                    {"address": "x", "extra": 1}):
            with self.subTest(req=req):
                payload, code = server._system0_probe_payload(req)
                self.assertEqual(code, 400)
                self.assertFalse(payload["ok"])
        # 协议前缀与尾斜杠被规整后再探测。
        with mock.patch("rap_discovery.fetch_description",
                        return_value=(probe_description(), None)) as read:
            _, code = server._system0_probe_payload({"address": "rap://10.0.0.8/"})
        self.assertEqual(code, 200)
        self.assertEqual(read.call_args.args[0]["motion_addr"], "10.0.0.8:50055")

    def test_snapshot_execution_details_and_model_match_follow_selected_slave(self):
        key = self.connected_profile('native-g', 'slave')
        registry = self.isolated_registry()
        registry.upsert({'id': key, 'motion_addr': 'sim-g:19600'})
        server._system0['slave'] = {'system0': key}
        with mock.patch.object(server, '_system0_machine_snapshot', side_effect=lambda ident: {'ok': True, 'id': ident}), \
             mock.patch.object(server, '_system0_vla_options', side_effect=lambda ident: [{'id': ident}]), \
             mock.patch.object(server, '_system0_vla_backend', side_effect=lambda ident, *args, **kwargs: ident):
            payload = server._system0_snapshot()
        self.assertEqual(payload['selected'], system0.DEFAULT_SYSTEM0_ID)
        self.assertEqual(payload['execution'], key)
        self.assertEqual(payload['motion_addr'], 'sim-g:19600')
        self.assertEqual(payload['machine']['id'], key)
        self.assertEqual(payload['vla_backend'], key)
        self.assertEqual(payload['vla_compatible_ids'], [key])
        # /state, shared cache, /obs and recorder use the default resolver,
        # unlike the snapshot's explicitly supplied slave ID.
        self.assertEqual(server._system0_motion_addr(), 'sim-g:19600')
        self.assertEqual(server._system0_observation_key()[:2], (key, 'sim-g:19600'))
        self.assertEqual(payload['execution_profile']['id'], key)

    def test_explicitly_unbound_slave_does_not_fall_back_to_settings_machine(self):
        server._system0['slave'] = {'system0': None}
        self.assertEqual(server._system0_motion_addr(), '')
        self.assertEqual(server._system0_observation_key()[0], '')

    def test_http_route_forwards_both_device_sections(self):
        from routes.system_mixin import SystemMixin
        key = self.connected_profile()
        handler = mock.Mock()
        request = {"system0": system0.DEFAULT_SYSTEM0_ID,
                   "master": {"system0": key}, "slave": {"system0": None}}
        self.assertTrue(SystemMixin._post_system(handler, "/system0", request, False))
        self.assertEqual(handler._send.call_args.args[0], 200)
        saved = server._load_system0()
        self.assertEqual(saved["master"], {"system0": key})
        self.assertEqual(saved["slave"], {"system0": None})

    def test_http_route_forwards_probe_requests(self):
        from routes.system_mixin import SystemMixin
        handler = mock.Mock()
        handler._send.reset_mock()
        with mock.patch("rap_discovery.fetch_description",
                        return_value=(probe_description(), None)) as read:
            handled = SystemMixin._post_system(handler, "/system0/probe", {"address": "10.0.0.8"}, False)
        self.assertTrue(handled)
        self.assertEqual(handler._send.call_args.args[0], 200)
        self.assertTrue(handler._send.call_args.args[1]["ok"])
        read.assert_called_once_with({"id": "probe", "motion_addr": "10.0.0.8:50055"}, timeout=3.0)
        handled = SystemMixin._post_system(handler, "/system0/probe", {"address": 5}, False)
        self.assertTrue(handled)
        self.assertEqual(handler._send.call_args.args[0], 400)

    def test_fresh_install_defaults_gripper_reverse_off(self):
        missing = str(Path(self.tmpdir.name) / "not-created.json")
        with mock.patch.object(server, "SYSTEM0_PATH", missing), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_SYSTEM0", None)
            loaded = server._load_system0()
        self.assertEqual(loaded["system0"], system0.DEFAULT_SYSTEM0_ID)
        self.assertFalse(loaded["gripper_reverse"])
        self.assertEqual(loaded["scene_by_system0"], {})

    def test_save_persists_and_switch_back(self):
        payload, code = server._system0_save_payload("humanoid-full-body")
        self.assertEqual(code, 200)
        self.assertEqual(payload["selected"], "humanoid-full-body")
        on_disk = json.loads(Path(self.path).read_text())
        self.assertEqual(on_disk["system0"], "humanoid-full-body")
        self.assertIsNotNone(on_disk["updated_at"])
        self.assertFalse(on_disk["gripper_reverse"])

        payload, _ = server._system0_save_payload("dual-arm-master-slave")
        self.assertEqual(payload["selected"], "dual-arm-master-slave")

    def test_manaenv_selects_its_own_motion_endpoint(self):
        with mock.patch.object(server, "CEREBELLUM_MOTION_ADDR", "robot:50054"), \
                mock.patch.object(server, "CEREBELLUM_MANAENV_MOTION_ADDR",
                                  "manaenv:50057"):
            payload, code = server._system0_save_payload("manaenv")
            self.assertEqual(code, 200)
            self.assertEqual(payload["selected"], "manaenv")
            self.assertEqual(payload["motion_addr"], "manaenv:50057")
            self.assertEqual(server._system0_motion_addr(), "manaenv:50057")
            self.assertEqual(payload["selected_scene"], "sort_blocks")
            self.assertEqual(payload["scene_options"][0]["id"], "sort_blocks")

    def test_scene_selection_is_validated_and_persisted_per_simulator(self):
        payload, code = server._system0_save_payload(
            "manaenv", scene="sort_blocks")
        self.assertEqual(code, 200)
        self.assertEqual(payload["selected_scene"], "sort_blocks")
        saved = json.loads(Path(self.path).read_text())
        self.assertEqual(saved["scene_by_system0"], {
            "manaenv": "sort_blocks",
        })
        payload, _ = server._system0_save_payload("manaenv")
        self.assertEqual(payload["selected_scene"], "sort_blocks")

    def test_unknown_scene_rejected_without_changing_selection(self):
        payload, code = server._system0_save_payload(
            "manaenv", scene="no-such-scene")
        self.assertEqual(code, 400)
        self.assertIn("unknown scene", payload["error"])
        self.assertEqual(server._system0_selected_id(),
                         system0.DEFAULT_SYSTEM0_ID)

    def test_scene_change_rejected_while_run_lock_is_held(self):
        options = [
            {"id": "scene-a", "label": "A", "summary": "A"},
            {"id": "scene-b", "label": "B", "summary": "B"},
        ]
        with mock.patch.object(server, "_system0_scene_options",
                               return_value=options):
            server._run_lock.acquire()
            try:
                payload, code = server._system0_save_payload(
                    system0.DEFAULT_SYSTEM0_ID, scene="scene-b")
            finally:
                server._run_lock.release()
        self.assertEqual(code, 409)
        self.assertIn("busy", payload["error"])

    def test_media_stream_follows_selected_system0(self):
        with mock.patch.object(server, "CEREBELLUM_MEDIA_STREAM_BASE",
                               "http://robot:25938"), \
                mock.patch.object(server, "CEREBELLUM_MANAENV_MEDIA_STREAM_BASE",
                                  "http://manaenv:25938"):
            payload, _ = server._system0_save_payload("manaenv")
            self.assertEqual(payload["media_stream_base"],
                             "http://manaenv:25938")
            payload, _ = server._system0_save_payload("dual-arm-master-slave")
            self.assertEqual(payload["media_stream_base"],
                             "http://robot:25938")

    def test_switch_keeps_model_choice_without_routing_to_another_source(self):
        registry = {
            "default": "pi05-sim",
            "options": [
                {"id": "pi05-sim", "transport": "openpi-joint14", "system0_ids": ["manaenv"]},
                {"id": "wallx-robot",
                 "system0_ids": ["dual-arm-master-slave"]},
            ],
            "by_id": {},
        }
        registry["by_id"] = {item["id"]: item for item in registry["options"]}
        server._settings["vla_backend"] = "wallx-robot"
        settings_path = Path(settings_store.SETTINGS_PATH)
        before = settings_path.read_bytes() if settings_path.exists() else None
        with mock.patch.object(server, "_vla_backends", return_value=registry):
            payload, code = server._system0_save_payload("manaenv")
            self.assertEqual(code, 200)
            self.assertEqual(payload["vla_backend"], "")
            self.assertEqual(payload["vla_compatible_ids"], ["pi05-sim"])
            self.assertEqual(server._settings["vla_backend"], "wallx-robot")
            after = settings_path.read_bytes() if settings_path.exists() else None
            self.assertEqual(after, before)

            payload, code = server._system0_save_payload(
                "dual-arm-master-slave")
            self.assertEqual(code, 200)
            self.assertEqual(payload["vla_backend"], "wallx-robot")
            self.assertEqual(payload["vla_compatible_ids"], ["wallx-robot"])

    def test_generic_dual_arm_vla_is_not_offered_to_dexterous_hand(self):
        profile = {
            "descriptor": {
                "motion_contract": "cerebellum.motion.v1/shadow-hand-joint20",
            },
        }
        with mock.patch.dict(server.SYSTEM0_BY_ID, {"shadow": profile}):
            self.assertFalse(server._vla_supports_system0(
                {"id": "generic", "system0_ids": []}, "shadow"))

    def test_gripper_reverse_is_owned_and_persisted_by_system0(self):
        payload, code = server._system0_save_payload(
            "dual-arm-master-slave", True)
        self.assertEqual(code, 200)
        self.assertTrue(payload["gripper_reverse"])
        self.assertTrue(json.loads(Path(self.path).read_text())["gripper_reverse"])
        # Profile-only updates preserve the independent direction setting.
        payload, code = server._system0_save_payload("humanoid-full-body")
        self.assertEqual(code, 200)
        self.assertTrue(payload["gripper_reverse"])

    def test_gripper_reverse_rejects_non_boolean(self):
        payload, code = server._system0_save_payload(
            "dual-arm-master-slave", "true")
        self.assertEqual(code, 400)
        self.assertIn("boolean", payload["error"])

    def test_unknown_selection_rejected(self):
        payload, code = server._system0_save_payload("nope")
        self.assertEqual(code, 400)
        self.assertIn("options", payload)
        self.assertEqual(server._system0_selected_id(), system0.DEFAULT_SYSTEM0_ID)

    def test_switch_rejected_while_run_lock_is_held(self):
        server._run_lock.acquire()
        try:
            payload, code = server._system0_save_payload("manaenv")
        finally:
            server._run_lock.release()
        self.assertEqual(code, 409)
        self.assertIn("busy", payload["error"])
        self.assertEqual(server._system0_selected_id(), system0.DEFAULT_SYSTEM0_ID)


class SelftestPayloadTests(unittest.TestCase):
    def test_uses_selected_when_absent(self):
        with mock.patch.object(server, "_system0_selected_id",
                               return_value="dual-arm-master-slave"), \
             mock.patch.object(server, "_system0_deps", return_value=healthy_deps()):
            payload, code = server._system0_selftest_payload(None)
        self.assertEqual(code, 200)
        self.assertEqual(payload["profile"]["id"], "dual-arm-master-slave")
        self.assertEqual(payload["overall"], "pass")

    def test_unknown_id_400(self):
        payload, code = server._system0_selftest_payload("nope")
        self.assertEqual(code, 400)
        self.assertIn("options", payload)

    def test_snapshot_carries_system0(self):
        with mock.patch.object(server, "_system0_selected_id",
                               return_value="dual-arm-master-slave"):
            snap = server._snapshot()
        self.assertEqual(snap["system0"], "dual-arm-master-slave")


if __name__ == "__main__":
    unittest.main()


def test_refresh_targets_selected_slave_without_promoting_input(monkeypatch):
    from domains import system0 as domain
    from types import SimpleNamespace
    import threading
    record = {'system0': 'desktop', 'master': {'system0': None}, 'slave': {'system0': 'native-g'}}
    discovered = []
    host = SimpleNamespace(_system0=record, _system0_selected_id=lambda: 'desktop',
        SYSTEM0_LOCK=threading.RLock(),
        SYSTEM0_REGISTRY=SimpleNamespace(connections={'native-g': {'motion_addr': 'sim:19600'}}),
        _run_lock=threading.Lock(), _active={}, _teleop_state={}, grpc=grpc,
        _discover_system0=lambda key: discovered.append(key),
        _invalidate_system0_observations=lambda: None,
        _system0_snapshot=lambda: {'selected': 'desktop', 'execution': 'native-g'})
    monkeypatch.setattr(domain, '_srv', lambda: host)
    payload, code = domain._system0_refresh_payload({})
    assert code == 200 and payload['refreshed'] == 'native-g'
    assert discovered == ['native-g'] and record['system0'] == 'desktop'
    host._run_lock.acquire()
    try:
        assert domain._system0_refresh_payload({})[1] == 409
        assert discovered == ['native-g']
    finally:
        host._run_lock.release()


def test_input_transport_kind_does_not_remove_declared_execution_surface():
    from system0_devices import execution_supported
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor
    assert execution_supported({'kind': 'input', 'descriptor': neutral_descriptor()})
    assert not execution_supported({'kind': 'input', 'descriptor': {'rap_capabilities': []}})

import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_sources.system0_registry import (
    CONTRACT, JOINT14_CONTRACT, MOTION_SERVICE, Registry,
    SHADOW20_CONTRACT, WUJI20_CONTRACT, fetch_descriptor, validate_descriptor,
)
import grpc


def descriptor(key="custom-robot"):
    return {"schema_version": 1, "id": key, "kind": "simulation",
            "motion_contract": CONTRACT,
            "interfaces": ["Health", "GetState", "GetObs", "ExecuteActionChunk", "SafeStop", "Reset"],
            "capabilities": {"reset_before_run": True}, "execution": {},
            "cameras": [{"id": name} for name in ("camera_front", "camera_left", "camera_right")],
            "scene_switch_mode": "fixed", "scenes": []}


def hand_descriptor(contract, key="hand"):
    value = descriptor(key)
    value["motion_contract"] = contract
    value["actuators"] = ["right_hand"]
    value["action"] = {
        "dimensions": 20,
        "angle_unit": "rad",
        "layout": "right_hand_joint20",
        "space": "joint_position_normalized",
        "range": [-1, 1],
        "joint_names": [f"joint_{index}" for index in range(20)],
    }
    value["state"] = {
        "position_unit": "m",
        "pose_format": "xyz_xyzw",
        "hand_slot": "right",
        "joint_layout": (
            "right_hand_joint24" if contract == SHADOW20_CONTRACT
            else "right_hand_joint20"
        ),
        "joint_count": 24 if contract == SHADOW20_CONTRACT else 20,
    }
    return value


class RegistryTests(unittest.TestCase):
    def test_platform_features_do_not_require_remote_replay_or_rewrite_descriptor(self):
        value = descriptor()
        # RAP exposes teleop through the capability map, not the old motion
        # Teleoperation RPC; platform replay must not depend on that RPC.
        value["capabilities"]["teleop_available"] = True
        value["capabilities"]["takeover_replay_available"] = False
        value["action"] = {"layout": "left_xyz_rpy_gripper,right_xyz_rpy_gripper"}
        profile = self.registry().resolve("custom-robot", {}, lambda c: value)
        self.assertEqual(profile["platform_features"], {"recording": True, "takeover_replay": True})
        self.assertFalse(profile["descriptor"]["capabilities"]["takeover_replay_available"])
        self.assertNotIn("StartReplayControl", profile["descriptor"]["interfaces"])

    def test_platform_recording_requires_only_read_only_observation_contract(self):
        value = descriptor()
        value["interfaces"] += ["StartRecord", "StopRecord", "GetRecordStatus"]
        self.assertTrue(self.registry().resolve("custom-robot", {}, lambda c: value)["recording_available"])

    def registry(self, extra=None):
        r = Registry()
        r.connections = {"custom-robot": {"id": "custom-robot", "motion_addr": "localhost:1", **(extra or {})}}
        return r

    def test_single_front_camera_is_a_valid_execution_contract(self):
        value = descriptor()
        value["cameras"] = [{"id": "camera_front", "label": "head", "role": "head"}]
        profile = self.registry().resolve("custom-robot", {}, lambda c: value)
        self.assertEqual([camera["id"] for camera in profile["descriptor"]["cameras"]],
                         ["camera_front"])

    def test_camera_contract_requires_front_and_rejects_unknown_slots(self):
        value = descriptor()
        value["cameras"] = [{"id": "camera_left"}]
        with self.assertRaises(ValueError):
            self.registry().resolve("custom-robot", {}, lambda c: value)
        value["cameras"] = []
        with self.assertRaises(ValueError):
            self.registry().resolve("custom-robot", {}, lambda c: value)

    def test_new_id_requires_no_platform_profile(self):
        profile = self.registry().resolve("custom-robot", {}, lambda c: descriptor())
        self.assertEqual(profile["descriptor_source"], "adapter")
        self.assertTrue(profile["reset_before_run"])
        self.assertFalse(profile["teleop_available"])
        self.assertEqual(profile["max_action_interpolation"], 0)

    def test_rejects_non_standard_motion_service(self):
        value = descriptor()
        value["rpc_service"] = "robocontrol.rpc.v1.RobocontrolService"
        with self.assertRaisesRegex(ValueError, "standard System0 motion service"):
            validate_descriptor(value, "custom-robot")
        value["rpc_service"] = MOTION_SERVICE
        self.assertEqual(validate_descriptor(value, "custom-robot")["rpc_service"], MOTION_SERVICE)

    def test_joint14_contract_requires_joint_action_semantics(self):
        value = descriptor("robodojo")
        value["motion_contract"] = JOINT14_CONTRACT
        value["execution"] = {"reset_timeout_s": 180}
        value["action"] = {
            "dimensions": 14,
            "angle_unit": "rad",
            "gripper_range": [0, 1],
            "layout": "left_joint6_gripper,right_joint6_gripper",
            "space": "joint_position",
        }
        value["state"] = {
            "position_unit": "m",
            "pose_format": "xyz_xyzw",
            "joint_layout": "left_joint6_gripper,right_joint6_gripper",
        }
        self.assertEqual(
            validate_descriptor(value, "robodojo")["motion_contract"],
            JOINT14_CONTRACT,
        )
        profile = self.registry().resolve(
            "custom-robot", {}, lambda connection: {**value, "id": "custom-robot"}
        )
        self.assertEqual(profile["reset_timeout_s"], 180)
        value["action"]["layout"] = "left_xyz_rpy_gripper,right_xyz_rpy_gripper"
        with self.assertRaisesRegex(ValueError, "action layout"):
            validate_descriptor(value, "robodojo")

    def test_dexterous_hand_contracts_are_explicit_and_strict(self):
        for contract in (SHADOW20_CONTRACT, WUJI20_CONTRACT):
            with self.subTest(contract=contract):
                value = hand_descriptor(contract)
                self.assertEqual(validate_descriptor(value, "hand")["motion_contract"], contract)

                duplicate = copy.deepcopy(value)
                duplicate["action"]["joint_names"][-1] = duplicate["action"]["joint_names"][0]
                with self.assertRaisesRegex(ValueError, "20 ordered, unique"):
                    validate_descriptor(duplicate, "hand")

                wrong_range = copy.deepcopy(value)
                wrong_range["action"]["range"] = [0, 1]
                with self.assertRaisesRegex(ValueError, "normalized"):
                    validate_descriptor(wrong_range, "hand")

                wrong_state = copy.deepcopy(value)
                wrong_state["state"]["joint_count"] = 7
                with self.assertRaisesRegex(ValueError, "state must declare"):
                    validate_descriptor(wrong_state, "hand")

    def test_gripper_range_is_adapter_declared(self):
        value = descriptor()
        value["action"] = {"gripper_range": [-0.1, 4.0], "gripper_unit": "rad"}
        value["state"] = {"gripper_range": [-0.1, 4.1], "gripper_unit": "rad"}
        validated = validate_descriptor(value, "custom-robot")
        self.assertEqual(validated["action"]["gripper_range"], [-0.1, 4.0])
        for invalid in ([0], [1, 0], [0, float("nan")], [False, 1]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_descriptor({**value, "action": {"gripper_range": invalid}}, "custom-robot")
        with self.assertRaisesRegex(ValueError, "bounded feedback overshoot"):
            validate_descriptor({**value, "state": {"gripper_range": [-1, 5],
                                                      "gripper_unit": "rad"}}, "custom-robot")

    def test_invalid_descriptors_fail_closed(self):
        variants = [{"id": "wrong"}, {"schema_version": 2}, {"schema_version": True}, {"motion_contract": "arbitrary"},
                    {"execution": []}, {"media": []}, {"state": []}, {"action": []},
                    {"media": {"stream_base": "javascript:bad"}}, {"action": {"dimensions": 20}},
                    {"state": {"position_unit": "mm"}}, {"cameras": [{"id": {}}]},
                    {"interfaces": ["Health"]}, { "capabilities": {"hand_eye_available": True}},
                    {"capabilities": {"reset_before_run": "false"}}, {"kind": "dual_arm"},
                    {"execution": {"max_action_interpolation": -1}},
                    {"execution": {"max_action_interpolation": float("nan")}},
                    {"execution": {"max_action_interpolation": 21}},
                    {"execution": {"max_action_interpolation": True}},
                    {"execution": {"reset_timeout_s": 0}},
                    {"execution": {"reset_timeout_s": 301}},
                    {"execution": {"reset_timeout_s": True}},
                    {"cameras": []}, {"scene_switch_mode": "hot"},
                    {"scenes": [{"id": "one"}, {"id": "two"}]}]
        for override in variants:
            with self.subTest(override=override), self.assertRaises(ValueError):
                validate_descriptor({**descriptor(), **override}, "custom-robot")

    def test_unimplemented_never_allows_legacy(self):
        class Error(grpc.RpcError):
            def __init__(self, code): self.status = code
            def code(self): return self.status
        legacy = {"desktop": {"id": "desktop", "teleop_available": True}}
        for code in (grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.PERMISSION_DENIED):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.registry({"legacy_profile": "desktop"}).resolve("custom-robot", legacy, mock.Mock(side_effect=Error(code)))
        error = Error(grpc.StatusCode.UNIMPLEMENTED)
        with self.assertRaises(ValueError):
            self.registry().resolve("custom-robot", legacy, mock.Mock(side_effect=error))
        with self.assertRaises(ValueError):
            self.registry({"legacy_profile": "desktop"}).resolve("custom-robot", legacy, mock.Mock(side_effect=error))

    def test_connection_file_validation(self):
        for entry in ({"id": "x"}, {"id": "x", "motion_addr": "host:1", "capabilities": {}},
                      {"id": "x", "motion_addr": "host:1", "token_env": "SECRET"}):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "connections.json"
                path.write_text(json.dumps({"schema_version": 1, "connections": [entry]}))
                with self.assertRaises(ValueError): Registry(path)

    def test_real_grpc_describe_roundtrip(self):
        from cerebellum.platform.tests.test_rap_discovery import description
        from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
        class State(rpc.StateServicer):
            def Describe(self, request, context): return description()
        service = grpc.server(ThreadPoolExecutor(max_workers=2))
        rpc.add_StateServicer_to_server(State(), service)
        port = service.add_insecure_port("127.0.0.1:0"); service.start()
        try:
            result = fetch_descriptor({"id": "custom-robot", "motion_addr": f"127.0.0.1:{port}"})
            self.assertEqual(validate_descriptor(result, "custom-robot")["id"], "custom-robot")
        finally: service.stop(0).wait()


class ActivationTests(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server
        self.registry = RegistryTests().registry()
        self.old = {"id": "custom-robot", "descriptor_source": "old"}
        values = {"SYSTEM0_REGISTRY": self.registry, "SYSTEM0_BY_ID": {"custom-robot": self.old},
                  "_run_lock": threading.Lock(), "_active": {}, "_teleop_state": {}}
        for name, value in values.items():
            patch = mock.patch.object(server, name, value); patch.start(); self.addCleanup(patch.stop)

    def test_discovery_failure_preserves_profile_and_selection(self):
        with mock.patch.object(self.server, "_discover_system0", side_effect=ValueError("bad schema")):
            _, status = self.server._system0_save_payload("custom-robot")
        self.assertEqual(status, 503)
        self.assertIs(self.server.SYSTEM0_BY_ID["custom-robot"], self.old)
        self.assertFalse(self.server._run_lock.locked())

    def test_busy_activation_does_not_discover(self):
        with self.server._run_lock, mock.patch.object(self.server, "_discover_system0") as discover:
            self.assertEqual(self.server._system0_save_payload("custom-robot")[1], 409)
            discover.assert_not_called()

    def test_success_uses_health_and_guarded_persistence(self):
        with mock.patch.object(self.server, "_discover_system0"), mock.patch.object(self.server, "_system0_deps", return_value={"health": lambda: {"healthy": True, "robot_ready": True}}), mock.patch.object(self.server, "_system0_save_legacy_payload", return_value=({"ok": True}, 200)) as save:
            self.assertEqual(self.server._system0_save_payload("custom-robot")[1], 200)
            save.assert_called_once_with("custom-robot", None, None, _guard_held=True)


class DefaultDiscoveryTests(unittest.TestCase):
    def test_fresh_start_and_explicit_empty_registry_leave_rap_unbound(self):
        import os
        import subprocess

        for address in ("", "127.0.0.1:50055"):
            with self.subTest(address=address), tempfile.TemporaryDirectory() as directory:
                env = {**os.environ, "CEREBELLUM_SYSTEM0_LEGACY": "0",
                       "CEREBELLUM_DATA_ROOT": directory, "CEREBELLUM_SYSTEM0_PATH": directory + "/selection.json",
                       "CEREBELLUM_SYSTEM0_REGISTRY": "", "CEREBELLUM_CONFIG_TEMPLATE": "",
                       "CEREBELLUM_DEVICE_PROVIDERS_DIR": "",
                       "CEREBELLUM_MOTION_ADDR": address}
                if address:
                    path = Path(directory) / "system0-connections.json"
                    path.write_text('{"schema_version":1,"connections":[]}')
                    env["CEREBELLUM_SYSTEM0_REGISTRY"] = str(path)
                env["PYTHONPATH"] = os.pathsep.join(filter(None, (
                    str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH"))))
                code = '''
import server
snapshot = server._system0_snapshot()
assert snapshot["machines"] == []
assert not snapshot["execution"] and snapshot["execution_profile"] is None
assert not snapshot["motion_addr"] and not snapshot["camera_streams"]
assert snapshot["master"]["system0"] is None and snapshot["slave"]["system0"] is None
'''
                result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_default_mode_uses_adapter_and_no_vendor_modules(self):
        import os
        import subprocess
        from cerebellum.platform.tests.test_rap_discovery import description
        from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
        class State(rpc.StateServicer):
            def Describe(self, request, context): return description()
        service = grpc.server(ThreadPoolExecutor(max_workers=2))
        rpc.add_StateServicer_to_server(State(), service)
        port = service.add_insecure_port('127.0.0.1:0'); service.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                env = {**os.environ, 'CEREBELLUM_SYSTEM0_LEGACY':'0', 'CEREBELLUM_SYSTEM0_REGISTRY':'',
                       'CEREBELLUM_SYSTEM0':'novel-adapter', 'CEREBELLUM_MOTION_ADDR':f'127.0.0.1:{port}',
                       'CEREBELLUM_SYSTEM0_PATH':directory+'/selection.json'}
                env['PYTHONPATH'] = os.pathsep.join(filter(None, (
                    str(Path(__file__).resolve().parents[1]), env.get('PYTHONPATH'))))
                code = '''import json, sys, server
snapshot = server._system0_snapshot()
assert snapshot['selected_profile']['descriptor_source'] == 'adapter', snapshot
assert [p['id'] for p in snapshot['options']] == ['novel-adapter']
assert not any(n in sys.modules for n in ('rclpy','x2robot_msgs','robocontrol'))
print('discovery without vendor modules OK')'''
                result = subprocess.run([sys.executable,'-c',code], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        finally: service.stop(0).wait()


class StartupCapabilityTests(unittest.TestCase):
    def test_startup_has_no_legacy_follow_rpc(self):
        import server
        self.assertFalse(hasattr(server, "_motion_set_master_follow"))
        self.assertFalse(hasattr(server, "_sync_master_follow_from_settings"))

class SceneSwitchTests(unittest.TestCase):
    def test_dynamic_scene_requires_contract(self):
        value = descriptor()
        value.update(scene_switch_mode='restart', scenes=[{'id':'a'},{'id':'b'}], selected_scene='a')
        with self.assertRaisesRegex(ValueError, 'SelectScene'):
            validate_descriptor(value, 'custom-robot')
        value['interfaces'] += ['SelectScene', 'Status']
        self.assertEqual(validate_descriptor(value, 'custom-robot')['selected_scene'], 'a')
        value['selected_scene'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'selected_scene'):
            validate_descriptor(value, 'custom-robot')

    def test_switch_invokes_adapter_and_does_not_require_ready_during_retry(self):
        import server
        from domains import system0 as domain
        from scene_operations import SceneChanges
        profile = {'id': 'custom-robot', 'scene_switch_mode':'restart', 'scenes':[{'id':'a'}, {'id':'b'}], 'descriptor':{}}
        registry = RegistryTests().registry()
        changes = SceneChanges()
        entered, finish = threading.Event(), threading.Event()
        def adapter(machine, method, payload=None):
            if method == 'SelectScene':
                return {'ok': True, 'scene_state': 'loading'}
            entered.set()
            assert finish.wait(3)
            return {'ok': True, 'scene_state': 'ready', 'current_scene': 'b'}
        patches = {'SYSTEM0_REGISTRY': registry, 'SYSTEM0_BY_ID':{'custom-robot':profile},
                   '_run_lock':threading.Lock(), '_active':{}, '_teleop_state':{},
                   '_system0':{'system0':'custom-robot', 'scene_by_system0':{}},
                   '_discover_system0':mock.Mock(), '_system0_snapshot':mock.Mock(return_value={'ok':True}),
                   '_invalidate_system0_observations':mock.Mock()}
        with mock.patch.multiple(server, **patches), \
             mock.patch.object(server, '_scene_changes_controller', changes, create=True), \
             mock.patch.object(domain, '_adapter_scene_call', side_effect=adapter) as call:
            self.assertEqual(server._system0_save_payload('custom-robot', scene='b')[1], 202)
            self.assertTrue(entered.wait(2))
            self.assertTrue(server._run_lock.locked())
            self.assertNotIn('selected_scene', profile['descriptor'])
            finish.set()
            self.assertTrue(server._run_lock.acquire(timeout=2))
            server._run_lock.release()
            self.assertEqual(call.call_args_list, [mock.call('custom-robot', 'SelectScene', {'scene':'b'}),
                                                   mock.call('custom-robot', 'Status')])
            self.assertEqual(changes.status('custom-robot')['scene_state'], 'ready')
            self.assertEqual(profile['descriptor']['selected_scene'], 'b')
            call.reset_mock()
            self.assertEqual(server._system0_save_payload('custom-robot', scene='unknown')[1], 400)
            call.assert_not_called()
            call.side_effect = None
            call.return_value = {'ok':False, 'error':'busy'}
            self.assertEqual(server._system0_save_payload('custom-robot', scene='a')[1], 202)
            self.assertTrue(server._run_lock.acquire(timeout=2))
            server._run_lock.release()
            self.assertEqual(changes.status('custom-robot')['scene_state'], 'failed')
            self.assertEqual(profile['descriptor']['selected_scene'], 'b')

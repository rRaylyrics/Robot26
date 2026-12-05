"""Real localhost gRPC contract test with an explicitly in-memory robot.

No model transport or ROS node is constructed. The random loopback port can
never address the robot's configured motion/SDK services.
"""

from concurrent import futures
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import grpc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "motion"))
sys.path.insert(0, str(ROOT / "robot" / "src"))
import motion_pb2_grpc
from backend import MockBackend
from controller import ActionController, SafetyConfig
from cerebellum_robot.robot_rpc import RobotRpc


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


motion_server = load_module("rtc_test_motion_server", ROOT / "motion" / "server.py")
rtc_client = load_module("rtc_test_platform_client", ROOT / "platform" / "rtc_stream.py")


def prediction():
    return [[i * 0.00005, 0, 0, 0, 0, 0, 1] * 2 for i in range(49)]


def validated_result(pred, *, context=None, delay=0):
    guided = bool(context)
    return {
        "action_pred": pred, "rtc_stream_context": context or {},
        "rtc_sent": guided, "rtc_mode": "training_time", "rtc_inference_delay": delay,
        "rtc_validation": {
            "checked": True, "ok": True, "protocol": "cb_rtc_v1",
            "effective_delay": delay, "prefix_rows": delay + 1 if guided else 0,
            "source_phase_ns": 0, "valid_rows": len(pred) - 1,
        },
    }


@unittest.skip("legacy motion gRPC contract; the RAP-native RTC path is covered "
               "by RapTransport against RAP ExecuteAction chunks")
class RtcGrpcContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = MockBackend(left_gripper=1, right_gripper=1)
        config = SafetyConfig(
            log_path=str(Path(self.temp.name) / "actions.jsonl"),
            replay_root=str(Path(self.temp.name) / "replay"),
            endpoint_hold_timeout_s=0.03, endpoint_hold_stable_samples=1,
            hold_duration_s=0.005,
        )
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}):
            self.controller = ActionController(self.backend, config)
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        motion_pb2_grpc.add_CerebellumMotionServicer_to_server(
            motion_server.CerebellumMotionServicer(self.controller, recorder=None), self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        self.assertGreater(port, 0)
        self.server.start()
        self.rpc = RobotRpc(f"127.0.0.1:{port}", motion_timeout_s=3, vla_uri="")
        self.rpc.wait_ready(2)
        self.log = mock.Mock()
        self.session = rtc_client.ContinuousRtcSession(
            self.rpc, self.log, trigger_steps=2, max_delay=8)
        metadata = {"cb_rtc": {
            "version": 1, "enabled": True, "r_repr": "master", "pin": "row",
            "execution_requires": "dense_rtc_v1", "training_d_includes_row_zero": True,
            "mode": "training_time", "action_dt_s": 0.01,
        }}
        self.session.configure({"metadata": metadata}, control_dt_s=0.005, interpolation=2)

    def tearDown(self):
        self.session.close()
        self.rpc.close()
        self.server.stop(0).wait(2)
        self.controller.close()
        self.temp.cleanup()

    def test_two_chunks_use_real_ack_wire_and_finish_with_one_final_settle(self):
        pred = prediction()
        with mock.patch.object(self.controller, "_hold_endpoint_until_reached",
                               wraps=self.controller._hold_endpoint_until_reached) as hold:
            first = self.session.submit_and_wait(validated_result(pred), "offline bread")
            session_id = self.session._session_id
            spec = self.session.request_spec(observation_timestamp_unix_ms=int(time.time()*1000))
            self.assertTrue(spec["use_rtc"])
            self.assertEqual(spec["rtc"]["mode"], "training_time")
            shift = spec["rtc"]["s_model"]
            following = pred[shift:] + [pred[-1]] * shift
            second = self.session.submit_and_wait(validated_result(
                following, context=spec["stream"], delay=spec["rtc"]["inference_delay"]),
                "offline bread")
            self.assertNotEqual(first["request_id"], second["request_id"])
            self.assertGreater(second["published_steps"], first["published_steps"])
            self.assertEqual(hold.call_count, 0)
            self.session.stop("test_complete", drain=True)
            self.assertEqual(hold.call_count, 1)
        state = self.rpc.get_rtc_state(session_id)
        self.assertFalse(state["active"])
        self.assertEqual(state["remaining_steps"], 0)
        self.assertGreater(state["published_steps"], second["published_steps"])
        self.assertFalse(self.backend.control_active)

    def test_monitor_cancels_queue_through_rpc_without_waiting_for_model(self):
        stop = threading.Event()
        self.session.watch_preemption(lambda: "operator_stop" if stop.is_set() else "")
        self.session.submit_and_wait(validated_result(prediction()), "offline cancel")
        session_id = self.session._session_id
        stop.set()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            state = self.rpc.get_rtc_state(session_id)
            if not state["active"]:
                break
            time.sleep(0.005)
        self.assertFalse(state["active"])
        count = self.backend.arm_command_count
        time.sleep(0.03)
        self.assertEqual(self.backend.arm_command_count, count)
        self.assertLess(state["published_steps"], 96)

    def test_unknown_finish_tombstone_survives_wire_roundtrip(self):
        stopped = self.rpc.finish_rtc_stream("cancelled-before-submit")
        self.assertFalse(stopped["active"])
        ack = self.rpc.submit_rtc_chunk(
            prediction()[1:], session_id="cancelled-before-submit", request_id="late",
            instruction="offline", anchor=prediction()[0], control_dt_s=0.005,
            interpolation=2, first_chunk=True)
        self.assertFalse(ack["ok"])
        self.assertIn("closed", ack["error"])
        self.assertEqual(self.backend.arm_command_count, 0)


if __name__ == "__main__":
    unittest.main()

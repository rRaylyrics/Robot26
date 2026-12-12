"""Offline only. Load the actual Bridge against fake vendor modules and a temporary journal."""
import base64
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from server import ex001_mcp as api
from server import sampler


def fake_bridge():
    spec = importlib.util.spec_from_file_location("tested_bridge",
        Path(__file__).resolve().parents[1] / "bridge/ex001_bridge.py")
    module = importlib.util.module_from_spec(spec)
    sdk = NS(GripperPosition=NS, ManipulatorControlMode=NS(MANIPULATOR_END_POSE=1),
             ManipulatorControlModeParam=NS, RobotModeParam=NS, RobotWorkMode=NS)
    guard = NS(exclusive=nullcontext, record=lambda lock: {"owner": "SDK"},
               current_owner=lambda: "SDK")
    with patch.dict(sys.modules, {"handoff": guard, "x2robot": NS(), "x2robot.sdk": sdk,
                                  "x2robot.geometry_msgs": NS(Point=NS, Pose=NS, Quaternion=NS)}):
        spec.loader.exec_module(module)
    return module


class Arm:
    def __init__(self, side, log):
        self.side, self.log = side, log
        self.pose = NS(position=NS(x=0., y=0., z=0.), orientation=NS(x=0., y=0., z=0., w=1.))
        self.started = threading.Event()
        self.accept = True

    def get_end_pose(self):
        stamp = time.time_ns()
        return NS(pose=self.pose, header=NS(frame_id=self.side,
            stamp=NS(sec=stamp//10**9, nanosec=stamp%10**9)))

    def set_end_pose(self, pose):
        self.log.append((self.side, pose.position.z, time.monotonic()))
        self.pose = pose
        self.started.set()
        return NS(is_success=self.accept)


class Motion(unittest.TestCase):
    def setUp(self):
        self.m = fake_bridge()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m.STATE_DIR = tmp.name
        self.b = self.m.Bridge("fake")
        self.log = []
        self.left = Arm("left", self.log)
        self.right = Arm("right", self.log)
        self.grip = NS(get_position=lambda: NS(position=.2),
                       set_position=Mock(return_value=NS(is_success=True)))
        self.b.robot = NS(left_arm=self.left, right_arm=self.right,
            left_gripper=self.grip, right_gripper=self.grip,
            robot_control=NS(get_manipulator_control_mode=lambda: NS(mode=1)))
        self.b.task_status = Mock(return_value={"type": 5, "status": 3})
        self.mid = "a"*32
        self.step = {"left": {"delta": [0, 0, .01]}, "speed_m_s": .03}
        self.args = {"motion_id": self.mid, "steps": [self.step, {"gripper": "left", "position": .2}]}
        for channel in (api._read_bridge, api._motion_bridge, api._interrupt):
            mock = patch.object(channel, "call", side_effect=lambda cmd, args, timeout: self.b.dispatch(cmd, args))
            mock.start()
            self.addCleanup(mock.stop)

    def test_dual_speed_and_post_frame(self):
        packet = {"meta": {"camera_order": ["head"]}, "jpeg": {"head": base64.b64encode(b"img").decode()}}
        with patch.object(api._observer, "observe", return_value=packet) as observe:
            result = api.ex001_move_both(self.step["left"], {"delta": [0, 0, -.005]}, .03)
        observe.assert_called_once_with(("head",), fresh=True)
        self.assertEqual(result.structured_content["motion"]["state"], "COMPLETED")
        self.assertEqual(result.content[-1].type, "image")
        self.assertEqual(len(self.log), 2*(50+8))
        for a, b in zip(self.log[::2], self.log[1::2]):
            self.assertEqual((a[0], b[0]), ("left", "right"))
            self.assertAlmostEqual(a[1], -2*b[1])
        self.assertEqual(self.b.task_status.call_count, 1)

    def test_relative_one_rpc_and_speed(self):
        result = api.ex001_move_relative("left", dz=.004, speed_m_s=.01)
        self.assertEqual(api._motion_bridge.call.call_count, 1)
        api._read_bridge.call.assert_not_called()
        self.assertAlmostEqual(result["final"]["position"][2], .004)
        self.assertGreaterEqual(len(self.log), 68)
        self.assertEqual(result["speed_m_s"], .01)
        self.assertGreater(self.b.plan(self.b._arm_state("left"), {"delta": [0,0,.1]}, .01)[1], 5)

    def test_cancel_while_reading_and_reject_other_writes(self):
        out = []
        thread = threading.Thread(target=lambda: out.append(api.ex001_motion_sequence(
            self.args["steps"], "", self.mid)))
        thread.start()
        try:
            self.assertTrue(self.left.started.wait(1))
            self.assertEqual(api.ex001_motion_status()["state"], "RUNNING")
            self.assertTrue(api.ex001_state()["control"])
            with self.assertRaises(RuntimeError):
                api.ex001_set_gripper("left", .1)
            with patch.object(api._vla, "start") as start, self.assertRaises(RuntimeError):
                api.ex001_vla_start("offline blocked")
            start.assert_not_called()
            with self.assertRaises(self.m.BridgeError):
                self.b.dispatch("hold", {"motion_id": "b"*32})
            with self.assertRaises(self.m.BridgeError):
                api.ex001_motion_cancel("b"*32)
            self.assertTrue(api.ex001_motion_cancel(self.mid)["cancel_requested"])
        finally:
            thread.join(2)
        self.assertEqual(out[0].structured_content["state"], "CANCELLED")
        self.assertLess(len(self.log), 50)
        self.grip.set_position.assert_not_called()

    def test_disconnected_and_duplicate_after_restart(self):
        result = self.b.dispatch("motion_sequence", self.args, lambda: len(self.log) >= 2)
        self.assertEqual(result["state"], "CANCELLED")
        restarted = self.m.Bridge("fake")
        self.assertEqual(restarted.motion_status(self.mid)["state"], "CANCELLED")
        with self.assertRaisesRegex(self.m.BridgeError, "motion_status"):
            restarted.dispatch("motion_sequence", self.args)
        self.assertEqual(len(self.log), 2)

    def test_rejection_aborts_batch(self):
        self.left.accept = False
        result = self.b.dispatch("motion_sequence", self.args)
        self.assertEqual(result["error"]["code"], "sdk_rejected")
        self.assertEqual(len(self.log), 1)
        self.grip.set_position.assert_not_called()

    def test_invalid_later_step_never_starts(self):
        for invalid in ({"right": {"delta": [0,0,.4]}}, {"left": {"position": [0,0,float("nan")]}},
                        {"gripper":"right","position":-1}, dict(self.step, speed_m_s=.08)):
            self.args["motion_id"] = api.uuid.uuid4().hex
            self.args["steps"][-1] = invalid
            response = json.loads(self.m.handle_line(self.b,
                json.dumps({"cmd":"motion_sequence", "args":self.args})))
            self.assertTrue(not response["ok"] or response["result"]["state"] == "FAILED")
        self.assertFalse(self.log)

    def test_batch_and_observe_failure(self):
        with patch.object(api._observer, "observe", side_effect=TimeoutError):
            r = api.ex001_motion_sequence(self.args["steps"], motion_id=self.mid).structured_content
        self.assertIn("observation_error", r)
        self.assertEqual(r["completed"], 2)
        self.assertEqual(api._motion_bridge.call.call_count, 1)
        self.assertEqual(self.b.task_status.call_count, 1)
        self.grip.set_position.assert_called_once()
        with self.assertRaises(self.m.BridgeError):
            self.b.dispatch("motion_sequence", self.args)
        self.grip.set_position.assert_called_once()

    def test_owner_and_session(self):
        for rec in ({"owner":"VLA"}, {"owner":"STOPPED"}, {"owner":"FAULT"},
                    {"owner":"SDK", "session_id":"other"}):
            self.m.handoff.record = lambda lock: rec
            with self.assertRaises(self.m.BridgeError):
                self.b.dispatch("motion_sequence", self.args)
        self.assertFalse(self.log)

    def test_no_write_retry_after_lost_reply(self):
        rpc = api.Bridge()
        file = rpc._file = Mock()
        rpc._chan = Mock()
        rpc._motion_protocol = 1
        file.readline.return_value = b""
        with patch.object(rpc, "_open", side_effect=AssertionError("unexpected connection")):
            with self.assertRaises(OSError):
                rpc.call("motion_sequence", self.args)
        file.write.assert_called_once()

    def test_cold_recovery_requires_exact_stop_and_idle(self):
        self.m.handoff.record = lambda lock: {"owner":"STOPPED", "session_id":"previous"}
        for sid in (None, "other"):
            with self.assertRaisesRegex(self.m.BridgeError, "matching stopped"):
                self.b.dispatch("prepare_handoff", {"stopped_session_id":sid})
        with self.assertRaisesRegex(self.m.BridgeError, "idle task"):
            self.b.dispatch("prepare_handoff", {"stopped_session_id":"previous"})

    def test_cold_sdk_restart_guard(self):
        with self.assertRaisesRegex(self.m.BridgeError, "idle task"):
            self.b.dispatch("prepare_handoff", {"empty_at_neutral": True})
        self.b.prepare_handoff = Mock(return_value={"owner":"SDK"})
        with self.assertRaises(self.m.BridgeError):
            self.b.dispatch("prepare_handoff", {})
        self.b.dispatch("prepare_handoff", {"empty_at_neutral": True})
        self.m.handoff.record = lambda lock: {"owner":"SDK", "session_id":"bound"}
        with self.assertRaises(self.m.BridgeError):
            self.b.dispatch("prepare_handoff", {"empty_at_neutral": True})
        self.b.prepare_handoff.assert_called_once()

    def test_old_bridge_refused(self):
        rpc = api.Bridge()
        rpc._file = Mock()
        with self.assertRaisesRegex(api.RpcError, "bridge_version"):
            rpc.call("move_arm", self.args)
        rpc._file.write.assert_not_called()

    def test_absolute_speed_and_hold(self):
        result = api.ex001_move_arm("left", 0, 0, .004, 0, 0, 0, speed_m_s=.02)
        self.assertEqual(result["speed_m_s"], .02)
        self.assertGreaterEqual(len(self.log), 38)
        self.assertTrue(api.ex001_hold()["right"]["reached"])

    def test_auto_reattach_preserves_ramp_and_gripper(self):
        self.m.handoff.check_clients = Mock()
        self.m.handoff.verify_still = lambda read: {"state": read()}
        for at_grip in (False, True):
            self.log.clear()
            self.grip.set_position.reset_mock()
            origin = self.left.pose.position.z
            mid = api.uuid.uuid4().hex
            threads = []
            def channel(cmd, args, timeout):
                if cmd == "motion_recover":
                    return self.b.dispatch(cmd, args)
                def lost():
                    return self.grip.set_position.called if at_grip else len(self.log) >= 5
                t = threading.Thread(target=self.b.dispatch, args=(cmd, args, lost))
                threads.append(t)
                t.start()
                until = time.monotonic()+3
                while not lost() and time.monotonic() < until:
                    time.sleep(.005)
                raise EOFError()
            api._motion_bridge.call.side_effect = channel
            out = api.ex001_motion_sequence(self.args["steps"], "", mid).structured_content
            threads[0].join(2)
            self.assertTrue(out["recovered"])
            self.assertEqual(out["resumes"], 1)
            self.assertEqual(out["completed"], 2)
            self.assertAlmostEqual(self.left.pose.position.z, origin+.01)
            self.assertIn(len(self.log), (58, 59))
            self.grip.set_position.assert_called_once()

    def test_reconnect_with_changed_pose_requires_replan(self):
        self.m.handoff.check_clients = Mock()
        def change(read):
            self.left.pose.position.z += .02
            return {"state": read()}
        self.m.handoff.verify_still = change
        self.args["_recoverable"] = True
        t = threading.Thread(target=self.b.dispatch, args=("motion_sequence", self.args, lambda: True))
        t.start()
        try:
            for _ in range(100):
                if self.b.motion_status()["state"] == "RECONNECTING":
                    break
                time.sleep(.01)
            outcome = self.b.dispatch("motion_recover", {"args": self.args, "cmd": "motion_sequence"})
            self.assertEqual(outcome["reply"]["error"]["code"], "replan")
            self.assertFalse(self.log)
            self.grip.set_position.assert_not_called()
        finally:
            self.b.cancel.set()
            t.join(2)

    def test_explicit_cancel_while_reconnecting(self):
        self.args["_recoverable"] = True
        t = threading.Thread(target=self.b.dispatch, args=("motion_sequence", self.args, lambda: True))
        t.start()
        try:
            for _ in range(100):
                if self.b.motion_status()["state"] == "RECONNECTING":
                    break
                time.sleep(.01)
            self.b.motion_status(self.mid, cancel=True)
        finally:
            t.join(1)
        self.assertEqual(self.b.motion_status()["state"], "CANCELLED")
        self.assertFalse(self.log)

    def test_dropped_reply_after_commit(self):
        def channel(cmd, args, timeout):
            result = self.b.dispatch(cmd, args)
            if cmd != "motion_recover":
                raise EOFError()
            return result
        api._motion_bridge.call.side_effect = channel
        result = api.ex001_move_relative("left", dz=.01, motion_id=self.mid)
        self.assertTrue(result["recovered"])
        self.assertTrue(result["reached"])
        self.assertEqual(len(self.log), 33)
        with self.assertRaisesRegex(self.m.BridgeError, "Different request"):
            self.b.recover({"cmd":"hold", "args":{"motion_id": self.mid}}, lambda: False)

    def test_tcp_cut_mid_ramp_auto_recovers(self):
        self.exercise_tcp_cut(False)

    def test_tcp_both_peers_receive_eof(self):
        self.exercise_tcp_cut(True)

    def exercise_tcp_cut(self, both):
        # Real loopback streams and Bridge JSONL handlers. No SSH, no robot.
        import socket
        rpc = api.Bridge()
        self.m.handoff.check_clients = Mock()
        self.m.handoff.verify_still = lambda read: {"state": read()}
        workers = []
        peers = []
        def local_open():
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                client = socket.create_connection(listener.getsockname(), timeout=3)
                peer, _ = listener.accept()
            worker = threading.Thread(target=self.m._tcp_client, args=(self.b, peer), daemon=True)
            worker.start()
            peers.append(peer)
            workers.append(worker)
            rpc._chan = client
            rpc._file = client.makefile("rwb")
            ready = json.loads(rpc._file.readline())
            rpc._motion_protocol = ready["motion_protocol"]
            rpc._heartbeat = ready["motion_heartbeat"]
        rpc._open = local_open
        def cut():
            if self.left.started.wait(3):
                if both:
                    rpc._chan.shutdown(socket.SHUT_WR)
                    peers[0].shutdown(socket.SHUT_WR)
                else:
                    rpc._chan.shutdown(socket.SHUT_RDWR)
        thread = threading.Thread(target=cut)
        thread.start()
        try:
            with patch.object(api, "_motion_bridge", rpc):
                out = api.ex001_motion_sequence(self.args["steps"], "", self.mid).structured_content
            self.assertEqual(out["state"], "COMPLETED")
            self.assertEqual(out["resumes"], 1)
            self.assertTrue(out["recovered"])
            self.assertEqual(len(self.log), 58)
            self.grip.set_position.assert_called_once()
            self.assertEqual(len(workers), 2)
        finally:
            rpc._close()
            thread.join(3)
            for w in workers:
                w.join(2)
                self.assertFalse(w.is_alive())

    def test_repeated_intent_returns_committed_result(self):
        def channel(cmd, args, timeout):
            try:
                return self.b.dispatch(cmd, args)
            except self.m.BridgeError as exc:
                raise api.RpcError(exc.code, exc.message)
        api._motion_bridge.call.side_effect = channel
        first = api.ex001_set_gripper("left", .2, self.mid)
        replay = api.ex001_set_gripper("left", .2, self.mid)
        self.assertTrue(replay.pop("recovered"))
        self.assertEqual(first, replay)
        with self.assertRaisesRegex(api.RpcError, "intent_conflict"):
            api.ex001_set_gripper("left", .4, self.mid)
        self.grip.set_position.assert_called_once()

    def test_not_delivered(self):
        calls = []
        def channel(cmd, args, timeout):
            calls.append(cmd)
            if len(calls) == 1:
                raise EOFError()
            return self.b.dispatch(cmd, args)
        api._motion_bridge.call.side_effect = channel
        result = api.ex001_set_gripper("left", .2, self.mid)
        self.assertEqual(calls, ["set_gripper", "motion_recover", "set_gripper"])
        self.assertTrue(result["recovered"])
        self.grip.set_position.assert_called_once()

    def test_status_after_lost_response(self):
        with patch.object(api._motion_bridge, "call", side_effect=EOFError):
            with patch.object(api.time, "sleep"):
                result = api.ex001_move_relative("left", dz=.01, motion_id=self.mid)
            self.assertEqual(result["state"], "REPLAN")
            self.assertIn("measured", result)
        self.assertEqual(api.ex001_motion_status(self.mid)["state"], "UNKNOWN")

    def test_stale_start(self):
        self.left.get_end_pose = Mock(return_value=self.left.get_end_pose())
        self.left.get_end_pose().header.stamp.sec = 0
        result = self.b.dispatch("motion_sequence", self.args)
        self.assertEqual(result["error"]["code"], "stale_pose")
        self.assertFalse(self.log)

    def test_fresh_frame_filter(self):
        cache = sampler.Latest(None, lambda:"SDK")
        stamp = time.time_ns()
        cache.latest = stamp, {"owner":"SDK"}, {}
        with self.assertRaises(TimeoutError):
            cache.get(.01, after_ns=stamp)
        self.assertEqual(cache.get(.01, after_ns=stamp-1)["meta"]["owner"], "SDK")

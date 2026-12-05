"""Pause/resume contract against a real controller and mock hardware only."""
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import MockBackend
from controller import ActionController, ControllerBusy, SafetyConfig


class ActionPauseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "actions.jsonl"
        settings = dict(log_path=str(self.log), log_every_n_steps=1,
                        replay_root=str(Path(tmp.name) / "replay"), replay_autostart=False,
                        control_dt_default_s=.01, control_dt_min_s=.001,
                        interpolation_default=1, hold_duration_s=.01,
                        workspace_min=(-1., -1., -1.), workspace_max=(1., 1., 1.))
        settings = {k: v for k, v in settings.items() if k in SafetyConfig.__dataclass_fields__}
        self.backend = MockBackend(left_pose=(.05, -.04, .25, 0, 0, 0, 1),
                                   right_pose=(.08, .03, .25, 0, 0, 0, 1),
                                   left_gripper=.6, right_gripper=.7)
        with mock.patch.dict(os.environ, {"CEREBELLUM_MOTION_POSE_TRACK_ENABLED": "0"}):
            self.controller = ActionController(self.backend, SafetyConfig(**settings))
        self.addCleanup(self.controller.close)
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(lambda: self.pool.shutdown(wait=True))
        self.addCleanup(lambda: self.controller.request_stop("test cleanup"))

    def execute(self, request_id="chunk", **options):
        rows = [[None] * 14 for _ in range(20)]
        for i, row in enumerate(rows):
            row[0] = .05 + (i + 1) * .001
            row[6] = .6 - (i + 1) * .001
        args = dict(request_id=request_id, instruction="pause test", actions=rows,
                    control_dt_s=.01, interpolation=3, interpolation_mode="linear",
                    desktop_compat=True)
        args.update(options)
        return self.controller.execute_action_chunk(**args)

    def control(self, paused, request_id="chunk"):
        return self.controller.set_action_paused(request_id=request_id, paused=paused)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(.002)
        self.fail("timed out waiting for execution state")

    def pause_running(self):
        future = self.pool.submit(self.execute)
        self.wait_for(lambda: self.control(False)["executed_steps"] >= 3)
        self.wait_for(lambda: (state := self.control(True))["paused"] and state)
        return future

    def commands(self):
        return [v for line in self.log.read_text().splitlines()
                if (v := json.loads(line))["event"] == "command"]

    def test_resume_keeps_same_chunk_and_exact_interpolation_cursor(self):
        future = self.pause_running()
        held = self.control(True)["executed_steps"]
        before = len(self.commands())
        time.sleep(.08)
        self.assertEqual(self.control(True)["executed_steps"], held)
        self.assertEqual(len(self.commands()), before)
        self.assertFalse(future.done())
        self.assertTrue(self.controller.get_state().busy)
        self.control(False)
        result = future.result(timeout=2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["executed_steps"], result["interpolated_steps"])
        self.assertEqual([c["command_index"] for c in self.commands()],
                         list(range(result["executed_steps"])))
        self.assertTrue(all(c["request_id"] == "chunk" for c in self.commands()))
        self.assertAlmostEqual(self.backend.arm_commands[-1][0][0], .07)
        self.assertFalse(self.control(False)["active"])

    def test_start_paused_holds_before_first_step_and_keeps_none_resolution(self):
        rows = [[None] * 14, [None] * 14]
        rows[1][6] = .4
        future = self.pool.submit(self.execute, start_paused=True, actions=rows)
        self.wait_for(lambda: self.control(True)["paused"])
        self.assertEqual(self.control(True)["executed_steps"], 0)
        self.assertEqual(self.commands(), [])
        # Simulate changed feedback. None retains the chunk's original target.
        self.backend._left_pose[0] = .09
        self.control(False)
        self.assertTrue(future.result(timeout=2)["ok"])
        self.assertTrue(all(abs(c["left_pose"][0] - .05) < 1e-9 for c in self.commands()))

    def test_safe_stop_interrupts_pause_and_old_resume_cannot_restart_it(self):
        future = self.pause_running()
        stopped = self.pool.submit(self.controller.safe_stop, "stop while paused")
        self.assertTrue(stopped.result(timeout=1)["ok"])
        self.assertFalse(future.result(timeout=1)["ok"])
        self.assertFalse(self.controller.get_state().busy)
        self.assertFalse(self.control(False)["active"])
        self.assertTrue(self.execute("next", actions=[[None] * 14])["ok"])

    def test_rpc_cancel_interrupts_paused_worker(self):
        active = threading.Event()
        active.set()
        future = self.pool.submit(self.execute, start_paused=True, is_active=active.is_set)
        self.wait_for(lambda: self.control(True)["paused"])
        active.clear()
        result = future.result(timeout=1)
        self.assertFalse(result["ok"])
        self.assertIn("RPC was cancelled", result["error"])
        self.assertFalse(self.controller.get_state().busy)

    def test_wrong_request_cannot_resume_and_other_motion_stays_busy(self):
        future = self.pause_running()
        self.assertFalse(self.control(False, "old-chunk")["active"])
        self.assertTrue(self.control(True)["paused"])
        with self.assertRaises(ControllerBusy):
            self.execute("other")
        self.control(False)
        self.assertTrue(future.result(timeout=2)["ok"])

    def test_pause_wakes_long_command_interval(self):
        future = self.pool.submit(self.execute, control_dt_s=.1, interpolation=1)
        self.wait_for(lambda: self.control(False)["executed_steps"] >= 1)
        started = time.monotonic()
        self.wait_for(lambda: self.control(True)["paused"])
        self.assertLess(time.monotonic() - started, .09)
        self.controller.safe_stop("end pacing test")
        self.assertFalse(future.result(timeout=1)["ok"])

    def test_hold_failure_aborts_chunk_instead_of_acknowledging_pause(self):
        # A gripper hold is part of pause acknowledgment, and must not fail silently.
        with mock.patch.object(self.backend, "send_grippers", side_effect=RuntimeError("hold failed")):
            result = self.execute("bad-hold", start_paused=True)
        self.assertFalse(result["ok"])
        self.assertIn("hold failed", result["error"])
        self.assertFalse(self.controller.get_state().busy)

    def test_repeated_pause_resume_does_not_replay_or_skip_commands(self):
        future = self.pool.submit(self.execute)
        for threshold in (3, 8, 14):
            self.wait_for(lambda: self.control(False)["executed_steps"] >= threshold)
            self.wait_for(lambda: self.control(True)["paused"])
            time.sleep(.02)
            self.control(False)
        result = future.result(timeout=2)
        self.assertTrue(result["ok"])
        self.assertEqual([c["command_index"] for c in self.commands()],
                         list(range(result["executed_steps"])))

    def test_endpoint_convergence_timeout_excludes_pause(self):
        config = self.controller.config
        for field in ("endpoint_hold_timeout_s", "endpoint_timeout_s"):
            if hasattr(config, field):
                setattr(config, field, .15)
        frozen = threading.Event()
        frozen.set()
        get_state = self.backend.get_state

        def feedback():
            state = copy.deepcopy(get_state())
            if frozen.is_set():
                state.left.end_pose[0] = .05
            return state

        row = [None] * 14
        row[0] = .075
        with mock.patch.object(self.backend, "get_state", side_effect=feedback):
            future = self.pool.submit(self.execute, actions=[row], interpolation=1,
                                      control_dt_s=.005, desktop_compat=False)
            self.wait_for(lambda: "endpoint_hold_start" in self.log.read_text()
                          or "endpoint_state" in self.log.read_text())
            self.wait_for(lambda: self.control(True)["paused"])
            time.sleep(.2)
            self.assertFalse(future.done())
            frozen.clear()
            self.control(False)
            result = future.result(timeout=2)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result.get("endpoint_hold_reached", True), result)

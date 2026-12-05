"""Startup handshake/observation overlap and first-cycle candidate fencing.

The real ``motion_loop.main`` drives deterministic fake robot/model objects.
Event gates prove the metadata handshake and the read-only snapshot overlap;
no test touches hardware, a model service, recording, or a network socket.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import motion_loop  # noqa: E402
import plan as instruction_plan  # noqa: E402


TIMEBASE_METADATA = {"action_dt_s": 0.0337}
CAMERAS = ("camera_front", "camera_left", "camera_right")


class FakeBridge:
    def __init__(self):
        self.config = SimpleNamespace(
            vla_uri="ws://startup.invalid:9", robot_address="robot-startup-1")
        self.observation_generation = 1
        self.snapshot_calls = 0
        self.snapshot_labels = []
        self.obs_calls = 0
        self.state_calls = 0
        self.sequence = 0
        self.inferences = []
        self.executions = []
        self.snapshot_hook = None
        self.snapshot_done_hook = None
        self.inference_gate = None
        self.fail_first_snapshot = False
        self.missing_timestamp_first = False

    def _observation(self):
        self.sequence += 1
        now_ms = int(time.time() * 1000)
        metadata = {}
        for camera in CAMERAS:
            sample = {
                "frame_id": f"generation{self.observation_generation}:{self.sequence}",
                "clock_id": "device.clock",
                "timestamp_source": "header",
                "instance": camera,
                "capability": "rgb",
            }
            if not (self.missing_timestamp_first and self.sequence == 1):
                sample["timestamp_unix_ms"] = now_ms
            metadata[camera] = sample
        return {
            "timestamp_unix_ms": now_ms,
            "metadata": metadata,
            "rgb_paths": {camera: f"view-{self.sequence}" for camera in CAMERAS},
        }

    def _state(self):
        return {"left": {"gripper": 0.1, "sequence": self.sequence}}

    def robot_model_snapshot(self):
        self.snapshot_calls += 1
        call = self.snapshot_calls
        if self.snapshot_hook is not None:
            self.snapshot_hook(call)
        if self.fail_first_snapshot and call == 1:
            raise RuntimeError("startup snapshot unavailable")
        observation = self._observation()
        self.snapshot_labels.append(self.sequence)
        state = self._state()
        if self.snapshot_done_hook is not None:
            self.snapshot_done_hook(call)
        return observation, state

    def robot_model_obs(self):
        self.obs_calls += 1
        return self._observation()

    def robot_obs(self):
        return self.robot_model_obs()

    def robot_state(self):
        self.state_calls += 1
        return self._state()

    def supports_continuous_rtc(self):
        return False

    def vla_infer_and_execute(self, instruction, views, state, **kwargs):
        if self.inference_gate is not None:
            self.inference_gate()
        self.inferences.append({
            "instruction": instruction,
            "views": dict(views),
            "state": state,
            "vla_uri": kwargs.get("vla_uri"),
            "vla_profile": kwargs.get("vla_profile"),
            "use_rtc": kwargs.get("use_rtc"),
        })
        self.executions.append({"instruction": instruction})
        return {
            "ok": True,
            "vla": {"actions": [[0.0] * 14], "action_count": 1,
                    "roundtrip_ms": 1.0},
            "motion": {"ok": True, "elapsed_ms": 1.0, "executed_steps": 1},
        }


class CompatBridge(FakeBridge):
    """No robot_model_snapshot: _model_snapshot submits obs+state to the pool."""

    robot_model_snapshot = None

    def __init__(self):
        super().__init__()
        self.obs_started = threading.Event()
        self.state_started = threading.Event()

    def robot_obs(self):
        self.obs_started.set()
        return super().robot_obs()

    def robot_state(self):
        self.state_started.set()
        return super().robot_state()


class StartupOverlapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stop = Path(self.temp.name) / "stop"
        self.pause = Path(self.temp.name) / "pause"
        self.takeover = Path(self.temp.name) / "takeover"
        self.hold = Path(self.temp.name) / "hold"

    def run_loop(self, bridge, warmup, *, cycles=1, runtime_loader=None,
                 env=None, profile_file=None, plan_file=None, expected_rc=0):
        argv = [
            "motion_loop.py", "offline task", "--cycles", str(cycles),
            "--stop-file", str(self.stop),
            "--pause-file", str(self.pause),
            "--takeover-file", str(self.takeover),
            "--hold-file", str(self.hold),
            "--plan-file", str(plan_file) if plan_file is not None else "",
            "--runtime-file", "",
        ]
        if profile_file is not None:
            argv += ["--vla-profile-file", str(profile_file)]
        environment = {
            "CEREBELLUM_VLA_WARMUP": "0",
            "CEREBELLUM_AUTO_TIMEBASE": "1",
            "CEREBELLUM_ATTEMPT_TIMEOUT_S": "0",
            "CEREBELLUM_GROUNDING_PROMPT": "",
            "CEREBELLUM_RTC_CONTINUOUS": "0",
        }
        environment.update(env or {})
        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(motion_loop, "load_config",
                              return_value=bridge.config),
            mock.patch.object(motion_loop, "ToolsetBridge",
                              return_value=bridge),
            mock.patch.object(motion_loop, "warmup_vla_connection",
                              side_effect=warmup),
            mock.patch.object(
                motion_loop, "_load_runtime_overrides",
                side_effect=runtime_loader
                or (lambda *args: (None, None, False))),
            mock.patch.dict(os.environ, environment),
            redirect_stdout(output),
        ):
            rc = motion_loop.main()
        self.assertEqual(rc, expected_rc, output.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()]

    @staticmethod
    def events(events, phase):
        return [event for event in events if event.get("phase") == phase]

    def test_unconfirmed_sync_trajectory_stops_before_another_inference(self):
        from cerebellum_robot.robot_rpc import MotionFailed

        bridge = FakeBridge()
        feedback = {"right": {"position_error_m": .016}}
        failure = MotionFailed({"error": "no_progress", "requested_completion": "target_reached",
                                "completion": "no_progress", "feedback": feedback,
                                "requested_steps": 31, "executed_steps": 129})
        bridge.vla_infer_and_execute = mock.Mock(side_effect=failure)
        events = self.run_loop(bridge, lambda *_: dict(TIMEBASE_METADATA), cycles=3, expected_rc=1)
        bridge.vla_infer_and_execute.assert_called_once()
        stop = self.events(events, "stopping")[-1]
        self.assertEqual(stop["reason"], "trajectory_endpoint_unconfirmed")
        self.assertEqual(stop["feedback"], feedback)
        self.assertEqual(stop["executed_steps"], 129)

    def test_unavailable_generation_keeps_single_normal_capture(self):
        bridge = FakeBridge()
        bridge.observation_generation = None
        events = self.run_loop(bridge, lambda *_: dict(TIMEBASE_METADATA))
        self.assertEqual(bridge.snapshot_calls, 1)
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(len(bridge.inferences), 1)

    def test_handshake_and_snapshot_overlap_then_first_cycle_reuses_candidate(self):
        bridge = FakeBridge()
        handshake_started = threading.Event()
        snapshot_started = threading.Event()
        handshake_finished = threading.Event()
        snapshot_finished = threading.Event()

        def warmup(_uri, _timeout):
            handshake_started.set()
            self.assertTrue(
                snapshot_started.wait(2.0),
                "snapshot did not start while the metadata handshake was in flight",
            )
            handshake_finished.set()
            return dict(TIMEBASE_METADATA)

        def snapshot_hook(_call):
            snapshot_started.set()
            self.assertTrue(
                handshake_started.wait(2.0),
                "handshake did not start while the startup snapshot was in flight",
            )

        def snapshot_done(_call):
            snapshot_finished.set()

        def inference_gate():
            self.assertTrue(handshake_finished.is_set())
            self.assertTrue(snapshot_finished.is_set())

        bridge.snapshot_hook = snapshot_hook
        bridge.snapshot_done_hook = snapshot_done
        bridge.inference_gate = inference_gate
        events = self.run_loop(
            bridge, warmup, env={"CEREBELLUM_VLA_WARMUP": "1"})

        warmups = self.events(events, "vla_warmup")
        self.assertTrue(warmups and warmups[0]["ok"], warmups)
        self.assertEqual(len(warmups), 1, "sync success must not warm up again")
        self.assertTrue(self.events(events, "initial_observation_captured"))
        reused = self.events(events, "initial_observation_reused")
        self.assertEqual(len(reused), 1, events)
        self.assertEqual(bridge.snapshot_calls, 1)
        self.assertEqual(len(bridge.inferences), 1)
        self.assertEqual(len(bridge.executions), 1)
        self.assertIn("view-1", bridge.inferences[0]["views"].values())

    def test_expired_candidate_is_discarded_and_fresh_snapshot_is_used(self):
        bridge = FakeBridge()
        bridge.snapshot_hook = lambda _call: time.sleep(0.005)

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        with mock.patch.object(
                motion_loop, "INITIAL_OBSERVATION_MAX_AGE_S", 0.0):
            events = self.run_loop(bridge, warmup)

        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual([event["reason"] for event in discarded], ["expired"])
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)
        self.assertEqual(len(bridge.inferences), 1)
        self.assertIn("view-2", bridge.inferences[0]["views"].values())

    def test_missing_acquisition_timestamp_discards_candidate(self):
        bridge = FakeBridge()
        bridge.missing_timestamp_first = True

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup)
        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual(
            [event["reason"] for event in discarded],
            ["missing_acquisition_timestamp"],
        )
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)
        self.assertIn("view-2", bridge.inferences[0]["views"].values())

    def test_runtime_config_generation_change_discards_candidate(self):
        bridge = FakeBridge()
        calls = 0

        def runtime_loader(*_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ({"revision": 1, "vla_backend": "backend-a",
                         "vla_uri": "ws://a.invalid:9"}, ("a", 1), True)
            return ({"revision": 2, "vla_backend": "backend-b",
                     "vla_uri": "ws://b.invalid:9"}, ("b", 2), True)

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup, runtime_loader=runtime_loader)
        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual([event["reason"] for event in discarded],
                         ["runtime_changed"])
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)
        self.assertEqual(bridge.inferences[0]["vla_uri"],
                         "ws://b.invalid:9")

    def test_initial_plan_change_discards_candidate_before_inference(self):
        bridge = FakeBridge()
        plan_path = Path(self.temp.name) / "plan.json"
        instruction_plan.create(
            str(plan_path), "goal", ["step one", "step two"], True)
        calls = 0

        def advance(document):
            document["steps"][0]["status"] = "complete"
            document["steps"][1]["status"] = "active"
            document["active"] = 2
            return {"operation": "advance", "active": 2}

        def runtime_loader(*_args):
            nonlocal calls
            calls += 1
            if calls == 2:
                instruction_plan.mutate(str(plan_path), advance)
            return None, None, False

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(
            bridge, warmup, runtime_loader=runtime_loader,
            plan_file=plan_path)
        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual([event["reason"] for event in discarded],
                         ["plan_changed"])
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)
        self.assertEqual(bridge.inferences[0]["instruction"], "step two")

    def test_observation_source_generation_change_discards_candidate(self):
        bridge = FakeBridge()
        calls = 0

        def runtime_loader(*_args):
            nonlocal calls
            calls += 1
            if calls == 2:
                bridge.observation_generation = 2
            return None, None, False

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup, runtime_loader=runtime_loader)
        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual([event["reason"] for event in discarded],
                         ["source_generation_changed"])
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)

    def test_task_first_frame_reuses_candidate_without_a_second_capture(self):
        bridge = FakeBridge()
        profile = Path(self.temp.name) / "profile.json"
        profile.write_text(json.dumps({
            "task_first_frame": {
                "enabled": True,
                "key": "task_first_frame",
                "source": "camera_front",
            },
        }), encoding="utf-8")

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup, profile_file=profile)
        frozen = self.events(events, "first_frame_frozen")
        self.assertEqual(len(frozen), 1)
        self.assertTrue(frozen[0]["reused_initial_snapshot"])
        self.assertTrue(frozen[0]["path"])
        self.assertTrue(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 1)
        self.assertEqual(bridge.obs_calls, 0,
                         "task first frame must not recapture the candidate")
        self.assertIn("view-1", bridge.inferences[0]["views"].values())

    def test_stop_during_startup_never_infers_or_executes(self):
        bridge = FakeBridge()
        snapshot_started = threading.Event()

        def snapshot_hook(_call):
            snapshot_started.set()

        def warmup(_uri, _timeout):
            self.assertTrue(snapshot_started.wait(2.0))
            self.stop.write_text("stop", encoding="utf-8")
            return dict(TIMEBASE_METADATA)

        def inference_gate():
            raise AssertionError("speculative inference before the loop")

        bridge.snapshot_hook = snapshot_hook
        bridge.inference_gate = inference_gate
        events = self.run_loop(bridge, warmup)

        self.assertEqual(bridge.snapshot_calls, 1)
        self.assertEqual(bridge.inferences, [])
        self.assertEqual(bridge.executions, [])
        self.assertEqual([event["reason"] for event in self.events(events, "stopping")],
                         ["stop_file"])

    def test_startup_snapshot_failure_falls_back_to_fresh_snapshot(self):
        bridge = FakeBridge()
        bridge.fail_first_snapshot = True

        def warmup(_uri, _timeout):
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup)
        discarded = self.events(events, "initial_observation_discarded")
        self.assertEqual(len(discarded), 1)
        self.assertEqual(discarded[0]["stage"], "startup_capture")
        self.assertIn("startup snapshot unavailable", discarded[0]["reason"])
        self.assertFalse(self.events(events, "initial_observation_reused"))
        self.assertEqual(bridge.snapshot_calls, 2)
        self.assertEqual(
            bridge.inferences[0]["views"]["camera_front"],
            f"view-{bridge.snapshot_labels[-1]}",
        )

    def test_compatibility_snapshot_on_two_worker_pool_does_not_deadlock(self):
        bridge = CompatBridge()

        def warmup(_uri, _timeout):
            # Both fallback reads are submitted to the same pool.  Waiting for
            # both here proves the handshake worker cannot starve them: the
            # main thread queues obs+state before it waits, and never waits
            # from inside a pool worker.
            self.assertTrue(bridge.obs_started.wait(2.0))
            self.assertTrue(bridge.state_started.wait(2.0))
            return dict(TIMEBASE_METADATA)

        events = self.run_loop(bridge, warmup)
        self.assertTrue(self.events(events, "initial_observation_reused"), events)
        self.assertEqual(bridge.obs_calls, 1)
        self.assertEqual(bridge.state_calls, 1)
        self.assertEqual(len(bridge.inferences), 1)
        self.assertEqual(len(bridge.executions), 1)


    def test_managed_simulation_defers_capture_until_first_inference(self):
        bridge = FakeBridge()
        bridge.client = SimpleNamespace(robot=mock.Mock())
        with mock.patch('simulation_pacing.RuntimePacing'):
            events = self.run_loop(bridge, lambda *_: dict(TIMEBASE_METADATA),
                env={'CEREBELLUM_SIMULATION_PACING': '{}'})
        self.assertEqual(bridge.snapshot_calls, 1)
        self.assertEqual(len(self.events(events, 'initial_observation_deferred')), 1)
        self.assertFalse(self.events(events, 'initial_observation_captured'))
        self.assertEqual(len(bridge.inferences), 1)


if __name__ == "__main__":
    unittest.main()


def test_unrelated_pool_source_additions_do_not_discard_the_first_model_snapshot():
    original = [['camera1','rgb','camera-epoch'], ['arm1','state','arm-epoch']]
    expanded = [*original, ['camera1','rgb_recording','recorder-epoch']]
    assert motion_loop._same_source_generations(original, expanded)
    assert not motion_loop._same_source_generations(original, [['camera1','rgb','new-epoch'],original[1]])
    assert not motion_loop._same_source_generations(original, original[:1])
    assert not motion_loop._same_source_generations(1,2)

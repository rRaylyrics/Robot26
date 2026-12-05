"""Exercise motion_loop.main with in-memory camera, model, and motion RPCs."""

from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import motion_loop  # noqa: E402


METADATA = {
    "action_horizon": 32,
    "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
    "cb_rtc": {
        "version": 1, "enabled": True, "mode": "training_time",
        "r_repr": "master", "pin": "row",
        "training_d_includes_row_zero": True,
        "execution_requires": "dense_rtc_v1", "source_phase_ns": True,
        "valid_rows": 31, "action_dt_s": 0.0337,
        "future_delay_max": 4, "extended_future_delay_max": 30,
        "delay_overflow_policy": "full_row_pin_warn",
    },
}


class FakeMotionRpc:
    """Advance a command clock once after each accepted chunk, never on I/O."""

    def __init__(self):
        self.state = {}
        self.submissions = []
        self.finishes = []
        self.clock_queries = []
        self.exposures = {}
        self.advance_pending = False
        self.reject_submission = None
        self.reject_all = False

    def submit_rtc_chunk(self, actions, **kwargs):
        self.submissions.append((copy.deepcopy(actions), dict(kwargs)))
        if self.reject_all or len(self.submissions) == self.reject_submission:
            return {"ok": False, "active": True, "error": "late prefix"}
        load = 0 if kwargs["first_chunk"] else self.state["published_steps"]
        origin = kwargs["origin_published_steps"]
        start = 1 if kwargs["first_chunk"] else load - origin + 1
        end = 1 + sum(kwargs.get("row_ticks", [kwargs["interpolation"]] * len(actions)))
        self.state = {
            "ok": True, "active": True, "queue_drained": False,
            "session_id": kwargs["session_id"], "request_id": kwargs["request_id"],
            "published_steps": load, "load_published_steps": load,
            "accepted_start": start, "accepted_end": end,
            "remaining_steps": end - start, "error": "",
            "control_dt_s": kwargs["control_dt_s"],
        }
        self.advance_pending = True
        return dict(self.state)

    def get_rtc_state(self, session_id, *, observation_timestamp_unix_ms=0):
        if session_id != self.state.get("session_id"):
            return {"ok": True, "active": False, "session_id": session_id}
        if self.advance_pending and self.state["active"]:
            self.state["published_steps"] += getattr(self, "advance_ticks", 40)
            self.state["remaining_steps"] -= getattr(self, "advance_ticks", 40)
            self.advance_pending = False
        result = dict(self.state)
        if observation_timestamp_unix_ms:
            self.clock_queries.append(observation_timestamp_unix_ms)
            result["observation_clock_valid"] = observation_timestamp_unix_ms in self.exposures
            result["observation_published_steps"] = self.exposures.get(
                observation_timestamp_unix_ms, 0
            )
        return result

    def finish_rtc_stream(self, session_id, *, drain=False):
        self.finishes.append((session_id, drain))
        self.state["active"] = False
        return {"ok": True, "active": False, "session_id": session_id,
                "published_steps": self.state.get("published_steps", 0)}


class FakeBridge:
    def supports_continuous_rtc(self):
        return True

    def __init__(self):
        self.config = SimpleNamespace(vla_uri="")
        self.rpc = FakeMotionRpc()
        self.client = SimpleNamespace(robot=self.rpc)
        self.metadata = copy.deepcopy(METADATA)
        self.observations = []
        self.inferences = []
        self.results = []
        self.legacy_executions = []
        self.during_infer = None

    def robot_obs(self):
        stamp = 1000 + len(self.observations)
        self.rpc.exposures[stamp] = self.rpc.state.get("published_steps", 0)
        observation = {
            "rgb_paths": {}, "timestamp_unix_ms": stamp + 99,
            "metadata": {"camera_front": {"timestamp_unix_ms": stamp}},
            "capture_timing": {"cache_select_ms":.2},
            "capture_source": "shared_cache",
        }
        self.observations.append(observation)
        return observation

    def robot_state(self):
        return {}

    def vla_infer(self, instruction, views, state, **kwargs):
        self.inferences.append(copy.deepcopy({k: v for k, v in kwargs.items()
                                             if k != "cancel_check"}))
        pred = [[row * 0.001] + [0.0] * 13 for row in range(32)]
        rtc = kwargs.get("rtc") or {}
        if kwargs.get("use_rtc") and rtc.get("prev_action_chunk"):
            shifted = rtc["prev_action_chunk"][rtc["s_model"]:]
            k = rtc["inference_delay"]
            pred[:k + 1] = copy.deepcopy(shifted[:k + 1])
        result = {
            "ok": True, "request_id": f"model-{len(self.inferences)}",
            "actions": copy.deepcopy(pred[1:]), "action_pred": pred,
            "action_count": 31, "instruction": instruction, "roundtrip_ms": 100.0,
            "metadata": copy.deepcopy(self.metadata),
            "rtc_sent": bool(kwargs.get("use_rtc")), "rtc_mode": "training_time",
            "rtc_inference_delay": rtc.get("inference_delay"),
            "rtc_validation": {
                "checked": True, "ok": True, "protocol": "cb_rtc_v1",
                "effective_delay": rtc.get("inference_delay", 0),
                "prefix_rows": rtc["inference_delay"] + 1 if rtc.get("prev_action_chunk") else 0,
                "source_phase_ns": 0,
            },
        }
        self.results.append(result)
        if self.during_infer:
            self.during_infer(len(self.inferences))
        return result

    def vla_infer_and_execute(self, instruction, views, state, **kwargs):
        result = self.vla_infer(instruction, views, state, use_rtc=kwargs["use_rtc"])
        motion = self.vla_execute_prepared(result["actions"], instruction, **kwargs)
        return {"ok": True, "vla": result, "motion": motion["motion"]}

    def vla_execute_prepared(self, actions, instruction, **kwargs):
        self.legacy_executions.append((actions, kwargs))
        return {"motion": {"ok": True, "elapsed_ms": 100.0,
                           "executed_steps": len(actions) * kwargs["interpolation"]}}


class ContinuousLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stop = Path(self.temp.name) / "stop"
        self.bridge = FakeBridge()

    def public_bridge(self, latency, *, protocol='wallx_public_v2'):
        from cerebellum_robot.action_public import rtc_metadata
        self.bridge.metadata=rtc_metadata({'model':'wall-x'})
        self.bridge.metadata['application_rtc']['protocol'] = protocol
        infer=self.bridge.vla_infer
        def public_infer(*args,**kwargs):
            result=infer(*args,**kwargs)
            result['rtc_validation']['protocol']=protocol
            result['roundtrip_ms']=next(latency) if hasattr(latency,'__next__') else latency
            if protocol == "wallx_public_v2":
                result["transport"] = "wallx-public-v2"
                result["rtc_sent"] = bool(kwargs.get("use_rtc") and
                                          (kwargs.get("rtc") or {}).get("prev_action_chunk"))
            return result
        self.bridge.vla_infer=public_infer

    def test_slow_simulator_admits_high_wall_latency_and_uses_device_cursor(self):
        self.public_bridge(400)
        self.bridge.rpc.set_simulation_time_scale = mock.Mock()
        config = {'rtc': True, 'window_s': .1348, 'latencies_s': [],
                  'settings': {'enabled': True, 'maximum': 1},
                  'telemetry_path': str(Path(self.temp.name) / 'pacing.json')}
        with mock.patch.dict(os.environ, {'CEREBELLUM_SIMULATION_PACING': json.dumps(config)}):
            events, timer = self.run_loop(cycles=2)
        scales = [call.args[0] for call in self.bridge.rpc.set_simulation_time_scale.call_args_list]
        self.assertTrue(any(0 < scale < 1 for scale in scales))
        self.assertEqual(scales[-1], 1)
        self.assertEqual(len(self.bridge.rpc.submissions), 2)
        self.assertTrue(self.bridge.inferences[1]['use_rtc'])
        origin = self.bridge.rpc.submissions[1][1]['origin_published_steps']
        self.assertEqual(origin, 40)
        timer.assert_not_called()
        self.assertFalse(self.bridge.legacy_executions)

    def test_rejected_clock_change_does_not_admit_high_latency(self):
        self.public_bridge(400)
        def set_scale(value):
            if value < 1:
                raise RuntimeError("world clock busy")
        self.bridge.rpc.set_simulation_time_scale = set_scale
        config = {'rtc': True, 'settings': {'enabled': False, 'maximum': 1},
                  'telemetry_path': str(Path(self.temp.name) / 'pacing.json')}
        with mock.patch.dict(os.environ, {'CEREBELLUM_SIMULATION_PACING': json.dumps(config)}):
            events, _ = self.run_loop(cycles=1)
        self.assertFalse(self.bridge.rpc.submissions)
        self.assertEqual(len(self.bridge.legacy_executions), 1)
        self.assertTrue(any(e['phase'] == 'simulation_rtc_pacing_unconfirmed' for e in events))

    def test_public_rtc_uses_application_contract_and_four_row_limit(self):
        self.public_bridge(50)
        self.run_loop(cycles=2)
        self.assertEqual(len(self.bridge.rpc.submissions),2)
        self.assertTrue(self.bridge.inferences[1]['use_rtc'])
        self.assertEqual(self.bridge.inferences[1]["image_quality"], 85)
        self.assertLessEqual(self.bridge.inferences[1]['rtc']['inference_delay'],4)

    def test_local_rtc_rejection_reports_the_contract_error_without_retrying(self):
        from cerebellum_robot.robot_rpc import RtcChunkPreparationError

        self.public_bridge(50)
        self.bridge.rpc.submit_rtc_chunk = mock.Mock(side_effect=RtcChunkPreparationError(
            "model gripper target violates its source contract"))
        self.bridge.rpc.get_rtc_state = mock.Mock(wraps=self.bridge.rpc.get_rtc_state)

        events, _ = self.run_loop(cycles=2, expected_rc=1)

        stop = next(event for event in events if event["phase"] == "stopping")
        self.assertEqual(stop["reason"], "rtc_contract_invalid")
        self.assertIn("model gripper target", stop["error"])
        self.bridge.rpc.submit_rtc_chunk.assert_called_once()
        self.bridge.rpc.get_rtc_state.assert_not_called()
        self.assertFalse(self.bridge.rpc.finishes)

    def test_elastic_playback_absorbs_jitter_and_preserves_source_grid(self):
        self.public_bridge(iter([145, 215, 60]))
        self.bridge.rpc.rtc_row_tick_limit = 20
        # Device advances beyond the prefetch row before each observation.
        self.bridge.rpc.advance_ticks = 75
        timing = motion_loop.rtc_stream.RtcLoadTiming()
        timing.record(150.0, 110.0, 50.0)
        with mock.patch.object(motion_loop.rtc_stream, "RtcLoadTiming", return_value=timing):
            self.run_loop(cycles=3)
        self.assertFalse(self.bridge.legacy_executions)
        first, second, third = (opts for _, opts in self.bridge.rpc.submissions)
        self.assertEqual(first["session_id"], third["session_id"])
        grid = first["row_ticks"]
        self.assertTrue(all(b - a in (0, 1) for a, b in zip(grid, grid[1:])))
        self.assertLess(grid[0], grid[-1])
        self.assertGreaterEqual(grid[0] * first["control_dt_s"] * 4, .205)
        spec = self.bridge.inferences[1]["rtc"]
        shift, delay = spec["s_model"], spec["inference_delay"]
        self.assertLessEqual(delay, 4)
        self.assertEqual(second["origin_published_steps"], sum(grid[:shift]))
        self.assertEqual(second["row_ticks"][:delay], grid[shift:shift + delay])
        self.assertEqual(second["prefix_steps"], sum(grid[shift:shift + delay]))
        self.assertTrue(all(first["interpolation"] <= t <= 20 for t in grid))

    def test_elastic_admission_recovers_from_cold_start_on_measured_api_delays(self):
        self.public_bridge(iter([665.6, 279.2, 294.6, 317.0, 260.0, 270.0]), protocol="negotiated_prefix")
        self.bridge.rtc_minimum_control_dt_s = lambda: .006
        self.bridge.rpc.rtc_row_tick_limit = 20
        self.bridge.rpc.advance_ticks = 125
        events, _ = self.run_loop(cycles=6)
        self.assertEqual(len(self.bridge.legacy_executions), 3)
        submissions = [opts for _, opts in self.bridge.rpc.submissions]
        self.assertEqual([opts["first_chunk"] for opts in submissions], [True, False, False])
        self.assertEqual(len({opts["session_id"] for opts in submissions}), 1)
        for opts in submissions:
            self.assertTrue(all(opts["interpolation"] <= n <= 20 for n in opts["row_ticks"]))
        self.assertEqual(submissions[0]["row_ticks"][0], 20)
        recovered = next(e for e in events if e["phase"] == "rtc_auto_recovered")
        self.assertEqual(recovered["samples"], 3)

    def test_late_candidate_reobserves_without_closing_the_stream(self):
        self.public_bridge(95)
        rpc = self.bridge.rpc
        rpc.rtc_row_tick_limit = 20
        rpc.advance_ticks = 65
        def delayed_response(number):
            if number == 2:
                rpc.state["published_steps"] += 45
                rpc.state["remaining_steps"] -= 45
        self.bridge.during_infer = delayed_response
        rpc.rtc_published_cursor = lambda session, request: rpc.state["published_steps"]
        timing = motion_loop.rtc_stream.RtcLoadTiming()
        timing.record(0.0, 0.0, 0.0)
        with mock.patch.object(motion_loop.rtc_stream, "RtcLoadTiming", return_value=timing):
            events, _ = self.run_loop(cycles=2)
        self.assertEqual(len(self.bridge.inferences), 3)
        self.assertEqual(len(rpc.submissions), 2)
        first, second = (opts for _, opts in rpc.submissions)
        self.assertEqual(first["session_id"], second["session_id"])
        self.assertEqual(second["source_request_id"], first["request_id"])
        self.assertEqual(rpc.finishes, [(first["session_id"], True)])
        self.assertTrue(any(e["phase"] == "rtc_candidate_expired" for e in events))

    def test_fixed_grid_late_reply_keeps_the_accepted_plan(self):
        rpc = self.bridge.rpc
        rpc.advance_ticks = 45
        def delayed_response(number):
            if number == 2:
                rpc.state["published_steps"] += 40
                rpc.state["remaining_steps"] -= 40
        self.bridge.during_infer = delayed_response
        rpc.rtc_published_cursor = lambda session, request: rpc.state["published_steps"]
        events, _ = self.run_loop(cycles=2)
        first, second = (opts for _, opts in rpc.submissions)
        self.assertNotIn("row_ticks", first)
        self.assertNotIn("row_ticks", second)
        self.assertEqual(second["source_request_id"], first["request_id"])
        self.assertEqual(rpc.finishes, [(first["session_id"], True)])
        self.assertEqual(len(self.bridge.inferences), 3)
        self.assertTrue(any(e["phase"] == "rtc_candidate_expired" for e in events))

    def test_public_rtc_latency_falls_back_before_opening_a_command_queue(self):
        self.public_bridge(200)
        self.run_loop(cycles=2)
        self.assertEqual(self.bridge.rpc.submissions,[])
        self.assertEqual([len(actions) for actions, _ in self.bridge.legacy_executions], [16, 16])
        self.assertTrue(all(not inference["use_rtc"] for inference in self.bridge.inferences))
        for (actions, _), prediction in zip(self.bridge.legacy_executions, self.bridge.results):
            self.assertEqual(actions, prediction["actions"][:16])
            self.assertGreater(len(prediction["actions"]), len(actions))

    def test_public_rtc_recovers_after_three_fast_serial_samples(self):
        self.public_bridge(iter([200,50,50,50,50]))
        events,_=self.run_loop(cycles=5)
        self.assertEqual(len(self.bridge.legacy_executions),3)
        self.assertEqual(len(self.bridge.rpc.submissions),2)
        self.assertTrue(any(e['phase']=='rtc_auto_recovered' for e in events))
        self.assertEqual([call["image_quality"] for call in self.bridge.inferences[1:4]], [75, 75, 75])
        self.assertTrue(any(e["phase"] == "rtc_jpeg_quality" and e["quality"] == 75 for e in events))

    def test_short_public_reply_reanchors_before_submitting_another_chunk(self):
        self.public_bridge(50)

        def short_reply(call):
            if call == 2:
                raise RuntimeError("rtc_insufficient_future_rows")

        self.bridge.during_infer = short_reply
        events, _ = self.run_loop(cycles=2)
        self.assertTrue(any(event["phase"] == "rtc_reanchor" for event in events))
        self.assertIsNone((self.bridge.inferences[2].get("rtc") or {}).get("prev_action_chunk"))
        self.assertEqual(len(self.bridge.rpc.submissions), 2)
        (_, first), (_, recovery) = self.bridge.rpc.submissions
        self.assertNotEqual(first["session_id"], recovery["session_id"])

    def test_prediction_that_fits_alone_is_blocked_by_recent_rap_load(self):
        self.public_bridge(300)
        self.bridge.rpc.rtc_row_tick_limit = 20
        timing = motion_loop.rtc_stream.RtcLoadTiming()
        timing.record(500.0, 100.0, 250.0)
        with mock.patch.object(motion_loop.rtc_stream, "RtcLoadTiming", return_value=timing):
            events, _ = self.run_loop(cycles=1)
        self.assertEqual(self.bridge.rpc.submissions, [])
        self.assertEqual(len(self.bridge.legacy_executions), 1)
        fallback = next(e for e in events if e["phase"] == "rtc_auto_sync")
        self.assertEqual(fallback["prediction_ms"], 300)
        self.assertEqual(fallback["rap_load_ms"], 250)
        self.assertEqual(fallback["measured_total_ms"], 550)

    def test_public_rap_prefix_over_capacity_stops_then_recovers_on_three_fresh_predictions(self):
        self.public_bridge(110)
        rpc = self.bridge.rpc
        rpc.rtc_row_tick_limit = 20
        rpc.advance_ticks = 125
        submit = rpc.submit_rtc_chunk

        def reject_once(actions, **kwargs):
            if len(rpc.submissions) == 1:
                rpc.submissions.append((actions, kwargs))
                return {
                    "ok": False, "session_id": kwargs["session_id"],
                    "request_id": kwargs["request_id"], "error": "RTC prefix expired",
                    "published_steps": kwargs["origin_published_steps"] + 98,
                    "published_steps_known": True, "published_authoritative": True,
                    "terminal_event": True,
                }
            return submit(actions, **kwargs)

        rpc.submit_rtc_chunk = reject_once
        execute = self.bridge.vla_execute_prepared

        def execute_after_stop(*args, **kwargs):
            self.assertTrue(rpc.finishes)
            self.assertFalse(rpc.finishes[-1][1])
            return execute(*args, **kwargs)

        self.bridge.vla_execute_prepared = execute_after_stop
        events, _ = self.run_loop(cycles=4)
        self.assertEqual([c["use_rtc"] for c in self.bridge.inferences],
                         [False, True, False, False, False])
        self.assertEqual(len(self.bridge.legacy_executions), 2)
        first, rejected, recovered = (opts for _, opts in rpc.submissions)
        self.assertEqual(first["session_id"], rejected["session_id"])
        self.assertNotEqual(first["session_id"], recovered["session_id"])
        self.assertTrue(recovered["first_chunk"])
        self.assertEqual(rejected["prefix_steps"], 80)
        fallback = next(e for e in events if e["phase"] == "rtc_auto_sync")
        self.assertEqual(fallback["actual_overlap_steps"], 98)
        self.assertGreater(fallback["measured_total_ms"], fallback["effective_limit_ms"])
        recovery = next(e for e in events if e["phase"] == "rtc_auto_recovered")
        self.assertEqual(recovery["samples"], 3)
        self.assertIsNotNone(recovery["rap_load_ms"])
        self.assertFalse(any(e["phase"] == "cycle_failed" for e in events))

    def test_slow_prefetch_downgrades_before_it_can_load(self):
        self.public_bridge(iter([100, 680, 100, 110, 120]))
        rpc = self.bridge.rpc
        rpc.rtc_row_tick_limit = 20
        rpc.advance_ticks = 125
        events, _ = self.run_loop(cycles=4)
        self.assertEqual(len(self.bridge.legacy_executions), 2)
        self.assertEqual([opts["first_chunk"] for _, opts in rpc.submissions], [True, True])
        fallback = next(e for e in events if e["phase"] == "rtc_auto_sync")
        self.assertEqual(fallback["reason"], "latency_exceeds_playback_budget")
        self.assertEqual(fallback["prediction_ms"], 680)
        self.assertFalse(any(e["phase"] == "cycle_failed" for e in events))

    def test_scheduler_reuses_latency_policy_for_a_different_model_protocol(self):
        self.public_bridge(iter([220, 61, 65, 61, 66]), protocol='other_model_prefix')
        events, _ = self.run_loop(cycles=5)
        self.assertEqual(len(self.bridge.legacy_executions), 3)
        self.assertEqual(len(self.bridge.rpc.submissions), 2)
        self.assertTrue(any(event['phase'] == 'rtc_auto_recovered'
                            and event['protocol'] == 'other_model_prefix' for event in events))

    def run_loop(self, *, cycles=2, continuous=True, runtime_loader=None,
                 timer_type=None, executor_type=ThreadPoolExecutor, expected_rc=0,
                 warm_metadata=None, grounding_prompt=""):
        argv = ["motion_loop.py", "offline task", "--cycles", str(cycles),
                "--vla-rtc", "--stop-file", str(self.stop),
                "--plan-file", "", "--runtime-file", ""]
        if warm_metadata is not None:
            self.bridge.config.vla_uri = "ws://model.test"
            argv.extend(["--vla-uri", self.bridge.config.vla_uri])
        output = io.StringIO()
        warmup_patch = (
            mock.patch.object(motion_loop, "warmup_vla_connection",
                              return_value=copy.deepcopy(warm_metadata))
            if warm_metadata is not None else mock.patch.object(
                motion_loop, "warmup_vla_connection", return_value=None)
        )
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(motion_loop, "load_config", return_value=self.bridge.config),
            mock.patch.object(motion_loop, "ToolsetBridge", return_value=self.bridge),
            mock.patch.dict(os.environ, {"CEREBELLUM_VLA_WARMUP": "1" if warm_metadata else "0",
                                         "CEREBELLUM_RTC_CONTINUOUS": "1" if continuous else "0",
                                         "CEREBELLUM_ATTEMPT_TIMEOUT_S": "0",
                                         "CEREBELLUM_GROUNDING_PROMPT": grounding_prompt}),
            warmup_patch,
            mock.patch.object(motion_loop.threading, "Timer", side_effect=timer_type) as timer,
            mock.patch.object(motion_loop, "ThreadPoolExecutor", side_effect=executor_type),
            mock.patch.object(motion_loop, "_load_runtime_overrides",
                              side_effect=runtime_loader or (lambda *args: (None, None, False))),
            redirect_stdout(output),
        ):
            rc = motion_loop.main()
        self.assertEqual(rc, expected_rc, output.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()], timer

    def test_first_plain_handshake_and_next_rtc_use_one_continuous_stream(self):
        events, timer = self.run_loop()
        self.assertEqual(len(self.bridge.inferences), 2)
        self.assertFalse(self.bridge.inferences[0]["use_rtc"])
        self.assertIsNone(self.bridge.inferences[0]["rtc"])
        second = self.bridge.inferences[1]
        self.assertTrue(second["use_rtc"])
        self.assertEqual(second["rtc"]["predict_action_offset"], 0)
        self.assertEqual(second["rtc"]["s_model"], 8)
        self.assertEqual(self.bridge.rpc.clock_queries, [1001])
        first_submit = self.bridge.rpc.submissions[0][1]
        actions, second_submit = self.bridge.rpc.submissions[1]
        self.assertEqual(len(actions), 31)
        self.assertTrue(first_submit["first_chunk"])
        self.assertFalse(second_submit["first_chunk"])
        self.assertEqual(second_submit["session_id"], first_submit["session_id"])
        self.assertEqual(second_submit["source_request_id"], first_submit["request_id"])
        self.assertEqual(second_submit["origin_published_steps"], 40)
        self.assertEqual(second_submit["anchor"], self.bridge.results[0]["action_pred"][8])
        self.assertAlmostEqual(first_submit["control_dt_s"] * first_submit["interpolation"], 0.0337)
        self.assertFalse(self.bridge.legacy_executions)
        timer.assert_not_called()
        self.assertTrue(any(event["phase"] == "rtc_schedule" for event in events))
        self.assertTrue(any(event["phase"] == "rtc_prefetch_fired" for event in events))
        self.assertEqual(self.bridge.rpc.finishes, [(first_submit["session_id"], True)])
        completed = [event for event in events if event["phase"] == "cycle_complete" and not event.get("final")]
        self.assertEqual(len(completed), 2)
        self.assertTrue(all(event["rtc_continuous"] for event in completed))
        self.assertTrue(all(event['capture_source']=='shared_cache' for event in completed))
        self.assertTrue(all(event['capture_timing']=={'cache_select_ms':.2} for event in completed))
        contracts = [event for event in events if event["phase"] == "rtc_contract"]
        self.assertTrue(contracts)
        self.assertEqual(contracts[0]["delay_limit"], 30)
        self.assertEqual(contracts[0]["effective_max_inference_delay"], 30)
        self.assertEqual(contracts[0]["delay_limit_source"],
                         "cb_rtc.extended_future_delay_max")

    def test_confirmed_publish_cursor_starts_next_inference_without_second_wall_wait(self):
        # The device clock has already reached the request cadence when
        # submit_and_wait returns. A second wall timer must not delay the next
        # model request. Spy only on the scheduler's sleep calls. Patching the
        # shared time module also intercepts unrelated background polls and
        # makes their timing depend on when other threads get scheduled.
        scheduler_time = mock.Mock(wraps=motion_loop.time)
        with mock.patch.object(motion_loop, "time", scheduler_time):
            events, timer = self.run_loop(cycles=3)
        self.assertEqual(len(self.bridge.rpc.submissions), 3)
        self.assertEqual(len(self.bridge.inferences), 3)
        timer.assert_not_called()
        scheduled = [event for event in events if event['phase'] == 'rtc_schedule']
        self.assertEqual(len(scheduled), 2)
        self.assertTrue(all(event['trigger_after_ms'] == 0.0 for event in scheduled))
        scheduler_time.sleep.assert_not_called()
        self.assertEqual(self.bridge.inferences[1]["rtc"]["s_model"], 8)
        self.assertEqual(len([e for e in events if e["phase"] == "rtc_prefetch_fired"]), 2)

    def test_explicit_rtc_stays_enabled_for_training_time_metadata(self):
        events, _ = self.run_loop(warm_metadata=copy.deepcopy(METADATA))
        completed = [event for event in events if event["phase"] == "cycle_complete"
                     and not event.get("final")]
        self.assertTrue(completed)
        self.assertTrue(all(event["rtc_continuous"] for event in completed))
        self.assertTrue(self.bridge.rpc.submissions)
        self.assertFalse(self.bridge.legacy_executions)
        self.assertFalse(any(event["phase"] == "rtc_overlap_disabled" for event in events))
        handshake = next(event for event in events if event["phase"] == "rtc_model_handshake")
        self.assertEqual(handshake["source"], "startup")
        self.assertTrue(handshake["eligible"])

    def test_unsupported_startup_handshake_executes_synchronously(self):
        self.bridge.metadata = {"model": "serial", "rtc": False}
        events, _ = self.run_loop(warm_metadata=self.bridge.metadata)
        handshake = next(event for event in events if event["phase"] == "rtc_model_handshake")
        self.assertEqual(handshake["source"], "startup")
        self.assertEqual(handshake["reason"], "model_declares_no_rtc")
        self.assertFalse(any(call["use_rtc"] for call in self.bridge.inferences))
        self.assertEqual(len(self.bridge.legacy_executions), 2)
        self.assertFalse(self.bridge.rpc.submissions)

    def test_unavailable_warmup_uses_first_prediction_handshake(self):
        events, _ = self.run_loop()
        handshake = next(event for event in events if event["phase"] == "rtc_model_handshake")
        self.assertEqual(handshake["source"], "first_prediction")
        self.assertTrue(handshake["eligible"])
        self.assertFalse(self.bridge.inferences[0]["use_rtc"])
        self.assertTrue(self.bridge.inferences[1]["use_rtc"])
        self.assertEqual(len(self.bridge.rpc.submissions), 2)

    def test_missing_rtc_declaration_in_first_prediction_disables_prefetch(self):
        self.bridge.metadata = {"model": "serial"}
        events, _ = self.run_loop()
        handshake = next(event for event in events if event["phase"] == "rtc_model_handshake")
        self.assertEqual(handshake["source"], "first_prediction")
        self.assertEqual(handshake["reason"], "model_declares_no_rtc")
        self.assertFalse(any(call["use_rtc"] for call in self.bridge.inferences))
        self.assertFalse(any(event["phase"] == "rtc_schedule" for event in events))
        self.assertEqual(len(self.bridge.legacy_executions), 2)
        self.assertFalse(self.bridge.rpc.submissions)

    def test_switch_can_explicitly_keep_legacy_execution(self):
        self.run_loop(cycles=1, continuous=False)
        self.assertEqual(len(self.bridge.legacy_executions), 1)
        self.assertFalse(self.bridge.rpc.submissions)

    def test_undeclared_row_zero_contract_does_not_enable_stream(self):
        self.bridge.metadata["cb_rtc"].pop("training_d_includes_row_zero")
        self.run_loop(cycles=1)
        self.assertEqual(len(self.bridge.legacy_executions), 1)
        self.assertFalse(self.bridge.rpc.submissions)

    def test_stop_arriving_during_inference_prevents_second_submission(self):
        def stop_second(call):
            if call == 2:
                self.stop.write_text("stop", encoding="utf-8")

        self.bridge.during_infer = stop_second
        self.run_loop()
        self.assertEqual(len(self.bridge.inferences), 2)
        self.assertEqual(len(self.bridge.rpc.submissions), 1)
        self.assertEqual([drain for _, drain in self.bridge.rpc.finishes], [False])
        self.assertFalse(self.bridge.legacy_executions)

    def test_changed_or_unverified_contract_ends_run_without_retrying_inference(self):
        for change in ("signature", "period", "verification"):
            with self.subTest(change=change):
                self.bridge = FakeBridge()

                def invalidate_second(call):
                    if call != 2:
                        return
                    candidate = self.bridge.results[1]
                    if change == "signature":
                        candidate["metadata"]["cb_rtc"].pop("pin")
                    elif change == "period":
                        candidate["metadata"]["cb_rtc"]["action_dt_s"] = 0.0625
                    else:
                        candidate["rtc_validation"]["checked"] = False

                self.bridge.during_infer = invalidate_second
                events, _ = self.run_loop(cycles=3, expected_rc=1)
                self.assertEqual(len(self.bridge.inferences), 2)
                self.assertEqual(len(self.bridge.rpc.submissions), 1)
                self.assertEqual([drain for _, drain in self.bridge.rpc.finishes], [False])
                stopped = [event for event in events if event["phase"] == "stopping"]
                self.assertEqual([event["reason"] for event in stopped], ["rtc_contract_invalid"])
                self.assertTrue(events[-1]["final"])
                self.assertEqual(events[-1]["cycles"], 1)
                self.assertFalse(self.bridge.legacy_executions)

    def test_runtime_backend_change_stops_old_stream_before_fresh_plain_request(self):
        loads = 0

        def runtime_loader(*args):
            nonlocal loads
            loads += 1
            revision = 1 if loads <= 2 else 2
            doc = {"revision": revision, "vla_backend": f"model-{revision}",
                   "vla_uri": f"ws://offline-{revision}:9"}
            return doc, revision, loads != 2

        events, _ = self.run_loop(runtime_loader=runtime_loader)
        # The old runtime's prefetch may already be in flight.  The safety
        # property is that it must never become an RTC inference after the
        # runtime fence, and the new runtime starts with a fresh plain request.
        self.assertFalse(self.bridge.inferences[0]["use_rtc"])
        self.assertEqual(self.bridge.inferences[0]["vla_uri"],
                         "ws://offline-1:9")
        self.assertEqual(self.bridge.inferences[-1]["vla_uri"],
                         "ws://offline-2:9")
        # The key safety property remains: the old-runtime prefetch is never
        # submitted, and the new runtime starts with a fresh plain request.
        self.assertEqual(len(self.bridge.rpc.submissions), 2)
        first = self.bridge.rpc.submissions[0][1]
        second = self.bridge.rpc.submissions[1][1]
        self.assertTrue(second["first_chunk"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        self.assertEqual(self.bridge.rpc.finishes,
                         [(first["session_id"], False), (second["session_id"], True)])

    def test_circuit_open_after_retry_exhaustion_is_a_failed_run(self):
        self.bridge.rpc.reject_all = True
        events, _ = self.run_loop(cycles=10, expected_rc=1)
        failures = [event for event in events if event["phase"] == "cycle_failed"]
        self.assertEqual(len(failures), motion_loop.MAX_CONSECUTIVE_FAILURES)
        stopped = [event for event in events if event["phase"] == "stopping"]
        self.assertEqual([event["reason"] for event in stopped], ["vla_circuit_open"])
        self.assertTrue(events[-1]["final"])

    def test_terminal_episode_stops_without_retry_or_false_task_success(self):
        self.bridge.rpc.reject_all = True
        state = {"episode_id": "finished-episode", "done": True, "success": False,
                 "remaining_steps": 0, "steps": 1000}
        self.bridge.rpc.env_read = mock.Mock(return_value=state)
        events, _ = self.run_loop(cycles=10)
        self.assertEqual(len(self.bridge.rpc.submissions), 1)
        stopped = [event for event in events if event["phase"] == "stopping"]
        self.assertEqual([event["reason"] for event in stopped], ["environment_terminal"])
        self.assertEqual(stopped[0]["environment"], state)
        self.assertFalse(any(event["phase"] == "cycle_failed" for event in events))

    def test_serial_motion_terminal_stops_without_model_circuit_retries(self):
        from cerebellum_robot.robot_rpc import MotionFailed
        self.bridge.rpc.env_read = mock.Mock(return_value={
            'episode_id':'finished-serial','done':True,'success':False})
        self.bridge.vla_execute_prepared = mock.Mock(side_effect=MotionFailed({'error':'episode is terminal'}))
        events, _ = self.run_loop(cycles=10,continuous=False)
        self.assertEqual(self.bridge.vla_execute_prepared.call_count,1)
        self.assertFalse(any(event['phase']=='cycle_failed' for event in events))
        self.assertIn('environment_terminal',[event.get('reason') for event in events])

    def test_terminal_probe_uses_real_robot_rpc_transport_facade(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "robot/src"))
        from cerebellum_robot.robot_rpc import RobotRpc
        rpc = RobotRpc.__new__(RobotRpc)
        rpc.timeout_s = 5
        state = {"episode_id": "native-episode", "done": True, "success": False}
        rpc._stub = SimpleNamespace(env_read=mock.Mock(return_value=state))
        bridge = SimpleNamespace(client=SimpleNamespace(robot=rpc))
        self.assertEqual(motion_loop.terminal_environment_state(bridge), state)
        rpc._stub.env_read.assert_called_once_with("GetState", timeout=1)

    def test_unknown_or_nonterminal_environment_does_not_hide_failure(self):
        for state in ({"episode_id": "live", "done": False},
                      {"episode_id": "live", "done": "true"}, {"done": True}):
            with self.subTest(state=state):
                self.bridge = FakeBridge()
                self.bridge.rpc.reject_all = True
                self.bridge.rpc.env_read = mock.Mock(return_value=state)
                events, _ = self.run_loop(cycles=10, expected_rc=1)
                self.assertEqual(sum(event["phase"] == "cycle_failed" for event in events),
                                 motion_loop.MAX_CONSECUTIVE_FAILURES)

    def test_unreadable_environment_does_not_hide_failure(self):
        self.bridge.rpc.reject_all = True
        self.bridge.rpc.env_read = mock.Mock(side_effect=TimeoutError("environment unavailable"))
        events, _ = self.run_loop(cycles=10, expected_rc=1)
        self.assertEqual(sum(event["phase"] == "cycle_failed" for event in events),
                         motion_loop.MAX_CONSECUTIVE_FAILURES)

    def test_model_failure_is_not_hidden_by_a_finished_environment(self):
        self.bridge.during_infer = mock.Mock(side_effect=RuntimeError("CUDA launch failure"))
        self.bridge.rpc.env_read = mock.Mock(return_value={
            "episode_id": "finished", "done": True})
        events, _ = self.run_loop(cycles=10, expected_rc=1)
        self.bridge.rpc.env_read.assert_not_called()
        self.assertEqual(sum(event["phase"] == "cycle_failed" for event in events),
                         motion_loop.MAX_CONSECUTIVE_FAILURES)

    def test_episode_ending_during_final_drain_preserves_native_outcome(self):
        original = self.bridge.rpc.finish_rtc_stream
        def finish(session_id, *, drain=False):
            receipt = original(session_id, drain=drain)
            return {**receipt, "ok": False, "error": "episode ended"} if drain else receipt
        self.bridge.rpc.finish_rtc_stream = finish
        state = {"episode_id": "finished", "done": True, "success": False}
        self.bridge.rpc.env_read = mock.Mock(return_value=state)
        events, _ = self.run_loop(cycles=1)
        stopped = [event for event in events if event["phase"] == "stopping"]
        self.assertEqual([event["reason"] for event in stopped], ["environment_terminal"])
        self.assertFalse(stopped[0]["environment"]["success"])
        self.assertIn("RTC final drain failed", stopped[0]["last_error"])

    def test_rejected_candidate_recaptures_and_reanchors_without_legacy_execution(self):
        self.bridge.rpc.reject_submission = 2
        self.run_loop()
        self.assertEqual(len(self.bridge.observations), 3)
        self.assertEqual([call["use_rtc"] for call in self.bridge.inferences],
                         [False, True, False])
        self.assertEqual([call[1]["first_chunk"] for call in self.bridge.rpc.submissions],
                         [True, False, True])
        self.assertNotEqual(self.bridge.rpc.submissions[0][1]["session_id"],
                            self.bridge.rpc.submissions[2][1]["session_id"])
        self.assertFalse(self.bridge.legacy_executions)

    def test_prefetch_grounding_timeout_is_bounded_and_single_flight(self):
        entered = threading.Event()
        release = threading.Event()

        def wedged_grounding(*args, **kwargs):
            entered.set()
            release.wait(5)
            return {"prompt": "box", "views": {}, "error": "wedged"}

        try:
            with mock.patch.object(motion_loop, "GROUNDING_TIMEOUT_S", 0.05), \
                    mock.patch.object(motion_loop, "_run_grounding",
                                      side_effect=wedged_grounding):
                events, _ = self.run_loop(cycles=3, grounding_prompt="box")
        finally:
            release.set()
        self.assertTrue(entered.is_set())
        errors = [event for event in events
                  if event["phase"] == "rtc_prefetch_error"]
        self.assertTrue(any(event.get("stage") == "grounding" for event in errors),
                        errors)
        # The still-running timed-out future gates the next prefetch instead
        # of nesting/starvation-spawning another capture/grounding job.
        self.assertTrue(any(event.get("stage") == "grounding_busy"
                            for event in errors), errors)
        self.assertFalse(any(event["phase"] == "rtc_prefetch_fired"
                             for event in events), events)

    def test_legacy_prefetch_cannot_supply_a_newly_continuous_candidate(self):
        class ImmediateTimer:
            def __init__(self, interval, fn, args=()):
                self.fn, self.args = fn, args

            def start(self):
                self.fn(*self.args)

            def cancel(self):
                pass

        legacy = copy.deepcopy(METADATA)
        legacy.pop("cb_rtc", None)
        legacy["rtc"] = {"protocol": "test-legacy"}
        self.bridge.metadata = legacy

        def negotiate_continuous(call):
            if call == 1:
                # The first, legacy-scheduled prefetch learns a continuous
                # contract.  Its candidate belongs to the legacy mode and must
                # not be consumed by the newly continuous next cycle.
                self.bridge.metadata = copy.deepcopy(METADATA)

        self.bridge.during_infer = negotiate_continuous
        events, _ = self.run_loop(cycles=2, timer_type=ImmediateTimer)
        dropped = [event for event in events
                   if event["phase"] == "rtc_prefetch_discarded"]
        self.assertTrue(any("prefetch mode changed" in str(event.get("reason"))
                            for event in dropped), dropped)
        self.assertTrue(self.bridge.rpc.submissions)
        self.assertTrue(self.bridge.rpc.submissions[0][1]["first_chunk"])

    def test_inflight_old_backend_reply_cannot_mutate_the_new_runtime(self):
        old_started = threading.Event()
        release_old = threading.Event()
        old_futures = []
        obsolete_errors = []
        loads = 0

        class RecordingExecutor(ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                future = super().submit(fn, *args, **kwargs)
                if fn.__name__ == "_infer_rtc":
                    old_futures.append(future)
                return future

        class ImmediateTimer:
            def __init__(self, interval, fn, args=()):
                self.fn, self.args = fn, args

            def start(self):
                self.fn(*self.args)

            def cancel(self):
                pass

        def runtime_loader(*args):
            nonlocal loads
            loads += 1
            revision = 1 if loads <= 2 else 2
            return {"revision": revision, "vla_uri": f"ws://offline-{revision}:9"}, revision, loads != 2

        def infer_hook(call):
            if call == 1:
                # Begin with the generic scheduler so its prefetch worker is
                # still in flight when the next cycle switches backends.
                self.bridge.results[0]["metadata"].pop("cb_rtc")
                self.bridge.results[0]["metadata"]["rtc"] = True
            elif call == 2:
                old_started.set()
                if not release_old.wait(2):
                    raise AssertionError("test did not release old inference")
            elif call == 3:
                release_old.set()
                try:
                    old_futures[0].result(timeout=2)
                except motion_loop.rtc_stream.RtcStreamReset as exc:
                    obsolete_errors.append(str(exc))

        execute = self.bridge.vla_execute_prepared

        def wait_for_prefetch(*args, **kwargs):
            if not old_started.wait(2):
                raise AssertionError("old prefetch never started")
            return execute(*args, **kwargs)

        self.bridge.during_infer = infer_hook
        self.bridge.vla_execute_prepared = wait_for_prefetch
        try:
            self.run_loop(runtime_loader=runtime_loader, timer_type=ImmediateTimer,
                          executor_type=RecordingExecutor)
        finally:
            release_old.set()
        self.assertEqual(len(old_futures), 1)
        self.assertEqual(len(obsolete_errors), 1)
        self.assertIn("obsolete runtime epoch", obsolete_errors[0])
        self.assertEqual(len(self.bridge.legacy_executions), 1)
        self.assertEqual(len(self.bridge.rpc.submissions), 1)
        self.assertFalse(self.bridge.inferences[2]["use_rtc"])
        self.assertEqual(self.bridge.inferences[2]["vla_uri"], "ws://offline-2:9")

    def test_handoff_logs_inference_request_id_without_changing_source_contract(self):
        events, _ = self.run_loop()
        handoffs = [e for e in events if e.get("phase") == "rtc_stream_handoff"]
        self.assertEqual(len(handoffs), len(self.bridge.rpc.submissions))
        expected = [result["request_id"] for result in self.bridge.results]
        self.assertEqual([row.get("inference_request_id") for row in handoffs], expected)
        # source_request_id remains the previous handoff id, not the inference id.
        self.assertIsNone(handoffs[0].get("source_request_id"))
        self.assertEqual(handoffs[1].get("source_request_id"), handoffs[0].get("request_id"))
        self.assertNotEqual(handoffs[1].get("source_request_id"),
                            handoffs[1].get("inference_request_id"))
        self.assertEqual(len(self.bridge.rpc.submissions), 2)

    def test_inference_request_id_helper_returns_none_when_absent(self):
        helper = motion_loop.rtc_stream.inference_request_id_from_result
        self.assertIsNone(helper({}))
        self.assertIsNone(helper({"request_id": ""}))
        self.assertIsNone(helper({"request_id": None}))
        self.assertEqual(helper({"request_id": "model-existing"}), "model-existing")


if __name__ == "__main__":
    unittest.main()

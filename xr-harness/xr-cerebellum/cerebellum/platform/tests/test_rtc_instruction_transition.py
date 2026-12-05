"""End-to-end instruction-transition acceptance for CONTINUOUS RTC.

These tests drive the real ``motion_loop.main`` and the real
``rtc_stream.ContinuousRtcSession`` against deterministic fake robot/model/RPC
objects.  No hardware, network or model service is touched.
"""
from __future__ import annotations

import copy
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
import rtc_stream  # noqa: E402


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


def _advance(path):
    def apply(document):
        steps = document["steps"]
        active = document.get("active")
        steps[active - 1]["status"] = "complete"
        if active < len(steps):
            steps[active]["status"] = "active"
            document["active"] = active + 1
        return {"operation": "advance", "active": document.get("active")}
    instruction_plan.mutate(path, apply)


def _hot_edit(path, text):
    instruction_plan.mutate(
        path, lambda document: instruction_plan.edit(
            document, "switch", instruction=text))


def _metadata_revision(path):
    instruction_plan.mutate(
        path, lambda document: document.update({"scene_notes": "metadata only"})
        or {"operation": "metadata"})


def _identity(path):
    return motion_loop.instruction_identity(instruction_plan.load(path))


class FakeRpc:
    """Authoritative in-memory command clock with deterministic hooks."""

    def __init__(self):
        self.state = {}
        self.submissions = []
        self.submit_times = []
        self.finishes = []
        self.exposures = {}
        self.advance_pending = False
        self.before_state = None
        self.after_submit = None
        self.before_submit = None
        self.reject_next = False
        self.windows = []

    def submit_rtc_chunk(self, actions, **kwargs):
        self.submissions.append((copy.deepcopy(actions), dict(kwargs)))
        self.submit_times.append(time.monotonic())
        if self.before_submit is not None:
            self.before_submit(len(self.submissions))
        if self.reject_next:
            self.reject_next = False
            return {
                "ok": False, "active": True,
                "session_id": kwargs["session_id"],
                "request_id": kwargs["request_id"],
                "control_dt_s": kwargs["control_dt_s"],
                "published_steps": self.state.get("published_steps", 0),
                "error": "prefix rejected",
            }
        load = 0 if kwargs["first_chunk"] else self.state["published_steps"]
        origin = kwargs["origin_published_steps"]
        start = 1 if kwargs["first_chunk"] else load - origin + 1
        end = 1 + len(actions) * kwargs["interpolation"]
        self.state = {
            "ok": True, "active": True, "queue_drained": False,
            "session_id": kwargs["session_id"], "request_id": kwargs["request_id"],
            "published_steps": load, "load_published_steps": load,
            "accepted_start": start, "accepted_end": end,
            "remaining_steps": end - start, "error": "",
            "control_dt_s": kwargs["control_dt_s"],
            "sequence": len(self.submissions),
        }
        self.advance_pending = True
        self.windows.append({
            "sequence": len(self.submissions),
            "request_id": kwargs["request_id"],
            "first_command_unix_ms": 1_700_000_000_000 + len(self.submissions) * 100,
            "last_command_unix_ms": 1_700_000_000_050 + len(self.submissions) * 100,
            "executed_steps": 40,
        })
        if self.after_submit is not None:
            self.after_submit(len(self.submissions))
        return dict(self.state)

    def get_rtc_state(self, session_id, *, observation_timestamp_unix_ms=0):
        if self.before_state is not None:
            self.before_state(self)
        if session_id != self.state.get("session_id"):
            return {"ok": True, "active": False, "session_id": session_id}
        if self.advance_pending and self.state["active"]:
            self.state["published_steps"] += 40
            self.state["remaining_steps"] -= 40
            self.advance_pending = False
        result = dict(self.state)
        if observation_timestamp_unix_ms:
            result["observation_clock_valid"] = observation_timestamp_unix_ms in self.exposures
            result["observation_published_steps"] = self.exposures.get(
                observation_timestamp_unix_ms, 0)
        return result

    def finish_rtc_stream(self, session_id, *, drain=False):
        self.finishes.append((session_id, drain, time.monotonic()))
        if self.state.get("session_id") == session_id:
            self.state["active"] = False
        return {"ok": True, "active": False, "session_id": session_id,
                "published_steps": self.state.get("published_steps", 0)}

    def drain_rtc_chunk_windows(self, session_id):
        windows, self.windows = self.windows, []
        return windows


class FakeBridge:
    def supports_continuous_rtc(self):
        return True

    def __init__(self):
        self.config = SimpleNamespace(vla_uri="")
        self.rpc = FakeRpc()
        self.client = SimpleNamespace(robot=self.rpc)
        self.metadata = copy.deepcopy(METADATA)
        self.observations = []
        self.inferences = []
        self.results = []
        self.legacy_executions = []
        self.during_infer = None
        self.session_ref = None

    def robot_obs(self):
        stamp = 1000 + len(self.observations)
        self.rpc.exposures[stamp] = self.rpc.state.get("published_steps", 0)
        observation = {
            "rgb_paths": {}, "timestamp_unix_ms": stamp + 99,
            "metadata": {"camera_front": {"timestamp_unix_ms": stamp}},
        }
        self.observations.append(observation)
        return observation

    def robot_state(self):
        return {}

    def vla_infer(self, instruction, views, state, **kwargs):
        self.inferences.append({
            "instruction": str(instruction),
            "use_rtc": bool(kwargs.get("use_rtc")),
            "rtc": copy.deepcopy(kwargs.get("rtc") or {}),
        })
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

    def vla_execute_prepared(self, actions, instruction, **kwargs):
        self.legacy_executions.append((actions, kwargs))
        return {"motion": {"ok": True, "elapsed_ms": 100.0,
                           "executed_steps": len(actions) * kwargs["interpolation"]}}


class TransitionHarness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.stop = root / "stop"
        self.pause = root / "pause"
        self.takeover = root / "takeover"
        self.hold = root / "hold"
        self.plan_path = str(root / "plan.json")
        self.bridge = FakeBridge()
        self.session_refs = []
        self.submit_results = []
        self.timers = []

    def tearDown(self):
        for timer in self.timers:
            timer.cancel()

    def run_loop(self, *, cycles=2, after_submit=None, plan_instructions=None,
                 expect_rc=0):
        if plan_instructions is not None:
            instruction_plan.create(
                self.plan_path, "goal", plan_instructions, True)
        argv = ["motion_loop.py", "offline task", "--cycles", str(cycles),
                "--vla-rtc", "--stop-file", str(self.stop),
                "--pause-file", str(self.pause),
                "--takeover-file", str(self.takeover),
                "--hold-file", str(self.hold),
                "--plan-file", self.plan_path, "--runtime-file", ""]
        output = io.StringIO()
        original_submit = rtc_stream.ContinuousRtcSession.submit_and_wait

        def wrapped(session, result, instruction, **kwargs):
            self.session_refs.append(session)
            self.bridge.session_ref = session
            submitted = original_submit(session, result, instruction, **kwargs)
            self.submit_results.append(submitted)
            if after_submit is not None and not submitted.get("instruction_transition"):
                after_submit(session, submitted, len(self.submit_results))
            return submitted

        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(motion_loop, "load_config", return_value=self.bridge.config),
            mock.patch.object(motion_loop, "ToolsetBridge", return_value=self.bridge),
            mock.patch.object(motion_loop, "warmup_vla_connection", return_value=None),
            mock.patch.object(rtc_stream.ContinuousRtcSession,
                              "submit_and_wait", wrapped),
            mock.patch.dict(os.environ, {
                "CEREBELLUM_VLA_WARMUP": "0",
                "CEREBELLUM_RTC_CONTINUOUS": "1",
                "CEREBELLUM_ATTEMPT_TIMEOUT_S": "0",
                "CEREBELLUM_GROUNDING_PROMPT": "",
            }),
            mock.patch.object(motion_loop, "_load_runtime_overrides",
                              side_effect=lambda *args: (None, None, False)),
            redirect_stdout(output),
        ):
            rc = motion_loop.main()
        self.assertEqual(rc, expect_rc)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        return events

    @staticmethod
    def events(events, phase):
        return [event for event in events if event.get("phase") == phase]

    def submissions(self):
        return [kwargs for _, kwargs in self.bridge.rpc.submissions]

    def assert_one_session(self):
        session_ids = {kwargs["session_id"] for kwargs in self.submissions()}
        self.assertEqual(len(session_ids), 1, session_ids)
        return session_ids.pop()

    def assert_soft_chain(self, events):
        """No finish/cancel may appear before the final normal drain."""
        finishes = self.bridge.rpc.finishes
        self.assertEqual(len(finishes), 1, finishes)
        self.assertTrue(finishes[0][1], "final close must be a normal drain")
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertEqual(len(stopped), 1, stopped)
        self.assertTrue(stopped[0]["drain"])
        submissions = self.submissions()
        for index in range(1, len(submissions)):
            self.assertFalse(submissions[index]["first_chunk"])
            self.assertEqual(
                submissions[index]["source_request_id"],
                submissions[index - 1]["request_id"])
        handoffs = self.events(events, "rtc_stream_handoff")
        loads = [event["load_published_steps"] for event in handoffs]
        self.assertEqual(loads, sorted(loads))
        self.assertEqual(len({event["session_id"] for event in handoffs}), 1)

    def test_step_advance_hot_edit_and_correction_share_one_session(self):
        def after_submit(_session, _result, count):
            if count == 1:
                _advance(self.plan_path)
            elif count == 2:
                document = instruction_plan.load(self.plan_path)
                instruction_plan.inject_correction(
                    self.plan_path, document, "fix the mistake", "mistake", 3)
            elif count == 3:
                document = instruction_plan.load(self.plan_path)
                instruction_plan.clear_correction(self.plan_path, document)
            elif count == 4:
                _hot_edit(self.plan_path, "step two edited")

        events = self.run_loop(
            cycles=5, after_submit=after_submit,
            plan_instructions=["step one", "step two"])
        session_id = self.assert_one_session()
        self.assert_soft_chain(events)

        submissions = self.submissions()
        self.assertEqual(
            [item["instruction"] for item in submissions],
            ["step one", "step two", "fix the mistake", "step two",
             "step two edited"])
        self.assertEqual([item["first_chunk"] for item in submissions],
                         [True, False, False, False, False])
        self.assertTrue(all(item["session_id"] == session_id for item in submissions))

        applied = self.events(events, "rtc_instruction_transition_applied")
        self.assertGreaterEqual(len(applied), 4, applied)
        self.assertTrue(all(event["session_id"] == session_id for event in applied))
        self.assertTrue(all(event["source_request_id"] for event in applied))

        windows = self.events(events, "rtc_chunk_window")
        self.assertEqual(
            [event["instruction"] for event in windows],
            ["step one", "step two", "fix the mistake", "step two",
             "step two edited"])
        # Old measured windows keep their own identity.
        self.assertEqual(windows[0]["instruction"], "step one")
        self.assertEqual(windows[-1]["instruction"], "step two edited")

    def test_edit_during_inference_discards_stale_candidate(self):
        def during_infer(call):
            if call == 2:
                _hot_edit(self.plan_path, "B")

        self.bridge.during_infer = during_infer
        events = self.run_loop(cycles=2, plan_instructions=["A", "B"])
        self.assertEqual([item["instruction"] for item in self.bridge.inferences],
                         ["A", "A", "B"])
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["A", "B"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        deferred = self.events(events, "cycle_instruction_transition_deferred")
        self.assertEqual(len(deferred), 1, deferred)
        self.assertEqual(deferred[0]["new"]["instruction"], "B")
        self.assertFalse(self.events(events, "cycle_failed"))

    def test_edit_during_cadence_breaks_wait_without_stop(self):
        armed = {"value": False}

        def before_state(rpc):
            if not armed["value"] and len(rpc.submissions) == 1:
                armed["value"] = True
                _hot_edit(self.plan_path, "B")

        self.bridge.rpc.before_state = before_state
        events = self.run_loop(cycles=2, plan_instructions=["A", "B"])
        self.assertEqual([item["instruction"] for item in self.bridge.inferences],
                         ["A", "B"])
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["A", "B"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        self.assertTrue(self.submit_results[0].get("instruction_transition"))
        self.assertEqual(
            len(self.events(events, "cycle_instruction_transition")), 1)
        applied = self.events(events, "rtc_instruction_transition_applied")
        self.assertEqual(applied[-1]["new"]["instruction"], "B")

    def test_rapid_a_b_c_coalesces_to_latest_and_never_submits_stale(self):
        def during_infer(call):
            if call != 2:
                return
            session = self.bridge.session_ref
            # Product order: the Plan revision is committed before the monitor
            # can broadcast the matching transition.  Requesting first made the
            # B request carry the old revision, so a later B read looked newer
            # than the already-queued C request and was re-emitted.
            _hot_edit(self.plan_path, "B")
            hot = _identity(self.plan_path)
            hot.update({"instruction": "B"})
            session.request_transition(hot, reason="instruction_changed",
                                       source="test_monitor")
            _hot_edit(self.plan_path, "C")
            latest = _identity(self.plan_path)
            latest.update({"instruction": "C"})
            session.request_transition(latest, reason="instruction_changed",
                                       source="test_monitor")

        self.bridge.during_infer = during_infer
        events = self.run_loop(cycles=2, plan_instructions=["A", "X"])
        self.assertEqual([item["instruction"] for item in self.bridge.inferences],
                         ["A", "A", "C"])
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["A", "C"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        requested = self.events(events, "rtc_instruction_transition_requested")
        self.assertEqual([event["new"]["instruction"] for event in requested[:2]],
                         ["B", "C"])
        # The later revalidation only advances the revision of the same C
        # instruction; it must not emit another transition request.
        self.assertEqual(len(requested), 2, requested)
        applied = self.events(events, "rtc_instruction_transition_applied")
        self.assertEqual(applied[-1]["new"]["instruction"], "C")
        self.assertFalse(any(item["instruction"] == "B"
                             for item in self.submissions()))

    def test_a_b_a_revert_reconciles_queued_monitor_request(self):
        def after_submit(session, _result, count):
            if count != 1:
                return
            # The monitor saw B and queued it, then the operator reverted to A
            # before the foreground reached its next submission.
            _hot_edit(self.plan_path, "B")
            session.request_transition(
                _identity(self.plan_path),
                reason="instruction_changed",
                source="test_monitor",
            )
            self.assertIsNotNone(session.pending_transition())
            _hot_edit(self.plan_path, "A")

        events = self.run_loop(
            cycles=2, after_submit=after_submit,
            plan_instructions=["A", "B"])
        # A must be submitted again, not rejected forever because the stale
        # pending B disagrees with the reverted cycle identity.
        submissions = self.submissions()
        self.assertEqual([item["instruction"] for item in submissions],
                         ["A", "A"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        cancelled = self.events(events, "rtc_instruction_transition_cancelled")
        self.assertTrue(cancelled, events)
        self.assertEqual(cancelled[-1]["new"]["instruction"], "A")
        self.assertEqual(cancelled[-1]["old"]["instruction"], "B")
        self.assertFalse(self.events(events, "rtc_instruction_transition_degraded"))
        self.assertFalse(self.events(events, "cycle_failed"))
        self.assertFalse(any(item["instruction"] == "B"
                             for item in submissions))

    def test_delayed_monitor_callback_cannot_overwrite_newer_instruction(self):
        def during_infer(call):
            if call != 2:
                return
            session = self.bridge.session_ref
            # This snapshot was observed before the foreground saw C, but its
            # delivery is delayed until after the newer request was queued.
            delayed = _identity(self.plan_path)
            delayed.update({"instruction": "B"})
            _hot_edit(self.plan_path, "C")
            latest = _identity(self.plan_path)
            session.request_transition(
                latest, reason="instruction_changed", source="test_foreground")
            session.request_transition(
                delayed, reason="instruction_changed", source="delayed_monitor")

        self.bridge.during_infer = during_infer
        events = self.run_loop(cycles=2, plan_instructions=["A", "X"])
        self.assertEqual([item["instruction"] for item in self.bridge.inferences],
                         ["A", "A", "C"])
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["A", "C"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        ignored = self.events(events, "rtc_instruction_transition_ignored")
        self.assertTrue(ignored, events)
        self.assertEqual(ignored[-1]["reason"], "older_than_pending")
        self.assertEqual(ignored[-1]["new"]["instruction"], "B")
        applied = self.events(events, "rtc_instruction_transition_applied")
        self.assertEqual(applied[-1]["new"]["instruction"], "C")
        self.assertFalse(any(item["instruction"] == "B"
                             for item in self.submissions()))

    def test_same_text_different_goal_is_a_real_transition(self):
        def after_submit(_session, _result, count):
            if count == 1:
                _advance(self.plan_path)

        events = self.run_loop(
            cycles=2, after_submit=after_submit,
            plan_instructions=["same text", "same text"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["same text", "same text"])
        requested = self.events(events, "rtc_instruction_transition_requested")
        self.assertTrue(requested)
        self.assertNotEqual(requested[-1]["old"]["goal_id"],
                            requested[-1]["new"]["goal_id"])
        handoffs = self.events(events, "rtc_stream_handoff")
        self.assertNotEqual(handoffs[0]["goal_id"], handoffs[-1]["goal_id"])

    def test_metadata_only_revision_does_not_stop_or_reinfer(self):
        def during_infer(call):
            if call == 2:
                _metadata_revision(self.plan_path)

        self.bridge.during_infer = during_infer
        events = self.run_loop(cycles=2, plan_instructions=["A", "B"])
        self.assertEqual([item["instruction"] for item in self.bridge.inferences],
                         ["A", "A"])
        self.assertEqual([item["instruction"] for item in self.submissions()],
                         ["A", "A"])
        self.assert_one_session()
        self.assert_soft_chain(events)
        self.assertFalse(self.events(events, "rtc_instruction_transition_requested"))
        self.assertTrue(self.events(events, "rtc_instruction_revision_advanced"))
        handoffs = self.events(events, "rtc_stream_handoff")
        self.assertGreater(handoffs[-1]["commit_plan_revision"],
                           handoffs[0]["plan_revision"])

    def test_stop_during_cadence_confirms_stop_and_blocks_next_submit(self):
        armed = {"value": False}

        def before_submit(count):
            if not armed["value"] and count == 1:
                armed["value"] = True
                self.stop.write_text("stop", encoding="utf-8")

        self.bridge.rpc.before_submit = before_submit
        events = self.run_loop(cycles=2, plan_instructions=["A", "B"])
        self.assertEqual(len(self.submissions()), 1)
        self.assertEqual(len(self.bridge.rpc.finishes), 1)
        self.assertFalse(self.bridge.rpc.finishes[0][1])
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertEqual(stopped[-1]["reason"], "stop_sentinel")

    def test_pause_during_cadence_is_hard_and_cold_restarts(self):
        armed = {"value": False}

        def before_submit(count):
            if not armed["value"] and count == 1:
                armed["value"] = True
                self.pause.write_text("pause", encoding="utf-8")
                timer = threading.Timer(0.25, self.pause.unlink)
                timer.daemon = True
                timer.start()
                self.timers.append(timer)

        self.bridge.rpc.before_submit = before_submit
        events = self.run_loop(cycles=1, plan_instructions=["A", "B"])
        submissions = self.submissions()
        self.assertEqual(len(submissions), 2, submissions)
        self.assertNotEqual(submissions[0]["session_id"],
                            submissions[1]["session_id"])
        self.assertTrue(submissions[1]["first_chunk"])
        self.assertFalse(submissions[1]["source_request_id"])
        self.assertEqual([drain for _, drain, _ in self.bridge.rpc.finishes],
                         [False, True])
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertEqual(stopped[0]["reason"], "pause_sentinel")
        self.assertTrue(self.events(events, "paused_enter"))

    def test_takeover_during_cadence_is_hard_and_cold_restarts(self):
        armed = {"value": False}

        def before_submit(count):
            if not armed["value"] and count == 1:
                armed["value"] = True
                self.takeover.write_text("takeover", encoding="utf-8")
                timer = threading.Timer(0.25, self.takeover.unlink)
                timer.daemon = True
                timer.start()
                self.timers.append(timer)

        self.bridge.rpc.before_submit = before_submit
        events = self.run_loop(cycles=1, plan_instructions=["A", "B"])
        submissions = self.submissions()
        self.assertEqual(len(submissions), 2, submissions)
        self.assertNotEqual(submissions[0]["session_id"],
                            submissions[1]["session_id"])
        self.assertTrue(submissions[1]["first_chunk"])
        self.assertEqual([drain for _, drain, _ in self.bridge.rpc.finishes],
                         [False, True])
        self.assertTrue(self.events(events, "takeover_hold_enter"))
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertEqual(stopped[0]["reason"], "takeover")

    def test_drained_queue_during_transition_stops_then_cold_restarts(self):
        armed = {"value": False}

        def before_state(rpc):
            if not armed["value"] and len(rpc.submissions) == 1:
                armed["value"] = True
                _hot_edit(self.plan_path, "B")
                rpc.state["queue_drained"] = True
                rpc.state["active"] = False

        self.bridge.rpc.before_state = before_state
        events = self.run_loop(cycles=2, plan_instructions=["A", "B"])
        submissions = self.submissions()
        # A: old session.  The drained old queue is stopped (no extra cycle is
        # consumed), then B cold-starts and continues on the new session.
        self.assertEqual(len(submissions), 3, submissions)
        self.assertNotEqual(submissions[0]["session_id"],
                            submissions[1]["session_id"])
        self.assertEqual(submissions[1]["session_id"],
                         submissions[2]["session_id"])
        self.assertEqual([item["first_chunk"] for item in submissions],
                         [True, True, False])
        self.assertEqual([item["instruction"] for item in submissions],
                         ["A", "B", "B"])
        self.assertEqual(submissions[2]["source_request_id"],
                         submissions[1]["request_id"])
        self.assertEqual([drain for _, drain, _ in self.bridge.rpc.finishes],
                         [False, True])
        # The cold restart must be after the old session's stop was confirmed.
        self.assertLess(self.bridge.rpc.finishes[0][2],
                        self.bridge.rpc.submit_times[1])
        degraded = self.events(events, "rtc_instruction_transition_degraded")
        self.assertEqual(degraded[-1]["reason"], "queue_drained_before_transition")
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertIn("instruction_transition_queue_drained",
                      [event["reason"] for event in stopped])

    def test_rejected_handoff_stops_with_explicit_degradation(self):
        def after_submit(_session, _result, count):
            if count == 1:
                _hot_edit(self.plan_path, "B")
                self.bridge.rpc.reject_next = True

        events = self.run_loop(
            cycles=2, after_submit=after_submit,
            plan_instructions=["A", "B"])
        submissions = self.submissions()
        self.assertEqual([item["instruction"] for item in submissions],
                         ["A", "B", "B"])
        self.assertEqual([item["first_chunk"] for item in submissions],
                         [True, False, True])
        # The rejected B attempt belongs to the old session; only the cold
        # restart after the confirmed stop gets a new one.
        self.assertEqual(submissions[0]["session_id"],
                         submissions[1]["session_id"])
        self.assertNotEqual(submissions[1]["session_id"],
                            submissions[2]["session_id"])
        self.assertEqual([drain for _, drain, _ in self.bridge.rpc.finishes],
                         [False, True])
        degraded = self.events(events, "rtc_instruction_transition_degraded")
        self.assertEqual(degraded[-1]["reason"],
                         "instruction_transition_load_rejected")
        stopped = self.events(events, "rtc_stream_stopped")
        self.assertIn("instruction_transition_load_rejected",
                      [event["reason"] for event in stopped])

    def test_transition_watchdog_stops_when_no_new_chunk_commits(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)
        session.request_transition(
            {"instruction": "B", "mode": "step", "goal_id": "g2",
             "step_id": 2, "correction_episode": None, "revision": 1},
            reason="instruction_changed", source="test")
        deadline = time.monotonic() + 4.0
        while session.session_id() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(session.session_id(), "")
        self.assertEqual(self.rpc.finishes[-1][1], False)
        logs = [event for event, _ in self.events]
        self.assertIn("rtc_instruction_transition_degraded", logs)
        with self.assertRaisesRegex(rtc_stream.RtcStreamReset,
                                    "instruction transition timed out"):
            session.check_queue()

    def guided_result(self, context):
        delay = context["prefix_steps"] // 5
        return {
            "metadata": copy.deepcopy(METADATA),
            "action_pred": [[float(i)] + [0.0] * 13 for i in range(32)],
            "rtc_sent": True, "rtc_mode": "training_time",
            "rtc_inference_delay": delay,
            "rtc_stream_context": dict(context),
            "rtc_validation": {
                "checked": True, "ok": True, "protocol": "cb_rtc_v1",
                "effective_delay": delay, "prefix_rows": delay + 1,
                "source_phase_ns": 0,
            },
        }

    def test_late_ack_keeps_old_identity_and_next_chunk_uses_new(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 1}
        identity_c = {"instruction": "C", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 2}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a,
                                cycle=1)

        def before_submit(count):
            if count == 2:
                # Lands after the pre-submit revalidation but before the ACK:
                # the ACK commits B, while C remains desired for the next cycle.
                session.request_transition(
                    identity_c, reason="instruction_changed", source="race_test")

        self.rpc.before_submit = before_submit
        context_a = self.first_context()
        second = session.submit_and_wait(
            self.guided_result(context_a), "B", identity=identity_b, cycle=2)
        self.assertEqual(second["instruction_transition"]["identity"]["instruction"],
                         "C")
        handoffs = [fields for event, fields in self.events
                    if event == "rtc_stream_handoff"]
        self.assertEqual(handoffs[-1]["instruction"], "B")
        superseded = [fields for event, fields in self.events
                      if event == "rtc_instruction_transition_superseded"]
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["committed"]["instruction"], "B")
        self.assertEqual(superseded[0]["desired"]["instruction"], "C")

        self.rpc.before_submit = None
        context_b = self.first_context()
        third = session.submit_and_wait(
            self.guided_result(context_b), "C", identity=identity_c, cycle=3)
        self.assertIsNone(third.get("instruction_transition"))
        handoffs = [fields for event, fields in self.events
                    if event == "rtc_stream_handoff"]
        self.assertEqual(handoffs[-1]["instruction"], "C")
        self.assertTrue(handoffs[-1]["source_request_id"])
        applied = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_applied"]
        self.assertEqual(applied[-1]["new"]["instruction"], "C")
        session.stop("test_complete")
        windows = [fields for event, fields in self.events
                   if event == "rtc_chunk_window"]
        self.assertEqual([item["instruction"] for item in windows],
                         ["A", "B", "C"])

    def test_delayed_callback_cannot_replace_newer_pending(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 1,
                      "snapshot_seq": rtc_stream.next_identity_snapshot()}
        identity_c = {"instruction": "C", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 2,
                      "snapshot_seq": rtc_stream.next_identity_snapshot()}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a,
                                cycle=1)

        session.request_transition(
            identity_c, reason="instruction_changed", source="foreground")
        session.request_transition(
            identity_b, reason="instruction_changed", source="delayed_monitor")
        pending = session.pending_transition()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["identity"]["instruction"], "C")
        ignored = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_ignored"]
        self.assertEqual(len(ignored), 1)
        self.assertEqual(ignored[0]["reason"], "older_than_pending")
        self.assertEqual(ignored[0]["new"]["instruction"], "B")

        context = self.first_context()
        result = session.submit_and_wait(
            self.guided_result(context), "C", identity=identity_c, cycle=2)
        self.assertIsNone(result.get("instruction_transition"))
        handoffs = [fields for event, fields in self.events
                    if event == "rtc_stream_handoff"]
        self.assertEqual(handoffs[-1]["instruction"], "C")
        self.assertFalse(any(fields["instruction"] == "B"
                             for fields in handoffs))

        # Even after C is physically committed, a delayed B callback must not
        # become the next desired instruction by arriving late.
        session.request_transition(
            identity_b, reason="instruction_changed", source="delayed_monitor")
        self.assertIsNone(session.pending_transition())
        ignored = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_ignored"]
        self.assertEqual(ignored[-1]["reason"], "older_than_applied")
        self.assertEqual(ignored[-1]["new"]["instruction"], "B")

    def test_shared_revision_correction_snapshots_use_observation_order(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)

        # Corrections can advance the desired episode without a fresh Plan
        # revision.  Observation order, not revision equality, must decide.
        first = {
            "instruction": "fix old", "mode": "correction", "goal_id": "g1",
            "step_id": 1, "correction_episode": 1, "revision": 1,
            "snapshot_seq": rtc_stream.next_identity_snapshot(),
        }
        second = {
            "instruction": "fix new", "mode": "correction", "goal_id": "g1",
            "step_id": 1, "correction_episode": 2, "revision": 1,
            "snapshot_seq": rtc_stream.next_identity_snapshot(),
        }
        session.request_transition(
            second, reason="instruction_changed", source="foreground")
        session.request_transition(
            first, reason="instruction_changed", source="delayed_monitor")
        pending = session.pending_transition()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["identity"]["correction_episode"], 2)
        self.assertEqual(pending["identity"]["instruction"], "fix new")
        ignored = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_ignored"]
        self.assertEqual(len(ignored), 1)
        self.assertEqual(ignored[0]["reason"], "older_than_pending")

    def test_revert_cancellation_is_logged_and_stale_revert_is_ignored(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 1,
                      "snapshot_seq": rtc_stream.next_identity_snapshot()}
        stale_revert = {
            "instruction": "A", "mode": "step", "goal_id": "g1",
            "step_id": 1, "correction_episode": None, "revision": 0,
            "snapshot_seq": identity_a.get("snapshot_seq"),
        }
        newer_revert = {
            "instruction": "A", "mode": "step", "goal_id": "g1",
            "step_id": 1, "correction_episode": None, "revision": 2,
            "snapshot_seq": rtc_stream.next_identity_snapshot(),
        }
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)

        session.request_transition(
            identity_b, reason="instruction_changed", source="monitor")
        # A delayed old A snapshot must not cancel the newer B request.
        session.request_transition(
            stale_revert, reason="instruction_reverted",
            source="delayed_monitor")
        self.assertEqual(
            session.pending_transition()["identity"]["instruction"], "B")

        session.request_transition(
            newer_revert, reason="instruction_reverted", source="foreground")
        self.assertIsNone(session.pending_transition())
        cancelled = [fields for event, fields in self.events
                     if event == "rtc_instruction_transition_cancelled"]
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["old"]["instruction"], "B")
        self.assertEqual(cancelled[0]["new"]["instruction"], "A")

    def test_submit_reconcile_cancels_stale_pending_on_revert(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 1}
        revert_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                    "step_id": 1, "correction_episode": None, "revision": 2}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)
        session.request_transition(
            identity_b, reason="instruction_changed", source="monitor")

        # No foreground callback reconciled B before submission; the pre-RPC
        # revalidation still sees the reverted A and must cancel B rather than
        # rejecting A until the watchdog expires.
        context = self.first_context()
        result = session.submit_and_wait(
            self.guided_result(context), "A", identity=revert_a,
            revalidate=lambda: dict(revert_a), cycle=2)
        self.assertIsNone(result.get("instruction_transition"))
        self.assertIsNone(session.pending_transition())
        cancelled = [fields for event, fields in self.events
                     if event == "rtc_instruction_transition_cancelled"]
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["old"]["instruction"], "B")
        self.assertEqual(cancelled[0]["new"]["instruction"], "A")
        handoffs = [fields for event, fields in self.events
                    if event == "rtc_stream_handoff"]
        self.assertEqual(handoffs[-1]["instruction"], "A")

    def test_watchdog_claim_blocks_inflight_ack_from_publishing_transition(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 1}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)
        session.request_transition(
            identity_b, reason="instruction_changed", source="test")
        with session._lock:
            session._transition_deadline = time.monotonic() - 1.0
        pending = session.pending_transition()
        self.assertIsNotNone(pending)

        in_rpc = threading.Event()
        allow_ack = threading.Event()
        degraded_logged = threading.Event()
        allow_stop = threading.Event()
        outcome = {}

        def before_submit(count):
            if count == 2:
                in_rpc.set()
                self.assertTrue(allow_ack.wait(2.0))

        def log_event(event, **fields):
            if event == "rtc_instruction_transition_degraded":
                degraded_logged.set()
                allow_stop.wait(2.0)
            self.events.append((event, fields))

        def submit():
            context = self.first_context()
            try:
                session.submit_and_wait(
                    self.guided_result(context), "B", identity=identity_b)
                outcome["submit"] = "accepted"
            except Exception as exc:  # noqa: BLE001 - asserted below
                outcome["submit"] = exc

        self.rpc.before_submit = before_submit
        session.log = log_event
        submitter = threading.Thread(target=submit, daemon=True)
        submitter.start()
        self.assertTrue(in_rpc.wait(2.0))
        degrader = threading.Thread(
            target=session._degrade_transition, args=(pending,), daemon=True)
        degrader.start()
        self.assertTrue(degraded_logged.wait(2.0))
        # The ACK is now in flight.  The watchdog has claimed the terminal
        # outcome but has not stopped the session yet.
        allow_ack.set()
        submitter.join(2.0)
        allow_stop.set()
        degrader.join(2.0)
        self.assertFalse(submitter.is_alive())
        self.assertFalse(degrader.is_alive())
        self.assertIsInstance(outcome.get("submit"), rtc_stream.RtcStreamReset)
        applied = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_applied"]
        self.assertFalse(applied)
        self.assertEqual(session.session_id(), "")
        self.assertEqual(self.rpc.finishes[-1][1], False)

    def test_stop_failure_keeps_ownership_and_blocks_cold_restart(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a)
        old_id = session.session_id()
        original = self.rpc.finish_rtc_stream

        def unconfirmed(session_id, *, drain=False):
            return {"ok": False, "active": True, "session_id": session_id,
                    "error": "not yet stopped"}

        self.rpc.finish_rtc_stream = unconfirmed
        try:
            with self.assertRaisesRegex(rtc_stream.RtcStreamReset,
                                        "stop not confirmed"):
                session.stop("operator_stop")
            self.assertEqual(session.session_id(), old_id)
            before = len(self.rpc.submissions)
            with self.assertRaises(rtc_stream.RtcStreamReset):
                session.submit_and_wait(self.cold_result(), "B",
                                        identity=identity_a)
            self.assertEqual(len(self.rpc.submissions), before)
        finally:
            self.rpc.finish_rtc_stream = original
            session.stop("cleanup")
        self.assertEqual(session.session_id(), "")

    def new_session(self):
        self.rpc = FakeRpc()
        self.events = []
        self.session = rtc_stream.ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, initial_delay=5,
        )
        self.session.configure(self.cold_result(), control_dt_s=0.00674,
                               interpolation=5)
        self.addCleanup(self.session.close)
        return self.session

    @staticmethod
    def cold_result():
        return {
            "metadata": copy.deepcopy(METADATA),
            "action_pred": [[float(i)] + [0.0] * 13 for i in range(32)],
            "rtc_sent": False, "rtc_mode": "training_time",
            "rtc_inference_delay": None,
            "rtc_validation": {
                "checked": True, "ok": True, "protocol": "cb_rtc_v1",
                "effective_delay": 0, "prefix_rows": 0, "source_phase_ns": 0,
            },
        }

    def first_context(self):
        self.rpc.observed = 10
        self.rpc.exposures[123] = self.rpc.state.get("published_steps", 0)
        return self.session.request_spec(observation_timestamp_unix_ms=123)["stream"]


    def test_transition_audit_has_request_ack_and_measured_window_linkage(self):
        session = self.new_session()
        identity_a = {"instruction": "A", "mode": "step", "goal_id": "g1",
                      "step_id": 1, "correction_episode": None, "revision": 0}
        identity_b = {"instruction": "B", "mode": "step", "goal_id": "g2",
                      "step_id": 1, "correction_episode": None, "revision": 1}
        session.submit_and_wait(self.cold_result(), "A", identity=identity_a,
                                cycle=1)
        session.request_transition(
            identity_b, reason="instruction_changed", source="audit_test")
        context = self.first_context()
        session.submit_and_wait(self.guided_result(context), "B",
                                identity=identity_b, cycle=2)
        session.stop("audit_complete")

        requested = [fields for event, fields in self.events
                     if event == "rtc_instruction_transition_requested"]
        applied = [fields for event, fields in self.events
                   if event == "rtc_instruction_transition_applied"]
        windows = [fields for event, fields in self.events
                   if event == "rtc_chunk_window"]
        self.assertTrue(requested)
        self.assertIsInstance(requested[-1]["requested_at_unix_ms"], int)
        self.assertTrue(applied)
        self.assertIsInstance(applied[-1]["requested_at_unix_ms"], int)
        self.assertIsInstance(applied[-1]["ack_received_at_unix_ms"], int)
        self.assertGreaterEqual(applied[-1]["ack_received_at_unix_ms"],
                               applied[-1]["requested_at_unix_ms"])
        self.assertEqual(applied[-1]["cycle"], 2)
        self.assertTrue(windows)
        # The measured window keeps the accepted load request/session linkage;
        # replay can join ACK → first physical command without guessing.
        self.assertEqual(windows[-1]["load_request_id"],
                         applied[-1]["request_id"])
        self.assertEqual(windows[-1]["session_id"],
                         applied[-1]["session_id"])
        self.assertTrue(windows[-1]["exec_first_unix_ms"])
        self.assertTrue(windows[-1]["exec_last_unix_ms"])


if __name__ == "__main__":
    unittest.main()

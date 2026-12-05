"""Offline client handoff tests; no model, RPC server, or robot needed."""
from __future__ import annotations

import itertools
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rtc_stream import (  # noqa: E402
    ContinuousRtcSession,
    RtcStreamContractError,
    RtcStreamReset,
    observation_timestamp_ms,
    supports_continuous_rtc,
)


METADATA = {"cb_rtc": {
    "version": 1, "enabled": True, "r_repr": "master", "pin": "row",
    "execution_requires": "dense_rtc_v1",
    "training_d_includes_row_zero": True,
    "mode": "training_time",
    "action_dt_s": 0.0337,
}}


def result(rows=32, *, context=None):
    delay = context["prefix_steps"] // 5 if context else 0
    out = {
        "metadata": {"cb_rtc": dict(METADATA["cb_rtc"])},
        "action_pred": [[float(i)] + [0.0] * 13 for i in range(rows)],
        "rtc_sent": bool(context), "rtc_mode": "training_time",
        "rtc_inference_delay": delay if context else None,
        "rtc_validation": {
            "checked": True, "ok": True, "protocol": "cb_rtc_v1",
            "effective_delay": delay, "prefix_rows": delay + 1 if context else 0,
            "source_phase_ns": 0,
        },
    }
    if context is not None:
        out["rtc_stream_context"] = context
    return out


class FakeRpc:
    """An authoritative command clock with controllable load acknowledgement."""

    def __init__(self):
        self.state = {}
        self.submissions = []
        self.finishes = []
        self.advance = 8
        self.observed = None
        self.observation_valid = True
        self.before_submit = None
        self.ack_mutator = None
        self.timeout_after_load = False
        self.reject = ""
        self.windows = []
        self.before_get = None
        self.finish_error = ""
        self.ack_timings = None

    def submit_rtc_chunk(self, actions, **kwargs):
        self.submissions.append((actions, dict(kwargs)))
        if self.before_submit:
            self.before_submit()
        if self.reject:
            return {**self.state, "ok": False, "active": True, "error": self.reject,
                    "request_id": kwargs["request_id"], "published_authoritative": True}
        first = kwargs["first_chunk"]
        load = 0 if first else self.state["published_steps"]
        origin = kwargs["origin_published_steps"]
        end = 1 + len(actions) * kwargs["interpolation"]
        start = 1 if first else load - origin + 1
        self.state = {
            "ok": True, "active": True, "queue_drained": False,
            "session_id": kwargs["session_id"], "request_id": kwargs["request_id"],
            "published_steps": load, "load_published_steps": load,
            "accepted_start": start, "accepted_end": end,
            "remaining_steps": end - start, "control_dt_s": kwargs["control_dt_s"],
            "error": "",
        }
        if self.timeout_after_load:
            raise TimeoutError("load succeeded but the response was lost")
        ack = dict(self.state)
        if self.ack_timings is not None:
            ack["timings_ms"] = dict(self.ack_timings)
        if self.ack_mutator:
            self.ack_mutator(ack)
        return ack

    def get_rtc_state(self, session_id, *, observation_timestamp_unix_ms=0):
        if self.before_get:
            self.before_get()
        if not self.state or self.state.get("session_id") != session_id:
            return {"ok": True, "active": False, "session_id": session_id}
        if self.state["active"] and not self.state["queue_drained"]:
            self.state["published_steps"] += self.advance
            self.state["remaining_steps"] -= self.advance
        status = dict(self.state)
        if observation_timestamp_unix_ms:
            status["observation_clock_valid"] = self.observation_valid
            status["observation_published_steps"] = (
                self.observed if self.observed is not None else status["published_steps"]
            )
        return status

    def drain_rtc_chunk_windows(self, session_id):
        windows, self.windows = self.windows, []
        return windows

    def finish_rtc_stream(self, session_id, *, drain=False):
        self.finishes.append((session_id, drain))
        if self.state.get("session_id") == session_id:
            self.state["active"] = False
        return {"ok": not bool(self.finish_error), "active": False,
                "session_id": session_id,
                "published_steps": self.state.get("published_steps", 0),
                "error": self.finish_error}


class ContinuousRtcTests(unittest.TestCase):
    def setUp(self):
        self.rpc = FakeRpc()
        self.events = []
        self.session = ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, initial_delay=5,
        )
        self.session.configure(result(), control_dt_s=0.00674, interpolation=5)
        self.addCleanup(self.session.close)

    def start(self):
        self.session.submit_and_wait(result(), "test")

    def context(self, observed=10):
        self.rpc.observed = observed
        return self.session.request_spec(observation_timestamp_unix_ms=123)["stream"]

    def test_enables_only_explicit_training_dense_row_zero_contract(self):
        self.assertTrue(supports_continuous_rtc(METADATA))
        self.assertFalse(supports_continuous_rtc({"rtc": {"rtc_mode": "training_time"}}))
        self.assertFalse(supports_continuous_rtc({"cb_rtc": {
            **METADATA["cb_rtc"], "training_d_includes_row_zero": False,
        }}))

    def test_front_exposure_timestamp_precedes_observation_read_time(self):
        self.assertEqual(observation_timestamp_ms({
            "timestamp_unix_ms": 200,
            "metadata": {"camera_front": {"timestamp_unix_ms": 123}},
        }), 123)

    def test_active_session_rejects_a_disappearing_model_contract(self):
        self.start()
        candidate = result()
        candidate["metadata"] = {"rtc": {"rtc_mode": "inference_time"}}
        with self.assertRaisesRegex(RtcStreamContractError, "contract changed"):
            self.session.configure(candidate, control_dt_s=0.00674, interpolation=5)
        self.assertEqual(len(self.rpc.submissions), 1)

    def test_advertised_period_must_be_present_positive_and_finite(self):
        for value in (None, 0, -1, float("nan"), float("inf"), True, "0.0337"):
            candidate = result()
            candidate["metadata"]["cb_rtc"]["action_dt_s"] = value
            with self.subTest(value=value), self.assertRaises(RtcStreamContractError):
                self.session.configure(candidate, control_dt_s=0.00674, interpolation=5)

    def test_changed_server_period_cannot_hide_behind_cached_command_timing(self):
        candidate = result()
        candidate["metadata"]["cb_rtc"]["action_dt_s"] = 0.0625
        with self.assertRaisesRegex(RtcStreamContractError, "model period"):
            self.session.configure(candidate, control_dt_s=0.00674, interpolation=5)

    def test_unverified_candidates_never_reach_motion(self):
        mutations = (
            lambda candidate: candidate.pop("rtc_validation"),
            lambda candidate: candidate["rtc_validation"].update(checked=False),
            lambda candidate: candidate["rtc_validation"].update(ok=False),
            lambda candidate: candidate["rtc_validation"].update(protocol="legacy"),
        )
        for mutate in mutations:
            candidate = result()
            mutate(candidate)
            with self.subTest(mutation=mutate), self.assertRaises(RtcStreamContractError):
                self.session.submit_and_wait(candidate, "test")
        self.assertEqual(self.rpc.submissions, [])
        self.assertEqual(self.session._session_id, "")

    def test_guided_candidate_must_match_its_validated_prefix_and_context(self):
        self.start()
        context = self.context()
        mutations = (
            lambda candidate: candidate.update(rtc_sent=False),
            lambda candidate: candidate.update(rtc_mode="inference_time"),
            lambda candidate: candidate.update(rtc_inference_delay=None),
            lambda candidate: candidate.update(rtc_inference_delay=9),
            lambda candidate: candidate["rtc_validation"].update(effective_delay=4),
            lambda candidate: candidate["rtc_validation"].update(prefix_rows=5),
            lambda candidate: candidate["rtc_validation"].update(source_phase_ns=1),
            lambda candidate: candidate["rtc_stream_context"].update(prefix_steps=24),
        )
        old_plan = self.session._plan
        for mutate in mutations:
            candidate = result(context=dict(context))
            mutate(candidate)
            with self.subTest(mutation=mutate), self.assertRaises(RtcStreamContractError):
                self.session.submit_and_wait(candidate, "test")
        self.assertEqual(len(self.rpc.submissions), 1)
        self.assertIs(self.session._plan, old_plan)

    def test_cold_start_cannot_claim_guidance_or_an_untracked_prefix(self):
        candidate = result()
        candidate["rtc_sent"] = True
        with self.assertRaisesRegex(RtcStreamContractError, "no accepted source context"):
            self.session.submit_and_wait(candidate, "test")
        candidate = result()
        candidate["rtc_validation"].update(effective_delay=1, prefix_rows=2)
        with self.assertRaisesRegex(RtcStreamContractError, "prefix length"):
            self.session.submit_and_wait(candidate, "test")
        self.assertEqual(self.rpc.submissions, [])

    def test_handoff_carries_provider_timing_without_extra_submission(self):
        self.rpc.ack_timings = {
            "describe_ms": 0.0, "describe_calls": 0,
            "prepare_ms": 1.0, "session_ms": 2.0, "session_created": True,
            "queue_ms": 0.1, "ack_wait_ms": 3.0, "total_ms": 6.1,
        }
        self.start()
        handoffs = [fields for event, fields in self.events
                    if event == "rtc_stream_handoff"]
        assert len(handoffs) == 1
        handoff = handoffs[0]
        assert handoff["first_chunk"] is True
        assert handoff["provider_timings_ms"] == self.rpc.ack_timings
        assert handoff["platform_prepare_ms"] >= 0
        assert len(self.rpc.submissions) == 1

    def test_first_chunk_keeps_entire_future_queue_and_separate_anchor(self):
        self.assertEqual(self.session.request_spec(), {"use_rtc": False, "rtc": None})
        self.start()
        actions, call = self.rpc.submissions[0]
        self.assertEqual(actions, result()["action_pred"][1:])
        self.assertEqual(call["anchor"], result()["action_pred"][0])
        self.assertTrue(call["first_chunk"])
        self.assertEqual(call["prefix_steps"], 0)
        self.assertGreater(self.rpc.state["remaining_steps"], 100)
        self.assertEqual(self.rpc.finishes, [])

    def test_default_cold_start_reserves_seven_rows(self):
        # The production cold budget is seven rows; the fixture below explicitly
        # uses five to exercise exposure alignment independently of that policy.
        default = ContinuousRtcSession(self.rpc, lambda *args, **kwargs: None, trigger_steps=2)
        self.addCleanup(default.close)
        default.configure(result(), control_dt_s=0.00674, interpolation=5)
        default.submit_and_wait(result(), "test")
        self.rpc.observed = 12
        spec = default.request_spec(observation_timestamp_unix_ms=123)
        self.assertEqual(spec["rtc"]["inference_delay"], 7)
        self.assertEqual(spec["stream"]["prefix_steps"], 35)

    def test_next_prefix_uses_exposure_publish_clock_and_accepted_plan(self):
        self.start()
        self.rpc.observed = 12
        spec = self.session.request_spec(observation_timestamp_unix_ms=123)
        self.assertTrue(spec["use_rtc"])
        self.assertEqual(spec["rtc"]["s_model"], 2)
        self.assertEqual(spec["rtc"]["predict_action_offset"], 0)
        self.assertEqual(spec["rtc"]["inference_delay"], 5)
        self.assertEqual(spec["stream"]["origin"], 10)
        self.assertEqual(spec["stream"]["prefix_steps"], 25)
        self.assertEqual(spec["stream"]["source_request_id"], self.rpc.state["request_id"])

    def test_new_plan_is_committed_only_after_accepted_load(self):
        self.start()
        old_plan = self.session._plan
        context = self.context()
        self.rpc.before_submit = lambda: self.assertIs(self.session._plan, old_plan)
        candidate = result(context=context)
        candidate["action_pred"][15][0] = 400
        self.session.submit_and_wait(candidate, "test")
        self.assertIs(self.session._plan["pred"], candidate["action_pred"])
        self.assertEqual(self.session._plan["origin"], context["origin"])
        self.assertEqual(len(self.rpc.finishes), 0)

    def test_lost_ack_recovers_by_identity_without_resubmitting(self):
        self.rpc.timeout_after_load = True
        self.start()
        self.assertEqual(len(self.rpc.submissions), 1)
        self.assertEqual(self.session._plan["request_id"], self.rpc.state["request_id"])

    def test_unknown_ack_never_commits_candidate(self):
        self.start()
        old_plan = self.session._plan
        context = self.context()
        self.rpc.before_submit = mock.Mock(side_effect=TimeoutError("not known"))
        with self.assertRaisesRegex(RtcStreamReset, "ACK unknown"):
            self.session.submit_and_wait(result(context=context), "test")
        self.assertIs(self.session._plan, old_plan)
        self.assertEqual(len(self.rpc.submissions), 2)

    def test_rejected_chunk_does_not_replace_committed_plan(self):
        self.start()
        old_plan = self.session._plan
        context = self.context()
        self.rpc.reject = "prefix_expired"
        with self.assertRaisesRegex(RtcStreamReset, "prefix_expired"):
            self.session.submit_and_wait(result(context=context), "test")
        self.assertIs(self.session._plan, old_plan)

    def test_rejected_tail_latency_increases_next_budget_without_capping_history(self):
        self.start()
        context = self.context()
        self.rpc.state["published_steps"] = context["origin"] + 50
        self.rpc.reject = "prefix_expired"
        with self.assertRaises(RtcStreamReset):
            self.session.submit_and_wait(result(context=context), "test")
        self.assertEqual(list(self.session._delay_history), [10])
        rejected = [fields for event, fields in self.events
                    if event == "rtc_stream_rejected"][-1]
        self.assertEqual(rejected["request_id"],
                         self.rpc.submissions[-1][1]["request_id"])
        self.assertEqual(rejected["load_result"], "unknown")
        self.assertEqual(rejected["executed_lower_steps"], 50)
        self.assertIsNone(rejected["candidate_suffix_executed_steps"])
        self.assertTrue(rejected["published_steps_known"])
        self.assertEqual(rejected["actual_execution_window"], "unknown")
        spec = self.session.request_spec(observation_timestamp_unix_ms=123)
        self.assertEqual(spec["rtc"]["inference_delay"], 8)

    def test_v3_timeout_receipt_keeps_candidate_execution_unknown(self):
        self.start()
        context = self.context()

        def timeout_receipt(_actions, **kwargs):
            return {
                "ok": False, "active": True,
                "session_id": kwargs["session_id"],
                "request_id": kwargs["request_id"],
                "published_steps": 0, "published_steps_known": False,
                "published_authoritative": False, "terminal_event": False,
                "control_dt_s": self.session.control_dt_s,
                "error": "TimeoutError: input timeout", "timings_ms": {},
            }

        with mock.patch.object(self.rpc, "submit_rtc_chunk",
                               side_effect=timeout_receipt):
            with self.assertRaisesRegex(RtcStreamReset, "input timeout"):
                self.session.submit_and_wait(result(context=context), "test")
        rejected = [fields for event, fields in self.events
                    if event == "rtc_stream_rejected"][-1]
        self.assertFalse(rejected["published_steps_known"])
        self.assertEqual(rejected["load_result"], "unknown")
        self.assertIsNone(rejected["candidate_suffix_executed_steps"])
        self.assertIsNone(rejected["executed_lower_steps"])
        self.assertIsNone(rejected["actual_overlap_steps"])
        self.assertEqual(list(self.session._tick_history), [])

    def test_first_chunk_default_zero_is_not_proven_zero_execution(self):
        def timeout_receipt(_actions, **kwargs):
            return {
                "ok": False, "active": True,
                "session_id": kwargs["session_id"],
                "request_id": kwargs["request_id"],
                "published_steps": 0, "published_steps_known": False,
                "published_authoritative": False, "terminal_event": False,
                "control_dt_s": self.session.control_dt_s,
                "error": "TimeoutError: input timeout", "timings_ms": {},
            }

        with mock.patch.object(self.rpc, "submit_rtc_chunk",
                               side_effect=timeout_receipt):
            with self.assertRaises(RtcStreamReset):
                self.session.submit_and_wait(result(), "test")
        rejected = [fields for event, fields in self.events
                    if event == "rtc_stream_rejected"][-1]
        self.assertTrue(rejected["first_chunk"])
        self.assertFalse(rejected["published_steps_known"])
        self.assertEqual(rejected["load_result"], "unknown")
        self.assertIsNone(rejected["candidate_suffix_executed_steps"])
        self.assertIsNone(rejected["executed_lower_steps"])

    def test_local_preload_reject_is_explicit_zero_candidate_suffix(self):
        self.start()
        context = self.context()

        def local_reject(_actions, **kwargs):
            return {
                "ok": False, "active": False,
                "session_id": kwargs["session_id"],
                "request_id": kwargs["request_id"],
                "published_steps": 0, "published_steps_known": False,
                "published_authoritative": False, "terminal_event": False,
                "preload_rejected": True,
                "control_dt_s": self.session.control_dt_s,
                "error": "first dense RTC chunk requires anchor", "timings_ms": {},
            }

        with mock.patch.object(self.rpc, "submit_rtc_chunk",
                               side_effect=local_reject):
            with self.assertRaises(RtcStreamReset):
                self.session.submit_and_wait(result(context=context), "test")
        rejected = [fields for event, fields in self.events
                    if event == "rtc_stream_rejected"][-1]
        self.assertTrue(rejected["preload_rejected"])
        self.assertEqual(rejected["load_result"], "rejected")
        self.assertEqual(rejected["candidate_suffix_executed_steps"], 0)
        self.assertFalse(rejected["published_steps_known"])
        self.assertIsNone(rejected["executed_lower_steps"])

    def test_v3_authoritative_terminal_cursor_keeps_measured_lower_bound(self):
        self.start()
        context = self.context()
        published = context["origin"] + 72

        def prefix_reject(_actions, **kwargs):
            return {
                "ok": False, "active": True,
                "session_id": kwargs["session_id"],
                "request_id": kwargs["request_id"],
                "published_steps": published, "published_steps_known": True,
                "published_authoritative": True, "terminal_event": True,
                "control_dt_s": self.session.control_dt_s,
                "error": "RTC prefix expired", "timings_ms": {},
            }

        with mock.patch.object(self.rpc, "submit_rtc_chunk",
                               side_effect=prefix_reject):
            with self.assertRaises(RtcStreamReset):
                self.session.submit_and_wait(result(context=context), "test")
        rejected = [fields for event, fields in self.events
                    if event == "rtc_stream_rejected"][-1]
        self.assertTrue(rejected["published_steps_known"])
        self.assertEqual(rejected["executed_lower_steps"], 72)
        self.assertIsNone(rejected["candidate_suffix_executed_steps"])
        self.assertEqual(list(self.session._tick_history), [72])

    def test_measured_tail_uses_advertised_extended_rows_with_exact_units(self):
        # run-f9845c5d018f: 72 control ticks were actually published inside the
        # 64-tick prefix window.  With an advertised extended limit, the next
        # request must reserve those real rows plus the 100 ms margin; it must
        # not stay pinned to a local eight-row/64-tick cap.
        self.session.close()
        self.session = ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, max_delay=30, initial_delay=7,
        )
        self.addCleanup(self.session.close)
        metadata = result()
        metadata["metadata"]["cb_rtc"]["action_dt_s"] = 0.05
        self.session.configure(metadata, control_dt_s=0.00625, interpolation=8)
        self.start()
        self.session._tick_history.extend([72])
        self.session._delay_history.extend([9])
        self.rpc.observed = 16
        with mock.patch.dict("os.environ", {}, clear=True):
            spec = self.session.request_spec(observation_timestamp_unix_ms=123)
        # (72 tail ticks + 16 margin ticks) / 8 ticks per model row = 11 rows.
        self.assertEqual(spec["rtc"]["inference_delay"], 11)
        self.assertEqual(spec["stream"]["prefix_steps"], 88)
        self.assertEqual(spec["stream"]["prefix_steps"] * 0.00625, 0.55)
        budget = next(fields for event, fields in reversed(self.events)
                      if event == "rtc_prefix_budget")
        self.assertEqual(budget["prefix_window_ms"], 550.0)
        self.assertFalse(budget["budget_capped"])

    def test_tail_budget_uses_remaining_horizon_before_resetting(self):
        self.session.close()
        self.session = ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, max_delay=30, initial_delay=7,
        )
        self.addCleanup(self.session.close)
        metadata = result()
        metadata["metadata"]["cb_rtc"]["action_dt_s"] = 0.05
        self.session.configure(metadata, control_dt_s=0.00625, interpolation=8)
        self.start()
        self.session._tick_history.extend([72])
        self.session._delay_history.extend([9])
        # origin row 0 with 31 future rows: shift 21 leaves rows 21..31 (10
        # rows) in the committed horizon, enough for the measured 9-row tail.
        self.rpc.observed = 21 * 8
        with mock.patch.dict("os.environ", {}, clear=True):
            spec = self.session.request_spec(observation_timestamp_unix_ms=123)
        self.assertEqual(spec["rtc"]["inference_delay"], 10)
        self.assertEqual(spec["stream"]["prefix_steps"], 80)
        truncated = next(fields for event, fields in reversed(self.events)
                         if event == "rtc_prefix_budget_truncated")
        self.assertEqual(truncated["requested_rows"], 11)
        self.assertEqual(truncated["remaining_rows"], 10)
        self.assertEqual(truncated["tail_rows"], 9)

    def test_unknown_failed_cursor_does_not_train_latency(self):
        self.start()
        context = self.context()
        unknown = {
            **self.rpc.state, "ok": False, "active": True,
            "published_steps": context["origin"] + 500,
            "published_authoritative": False, "error": "socket lost",
        }
        def reject_unknown(*_args, **kwargs):
            return {**unknown, "request_id": kwargs["request_id"]}
        with mock.patch.object(self.rpc, "submit_rtc_chunk", side_effect=reject_unknown):
            with self.assertRaisesRegex(RtcStreamReset, "socket lost"):
                self.session.submit_and_wait(result(context=context), "test")
        self.assertEqual(list(self.session._tick_history), [])
        self.assertEqual(list(self.session._delay_history), [])

    def test_recorded_device_tail_is_covered_before_inference(self):
        # Recorded run-9929b0158fb9 loads before its 33-tick expiry. The old
        # p75 + two ticks budget remained 32; replay the preceding samples,
        # then test the independently observed next load against the request.
        self.session.close()
        self.session = ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, initial_delay=5,
        )
        self.addCleanup(self.session.close)
        metadata = result()
        metadata["metadata"]["cb_rtc"]["action_dt_s"] = 0.05
        self.session.configure(metadata, control_dt_s=0.00625, interpolation=8)
        self.start()
        prior = [21, 21, 19, 18, 19, 19, 20, 18, 21, 23, 16, 16,
                 12, 21, 17, 17, 13, 14, 19, 18]
        self.session._tick_history.extend(prior)
        self.session._delay_history.extend((ticks + 7) // 8 for ticks in prior)
        with mock.patch.dict("os.environ", {}, clear=True):
            spec = self.session.request_spec()
        self.assertGreaterEqual(spec["stream"]["prefix_steps"], 33)
        self.assertLessEqual(spec["rtc"]["inference_delay"], 8)
        self.assertEqual(spec["stream"]["source_request_id"],
                         self.session._plan["request_id"])
        self.assertFalse(self.rpc.finishes)

    def test_slow_load_is_not_forgotten_after_eight_fast_chunks(self):
        self.session.close()
        self.session = ContinuousRtcSession(
            self.rpc, lambda event, **fields: self.events.append((event, fields)),
            trigger_steps=2, initial_delay=5,
        )
        self.addCleanup(self.session.close)
        metadata = result()
        metadata["metadata"]["cb_rtc"]["action_dt_s"] = 0.05
        self.session.configure(metadata, control_dt_s=0.00625, interpolation=8)
        self.start()
        self.session._tick_history.extend([40] + [12] * 9)
        self.session._delay_history.extend([2] * 8)
        with mock.patch.dict("os.environ", {}, clear=True):
            spec = self.session.request_spec()
        self.assertGreaterEqual(spec["stream"]["prefix_steps"], 40)
        budget = next(fields for event, fields in reversed(self.events)
                      if event == "rtc_prefix_budget")
        self.assertEqual(budget["tail_ticks"], 40)

    def test_tail_over_model_limit_is_visible_and_never_extends_contract(self):
        self.start()
        self.session._tick_history.extend([100])
        self.session._delay_history.extend([20])
        spec = self.session.request_spec()
        self.assertEqual(spec["rtc"]["inference_delay"], self.session.max_delay)
        self.assertEqual(spec["stream"]["prefix_steps"],
                         self.session.max_delay * self.session.interpolation)
        budget = next(fields for event, fields in reversed(self.events)
                      if event == "rtc_prefix_budget")
        self.assertTrue(budget["budget_capped"])
        # This budget remains an inference input. It does not mutate the
        # accepted plan or advertise a replacement chunk as already loaded.
        self.assertEqual(len(self.rpc.submissions), 1)

    def test_obsolete_reply_cannot_replace_newer_plan(self):
        self.start()
        context = self.context()
        self.session.submit_and_wait(result(context=context), "test")
        with self.assertRaisesRegex(RtcStreamReset, "obsolete plan"):
            self.session.submit_and_wait(result(context=context), "test")
        self.assertEqual(len(self.rpc.submissions), 2)

    def test_closed_epoch_cannot_be_reopened_by_delayed_reply(self):
        self.start()
        context = self.context()
        self.session.stop("reset")
        self.start()
        with self.assertRaisesRegex(RtcStreamReset, "closed session"):
            self.session.submit_and_wait(result(context=context), "test")
        self.assertEqual(len(self.rpc.submissions), 2)

    def test_confirmed_last_tick_before_capture_reanchors_without_replaying(self):
        self.rpc.ack_mutator = lambda ack: ack.update(sequence=1)
        def drain(sid, sequence, cursor):
            state = self.rpc.state
            return {**state, "accepted_sequence": sequence, "executed_sequence": sequence,
                    "stream_status": "running", "queue_depth": 0, "remaining_steps": 0, "queue_drained": True,
                    "published_steps": state["accepted_end"] - state["accepted_start"]}
        self.rpc.wait_rtc_progress = drain
        motion = self.session.submit_and_wait(result(), "test")
        self.assertTrue(motion["fresh_observation_required"])
        self.assertEqual(motion["delivered_steps"], motion["published_steps"])
        self.assertFalse(self.session.request_spec()["use_rtc"])
        self.assertEqual(len(self.rpc.submissions), 1)
        self.assertEqual(len(self.rpc.finishes), 1)

    def test_one_progress_deadline_rechecks_same_chunk_without_resubmitting(self):
        self.rpc.ack_mutator = lambda ack: ack.update(sequence=1)
        calls = []
        def progress(sid, sequence, cursor):
            calls.append((sid, sequence, cursor))
            if len(calls) == 1:
                return {**self.rpc.state, "ok": False, "progress_read_timeout": True}
            return self.rpc.get_rtc_state(sid)
        self.rpc.wait_rtc_progress = progress
        self.start()
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(len(self.rpc.submissions), 1)
        self.assertFalse(self.rpc.finishes)

    def test_persistent_progress_read_deadline_resets_after_one_retry(self):
        self.rpc.ack_mutator = lambda ack: ack.update(sequence=1)
        self.rpc.wait_rtc_progress = mock.Mock(side_effect=lambda *args: {
            **self.rpc.state, "ok": False, "progress_read_timeout": True, "error": "deadline"})
        with self.assertRaisesRegex(RtcStreamReset, "progress read timed out twice"):
            self.start()
        self.assertEqual(self.rpc.wait_rtc_progress.call_count, 2)
        self.assertEqual(len(self.rpc.submissions), 1)

    def test_unproven_drain_does_not_count_as_completed_motion(self):
        self.rpc.ack_mutator = lambda ack: ack.update(sequence=1)
        self.rpc.wait_rtc_progress = lambda *args: {
            **self.rpc.state, "accepted_sequence": 1, "executed_sequence": 1,
            "stream_status": "running", "queue_drained": True,
            "remaining_steps": 0, "published_steps": 0}
        with self.assertRaisesRegex(RtcStreamReset, "published=0"):
            self.session.submit_and_wait(result(), "test")

    def test_drained_queue_is_stopped_before_new_cold_observation(self):
        self.start()
        self.rpc.state["queue_drained"] = True
        self.session.check_queue()
        self.assertFalse(self.rpc.state["active"])
        self.assertIsNone(self.session._plan)
        self.assertFalse(self.session.request_spec()["use_rtc"])

    def test_drained_queue_updates_pacing_only_after_confirmed_stop(self):
        self.start()
        pacing=mock.Mock()
        pacing.current=.5
        self.session.pacing=pacing
        self.rpc.state['queue_drained']=True
        pacing.recover.side_effect=lambda **kwargs:self.assertFalse(self.rpc.state['active'])
        self.session.check_queue()
        pacing.recover.assert_called_once_with(force=True)

    def test_drained_queue_during_capture_discards_that_observation(self):
        self.start()
        self.rpc.state["queue_drained"] = True
        with self.assertRaisesRegex(RtcStreamReset, "drained during observation"):
            self.session.request_spec(observation_timestamp_unix_ms=123)

    def test_observation_outside_publish_history_cannot_supply_prefix(self):
        self.start()
        self.rpc.observation_valid = False
        with self.assertRaisesRegex(RtcStreamReset, "outside the command clock"):
            self.session.request_spec(observation_timestamp_unix_ms=123)

    def test_insufficient_prefix_requires_fresh_observation(self):
        self.start()
        self.rpc.observed = 30 * 5
        with self.assertRaisesRegex(RtcStreamReset, "insufficient real prefix"):
            self.session.request_spec(observation_timestamp_unix_ms=123)

    def test_accepted_replacement_window_must_match_load_clock(self):
        self.start()
        context = self.context()
        self.rpc.ack_mutator = lambda ack: ack.update(accepted_start=1)
        with self.assertRaisesRegex(RtcStreamReset, "control window"):
            self.session.submit_and_wait(result(context=context), "test")

    def test_wrong_session_ack_is_rejected(self):
        self.rpc.ack_mutator = lambda ack: ack.update(session_id="other-session")
        with self.assertRaises(RtcStreamReset):
            self.start()
        self.assertIsNone(self.session._plan)

    def test_wrong_control_period_ack_is_rejected(self):
        self.rpc.ack_mutator = lambda ack: ack.update(control_dt_s=0.005)
        with self.assertRaises(RtcStreamReset):
            self.start()
        self.assertIsNone(self.session._plan)

    def test_invalid_first_control_window_is_rejected(self):
        self.rpc.ack_mutator = lambda ack: ack.update(accepted_start=0)
        with self.assertRaises(RtcStreamReset):
            self.start()
        self.assertIsNone(self.session._plan)

    def test_monitor_stops_existing_queue_while_foreground_is_away(self):
        self.start()
        interrupted = threading.Event()
        self.session.watch_preemption(lambda: "operator_stop" if interrupted.is_set() else "")
        interrupted.set()
        deadline = time.monotonic() + 1
        while self.rpc.state["active"] and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(self.rpc.state["active"])
        self.assertEqual(len(self.rpc.finishes), 1)

    def test_monitor_failure_stops_queue_and_is_reported(self):
        self.start()
        self.session.watch_preemption(mock.Mock(side_effect=OSError("lost stop channel")))
        deadline = time.monotonic() + 1
        while not self.session._failure and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(self.rpc.state["active"])
        with self.assertRaisesRegex(RtcStreamReset, "stop monitor failed"):
            self.session.check_queue()

    def test_monitor_can_cancel_while_close_waits_for_tail_drain(self):
        self.start()
        entered_drain = threading.Event()
        release_drain = threading.Event()
        cancelled = threading.Event()
        interrupted = threading.Event()
        errors = []
        original_finish = self.rpc.finish_rtc_stream

        def finish(session_id, *, drain=False):
            if drain:
                entered_drain.set()
                release_drain.wait(2)
            else:
                cancelled.set()
            return original_finish(session_id, drain=drain)

        def close():
            try:
                self.session.close(drain=True)
            except Exception as exc:
                errors.append(exc)

        self.rpc.finish_rtc_stream = finish
        self.session.watch_preemption(
            lambda: "operator_stop" if interrupted.is_set() else ""
        )
        worker = threading.Thread(target=close)
        worker.start()
        try:
            self.assertTrue(entered_drain.wait(1))
            interrupted.set()
            self.assertTrue(cancelled.wait(0.5), "drain RPC blocked urgent cancellation")
        finally:
            release_drain.set()
            worker.join(2)
            self.rpc.finish_rtc_stream = original_finish
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(self.rpc.state["active"])
        self.assertEqual(self.session._session_id, "")
        self.assertFalse(self.session._monitor.is_alive())

    def test_late_drain_ack_cannot_clear_a_new_session_after_cancel(self):
        self.start()
        old_id = self.session._session_id
        entered_drain = threading.Event()
        release_drain = threading.Event()
        errors = []
        original_finish = self.rpc.finish_rtc_stream

        def finish(session_id, *, drain=False):
            if drain:
                entered_drain.set()
                release_drain.wait(2)
            return original_finish(session_id, drain=drain)

        def drain():
            try:
                self.session.stop("normal_complete", drain=True)
            except Exception as exc:
                errors.append(exc)

        self.rpc.finish_rtc_stream = finish
        worker = threading.Thread(target=drain)
        worker.start()
        try:
            self.assertTrue(entered_drain.wait(1))
            self.session.stop("operator_stop")
            self.start()
            new_id = self.session._session_id
            new_plan = self.session._plan
            self.assertNotEqual(new_id, old_id)
        finally:
            release_drain.set()
            worker.join(2)
            self.rpc.finish_rtc_stream = original_finish
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.session._session_id, new_id)
        self.assertIs(self.session._plan, new_plan)
        self.assertTrue(self.rpc.state["active"])

    def test_faulted_but_confirmed_inactive_session_can_be_cleared(self):
        self.start()
        session_id = self.session._session_id
        self.rpc.finish_rtc_stream = mock.Mock(return_value={
            "ok": False, "active": False, "session_id": session_id,
            "error": "publication failed before finish",
        })
        self.session.stop("reset")
        self.assertIsNone(self.session._plan)
        self.assertEqual(self.session._session_id, "")
        self.assertFalse(self.events[-1][1]["ok"])
        self.assertEqual(self.events[-1][1]["error"], "publication failed before finish")

    def test_failed_final_drain_cleans_identity_but_reports_execution_failure(self):
        self.start()
        session_id = self.session._session_id
        self.rpc.finish_rtc_stream = mock.Mock(return_value={
            "ok": False, "active": False, "session_id": session_id,
            "error": "endpoint publication failed",
        })
        with self.assertRaisesRegex(RtcStreamReset, "final drain failed"):
            self.session.close(drain=True)
        self.assertEqual(self.session._session_id, "")
        self.assertIsNone(self.session._plan)
        self.assertFalse(self.session._monitor.is_alive())
        self.assertFalse(self.events[-1][1]["ok"])
        self.assertEqual(self.events[-1][1]["error"], "endpoint publication failed")

    def test_final_chunk_window_arriving_during_finish_is_logged(self):
        self.start()
        session_id = self.session._session_id
        self.session._chunk_cycles[1] = 7
        original_finish = self.rpc.finish_rtc_stream

        def finish(session_id, *, drain=False):
            # The runtime emits the last measured window just before its
            # terminal event, i.e. after the pre-finish drain but while this
            # finish call is still in flight.
            self.rpc.windows.append({
                "request_id": "chunk-final", "sequence": 1,
                "first_command_unix_ms": 1_700_000_000_000,
                "last_command_unix_ms": 1_700_000_000_120,
                "executed_steps": 3,
            })
            return original_finish(session_id, drain=drain)

        self.rpc.finish_rtc_stream = finish
        try:
            self.session.stop("operator_stop")
        finally:
            self.rpc.finish_rtc_stream = original_finish
        windows = [event for event in self.events if event[0] == "rtc_chunk_window"]
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0][1]["cycle"], 7)
        self.assertEqual(windows[0][1]["request_id"], "chunk-final")
        self.assertEqual(windows[0][1]["exec_first_unix_ms"], 1_700_000_000_000)
        self.assertEqual(windows[0][1]["exec_last_unix_ms"], 1_700_000_000_120)
        self.assertTrue(any(event[0] == "rtc_stream_stopped" for event in self.events))

    def test_unconfirmed_stop_does_not_forget_owned_session(self):
        self.start()
        session_id = self.session._session_id
        original_finish = self.rpc.finish_rtc_stream
        self.rpc.finish_rtc_stream = mock.Mock(return_value={
            "ok": True, "active": False, "session_id": "different-session",
        })
        try:
            with self.assertRaisesRegex(RtcStreamReset, "stop not confirmed"):
                self.session.stop("reset")
            self.assertEqual(self.session._session_id, session_id)
        finally:
            self.rpc.finish_rtc_stream = original_finish

    def test_cold_start_begin_control_delay_is_not_a_publish_stall(self):
        # Device evidence run-e72307eec6f4 cycle 0: begin_control blocked
        # 5.352 s before the first command. The first chunk needs a startup
        # budget; only the first publish switches to the tight stall window.
        self.rpc.advance = 0
        calls = [0]

        def before_get():
            calls[0] += 1
            if calls[0] > 3:
                self.rpc.advance = 8

        self.rpc.before_get = before_get
        with mock.patch("rtc_stream.time.monotonic",
                        side_effect=itertools.count()):
            self.start()
        self.assertFalse(any(event[0] == "rtc_progress_stall"
                             for event in self.events))

    def test_replacement_progress_stall_reports_terminal_action_failure(self):
        # Device evidence cycle 39: chunk 23 was rejected by the controller
        # safety check with zero commands, while published_steps stayed at the
        # superseded chunk's final count. The stop receipt must surface that
        # terminal action error, not only a stale clock.
        self.start()
        context = self.context()
        self.rpc.advance = 0
        self.rpc.finish_error = (
            "InvalidArgument: right action 25 chunk rotation span "
            "1.061 rad exceeds 1.050 rad")
        with mock.patch("rtc_stream.time.monotonic",
                        side_effect=itertools.count()):
            with self.assertRaisesRegex(RtcStreamReset, "InvalidArgument"):
                self.session.submit_and_wait(result(context=context), "test")
        stalls = [event for event in self.events
                  if event[0] == "rtc_progress_stall"]
        self.assertTrue(stalls)
        fields = stalls[0][1]
        self.assertIn("published_steps", fields)
        self.assertIn("target_published_steps", fields)
        self.assertIn("executing_sequence", fields)
        self.assertEqual(self.session._session_id, "")

    def test_stop_during_first_load_never_leaves_an_orphan_queue(self):
        interrupted = threading.Event()
        self.session.watch_preemption(lambda: "operator_stop" if interrupted.is_set() else "")

        def interrupt_before_load():
            interrupted.set()
            # Let the monitor observe preemption while admission is in flight.
            time.sleep(0.05)

        self.rpc.before_submit = interrupt_before_load
        with self.assertRaises(RtcStreamReset):
            self.start()
        deadline = time.monotonic() + 1
        while self.rpc.state.get("active") and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(self.rpc.state.get("active"))


if __name__ == "__main__":
    unittest.main()

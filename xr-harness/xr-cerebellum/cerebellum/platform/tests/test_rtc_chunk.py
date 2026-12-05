"""Pure scheduling tests for training_time RTC. No robot, no websocket."""

from __future__ import annotations

import io
import json
import math
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rtc_chunk  # noqa: E402
import motion_loop  # noqa: E402


class RtcChunkTest(unittest.TestCase):
    def test_contract_prefers_training_time_object(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {
                "rtc_mode": "training_time",
                "max_inference_delay": 30,
                "num_flow_steps": 10,
            }
        })
        self.assertEqual(contract["mode"], "training_time")
        self.assertEqual(contract["max_inference_delay"], 30)
        self.assertEqual(contract["num_flow_steps"], 10)

    def test_delay_limit_comes_from_served_contract_not_local_step_cap(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": {
                "future_delay_max": 4, "extended_future_delay_max": 30,
                "delay_overflow_policy": "full_row_pin_warn",
            },
        })
        self.assertEqual(contract["delay_limit"], 30)
        self.assertEqual(contract["delay_limit_source"],
                         "cb_rtc.extended_future_delay_max")

    def test_extended_delay_is_not_borrowed_without_full_row_pin_policy(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": {
                "future_delay_max": 4, "extended_future_delay_max": 30,
                "delay_overflow_policy": "clip",
            },
        })
        self.assertEqual(contract["delay_limit"], 4)
        self.assertEqual(contract["delay_limit_source"], "cb_rtc.future_delay_max")

    def test_delay_limit_keeps_outer_wire_maximum(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 12},
            "cb_rtc": {
                "future_delay_max": 4, "extended_future_delay_max": 30,
                "delay_overflow_policy": "full_row_pin_warn",
            },
        })
        self.assertEqual(contract["delay_limit"], 12)
        self.assertEqual(contract["delay_limit_source"], "rtc.max_inference_delay")

    def test_explicit_invalid_inference_limits_are_protocol_errors(self):
        for field in ("max_inference_delay", "num_flow_steps"):
            for value in (None, 0, -1, True, False, 4.5, math.inf, math.nan,
                          "4.0", "abc", "", "  ", "+4", "04"):
                for source in ("rtc", "cb_rtc"):
                    with (self.subTest(field=field, value=value, source=source),
                          self.assertRaisesRegex(ValueError, field)):
                        rtc_chunk.contract_from_metadata({
                            source: {field: value},
                        })

    def test_integral_inference_limits_accept_wire_number_forms(self):
        for value in (4, 4.0, "4", " 4 "):
            with self.subTest(value=value):
                contract = rtc_chunk.contract_from_metadata({
                    "rtc": {
                        "rtc_mode": "training_time",
                        "max_inference_delay": value,
                        "num_flow_steps": value,
                    },
                })
                self.assertEqual(contract["max_inference_delay"], 4)
                self.assertEqual(contract["num_flow_steps"], 4)

    def test_explicit_invalid_delay_bounds_are_protocol_errors(self):
        for field in ("future_delay_max", "extended_future_delay_max"):
            for value in (None, 0, -1, True, False, 4.5, math.inf, math.nan,
                          "4.0", "abc", "", "  ", "+4", "04"):
                with (self.subTest(field=field, value=value),
                      self.assertRaisesRegex(ValueError, field)):
                    rtc_chunk.contract_from_metadata({
                        "rtc": {"rtc_mode": "training_time",
                                "max_inference_delay": 30},
                        "cb_rtc": {field: value},
                    })

    def test_integral_float_delay_bounds_are_valid_wire_integers(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": {
                "future_delay_max": 4.0, "extended_future_delay_max": 30.0,
                "delay_overflow_policy": "full_row_pin_warn",
            },
        })
        self.assertEqual(contract["future_delay_max"], 4)
        self.assertEqual(contract["extended_future_delay_max"], 30)
        self.assertEqual(contract["delay_limit"], 30)

    def test_protobuf_struct_message_to_dict_keeps_delay_contract_valid(self):
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.struct_pb2 import Struct

        source = Struct()
        source.update({
            "future_delay_max": 4,
            "extended_future_delay_max": 30,
            "delay_overflow_policy": "full_row_pin_warn",
        })
        decoded = MessageToDict(source)
        self.assertIs(type(decoded["future_delay_max"]), float)
        self.assertIs(type(decoded["extended_future_delay_max"]), float)
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": decoded,
        })
        self.assertEqual(contract["future_delay_max"], 4)
        self.assertEqual(contract["extended_future_delay_max"], 30)
        self.assertEqual(contract["delay_limit"], 30)

    def test_protobuf_int64_message_to_dict_string_is_valid_wire_integer(self):
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.wrappers_pb2 import Int64Value

        future = MessageToDict(Int64Value(value=4))
        extended = MessageToDict(Int64Value(value=30))
        self.assertEqual((future, extended), ("4", "30"))
        self.assertIs(type(future), str)
        self.assertIs(type(extended), str)
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": {
                "future_delay_max": f" {future} ",
                "extended_future_delay_max": extended,
                "delay_overflow_policy": "full_row_pin_warn",
            },
        })
        self.assertEqual(contract["future_delay_max"], 4)
        self.assertEqual(contract["extended_future_delay_max"], 30)
        self.assertEqual(contract["delay_limit"], 30)

    def test_missing_cb_delay_fields_use_sdk_wire_declaration(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 12},
            "cb_rtc": {"action_dt_s": 0.0337},
        })
        self.assertEqual(contract["delay_limit"], 12)
        self.assertEqual(contract["delay_limit_source"],
                         "rtc.max_inference_delay")

    def test_bare_rtc_flag_stays_inference_time(self):
        contract = rtc_chunk.contract_from_metadata({"rtc": True})
        self.assertEqual(contract["mode"], "inference_time")

    def test_response_cb_rtc_fills_a_missing_handshake_mode(self):
        contract = rtc_chunk.contract_from_metadata(
            {}, {"cb_rtc": {"mode": "training_time", "action_dt_s": 0.0337}}
        )
        self.assertEqual(contract["mode"], "training_time")
        self.assertEqual(contract["action_dt_s"], 0.0337)

    def test_response_can_fill_period_missing_from_cb_handshake(self):
        contract = rtc_chunk.contract_from_metadata(
            {"cb_rtc": {"mode": "training_time", "execution_requires": "dense_rtc_v1"}},
            {"cb_rtc": {"action_dt_s": 0.0337}},
        )
        self.assertEqual(contract["action_dt_s"], 0.0337)

    def test_b7_contract_uses_server_model_period(self):
        contract = rtc_chunk.contract_from_metadata({
            "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
            "cb_rtc": {
                "action_dt_s": 0.0337,
                "execution_requires": "dense_rtc_v1",
            },
        })
        self.assertEqual(contract["mode"], "training_time")
        self.assertEqual(contract["action_dt_s"], 0.0337)
        model_hz, interpolation, control_dt_s = rtc_chunk.command_timing(
            contract["action_dt_s"]
        )
        self.assertAlmostEqual(model_hz, 1.0 / 0.0337)
        self.assertEqual(interpolation, 5)
        self.assertAlmostEqual(control_dt_s, 0.00674)
        self.assertAlmostEqual(interpolation * control_dt_s, 0.0337)

    def test_legacy_period_keeps_16_hz_and_160_hz_control(self):
        contract = rtc_chunk.contract_from_metadata({"rtc": True})
        self.assertIsNone(contract["action_dt_s"])
        self.assertEqual(rtc_chunk.command_timing(0.0625), (16.0, 10, 0.00625))

    def test_dense_contract_requires_a_valid_model_period(self):
        with self.assertRaisesRegex(ValueError, "requires cb_rtc.action_dt_s"):
            rtc_chunk.contract_from_metadata({
                "rtc": {"rtc_mode": "training_time"},
                "cb_rtc": {"execution_requires": "dense_rtc_v1"},
            })
        for value in (0, -0.1, math.nan, math.inf, True, "0.0337"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                rtc_chunk.contract_from_metadata({
                    "cb_rtc": {"action_dt_s": value},
                })
        with self.assertRaises(ValueError):
            rtc_chunk.command_timing(0.001)

    def test_reanchor_errors_are_prefix_failures_only(self):
        self.assertTrue(rtc_chunk.is_reanchor_error(
            "VLA service error: cb_prefix_mismatch: re-anchor"
        ))
        self.assertTrue(rtc_chunk.is_reanchor_error(
            "cb_unsupported_mode: B7 supports training_time RTC only"
        ))
        self.assertFalse(rtc_chunk.is_reanchor_error("timed out waiting for frames"))

    def test_plan_row_skips_the_anchor_until_time_catches_up(self):
        self.assertEqual(
            rtc_chunk.executable_plan_row(0, skip_first=True, offset=1), 1
        )
        self.assertEqual(
            rtc_chunk.executable_plan_row(8, skip_first=True, offset=1), 8
        )
        self.assertEqual(
            rtc_chunk.executable_skip(8, skip_first=True, offset=1), 7
        )
        self.assertEqual(
            rtc_chunk.executable_skip(1, skip_first=True, offset=1), 0
        )

    def test_handoff_does_not_skip_rows_while_endpoint_is_held(self):
        self.assertEqual(
            rtc_chunk.handoff_plan_row(
                5, executed_endpoint_row=13, s_model=13,
                skip_first=True, offset=1,
            ),
            1,
        )
        self.assertEqual(
            rtc_chunk.handoff_plan_row(
                18, executed_endpoint_row=15, s_model=13,
                skip_first=True, offset=1,
            ),
            2,
        )

    def test_handoff_keeps_clock_row_without_a_pinned_prefix(self):
        self.assertEqual(
            rtc_chunk.handoff_plan_row(
                4, executed_endpoint_row=13, s_model=None,
                skip_first=True, offset=1,
            ),
            4,
        )

    def test_handoff_replays_only_rows_after_the_executed_endpoint(self):
        # Reply row 0 pins old plan row 11. Its executable rows begin at old
        # row 12, so endpoint row 13 must select executable index 1.
        new_actions = [[row] for row in range(12, 32)]
        row = rtc_chunk.handoff_plan_row(
            8, executed_endpoint_row=13, s_model=11,
            skip_first=True, offset=1,
        )
        skip = rtc_chunk.executable_skip(row, skip_first=True, offset=1)
        self.assertEqual(rtc_chunk.drop_elapsed_prefix(new_actions, skip)[0], [13])

    def test_window_stops_at_trigger_plus_delay(self):
        self.assertEqual(rtc_chunk.execution_window(32, 8, 12), 20)
        self.assertEqual(rtc_chunk.execution_window(10, 8, 12), 10)

    def test_delay_covers_the_unplayed_tail(self):
        self.assertEqual(rtc_chunk.delay_for_swap(12, 21, 9, 30), 12)
        self.assertEqual(rtc_chunk.delay_for_swap(4, 40, 10, 30), 30)

    def test_drop_elapsed_prefix_keeps_the_future(self):
        actions = [[float(i)] for i in range(5)]
        self.assertEqual(rtc_chunk.drop_elapsed_prefix(actions, 3), [[3.0], [4.0]])
        self.assertEqual(rtc_chunk.drop_elapsed_prefix(actions, 5), [])

    def test_roundtrip_delay_has_one_step_of_slack(self):
        # 600ms at 16Hz is 9.6 steps, rounded up, plus one step, under the cap.
        self.assertEqual(rtc_chunk.delay_steps_from_roundtrip(600, 16, 30), 11)
        self.assertEqual(rtc_chunk.delay_steps_from_roundtrip(5000, 16, 30), 30)

    def test_prefetch_uses_motion_duration_to_cover_handoff(self):
        trigger, delay = rtc_chunk.prefetch_timing(
            8, 16, recent_motion_s=0.93, roundtrip_ms=100, max_delay=8
        )
        self.assertAlmostEqual(trigger, 0.7)
        self.assertEqual(delay, 6)

    def test_prefetch_keeps_early_trigger_for_slow_inference(self):
        trigger, delay = rtc_chunk.prefetch_timing(
            8, 16, recent_motion_s=0.93, roundtrip_ms=600, max_delay=8
        )
        self.assertEqual(trigger, 0.5)
        self.assertEqual(delay, 8)

    def test_prefetch_respects_server_limit_and_no_history(self):
        self.assertEqual(
            rtc_chunk.prefetch_timing(
                8, 16, recent_motion_s=None, roundtrip_ms=100, max_delay=8
            ),
            (0.5, 3),
        )
        trigger, delay = rtc_chunk.prefetch_timing(
            8, 16, recent_motion_s=1.1, roundtrip_ms=100, max_delay=4
        )
        self.assertLessEqual(trigger, 0.7)
        self.assertEqual(delay, 4)

    def test_b7_prefetch_stays_inside_short_execution_window(self):
        model_hz = 1.0 / 0.0337
        base_s = 8 / model_hz
        trigger, delay = rtc_chunk.prefetch_timing(
            8, model_hz, recent_motion_s=0.8, roundtrip_ms=100,
            max_delay=8, latest_trigger_s=base_s,
        )
        self.assertAlmostEqual(trigger, base_s)
        self.assertLessEqual(delay, 8)
        self.assertEqual(rtc_chunk.execution_window(32, 8, delay), 8 + delay)

    def test_boundary_jump_uses_larger_arm_displacement(self):
        old = [0.0] * 14
        new = [0.003, 0.004, 0.0] + [0.0] * 4 + [0.0, 0.0, 0.012] + [0.0] * 4
        self.assertAlmostEqual(rtc_chunk.boundary_position_jump_m(old, new), 0.012)
        self.assertIsNone(rtc_chunk.boundary_position_jump_m(None, new))

    def test_incomplete_training_time_contract_executes_full_serial_chunk(self):
        class FakeBridge:
            def supports_continuous_rtc(self):
                return True

            def __init__(self):
                self.config = SimpleNamespace(vla_uri="")
                self.sent = None

            def robot_obs(self):
                return {"rgb_paths": {}, "timestamp_unix_ms": 1}

            def robot_state(self):
                return {}

            def vla_infer(self, instruction, views, state, **kwargs):
                actions = [[0.0] * 14 for _ in range(31)]
                return {
                    "actions": actions,
                    "action_pred": [[0.0] * 14 for _ in range(32)],
                    "action_count": len(actions),
                    "instruction": instruction,
                    "roundtrip_ms": 100.0,
                    "metadata": {
                        "rtc": {"rtc_mode": "training_time", "max_inference_delay": 30},
                        "cb_rtc": {
                            "action_dt_s": 0.0337,
                            "execution_requires": "dense_rtc_v1",
                        },
                    },
                    "rtc_sent": False,
                    "rtc_mode": "training_time",
                }

            def vla_execute_prepared(self, actions, instruction, **kwargs):
                self.sent = (actions, kwargs)
                return {"motion": {
                    "ok": True, "elapsed_ms": 450.0,
                    "endpoint_hold_elapsed_ms": 0.0,
                    "executed_steps": len(actions) * kwargs["interpolation"] + 1,
                }}

        bridge = FakeBridge()
        args = [
            "motion_loop.py", "test instruction", "--cycles", "1",
            "--vla-rtc", "--stop-file", "/tmp/rtc_timing_test_stop",
            "--plan-file", "", "--runtime-file", "",
        ]
        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", args),
            mock.patch.object(motion_loop, "load_config", return_value=bridge.config),
            mock.patch.object(motion_loop, "ToolsetBridge", return_value=bridge),
            mock.patch.dict(os.environ, {"CEREBELLUM_VLA_WARMUP": "0"}),
            redirect_stdout(output),
        ):
            self.assertEqual(motion_loop.main(), 0)
        self.assertIsNotNone(bridge.sent)
        actions, _ = bridge.sent
        self.assertEqual(len(actions), 31)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        denied = next(event for event in events if event["phase"] == "rtc_overlap_disabled")
        self.assertEqual(denied["reason"], "model_rtc_contract_unavailable")
        self.assertFalse(any(event["phase"] == "rtc_schedule" for event in events))



if __name__ == "__main__":
    unittest.main()


def test_native_thirty_hz_command_limit_preserves_twenty_hz_model_rows():
    assert rtc_chunk.command_timing(.05, min_control_dt_s=1/30) == (20., 1, .05)

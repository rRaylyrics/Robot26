"""Wire-shape tests for training_time RTC. The transport is in-process."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from cerebellum_robot.vla import VLAProtocolError, infer_action_chunk  # noqa: E402


VIEWS = {
    "camera_front": b"front-jpeg",
    "camera_left": b"left-jpeg",
    "camera_right": b"right-jpeg",
}
STATE = {
    "follow1_pos": [0, 0, 0, 0, 0, 0, 3.9],
    "follow2_pos": [0, 0, 0, 0, 0, 0, 3.9],
}


def _response(rows: int = 4) -> dict:
    left = np.zeros((rows, 7), dtype=np.float32)
    right = np.zeros((rows, 7), dtype=np.float32)
    left[:, 0] = np.arange(rows, dtype=np.float32)
    pred = np.concatenate([left, right], axis=1)
    return {
        "follow1_pos": left,
        "follow2_pos": right,
        "action_pred": pred,
        "server_timing": {"infer_ms": 1.0},
    }


def _b7_metadata() -> dict:
    return {
        "action_horizon": 32,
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


class TrainingTimeWireTest(unittest.TestCase):
    def _infer(self, captured: list, **rtc):
        def transport(uri, observation, timeout_s):
            captured.append(observation)
            return {"rtc": {"rtc_mode": "training_time", "max_inference_delay": 30}}, _response()

        return infer_action_chunk(
            instruction="Lift the right arm.",
            views=VIEWS,
            state=STATE,
            uri="ws://127.0.0.1:9",
            timeout_s=5.0,
            transport=transport,
            **rtc,
        )

    def test_first_training_time_request_omits_rtc(self):
        captured = []
        result = self._infer(captured, use_rtc=True, rtc_mode="training_time")
        self.assertNotIn("use_rtc", captured[0])
        self.assertNotIn("rtc_mode", captured[0])
        self.assertNotIn("prev_action_chunk", captured[0])
        self.assertTrue(result["rtc_anchor"])
        self.assertFalse(result["rtc_sent"])
        self.assertEqual(len(result["action_pred"]), 4)
        self.assertEqual(len(result["action_pred"][0]), 14)
        self.assertFalse(result["rtc_validation"]["checked"])

    def test_second_request_sends_the_unpadded_tail(self):
        previous = np.arange(5 * 14, dtype=np.float32).reshape(5, 14)
        captured = []
        result = self._infer(
            captured,
            use_rtc=True,
            rtc_mode="training_time",
            prev_action_chunk=previous,
            inference_delay=2,
            s_model=2,
            execute_horizon=8,
            num_flow_steps=10,
            max_inference_delay=30,
        )
        sent = captured[0]
        self.assertTrue(sent["use_rtc"])
        self.assertEqual(sent["rtc_mode"], "training_time")
        self.assertNotIn("prefix_attention_horizon", sent)
        self.assertEqual(sent["inference_delay"], 2)
        self.assertEqual(sent["s_model"], 2)
        self.assertEqual(sent["execute_horizon"], 8)
        self.assertEqual(sent["num_flow_steps"], 10)
        np.testing.assert_allclose(sent["prev_action_chunk"], previous[2:])
        np.testing.assert_allclose(sent["current_master_action"], previous[1])
        self.assertTrue(result["rtc_sent"])
        self.assertEqual(result["rtc_s_model"], 2)
        self.assertEqual(result["rtc_inference_delay"], 2)

    def test_short_tail_shrinks_the_delay_and_a_spent_plan_reanchors(self):
        previous = np.ones((4, 14), dtype=np.float32)
        captured = []
        result = self._infer(
            captured,
            use_rtc=True,
            rtc_mode="training_time",
            prev_action_chunk=previous,
            inference_delay=10,
            s_model=1,
        )
        self.assertEqual(captured[0]["inference_delay"], 2)
        self.assertEqual(captured[0]["s_model"], 1)
        self.assertEqual(np.asarray(captured[0]["prev_action_chunk"]).shape, (3, 14))
        self.assertTrue(result["rtc_sent"])

        captured.clear()
        spent = self._infer(
            captured,
            use_rtc=True,
            rtc_mode="training_time",
            prev_action_chunk=previous,
            inference_delay=4,
            s_model=3,
        )
        self.assertNotIn("use_rtc", captured[0])
        self.assertTrue(spent["rtc_anchor"])
        self.assertFalse(spent["rtc_sent"])

    def test_training_time_response_rows_may_be_ndarrays(self):
        captured = []

        def transport(uri, observation, timeout_s):
            captured.append(observation)
            left = [np.arange(7, dtype=np.float32) + i for i in range(4)]
            right = [np.arange(7, dtype=np.float32) * 0.1 + i for i in range(4)]
            pred = np.concatenate(
                [np.stack(left), np.stack(right)], axis=1
            ).astype(np.float32)
            return {}, {
                "follow1_pos": left,
                "follow2_pos": right,
                "action_pred": pred,
            }

        result = infer_action_chunk(
            instruction="Lift the right arm.",
            views=VIEWS,
            state=STATE,
            uri="ws://127.0.0.1:9",
            timeout_s=5.0,
            transport=transport,
            use_rtc=True,
            rtc_mode="training_time",
            prev_action_chunk=np.ones((6, 14), dtype=np.float32),
            inference_delay=1,
            s_model=1,
        )
        self.assertTrue(result["rtc_sent"])
        self.assertEqual(result["action_count"], 3)
        self.assertEqual(len(result["actions"][0]), 14)

    def test_inference_time_stays_the_two_field_request(self):
        captured = []
        result = self._infer(captured, use_rtc=True, rtc_mode="inference_time")
        self.assertEqual(captured[0]["use_rtc"], True)
        self.assertEqual(captured[0]["rtc_mode"], "inference_time")
        self.assertNotIn("prev_action_chunk", captured[0])
        self.assertTrue(result["rtc_sent"])
        self.assertEqual(result["rtc_mode"], "inference_time")

    def test_handshake_keeps_b7_model_period_for_platform(self):
        def transport(uri, observation, timeout_s):
            return {
                "rtc": {"rtc_mode": "training_time"},
                "cb_rtc": {
                    "action_dt_s": 0.0337,
                    "execution_requires": "dense_rtc_v1",
                },
            }, _response()

        result = infer_action_chunk(
            instruction="Lift the right arm.", views=VIEWS, state=STATE,
            uri="ws://127.0.0.1:9", timeout_s=5.0, transport=transport,
        )
        self.assertEqual(result["metadata"]["cb_rtc"]["action_dt_s"], 0.0337)


class DeclaredB7WireTest(unittest.TestCase):
    def _infer(self, *, previous=None, mutate=None, shift=0, delay=4,
               predict_action_offset=0, wire_rows=33, metadata=None):
        captured = []

        def transport(uri, observation, timeout_s):
            captured.append(observation)
            out = _response(wire_rows)
            k = observation.get("inference_delay", 0)
            if observation.get("use_rtc"):
                out["action_pred"][:k + 1] = observation["prev_action_chunk"][:k + 1]
                out["follow1_pos"] = out["action_pred"][:, :7].copy()
                out["follow2_pos"] = out["action_pred"][:, 7:].copy()
            out["cb_rtc"] = {
                "version": 1, "valid_rows": 31, "enabled": bool(k),
                "effective_delay": k, "cb_d": k + 1 if k else 0,
                "source_phase_ns": 0,
            }
            if mutate:
                mutate(out)
            return metadata if metadata is not None else _b7_metadata(), out

        result = infer_action_chunk(
            instruction="Lift the right arm.", views=VIEWS, state=STATE,
            uri="ws://127.0.0.1:9", timeout_s=5.0, transport=transport,
            use_rtc=True, rtc_mode="training_time", prev_action_chunk=previous,
            inference_delay=delay, s_model=shift,
            predict_action_offset=predict_action_offset,
        )
        return result, captured[0]

    def test_plain_reply_keeps_row_zero_but_trims_wire_padding(self):
        result, request = self._infer()
        self.assertNotIn("use_rtc", request)
        self.assertEqual(len(result["action_pred"]), 32)
        self.assertEqual(result["action_count"], 31)
        self.assertEqual(result["action_pred"][0][0], 0)
        self.assertEqual(result["actions"][0][0], 1)
        self.assertEqual(result["actions"][-1][0], 31)
        self.assertEqual(len(result["response"]["follow1_pos"]), 32)
        self.assertEqual(result["rtc_validation"]["padding_rows"], 1)
        self.assertTrue(result["rtc_validation"]["ok"])

    def test_reply_without_padding_is_accepted(self):
        result, _ = self._infer(wire_rows=32)
        self.assertEqual(result["rtc_validation"]["padding_rows"], 0)
        self.assertEqual(result["action_count"], 31)

    def test_row_zero_request_uses_explicit_offset_zero(self):
        previous = _response(32)["action_pred"]
        result, request = self._infer(previous=previous)
        self.assertEqual(request["s_model"], 0)
        np.testing.assert_array_equal(request["current_master_action"], previous[0])
        np.testing.assert_array_equal(request["prev_action_chunk"], previous)
        self.assertEqual(result["rtc_validation"]["prefix_rows"], 5)
        self.assertEqual(result["rtc_validation"]["effective_delay"], 4)

    def test_nonzero_shift_anchor_matches_tail_row_zero(self):
        previous = _response(32)["action_pred"]
        _, request = self._infer(previous=previous, shift=3)
        np.testing.assert_array_equal(request["current_master_action"], previous[3])
        np.testing.assert_array_equal(request["prev_action_chunk"], previous[3:])

    def test_extended_delay_is_fully_pinned(self):
        result, _ = self._infer(previous=_response(32)["action_pred"], delay=8)
        self.assertEqual(result["rtc_validation"]["prefix_rows"], 9)

    def test_missing_and_changed_ack_are_rejected(self):
        mutations = {
            "missing": lambda out: out.pop("cb_rtc"),
            "disabled": lambda out: out["cb_rtc"].update(enabled=False),
            "effective_delay": lambda out: out["cb_rtc"].update(effective_delay=3),
            "row_zero_count": lambda out: out["cb_rtc"].update(cb_d=4),
            "valid_rows": lambda out: out["cb_rtc"].update(valid_rows=30),
            "phase": lambda out: out["cb_rtc"].update(source_phase_ns=1),
            "missing_phase": lambda out: out["cb_rtc"].pop("source_phase_ns"),
        }
        for name, mutation in mutations.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(VLAProtocolError, "cb_rtc_response_invalid"):
                    self._infer(previous=_response(32)["action_pred"], mutate=mutation)

    def test_changed_prefix_is_rejected_including_row_zero_and_last_pinned_row(self):
        for row in (0, 4):
            def change(out):
                out["action_pred"][row, 0] += 0.01
                out["follow1_pos"][row, 0] += 0.01

            with self.subTest(row=row):
                with self.assertRaisesRegex(VLAProtocolError, "physical prefix changed"):
                    self._infer(previous=_response(32)["action_pred"], mutate=change)

    def test_executed_arm_cannot_disagree_with_pinned_prediction(self):
        def change(out):
            out["follow1_pos"][2, 0] += 0.01

        with self.assertRaisesRegex(VLAProtocolError, "arm commands disagree"):
            self._infer(previous=_response(32)["action_pred"], mutate=change)

    def test_plain_reply_cannot_claim_a_prefix(self):
        with self.assertRaisesRegex(VLAProtocolError, "prefix length"):
            self._infer(mutate=lambda out: out["cb_rtc"].update(enabled=True))

    def test_plain_reply_need_not_ack_a_source_phase(self):
        result, _ = self._infer(mutate=lambda out: out["cb_rtc"].pop("source_phase_ns"))
        self.assertTrue(result["rtc_validation"]["ok"])

    def test_future_padding_cannot_be_used_as_a_pinned_interval(self):
        with self.assertRaisesRegex(VLAProtocolError, "extends into wire padding"):
            self._infer(previous=_response(33)["action_pred"], shift=29, delay=3)

    def test_trimmed_plan_shrinks_prefix_at_last_real_row(self):
        result, request = self._infer(previous=_response(32)["action_pred"], shift=29)
        self.assertEqual(request["inference_delay"], 2)
        self.assertEqual(result["rtc_validation"]["prefix_rows"], 3)

    def test_unknown_training_time_dialect_keeps_historical_behavior(self):
        md = _b7_metadata()
        md["cb_rtc"]["r_repr"] = "residual"
        result, _ = self._infer(metadata=md, mutate=lambda out: out.pop("cb_rtc"))
        self.assertFalse(result["rtc_validation"]["checked"])
        self.assertEqual(result["action_count"], 32)


if __name__ == "__main__":
    unittest.main()

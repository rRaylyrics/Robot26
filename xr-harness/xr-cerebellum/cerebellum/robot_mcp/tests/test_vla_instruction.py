import unittest

from robot_toolset_mcp.vla import (
    VLAProtocolError,
    infer_action_chunk,
    normalize_vla_instruction,
    vla_execution_label,
)


class VlaInstructionTest(unittest.TestCase):
    def test_preserves_backward_compatible_string(self):
        self.assertEqual(
            normalize_vla_instruction("  Pick  up the cup. "),
            "Pick up the cup.",
        )

    def test_normalizes_structured_task_and_subtask(self):
        value = {"task": " Put the cup away. ", "subtask": " Pick up  the cup. "}
        self.assertEqual(
            normalize_vla_instruction(value),
            {"task": "Put the cup away.", "subtask": "Pick up the cup."},
        )
        self.assertEqual(vla_execution_label(value), "Pick up the cup.")

    def test_accepts_detail_as_subtask_alias(self):
        value = {"task": "Put objects away.", "detail": "Pick up the cup."}
        self.assertEqual(
            normalize_vla_instruction(value),
            {"task": "Put objects away.", "subtask": "Pick up the cup."},
        )

    def test_rejects_invalid_structured_instruction(self):
        for value in (
            {},
            {"task": ""},
            {"task": "test", "extra": "value"},
            {"task": "test", "subtask": 3},
            {"task": "test", "subtask": "a", "detail": "b"},
        ):
            with self.subTest(value=value), self.assertRaises(VLAProtocolError):
                normalize_vla_instruction(value)

    def test_structured_instruction_reaches_transport_unchanged(self):
        captured = {}

        def transport(_uri, observation, _timeout):
            captured.update(observation)
            return {
                "follow1_pos": [[0.0] * 7, [0.1] * 7],
                "follow2_pos": [[0.0] * 7, [0.1] * 7],
            }

        result = infer_action_chunk(
            instruction={"task": "Put the cup away.", "subtask": "Pick it up."},
            views={
                "camera_front": b"front",
                "camera_left": b"left",
                "camera_right": b"right",
            },
            state={"follow1_pos": [0.0] * 7, "follow2_pos": [0.0] * 7},
            uri="ws://vla.test:1145",
            transport=transport,
        )

        self.assertEqual(
            captured["instruction"],
            {"task": "Put the cup away.", "subtask": "Pick it up."},
        )
        self.assertEqual(result["instruction"], captured["instruction"])
        self.assertEqual(captured["infer_mode"], "flow")


if __name__ == "__main__":
    unittest.main()

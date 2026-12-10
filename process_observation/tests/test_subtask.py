import base64
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import Mock

import numpy as np

import harness_example as harness
from process_observation import process_observation
from process_observation.qwen_vision import LabeledImage, QwenError, QwenResponse
from process_observation.subtask import SubtaskPlanner, read_subtask


INITIAL_TASK = "Fold the blue square towel once and put it in the yellow frame."
EMBODIMENT = "quanta_x1_pro/gripper-g"
JPEG = b"\xff\xd8fixture"
PLAN = {
    "instruction": "Pinch the two near corners of the blue square towel.",
    "success_condition": "Both near corners of the blue towel are held between the gripper fingers.",
    "remainder": "Fold the blue square towel once and put it in the yellow frame.",
}


def request(instruction=INITIAL_TASK):
    arm = {"position": np.array([0, 1, 2]), "rotation_rpy": [0, 0, 0], "gripper": 0.5}
    return {
        "instruction": instruction,
        "embodiment": EMBODIMENT,
        "normalization": "provided",
        "observation": {
            "images": {"front": JPEG, "left_wrist": base64.b64encode(JPEG).decode("ascii")},
            "state": {"left_ee": arm, "right_ee": arm},
        },
    }


def stub_planner():
    client = Mock()
    client.complete.return_value = QwenResponse(json.dumps(PLAN), 0.5, False)
    return client


class SubtaskTests(unittest.TestCase):
    def test_first_plan_uses_observation_and_preserves_original_request(self):
        source = request()
        client = stub_planner()
        planner = SubtaskPlanner(client)
        with redirect_stdout(io.StringIO()) as stdout:
            payload = process_observation(source, planner=planner)
            again = process_observation(source, planner=planner)
        self.assertEqual(again["instruction"], PLAN["instruction"])
        self.assertEqual(harness.pack(payload["observation"]), harness.pack(source["observation"]))
        self.assertEqual(source["instruction"], INITIAL_TASK)
        self.assertFalse(set(payload) & {"success_condition", "remainder"})
        self.assertEqual(client.complete.call_count, 1)
        text, images = client.complete.call_args.args
        context = json.loads(text)
        self.assertEqual(context["initial_task"], INITIAL_TASK)
        self.assertEqual(context["measured_state"]["left_ee"]["position"], [0, 1, 2])
        self.assertEqual(images, (
            LabeledImage("front · 当前画面 · 正面相机", "image/jpeg", JPEG),
            LabeledImage("left_wrist · 当前画面 · 左腕相机", "image/jpeg", JPEG),
        ))
        self.assertEqual(json.loads(stdout.getvalue())["remainder"], PLAN["remainder"])

    def test_unexecutable_and_incomplete_plans_are_rejected(self):
        for result in ([PLAN, PLAN], {**PLAN, "instruction": ""}, {**PLAN, "success_condition": ""}):
            with self.subTest(result=result), self.assertRaises(QwenError):
                read_subtask(json.dumps(result))
        self.assertEqual(read_subtask("```json\n" + json.dumps(PLAN) + "\n```").instruction, PLAN["instruction"])

    def test_no_usable_camera_prevents_planning(self):
        source = request()
        source["observation"]["images"] = {"front": b"invalid"}
        client = stub_planner()
        with self.assertRaises(QwenError):
            process_observation(source, planner=SubtaskPlanner(client))
        client.complete.assert_not_called()

    def test_current_plan_rejects_a_different_initial_task(self):
        client = stub_planner()
        planner = SubtaskPlanner(client)
        with redirect_stdout(io.StringIO()):
            process_observation(request(), planner=planner)
        with self.assertRaises(QwenError):
            process_observation(request("A different task."), planner=planner)
        self.assertEqual(client.complete.call_count, 1)


if __name__ == "__main__":
    unittest.main()

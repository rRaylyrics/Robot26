import base64
from contextlib import redirect_stdout
import io
import json
from threading import Thread
import unittest
from unittest.mock import Mock, patch

import numpy as np
from websockets.exceptions import ConnectionClosedError
from websockets.sync.client import connect
from websockets.sync.server import serve

import harness_example as harness
from process_observation import process_observation
from process_observation.qwen_vision import QwenError, QwenResponse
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
    return {
        "instruction": instruction,
        "embodiment": EMBODIMENT,
        "normalization": "provided",
        "observation": {
            "images": {"front": JPEG, "left_wrist": base64.b64encode(JPEG).decode("ascii")},
            "state": {"left_ee": {"position": np.array([0, 1, 2])}},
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
        self.assertEqual(context["image_order"], ["front", "left_wrist"])
        self.assertEqual(images, (("image/jpeg", JPEG), ("image/jpeg", JPEG)))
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

    def test_websocket_uses_same_subtask_and_stops_if_initial_task_changes(self):
        remote_requests = []
        metadata = harness.pack({"mock_wallx": True})
        arm = {"position": np.zeros((32, 3)), "rotation_rpy": np.zeros((32, 3)), "gripper": np.zeros(32)}
        response = harness.pack({"embodiment": EMBODIMENT, "actions": {"left_ee": arm, "right_ee": arm}})
        client = stub_planner()

        def mock_wallx(websocket):
            websocket.send(metadata)
            for _ in range(2):
                remote_requests.append(harness.unpack(websocket.recv(timeout=4)))
                websocket.send(response)

        with serve(mock_wallx, "127.0.0.1", 0) as upstream:
            Thread(target=upstream.serve_forever, daemon=True).start()
            endpoint = f"ws://127.0.0.1:{upstream.socket.getsockname()[1]}"
            with (patch.object(harness, "API_URL", endpoint),
                  patch.object(harness, "API_KEY", ""),
                  patch("process_observation.subtask.QwenVision.from_environment", return_value=client),
                  redirect_stdout(io.StringIO())):
                with serve(harness.handle_client, "127.0.0.1", 0) as relay:
                    Thread(target=relay.serve_forever, daemon=True).start()
                    url = f"ws://127.0.0.1:{relay.socket.getsockname()[1]}"
                    with connect(url, proxy=None) as robot:
                        self.assertEqual(robot.recv(timeout=4), metadata)
                        for _ in range(2):
                            robot.send(harness.pack(request()))
                            self.assertEqual(robot.recv(timeout=4), response)
                        robot.send(harness.pack(request("A different task.")))
                        with self.assertRaises(ConnectionClosedError):
                            robot.recv(timeout=4)
        self.assertEqual(client.complete.call_count, 1)
        self.assertEqual([item["instruction"] for item in remote_requests], [PLAN["instruction"]] * 2)
        self.assertTrue(all(item["observation"]["images"]["front"] == JPEG for item in remote_requests))


if __name__ == "__main__":
    unittest.main()

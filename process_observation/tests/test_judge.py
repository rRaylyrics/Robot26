import base64
from collections import Counter
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import connect
from websockets.sync.server import serve

import harness_example as harness
from process_observation.jev_judge import JevJudge
from process_observation.decision import fast_judge_subtask
from process_observation.judge import judge_subtask
from process_observation.observations import Observation
from process_observation.qwen_vision import QwenResponse, QwenVision
from process_observation.session import ObservationSession, ObservationSessionEnded
from process_observation.subtask import Subtask
from process_prediction.hold import hold_prediction
from run_log import run_logging


EMBODIMENT = "quanta_x1_pro/gripper-g"
INITIAL = "Fold the towel and put it in the yellow frame."
FIRST = Subtask("Grasp the near edge.", "Both grippers hold the edge.", "Fold and place the towel.")
SECOND = Subtask("Fold the towel.", "The towel lies folded.", "")


def request(x=0.1, gripper=0.2):
    arm = {"position": [x, 0.02, 0.15], "rotation_rpy": [0.01, 0, 0], "gripper": gripper}
    return {"instruction": INITIAL, "normalization": "provided", "embodiment": EMBODIMENT,
            "observation": {"images": {view: b"\xff\xd8" + f"{view}:{x}".encode()
                                      for view in ("front", "left_wrist", "right_wrist")},
                            "state": {"left_ee": arm, "right_ee": arm}}}


def vision_request(x=0.1):
    output = BytesIO()
    Image.new("RGB", (800, 400), "blue").save(output, format="PNG")
    payload = request(x)
    payload["observation"]["images"] = {camera: output.getvalue()
                                        for camera in payload["observation"]["images"]}
    return payload


def probabilities(status):
    return {option: float(option == status) for option in ("complete", "running", "failed", "uncertain")}


def action(x):
    arm = {"position": [[x, 0, 0]] * 32, "rotation_rpy": [[0, 0, 0]] * 32,
           "gripper": [0.4] * 32}
    return {"embodiment": EMBODIMENT, "actions": {"left_ee": arm, "right_ee": arm}}


def camera_frames(x):
    return tuple(("image/jpeg", image) for image in request(x)["observation"]["images"].values())


def image_frames(images):
    return tuple((image.mime_type, image.data) for image in images)


def verdict(status, evidence=("after.front",), *, reason=None):
    return {"status": status, "reason": reason or f"Observed {status}", "evidence": evidence}


def until(condition):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        result = condition()
        if result:
            return result
        sleep(0.01)
    raise AssertionError("condition did not become true")


class ControlledQwen:
    def __init__(self):
        self.requests = Queue()
        self.replies = Queue()

    def complete(self, prompt, images, *, system_prompt):
        self.requests.put((json.loads(prompt), images))
        reply = self.replies.get(timeout=4)
        return QwenResponse(json.dumps(reply), 0.01, False)

    def respond(self, result):
        self.replies.put(vars(result) if isinstance(result, Subtask) else result)


class JudgeTests(unittest.TestCase):
    def test_desktop_startup_hold_applies_measured_gripper_lower_limit(self):
        embodiment = "teletwin_desktop/gripper-g"
        state = request(gripper=0.025)["observation"]["state"]
        for measured in (-0.1, -0.002, -0.00057220458984375, 0.0):
            with self.subTest(measured=measured):
                state["right_ee"] = {**state["right_ee"], "gripper": measured}
                actions = hold_prediction(embodiment, state, None)["actions"]
                self.assertEqual(actions["left_ee"]["gripper"], [0.025] * 32)
                self.assertEqual(actions["right_ee"]["gripper"], [0.0] * 32)
        with self.assertRaisesRegex(ValueError, r"gripper out of range: right_ee.gripper"):
            hold_prediction(embodiment, state, {"left_ee": 0.025, "right_ee": -0.0005})
        state["right_ee"]["gripper"] = -0.1001
        with self.assertRaisesRegex(ValueError, r"gripper out of range: right_ee.gripper"):
            hold_prediction(embodiment, state, None)

    def make_session(self, *, decision_backend=None):
        qwen = ControlledQwen()
        session = ObservationSession(qwen, decision_backend=decision_backend)
        self.addCleanup(session.close)
        self.assertIsNone(session.observe(request()))
        qwen.requests.get(timeout=4)
        qwen.respond(FIRST)
        motion = until(lambda: session.observe(request()))
        return qwen, session, motion

    def test_fast_judge_limits_images_and_preserves_view_labels(self):
        start = Observation.from_payload(vision_request(), 1)
        latest = Observation.from_payload(vision_request(0.3), 2)
        backend = Mock(side_effect=[probabilities("uncertain"), probabilities("running")])

        result = fast_judge_subtask(backend, FIRST, start, latest)
        self.assertEqual(result.status, "running")
        first, second = (call.args[0] for call in backend.call_args_list)
        self.assertEqual([frame.label for frame in first.images], ["after.left_wrist"])
        self.assertEqual([frame.label for frame in second.images],
                         ["before.left_wrist", "before.right_wrist", "after.left_wrist", "after.right_wrist"])
        self.assertEqual([status for status, _ in first.options],
                         ["complete", "running", "failed", "uncertain"])
        context = json.loads(second.context)
        self.assertEqual([item["observation_number"] for item in context["observations"]], [1, 2])
        self.assertEqual(context["observations"][1]["measured_state"]["right_ee"]["position"][0], 0.3)
        for frame in second.images:
            with Image.open(BytesIO(frame.data)) as thumbnail:
                self.assertEqual(thumbnail.format, "JPEG")
                self.assertEqual(thumbnail.size, (640, 320))

    def test_fast_judge_rejects_invalid_scores_and_backend_errors(self):
        start = Observation.from_payload(vision_request(), 1)
        latest = Observation.from_payload(vision_request(0.3), 2)
        for scores in ({"complete": 1}, {**probabilities("complete"), "running": float("nan")}):
            with self.subTest(scores=scores):
                result = fast_judge_subtask(Mock(return_value=scores), FIRST, start, latest)
                self.assertEqual(result.status, "uncertain")
                self.assertEqual(result.error, "invalid_probabilities")
        backend = Mock(side_effect=TimeoutError("private endpoint"))
        result = fast_judge_subtask(backend, FIRST, start, latest)
        self.assertEqual(result.status, "uncertain")
        self.assertEqual(result.error, "TimeoutError")
        backend.assert_called_once()

    def test_fast_completion_needs_detailed_confirmation_on_fresh_frames(self):
        with redirect_stdout(StringIO()):
            backend = Mock(return_value=probabilities("complete"))
            qwen, session, motion = self.make_session(decision_backend=backend)
            session.action_sent(action(0.8))
            session.observe(vision_request(0.3))
            until(lambda: (session.poll(), session.phase == "confirming")[1])
            self.assertFalse(session.allows(motion))
            self.assertEqual(session.remaining_instruction, INITIAL)
            self.assertTrue(qwen.requests.empty())

            self.assertIsNone(session.observe(request(0.4)))
            _, images = qwen.requests.get(timeout=4)
            self.assertEqual(image_frames(images), camera_frames(0.1) + camera_frames(0.4))
            qwen.respond(verdict("running"))
            resumed = until(lambda: session.observe(request(0.4)))
            self.assertEqual(resumed.instruction, FIRST.instruction)
            self.assertFalse(session.allows(motion))
            self.assertTrue(session.allows(resumed))
            backend.assert_called_once()

    def test_pending_fast_judgment_allows_at_most_one_new_motion(self):
        with redirect_stdout(StringIO()):
            started = Event()
            release = Event()

            def backend(_request):
                started.set()
                release.wait(4)
                return probabilities("running")

            _, session, motion = self.make_session(decision_backend=backend)
            session.action_sent(action(0.8))
            session.observe(vision_request(0.3))
            try:
                self.assertTrue(started.wait(4))
                self.assertTrue(session.allows(motion))
                session.action_sent(action(0.81))
                session.observe(vision_request(0.4))
                self.assertFalse(session.allows(motion))
            finally:
                release.set()

    def test_consecutive_fast_running_triggers_detailed_review(self):
        with redirect_stdout(StringIO()):
            backend = Mock(return_value=probabilities("running"))
            qwen, session, motion = self.make_session(decision_backend=backend)
            for x in (0.3, 0.4, 0.5):
                self.assertTrue(session.allows(motion))
                session.action_sent(action(0.8))
                session.observe(vision_request(x))
                until(lambda: (session.poll(), session.judge_job is None)[1])

            self.assertEqual(backend.call_count, 3)
            self.assertEqual(session.phase, "confirming")
            self.assertTrue(qwen.requests.empty())
            self.assertIsNone(session.observe(request(0.6)))
            _, images = qwen.requests.get(timeout=4)
            self.assertEqual(image_frames(images), camera_frames(0.1) + camera_frames(0.6))
            qwen.respond(verdict("running"))
            self.assertIsNotNone(until(lambda: session.observe(request(0.6))))
            self.assertEqual(session.consecutive_fast_running, 0)

    def test_old_evidence_cannot_confirm_completion(self):
        client = Mock()
        start = Observation.from_payload(request(), 1)
        latest = Observation.from_payload(request(0.3), 2)
        for evidence in (("before.front",), ("after.left_ee",)):
            with self.subTest(evidence=evidence):
                client.complete.return_value = QwenResponse(json.dumps(verdict("complete", evidence)), 0.01, False)
                self.assertEqual(judge_subtask(client, FIRST, start, latest).status, "uncertain")

    def test_judge_labels_each_camera_in_http_request_without_arm_state(self):
        opener = Mock()
        response = {"choices": [{"message": {"content": json.dumps(verdict("complete"))}}]}
        opener.open.return_value = BytesIO(json.dumps(response).encode())
        client = QwenVision("https://test.invalid/v1", "fixture-key", 1, opener=opener)
        start_payload = request()
        del start_payload["observation"]["state"]
        start = Observation.from_payload(start_payload, 1)
        latest = Observation.from_payload(request(0.3), 2)
        self.assertEqual(judge_subtask(client, FIRST, start, latest).status, "complete")
        body = json.loads(opener.open.call_args.args[0].data)
        content = body["messages"][1]["content"]
        self.assertEqual(json.loads(content[0]["text"])["observations"], [
            {"role": "before", "observation_number": 1},
            {"role": "after", "observation_number": 2},
        ])
        self.assertEqual(content[1::2], [
            {"type": "text", "text": "before.front · 子任务开始时 · 正面相机"},
            {"type": "text", "text": "before.left_wrist · 子任务开始时 · 左腕相机"},
            {"type": "text", "text": "before.right_wrist · 子任务开始时 · 右腕相机"},
            {"type": "text", "text": "after.front · 最新画面 · 正面相机"},
            {"type": "text", "text": "after.left_wrist · 最新画面 · 左腕相机"},
            {"type": "text", "text": "after.right_wrist · 最新画面 · 右腕相机"},
        ])
        frames = camera_frames(0.1) + camera_frames(0.3)
        self.assertEqual(content[2::2], [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}
            for mime, data in frames
        ])

    def test_failed_subtask_replans_with_evidence_and_latest_observation(self):
        terminal = StringIO()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with redirect_stdout(terminal), run_logging(Path(temp.name)) as log_path:
            qwen, session, _ = self.make_session()
            session.action_sent(action(0.8))
            session.observe(request(0.3))
            judged, judged_images = qwen.requests.get(timeout=4)
            session.observe(request(0.35))
            qwen.respond(verdict("failed", ("before.left_wrist", "after.front", "after.right_wrist"),
                                 reason="The right corner slipped from the gripper."))
            until(lambda: (session.poll(), session.phase == "planning")[1])
            new_plan, images = qwen.requests.get(timeout=4)
            self.assertEqual(new_plan["remaining_task"], INITIAL)
            self.assertNotEqual(new_plan["remaining_task"], FIRST.remainder)
            self.assertEqual(new_plan["measured_state"]["right_ee"]["position"][0], 0.35)
            failure = new_plan["failure"]
            self.assertEqual(failure["instruction"], FIRST.instruction)
            self.assertEqual(failure["reason"], "The right corner slipped from the gripper.")
            self.assertEqual(failure["judged_motion"], 1)
            before, after = judged["observations"]
            self.assertGreater(failure["latest_observation"], after["observation_number"])
            self.assertEqual(failure["evidence"], [
                {"source": "before.left_wrist", "observation_number": before["observation_number"],
                 "image_label": "failure.before.left_wrist"},
                {"source": "after.front", "observation_number": after["observation_number"],
                 "image_label": "failure.after.front"},
                {"source": "after.right_wrist", "observation_number": after["observation_number"],
                 "image_label": "failure.after.right_wrist"},
            ])
            self.assertEqual([image.label for image in images], [
                "front · 当前画面 · 正面相机",
                "left_wrist · 当前画面 · 左腕相机",
                "right_wrist · 当前画面 · 右腕相机",
                "failure.before.left_wrist · 失败子任务开始时 · 左腕相机",
                "failure.after.front · 确认失败时的画面 · 正面相机",
                "failure.after.right_wrist · 确认失败时的画面 · 右腕相机",
            ])
            self.assertEqual(image_frames(images), camera_frames(0.35)
                             + (camera_frames(0.1)[1], camera_frames(0.3)[0], camera_frames(0.3)[2]))
            qwen.respond(SECOND)
            self.assertEqual(until(lambda: session.observe(request(0.35))).instruction, SECOND.instruction)
        plans = [json.loads(line) for line in terminal.getvalue().splitlines() if '"event": "subtask_plan"' in line]
        self.assertNotIn("failed_motion", plans[0])
        self.assertEqual(plans[1]["failed_motion"], 1)
        self.assertEqual(plans[1]["success_condition"], SECOND.success_condition)
        self.assertEqual(plans[1]["remainder"], SECOND.remainder)
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        judgment = next(record for record in records if record["event"] == "subtask_judgment")
        self.assertEqual(judgment["status"], "failed")
        frames = judgment["frames"]
        self.assertEqual(set(frames), {image.label.split()[0] for image in judged_images})
        for image in judged_images:
            self.assertEqual((log_path.parent / frames[image.label.split()[0]]).read_bytes(), image.data)

    def test_uncertain_rechecks_new_observations_until_motion_can_resume(self):
        with redirect_stdout(StringIO()):
            qwen, session, motion = self.make_session()
            session.action_sent(action(0.8))
            session.observe(request(0.3))
            for current, following in ((0.3, 0.4), (0.4, 0.5), (0.5, 0.6)):
                _, images = qwen.requests.get(timeout=4)
                self.assertEqual(image_frames(images), camera_frames(0.1) + camera_frames(current))
                qwen.respond(verdict("uncertain", ()))
                until(lambda: (session.poll(), session.judge_job is None)[1])
                self.assertEqual(session.phase, "confirming")
                self.assertFalse(session.allows(motion))
                self.assertEqual(session.sent_motion, 1)
                self.assertEqual(session.remaining_instruction, INITIAL)
                self.assertTrue(qwen.requests.empty())
                self.assertIsNone(session.observe(request(following)))

            qwen.requests.get(timeout=4)
            qwen.respond(verdict("running"))
            resumed = until(lambda: session.observe(request(0.6)))
            self.assertEqual(resumed.instruction, motion.instruction)
            self.assertFalse(session.allows(motion))
            self.assertTrue(session.allows(resumed))

    def test_first_motion_waits_for_a_readable_start_image(self):
        with redirect_stdout(StringIO()):
            _, session, _ = self.make_session()
            blind = request(0.2)
            blind["observation"]["images"] = {}
            self.assertIsNone(session.observe(blind))
            self.assertIsNone(session.subtask_start)
            self.assertIsNotNone(session.observe(request(0.3)))
            session.action_sent(action(0.8))
            self.assertEqual(session.subtask_start.images, Observation.from_payload(request(0.3), 0).images)

    def test_final_completion_ends_without_another_plan(self):
        with redirect_stdout(StringIO()):
            qwen = ControlledQwen()
            session = ObservationSession(qwen)
            self.addCleanup(session.close)
            session.observe(request())
            qwen.requests.get(timeout=4)
            qwen.respond(SECOND)
            until(lambda: session.observe(request()))
            session.action_sent(action(0.8))
            session.observe(request(0.3))
            qwen.requests.get(timeout=4)
            qwen.respond(verdict("complete"))
            with self.assertRaises(ObservationSessionEnded) as caught:
                until(lambda: (session.poll(), False)[1])
            self.assertEqual(caught.exception.status, "complete")
            self.assertEqual(session.remaining_instruction, "")
            self.assertTrue(qwen.requests.empty())

    def test_final_send_gate_discards_prepared_chunk(self):
        robot = Mock()
        with redirect_stdout(StringIO()):
            self.assertFalse(harness.return_prediction(robot, action(0.8), before_send=lambda: False))
        robot.send.assert_not_called()

    def test_late_completion_needs_evidence_after_last_sent_motion(self):
        with redirect_stdout(StringIO()):
            qwen, session, motion = self.make_session()
            session.action_sent(action(0.8))
            session.poll()
            self.assertIsNone(session.judge_job)
            next_motion = session.observe(request(0.15))
            first, _ = qwen.requests.get(timeout=4)
            self.assertEqual(motion, next_motion)
            session.action_sent(action(0.81))
            session.observe(request(0.2))
            qwen.respond(verdict("complete"))
            until(lambda: (session.poll(), session.phase == "confirming")[1])
            confirmation, images = qwen.requests.get(timeout=4)
            self.assertEqual(confirmation["observations"][0], first["observations"][0])
            self.assertEqual(image_frames(images), camera_frames(0.1) + camera_frames(0.2))
            self.assertFalse(session.allows(motion))
            self.assertEqual(session.remaining_instruction, INITIAL)
            qwen.respond(verdict("complete"))
            until(lambda: (session.poll(), session.phase == "planning")[1])
            next_plan, _ = qwen.requests.get(timeout=4)
            self.assertEqual(next_plan["remaining_task"], FIRST.remainder)
            self.assertNotIn("failure", next_plan)
            qwen.respond(SECOND)
            self.assertEqual(until(lambda: session.observe(request(0.2))).instruction, SECOND.instruction)

    def test_replans_only_from_latest_confirmed_failure(self):
        with redirect_stdout(StringIO()):
            qwen, session, _ = self.make_session()
            session.action_sent(action(0.8))
            session.observe(request(0.15))
            qwen.requests.get(timeout=4)
            qwen.respond(verdict("complete"))
            until(lambda: (session.poll(), session.phase == "planning")[1])
            qwen.requests.get(timeout=4)
            qwen.respond(SECOND)
            until(lambda: session.observe(request(0.15)))

            session.action_sent(action(0.82))
            session.observe(request(0.2))
            qwen.requests.get(timeout=4)
            session.action_sent(action(0.83))
            session.observe(request(0.25))
            qwen.respond(verdict("failed", reason="Stale failure"))
            until(lambda: (session.poll(), session.phase == "confirming")[1])
            confirmation, images = qwen.requests.get(timeout=4)
            self.assertNotIn("failure", confirmation)
            self.assertEqual(image_frames(images), camera_frames(0.15) + camera_frames(0.25))
            qwen.respond(verdict("failed", reason="Confirmed latest failure"))
            until(lambda: (session.poll(), session.phase == "planning")[1])
            new_plan, images = qwen.requests.get(timeout=4)
            self.assertEqual(new_plan["remaining_task"], FIRST.remainder)
            self.assertEqual(new_plan["failure"]["instruction"], SECOND.instruction)
            self.assertEqual(new_plan["failure"]["reason"], "Confirmed latest failure")
            self.assertEqual(new_plan["failure"]["judged_motion"], 3)
            self.assertEqual(new_plan["failure"]["evidence"][0]["image_label"], "front")
            self.assertEqual(len(images), 3)
            qwen.respond(SECOND)
            until(lambda: session.observe(request(0.25)))

    def test_late_running_result_judges_only_the_latest_pending_observation(self):
        with redirect_stdout(StringIO()):
            qwen, session, motion = self.make_session()
            session.action_sent(action(0.8))
            session.observe(request(0.15))
            first, first_images = qwen.requests.get(timeout=4)
            self.assertEqual(image_frames(first_images), camera_frames(0.1) + camera_frames(0.15))
            for x in (0.2, 0.25, 0.3):
                self.assertTrue(session.allows(motion))
                session.action_sent(action(0.8))
                session.observe(request(x))
            self.assertTrue(qwen.requests.empty())
            qwen.respond(verdict("running"))
            until(lambda: (session.poll(), not qwen.requests.empty())[1])
            latest, images = qwen.requests.get(timeout=4)
            self.assertEqual(latest["observations"][0], first["observations"][0])
            self.assertEqual(image_frames(images), camera_frames(0.1) + camera_frames(0.3))
            qwen.respond(verdict("running"))

    def test_websocket_holds_while_old_wallx_reply_is_still_pending(self):
        qwen = ControlledQwen()
        old_requested = Event()
        release_old = Event()
        relay_finished = Event()
        sent_to_wallx = []
        metadata = harness.pack({"ready": True})
        first = harness.pack(action(0.8))
        obsolete = harness.pack(action(0.9))
        second = harness.pack(action(0.7))

        def wallx(ws):
            ws.send(metadata)
            for reply in (first, obsolete, second):
                packet = harness.unpack(ws.recv(timeout=4))
                sent_to_wallx.append(packet["instruction"])
                if reply == obsolete:
                    old_requested.set()
                    if not release_old.wait(4):
                        return
                ws.send(reply)

        def relay_client(ws):
            try:
                harness.handle_client(ws)
            finally:
                relay_finished.set()

        output = StringIO()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        try:
            with serve(wallx, "127.0.0.1", 0) as upstream:
                Thread(target=upstream.serve_forever, daemon=True).start()
                upstream_url = f"ws://127.0.0.1:{upstream.socket.getsockname()[1]}"
                with (patch.object(harness, "API_URL", upstream_url), patch.object(harness, "API_KEY", ""),
                      patch("process_observation.subtask.QwenVision.from_environment", return_value=qwen),
                      redirect_stdout(output), run_logging(Path(temp.name)) as log_path):
                    with serve(relay_client, "127.0.0.1", 0) as relay:
                        Thread(target=relay.serve_forever, daemon=True).start()
                        relay_url = f"ws://127.0.0.1:{relay.socket.getsockname()[1]}"
                        with connect(relay_url, proxy=None) as robot:
                            self.assertEqual(robot.recv(timeout=4), metadata)

                            def exchange(x):
                                robot.send(harness.pack(request(x)))
                                return robot.recv(timeout=4)

                            initial = request()
                            arms = initial["observation"]["state"]
                            arms["right_ee"] = {**arms["right_ee"], "gripper": -0.00057220459}
                            robot.send(harness.pack(initial))
                            started = harness.unpack(robot.recv(timeout=4))["actions"]
                            np.testing.assert_array_equal(started["left_ee"]["position"],
                                                          [[0.1, 0.02, 0.15]] * 32)
                            self.assertEqual(started["left_ee"]["gripper"], [0.2] * 32)
                            self.assertEqual(started["right_ee"]["gripper"], [0.0] * 32)
                            qwen.requests.get(timeout=4)
                            qwen.respond(FIRST)
                            until(lambda: exchange(0.12) == first)

                            robot.send(harness.pack(request(0.2)))
                            judge_payload, images = qwen.requests.get(timeout=4)
                            self.assertEqual(image_frames(images), camera_frames(0.12) + camera_frames(0.2))
                            self.assertIn("observations", judge_payload)
                            self.assertTrue(old_requested.wait(4), "Wall-X blocked on Qwen judgment")
                            qwen.respond(verdict("uncertain", ()))
                            handoff_frame = robot.recv(timeout=4)
                            self.assertNotEqual(handoff_frame, obsolete)
                            targets = harness.unpack(handoff_frame)["actions"]
                            for arm in ("left_ee", "right_ee"):
                                np.testing.assert_array_equal(targets[arm]["position"], [[0.2, 0.02, 0.15]] * 32)
                                self.assertEqual(targets[arm]["gripper"], [0.4] * 32)
                            self.assertEqual(exchange(0.23), handoff_frame)
                            recheck, images = qwen.requests.get(timeout=4)
                            self.assertEqual(recheck["observations"][0], judge_payload["observations"][0])
                            self.assertEqual(image_frames(images), camera_frames(0.12) + camera_frames(0.23))
                            qwen.respond(verdict("complete"))
                            until(lambda: exchange(0.24) == handoff_frame and not qwen.requests.empty())
                            plan, _ = qwen.requests.get(timeout=4)
                            self.assertEqual(plan["remaining_task"], FIRST.remainder)
                            qwen.respond(SECOND)
                            self.assertEqual(exchange(0.25), handoff_frame)
                            release_old.set()
                            until(lambda: exchange(0.27) == second)
                        self.assertTrue(relay_finished.wait(4), "Harness did not close the session")
        finally:
            release_old.set()

        self.assertEqual(sent_to_wallx, [FIRST.instruction, FIRST.instruction, SECOND.instruction])
        self.assertIn("Discarded obsolete Wall-X response", output.getvalue())
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(all(record["timestamp"] for record in records))
        self.assertEqual(len({record["session_id"] for record in records}), 1)
        judgments = [record for record in records if record["event"] == "subtask_judgment"]
        self.assertEqual([(record["status"], record["judged_motion"]) for record in judgments],
                         [("uncertain", 1), ("complete", 1)])
        self.assertNotIn("frames", judgments[0])
        frames = judgments[1]["frames"]
        self.assertEqual(len(frames), 6)
        self.assertEqual((log_path.parent / frames["before.front"]).read_bytes(), camera_frames(0.12)[0][1])
        self.assertEqual((log_path.parent / frames["after.front"]).read_bytes(), camera_frames(0.23)[0][1])
        sent = [(index, record) for index, record in enumerate(records)
                if record["event"] == "client_reply_sent"]
        holds = [record for _, record in sent if record["kind"] == "hold"]
        self.assertIn(harness.unpack(handoff_frame)["actions"], [record["actions"] for record in holds])
        discard = next(index for index, record in enumerate(records)
                       if record["event"] == "wallx_response_discarded")
        motions = [(index, record["instruction"], record["actions"]) for index, record in sent
                   if record["kind"] == "motion"]
        self.assertEqual([(instruction, actions) for _, instruction, actions in motions],
                         [(FIRST.instruction, action(0.8)["actions"]),
                          (SECOND.instruction, action(0.7)["actions"])])
        self.assertLess(motions[0][0], discard)
        self.assertLess(discard, motions[1][0])
        self.assertEqual(records[-1]["event"], "session_ended")

    def test_websocket_jev_rechecks_stale_failure_and_logs_exact_inputs(self):
        qwen = ControlledQwen()
        vision = Mock()
        jev_requests = Queue()
        jev_replies = Queue()
        release_obsolete = Event()
        relay_finished = Event()
        sent_to_wallx = Counter()
        metadata = harness.pack({"ready": True})
        first, second, recovery = (harness.pack(action(x)) for x in (0.81, 0.82, 0.83))
        scores = {"complete": 0.05, "running": 0.05, "failed": 0.85, "uncertain": 0.05}

        def decide(images, **context):
            jev_requests.put((images, context))
            status, probabilities = jev_replies.get(timeout=4)
            return {"status": status, "probabilities": probabilities}

        vision.decide.side_effect = decide

        def packet(x, *, missing_right=False):
            payload = request(x)
            images = payload["observation"]["images"]
            for index, view in enumerate(tuple(images)):
                if missing_right and view == "right_wrist":
                    del images[view]
                    continue
                buffer = BytesIO()
                Image.new("RGB", (100, 80), (round(100 * x), index * 90, 0)).save(buffer, "PNG")
                images[view] = buffer.getvalue()
            return harness.pack(payload)

        def wallx(ws):
            ws.send(metadata)
            for message in ws:
                instruction = harness.unpack(message)["instruction"]
                sent_to_wallx[instruction] += 1
                count = sent_to_wallx[instruction]
                if instruction == FIRST.instruction:
                    if count <= 2:
                        ws.send((first, second)[count - 1])
                    elif release_obsolete.wait(4):
                        ws.send(harness.pack(action(0.99)))
                elif count == 1:
                    ws.send(recovery)
                    relay_finished.wait(4)
                    return

        def relay_client(ws):
            try:
                harness.handle_client(ws, jev_judge=JevJudge(vision))
            finally:
                relay_finished.set()

        with TemporaryDirectory() as temp, run_logging(Path(temp)) as log_path, redirect_stdout(StringIO()):
            with serve(wallx, "127.0.0.1", 0) as upstream:
                Thread(target=upstream.serve_forever, daemon=True).start()
                upstream_url = f"ws://127.0.0.1:{upstream.socket.getsockname()[1]}"
                with (patch.object(harness, "API_URL", upstream_url), patch.object(harness, "API_KEY", ""),
                      patch("process_observation.subtask.QwenVision.from_environment", return_value=qwen),
                      serve(relay_client, "127.0.0.1", 0) as relay):
                    Thread(target=relay.serve_forever, daemon=True).start()
                    relay_url = f"ws://127.0.0.1:{relay.socket.getsockname()[1]}"
                    try:
                        with connect(relay_url, proxy=None) as robot:
                            self.assertEqual(robot.recv(timeout=4), metadata)

                            def exchange(x, **fields):
                                robot.send(packet(x, **fields))
                                return robot.recv(timeout=4)

                            exchange(0.1)
                            qwen.requests.get(timeout=4)
                            qwen.respond(FIRST)
                            for _ in range(2):
                                held = harness.unpack(exchange(0.11, missing_right=True))
                                np.testing.assert_array_equal(held["actions"]["left_ee"]["position"],
                                                              [[0.1, 0.02, 0.15]] * 32)
                            until(lambda: exchange(0.12) == first)

                            self.assertEqual(exchange(0.2), second)
                            first_images, initial = jev_requests.get(timeout=4)
                            self.assertEqual(initial["task"], FIRST.instruction)
                            self.assertTrue(qwen.requests.empty())
                            jev_replies.put(("failed", scores))
                            held = harness.unpack(exchange(0.23))
                            self.assertEqual(held["actions"]["left_ee"]["gripper"], [0.4] * 32)
                            retry_images, retry = jev_requests.get(timeout=4)
                            self.assertEqual(retry, initial)
                            self.assertTrue(qwen.requests.empty())
                            self.assertEqual(retry_images[0].tobytes(), first_images[0].tobytes())
                            self.assertNotEqual(retry_images[2].tobytes(), first_images[2].tobytes())

                            jev_replies.put(("failed", scores))
                            until(lambda: (exchange(0.24), not qwen.requests.empty())[1])
                            plan, plan_images = qwen.requests.get(timeout=4)
                            self.assertEqual(plan["remaining_task"], INITIAL)
                            self.assertEqual(plan["failure"]["judged_motion"], 2)
                            self.assertEqual(plan["failure"]["evidence"], [])
                            self.assertEqual(
                                [frame["source"] for frame in plan["failure"]["judgment_inputs"]],
                                ["before.front", "before.wrists", "after.front", "after.wrists"],
                            )
                            self.assertEqual(len(plan_images), 7)
                            for source, judged_image in zip(plan_images[3:], retry_images):
                                with Image.open(BytesIO(source.data)) as decoded:
                                    self.assertEqual(decoded.tobytes(), judged_image.tobytes())
                            qwen.respond(SECOND)
                            release_obsolete.set()
                            until(lambda: exchange(0.25) == recovery)

                            robot.send(packet(0.3))
                            final_images, final_context = jev_requests.get(timeout=4)
                            self.assertEqual(final_context["task"], SECOND.instruction)
                            jev_replies.put(("complete", {**scores, "complete": 0.85, "failed": 0.05}))
                            with self.assertRaises(ConnectionClosedOK):
                                robot.recv(timeout=4)
                        self.assertTrue(relay_finished.wait(4))
                    finally:
                        release_obsolete.set()

            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            judgments = [record for record in records if record["event"] == "subtask_judgment"]
            self.assertEqual([(item["backend"], item["status"], item["stale"]) for item in judgments],
                             [("jev", "failed", True), ("jev", "failed", False), ("jev", "complete", False)])
            self.assertEqual(judgments[1]["probabilities"], scores)
            for item, input_images in zip(judgments, (first_images, retry_images, final_images)):
                self.assertGreaterEqual(item["elapsed_seconds"], 0)
                self.assertEqual(len(item["frames"]), 4)
                for view, sent in zip(item["image_sources"], input_images):
                    with Image.open(log_path.parent / item["frames"][view]) as saved:
                        self.assertEqual(saved.size, sent.size)
                        self.assertEqual(saved.tobytes(), sent.tobytes())
            self.assertEqual(records[-1]["status"], "complete")


if __name__ == "__main__":
    unittest.main()

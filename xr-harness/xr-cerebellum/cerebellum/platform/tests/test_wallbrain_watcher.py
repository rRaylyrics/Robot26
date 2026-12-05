# -*- coding: utf-8 -*-
"""Wall Brain ``wallbrain_choice`` protocol + ten-image selection tests.

The HTTP tests use a real local ``http.server`` so the vendored standard-library
client builds/parses actual JSON over a socket (no mocked transport).  The
watcher test calls the real ``_wallbrain_judge`` branch with the shared
``select_p12a_frames`` helper; no second implementation of the protocol lives
here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))
sys.path.insert(0, str(PLATFORM / "tests"))

import watcher  # noqa: E402
from wallbrain_choice import Client  # noqa: E402
from wallbrain_choice.client import LABELS, MODEL, build_request  # noqa: E402
from watcher.wallbrain_mixin import WallbrainMixin, select_p12a_frames  # noqa: E402

TOKEN_IDS = {"A": 32, "B": 33, "C": 34, "D": 35}
PROMPT = (PLATFORM / "wallbrain_choice" / "P12a.txt").read_text(encoding="utf-8")
IMAGES = [(f"image {i}", b"\xff\xd8\xff" + bytes([i])) for i in range(10)]
TASK = {"step": 1, "instruction": "put the cup in the bowl"}


def _snap(ts, marker):
    raw = base64.b64encode(b"\xff\xd8\xff" + bytes([marker])).decode("ascii")
    return {
        "ts": ts, "front": raw, "left": raw, "right": raw,
        "front_frame_id": f"front-{marker}", "left_frame_id": f"left-{marker}",
        "right_frame_id": f"right-{marker}", "camera_samples": {},
    }


class _Handler(BaseHTTPRequestHandler):
    choice = "A"
    missing = None
    http_status = 200
    token_mode = "ok"
    seen: list = []

    def log_message(self, *args):
        pass

    def _json(self, payload, status=200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/v1/models":
            if getattr(self, "private_models", False):
                self._json({"error": "discovery forbidden"}, 403)
                return
            self._json({"data": [{"id": MODEL}]})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, body))
        if self.path == "/tokenize":
            if self.token_mode == "multi":
                self._json({"tokens": [TOKEN_IDS[body["prompt"]], 99]})
            elif self.token_mode == "duplicate":
                self._json({"tokens": [32]})
            else:
                self._json({"tokens": [TOKEN_IDS[body["prompt"]]]})
            return
        if getattr(self, "strict", False) and "regex" in body:
            self._json({"error": "unknown field"}, 400)
            return
        if self.http_status != 200:
            self._json({"error": "upstream unavailable"}, self.http_status)
            return
        entries = [
            {"token": f"token_id:{TOKEN_IDS[letter]}", "logprob": value}
            for letter, value in zip(
                "ABCD",
                [(-1.0 if letter == self.choice else -2.0 - index * 0.5)
                 for index, letter in enumerate("ABCD")],
            )
        ]
        chosen = next(item for item in entries if item["token"] == f"token_id:{TOKEN_IDS[self.choice]}")
        top = entries
        if self.missing:
            top = [item for item in entries
                   if item["token"] != f"token_id:{TOKEN_IDS[self.missing]}"]
        if self.token_mode == "literal":
            for index, item in enumerate(entries):
                item["token"] = "ABCD"[index]
        self._json({
            "model": body["model"],
            "usage": {"prompt_tokens": 100, "completion_tokens": 1},
            "choices": [{
                "finish_reason": "length",
                "message": {"content": self.choice},
                "logprobs": {"content": [{
                    "token": chosen["token"], "logprob": chosen["logprob"],
                    "top_logprobs": top,
                }]},
            }],
        })


def _serve(**attrs):
    handler = type("Handler", (_Handler,), dict(attrs, seen=[]))
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        thread.join()
        server.server_close()

    return server, handler, stop


class ProtocolHttpTests(unittest.TestCase):
    def test_request_shape_and_four_state_mapping(self):
        for letter, state in LABELS.items():
            server, handler, stop = _serve(choice=letter)
            self.addCleanup(stop)
            client = Client(f"http://127.0.0.1:{server.server_port}/v1")
            result = client.predict(TASK, IMAGES, PROMPT)
            self.assertEqual(result["state"], state)
            self.assertAlmostEqual(sum(result["probabilities"].values()), 1.0, places=6)
            self.assertEqual(result["label_mapping"], LABELS)
            self.assertEqual(result["image_count"], 10)
            paths = [path for path, _body in handler.seen]
            self.assertEqual(paths, ["/tokenize"] * 4 + ["/v1/chat/completions"])
            request = handler.seen[-1][1]
            self.assertEqual(request["max_tokens"], 1)
            self.assertFalse(request["chat_template_kwargs"]["enable_thinking"])
            self.assertEqual(request["allowed_token_ids"], list(TOKEN_IDS.values()))
            self.assertEqual(request["logprob_token_ids"], list(TOKEN_IDS.values()))
            self.assertTrue(request["return_tokens_as_token_ids"])
            self.assertEqual(
                sum(part["type"] == "image_url"
                    for part in request["messages"][1]["content"]), 10)
            self.assertIn("本次采用四选一输出协议", request["messages"][0]["content"])
            self.assertEqual(len(result["image_sha256"]), 10)
            self.assertEqual(result["response"]["choices"][0]["finish_reason"], "length")

    def test_missing_candidate_is_an_error_not_zero_fill(self):
        server, _handler, stop = _serve(choice="A", missing="C")
        self.addCleanup(stop)
        client = Client(f"http://127.0.0.1:{server.server_port}/v1")
        with self.assertRaisesRegex(ValueError, "Missing"):
            client.predict(TASK, IMAGES, PROMPT)

    def test_http_failure_is_transport_error(self):
        server, _handler, stop = _serve(choice="A", http_status=500)
        self.addCleanup(stop)
        client = Client(f"http://127.0.0.1:{server.server_port}/v1")
        with self.assertRaises(Exception):
            client.predict(TASK, IMAGES, PROMPT)

    def test_preflight_rejects_bad_tokenizer(self):
        for mode in ("multi", "duplicate"):
            server, _handler, stop = _serve(choice="A", token_mode=mode)
            self.addCleanup(stop)
            client = Client(f"http://127.0.0.1:{server.server_port}/v1")
            with self.assertRaises(ValueError):
                client.preflight()

    def test_build_request_rejects_nine_images_and_duplicate_tokens(self):
        with self.assertRaises(ValueError):
            build_request(TASK, IMAGES[:9], PROMPT, TOKEN_IDS)
        with self.assertRaises(ValueError):
            build_request(TASK, IMAGES, PROMPT, {"A": 32, "B": 32, "C": 34, "D": 35})


class FrameSelectionTests(unittest.TestCase):
    def test_link_reuses_the_previous_request_and_preserves_fresh_current(self):
        watcher = WallbrainMixin()
        watcher._link_previous_dispatch = None
        watcher.buf_lock = threading.Lock()
        watcher._wallbrain_history = []
        initial = _snap(100, 0)
        def plan(seq, index, scope):
            current = _snap(100 + index / 10, index)
            watcher._wallbrain_history = [(100 + i / 10, _snap(100 + i / 10, i))
                                          for i in range(max(0, index - 40), index)]
            bound = watcher._link_dispatch_snapshot(seq, current, initial, scope)
            return watcher._wallbrain_images(bound, initial)
        a = plan(1, 40, "step1")
        b = plan(2, 71, "step1")
        c = plan(3, 100, "step1")
        for seq, prev, curr, now in [(1, a, b, 107.1), (2, b, c, 110)]:
            ids = {(im["snap_ts"], im["camera"], im["data"]) for im in prev[:9]}
            self.assertTrue(all((im["snap_ts"], im["camera"], im["data"]) in ids for im in curr[:6]))
            self.assertTrue(all(im["reused_from_seq"] == seq for im in curr[:6]))
            self.assertLess(curr[0]["snap_ts"], curr[3]["snap_ts"])
            self.assertEqual([im["snap_ts"] for im in curr[6:9]], [now]*3)
        d = plan(4, 131, "correction")
        self.assertTrue(all(im["reused_from_seq"] is None for im in d[:6]))
        self.assertEqual(d[0]["snap_ts"], 113.1)
        e = plan(5, 240, "correction")
        self.assertTrue(all(im["reused_from_seq"] is None for im in e[:6]))
        self.assertNotEqual(e[0]["snap_ts"], e[3]["snap_ts"])

    def test_fast_capture_does_not_collapse_the_history_ring(self):
        watcher = WallbrainMixin()
        watcher._wallbrain_history = []
        for i in range(121):
            watcher._record_wallbrain_frame(_snap(100 + i / 30, i))
        self.assertGreater(len(watcher._wallbrain_history), 30)
        self.assertEqual(watcher._wallbrain_history[0][0], 100)
        self.assertGreaterEqual(watcher._wallbrain_history[-1][0], 103.9)

    def test_uses_actual_history_and_never_future_frames(self):
        history = [
            (99.0, _snap(99.0, 1)),  # before step start -> ineligible
            (100.0, _snap(100.0, 2)),
            (101.0, _snap(101.0, 3)),
            (102.5, _snap(102.5, 4)),
            (105.0, _snap(105.0, 5)),  # future -> ineligible
        ]
        current = _snap(104.0, 6)
        initial = _snap(100.0, 7)
        images = select_p12a_frames(history, current, initial)
        self.assertEqual(len(images), 10)
        self.assertEqual([image["slot"] for image in images],
                         ["history_3"] * 3 + ["history_1_5"] * 3
                         + ["current"] * 3 + ["initial"])
        self.assertAlmostEqual(images[0]["snap_ts"], 101.0)
        self.assertAlmostEqual(images[0]["advance_s"], 3.0)
        self.assertAlmostEqual(images[3]["snap_ts"], 102.5)
        self.assertAlmostEqual(images[3]["advance_s"], 1.5)
        self.assertEqual(images[9]["snap_ts"], 100.0)
        self.assertTrue(images[0]["label"].startswith("HISTORY t-3.0s"))
        self.assertTrue(images[3]["label"].startswith("HISTORY t-1.5s"))

    def test_short_step_uses_step_start_not_previous_step_or_initial_as_history(self):
        history = [
            (97.0, _snap(97.0, 1)),  # previous step
            (98.0, _snap(98.0, 2)),  # previous step
        ]
        current = _snap(103.0, 3)
        initial = _snap(101.5, 4)
        images = select_p12a_frames(history, current, initial)
        self.assertEqual(images[0]["snap_ts"], 103.0)
        self.assertEqual(images[0]["advance_s"], 0.0)
        self.assertEqual(images[3]["snap_ts"], 103.0)
        self.assertEqual(images[3]["advance_s"], 0.0)
        self.assertEqual(images[9]["slot"], "initial")
        self.assertEqual(images[9]["snap_ts"], 101.5)
        self.assertTrue(all(image["snap_ts"] >= 101.5 for image in images[:9]))
        self.assertTrue(all(image["snap_ts"] <= 103.0 for image in images[:9]))

    def test_cross_step_history_does_not_mix_prior_step_start(self):
        history = [
            (90.0, _snap(90.0, 1)),
            (99.0, _snap(99.0, 2)),
            (100.0, _snap(100.0, 3)),
            (101.0, _snap(101.0, 4)),
            (103.0, _snap(103.0, 5)),
        ]
        current = _snap(104.0, 6)
        initial = _snap(100.0, 7)  # current step start
        images = select_p12a_frames(history, current, initial)
        self.assertGreaterEqual(images[0]["snap_ts"], 100.0)
        self.assertGreaterEqual(images[3]["snap_ts"], 100.0)

    def test_missing_initial_or_camera_raises(self):
        current = _snap(104.0, 1)
        with self.assertRaisesRegex(ValueError, "INITIAL"):
            select_p12a_frames([], current, {})
        broken = dict(current)
        broken["left"] = ""
        with self.assertRaisesRegex(ValueError, "left image is missing"):
            select_p12a_frames([], broken, _snap(100.0, 2))


class WatcherBranchTests(unittest.TestCase):
    def _fake(self, server, initial, history):
        args = types.SimpleNamespace(
            task_id="run-wb", vlm_base_url=f"http://127.0.0.1:{server.server_port}/v1",
            vlm_model=MODEL, vlm_api_key="", wallbrain_timeout_s=5,
            judge_frame_dir="", judge_prompt_dir="", watcher_scheme="wallbrain_choice",
        )
        fake = types.SimpleNamespace(
            args=args, start_time=time.time() - 1.0, active_states=None,
            _plan_view=lambda: None,
            _judged_text=lambda: TASK["instruction"],
            _initial=lambda: initial,
            _wallbrain_history=history,
            _wallbrain_client_lock=threading.Lock(),
        )
        fake._wallbrain_images = lambda snap, initial_snapshot: select_p12a_frames(
            fake._wallbrain_history, snap, initial_snapshot or fake._initial())
        fake._wallbrain_client = Mock(return_value=Client(
            args.vlm_base_url, args.vlm_model, timeout=5))
        fake._predict_link_choice = types.MethodType(watcher.Watcher._predict_link_choice, fake)
        fake._link_choice_transport = "literal"
        fake._long_sources = lambda: {}
        fake._wallbrain_dump = lambda *a, **k: {}
        return fake

    def test_watcher_result_carries_probabilities_logprobs_and_images(self):
        server, _handler, stop = _serve(choice="B")
        self.addCleanup(stop)
        current = _snap(104.0, 6)
        initial = _snap(100.0, 7)
        history = [(100.0, initial), (101.0, _snap(101.0, 2)),
                   (102.5, _snap(102.5, 3))]
        fake = self._fake(server, initial, history)
        result = watcher.Watcher._wallbrain_judge(
            fake, 7, current, time.time(), TASK["instruction"], None, initial, None)
        self.assertEqual(result["state"], "complete")
        self.assertIsNone(result["judge_failed"])
        self.assertEqual(result["wallbrain"]["state"], "complete")
        self.assertAlmostEqual(sum(result["wallbrain"]["probabilities"].values()), 1.0)
        self.assertEqual(len(result["wallbrain"]["images"]), 10)
        self.assertEqual(len(result["wallbrain"]["image_sha256"]), 10)
        self.assertEqual(result["wallbrain"]["response"]["model"], MODEL)
        self.assertTrue(result["wallbrain"]["probability_scope"].startswith(
            "softmax over four label tokens"))
        self.assertEqual(result["wallbrain"]["image_count"], 10)
        self.assertEqual(result["wallbrain"]["video_count"], 0)
        self.assertEqual(result["judge_id"], "run-wb:wallbrain-watcher:0007")
        # Must not fabricate Link structured fields that the kit never emits.
        self.assertIsNone(result["current_held_object"])
        self.assertIsNone(result["action_match"])

    def test_link_p12a_uses_configured_chat_endpoint_and_validates_scores(self):
        for missing in (None, "D"):
            server, handler, stop = _serve(choice="B", token_mode="literal", missing=missing)
            self.addCleanup(stop)
            initial, current = _snap(100, 1), _snap(104, 4)
            fake = self._fake(server, initial, [(100, initial)])
            fake.args.watcher_scheme = "link"
            fake.args.link_prompt_profile = "p12a_choice"
            fake.args.judge_timeout = 5
            with self.subTest(missing=missing):
                if missing:
                    from wallbrain_choice.client import ChoiceUnsupported
                    with self.assertRaises(ChoiceUnsupported):
                        watcher.Watcher._wallbrain_judge(
                            fake, 7, current, time.time(), TASK["instruction"], None, initial, None)
                else:
                    result = watcher.Watcher._wallbrain_judge(
                        fake, 7, current, time.time(), TASK["instruction"], None, initial, None)
                    self.assertEqual(result["state"], "complete")
                    self.assertIsNone(result["judge_failed"])
            if not missing:
                evidence = result["link_choice"]
                stages = evidence["http_timings"]
                self.assertGreater(stages["payload_bytes"], 0)
                ms = sum(stages[k] for k in ("before_body_ms", "body_socket_write_ms",
                                              "wait_response_headers_ms", "response_read_parse_ms"))
                self.assertAlmostEqual(ms, evidence["elapsed_s"] * 1000, delta=0.1)

            expected = ["/v1/chat/completions"]
            if missing:
                expected += ["/tokenize"] * 4 + ["/v1/chat/completions"]
            self.assertEqual([path for path, _ in handler.seen], expected)
            request = handler.seen[0][1]
            self.assertEqual(request["regex"], "[ABCD]")
            self.assertEqual(request["max_tokens"], 1)
            self.assertEqual(request["thinking"], {"type": "disabled"})
            self.assertEqual(sum(p["type"] == "image_url" for p in request["messages"][1]["content"]), 10)

    def test_p12a_context_contains_both_memory_sources_without_altering_image_order(self):
        server, handler, stop = _serve(choice="B", token_mode="literal")
        self.addCleanup(stop)
        initial, current = _snap(100, 1), _snap(104, 4)
        fake = self._fake(server, initial, [(100, initial)])
        fake.args.watcher_scheme = "link"
        fake.args.link_prompt_profile = "p12a_choice"
        memories = {"brain": "Earlier the red cube was in the white tray.", "monitor": "The tray is at the front."}
        fake._long_sources = lambda: memories
        result = watcher.Watcher._wallbrain_judge(
            fake, 7, current, time.time(), TASK["instruction"], None, initial, None)
        self.assertEqual(result["state"], "complete")
        messages = handler.seen[0][1]["messages"]
        self.assertIn("historical_memory", messages[0]["content"])
        content = messages[1]["content"]
        self.assertEqual(json.loads(content[0]["text"])["historical_memory"], memories)
        self.assertEqual(sum(item["type"] == "image_url" for item in content), 10)

    def test_p12a_negotiates_reuses_token_id_protocol_for_wallbrain_url(self):
        server, handler, stop = _serve(choice="B")
        self.addCleanup(stop)
        initial, current = _snap(100, 1), _snap(104, 4)
        fake = self._fake(server, initial, [(100, initial)])
        fake.args.watcher_scheme = "link"
        fake.args.link_prompt_profile = "p12a_choice"
        fake.args.vlm_base_url += "/chat/completions"
        fake._wallbrain_client.return_value = Client(fake.args.vlm_base_url, MODEL, timeout=5)
        for seq in (7, 8):
            result = watcher.Watcher._wallbrain_judge(
                fake, seq, current, time.time(), TASK["instruction"], None, initial, None)
            self.assertEqual(result["state"], "complete")
            self.assertEqual(result["link_choice"]["label_token_ids"], TOKEN_IDS)
        self.assertEqual([path for path, _ in handler.seen],
                         ["/v1/chat/completions"] + ["/tokenize"] * 4 +
                         ["/v1/chat/completions"] * 2)
        self.assertIn("regex", handler.seen[0][1])
        self.assertIn("allowed_token_ids", handler.seen[-1][1])

    def test_p12a_retries_strict_chat_endpoint_with_standard_fields(self):
        server, handler, stop = _serve(choice="B", token_mode="literal", strict=True)
        self.addCleanup(stop)
        initial, current = _snap(100, 1), _snap(104, 4)
        fake = self._fake(server, initial, [(100, initial)])
        fake.args.watcher_scheme = "link"
        fake.args.link_prompt_profile = "p12a_choice"
        for seq in (7, 8):
            result = watcher.Watcher._wallbrain_judge(
                fake, seq, current, time.time(), TASK["instruction"], None, initial, None)
            self.assertEqual(result["state"], "complete")
        self.assertEqual([path for path, _ in handler.seen], ["/v1/chat/completions"] * 3)
        self.assertIn("regex", handler.seen[0][1])
        for _, request in handler.seen[1:]:
            self.assertNotIn("regex", request)
        fake._wallbrain_client.assert_not_called()

    def test_private_tokenizer_discovery_does_not_block_json_fallback(self):
        from wallbrain_choice.client import ChoiceUnsupported

        server, _handler, stop = _serve(choice="B", token_mode="literal",
                                       missing="D", private_models=True)
        self.addCleanup(stop)
        initial, current = _snap(100, 1), _snap(104, 4)
        fake = self._fake(server, initial, [(100, initial)])
        fake.args.watcher_scheme = "link"
        fake.args.link_prompt_profile = "p12a_choice"
        with self.assertRaises(ChoiceUnsupported):
            watcher.Watcher._wallbrain_judge(
                fake, 7, current, time.time(), TASK["instruction"], None, initial, None)

    def test_kimi_link_sends_quality_25_for_all_views_and_preserves_sources(self):
        import cv2
        import numpy as np

        server, handler, stop = _serve(choice="A", token_mode="literal")
        self.addCleanup(stop)
        initial, current = _snap(100, 1), _snap(104, 4)
        rng = np.random.default_rng(7)
        expected = {}
        for snap in (initial, current):
            for camera in ("front", "left", "right"):
                pixels = rng.integers(0, 256, (64, 96, 3), dtype=np.uint8)
                _, source = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 100])
                snap[camera] = base64.b64encode(source).decode()
                _, target = cv2.imencode(".jpg", cv2.imdecode(source, cv2.IMREAD_COLOR),
                                         [cv2.IMWRITE_JPEG_QUALITY, 25])
                expected[snap[camera]] = target.tobytes()
        fake = self._fake(server, initial, [(100, initial)])
        fake.args.watcher_scheme = "link"
        fake.args.link_prompt_profile = "p12a_choice"
        fake.args.vlm_model = "kimi-k3.1-pro"
        fake.args.judge_timeout = 5
        result = watcher.Watcher._wallbrain_judge(
            fake, 7, current, time.time(), TASK["instruction"], None, initial, None)
        self.assertIsNone(result["judge_failed"])
        evidence = result["link_choice"]
        self.assertEqual(evidence["jpeg_quality"], 25)
        parts = handler.seen[-1][1]["messages"][1]["content"]
        sent = [base64.b64decode(p["image_url"]["url"].split(",")[1])
                for p in parts if p["type"] == "image_url"]
        self.assertEqual(len(sent), 10)
        for meta, jpeg in zip(evidence["images"], sent):
            snap = current if meta["slot"] == "current" else initial
            self.assertEqual(jpeg, expected[snap[meta["camera"]]])
            self.assertEqual(meta["sha256"], hashlib.sha256(jpeg).hexdigest())

        current["left"] = base64.b64encode(b"corrupt frame").decode()
        failed = watcher.Watcher._wallbrain_judge(
            fake, 8, current, time.time(), TASK["instruction"], None, initial, None)
        self.assertEqual(failed["state"], "service_error")
        self.assertEqual(len(handler.seen), 1)

    def test_transport_failure_is_service_error_without_probability(self):
        server, _handler, stop = _serve(choice="B", http_status=500)
        self.addCleanup(stop)
        current = _snap(104.0, 6)
        initial = _snap(100.0, 7)
        fake = self._fake(server, initial, [(100.0, initial)])
        result = watcher.Watcher._wallbrain_judge(
            fake, 8, current, time.time(), TASK["instruction"], None, initial, None)
        self.assertEqual(result["state"], "service_error")
        self.assertTrue(result["judge_failed"])
        self.assertNotIn("probabilities", result["wallbrain"])
        self.assertIn("服务错误", result["reason"])


class LinkAdaptiveChoiceTests(unittest.TestCase):
    def test_json_uses_original_frame_and_model_after_unsupported_score(self):
        from wallbrain_choice.client import ChoiceUnsupported

        head = object.__new__(watcher.Watcher)
        head.args = types.SimpleNamespace(watcher_scheme="link", link_prompt_profile="p12a_choice",
                                    vlm_base_url="brain://default")
        head._refresh_runtime_overrides = Mock()
        head._rules_mode = Mock(return_value=False)
        head._link_choice_confirmed = False
        head._link_choice_retry_at = 0
        head._link_choice_probe_lock = threading.Lock()
        head._wallbrain_judge = Mock(side_effect=ChoiceUnsupported("missing D"))
        head._judge_json = Mock(return_value={"state": "ongoing"})
        scene = {"front": "frame"}
        args = (1, scene, 42, "observe", None, None, None, None)
        self.assertEqual(head._judge_one(*args), {"state": "ongoing"})
        head._judge_json.assert_called_once_with(*args)
        self.assertEqual(head.args.vlm_base_url, "brain://default")
        head._judge_one(*args)
        head._wallbrain_judge.assert_called_once()
        head._link_choice_retry_at = 0
        head._wallbrain_judge.side_effect = None
        head._wallbrain_judge.return_value = {"state": "complete", "judge_failed": None}
        self.assertEqual(head._judge_one(*args)["state"], "complete")
        self.assertEqual(head._judge_json.call_count, 2)


class LifecycleReuseTests(unittest.TestCase):
    """The new scheme rides the existing collector/plan/stop pipeline."""

    def test_confirm_and_terminal_stop_with_wallbrain_evidence(self):
        from test_judge_states import SlidingWindowVoteTests

        evidence = {
            "state": "complete",
            "wallbrain": {
                "state": "complete",
                "probabilities": {"ongoing": 0.1, "complete": 0.7,
                                  "mistake": 0.1, "error": 0.1},
                "label_logprobs": {"ongoing": -2.0, "complete": -1.0,
                                   "mistake": -3.0, "error": -4.0},
                "probability_scope": "softmax over four label tokens; uncalibrated",
                "images": [{"slot": "initial", "camera": "front",
                            "advance_s": 4.0}],
            },
        }
        events, finalized, stopped, _ = SlidingWindowVoteTests._run_loop(
            self, [evidence, evidence], enforce=True)
        judge = [event for event in events if event["phase"] == "watcher_judge"][0]
        self.assertEqual(judge["wallbrain"]["probabilities"]["complete"], 0.7)
        self.assertEqual(judge["probabilities"]["complete"], 0.7)
        self.assertEqual(judge["probability_scope"],
                         "softmax over four label tokens; uncalibrated")
        self.assertTrue(stopped)
        self.assertEqual(finalized["verdict"], "complete")

    def test_service_error_is_logged_but_never_voted(self):
        from test_judge_states import SlidingWindowVoteTests

        failed = {"state": "service_error", "judge_failed": "URLError: refused",
                  "wallbrain": {"state": "service_error",
                                "error": "URLError: refused"}}
        events, finalized, stopped, _ = SlidingWindowVoteTests._run_loop(
            self, [failed, failed], enforce=True)
        self.assertFalse(stopped)
        self.assertIsNone(finalized["verdict"])
        self.assertTrue(any(event["phase"] == "watcher_judge_failed"
                            for event in events))
        self.assertFalse(any(event["phase"] == "watcher_stop" for event in events))

    def test_plan_advance_uses_same_sequencer(self):
        from test_judge_states import _SeqFixture

        w, plan_path, _plan, finalized, _ = _SeqFixture.build(
            self, ["complete"] * 4, steps=("抓香蕉", "放进碗"))
        w.args.watcher_scheme = "wallbrain_choice"
        w.args.judge_protocol = "wallbrain_choice"
        events = _SeqFixture.run(w)
        advance = [event for event in events
                   if event["phase"] == "watcher_step_advance"]
        self.assertEqual(len(advance), 1)
        self.assertEqual((advance[0]["completed_step"], advance[0]["step"]), (1, 2))
        self.assertEqual(finalized["verdict"], "complete")
        self.assertTrue(w.stop_file.exists())


class RegistryProviderTests(unittest.TestCase):
    def test_scheme_is_listed_with_four_choice_contract(self):
        from watcher_registry import (WATCHER_REGISTRY, state_capability,
                                      watcher_schemes_payload)
        entry = WATCHER_REGISTRY["link"]
        self.assertEqual(entry["label"], "模型判定")
        self.assertEqual(entry["mode"], "automatic")
        self.assertEqual(entry["runner_entrypoint"], "watcher/__main__.py")
        self.assertEqual(entry["surface"], "link-lanes")
        self.assertEqual(entry["supported_states"],
                         ["complete", "mistake", "error"])
        self.assertEqual(state_capability("vlm", "kimi", "wallbrain_choice"),
                         ["complete", "mistake", "error"])
        for key in ("vlm_base_url", "vlm_model", "vlm_api_key",
                    "judge_interval_s", "confirm_n", "enforce_stop",
                    "wallbrain_timeout_s", "correction"):
            self.assertIn(key, entry["parameters"])
        self.assertNotIn("wallbrain_choice",
                         [item["id"] for item in watcher_schemes_payload()["schemes"]])

    def test_provider_argv_adds_protocol_and_keeps_link_unchanged(self):
        from launch.providers import resolve_launch_provider
        from test_launch_providers import watcher_context

        ctx = watcher_context(
            watcher_scheme="link", watcher_type="vlm", link_prompt_profile="p12a_choice",
            vlm_base_url="http://120.0.0.1:18027/v1",
            vlm_model=MODEL, vlm_api_key="k",
            watcher_params={"wallbrain_timeout_s": 240},
            thinking=True, thinking_judge=True,
            judge_initial_frame="task",
        )
        argv = resolve_launch_provider("watcher", "link").target(ctx)
        self.assertEqual(argv[argv.index("--link-prompt-profile") + 1], "p12a_choice")
        self.assertNotIn("--judge-protocol", argv)
        self.assertEqual(argv[argv.index("--judge-initial-frame") + 1], "instruction")
        self.assertEqual(argv[argv.index("--wallbrain-timeout-s") + 1], "240")
        self.assertNotIn("--thinking", argv)
        self.assertNotIn("--thinking-judge", argv)
        link = resolve_launch_provider("watcher", "link").target(
            watcher_context(vlm_base_url="http://vlm", vlm_model="m"))
        self.assertNotIn("--judge-protocol", link)
        self.assertNotIn("--judge-concurrency", link)


if __name__ == "__main__":
    unittest.main()

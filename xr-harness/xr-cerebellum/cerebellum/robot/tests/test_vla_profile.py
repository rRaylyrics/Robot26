"""Offline tests for the VLA profile (数据协议描述) machinery.

Covers:
- resolver merge semantics + validation errors (vla_profile.resolve_profile),
- profile-driven observation/response shapes (vla.build_observation /
  parse_response),
- the full wire path: infer_action_chunk against a mock harrix-msgpack
  server, asserting the custom-keyed observation crosses msgpack intact and
  the custom-container response parses into 14D steps,
- equivalence: default profile == legacy hardcoded Wall-X payload (the
  default-vla run path must not change).
"""

from __future__ import annotations

import asyncio
import base64
import sys
import unittest
from pathlib import Path

import msgpack
import msgpack_numpy
import numpy as np
import websockets


CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from cerebellum_robot.vla import (  # noqa: E402
    VLAProtocolError,
    build_observation,
    infer_action_chunk,
    parse_response,
)
from cerebellum_robot.vla_profile import (  # noqa: E402
    VLAProfileError,
    describe_profile,
    required_view_sources,
    resolve_profile,
)


msgpack_numpy.patch()

ROBOT_STATE = {
    "left": {"end_pose": [0.1, 0.2, 0.3, 0.0, 0.0, 0.0, 1.0], "gripper": 3.9},
    "right": {"end_pose": [0.4, 0.5, 0.6, 0.0, 0.0, 0.7071, 0.7071], "gripper": 4.2},
}
THREE_VIEWS = {
    "camera_front": b"front-jpeg",
    "camera_left": b"left-jpeg",
    "camera_right": b"right-jpeg",
}
CUSTOM_PROFILE = {
    "preset": "wallx-dual-arm",
    "profile": {
        "views": [
            {"key": "img_head", "source": "camera_front"},
            {"key": "img_wrist_l", "source": "camera_left"},
        ],
        "state": {
            "pose": "quat_xyzw",
            "left_key": "arm_l",
            "right_key": "arm_r",
        },
        "task_first_frame": {
            "enabled": True,
            "key": "start_img",
            "source": "camera_front",
        },
        "instruction": {
            "key": "command",
            "task_key": "goal_text",
            "prompt_variant": False,
        },
        "response": {"container": "actions", "left_key": "l", "right_key": "r"},
    },
}


class ResolveProfileTests(unittest.TestCase):
    def test_default_is_wallx(self):
        resolved = resolve_profile(None)
        self.assertEqual(
            [view["key"] for view in resolved["views"]],
            ["camera_front", "camera_left", "camera_right"],
        )
        self.assertEqual(resolved["state"]["pose"], "euler_xyz")
        self.assertEqual(resolved["response"]["container"], "pred")
        self.assertFalse(resolved["task_first_frame"]["enabled"])

    def test_preset_plus_overrides(self):
        resolved = resolve_profile(CUSTOM_PROFILE)
        self.assertEqual(
            resolved["views"],
            [
                {"key": "img_head", "source": "camera_front"},
                {"key": "img_wrist_l", "source": "camera_left"},
            ],
        )
        self.assertEqual(resolved["state"]["left_key"], "arm_l")
        self.assertEqual(resolved["state"]["pose"], "quat_xyzw")
        self.assertTrue(resolved["task_first_frame"]["enabled"])
        self.assertEqual(
            required_view_sources(resolved),
            ["camera_front", "camera_left", "task_first_frame"],
        )
        summary = describe_profile(resolved)
        self.assertEqual(summary["state"]["arm_dims"], 8)

    def test_invalid_documents_raise(self):
        invalid = [
            {"preset": "nope"},
            {"profile": {"views": []}},
            {"profile": {"state": {"pose": "rot6d"}}},
            {"profile": {"views": [{"key": "a", "source": "camera_front"},
                                   {"key": "a", "source": "camera_left"}]}},
            {"profile": {"task_first_frame": {"enabled": True, "key": "camera_front"}}},
            {"profile": {"unknown_section": {}}},
            {"profile": {"state": {"left_key": "same", "right_key": "same"}}},
        ]
        for document in invalid:
            with self.subTest(document=document):
                with self.assertRaises(VLAProfileError):
                    resolve_profile(document)


class ObservationTests(unittest.TestCase):
    def test_default_matches_legacy_shape(self):
        observation, view_info, state = build_observation(
            None,
            state=ROBOT_STATE,
            views=THREE_VIEWS,
            instruction="pick up the cup",
            task="clear the table",
            prompt_variant="task_instruction",
        )
        self.assertEqual(
            list(observation),
            ["state", "views", "instruction", "prompt_variant", "task"],
        )
        self.assertEqual(
            set(state), {"follow1_pos", "follow2_pos"},
        )
        self.assertEqual(len(state["follow1_pos"]), 7)
        self.assertEqual(
            observation["views"]["camera_front"],
            base64.b64encode(b"front-jpeg").decode("ascii"),
        )
        self.assertEqual(observation["prompt_variant"], "task_instruction")

    def test_custom_profile_shape(self):
        views = {**THREE_VIEWS, "task_first_frame": b"frozen-frame"}
        observation, view_info, state = build_observation(
            CUSTOM_PROFILE,
            state=ROBOT_STATE,
            views=views,
            instruction="pick up the cup",
            task="clear the table",
            prompt_variant="task_instruction",
        )
        self.assertEqual(set(state), {"arm_l", "arm_r"})
        self.assertEqual(len(state["arm_l"]), 8)  # xyz + quat + gripper
        self.assertEqual(state["arm_l"][3:7], [0.0, 0.0, 0.0, 1.0])
        self.assertEqual(
            set(observation["views"]), {"img_head", "img_wrist_l", "start_img"}
        )
        self.assertEqual(
            observation["views"]["start_img"],
            base64.b64encode(b"frozen-frame").decode("ascii"),
        )
        self.assertEqual(observation["command"], "pick up the cup")
        self.assertEqual(observation["goal_text"], "clear the table")
        self.assertNotIn("prompt_variant", observation)
        self.assertNotIn("instruction", observation)
        self.assertEqual(view_info["img_head"]["source"], "camera_front")

    def test_missing_required_view_rejected(self):
        with self.assertRaises(VLAProtocolError):
            build_observation(
                CUSTOM_PROFILE,
                state=ROBOT_STATE,
                views=THREE_VIEWS,  # 没注入 task_first_frame
                instruction="go",
                task="",
                prompt_variant=None,
            )


class ResponseTests(unittest.TestCase):
    def test_custom_container_and_keys(self):
        response = {
            "actions": {
                "l": [[1.0] * 7, [2.0] * 7, [3.0] * 7],
                "r": [[4.0] * 7, [5.0] * 7, [6.0] * 7],
            }
        }
        actions = parse_response(CUSTOM_PROFILE, response)
        self.assertEqual(actions, [[2.0] * 7 + [5.0] * 7, [3.0] * 7 + [6.0] * 7])

    def test_missing_custom_container_is_protocol_error(self):
        with self.assertRaises(VLAProtocolError):
            parse_response(CUSTOM_PROFILE, {"pred": {}})

    def test_legacy_pred_fallback_kept(self):
        response = {
            "follow1_pos": [[0.0] * 7, [1.0] * 7],
            "follow2_pos": [[0.0] * 7, [1.0] * 7],
        }
        self.assertEqual(parse_response(None, response), [[1.0] * 14])


class WireTests(unittest.TestCase):
    """Full msgpack round-trip through infer_action_chunk with a profile."""

    def _run_wire(self, profile):
        captured: dict = {}

        async def handler(websocket):
            await websocket.send(
                msgpack.packb({"model": "custom-mock"}, use_bin_type=True)
            )
            observation = msgpack.unpackb(await websocket.recv(), raw=False)
            captured.update(observation)
            # 按请求协议回包：自定义 profile → 自定义容器；默认 → Wall-X 布局。
            if "command" in observation:
                response = {
                    "actions": {
                        "l": np.asarray([[0.0] * 7, [0.1] * 7], dtype=np.float32),
                        "r": np.asarray([[0.0] * 7, [0.2] * 7], dtype=np.float32),
                    },
                    "server_timing": {"infer_ms": 1.0},
                }
            else:
                response = {
                    "follow1_pos": np.asarray([[0.0] * 7, [0.1] * 7], dtype=np.float32),
                    "follow2_pos": np.asarray([[0.0] * 7, [0.2] * 7], dtype=np.float32),
                    "server_timing": {"infer_ms": 1.0},
                }
            await websocket.send(msgpack.packb(response, use_bin_type=True))

        async def scenario():
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                return await asyncio.to_thread(
                    infer_action_chunk,
                    instruction="Move the custom arms.",
                    task="overall goal",
                    prompt_variant="task_instruction",
                    views={**THREE_VIEWS, "task_first_frame": b"frozen"},
                    state=ROBOT_STATE,
                    uri=f"ws://127.0.0.1:{port}",
                    request_id="vla-profile-wire-1",
                    timeout_s=5.0,
                    profile=profile,
                )

        return asyncio.run(scenario()), captured

    def test_custom_profile_over_the_wire(self):
        result, captured = self._run_wire(CUSTOM_PROFILE)
        self.assertTrue(result["ok"])
        # observation 走的就是自定义协议
        self.assertEqual(set(captured["state"]), {"arm_l", "arm_r"})
        self.assertEqual(len(captured["state"]["arm_l"]), 8)
        self.assertEqual(
            set(captured["views"]), {"img_head", "img_wrist_l", "start_img"}
        )
        self.assertEqual(captured["command"], "Move the custom arms.")
        self.assertEqual(captured["goal_text"], "overall goal")
        self.assertNotIn("prompt_variant", captured)
        # 响应从自定义容器解析成 14D
        self.assertEqual(result["action_count"], 1)
        self.assertEqual(len(result["actions"][0]), 14)
        self.assertAlmostEqual(result["actions"][0][0], 0.1, places=5)
        self.assertAlmostEqual(result["actions"][0][7], 0.2, places=5)

    def test_explicit_preset_equals_default_payload(self):
        default_result, default_captured = self._run_wire(None)
        preset_result, preset_captured = self._run_wire(
            {"preset": "wallx-dual-arm"}
        )
        for key in ("state", "instruction", "prompt_variant", "task"):
            self.assertEqual(default_captured[key], preset_captured[key], key)
        self.assertEqual(default_captured["views"], preset_captured["views"])
        self.assertEqual(default_result["actions"], preset_result["actions"])

    def test_invalid_profile_fails_before_connecting(self):
        with self.assertRaises(VLAProtocolError):
            infer_action_chunk(
                instruction="x",
                views=THREE_VIEWS,
                state=ROBOT_STATE,
                uri="ws://127.0.0.1:1",
                timeout_s=1.0,
                profile={"profile": {"views": []}},
            )


if __name__ == "__main__":
    unittest.main()


class ViewEncodingTests(unittest.TestCase):
    def test_png_encoding_transcodes_views(self):
        import base64
        from PIL import Image

        image = Image.new("RGB", (64, 48), (10, 20, 30))
        observation, _info, _state = build_observation(
            None,
            state=ROBOT_STATE,
            views={"camera_front": image, "camera_left": image, "camera_right": image},
            instruction="pick up the cup",
            view_encoding="base64_png",
        )
        raw = base64.b64decode(observation["views"]["camera_front"])
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_jpeg_bytes_encoding_returns_raw_bytes(self):
        observation, _info, _state = build_observation(
            None,
            state=ROBOT_STATE,
            views=THREE_VIEWS,
            instruction="pick up the cup",
            view_encoding="jpeg_bytes",
        )
        self.assertEqual(observation["view_encoding"], "jpeg_bytes")
        self.assertEqual(observation["views"]["camera_front"], b"front-jpeg")

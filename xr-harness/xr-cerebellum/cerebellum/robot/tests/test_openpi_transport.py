"""OpenPI native msgpack adapter regression tests."""

from __future__ import annotations

import asyncio
import io
import sys
import unittest
from pathlib import Path

import msgpack
import numpy as np
import websockets
from PIL import Image


CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from cerebellum_robot.vla import (  # noqa: E402
    VLAProtocolError,
    _home_relative_to_absolute,
    _wire_to_openpi_pose,
    infer_action_chunk,
    openpi_encode_observation,
    openpi_joint14_decode_response,
    openpi_joint14_encode_observation,
    openpi_packb,
    openpi_unpackb,
)


def _jpeg(color: tuple[int, int, int], size=(64, 48)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


STATE = {
    "left": {
        "end_pose": [0.10, 0.20, 0.30, 0.0, 0.0, 0.0, 1.0],
        "gripper": 0.9,
        "gripper_native": 0.4,
        "joints_pos": [0.1, -0.2, 0.3, -0.4, 0.5, -0.6],
    },
    "right": {
        "end_pose": [0.40, -0.20, 0.35, 0.0, 0.0, 0.0, 1.0],
        "gripper": 0.1,
        "gripper_native": 0.8,
        "joints_pos": [-0.1, 0.2, -0.3, 0.4, -0.5, 0.6],
    },
}
VIEWS = {
    "camera_front": _jpeg((255, 0, 0), (80, 60)),
    "camera_left": _jpeg((0, 255, 0)),
    "camera_right": _jpeg((0, 0, 255)),
}


class OpenPIAdapterTests(unittest.TestCase):
    def test_native_observation_shape_and_home_reference(self):
        from cerebellum_robot.vla import build_observation

        standard, _info, _state = build_observation(
            None,
            state=STATE,
            views=VIEWS,
            instruction="pick up the red block",
        )
        native, home = openpi_encode_observation(standard)
        self.assertEqual(set(native), {"images", "state", "prompt"})
        self.assertEqual(native["state"].shape, (20,))
        self.assertEqual(native["state"].dtype, np.float32)
        self.assertEqual(native["images"]["cam_high"].shape, (60, 80, 3))
        self.assertTrue(all(image.dtype == np.uint8 for image in native["images"].values()))
        np.testing.assert_allclose(native["state"][[0, 1, 2, 10, 11, 12]], 0.0, atol=1e-6)
        self.assertEqual(home.shape, (14,))

    def test_joint14_preserves_png_pixels(self):
        pixels = np.arange(12 * 17 * 3, dtype=np.uint8).reshape(12, 17, 3)
        buffer = io.BytesIO()
        Image.fromarray(pixels).save(buffer, format="PNG")
        payload, _, _ = openpi_joint14_encode_observation(
            STATE, dict.fromkeys(VIEWS, buffer.getvalue()), "pick")
        np.testing.assert_array_equal(payload["images"]["cam_high"], pixels.transpose(2, 0, 1))

    def test_joint14_native_observation_and_response(self):
        native, info, normalized = openpi_joint14_encode_observation(
            STATE, VIEWS, "stack the bowls"
        )
        self.assertEqual(native["state"].shape, (14,))
        self.assertEqual(native["state"].dtype, np.float32)
        self.assertEqual(native["images"]["cam_high"].shape, (3, 60, 80))
        self.assertTrue(all(image.flags.c_contiguous for image in native["images"].values()))
        self.assertEqual(set(info), {"cam_high", "cam_left_wrist", "cam_right_wrist"})
        self.assertEqual(normalized["left_joint6_gripper"][-1], 0.4)
        np.testing.assert_allclose(native["state"][:7], STATE["left"]["joints_pos"] + [0.4])
        decoded = openpi_joint14_decode_response({
            "actions": np.zeros((50, 14), dtype=np.float32),
            "server_timing": {"infer_ms": 68.9},
        })
        self.assertEqual(decoded["openpi_action_shape"], [50, 14])
        self.assertEqual(decoded["pred"]["follow1_pos"].shape, (50, 7))

    def test_joint14_clips_gripper_denormalization_overshoot(self):
        actions = np.zeros((2, 14), dtype=np.float32)
        actions[:, 6] = [1.0015, -0.0002]
        actions[:, 13] = [-0.001, 1.002]
        decoded = openpi_joint14_decode_response({"actions": actions})
        np.testing.assert_allclose(
            decoded["pred"]["follow1_pos"][:, 6], [1.0, 0.0]
        )
        np.testing.assert_allclose(
            decoded["pred"]["follow2_pos"][:, 6], [0.0, 1.0]
        )

    def test_joint14_clamps_large_finite_gripper_prediction(self):
        actions = np.zeros((1, 14), dtype=np.float32)
        actions[0, 6] = 1.2
        result = openpi_joint14_decode_response({"actions": actions})
        self.assertEqual(result["pred"]["follow1_pos"][0, 6], 1.)

    def test_pose_conversion_round_trip_including_nonidentity_home(self):
        home = np.array(
            [0.1, 0.2, 0.3, 0.2, -0.1, 0.3, 0.4,
             0.4, -0.2, 0.35, -0.15, 0.25, -0.2, 0.8],
            dtype=np.float32,
        )
        relative = np.array(
            [[0.03, -0.01, 0.02, 0.1, 0.2, -0.1, 0.2,
              -0.02, 0.04, 0.01, -0.2, 0.1, 0.15, 0.3]],
            dtype=np.float32,
        )
        model = _wire_to_openpi_pose(relative)
        self.assertEqual(model.shape, (1, 20))
        absolute = _home_relative_to_absolute(relative, home)
        self.assertEqual(absolute.shape, (1, 14))
        np.testing.assert_allclose(absolute[0, :3], home[:3] + relative[0, :3], atol=1e-6)


class OpenPIWireTests(unittest.TestCase):
    def test_infer_sends_native_payload_and_keeps_all_32_predictions(self):
        captured = {}

        async def scenario():
            async def handler(websocket):
                await websocket.send(
                    msgpack.packb(
                        {"model": "pi05-x2real", "action_dim": 20, "action_horizon": 32},
                        use_bin_type=True,
                    )
                )
                observation = openpi_unpackb(await websocket.recv())
                captured.update(observation)
                relative = np.zeros((32, 14), dtype=np.float32)
                relative[:, 0] = 0.01
                relative[:, 7] = -0.02
                relative[:, 6] = 0.2
                relative[:, 13] = 0.3
                await websocket.send(
                    openpi_packb({
                        "actions": _wire_to_openpi_pose(relative),
                        "server_timing": {"infer_ms": 66.0},
                    })
                )

            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                return await asyncio.to_thread(
                    infer_action_chunk,
                    instruction="pick up the red block",
                    views=VIEWS,
                    state=STATE,
                    uri=f"ws://127.0.0.1:{port}",
                    timeout_s=3.0,
                    skip_first_step=False,
                    max_action_steps=32,
                    transport_name="openpi-msgpack",
                )

        result = asyncio.run(scenario())
        self.assertEqual(result["action_count"], 32)
        self.assertEqual(result["transport"], "openpi-msgpack")
        self.assertEqual(result["server_timing"]["infer_ms"], 66.0)
        self.assertEqual(captured["state"].shape, (20,))
        self.assertEqual(captured["images"]["cam_high"].shape, (60, 80, 3))
        self.assertEqual(captured["prompt"], "pick up the red block")
        self.assertAlmostEqual(result["actions"][0][0], 0.11, places=5)
        self.assertAlmostEqual(result["actions"][0][7], 0.38, places=5)
        self.assertAlmostEqual(result["actions"][0][6], 0.2 * 4.0 / 1.89, places=5)

    def test_joint14_transport_passes_native_actions_without_pose_conversion(self):
        captured = {}
        expected = np.arange(50 * 14, dtype=np.float32).reshape(50, 14) / 1000

        async def scenario():
            async def handler(websocket):
                await websocket.send(msgpack.packb(
                    {"model": "robodojo-pi05", "action_dim": 14, "action_horizon": 50},
                    use_bin_type=True,
                ))
                captured.update(openpi_unpackb(await websocket.recv()))
                await websocket.send(openpi_packb({
                    "actions": expected,
                    "server_timing": {"infer_ms": 68.9},
                }))

            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                return await asyncio.to_thread(
                    infer_action_chunk,
                    instruction="stack the bowls",
                    views=VIEWS,
                    state=STATE,
                    uri=f"ws://127.0.0.1:{port}",
                    timeout_s=3,
                    skip_first_step=False,
                    max_action_steps=50,
                    transport_name="openpi-joint14",
                )

        result = asyncio.run(scenario())
        self.assertEqual(captured["state"].shape, (14,))
        self.assertEqual(captured["images"]["cam_high"].shape, (3, 60, 80))
        self.assertEqual(result["action_count"], 50)
        self.assertEqual(result["transport"], "openpi-joint14")
        np.testing.assert_allclose(result["actions"], expected)


if __name__ == "__main__":
    unittest.main()

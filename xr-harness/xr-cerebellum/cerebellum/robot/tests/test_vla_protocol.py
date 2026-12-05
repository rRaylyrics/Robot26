"""Offline Wall-X WebSocket protocol test for the MCP VLA module."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import msgpack
import msgpack_numpy
import numpy as np
import websockets


CLIENT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT_ROOT / "src"))

from cerebellum_robot.vla import infer_action_chunk  # noqa: E402


msgpack_numpy.patch()


async def main() -> None:
    captured = {}

    async def handler(websocket):
        await websocket.send(
            msgpack.packb(
                {"model": "wall-x-mock", "env": "x2robot"},
                use_bin_type=True,
            )
        )
        observation = msgpack.unpackb(await websocket.recv(), raw=False)
        captured.update(observation)
        left = np.asarray(
            [
                observation["state"]["follow1_pos"],
                [0.01, 0, 0, 0, 0, 0, 3.9],
                [0.02, 0, 0, 0, 0, 0, 3.8],
            ],
            dtype=np.float32,
        )
        right = np.asarray(
            [
                observation["state"]["follow2_pos"],
                [0, -0.01, 0, 0, 0, 0, 3.9],
                [0, -0.02, 0, 0, 0, 0, 3.8],
            ],
            dtype=np.float32,
        )
        await websocket.send(
            msgpack.packb(
                {
                    "follow1_pos": left,
                    "follow2_pos": right,
                    "server_timing": {"infer_ms": 1.0},
                },
                use_bin_type=True,
            )
        )

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        result = await asyncio.to_thread(
            infer_action_chunk,
            instruction="Move both mock arms.",
            views={
                "camera_front": b"front-jpeg",
                "camera_left": b"left-jpeg",
                "camera_right": b"right-jpeg",
            },
            state={
                "follow1_pos": [0, 0, 0, 0, 0, 0, 3.9],
                "follow2_pos": [0, 0, 0, 0, 0, 0, 3.9],
            },
            uri=f"ws://127.0.0.1:{port}",
            request_id="vla-protocol-smoke-1",
            timeout_s=5.0,
        )

    assert captured["instruction"] == "Move both mock arms."
    assert set(captured["views"]) == {
        "camera_front",
        "camera_left",
        "camera_right",
    }
    assert result["action_count"] == 2
    assert all(len(action) == 14 for action in result["actions"])
    assert abs(result["actions"][-1][0] - 0.02) < 1e-6
    assert abs(result["actions"][-1][8] + 0.02) < 1e-6
    print("Robocontrol Wall-X WebSocket protocol test passed")


if __name__ == "__main__":
    asyncio.run(main())

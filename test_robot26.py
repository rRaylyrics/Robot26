import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import numpy as np
from PIL import Image
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from robot26_bridge import ControlError, RobotBridge, Settings
from robot26_protocol import ARMS, CAMERAS, HORIZON, ProtocolError, pack, unpack


EMBODIMENT = "quanta_x1_pro/gripper-g"
METADATA = pack({"model": "wall-x", "model_version": "test"})


def observation():
    output = BytesIO()
    Image.new("RGB", (20, 20), "red").save(output, "JPEG")
    jpeg = output.getvalue()
    return {
        "embodiment": EMBODIMENT,
        "normalization": "provided",
        "instruction": "Robot Client placeholder",
        "observation": {
            "images": {
                "front": jpeg, "left_wrist": jpeg,
                "right_wrist": base64.b64encode(jpeg).decode(),
            },
            "state": {
                **{
                    arm: {"position": np.array([0.4, 0.1, 0.5]), "rotation_rpy": [0, 1, 0], "gripper": 0.1}
                    for arm in ARMS
                },
                "lift": [0.45],
            },
        },
    }


def wallx_reply():
    return {
        "embodiment": EMBODIMENT,
        "actions": {
            **{
                arm: {
                    "position": np.tile([0.41, 0.1, 0.5], (HORIZON, 1)),
                    "rotation_rpy": np.tile([0, 1, 0], (HORIZON, 1)),
                    "gripper": np.full(HORIZON, 0.1),
                }
                for arm in ARMS
            },
            "velocity_decomposed_odom": [[0.2, 0, 0]] * HORIZON,
        },
    }


def listen_port(server):
    return server.sockets[0].getsockname()[1]


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def setup_link(self, wallx_handler, **settings):
        async with serve(wallx_handler, "127.0.0.1", 0) as wallx:
            config = Settings(
                port=0, endpoint=f"ws://127.0.0.1:{listen_port(wallx)}",
                api_key="mock-key", enable_motion=True,
            )
            bridge = RobotBridge(replace(config, **settings))
            await bridge.listen()
            try:
                async with connect(f"ws://127.0.0.1:{listen_port(bridge.server)}", proxy=None) as robot:
                    self.assertEqual(await asyncio.wait_for(robot.recv(), 2), METADATA)
                    yield bridge, robot
            finally:
                await bridge.stop()

    async def test_stdio_loop_observe_dispatch_and_verify(self):
        requests = asyncio.Queue()

        async def wallx_handler(wallx):
            await wallx.send(METADATA)
            async for frame in wallx:
                requests.put_nowait(unpack(frame))
                await wallx.send(pack(wallx_reply()))

        async with serve(wallx_handler, "127.0.0.1", 0) as wallx:
            # The subprocess needs a concrete port. Release the temporary socket before it binds.
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "robot26_mcp"],
                cwd=Path(__file__).resolve().parent,
                env={
                    "ROBOT26_HOST": "127.0.0.1", "ROBOT26_PORT": str(port),
                    "ROBOT26_ROBOT_IP": "127.0.0.1", "ROBOT26_EMBODIMENT": EMBODIMENT,
                    "ROBOT26_ENABLE_MOTION": "true", "ROBOT26_DECISION_SECONDS": "10",
                    "WALLX_API_KEY": "mock-key",
                    "WALLX_ENDPOINT": f"ws://127.0.0.1:{listen_port(wallx)}",
                },
            )
            async with asyncio.timeout(12), stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as codex:
                    await codex.initialize()
                    names = {tool.name for tool in (await codex.list_tools()).tools}
                    self.assertEqual(names, {"robot_listen", "robot_status", "robot_observe", "robot_step", "robot_stop"})
                    status = await codex.call_tool("robot_status")
                    self.assertFalse(status.structuredContent["listening"])
                    listening = await codex.call_tool("robot_listen")
                    self.assertFalse(listening.isError, listening.content)
                    async with connect(f"ws://127.0.0.1:{port}", proxy=None) as robot:
                        self.assertEqual(await robot.recv(), METADATA)
                        await robot.send(pack(observation()))
                        scene = await codex.call_tool("robot_observe")
                        self.assertFalse(scene.isError, scene.content)
                        self.assertEqual([item.text for item in scene.content[1::2]], list(CAMERAS))
                        self.assertTrue(all(item.mimeType == "image/jpeg" for item in scene.content[2::2]))
                        snapshot = json.loads(scene.content[0].text)
                        self.assertEqual(snapshot["state"]["left_ee"]["position"], [0.4, 0.1, 0.5])
                        self.assertEqual(snapshot["state"]["lift"], 0.45)
                        self.assertTrue(requests.empty())
                        arguments = {"observation_id": snapshot["observation_id"], "instruction": "Lift the spoon"}
                        sent = await codex.call_tool("robot_step", arguments)
                        self.assertFalse(sent.isError, sent.content)
                        self.assertEqual(sent.structuredContent["delivery"], "sent")
                        request = await requests.get()
                        self.assertEqual(request["instruction"], "Lift the spoon")
                        self.assertEqual(set(request["return_body"].values()), {False})
                        trajectory = unpack(await robot.recv())["actions"]
                        self.assertEqual(set(trajectory), set(ARMS))
                        self.assertEqual(trajectory["left_ee"]["position"].shape, (32, 3))
                        await robot.send(pack(observation()))
                        updated = await codex.call_tool("robot_observe")
                        self.assertNotEqual(
                            json.loads(updated.content[0].text)["observation_id"], snapshot["observation_id"]
                        )
                        self.assertTrue((await codex.call_tool("robot_step", arguments)).isError)
                        self.assertTrue(requests.empty())
                        self.assertFalse((await codex.call_tool("robot_stop")).structuredContent["listening"])
                        with self.assertRaises(ConnectionClosed):
                            await robot.recv()

    async def test_stop_while_predicting_drops_result(self):
        requested = asyncio.Event()

        async def wallx_handler(wallx):
            await wallx.send(METADATA)
            await wallx.recv()
            requested.set()
            await wallx.wait_closed()

        async with self.setup_link(wallx_handler) as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            move = asyncio.create_task(bridge.step(scene["observation_id"], "Lift the spoon"))
            await asyncio.wait_for(requested.wait(), 2)
            with self.assertRaisesRegex(ControlError, "unavailable"):
                await bridge.step(scene["observation_id"], "Lift the spoon again")
            await bridge.stop()
            with self.assertRaisesRegex(ControlError, "Stopped by Codex"):
                await move
            with self.assertRaises(ConnectionClosed):
                await robot.recv()
            self.assertIsNone(bridge.status()["last_dispatch"])

    async def test_invalid_trajectory_never_reaches_robot(self):
        async def wallx_handler(wallx):
            await wallx.send(METADATA)
            await wallx.recv()
            reply = wallx_reply()
            reply["actions"]["right_ee"]["gripper"][-1] = 1.6
            await wallx.send(pack(reply))

        async with self.setup_link(wallx_handler) as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            with self.assertRaisesRegex(ControlError, "out-of-range"):
                await bridge.step(scene["observation_id"], "Lift the spoon")
            with self.assertRaises(ConnectionClosed):
                await robot.recv()

    async def test_idle_observation_expires_without_motion(self):
        async def wallx_handler(wallx):
            await wallx.send(METADATA)
            await wallx.wait_closed()

        async with self.setup_link(wallx_handler, decision_timeout=0.5, enable_motion=False) as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            with self.assertRaisesRegex(ControlError, "disabled"):
                await bridge.step(scene["observation_id"], "Lift the spoon")
            with self.assertRaises(ConnectionClosed):
                await asyncio.wait_for(robot.recv(), 2)
            self.assertIn("decision expired", bridge.status()["last_event"])
            self.assertIsNone(bridge.status()["last_dispatch"])

    def test_numpy_object_dtype_is_rejected(self):
        frame = pack(np.array(["unsupported"], dtype=object))
        with self.assertRaisesRegex(ProtocolError, "plain numeric dtype"):
            unpack(frame)


if __name__ == "__main__":
    unittest.main()

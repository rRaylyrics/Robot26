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
from websockets.exceptions import ConnectionClosed

from robot26_bridge import ROBOT_METADATA, ControlError, RobotBridge, Settings
from robot26_protocol import ARMS, CAMERAS, HORIZON, ProtocolError, pack, unpack


EMBODIMENT = "quanta_x1_pro/gripper-g"


def observation(left_position=(0.4, 0.1, 0.5), left_gripper=0.1, right_gripper=-0.0005):
    output = BytesIO()
    Image.new("RGB", (20, 20), "red").save(output, "JPEG")
    jpeg = output.getvalue()
    return {
        "embodiment": EMBODIMENT,
        "normalization": "provided",
        "observation": {
            "images": {
                "front": jpeg,
                "left_wrist": jpeg,
                "right_wrist": base64.b64encode(jpeg).decode(),
            },
            "state": {
                "left_ee": {
                    "position": np.array(left_position),
                    "rotation_rpy": [0, 1, 0],
                    "gripper": left_gripper,
                },
                "right_ee": {
                    "position": [0.3, -0.1, 0.2],
                    "rotation_rpy": [0, 0, 0],
                    "gripper": right_gripper,
                },
                "lift": [0.45],
            },
        },
    }


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def setup_link(self, **settings):
        bridge = RobotBridge(replace(Settings(port=0, enable_motion=True), **settings))
        await bridge.listen()
        port = bridge.server.sockets[0].getsockname()[1]
        try:
            async with connect(f"ws://127.0.0.1:{port}", proxy=None) as robot:
                self.assertEqual(await asyncio.wait_for(robot.recv(), 2), ROBOT_METADATA)
                yield bridge, robot
        finally:
            await bridge.stop()

    async def test_stdio_execute_runs_a_plan(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        params = StdioServerParameters(
            command=sys.executable,
            args=["-B", "-m", "robot26_mcp"],
            cwd=Path(__file__).resolve().parent,
            env={
                "ROBOT26_HOST": "127.0.0.1",
                "ROBOT26_PORT": str(port),
                "ROBOT26_ROBOT_IP": "127.0.0.1",
                "ROBOT26_EMBODIMENT": EMBODIMENT,
                "ROBOT26_ENABLE_MOTION": "true",
                "ROBOT26_DECISION_SECONDS": "10",
                "WALLX_API_KEY": "",
            },
        )
        async with asyncio.timeout(20), stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as codex:
                await codex.initialize()
                tools = {tool.name: tool for tool in (await codex.list_tools()).tools}
                steps = tools["robot_execute"].inputSchema["properties"]["steps"]
                self.assertEqual(steps["items"]["type"], "object")
                await codex.call_tool("robot_listen")
                async with connect(f"ws://127.0.0.1:{port}", proxy=None) as robot:
                    await robot.recv()
                    await robot.send(pack(observation()))
                    scene = await codex.call_tool("robot_observe")
                    self.assertFalse(scene.isError, scene.content)
                    first_id = json.loads(scene.content[0].text)["observation_id"]
                    call = asyncio.create_task(
                        codex.call_tool(
                            "robot_execute",
                            {
                                "observation_id": first_id,
                                "steps": [
                                    {"arm": "left_ee", "translation_mm": [15, 0, 0], "chunks": 2},
                                    {"arm": "right_ee", "gripper_delta": 0.2},
                                ],
                                "settle_chunks": 1,
                            },
                        )
                    )
                    for index in range(4):
                        packet = unpack(await asyncio.wait_for(robot.recv(), 3))
                        self.assertEqual(set(packet["actions"]), set(ARMS))
                        await robot.send(pack(observation(left_position=[0.4 + 0.015 * (index + 1), 0.1, 0.5])))
                    result = await asyncio.wait_for(call, 5)
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual([item.type for item in result.content], ["text"] + ["text", "image"] * 3)
                    self.assertEqual([item.text for item in result.content[1::2]], list(CAMERAS))
                    payload = json.loads(result.content[0].text)
                    self.assertEqual(payload["plan"]["dispatched"], 4)
                    self.assertEqual(payload["plan"]["motion_chunks"], 3)
                    self.assertEqual(payload["plan"]["settle_chunks"], 1)
                    self.assertNotEqual(payload["observation_id"], first_id)
                    self.assertAlmostEqual(payload["state"]["left_ee"]["position"][0], 0.46)

    async def test_stdio_loop_observe_dispatch_and_verify(self):
        # The subprocess needs a concrete port. Release this temporary socket before it binds.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        params = StdioServerParameters(
            command=sys.executable,
            args=["-B", "-m", "robot26_mcp"],
            cwd=Path(__file__).resolve().parent,
            env={
                "ROBOT26_HOST": "127.0.0.1",
                "ROBOT26_PORT": str(port),
                "ROBOT26_ROBOT_IP": "127.0.0.1",
                "ROBOT26_EMBODIMENT": EMBODIMENT,
                "ROBOT26_ENABLE_MOTION": "true",
                "ROBOT26_DECISION_SECONDS": "10",
                "WALLX_API_KEY": "",
                "WALLX_ENDPOINT": "unused",
            },
        )
        async with asyncio.timeout(12), stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as codex:
                await codex.initialize()
                names = {tool.name for tool in (await codex.list_tools()).tools}
                self.assertEqual(
                    names, {"robot_listen", "robot_status", "robot_observe", "robot_step", "robot_stop", "robot_execute"}
                )
                status = await codex.call_tool("robot_status")
                self.assertFalse(status.structuredContent["listening"])
                listening = await codex.call_tool("robot_listen")
                self.assertFalse(listening.isError, listening.content)
                async with connect(f"ws://127.0.0.1:{port}", proxy=None) as robot:
                    self.assertEqual(await robot.recv(), ROBOT_METADATA)
                    await robot.send(pack(observation()))
                    scene = await codex.call_tool("robot_observe")
                    self.assertFalse(scene.isError, scene.content)
                    self.assertEqual([item.text for item in scene.content[1::2]], list(CAMERAS))
                    self.assertTrue(all(item.mimeType == "image/jpeg" for item in scene.content[2::2]))
                    snapshot = json.loads(scene.content[0].text)
                    self.assertEqual(snapshot["state"]["left_ee"]["position"], [0.4, 0.1, 0.5])
                    self.assertEqual(snapshot["state"]["lift"], 0.45)
                    arguments = {
                        "observation_id": snapshot["observation_id"],
                        "arm": "left_ee",
                        "translation_mm": [5, 0, -10],
                        "rotation_deg": [0, 0, 2],
                        "gripper_delta": -0.2,
                    }
                    sent = await codex.call_tool("robot_step", arguments)
                    self.assertFalse(sent.isError, sent.content)
                    dispatch = sent.structuredContent
                    self.assertEqual(dispatch["delivery"], "sent")
                    self.assertEqual(dispatch["arm"], "left_ee")
                    self.assertAlmostEqual(dispatch["gripper_delta"], -0.1)
                    packet = unpack(await robot.recv())
                    self.assertEqual(packet["embodiment"], EMBODIMENT)
                    trajectory = packet["actions"]
                    self.assertEqual(set(trajectory), set(ARMS))

                    left = trajectory["left_ee"]
                    self.assertEqual(left["position"].shape, (HORIZON, 3))
                    np.testing.assert_allclose(left["position"][0], [0.4, 0.1, 0.5])
                    np.testing.assert_allclose(left["position"][24:], np.tile([0.405, 0.1, 0.49], (8, 1)))
                    self.assertAlmostEqual(left["position"][6, 0], 0.4 + 0.005 * 0.15625)
                    np.testing.assert_allclose(left["rotation_rpy"][-1], [0, 1, np.deg2rad(2)])
                    self.assertAlmostEqual(left["gripper"][0], 0.1)
                    self.assertAlmostEqual(left["gripper"][-1], 0)
                    right = trajectory["right_ee"]
                    np.testing.assert_allclose(right["position"], np.tile([0.3, -0.1, 0.2], (HORIZON, 1)))
                    np.testing.assert_allclose(right["rotation_rpy"], np.zeros((HORIZON, 3)))
                    np.testing.assert_allclose(right["gripper"], np.zeros(HORIZON))

                    await robot.send(pack(observation()))
                    updated = await codex.call_tool("robot_observe")
                    self.assertNotEqual(
                        json.loads(updated.content[0].text)["observation_id"], snapshot["observation_id"]
                    )
                    self.assertTrue((await codex.call_tool("robot_step", arguments)).isError)
                    self.assertFalse((await codex.call_tool("robot_stop")).structuredContent["listening"])
                    with self.assertRaises(ConnectionClosed):
                        await robot.recv()

    async def test_rejected_motion_leaves_observation_available(self):
        async with self.setup_link() as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            command = (scene["observation_id"], "right_ee")
            with self.assertRaisesRegex(ControlError, "Translation magnitude"):
                await bridge.step(*command, translation_mm=(35, 35, 0))
            with self.assertRaisesRegex(ControlError, "RPY increment magnitude"):
                await bridge.step(*command, rotation_deg=(9, 9, 0))
            with self.assertRaisesRegex(ControlError, "Gripper increment"):
                await bridge.step(*command, gripper_delta=0.7)
            with self.assertRaisesRegex(ControlError, "finite numbers"):
                await bridge.step(*command, translation_mm=(float("nan"), 0, 0))
            with self.assertRaisesRegex(ControlError, "no change"):
                await bridge.step(*command, gripper_delta=-0.1)
            self.assertIsNone(bridge.status()["last_dispatch"])
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(robot.recv(), 0.05)
            self.assertEqual((await bridge.step(*command, gripper_delta=0.1))["delivery"], "sent")
            np.testing.assert_allclose(unpack(await robot.recv())["actions"]["right_ee"]["gripper"][-1], 0.1)

    async def test_out_of_range_measured_gripper_blocks_dispatch(self):
        async with self.setup_link() as (bridge, robot):
            sample = observation()
            sample["observation"]["state"]["right_ee"]["gripper"] = 2
            await robot.send(pack(sample))
            scene, _ = await bridge.observe(2)
            with self.assertRaisesRegex(ControlError, "Measured right_ee.gripper"):
                await bridge.step(scene["observation_id"], "left_ee", translation_mm=(5, 0, 0))
            self.assertIsNone(bridge.status()["last_dispatch"])

    async def test_idle_observation_expires_without_motion(self):
        async with self.setup_link(decision_timeout=0.5, enable_motion=False) as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            with self.assertRaisesRegex(ControlError, "disabled"):
                await bridge.step(scene["observation_id"], "left_ee", translation_mm=(5, 0, 0))
            with self.assertRaises(ConnectionClosed):
                await asyncio.wait_for(robot.recv(), 2)
            self.assertIn("decision expired", bridge.status()["last_event"])
            self.assertIsNone(bridge.status()["last_dispatch"])

    async def test_plan_answers_consecutive_observations(self):
        async with self.setup_link() as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            task = asyncio.create_task(
                bridge.execute(
                    scene["observation_id"],
                    [
                        {"arm": "left_ee", "translation_mm": [10, 0, 0], "chunks": 2},
                        {"arm": "right_ee", "gripper_delta": 0.1},
                    ],
                    settle_chunks=1,
                )
            )
            first = unpack(await asyncio.wait_for(robot.recv(), 2))
            np.testing.assert_allclose(first["actions"]["left_ee"]["position"][-1], [0.41, 0.1, 0.5])

            # The next chunk is answered from this observation alone: no new tool call intervenes.
            await robot.send(pack(observation(left_position=[0.41, 0.1, 0.5])))
            second = unpack(await asyncio.wait_for(robot.recv(), 2))
            np.testing.assert_allclose(second["actions"]["left_ee"]["position"][-1], [0.42, 0.1, 0.5])

            await robot.send(pack(observation(left_position=[0.42, 0.1, 0.5])))
            third = unpack(await asyncio.wait_for(robot.recv(), 2))
            self.assertAlmostEqual(third["actions"]["right_ee"]["gripper"][-1], 0.1)
            np.testing.assert_allclose(third["actions"]["left_ee"]["position"][-1], [0.42, 0.1, 0.5])

            await robot.send(pack(observation(left_position=[0.42, 0.1, 0.5], right_gripper=0.1)))
            held = unpack(await asyncio.wait_for(robot.recv(), 2))
            np.testing.assert_allclose(
                held["actions"]["left_ee"]["position"], np.tile([0.42, 0.1, 0.5], (HORIZON, 1))
            )
            self.assertAlmostEqual(held["actions"]["right_ee"]["gripper"][-1], 0.1)

            await robot.send(pack(observation(left_position=[0.42, 0.1, 0.5], right_gripper=0.1)))
            payload, frames = await asyncio.wait_for(task, 3)
            self.assertEqual(payload["plan"]["dispatched"], 4)
            self.assertEqual(payload["plan"]["motion_chunks"], 3)
            self.assertEqual(payload["plan"]["settle_chunks"], 1)
            self.assertNotIn("error", payload["plan"])
            self.assertEqual(set(frames), set(CAMERAS))
            self.assertNotEqual(payload["observation_id"], scene["observation_id"])
            self.assertIsNone(bridge.status().get("plan"))

    async def test_plan_stops_when_the_robot_disconnects(self):
        async with self.setup_link() as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            task = asyncio.create_task(
                bridge.execute(
                    scene["observation_id"],
                    [{"arm": "left_ee", "translation_mm": [10, 0, 0], "chunks": 3}],
                    wait_seconds=1,
                )
            )
            await asyncio.wait_for(robot.recv(), 2)
            await asyncio.sleep(0.1)
            await robot.close()
            payload, frames = await asyncio.wait_for(task, 4)
            self.assertEqual(frames, {})
            self.assertEqual(payload["plan"]["dispatched"], 1)
            self.assertIn("Robot disconnected", payload["plan"]["error"])

    async def test_plan_rejects_unsafe_sequences(self):
        async with self.setup_link() as (bridge, robot):
            await robot.send(pack(observation()))
            scene, _ = await bridge.observe(2)
            for steps, expected in (
                ([], "at least one motion step"),
                ([{"arm": "left_ee", "translation_mm": [10, 0, 0], "chunks": 17}], "between 1 and 16"),
                ([{"arm": "nose", "translation_mm": [1, 0, 0]}], "left_ee or right_ee"),
                ([{"arm": "left_ee", "translation_mm": [30, 0, 0], "chunks": 9}], "Total planned translation"),
                ([{"arm": "left_ee", "translation_mm": [0, 0, 0]}], "no change"),
                ([{"arm": "left_ee", "translation_mm": [39.3, 0, 0]}], "Translation magnitude"),
            ):
                with self.assertRaisesRegex(ControlError, expected):
                    await bridge.execute(scene["observation_id"], steps)
            self.assertIsNone(bridge.status().get("plan"))
            self.assertIsNone(bridge.status()["last_dispatch"])

    def test_numpy_object_dtype_is_rejected(self):
        frame = pack(np.array(["unsupported"], dtype=object))
        with self.assertRaisesRegex(ProtocolError, "plain numeric dtype"):
            unpack(frame)


if __name__ == "__main__":
    unittest.main()

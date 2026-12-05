"""Exercise current upstream RPC servers on loopback, without robot hardware.

Set ROBOCONTROL_RPC_ROOT to dev_alan_desktop and ROBOCONTROL_ROBODOJO_ROOT
to dev_alan_robodojo for both integrations.
The default is the sibling checkout. These tests are included by unittest.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

import grpc
from PIL import Image
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from robot_toolset_mcp.robot_rpc import RobotRpc, RobotRpcError, MotionFailed

ROOT = Path(__file__).resolve().parents[1]
RPC_ROOT = Path(os.environ.get("ROBOCONTROL_RPC_ROOT", ROOT.parent / "robocontrol_rpc"))
ROBODOJO_ROOT = Path(os.environ.get("ROBOCONTROL_ROBODOJO_ROOT", RPC_ROOT))


def unpack(result):
    if result.isError:
        raise AssertionError(str(result.content))
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    return json.loads(result.content[0].text)


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("RPC did not become ready")


@unittest.skipUnless((RPC_ROOT / "server.py").is_file(), "set ROBOCONTROL_RPC_ROOT for upstream integration")
class DesktopIntegrationTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(RPC_ROOT))
        from server import build_runtime, MotionServicer
        from system0_service import add_system0_service
        import motion_pb2_grpc as pbg
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.controller, self.recorder = build_runtime("mock", None, str(Path(self.temp.name) / "rpc.jsonl"))
        self.addCleanup(self.controller.close)
        self.addCleanup(self.recorder.close)
        servicer = MotionServicer(self.controller, self.recorder)
        self.server = grpc.server(ThreadPoolExecutor(max_workers=8))
        pbg.add_CerebellumMotionServicer_to_server(servicer, self.server)
        add_system0_service(self.server, servicer.video)
        port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()
        self.addCleanup(lambda: self.server.stop(0).wait())
        self.address = f"127.0.0.1:{port}"
        self.client = RobotRpc(self.address, motion_timeout_s=10, record_timeout_s=10)
        self.addCleanup(self.client.close)
        self.client.wait_ready(3)

    def test_discovery_state_observation_and_recording(self):
        self.assertEqual(self.client.health()["backend"], "mock")
        self.assertIn("StartRecord", self.client.describe()["interfaces"])
        self.assertIn("media", self.client.status())
        self.assertEqual(len(self.client.get_video_streams()["streams"]), 3)
        self.assertEqual(self.client.get_obs()["rgb"]["camera_front"], b"mock-front-jpeg")
        self.assertEqual(self.client.get_obs(rgb_only=True)["depth"], b"")
        with self.assertRaisesRegex(RobotRpcError, "does not support Reset"):
            self.client.reset()
        started = self.client.start_record("mcp_integration", "mock_test", request_id="start-1")
        duplicate = self.client.start_record("mcp_integration", "mock_test", request_id="start-1")
        self.assertEqual(duplicate["recording_token"], started["recording_token"])
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(self.client.get_record_status()["status_name"], "RECORDING")
        stopped = self.client.stop_record(started["recording_token"], wait_for_idle_timeout_s=3)
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["status"]["status_name"], "IDLE")

    def test_action_deduplication_and_interrupt(self):
        state = self.client.get_state()
        target = [*state["left"]["end_pose"][:3], 0, 0, 0, state["left"]["gripper"],
                  *state["right"]["end_pose"][:3], 0, 0, 0, state["right"]["gripper"]]
        target[0] += 0.01
        result = self.client.execute_action_chunk([target], request_id="move-1", interpolation=1)
        self.assertTrue(result["ok"])
        duplicate = self.client.execute_action_chunk([target], request_id="move-1", interpolation=1)
        self.assertTrue(duplicate["deduplicated"])
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.client.execute_action_chunk, [target] * 100,
                                 control_dt_s=0.01, interpolation=2)
            wait_for(lambda: self.client.health()["busy"])
            self.assertTrue(self.client.safe_stop("local integration test")["ok"])
            with self.assertRaises(MotionFailed):
                future.result(timeout=5)
        self.assertFalse(self.client.get_state()["busy"])


@unittest.skipUnless((ROBODOJO_ROOT / "robodojo_system0/service.py").is_file(), "requires dev_alan_robodojo checkout")
class RoboDojoIntegrationTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROBODOJO_ROOT))
        from robodojo_system0.runtime import Runtime
        from robodojo_system0.service import Service, create_server
        import robocontrol_service_pb2 as pb

        class Engine:
            physics_dt = 0.004
            def __init__(self):
                self.resets = 0
                self.actions = []
                self.pose = [0.2, 0, 0.8, 0, 0, 0, 1]
            def reset(self): self.resets += 1
            def prepare(self, action):
                self.actions.append(action)
                self.pose[:3] = action[:3]
            def advance(self, alpha): pass
            def hold(self): pass
            def finish_action(self): pass
            def close(self): pass
            def capture(self):
                state = pb.RobotState(backend="robodojo", left=pb.ArmState(end_pose=self.pose, gripper=1),
                                      right=pb.ArmState(end_pose=self.pose, gripper=1))
                buffer = io.BytesIO()
                Image.new("RGB", (8, 8), "orange").save(buffer, "JPEG")
                obs = pb.RobotObservation(**{name: pb.EncodedImage(data=buffer.getvalue(), format="jpeg")
                     for name in ("camera_front", "camera_left", "camera_right")})
                return state, obs, {}, {}

        self.engine = Engine()
        self.runtime = Runtime(capture_hz=25)
        self.worker = threading.Thread(target=self.runtime.run, args=(lambda: self.engine,))
        self.worker.start()
        self.addCleanup(self.stop_runtime)
        wait_for(lambda: self.runtime.health()[0])
        self.server, port = create_server(Service(self.runtime), "127.0.0.1:0")
        self.server.start()
        self.addCleanup(lambda: self.server.stop(0).wait())
        self.address = f"127.0.0.1:{port}"
        self.client = RobotRpc(self.address, motion_timeout_s=5)
        self.addCleanup(self.client.close)

    def stop_runtime(self):
        self.runtime.closed.set()
        self.worker.join(3)
        self.assertFalse(self.worker.is_alive())

    def test_rgb_only_execution_defaults_and_capability_guards(self):
        self.assertEqual(self.client.get_obs(decode=True)["rgb"]["camera_front"].shape, (8, 8, 3))
        self.assertEqual(self.client.get_obs(decode=True)["depth"], b"")
        target = [0.2, 0, 0.805, 0, 0, 0, 1] * 2
        result = self.client.execute_action_chunk([target])
        self.assertTrue(result["ok"])
        self.assertEqual(result["executed_steps"], 1)
        for operation in (lambda: self.client.set_grippers(1, 1), self.client.return_home,
                          self.client.get_record_status, lambda: self.client.start_record("x", "y"),
                          self.client.stop_record):
            with self.assertRaisesRegex(RobotRpcError, "does not support"):
                operation()
        for kwargs in ({"interpolation": 1}, {"alignment": {"enabled": True}}, {"desktop_compat": True}):
            with self.assertRaises(RobotRpcError):
                self.client.execute_action_chunk([target], **kwargs)
        self.assertTrue(self.client.reset()["ok"])
        self.assertEqual(self.engine.resets, 2)

    def test_mcp_stdio_to_actual_robodojo_service(self):
        async def run():
            with tempfile.TemporaryDirectory() as directory:
                env = {**os.environ, "ROBOT_TOOLSET_CLIENT_PYTHON": sys.executable,
                       "ROBOCONTROL_RPC_ADDR": self.address, "ROBOT_TOOLSET_ARTIFACT_DIR": directory,
                       "ROBOT_TOOLSET_MCP_LOG_PATH": str(Path(directory) / "calls.jsonl")}
                params = StdioServerParameters(command="bash", args=[str(ROOT / "start_mcp.sh"), "stdio"], env=env)
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        descriptor = unpack(await session.call_tool("robot_describe", {}))
                        self.assertEqual(descriptor["id"], "robodojo")
                        obs = unpack(await session.call_tool("robot_get_obs", {}))
                        self.assertFalse(obs["depth_available"])
                        self.assertTrue(all(Path(p).is_file() for p in obs["rgb_paths"].values()))
                        target = [0.2, 0, 0.805, 0, 0, 0, 1] * 2
                        preview = unpack(await session.call_tool("execute_action", {"actions": target}))
                        self.assertFalse(preview["executed"])
                        self.assertEqual(self.engine.actions, [])
                        motion = unpack(await session.call_tool("execute_action", {"actions": target, "confirm_motion": True}))
                        self.assertEqual(motion["executed_steps"], 1)
                        rejected = await session.call_tool("robot_record_start", {"bag_name": "unsupported"})
                        self.assertTrue(rejected.isError)
                        reset = await session.call_tool("robot_reset", {})
                        self.assertTrue(reset.isError)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

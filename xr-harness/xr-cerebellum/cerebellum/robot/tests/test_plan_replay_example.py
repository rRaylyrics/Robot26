from __future__ import annotations

import asyncio
import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "plan_replay_frames.py"
SPEC = importlib.util.spec_from_file_location("plan_replay_frames", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class _Result:
    isError = False
    content = []

    def __init__(self, value):
        self.structuredContent = value


class _Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False


class _Session:
    def __init__(self):
        self.calls = []
        self.plan_arguments = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def initialize(self):
        return None

    async def call_tool(self, tool, arguments):
        self.calls.append(tool)
        if tool == "robot_replay_status":
            return _Result(
                {
                    "running": True,
                    "sample_count": 20,
                    "sample_hz": 5.0,
                    "earliest_timestamp_unix_ms": 1_000,
                    "latest_timestamp_unix_ms": 20_000,
                }
            )
        if tool == "robot_replay_get_frame":
            timestamp = 20_000 + int(arguments["offset_ms"])
            return _Result(
                {
                    "timestamp_unix_ms": timestamp,
                    "image_paths": {
                        "camera_front": f"/tmp/{timestamp}-front.jpg",
                        "camera_left": f"/tmp/{timestamp}-left.jpg",
                        "camera_right": f"/tmp/{timestamp}-right.jpg",
                    },
                }
            )
        if tool == "plan":
            self.plan_arguments = arguments
            return _Result({"ok": True, "prediction": "done"})
        raise AssertionError(tool)


class PlanReplayExampleTest(unittest.TestCase):
    def test_uses_only_replay_and_plan_mcp_tools(self):
        session = _Session()
        original_stream = MODULE.streamablehttp_client
        original_session = MODULE.ClientSession
        MODULE.streamablehttp_client = lambda _url: _Context((None, None, None))
        MODULE.ClientSession = lambda _read, _write: session
        try:
            result = asyncio.run(MODULE.run("real task", "http://mcp.test/mcp"))
        finally:
            MODULE.streamablehttp_client = original_stream
            MODULE.ClientSession = original_session

        self.assertEqual(
            session.calls,
            [
                "robot_replay_status",
                "robot_replay_get_frame",
                "robot_replay_get_frame",
                "robot_replay_get_frame",
                "plan",
            ],
        )
        self.assertEqual(result["plan"]["prediction"], "done")
        observations = session.plan_arguments["observations"]
        self.assertEqual([item["frame_index"] for item in observations], [0, 200, 380])
        self.assertEqual(
            sum(
                key.endswith("_image")
                for item in observations
                for key in item
            ),
            9,
        )


if __name__ == "__main__":
    unittest.main()

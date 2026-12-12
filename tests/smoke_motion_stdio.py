"""Run from project root. Local stdio only, no SSH, cameras, VLA or vendor SDK."""
import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

from mcp.client.stdio import stdio_client, StdioServerParameters
from mcp.client import ClientSession


def serve_fake():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from test_motion import Motion, api
    case = Motion()
    packet = {"meta": {"camera_order": ["head"]},
              "jpeg": {"head": base64.b64encode(b"fake").decode()}}
    with patch.object(api.Bridge, "_open", side_effect=AssertionError("offline")), \
            patch.object(api._observer, "observe", return_value=packet):
        case.setUp()
        try:
            api.server.run()
        finally:
            case.doCleanups()


async def main():
    params = StdioServerParameters(command=sys.executable, args=["-B", __file__, "--fake"],
                                  env={"EX001_SSH_HOST": "", "EX001_SSH_PASSWORD": ""})
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(name, **args):
            result = await session.call_tool("ex001_" + name, args)
            assert not result.is_error, result.content[0]
            return result.structured_content or json.loads(result.content[0].text)

        mid = "b"*32
        first = asyncio.create_task(call("motion_sequence", motion_id=mid, cameras="",
            steps=[{"left":{"delta":[0, 0, .02]}, "speed_m_s":.01}]))
        for _ in range(30):
            await asyncio.sleep(.02)
            if (await call("motion_status", motion_id=mid))["state"] == "RUNNING":
                break
        else:
            raise AssertionError("motion not observable")
        assert (await call("motion_cancel", motion_id=mid))["cancel_requested"]
        assert (await first)["state"] == "CANCELLED"
        print("concurrent status/cancel OK")
        start = time.monotonic()
        for side in ("left", "right"):
            assert (await call("move_relative", arm=side, dz=.01))["reached"]
        await call("set_gripper", arm="left", position=.2)
        await call("observe", cameras="head")
        sequential = time.monotonic() - start
        start = time.monotonic()
        target = {"delta":[0, 0, .01]}
        result = await call("motion_sequence", steps=[{"left":target,"right":target},
                                                      {"gripper":"left","position":.2}])
        elapsed = time.monotonic() - start
        assert result["motion"]["completed"] == 2
        print(f"fake SDK: 4 calls {sequential:.3f}s -> 1 call {elapsed:.3f}s")


if __name__ == "__main__":
    if "--fake" in sys.argv:
        serve_fake()
    else:
        asyncio.run(asyncio.wait_for(main(), 25))

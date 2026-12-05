"""Actual Streamable HTTP handshake and motion previews; loopback only."""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from smoke_mcp_protocol import EXPECTED_TOOLS, _result_dict

ROOT = Path(__file__).resolve().parents[1]


async def check(url):
    async with streamable_http_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert names == EXPECTED_TOOLS
            for name, args in (("execute_action", {"actions": [0.0] * 14}),):
                result = await session.call_tool(name, args)
                assert not result.isError, result
                assert _result_dict(result)["executed"] is False
            print(json.dumps({"http_handshake": True, "tool_count": len(names), "previews": True}))


def main():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with tempfile.TemporaryDirectory() as directory:
        env = {**os.environ, "ROBOT_TOOLSET_CONFIG": str(Path(__file__).resolve().parents[1] / "mcp.legacy.yaml"),
               "ROBOT_TOOLSET_CLIENT_PYTHON": sys.executable,
               "ROBOT_TOOLSET_MCP_HOST": "127.0.0.1", "ROBOT_TOOLSET_MCP_PORT": str(port),
               "ROBOT_TOOLSET_ARTIFACT_DIR": directory,
               "ROBOT_TOOLSET_MCP_LOG_PATH": str(Path(directory) / "calls.jsonl")}
        env.pop("RAP_ENDPOINT", None)
        with (Path(directory) / "server.log").open("w+") as log:
            process = subprocess.Popen(["bash", str(ROOT / "start_mcp.sh"), "streamable-http"], env=env,
                                       stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 15
                while True:
                    if process.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        raise RuntimeError(log.read())
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.05)
                asyncio.run(check(f"http://127.0.0.1:{port}/mcp"))
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    main()

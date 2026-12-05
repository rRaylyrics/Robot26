"""MCP -> real Pose/Grasp gRPC server code using CPU mock inference.

Pass --toolset-root containing the complete toolset implementation; these server
packages are currently untracked on 5090, so a source snapshot is also accepted.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import grpc
import numpy as np
from PIL import Image
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from robot_toolset_mcp.services import McpServiceConnections

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def unpack(result):
    assert not result.isError, result
    return result.structuredContent or json.loads(result.content[0].text)


async def check(env, directory):
    rgb = np.zeros((48, 64, 3), dtype=np.uint8)
    depth = np.full((48, 64), 800, dtype=np.uint16)
    mask = np.zeros((48, 64), dtype=np.uint8)
    mask[12:36, 20:44] = 255
    for name, data in (("rgb", rgb), ("depth", depth), ("mask", mask)):
        Image.fromarray(data).save(directory / f"{name}.png")
    points = np.random.RandomState(0).rand(128, 3).astype(np.float32)
    np.save(directory / "cloud.npy", points)
    params = StdioServerParameters(command="bash", args=[str(ROOT / "start_mcp.sh"), "stdio"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            health = unpack(await session.call_tool("toolset_health", {"services": ["pose", "grasp"]}))
            assert all(v["healthy"] and v["backend"] == "mock" for v in health.values())
            location = unpack(await session.call_tool("object_pose", {
                "depth_path": str(directory / "depth.png"), "mask_path": str(directory / "mask.png"),
                "camera_intrinsics": {"fx": 64, "fy": 64, "cx": 32, "cy": 24, "width": 64, "height": 48},
                "frame_id": "test_camera", "backend": "mock"}))
            assert location["found"] and abs(location["position"][2] - 0.8) < 1e-5
            grasps_result = await session.call_tool("grasp_estimate", {
                "pointcloud_path": str(directory / "cloud.npy"), "backend": "mock", "top_k": 3})
            grasps = unpack(grasps_result)
            if isinstance(grasps, dict):
                grasps = grasps["result"]
            assert len(grasps) == 3
            assert len(grasps[0]["orientation"]) == 3
            print(json.dumps({"passed": True, "mode": "upstream_mock", "health": health,
                              "location": location, "grasp_count": len(grasps)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toolset-root", type=Path, required=True)
    args = parser.parse_args()
    source = args.toolset_root.resolve()
    ports = [free_port(), free_port()]
    processes = []
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "OBJECT_POSE_BACKEND": "mock",
               "GRASP_BACKEND": "mock", "OBJECT_POSE_DEVICE": "cpu", "GRASP_DEVICE": "cpu",
               "ROBOT_TOOLSET_CLIENT_PYTHON": sys.executable,
               "OBJECT_POSE_GRPC_ADDR": f"127.0.0.1:{ports[0]}", "GRASP_GRPC_ADDR": f"127.0.0.1:{ports[1]}",
               "ROBOT_TOOLSET_MCP_LOG_PATH": str(directory / "mcp.jsonl"),
               "ROBOT_TOOLSET_ARTIFACT_DIR": str(directory),
               "PYTHONPATH": os.pathsep.join([str(source / "tools/pose/object_pose_tool"),
                    str(source / "tools/grasp/grasp_tool"), str(ROOT / "src")])}
        try:
            for family, script, port in (("pose", "object_pose_server.py", ports[0]), ("grasp", "grasp_server.py", ports[1])):
                path = source / f"tools/{family}/grpc/{script}"
                if not path.is_file():
                    raise FileNotFoundError(path)
                processes.append(subprocess.Popen([sys.executable, str(path), "--port", str(port)],
                    cwd="/tmp", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
            with McpServiceConnections(pose_address=env["OBJECT_POSE_GRPC_ADDR"],
                                       grasp_address=env["GRASP_GRPC_ADDR"], timeout_s=1) as client:
                deadline = time.monotonic() + 15
                while True:
                    for process in processes:
                        if process.poll() is not None:
                            raise RuntimeError(process.stdout.read())
                    health = client.health(["pose", "grasp"])
                    if all(v.get("healthy") for v in health.values()):
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError(str(health))
                    time.sleep(0.05)
            asyncio.run(check(env, directory))
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()


if __name__ == "__main__":
    main()

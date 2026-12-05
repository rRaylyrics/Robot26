"""Test a deployed backend through a real MCP stdio session.

Read-only by default. --simulation-motion only accepts RoboDojo and executes a
5 mm target followed by Reset. Output captures failures as well as successes.
"""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def value(result):
    if result.isError:
        raise RuntimeError(str(result.content))
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    return json.loads(result.content[0].text)


def pose_action(arm):
    x, y, z, qx, qy, qz, qw = arm["end_pose"]
    return [x, y, z,
            math.atan2(2 * (qw*qx + qy*qz), 1 - 2 * (qx*qx + qy*qy)),
            math.asin(max(-1, min(1, 2 * (qw*qy - qz*qx)))),
            math.atan2(2 * (qw*qz + qx*qy), 1 - 2 * (qy*qy + qz*qz)), arm["gripper"]]


async def run(args, report):
    env = {**os.environ, "ROBOT_TOOLSET_CLIENT_PYTHON": sys.executable,
           "ROBOT_TOOLSET_CONFIG": str(args.config.resolve()),
           "ROBOT_TOOLSET_ARTIFACT_DIR": str(args.output.resolve() / "artifacts"),
           "ROBOT_TOOLSET_MCP_LOG_PATH": str(args.output.resolve() / "mcp_calls.jsonl")}
    params = StdioServerParameters(command="bash", args=[str(ROOT / "start_mcp.sh"), "stdio"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            report["tools"] = sorted(t.name for t in (await session.list_tools()).tools)
            async def call(name, arguments=None):
                result = value(await session.call_tool(name, arguments or {}))
                report.setdefault("calls", {})[name] = result
                print(name + " passed", flush=True)
                return result
            health = await call("toolset_health")
            report["unavailable_services"] = [name for name, item in health.items() if not item.get("healthy")]
            assert health["robot"]["healthy"], health["robot"]
            descriptor = await call("robot_describe")
            state = await call("robot_get_state")
            await call("robot_status")
            await call("robot_get_video_streams")
            obs = await call("robot_get_obs", {"rgb_only": True})
            assert len(obs["rgb_paths"]) == 3
            assert all(Path(p).is_file() for p in obs["rgb_paths"].values())
            if args.full_observation:
                await call("robot_get_obs")
            target = pose_action(state["left"]) + pose_action(state["right"])
            preview = await call("execute_action", {"actions": target})
            assert preview["executed"] is False
            if args.sam3_prompt:
                await call("object_segment", {"image_path": obs["rgb_paths"]["camera_front"],
                                              "prompt": args.sam3_prompt})
            if args.collision:
                await call("collision_check")
            if args.simulation_motion:
                assert descriptor["id"] == "robodojo" and descriptor["kind"] == "simulation"
                assert state["backend"] == "robodojo" and not state["busy"]
                target[2] += 0.005
                result = await call("execute_action", {"actions": [target] * 15, "confirm_motion": True})
                assert result["ok"] and result["executed_steps"] == 15
                after = await call("robot_get_state")
                dz = after["left"]["end_pose"][2] - state["left"]["end_pose"][2]
                report["measured_left_z_change_m"] = dz
                assert 0.001 < dz < 0.02, dz
            report["passed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "mcp.yaml")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--simulation-motion", action="store_true")
    parser.add_argument("--full-observation", action="store_true")
    parser.add_argument("--sam3-prompt", default="")
    parser.add_argument("--collision", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    report = {"config": str(args.config.resolve()), "simulation_motion": args.simulation_motion, "passed": False}
    try:
        asyncio.run(run(args, report))
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        (args.output / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

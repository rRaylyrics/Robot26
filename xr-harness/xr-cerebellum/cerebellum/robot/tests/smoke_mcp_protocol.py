"""Real stdio MCP handshake without contacting any robot/model service."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


EXPECTED_TOOLS = {
    "toolset_health",
    "sam3_detect",
    "sam3_segment",
    "sam3_segment_all",
    "object_locate",
    "object_locate_from_mask",
    "object_pose_estimate",
    "grasp_estimate",
    "vlm_query",
    "plan",
    "vla_infer",
    "vla_infer_and_execute",
    "robot_health",
    "robot_get_state",
    "robot_get_obs",
    "robot_record_status",
    "robot_record_start",
    "robot_record_stop",
    "robot_replay_status",
    "robot_replay_start",
    "robot_replay_stop",
    "robot_replay_get_frame",
    "robot_replay_get_clip",
    "robot_camera_point_to_action",
    "robot_camera_grasp_to_action_chunk",
    "robot_execute_action_chunk",
    "robot_set_grippers",
    "robot_return_home",
    "robot_safe_stop",
    "policy_list",
    "policy_get",
    "policy_run",
}


def _result_dict(result) -> dict:
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for block in result.content:
        text = getattr(block, "text", "")
        if text:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError("preview tool did not return a JSON object")


async def smoke(client_dir: Path, python: str) -> None:
    environment = dict(os.environ)
    environment["CEREBELLUM_ROBOT_CLIENT_PYTHON"] = python
    params = StdioServerParameters(
        command="bash",
        args=[str(client_dir / "start_mcp.sh")],
        env=environment,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}
            missing = EXPECTED_TOOLS - names
            if missing:
                raise AssertionError(f"missing MCP tools: {sorted(missing)}")

            policy_result = await session.call_tool("policy_list", arguments={})
            if policy_result.isError:
                raise AssertionError(f"policy_list failed: {policy_result.content}")
            policy_value = _result_dict(policy_result)
            policy_names = {
                item["name"] for item in policy_value.get("policies", [])
            }
            expected_policies = {
                "plan_latest_replay",
                "backfill_plan_query_images",
            }
            if policy_names != expected_policies:
                raise AssertionError(
                    f"unexpected registered policies: {sorted(policy_names)}"
                )

            preview = await session.call_tool(
                "robot_execute_action_chunk",
                arguments={"actions": [[0.0] * 14]},
            )
            if preview.isError:
                raise AssertionError(f"preview call failed: {preview.content}")
            value = _result_dict(preview)
            if value.get("executed") is not False:
                raise AssertionError(f"motion preview unexpectedly executed: {value}")
            print(
                json.dumps(
                    {
                        "ok": True,
                        "tool_count": len(names),
                        "tools": sorted(names),
                        "policies": sorted(policy_names),
                        "motion_preview": value,
                    },
                    ensure_ascii=False,
                )
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--client-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument("--python", default=os.environ.get("PYTHON", "python3"))
    args = parser.parse_args()
    asyncio.run(smoke(args.client_dir.resolve(), args.python))


if __name__ == "__main__":
    main()

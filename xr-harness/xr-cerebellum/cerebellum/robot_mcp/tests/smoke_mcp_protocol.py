"""Real stdio MCP handshake without contacting any robot/model service."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


EXPECTED_TOOLS = {
    "robot_describe", "robot_status", "robot_get_video_streams",
    "toolset_health",
    "object_segment",
    "object_pose",
    "grasp_estimate",
    "vlm_query",
    "plan",
    "vla_infer",
    "run_vla",
    "robot_get_state",
    "collision_check",
    "robot_get_obs",
    "robot_record_status",
    "robot_record_start",
    "robot_record_stop",
    "execute_action",
    "robot_set_grippers",
    "robot_return_home",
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
    environment["ROBOT_TOOLSET_CLIENT_PYTHON"] = python
    environment["ROBOT_TOOLSET_CONFIG"] = str(client_dir / "mcp.legacy.yaml")
    environment.pop("RAP_ENDPOINT", None)
    params = StdioServerParameters(
        command="bash",
        args=[str(client_dir / "start_mcp.sh")],
        env=environment,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            server_instructions = initialized.instructions or ""
            for phrase in ("+Z is upward", "left_x", "0.08 m", "N-by-14"):
                if phrase not in server_instructions:
                    raise AssertionError(
                        f"server instructions omit execute_action guidance: {phrase}"
                    )
            listed = await session.list_tools()
            tools_by_name = {tool.name: tool for tool in listed.tools}
            names = set(tools_by_name)
            if names != EXPECTED_TOOLS:
                raise AssertionError(
                    f"unexpected MCP tools: {sorted(names ^ EXPECTED_TOOLS)}"
                )
            segment_parameters = set(
                tools_by_name["object_segment"].inputSchema.get("properties", {})
            )
            if segment_parameters != {
                "image_path",
                "prompt",
                "all_matches",
                "confidence_threshold",
            }:
                raise AssertionError(
                    "unexpected object_segment parameters: "
                    f"{sorted(segment_parameters)}"
                )
            if {"object_detect", "object_segment_all", "robot_health"} & names:
                raise AssertionError("merged compatibility tools are still registered")
            instruction_schema = tools_by_name["vla_infer"].inputSchema[
                "properties"
            ]["instruction"]
            variants = instruction_schema.get("anyOf", [])
            if not any(item.get("type") == "string" for item in variants):
                raise AssertionError("vla_infer schema lost string compatibility")
            if not any("$ref" in item for item in variants):
                raise AssertionError("vla_infer schema lacks structured instruction")
            if "vla_infer_and_execute" in names:
                raise AssertionError("legacy vla_infer_and_execute is still registered")
            run_vla_schema = tools_by_name["run_vla"].inputSchema
            run_vla_parameters = set(run_vla_schema.get("properties", {}))
            expected_run_vla_parameters = {
                "task",
                "subtask",
                "confirm_motion",
                "rounds",
            }
            if run_vla_parameters != expected_run_vla_parameters:
                raise AssertionError(
                    "unexpected run_vla parameters: "
                    f"{sorted(run_vla_parameters)}"
                )
            if {
                "object_locate",
                "object_locate_from_mask",
                "object_pose_estimate",
            } & names:
                raise AssertionError("legacy object pose tools are still registered")
            execute_action_parameters = set(
                tools_by_name["execute_action"].inputSchema.get("properties", {})
            )
            if execute_action_parameters != {
                "actions",
                "instruction",
                "confirm_motion",
            }:
                raise AssertionError(
                    "unexpected execute_action parameters: "
                    f"{sorted(execute_action_parameters)}"
                )
            collision_parameters = set(
                tools_by_name["collision_check"].inputSchema.get(
                    "properties", {}
                )
            )
            if collision_parameters != {"states", "visualize"}:
                raise AssertionError(
                    "unexpected collision_check parameters: "
                    f"{sorted(collision_parameters)}"
                )
            execute_action_description = tools_by_name["execute_action"].description or ""
            for phrase in ("+Z is upward", "0.08 m", "N-by-14"):
                if phrase not in execute_action_description:
                    raise AssertionError(
                        f"execute_action description omits guidance: {phrase}"
                    )

            policy_result = await session.call_tool("policy_list", arguments={})
            if policy_result.isError:
                raise AssertionError(f"policy_list failed: {policy_result.content}")
            policy_value = _result_dict(policy_result)
            policy_names = {
                item["name"] for item in policy_value.get("policies", [])
            }
            expected_policies = {
                "backfill_plan_query_images",
                "head_rgbd_target_cloud",
                "object_name_to_grasp_pose",
            }
            if policy_names != expected_policies:
                raise AssertionError(
                    f"unexpected registered policies: {sorted(policy_names)}"
                )

            preview = await session.call_tool(
                "execute_action",
                arguments={"actions": [0.0] * 14},
            )
            if preview.isError:
                raise AssertionError(f"preview call failed: {preview.content}")
            value = _result_dict(preview)
            if value.get("executed") is not False:
                raise AssertionError(f"motion preview unexpectedly executed: {value}")
            if value.get("input_type") != "single":
                raise AssertionError(f"single action was not normalized: {value}")
            if value.get("interpolation_start") != "current_robot_state":
                raise AssertionError(f"current-state interpolation missing: {value}")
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
    parser.add_argument("--python", default=os.environ.get("PYTHON", sys.executable))
    args = parser.parse_args()
    asyncio.run(smoke(args.client_dir.resolve(), args.python))


if __name__ == "__main__":
    main()

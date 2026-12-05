#!/usr/bin/env python3
"""Plan from three recent synchronized Replay observations through stdio MCP."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


CLIENT_SRC = Path(__file__).resolve().parents[1] / "src"
if str(CLIENT_SRC) not in sys.path:
    sys.path.insert(0, str(CLIENT_SRC))

from cerebellum_robot.policy import (  # noqa: E402
    CAMERAS,
    extract_replay_observations,
    select_replay_sample_indices,
)


DEFAULT_TASK = "Put all the objects on the table into the box."
extract_observations = extract_replay_observations
_select_sample_indices = select_replay_sample_indices


def result_dict(result: Any) -> dict[str, Any]:
    """Return one MCP tool's structured JSON result or raise its error."""
    if result.isError:
        message = "\n".join(
            getattr(block, "text", "") for block in result.content
        )
        raise RuntimeError(message or "MCP tool call failed")
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for block in result.content:
        text = getattr(block, "text", "")
        if text:
            value = json.loads(text)
            if isinstance(value, dict):
                return value
    raise RuntimeError("MCP tool did not return a JSON object")


async def call(
    session: ClientSession,
    tool: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return result_dict(await session.call_tool(tool, arguments=arguments or {}))


async def run(
    task: str,
    previous_subtask: str,
    *,
    language: str = "en",
    duration_ms: int = 1600,
    predict_time: bool = False,
    max_new_tokens: int = 256,
    start_mcp: Path | None = None,
) -> dict[str, Any]:
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    script = (
        start_mcp
        if start_mcp is not None
        else Path(__file__).resolve().parents[1] / "start_mcp.sh"
    ).resolve()
    params = StdioServerParameters(
        command="/bin/bash",
        args=[str(script)],
        env=dict(os.environ),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await call(
                session,
                "policy_run",
                {
                    "name": "plan_latest_replay",
                    "arguments": {
                        "task": task,
                        "previous_subtask": previous_subtask,
                        "language": language,
                        "duration_ms": duration_ms,
                        "predict_time": predict_time,
                        "max_new_tokens": max_new_tokens,
                    },
                },
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch a recent three-view Replay clip and call MCP plan."
    )
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK)
    parser.add_argument("--previous-subtask", default="")
    parser.add_argument("--language", choices=("en", "zh"), default="en")
    parser.add_argument("--duration-ms", type=int, default=1600)
    parser.add_argument("--predict-time", action="store_true")
    parser.add_argument("--max-new-tokens", type=int, default=256)
    parser.add_argument("--start-mcp", type=Path)
    args = parser.parse_args()
    result = asyncio.run(
        run(
            args.task,
            args.previous_subtask,
            language=args.language,
            duration_ms=args.duration_ms,
            predict_time=args.predict_time,
            max_new_tokens=args.max_new_tokens,
            start_mcp=args.start_mcp,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

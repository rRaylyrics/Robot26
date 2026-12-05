#!/usr/bin/env python3
"""Read Replay frames 20/10/1 from latest and analyze them with MCP plan."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


MCP_URL = "http://127.0.0.1:8000/mcp"
FRAME_RANKS_OLDEST_FIRST = (20, 10, 1)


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
    return result_dict(
        await session.call_tool(tool, arguments=arguments or {})
    )


async def run(task: str, mcp_url: str) -> dict[str, Any]:
    async with streamablehttp_client(mcp_url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()

            status = await call(session, "robot_replay_status")
            if not status.get("running") or int(status.get("sample_count", 0)) < 20:
                raise RuntimeError("Replay must be running with at least 20 samples")
            latest_ms = int(status["latest_timestamp_unix_ms"])
            configured_hz = float(status["sample_hz"])
            earliest_ms = int(status["earliest_timestamp_unix_ms"])
            sample_count = int(status["sample_count"])
            buffered_ms = latest_ms - earliest_ms
            effective_hz = (
                (sample_count - 1) * 1000.0 / buffered_ms
                if sample_count > 1 and buffered_ms > 0
                else configured_hz
            )
            if effective_hz <= 0:
                raise RuntimeError("Replay sample_hz must be positive")

            frames: list[dict[str, Any]] = []
            for rank in FRAME_RANKS_OLDEST_FIRST:
                # GetReplayFrame is timestamp-based, so estimate sample rank from
                # the actual buffered rate instead of the configured target rate.
                offset_ms = -round((rank - 1) * 1000.0 / effective_hz)
                frame = await call(
                    session,
                    "robot_replay_get_frame",
                    {
                        "timestamp_unix_ms": latest_ms,
                        "offset_ms": offset_ms,
                    },
                )
                frame["rank_from_latest"] = rank
                frames.append(frame)

            first_timestamp_ms = int(frames[0]["timestamp_unix_ms"])
            observations = []
            for frame in frames:
                paths = frame["image_paths"]
                observations.append(
                    {
                        # Wall-X uses a 20 FPS model timeline.
                        "frame_index": round(
                            (int(frame["timestamp_unix_ms"]) - first_timestamp_ms)
                            * 20.0
                            / 1000.0
                        ),
                        "face_image": paths["camera_front"],
                        "left_image": paths["camera_left"],
                        "right_image": paths["camera_right"],
                    }
                )

            frame_indices = [item["frame_index"] for item in observations]
            if any(
                newer <= older
                for older, newer in zip(frame_indices, frame_indices[1:])
            ):
                raise RuntimeError(
                    "Replay returned duplicate/out-of-order samples; try again"
                )

            analysis = await call(
                session,
                "plan",
                {
                    "task": task,
                    "observations": observations,
                    "previous_subtask": "",
                    "language": "zh",
                    "predict_time": True,
                    "max_new_tokens": 256,
                },
            )
            return {
                "requested_ranks_from_latest": list(FRAME_RANKS_OLDEST_FIRST),
                "estimated_replay_hz": round(effective_hz, 3),
                "replay_timestamps_unix_ms": [
                    int(frame["timestamp_unix_ms"]) for frame in frames
                ],
                "plan": analysis,
            }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "task",
        help="real overall robot task; do not name objects that are not present",
    )
    parser.add_argument("--mcp-url", default=MCP_URL)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.task, args.mcp_url)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

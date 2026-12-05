"""Startup probe for device-derived RAP tools must survive a booting platform.

The MCP stdio server is created when a session opens, which can be *before* the
harness-managed platform finishes booting. A single failed probe used to cost the
`rap_*` tools until the next restart; these tests pin the bounded retry and the
fail-fast behaviour of ordinary calls.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402

RAP_TOOL = {
    "name": "rap_follow_trajectory",
    "capability": "follow_trajectory",
    "profile": "rap://motion/arm-ee-trajectory/v1",
    "summary": "双臂末端轨迹",
    "runtime": "desk",
    "input_schema": {"type": "object", "properties": {"steps": {"type": "array"}}},
    "instances": [{"instance_id": "slave_left", "verification": "verified"}],
}


class _FlakyClient(platform_mcp.ControlPlaneClient):
    """Fails the first ``failures`` catalog probes, then answers."""

    def __init__(self, failures: int, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failures = failures
        self.calls = 0

    def rap(self, op, params, **kwargs):
        self.calls += 1
        if op != "dynamic_tools":
            raise AssertionError(f"unexpected op at startup: {op}")
        if self.calls <= self.failures:
            raise platform_mcp.PlatformMcpError("无法连接具身联调平台：Connection refused")
        return {"ok": True, "tools": [RAP_TOOL]}


def test_booting_platform_is_waited_for_then_tools_register(monkeypatch):
    client = _FlakyClient(2, "http://127.0.0.1:5006")
    mcp = platform_mcp.build_mcp(client, rap_tools=True)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "rap_follow_trajectory" in names
    assert client.calls == 3, "the probe must retry until the platform answers"


def test_dead_platform_does_not_block_forever(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MCP_RAP_WAIT_S", "0")
    client = _FlakyClient(99, "http://127.0.0.1:5006")
    mcp = platform_mcp.build_mcp(client, rap_tools=True)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert names == set(platform_mcp_mcp_core_names())
    assert client.calls == 1, "a zero budget means a single probe"


def platform_mcp_mcp_core_names():
    return ("platform", "motion", "look", "rap", "pipeline")


def test_waiting_is_bounded_by_the_environment_budget(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MCP_RAP_WAIT_S", "0.6")
    client = _FlakyClient(99, "http://127.0.0.1:5006")
    started = __import__("time").monotonic()
    platform_mcp._rap_catalog_with_wait(client)
    elapsed = __import__("time").monotonic() - started
    assert 0.5 <= elapsed < 5.0, elapsed

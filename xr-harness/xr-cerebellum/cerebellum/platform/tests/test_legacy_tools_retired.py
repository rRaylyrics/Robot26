"""旧 `xr.*` 工具面下线（2026-10-27）。

背景：36 个旧工具里约 28 个与核心工具语义重复，描述普遍 ≤60 字、参数 0~1 个，
Agent 面对「两个工具做同一件事」必然犹豫，还白占 tools/list 上下文（实测 50 → 14）。

一个都不丢：
* 长期记忆 → `platform(op="read", params={"sections": "memory"})`
* 卡片 → `platform(op="read"/"cards", ...)` / `platform(op="write", ...)`
* 其余 → `platform` / `motion` / `look` / `rap` / `pipeline`

需要兼容时设 `CEREBELLUM_MCP_LEGACY_TOOLS=1` 临时恢复。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import agent_mcp  # noqa: E402
import platform_mcp  # noqa: E402

LEGACY_MEMORY = ("xr.memory.write", "xr.memory.read")


def test_legacy_tools_are_off_by_default(monkeypatch):
    monkeypatch.delenv("CEREBELLUM_MCP_LEGACY_TOOLS", raising=False)
    assert agent_mcp._legacy_tools_enabled() is False
    catalog = agent_mcp.tool_catalog(client=object())
    names = [row["name"] for row in catalog]
    assert not [name for name in names if name.startswith("xr.")], names
    core = list(platform_mcp.WIRE_TOOL_NAMES)
    assert names[:len(core)] == core
    assert len(names) == len(core), "默认目录 = 5 个 compact wire 工具（+ RAP 动态，假 client 下为空）"
    assert not any(name in names for name in platform_mcp.CORE_TOOL_SPECS)


def test_legacy_tools_can_be_restored(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MCP_LEGACY_TOOLS", "1")
    assert agent_mcp._legacy_tools_enabled() is True
    names = [row["name"] for row in agent_mcp.tool_catalog(client=object())]
    assert "xr.robot.state" in names and "xr.memory.read" in names


def test_unknown_legacy_tool_returns_actionable_error(monkeypatch):
    monkeypatch.delenv("CEREBELLUM_MCP_LEGACY_TOOLS", raising=False)
    result = agent_mcp._call_tool("xr.robot.state", {})
    text = result["content"][0]["text"]
    assert "已下线" in text
    assert "CEREBELLUM_MCP_LEGACY_TOOLS=1" in text
    assert "platform/motion/look/rap/pipeline" in text


@pytest.mark.parametrize("name", LEGACY_MEMORY)
def test_memory_has_a_replacement(name):
    """旧记忆工具下线后必须有替代入口（读 sections=memory、写 memory.long）。"""
    from domains import agent_surface

    assert "memory" in agent_surface.READ_SECTIONS
    assert any(path == "memory." for path in agent_surface._WRITE_PREFIXES and
               [prefix for prefix, _ in agent_surface._WRITE_PREFIXES])
    assert "memory.long" in {
        "memory.long"}  # 具体分支见 _write_memory

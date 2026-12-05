"""Minimal read-only plugin contribution: one pure-data tool.

No device, API, network, filesystem write or third-party dependency.  The
toolset is default-off; selection still requires the unified extension profile
and the data-only ``demo.readonly/manifest.json`` shipped next to this package.
"""
from __future__ import annotations

TOOLSET_ID = "demo.readonly"
VERSION = "1.0.0"
TOOL_NAME = "toolset_demo_readonly_describe"


def _describe(arguments: dict) -> dict:
    return {
        "ok": True,
        "kind": "mcp-toolset",
        "toolset": TOOLSET_ID,
        "version": VERSION,
        "read_only": True,
        "source": "plugin-contribution",
        "capabilities": ["describe"],
        "note": (
            "插件包内随包静态贡献的只读样板；不持有设备句柄、写 API、"
            "租约或 actor。"),
    }


def descriptors(mcp_toolsets):
    """Return this module's descriptor using the host's public types."""
    return (
        mcp_toolsets.ToolsetDescriptor(
            id=TOOLSET_ID,
            version=VERSION,
            protocol=mcp_toolsets.PROTOCOL,
            enabled=False,
            source="plugin-contribution",
            tools=(
                mcp_toolsets.ToolSpec(
                    name=TOOL_NAME,
                    description=(
                        "插件包静态贡献的只读示范工具集：返回自身元数据。"
                        "无参数、无设备/API/写/外部依赖；仅在统一扩展 profile "
                        "显式选择 demo.readonly 时出现。"),
                    inputSchema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                    handler=_describe,
                ),
            ),
        ),
    )

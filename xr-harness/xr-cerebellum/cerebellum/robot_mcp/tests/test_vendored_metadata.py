"""Platform source checkouts do not require package installation metadata."""
import asyncio
import importlib.metadata
import json

from robot_toolset_mcp.trajectory import Trajectory, TracedMCP


def test_tool_catalog_works_without_distribution_metadata(tmp_path, monkeypatch):
    def missing(_name):
        raise importlib.metadata.PackageNotFoundError('robot-toolset-mcp')
    monkeypatch.setattr(importlib.metadata, 'version', missing)
    trajectory = Trajectory(tmp_path, {}, {})
    mcp = TracedMCP('vendored-test', trajectory=trajectory)

    @mcp.tool()
    def inspect() -> str:
        return 'ready'

    assert [tool.name for tool in asyncio.run(mcp.list_tools())] == ['inspect']
    manifest = json.loads((trajectory.root / mcp._manifest['path']).read_text())
    assert manifest['package_version'] == '0.3.0+vendored'

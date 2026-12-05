"""Lazy entry to the vendored Robot MCP integration; no device SDK imports."""
from pathlib import Path
import sys


def bridge():
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.append(root)
    from robot_mcp import platform_bridge
    return platform_bridge

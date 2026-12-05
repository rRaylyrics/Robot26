"""MCP adapter for the lightweight robot_toolset clients."""

from .config import McpConfig, load_config

__version__ = "0.2.0"

__all__ = ["McpConfig", "load_config", "__version__"]

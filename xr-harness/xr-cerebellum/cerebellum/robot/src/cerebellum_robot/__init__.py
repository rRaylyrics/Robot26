"""MCP adapter for the cerebellum robot toolset clients."""

from .config import McpConfig, load_config

__version__ = "0.1.0"

__all__ = ["McpConfig", "load_config", "__version__"]

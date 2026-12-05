"""Trusted static MCP toolset contributions shipped with the plugin package.

The host provider (``platform/mcp_toolsets.py``) imports exactly this package
and calls :func:`load_descriptors` with its own module object, so every
descriptor is built from the host's ``ToolsetDescriptor``/``ToolSpec`` types.
Adding a toolset is a package-local change: add a module under ``_contrib/``,
add one fixed loader function for it to that package's explicit ``LOADERS``
tuple, and add the data-only manifest directory next to this file.  Each loader
imports its own module inside the function, so one broken import cannot hide
its healthy siblings.  No platform branch, manifest field or dynamic import
selects code.
"""
from __future__ import annotations

from ._contrib import load_descriptors

__all__ = ["load_descriptors"]

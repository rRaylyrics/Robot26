# -*- coding: utf-8 -*-
"""Built-in watcher providers.

Agent/none are real catalog entries whose target returns ``None``: the host
records the selected scheme and run runtime, but starts no judge child.
"""
from __future__ import annotations

from ..context import WatcherLaunchContext
from . import automatic, human


def no_process(ctx: WatcherLaunchContext) -> None:
    """Agent/passive modes deliberately own no platform judge process."""
    del ctx
    return None


BUILTIN_WATCHER_PROVIDERS = {
    "link": automatic.build,
    "human": human.build,
    "rules": automatic.build,
    "agent": no_process,
    "none": no_process,
}

__all__ = ["BUILTIN_WATCHER_PROVIDERS"]

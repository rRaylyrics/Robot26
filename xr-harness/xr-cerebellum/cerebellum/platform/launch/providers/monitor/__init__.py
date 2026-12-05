# -*- coding: utf-8 -*-
"""Built-in monitor providers (independent observation child)."""
from __future__ import annotations

from . import mid_term


def no_process(ctx) -> None:
    """Monitor disabled: no observation child is started."""
    del ctx
    return None


BUILTIN_MONITOR_PROVIDERS = {
    "none": no_process,
    "mid_term": mid_term.build,
}

__all__ = ["BUILTIN_MONITOR_PROVIDERS"]

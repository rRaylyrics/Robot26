"""host_watchdog 插件包：宿主看门狗的观察面（只读，容器外 systemd 单元）。"""

from .plugin import (  # noqa: F401
    DEFAULT_STATE_DIR,
    HostWatchdogPlugin,
    crash_summary,
    create,
    latest_incident,
    latest_sample,
    list_freezes,
)

__all__ = [
    "DEFAULT_STATE_DIR",
    "HostWatchdogPlugin",
    "crash_summary",
    "create",
    "latest_incident",
    "latest_sample",
    "list_freezes",
]

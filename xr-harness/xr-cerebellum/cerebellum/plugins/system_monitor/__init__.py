"""system_monitor 插件包。入口见 plugin.py 的 create()。"""

from .plugin import (  # noqa: F401
    SOURCE,
    STALE_AFTER_S,
    TOPIC_PROCESS,
    TOPIC_REPORT,
    TOPIC_STORAGE,
    SystemMonitorPlugin,
    create,
    normalize_process_load,
    normalize_storage,
    normalize_system_report,
    read_mem_total_mb,
)

__all__ = [
    "SOURCE",
    "STALE_AFTER_S",
    "TOPIC_PROCESS",
    "TOPIC_REPORT",
    "TOPIC_STORAGE",
    "SystemMonitorPlugin",
    "create",
    "normalize_process_load",
    "normalize_storage",
    "normalize_system_report",
    "read_mem_total_mb",
]

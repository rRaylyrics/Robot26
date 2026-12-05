"""host_monitor 插件入口：把 XR Harness 自带的监视器包成插件。

为什么以我们自己为主
--------------------
真机实测（2026-09-15）：厂商 @@system_monitor@@ 只稳定发出
CPU / 温度 / 内存三个量；磁盘、网络、频率、连接数在该 pin 上为空，Top 进程的
python typesupport 还没导出。而 2026-09-15 那次「整机卡死 + 浏览器闪退」复盘
靠的是 **PSI（mem_full 72.9%）/ swap / commit / finalize 风暴 / 宿主守护** ——
这些厂商方案没有。所以监视器以本插件为主，厂商方案降为可选对账
（@@plugins/system_monitor@@，@@enabled: false@@）。

零厂商依赖
----------
只用标准库 + @@/proc@@ + @@/sys@@：不连 ROS2、不依赖 desktop-* 容器 ——
「只部署一个 XR Harness」就能跑。
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

log = logging.getLogger("xr.plugins.host_monitor")

_CERE_ROOT = Path(__file__).resolve().parents[2]
if str(_CERE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CERE_ROOT))

from plugins.host_monitor import collector  # noqa: E402

_STALE_AFTER_S = 5.0

_SNAP_KEYS = (
    "t_ms", "load1", "load5", "load15", "cpu_busy", "cores",
    "mem_used_pct", "mem_available_mb", "mem_total_mb", "swap_used_pct",
    "commit_pct", "disk_free_pct", "finalize", "psi", "bottleneck",
    "browser_present", "disk_io", "network_io", "cpu_freq_mhz",
    "thermal_throttle", "nvme", "tcp_connections", "udp_connections",
    "run_busy", "task_id", "takeover_phase", "teleop_active", "finalize_active",
)


class HostMonitorPlugin:
    """插件生命周期 -> collector.SystemMonitor 生命周期。"""

    name = "host_monitor"

    def __init__(self, manifest=None) -> None:
        self.manifest = manifest
        # 本插件被启用的时刻：用来区分「还没有新样本」与「真超期」——
        # collector 启动时会先把盘上历史样本读进环形缓冲（_load_history），
        # 若直接拿 latest() 判新鲜度，启动瞬间会拿旧样本误报 stale。
        self._started_ms: float | None = None
        runtime = getattr(manifest, "runtime", None) or {}
        self._runtime = dict(runtime) if isinstance(runtime, dict) else {}
        ctx: dict = {}
        try:
            import plugins as _plugins
            ctx = _plugins.context("host_monitor")
        except Exception:  # noqa: BLE001 - 脱离装载器独立构造时没有上下文
            ctx = {}
        self._monitor = collector.SystemMonitor(
            probe=ctx.get("probe"),
            sample_hz=self._runtime.get("sample_hz"),
            window_s=self._runtime.get("window_s"),
            top_n=self._runtime.get("top_n"),
            storage_dir=self._runtime.get("storage_dir"),
            thresholds=self._runtime.get("thresholds"),
        )

    @property
    def monitor(self) -> collector.SystemMonitor:
        """平台复用点：server 直接拿它做 /system/monitor/* 后端。"""
        return self._monitor

    # ── 插件生命周期 ──

    def start(self) -> bool:
        self._started_ms = time.time() * 1000.0
        self._monitor.start()
        return True

    def stop(self) -> None:
        self._monitor.stop()

    def health(self) -> dict:
        latest = self._monitor.latest()
        if not latest:
            return {"status": "starting", "detail": "等首帧", "age_s": None}
        t_ms = latest.get("t_ms") or 0
        if self._started_ms is not None and t_ms < self._started_ms:
            # 盘上历史样本，不是本次启用的新帧——别把「还没采」报成 stale。
            return {"status": "starting", "detail": "等首帧（忽略历史样本）",
                    "age_s": None}
        age = time.time() - t_ms / 1000.0
        if age > _STALE_AFTER_S:
            return {"status": "stale", "detail": "采样超期 %.1fs" % age,
                    "age_s": round(age, 2)}
        return {"status": "running", "detail": "1Hz 自采（零厂商依赖）",
                "age_s": round(age, 2)}

    def snapshot(self) -> dict:
        state = self.health()
        latest = self._monitor.latest() or {}
        return {
            "name": self.name,
            "status": state["status"],
            "detail": state["detail"],
            "age_s": state["age_s"],
            "channels": list(getattr(self.manifest, "channels", ()) or ()),
            "storage_dir": getattr(self._monitor, "_storage_dir", None) or None,
            "thresholds": dict(getattr(self._monitor, "_thresholds", {})),
            "latest": {k: latest.get(k) for k in _SNAP_KEYS},
        }


def create(manifest=None) -> HostMonitorPlugin:
    """插件入口（plugin.yaml entry: plugin:create）。"""
    return HostMonitorPlugin(manifest)

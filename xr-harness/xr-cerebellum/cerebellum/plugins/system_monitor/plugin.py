"""厂商 system_monitor 消费插件（监控 A 档）。

定位
----
系统指标的**采集只由厂商 ROS2 节点**完成，它发布 @@/system_monitor/system_report@@、
@@/system_monitor/process_load@@、@@/system_monitor/storage_capacity@@。
本插件**不重写采集器**，只做两件事：

1. 订阅上述厂商话题；
2. 把厂商消息翻译成平台规范通道快照
   （@@telemetry.host@@ / @@telemetry.host.process@@ / @@telemetry.host.storage@@）。

单一写者不变：厂商节点仍是这些指标的唯一写者，本插件是只读消费者。

可用性纪律
----------
rclpy / protocol.msg 缺失、话题不通、消息超期，一律降级为
@@health().status = unavailable|degraded|stale@@，只写日志——
绝不抛异常、绝不影响控制面、绝不写厂商话题。
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("xr.plugins.system_monitor")

# 话题来源（M3 2026-09-17）：三条遥测话题**不再写死在本插件**，改由通道层从机器
# 档案解析（`bindings/vendor_telemetry.py`）。插件目录虽被门禁视作"允许放厂商名"
# 的位置，但写死意味着换机器要改插件代码——而规范里这三条通道早就登记了，接上即可。
# 解析不出来时退回内置默认表（在 bindings 那一层）并打印警告。
_CEREBELLUM_ROOT = str(Path(__file__).resolve().parents[2])
if _CEREBELLUM_ROOT not in sys.path:
    sys.path.insert(0, _CEREBELLUM_ROOT)
try:
    from bindings import vendor_telemetry as _vendor_telemetry
    _TELEMETRY_TOPICS = _vendor_telemetry.telemetry_topics()
except Exception as _exc:  # noqa: BLE001 - 插件不许因通道层缺失就 import 失败
    print(f"[channel-layer] 遥测族不可用（{type(_exc).__name__}: {_exc}）",
          file=sys.stderr, flush=True)
    _TELEMETRY_TOPICS = {}

TOPIC_REPORT = _TELEMETRY_TOPICS.get("host", "")
TOPIC_PROCESS = _TELEMETRY_TOPICS.get("process", "")
TOPIC_STORAGE = _TELEMETRY_TOPICS.get("storage", "")

STALE_AFTER_S = 5.0
SOURCE = "vendor:system_monitor"

_MEM_TOTAL_LOCK = threading.Lock()
_MEM_TOTAL_MB: float | None = None


def read_mem_total_mb(path: str = "/proc/meminfo") -> float | None:
    """MemTotal 是静态量：进程内一次读取并缓存。

    只做单位换算（厂商 SystemReport 只发「已用 MB」，没有总量与百分比），
    不是另起一套采集。
    """
    global _MEM_TOTAL_MB
    with _MEM_TOTAL_LOCK:
        if _MEM_TOTAL_MB is not None:
            return _MEM_TOTAL_MB
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        _MEM_TOTAL_MB = float(line.split()[1]) / 1024.0
                        break
        except (OSError, ValueError, IndexError):
            return None
        return _MEM_TOTAL_MB


def _num(value: Any, default: float | None = None) -> float | None:
    """厂商字段 -> float|None（坏值不抛，退化成 default）。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out:  # NaN
        return default
    return out


def _int(value: Any, default: int = 0) -> int:
    out = _num(value, None)
    return default if out is None else int(out)


def _text(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def normalize_system_report(msg: Any, *, t_ms: float | None = None,
                            mem_total_mb: float | None = None) -> dict:
    """SystemReport -> telemetry.host 快照。纯函数，测试无需 rclpy。"""
    used_mb = _num(getattr(msg, "memory_usage_mb", None))
    total = mem_total_mb if mem_total_mb is not None else read_mem_total_mb()
    used_pct = None
    if used_mb is not None and total:
        used_pct = round(used_mb / total * 100.0, 1)
    freqs = []
    for item in (getattr(msg, "cpu_freq_mhz", None) or []):
        value = _num(item)
        if value is not None:
            freqs.append(round(value, 1))
    disk_io = []
    for dev in (getattr(msg, "disk_io", None) or []):
        disk_io.append({
            "device": _text(getattr(dev, "device", "")),
            "read_bps": _num(getattr(dev, "read_bytes_per_sec", None)),
            "write_bps": _num(getattr(dev, "write_bytes_per_sec", None)),
            "util_pct": _num(getattr(dev, "io_util_percent", None)),
        })
    network_io = []
    for nic in (getattr(msg, "network_io", None) or []):
        network_io.append({
            "interface": _text(getattr(nic, "interface", "")),
            "rx_bps": _num(getattr(nic, "rx_bytes_per_sec", None)),
            "tx_bps": _num(getattr(nic, "tx_bytes_per_sec", None)),
            "rx_dropped": _int(getattr(nic, "rx_dropped", 0)),
            "tx_dropped": _int(getattr(nic, "tx_dropped", 0)),
            "rx_errors": _int(getattr(nic, "rx_errors", 0)),
            "tx_errors": _int(getattr(nic, "tx_errors", 0)),
        })
    return {
        "t_ms": int(t_ms if t_ms is not None else time.time() * 1000),
        "source": SOURCE,
        "cpu_load_pct": _num(getattr(msg, "cpu_load_percent", None)),
        "gpu_load_pct": _num(getattr(msg, "gpu_load_percent", None)),
        "mem_used_mb": None if used_mb is None else int(used_mb),
        "mem_total_mb": None if not total else round(total, 1),
        "mem_used_pct": used_pct,
        "core_temp_c": _num(getattr(msg, "core_temp_celsius", None)),
        "cpu_freq_mhz": freqs,
        "disk_io": disk_io,
        "network_io": network_io,
        "tcp_connections": _int(getattr(msg, "tcp_connection_count", 0)),
        "udp_connections": _int(getattr(msg, "udp_connection_count", 0)),
    }


def _normalize_proc_rows(rows: Any) -> list:
    out = []
    for proc in (rows or []):
        out.append({
            "pid": _int(getattr(proc, "pid", 0)),
            "cmdline": _text(getattr(proc, "cmdline", ""))[:160],
            "cpu_pct": _num(getattr(proc, "cpu_percent", None)),
            "mem_pct": _num(getattr(proc, "memory_percent", None)),
            "rss_mb": _int(getattr(proc, "memory_rss_mb", 0)),
        })
    return out


def normalize_process_load(msg: Any, *, t_ms: float | None = None) -> dict:
    """ProcessLoad -> telemetry.host.process 快照。"""
    return {
        "t_ms": int(t_ms if t_ms is not None else time.time() * 1000),
        "source": SOURCE,
        "top_cpu": _normalize_proc_rows(getattr(msg, "top_cpu_processes", None)),
        "top_memory": _normalize_proc_rows(getattr(msg, "top_memory_processes", None)),
    }


def normalize_storage(msg: Any, *, t_ms: float | None = None) -> dict:
    """StorageCapacity -> telemetry.host.storage 的单挂载点快照。"""
    return {
        "t_ms": int(t_ms if t_ms is not None else time.time() * 1000),
        "source": SOURCE,
        "path": _text(getattr(msg, "path", "")),
        "total_gib": _num(getattr(msg, "total_gib", None)),
        "used_gib": _num(getattr(msg, "used_gib", None)),
        "free_gib": _num(getattr(msg, "free_gib", None)),
    }


class SystemMonitorPlugin:
    """订阅厂商 system_monitor 三个话题，维护最新规范快照。"""

    name = "system_monitor"

    def __init__(self, manifest: Any = None, *,
                 stale_after_s: float = STALE_AFTER_S,
                 node_name: str = "cerebellum_system_monitor") -> None:
        self.manifest = manifest
        self.stale_after_s = float(stale_after_s)
        self.node_name = node_name
        self._lock = threading.RLock()
        self._report: dict | None = None
        self._report_ms: float = 0.0
        self._process: dict | None = None
        self._process_ms: float = 0.0
        self._storage: dict = {}
        self._storage_ms: float = 0.0
        self._missing: list = []
        self._status = "init"
        self._detail = "尚未启动"
        self._rclpy: Any = None
        self._executor: Any = None
        self._node: Any = None
        self._thread: Any = None
        self._owns_context = False

    # ── 摄取（订阅回调与测试注入共用同一入口）──

    def ingest_report(self, msg: Any, *, t_ms: float | None = None) -> dict:
        payload = normalize_system_report(msg, t_ms=t_ms)
        with self._lock:
            self._report = payload
            self._report_ms = payload["t_ms"] / 1000.0
        return payload

    def ingest_process(self, msg: Any, *, t_ms: float | None = None) -> dict:
        payload = normalize_process_load(msg, t_ms=t_ms)
        with self._lock:
            self._process = payload
            self._process_ms = payload["t_ms"] / 1000.0
        return payload

    def ingest_storage(self, msg: Any, *, t_ms: float | None = None) -> dict:
        payload = normalize_storage(msg, t_ms=t_ms)
        with self._lock:
            self._storage[payload["path"] or "?"] = payload
            self._storage_ms = payload["t_ms"] / 1000.0
        return payload

    # ── 生命周期 ──

    def start(self) -> bool:
        if not TOPIC_REPORT:
            # 最前置的检查：本机档案没有遥测话题（或不是 ROS2 话题）⇒ 明说"本机没有
            # 厂商监控节点"，不去订一个空话题（rclpy 会报错，或被误读成"运行中"）。
            # 放在 rclpy 之前：没有可订的东西时，"缺 rclpy"是次要原因，会误导排查。
            self._set("unavailable",
                      "本机没有遥测话题绑定（telemetry.host.*）")
            log.info("system_monitor 插件跳过：本机没有遥测话题绑定")
            return False
        try:
            import rclpy
            from rclpy.executors import SingleThreadedExecutor
        except Exception as exc:  # noqa: BLE001
            self._set("unavailable", "rclpy 不可用: %s: %s" % (type(exc).__name__, exc))
            log.info("system_monitor 插件不可用（rclpy）: %s", exc)
            return False
        try:
            report_type, storage_type, process_type = self._import_types()
        except Exception as exc:  # noqa: BLE001
            self._set("unavailable",
                      "protocol.msg 不可用: %s: %s" % (type(exc).__name__, exc))
            log.info("system_monitor 插件不可用（protocol.msg）: %s", exc)
            return False
        self._owns_context = not rclpy.ok()
        try:
            if self._owns_context:
                rclpy.init(args=None)
            node = rclpy.create_node(self.node_name)
            node.create_subscription(report_type, TOPIC_REPORT, self.ingest_report, 10)
            if TOPIC_STORAGE:
                node.create_subscription(storage_type, TOPIC_STORAGE,
                                         self.ingest_storage, 10)
            if process_type is not None and TOPIC_PROCESS:
                node.create_subscription(process_type, TOPIC_PROCESS,
                                         self.ingest_process, 10)
            executor = SingleThreadedExecutor()
            executor.add_node(node)
            thread = threading.Thread(target=executor.spin,
                                      name="system_monitor-plugin", daemon=True)
            thread.start()
        except Exception as exc:  # noqa: BLE001
            self._set("error", "订阅失败: %s: %s" % (type(exc).__name__, exc))
            log.warning("system_monitor 插件启动失败: %s", exc)
            return False
        self._rclpy, self._executor, self._node, self._thread = (
            rclpy, executor, node, thread)
        detail = "订阅 %s" % TOPIC_REPORT
        if self._missing:
            detail += "；缺 typesupport: %s" % ",".join(self._missing)
        self._set("degraded" if self._missing else "running", detail)
        log.info("system_monitor 插件已启动: %s", detail)
        return True

    def _import_types(self):
        from protocol.msg import SystemReport, StorageCapacity
        process_type = None
        try:
            from protocol.msg import ProcessLoad
            process_type = ProcessLoad
        except Exception:  # noqa: BLE001
            # desktop runtime 的 python typesupport 未必导出 ProcessLoad（C++ 侧有，
            # 话题 /system_monitor/process_load 在跑）。少一条订阅不算失败。
            self._missing.append("ProcessLoad")
        return SystemReport, StorageCapacity, process_type

    def stop(self) -> None:
        executor, node, rclpy = self._executor, self._node, self._rclpy
        thread = self._thread
        if executor is not None:
            try:
                executor.shutdown()
            except Exception:  # noqa: BLE001
                pass
        # 先等 spin 线程真的退出再 destroy_node：否则 rclpy 会在解释器退出时
        # "terminate called without an active exception"（真机探针实测）。
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        if node is not None:
            try:
                node.destroy_node()
            except Exception:  # noqa: BLE001
                pass
        if rclpy is not None and getattr(self, "_owns_context", False):
            try:
                rclpy.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._set("stopped", "已停止")

    # ── 读出口 ──

    def channel_liveness(self) -> dict:
        """逐子通道的"有没有收到过数据"（真机实测：厂商节点只发 report，
        process_load / storage_capacity 两条**在图上不存在**——只报一个总的
        "running" 会把两路死通道藏起来）。"""
        with self._lock:
            return {
                "host": {"topic": TOPIC_REPORT,
                         "subscribed": bool(TOPIC_REPORT),
                         "seen": self._report is not None},
                "process": {"topic": TOPIC_PROCESS,
                            "subscribed": bool(TOPIC_REPORT and TOPIC_PROCESS),
                            "seen": self._process is not None},
                "storage": {"topic": TOPIC_STORAGE,
                            "subscribed": bool(TOPIC_REPORT and TOPIC_STORAGE),
                            "seen": bool(self._storage)},
            }

    def health(self) -> dict:
        with self._lock:
            report = self._report
            report_ms = self._report_ms
            status = self._status
            detail = self._detail
        liveness = self.channel_liveness()
        silent = [name for name, row in liveness.items()
                  if row["subscribed"] and not row["seen"]]
        if status == "running" and silent:
            names = ", ".join(sorted(silent))
            detail = "%s；未收到数据: %s" % (detail, names)
        if status in ("init", "unavailable", "error", "stopped"):
            return {"status": status, "detail": detail, "age_s": None,
                    "channels": liveness, "silent_channels": silent}
        if report is None:
            return {"status": "starting", "detail": "已订阅，等首帧", "age_s": None,
                    "channels": liveness, "silent_channels": silent}
        age = time.time() - report_ms if report_ms else None
        if age is not None and age > self.stale_after_s:
            return {"status": "stale",
                    "detail": "SystemReport 超期 %.1fs" % age,
                    "age_s": round(age, 2),
                    "channels": liveness, "silent_channels": silent}
        return {"status": status, "detail": detail,
                "age_s": None if age is None else round(age, 2),
                "channels": liveness, "silent_channels": silent}

    def snapshot(self) -> dict:
        state = self.health()
        with self._lock:
            return {
                "name": self.name,
                "status": state["status"],
                "detail": state["detail"],
                "age_s": state["age_s"],
                # `channels` 是清单里声明的规范通道（既有语义，别动）；
                # 逐话题的存活情况放 `liveness`（2026-09-17 真机实测新增）。
                "channels": list(getattr(self.manifest, "channels", ()) or ()),
                "liveness": state.get("channels"),
                "silent_channels": state.get("silent_channels"),
                "report": self._report,
                "process": self._process,
                "storage": dict(self._storage),
            }

    # ── 内部 ──

    def _set(self, status: str, detail: str) -> None:
        with self._lock:
            self._status = status
            self._detail = detail


def create(manifest: Any = None) -> SystemMonitorPlugin:
    """插件入口（plugin.yaml entry: plugin:create）。"""
    runtime = getattr(manifest, "runtime", None) or {}
    stale = runtime.get("stale_after_s") if isinstance(runtime, dict) else None
    return SystemMonitorPlugin(
        manifest,
        stale_after_s=float(stale) if stale else STALE_AFTER_S)

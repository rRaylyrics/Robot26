"""补充探针：借鉴厂商 system_monitor 的思路，用纯 /proc + /sys 自己实现。

对照厂商 @@SystemReport@@ / @@ProcessLoad@@ 的字段，把其中我们原本没采、但采集
成本低且对排障有用的几项补上（厂商对应列是「借鉴来源」，不是依赖）：

| 本模块 | 厂商对应字段 | 来源 |
|---|---|---|
| disk_io[]：读写字节/秒 + 设备繁忙占比 | DiskIoInfo | /proc/diskstats 差分 |
| network_io[]：收/发速率 + 丢包/错误 | NetworkIoInfo | /proc/net/dev 差分 |
| tcp/udp 连接数 | tcp/udp_connection_count | /proc/net/{tcp,tcp6,udp,udp6} |
| cpu_freq_mhz[] | cpu_freq_mhz | /sys/.../cpufreq/scaling_cur_freq |
| thermal_throttle：核心/封装降频计数 | w_cpu_thermal_throttle_count_threshold | /sys/.../thermal_throttle/ |
| nvme[]：控制器型号 + 温度 | NvmeDiskHealthMonitor | /sys/class/nvme/nvme*/ |

设计纪律（与厂商不同、也是我们更全面的原因）：

* **零第三方依赖**：只用标准库 + /proc + /sys，不引 psutil、不连 ROS2、不依赖
  厂商容器 —— 「只部署 XR Harness」就能跑。
* **全 best-effort**：读不到就是空列表 / None，绝不抛；差分探针首帧只建基线。
* **厂商适配**：厂商节点仍在时，plugins/system_monitor 可以并行消费，两边字段
  同名同义（本模块的输出与厂商 SystemReport 规范化结果可直接对账）。
"""

from __future__ import annotations

import glob
import os
import time

# ── 阈值（借鉴厂商的 per-model 可配思路；这里的默认值等于 sysmon 原有硬编码）──

DEFAULT_THRESHOLDS = {
    "mem_available_mb": 1500.0,     # 可用内存告警线
    "swap_used_pct": 85.0,          # swap 占用告警线
    "finalize_storm": 3,            # 收尾 worker 并发告警线
    "disk_free_pct": 10.0,          # 根分区剩余告警线
    "thermal_throttle_delta": 1,    # 相邻采样降频计数增量告警线
}

_SECTOR_BYTES = 512

# /proc/diskstats 列下标（major minor name 之后）
_DISK_FIELDS = {
    "reads": 3,
    "sectors_read": 5,
    "ms_reading": 6,
    "writes": 7,
    "sectors_written": 9,
    "ms_writing": 10,
    "ios_in_progress": 11,
    "ms_doing_io": 12,
}


def is_physical_disk(name: str) -> bool:
    """只要整盘，不要分区 / loop / ram / dm。"""
    if name.startswith(("loop", "ram", "dm-", "sr", "zram", "fd")):
        return False
    if name.startswith("nvme"):
        return name.split("n")[-1].isdigit()
    if name.startswith(("sd", "vd", "xvd")):
        return name[-1:].isalpha()
    if name.startswith("mmcblk"):
        return name.split("mmcblk")[-1].isdigit()
    return False


def read_diskstats(path: str = "/proc/diskstats") -> dict:
    out: dict = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 14:
                    continue
                name = parts[2]
                if not is_physical_disk(name):
                    continue
                try:
                    out[name] = {key: int(parts[idx]) for key, idx in _DISK_FIELDS.items()}
                except (ValueError, IndexError):
                    continue
    except OSError:
        return {}
    return out


def read_netdev(path: str = "/proc/net/dev") -> dict:
    out: dict = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                name, rest = line.split(":", 1)
                fields = rest.split()
                if len(fields) < 16:
                    continue
                try:
                    out[name.strip()] = {
                        "rx_bytes": int(fields[0]),
                        "rx_packets": int(fields[1]),
                        "rx_errors": int(fields[2]),
                        "rx_dropped": int(fields[3]),
                        "tx_bytes": int(fields[8]),
                        "tx_packets": int(fields[9]),
                        "tx_errors": int(fields[10]),
                        "tx_dropped": int(fields[11]),
                    }
                except (ValueError, IndexError):
                    continue
    except OSError:
        return {}
    return out


def _count_proc_lines(*paths: str) -> int:
    total = 0
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                total += max(0, sum(1 for _ in fh) - 1)  # 减表头
        except OSError:
            continue
    return total


def read_connection_counts() -> dict:
    return {
        "tcp_connections": _count_proc_lines("/proc/net/tcp", "/proc/net/tcp6"),
        "udp_connections": _count_proc_lines("/proc/net/udp", "/proc/net/udp6"),
    }


def read_cpu_freq_mhz() -> list:
    freqs: list = []
    for path in sorted(glob.glob(
            "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                freqs.append(round(int(fh.read().strip()) / 1000.0, 1))
        except (OSError, ValueError):
            continue
    if freqs:
        return freqs
    try:  # 部分内核没有 cpufreq，退回 cpuinfo
        with open("/proc/cpuinfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("cpu MHz"):
                    freqs.append(round(float(line.split(":", 1)[1].strip()), 1))
    except (OSError, ValueError, IndexError):
        return []
    return freqs


def read_thermal_throttle() -> dict | None:
    core = 0
    package = 0
    found = False
    for path in glob.glob(
            "/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/*_throttle_count"):
        key = "package" if "package" in path else "core"
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = int(fh.read().strip())
        except (OSError, ValueError):
            continue
        found = True
        if key == "package":
            package += value
        else:
            core += value
    if not found:
        return None
    return {"core": core, "package": package, "total": core + package}


def read_nvme() -> list:
    out: list = []
    for ctrl_path in sorted(glob.glob("/sys/class/nvme/nvme[0-9]*")):
        name = os.path.basename(ctrl_path)
        model = ""
        try:
            with open(os.path.join(ctrl_path, "model"), "r", encoding="utf-8") as fh:
                model = fh.read().strip()
        except OSError:
            pass
        temp_c = None
        for pattern in (ctrl_path + "/hwmon*/temp1_input",
                        ctrl_path + "/device/hwmon*/temp1_input"):
            hits = sorted(glob.glob(pattern))
            if not hits:
                continue
            try:
                with open(hits[0], "r", encoding="utf-8") as fh:
                    temp_c = round(int(fh.read().strip()) / 1000.0, 1)
                break
            except (OSError, ValueError):
                continue
        out.append({"controller": name, "model": model, "temp_c": temp_c})
    return out


class IoProbes:
    """磁盘/网络差分探针：首帧只建基线，第二帧起出速率。"""

    def __init__(self) -> None:
        self._prev_t: float | None = None
        self._prev_disk: dict = {}
        self._prev_net: dict = {}

    def sample(self, now: float | None = None) -> dict:
        moment = time.monotonic() if now is None else float(now)
        disk = read_diskstats()
        net = read_netdev()
        dt = None if self._prev_t is None else moment - self._prev_t
        disk_io: list = []
        network_io: list = []
        if dt and dt > 0:
            for name, cur in disk.items():
                prev = self._prev_disk.get(name)
                if not prev:
                    continue
                d_read = (cur["sectors_read"] - prev["sectors_read"]) * _SECTOR_BYTES
                d_write = (cur["sectors_written"] - prev["sectors_written"]) * _SECTOR_BYTES
                d_busy_ms = cur["ms_doing_io"] - prev["ms_doing_io"]
                if d_read < 0 or d_write < 0 or d_busy_ms < 0:  # 计数器回绕/复位
                    continue
                disk_io.append({
                    "device": name,
                    "read_bps": round(d_read / dt, 1),
                    "write_bps": round(d_write / dt, 1),
                    "util_pct": round(min(100.0, d_busy_ms / (dt * 1000.0) * 100.0), 1),
                    "in_flight": cur["ios_in_progress"],
                })
            for name, cur in net.items():
                prev = self._prev_net.get(name)
                if not prev:
                    continue
                d_rx = cur["rx_bytes"] - prev["rx_bytes"]
                d_tx = cur["tx_bytes"] - prev["tx_bytes"]
                if d_rx < 0 or d_tx < 0:
                    continue
                network_io.append({
                    "interface": name,
                    "rx_bps": round(d_rx / dt, 1),
                    "tx_bps": round(d_tx / dt, 1),
                    "rx_dropped": max(0, cur["rx_dropped"] - prev["rx_dropped"]),
                    "tx_dropped": max(0, cur["tx_dropped"] - prev["tx_dropped"]),
                    "rx_errors": max(0, cur["rx_errors"] - prev["rx_errors"]),
                    "tx_errors": max(0, cur["tx_errors"] - prev["tx_errors"]),
                })
        self._prev_t = moment
        self._prev_disk = disk
        self._prev_net = net
        return {
            "disk_io": sorted(disk_io,
                              key=lambda d: d["read_bps"] + d["write_bps"],
                              reverse=True),
            "network_io": sorted(network_io,
                                 key=lambda n: n["rx_bps"] + n["tx_bps"],
                                 reverse=True),
            "cpu_freq_mhz": read_cpu_freq_mhz(),
            "thermal_throttle": read_thermal_throttle(),
            "nvme": read_nvme(),
            **read_connection_counts(),
        }

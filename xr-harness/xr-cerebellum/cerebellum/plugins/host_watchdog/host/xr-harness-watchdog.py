#!/usr/bin/env python3
"""xr-harness-watchdog —— 宿主侧 1Hz 体检与事故取证（容器外，systemd 常驻）。

为什么必须放在容器外（2026-09-15 生产站点 事故）：
- 平台自己的 sysmon / host_psi 跑在小脑容器里，PID 命名空间隔离后只看得到
  9 个容器进程（宿主 458 个），厂商控制环 / 浏览器 / 宿主持久化压力全看不见；
- 事故时容器被压死、systemd-journald 两次 SIGABRT，把证据一起带走了。宿主
  看门狗在容器外独立常驻，只读 /proc 与 /sys，把 1Hz 时间序列落到
  /var/log/xr-harness/，整机假死重启后仍能还原「什么时候开始卡、谁在吃内存/CPU、
  失联了多久」。

落盘形状（按天 JSONL，单段上限 256MB、超限切段续写；全部段落默认保留 7 天）：
    {"wall_ms":…, "iso":…, "seq":…, "load1":…, "load5":…, "load15":…,
     "mem":{MemTotal,MemAvailable,MemFree,SwapTotal,SwapFree,Committed_AS,
            CommitLimit,Dirty,Writeback} (kB),
     "psi":{cpu_some10, cpu_full10, io_some10, io_full10, mem_some10, mem_full10},
     "disk":{"/": {total_gb, free_gb, free_pct, inodes_free_pct}, "/home": {...}},
     "thermal":[{zone, type, temp_c}...],
     "procs_running":…, "procs_blocked":…, "ctxt":…,
     "finalize":{"count":…, "rss_mb":…, "orphans":…, "pids":[…]},
     "top_cpu":[{pid,ppid,comm,cmd,rss_kb,cpu_pct,state}...],
     "top_rss":[...]}

阈值命中时把最近 5 分钟环形窗 + dmesg 尾写进
/var/log/xr-harness/incident/incident-<iso>.json —— 整机假死前最后一段可读证据。
落盘限速：进场一份、持续中每 5 分钟补一份（IncidentGate），防止阈值边界抖动
刷爆磁盘；incident/ 目录与采样文件同享 7 天保留（每小时 sweep 一次兜底）。
启动时先和上一次心跳对账：若停机时间落在「上次心跳 → 本次开机」之间，写
incident/freeze-<iso>.json，直接给出“机器失联区间”。收 SIGTERM 礼貌停机
（计划内重启/关机）会在数据目录留 clean-stop 标记，不计失联。

零外部依赖（只用标准库），只读 /proc、/sys、statvfs——诊断设施绝不参与控制流，
任何一次读失败都只丢一个字段，绝不中断采样、绝不上抛。

CLI:
    xr-harness-watchdog.py [--root /var/log/xr-harness/watchdog] [--interval 1.0]
                      [--retention-days 7] [--max-bytes 268435456] [--once]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections import deque

DEFAULT_ROOT = "/var/log/xr-harness/watchdog"
DEFAULT_INCIDENT_DIR = "/var/log/xr-harness/incident"
DEFAULT_INTERVAL_S = 1.0
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
RING_SECONDS = 300
TOP_N = 20
_HEARTBEAT = b"xr-harness-watchdog"

# 事故判定阈值（内存/换页是 2026-09-15 现场的主凶：MemAvailable 218MB、swap 100%、
# psi_mem_full 72.9%）。任一命中即落 incident 快照。
MEM_AVAILABLE_MB = 1500.0
SWAP_USED_PCT = 85.0
PSI_MEM_FULL10 = 25.0
LOAD_MULT = 4.0
FINALIZE_COUNT = 3
DISK_FREE_PCT = 10.0

# 事故落盘限速与保留节奏（现场教训：MemAvailable 在阈值附近抖动时，纯边沿触发
# 可以每 ~2s 写一份几 MB 的事故包，反而把磁盘打满成为事故的一部分）。
INCIDENT_RECAP_S = 300.0   # 持续事故中补录间隔
INCIDENT_RESET_S = 30.0    # 连续健康多久算事故结束（新事故重新进场即录）
SWEEP_INTERVAL_S = 3600.0  # 循环内周期清理（开机一次不够——机器一跑就是几十天）

_CLK_TCK = float(getattr(os, "sysconf", lambda _: 100)("SC_CLK_TCK") or 100)


# ── 纯读取原语（全部 best-effort，读不到给默认值）─────────────────────────

def read_pressure(path: str) -> dict:
    """解析 /proc/pressure/<resource> → {some_avg10, full_avg10, …}。"""
    out: dict[str, float] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        for item in parts[1:]:
            key, sep, value = item.partition("=")
            if not sep:
                continue
            try:
                out[f"{kind}_{key}"] = float(value)
            except ValueError:
                continue
    return out


def read_meminfo(path: str = "/proc/meminfo") -> dict:
    """meminfo 里我们关心的字段（值统一为 kB）。"""
    wanted = ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree",
              "Committed_AS", "CommitLimit", "Dirty", "Writeback")
    out: dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key not in wanted:
                    continue
                try:
                    out[key] = int(rest.strip().split()[0])
                except (ValueError, IndexError):
                    continue
    except OSError:
        pass
    return out


def read_loadavg(path: str = "/proc/loadavg") -> tuple[float, float, float]:
    try:
        with open(path, encoding="ascii") as handle:
            parts = handle.read().split()
        return float(parts[0]), float(parts[1]), float(parts[2])
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0, 0.0


def read_proc_stat(path: str = "/proc/stat") -> dict:
    """只取整机计数器：procs_running / procs_blocked / process 行 ctxt+btime。"""
    out: dict[str, int] = {}
    try:
        with open(path, encoding="ascii") as handle:
            for line in handle:
                if line.startswith("procs_running"):
                    out["procs_running"] = int(line.split()[1])
                elif line.startswith("procs_blocked"):
                    out["procs_blocked"] = int(line.split()[1])
                elif line.startswith("ctxt"):
                    out["ctxt"] = int(line.split()[1])
                elif line.startswith("btime"):
                    out["btime"] = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return out


def read_uptime(path: str = "/proc/uptime") -> float:
    try:
        with open(path, encoding="ascii") as handle:
            return float(handle.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def read_disk(path: str) -> dict | None:
    try:
        stat = os.statvfs(path)
    except OSError:
        return None
    total = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    inodes_total = stat.f_files
    inodes_free = stat.f_ffree
    return {
        "total_gb": round(total / 1024 ** 3, 2),
        "free_gb": round(free / 1024 ** 3, 2),
        "free_pct": round(100.0 * free / total, 1) if total else None,
        "inodes_free_pct": (round(100.0 * inodes_free / inodes_total, 1)
                            if inodes_total else None),
    }


def read_thermal(root: str = "/sys/class/thermal") -> list[dict]:
    zones: list[dict] = []
    try:
        names = sorted(os.listdir(root),
                       key=lambda n: int(n[12:]) if n[12:].isdigit() else -1)
    except OSError:
        return zones
    for name in names:
        if not name.startswith("thermal_zone"):
            continue
        try:
            with open(os.path.join(root, name, "temp"), encoding="ascii") as h:
                temp = int(h.read().strip())
            with open(os.path.join(root, name, "type"), encoding="ascii") as h:
                zone_type = h.read().strip()
        except (OSError, ValueError):
            continue
        zones.append({"zone": name, "type": zone_type,
                      "temp_c": round(temp / 1000.0, 1)})
    return zones


def read_process(pid: int, want_cmd: bool = True) -> dict | None:
    """单个进程的读数；进程刚退出/无权限返回 None（不是错误）。"""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    close = raw.rfind(b")")
    if close < 0:
        return None
    comm = raw[raw.find(b"(") + 1:close].decode("utf-8", "replace")
    fields = raw[close + 2:].split()
    # man proc：state 在 comm 之后第 0 个字段，ppid 第 1，utime 第 11、stime 12。
    try:
        state = fields[0].decode("ascii", "replace")
        ppid = int(fields[1])
        ticks = float(fields[11]) + float(fields[12])
    except (IndexError, ValueError):
        return None
    cmd = ""
    if want_cmd:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                cmd = handle.read().replace(b"\x00", b" ").decode(
                    "utf-8", "replace").strip()
        except OSError:
            cmd = ""
    rss_kb = None
    peak_kb = None
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("VmHWM:"):
                    peak_kb = int(line.split()[1])
                if rss_kb is not None and peak_kb is not None:
                    break
    except (OSError, ValueError, IndexError):
        pass
    return {"pid": pid, "ppid": ppid, "comm": comm[:24], "cmd": cmd[:300],
            "state": state, "ticks": ticks, "rss_kb": rss_kb,
            "peak_rss_kb": peak_kb}


def iter_processes() -> dict[int, dict]:
    out: dict[int, dict] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        proc = read_process(int(entry))
        if proc is not None:
            out[int(entry)] = proc
    return out


def top_by_cpu(previous: dict[int, dict], current: dict[int, dict],
               elapsed_s: float, *, limit: int = TOP_N) -> list[dict]:
    """两次快照之间的 CPU%（单核 = 100%）；新进程首拍跳过。"""
    rows: list[dict] = []
    span = max(1e-3, float(elapsed_s))
    for pid, proc in current.items():
        prev = previous.get(pid)
        if prev is None:
            continue
        delta = proc["ticks"] - prev["ticks"]
        if delta <= 0:
            continue
        rows.append({"pid": pid, "ppid": proc["ppid"], "comm": proc["comm"],
                     "cmd": proc["cmd"], "state": proc["state"],
                     "rss_kb": proc.get("rss_kb"),
                     "cpu_pct": round(100.0 * delta / _CLK_TCK / span, 1)})
    rows.sort(key=lambda row: -row["cpu_pct"])
    return rows[:max(1, int(limit))]


def top_by_rss(current: dict[int, dict], *, limit: int = TOP_N) -> list[dict]:
    rows = [{"pid": pid, "ppid": p["ppid"], "comm": p["comm"], "cmd": p["cmd"],
             "state": p["state"], "rss_kb": p.get("rss_kb"),
             "peak_rss_kb": p.get("peak_rss_kb")}
            for pid, p in current.items() if p.get("rss_kb")]
    rows.sort(key=lambda row: -(row["rss_kb"] or 0))
    return rows[:max(1, int(limit))]


def finalize_section(current: dict[int, dict]) -> dict:
    """收尾编码进程专项读数：个数、总 RSS、孤儿数（ppid==1 且 cmdline 命中）。"""
    pids: list[int] = []
    rss_total = 0
    orphans = 0
    for pid, proc in current.items():
        if "record_finalize.py" not in (proc.get("cmd") or ""):
            continue
        pids.append(pid)
        rss_total += proc.get("rss_kb") or 0
        if proc.get("ppid") == 1:
            orphans += 1
    return {"count": len(pids), "rss_mb": round(rss_total / 1024.0, 1),
            "orphans": orphans, "pids": sorted(pids)}


def as_mb(value_kb) -> float | None:
    try:
        return round(float(value_kb) / 1024.0, 1)
    except (TypeError, ValueError):
        return None


def build_sample(previous: dict[int, dict] | None, elapsed_s: float,
                 *, seed: int) -> tuple[dict, dict[int, dict]]:
    """一拍采样（纯函数式：输入上一次进程表，输出样本 + 新进程表）。"""
    current = iter_processes()
    mem = read_meminfo()
    swap_total = mem.get("SwapTotal") or 0
    swap_free = mem.get("SwapFree") or 0
    load1, load5, load15 = read_loadavg()
    proc_stat = read_proc_stat()
    psi_cpu = read_pressure("/proc/pressure/cpu")
    psi_io = read_pressure("/proc/pressure/io")
    psi_mem = read_pressure("/proc/pressure/memory")
    sample = {
        "wall_ms": int(time.time() * 1000),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seq": seed,
        "load1": load1, "load5": load5, "load15": load15,
        "cores": os.cpu_count() or 1,
        "mem": {
            "MemTotal_mb": as_mb(mem.get("MemTotal")),
            "MemAvailable_mb": as_mb(mem.get("MemAvailable")),
            "MemFree_mb": as_mb(mem.get("MemFree")),
            "SwapTotal_mb": as_mb(swap_total),
            "SwapFree_mb": as_mb(swap_free),
            "swap_used_pct": (round(100.0 * (swap_total - swap_free)
                                    / swap_total, 1) if swap_total else 0.0),
            "Committed_AS_mb": as_mb(mem.get("Committed_AS")),
            "CommitLimit_mb": as_mb(mem.get("CommitLimit")),
            "Dirty_mb": as_mb(mem.get("Dirty")),
            "Writeback_mb": as_mb(mem.get("Writeback")),
        },
        "psi": {
            "cpu_some10": psi_cpu.get("some_avg10"),
            "cpu_full10": psi_cpu.get("full_avg10"),
            "io_some10": psi_io.get("some_avg10"),
            "io_full10": psi_io.get("full_avg10"),
            "mem_some10": psi_mem.get("some_avg10"),
            "mem_full10": psi_mem.get("full_avg10"),
        },
        "disk": {"/": read_disk("/"),
                 "/home": read_disk("/home") if os.path.isdir("/home") else None},
        "thermal": read_thermal(),
        "procs_running": proc_stat.get("procs_running"),
        "procs_blocked": proc_stat.get("procs_blocked"),
        "ctxt": proc_stat.get("ctxt"),
        "finalize": finalize_section(current),
        "top_cpu": top_by_cpu(previous or {}, current, elapsed_s),
        "top_rss": top_by_rss(current),
    }
    return sample, current


# ── 事故判定与落盘 ──────────────────────────────────────────────────────────

def pressure_hits(sample: dict) -> list[str]:
    """命中哪些阈值（空 = 正常）。"""
    hits: list[str] = []
    mem = sample.get("mem") or {}
    avail = mem.get("MemAvailable_mb")
    if avail is not None and avail < MEM_AVAILABLE_MB:
        hits.append(f"MemAvailable {avail:.0f}MB < {MEM_AVAILABLE_MB:.0f}MB")
    swap_pct = mem.get("swap_used_pct") or 0.0
    if swap_pct > SWAP_USED_PCT:
        hits.append(f"swap {swap_pct:.0f}% > {SWAP_USED_PCT:.0f}%")
    psi = sample.get("psi") or {}
    psi_mem = psi.get("mem_full10")
    if psi_mem is not None and psi_mem > PSI_MEM_FULL10:
        hits.append(f"PSI mem full {psi_mem:.1f}% > {PSI_MEM_FULL10:.0f}%")
    cores = sample.get("cores") or 1
    if (sample.get("load1") or 0.0) > LOAD_MULT * cores:
        hits.append(f"load1 {sample['load1']:.0f} > {LOAD_MULT:.0f}x{cores}")
    fin = (sample.get("finalize") or {}).get("count") or 0
    if fin > FINALIZE_COUNT:
        hits.append(f"finalize workers {fin} > {FINALIZE_COUNT}")
    for mount, disk in (sample.get("disk") or {}).items():
        if disk and disk.get("free_pct") is not None \
                and disk["free_pct"] < DISK_FREE_PCT:
            hits.append(f"disk {mount} free {disk['free_pct']:.0f}% "
                        f"< {DISK_FREE_PCT:.0f}%")
    return hits


class IncidentGate:
    """事故落盘限速：进场即录一份；持续中每 recap_s 补一份；连续 reset_s
    无命中才算事故结束（之后重新进场再录第一份）。

    没有它时纯边沿触发在阈值边界抖动下会 ~2s 一份几 MB 的事故包——取证设施
    自己把磁盘打满，成为它正在记录的那个事故的一部分。"""

    def __init__(self, recap_s: float = INCIDENT_RECAP_S,
                 reset_s: float = INCIDENT_RESET_S):
        self.recap_s = float(recap_s)
        self.reset_s = float(reset_s)
        self._last_hit_mono: float | None = None
        self._last_write_mono: float | None = None

    def should_write(self, has_hits: bool, now_mono: float) -> bool:
        if not has_hits:
            return False
        new_episode = (self._last_hit_mono is None
                       or now_mono - self._last_hit_mono > self.reset_s)
        self._last_hit_mono = now_mono
        if new_episode or self._last_write_mono is None:
            self._last_write_mono = now_mono
            return True
        if now_mono - self._last_write_mono >= self.recap_s:
            self._last_write_mono = now_mono
            return True
        return False


def day_path(root: str, day: str) -> str:
    return os.path.join(root, f"watchdog-{day}.jsonl")


def rotate_if_needed(path: str, max_bytes: int) -> None:
    """超过 max_bytes 就把当前段改名让位，另起新段续写。

    单段增长率实测 ~9.4KB/s（~810MB/天），一天要切 2-3 段；旧实现只有
    一个固定的 .1 代，每次切段都把上一段覆盖掉——恰恰把「什么时候开始卡」
    的那段证据销毁。现在切片名带时间戳，全部段落靠 sweep_old 按保留期兜底。"""
    if max_bytes <= 0:
        return
    try:
        if os.path.getsize(path) < max_bytes:
            return
    except OSError:
        return
    rotated = f"{path}.{time.strftime('%H%M%S')}"
    suffix = 1
    while os.path.exists(rotated):  # 同秒重复切段时别覆盖上一段
        suffix += 1
        rotated = f"{path}.{time.strftime('%H%M%S')}-{suffix}"
    try:
        os.replace(path, rotated)
    except OSError:
        pass


def sweep_old(root: str, retention_days: float, now: float | None = None,
              prefix: str | None = "watchdog-") -> int:
    """删除超过保留期的文件。prefix=None 表示整个目录（incident/ 用）。返回删除数。"""
    if retention_days <= 0:
        return 0
    now = time.time() if now is None else now
    cutoff = now - retention_days * 86400
    removed = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if prefix is not None and not name.startswith(prefix):
            continue
        path = os.path.join(root, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed


def sweep_all(root: str, incident_dir: str, retention_days: float) -> int:
    """采样目录 + 事故目录一起清理（incident 不限文件名：incident-*/freeze-*）。"""
    return (sweep_old(root, retention_days)
            + sweep_old(incident_dir, retention_days, prefix=None))


def read_last_sample(root: str) -> dict | None:
    """读上一次运行的最后一行（用于开机对账“机器失联区间”）。"""
    try:
        names = [n for n in os.listdir(root) if n.startswith("watchdog-")]
    except OSError:
        return None
    if not names:
        return None
    candidates = []
    for name in names:
        path = os.path.join(root, name)
        try:
            candidates.append((os.path.getmtime(path), path))
        except OSError:
            continue  # listdir 与 stat 之间被清理作业收走：跳过，绝不上抛
    candidates.sort(reverse=True)
    for _, path in candidates:
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 65536))
                tail = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _clean_stop_path(root: str) -> str:
    return os.path.join(root, ".clean-stop.json")


def read_clean_stop(root: str) -> float | None:
    """上次进程收 SIGTERM 礼貌停机的时刻（毫秒）。计划内重启/关机不算失联，
    读完即删——只对紧接着的这次开机生效。"""
    path = _clean_stop_path(root)
    value: float | None = None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        value = float(data.get("wall_ms"))
    except (OSError, ValueError, TypeError, AttributeError):
        value = None
    try:
        os.remove(path)
    except OSError:
        pass
    return value


def write_clean_stop(root: str, signum: int = 15) -> None:
    """把「本次是礼貌停机」标记写进数据目录。best-effort，绝不上抛。"""
    try:
        os.makedirs(root, exist_ok=True)
        with open(_clean_stop_path(root), "w", encoding="utf-8") as handle:
            json.dump({"wall_ms": int(time.time() * 1000), "signal": signum},
                      handle)
    except OSError:
        pass


def install_clean_stop_handler(root: str) -> None:
    """SIGTERM/SIGINT 时落 clean-stop 标记：让 detect_freeze 能把计划停机
    （systemd 停止/系统关机）和整机假死区分开。"""
    def _handler(signum, _frame):
        write_clean_stop(root, signum)
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _handler)


def detect_freeze(last: dict | None, boot_wall_ms: int,
                  now_ms: int, *, clean_stop_ms: float | None = None) -> dict | None:
    """上次心跳在本次开机之前且有空档 → 返回失联区间。

    clean_stop_ms：上次进程被礼貌停止的时刻——心跳≈停机时刻说明是计划内
    停机/重启（systemd 停服务也算），不是机器失联，不落 freeze 误报。"""
    if not last:
        return None
    last_ms = last.get("wall_ms")
    if not isinstance(last_ms, (int, float)):
        return None
    if last_ms >= boot_wall_ms:
        return None  # 上次心跳就在本次开机之后：只是看门狗重启，不是死机
    if clean_stop_ms is not None \
            and float(clean_stop_ms) >= float(last_ms) - 5_000:
        return None
    gap_s = (boot_wall_ms - float(last_ms)) / 1000.0
    if gap_s < 30.0:
        return None
    return {
        "kind": "machine_freeze_or_power_loss",
        "last_heartbeat_ms": int(last_ms),
        "last_heartbeat_iso": last.get("iso"),
        "boot_ms": boot_wall_ms,
        "gap_s": round(gap_s, 1),
        "note": "watchdog heartbeat stopped before this boot; the machine was "
                "unresponsive or powered off for the gap",
    }


def dmesg_tail(lines: int = 60) -> list[str]:
    """内核日志尾（读不到给空，绝不上抛）。

    2026-09-15 实测坑：不能用 open("/dev/kmsg") + deque 读——root 下 /dev/kmsg
    是流式的、永不 EOF，迭代会**永久阻塞**，采样线程命中一次事故阈值就再也不出
    下一拍（本机看门狗装完只写了 1 行就是这个原因）。改成带超时的 dmesg 子进程。"""
    try:
        out = subprocess.run(["dmesg", "-T"], capture_output=True, text=True,
                             timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return [row for row in (out.stdout or "").splitlines()[-max(1, lines):]]


def d_state_stacks(sample: dict) -> dict:
    """对样本里处于 D（不可中断 I/O）状态的进程读内核栈（root 可读）。"""
    stacks: dict[str, str] = {}
    for row in (sample.get("top_cpu") or []) + (sample.get("top_rss") or []):
        if row.get("state") != "D":
            continue
        pid = row.get("pid")
        if pid is None or str(pid) in stacks:
            continue
        try:
            with open(f"/proc/{pid}/stack", encoding="utf-8") as handle:
                stacks[str(pid)] = handle.read()[:2000]
        except OSError:
            continue
    return stacks


def _incident_stamp() -> str:
    # 毫秒后缀防止同一秒内复用文件名互相覆盖。
    return time.strftime("%Y%m%dT%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


def write_incident(incident_dir: str, ring, hits: list[str],
                   reason: str) -> str | None:
    try:
        os.makedirs(incident_dir, exist_ok=True)
        path = os.path.join(incident_dir, f"incident-{_incident_stamp()}.json")
        payload = {
            "kind": reason,
            "created_ms": int(time.time() * 1000),
            "hits": hits,
            "samples": list(ring),
            "dmesg_tail": dmesg_tail(),
            "d_state_stacks": d_state_stacks(ring[-1]) if ring else {},
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        return path
    except OSError:
        return None


def write_freeze(incident_dir: str, freeze: dict) -> str | None:
    try:
        os.makedirs(incident_dir, exist_ok=True)
        path = os.path.join(incident_dir, f"freeze-{_incident_stamp()}.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(freeze, handle, ensure_ascii=False, separators=(",", ":"))
        return path
    except OSError:
        return None


# ── 主循环 ──────────────────────────────────────────────────────────────────

def run(root: str, incident_dir: str, interval_s: float, retention_days: float,
        max_bytes: int, *, once: bool = False, max_samples: int | None = None,
        incident_recap_s: float = INCIDENT_RECAP_S,
        incident_reset_s: float = INCIDENT_RESET_S,
        sweep_interval_s: float = SWEEP_INTERVAL_S,
        signal_handlers: bool = True,
        log=print) -> int:
    os.makedirs(root, exist_ok=True)
    if signal_handlers:
        install_clean_stop_handler(root)
    last = read_last_sample(root)
    boot_wall_ms = int((time.time() - read_uptime()) * 1000)
    freeze = detect_freeze(last, boot_wall_ms, int(time.time() * 1000),
                           clean_stop_ms=read_clean_stop(root))
    if freeze:
        path = write_freeze(incident_dir, freeze)
        log(f"[watchdog] freeze gap detected: {freeze['gap_s']}s "
            f"(last heartbeat {freeze['last_heartbeat_iso']}) -> {path}")
    sweep_all(root, incident_dir, retention_days)

    previous = None
    last_mono = time.monotonic()
    last_sweep_mono = last_mono
    ring: deque = deque(maxlen=int(max(1, RING_SECONDS / max(0.05, interval_s))))
    gate = IncidentGate(incident_recap_s, incident_reset_s)
    seq = 0
    while True:
        time.sleep(interval_s)
        now_mono = time.monotonic()
        try:
            sample, current = build_sample(previous, now_mono - last_mono,
                                           seed=seq)
        except Exception as exc:  # noqa: BLE001 - 诊断设施绝不上抛
            log(f"[watchdog] sample failed: {type(exc).__name__}: {exc}")
            previous, last_mono = previous, now_mono
            continue
        previous, last_mono = current, now_mono
        ring.append(sample)
        seq += 1
        path = day_path(root, time.strftime("%Y%m%d"))
        rotate_if_needed(path, max_bytes)
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(sample, ensure_ascii=False,
                                        separators=(",", ":")) + "\n")
        except OSError:
            pass
        # 采样文件的 mtime 让“机器最后一次有反应”这件事在重启后仍可读。
        hits = pressure_hits(sample)
        if gate.should_write(bool(hits), now_mono):
            incident = write_incident(incident_dir, ring, hits, "pressure")
            log(f"[watchdog] pressure incident: {hits} -> {incident}")
        if now_mono - last_sweep_mono >= sweep_interval_s:
            removed = sweep_all(root, incident_dir, retention_days)
            if removed:
                log(f"[watchdog] periodic sweep removed {removed} expired files")
            last_sweep_mono = now_mono
        if once or (max_samples is not None and seq >= max_samples):
            return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--incident-dir", default=DEFAULT_INCIDENT_DIR)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--retention-days", type=float,
                        default=DEFAULT_RETENTION_DAYS)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--once", action="store_true",
                        help="采一拍就退出（体检/单测用）")
    args = parser.parse_args(argv)
    try:
        return run(args.root, args.incident_dir, max(0.05, args.interval),
                   args.retention_days, args.max_bytes, once=args.once)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

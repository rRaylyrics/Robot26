"""系统级性能监视：整机负载/进程归因 + 平台链路延迟代理指标的时间序列。

为什么需要它（2026-09-14 现场反馈）：平台用久了整机延迟；「做完平台跑过的任务，
连浏览器都关了还卡」「开着平台做新任务时卡，关浏览器缓解」「主从接管时主臂动了
很多、从臂慢半拍」。record_finalize 的五道让路防线（SCHED_IDLE/nice19/串行闸/让
路门/挂起兜底）已经压住「收尾编码抢 CPU」这个已知元凶，但「到底是谁在什么时刻吃了
CPU、链路延迟是哪段拉起来的」一直没有一眼可读的对账面——只能凭感觉猜。本模块把：

* 整机进程表（/proc 逐进程 CPU% + RSS，1Hz 两帧差分）
* 平台链路延迟代理读数（观测缓存 age_ms/last_capture_ms/hits/misses——obs 供不上
  时 agent/watch/接管轨迹全在挨饿；主从遥操的跟随质量首先塌在这条供给上）
* 平台活动 Surface（run busy / 接管阶段 / 遥操态 / 收尾子进程出现消失沿）

合成单一时间轴：内存环形缓冲（默认 6h@1Hz）+ jsonl 落盘（跨平台重启可回看历史），
页面点开任一时刻就能看到当时 top 进程与归因标签——「哪个时间点变卡、是什么原因」。

归因只标「已知大件」不下死定论：厂商控制环（teleoperation/x2robot_control/
databridge/recorder——常驻底载，本身没问题，卡的是总量）、控制台浏览器、平台自身、
motion 网关、收尾编码子进程、VLA/模型推理进程、其它。判定瓶颈的规则集中在一处
bottleneck_of()，是为了让现场反馈带着数据回来时能在这里直接补规则。

Linux 读 /proc，macOS 使用平台已有的 psutil 依赖。
采样线程沿用 observation_cache 的 daemon 起停约定；
所有对外读口（series/now）拿的是锁内快照的拷贝，采样线程永远不阻塞请求线程。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque

# 补充探针（磁盘/网络/频率/降频/NVMe + 阈值）——本插件自带实现，见 probes.py。
try:
    from . import probes as _probes
except ImportError:  # 直接按文件路径导入（无包上下文）时的兜底
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import probes as _probes  # type: ignore[no-redef]

# PSI（Pressure Stall Information）比 loadavg 更接近「线程真的被 CPU/IO/内存卡住」
# 的证据（host_psi 头注释的事故复盘）。解析函数复用现成的 host_psi，不重复造。
try:
    from host_psi import read_pressure as _read_psi
except ImportError:  # 独立拷贝/单测环境下缺模块时静默降级——PSI 缺席不是错误。
    def _read_psi(path="/proc/pressure/cpu"):  # type: ignore[override]
        return {}

# ── 采样/存储档位 ────────────────────────────────────────────────────────────
_SAMPLE_HZ = float(os.environ.get("CEREBELLUM_SYSMON_HZ", "1.0"))
# 内存窗：默认 6 小时 1Hz ≈ 21600 点 × ~400B ≈ 8MB——一次班次的排障窗口足够。
_WINDOW_S = float(os.environ.get("CEREBELLUM_SYSMON_WINDOW_S", str(6 * 3600)))
# 落盘：按天轮转 <dir>/sysmon-YYYYMMDD.jsonl（每批 30s flush 一次追加），
# 超过保留天数自动删除（2026-09-14 用户明确要求——常驻监测不停，得防「越存越大」）；
# 内存环形窗只保最近 6h（实时面板），老于内存窗的 series 查询自动到磁盘补读。
# 默认跟平台数据卷同根（容器挂载点是 /data/cerebellum——2026-09-14 实测误用
# 数据写进容器可写层：部署换容器即历史全失，"3 天保
# 留"形同虚设）。
def _default_storage_dir():
    configured = os.environ.get("CEREBELLUM_SYSMON_DIR")
    if configured is not None:
        return configured
    if sys.platform == "darwin":
        from data_sources.data_root import data_path
        return data_path("sysmon")
    return "/data/cerebellum/sysmon"

_DISK_FLUSH_S = float(os.environ.get("CEREBELLUM_SYSMON_FLUSH_S", "30"))
_RETENTION_DAYS = float(os.environ.get("CEREBELLUM_SYSMON_RETENTION_DAYS", "3"))
# 单文件自伤保护（同一天的异常暴涨——如 kworker 刷屏导致 top 行长串）：
# 超过上限当天文件截尾续写（历史部分照常按天清理）。
_DISK_MAX_BYTES = int(os.environ.get("CEREBELLUM_SYSMON_MAX_BYTES", str(64 * 1024 * 1024)))
_TOP_N = int(os.environ.get("CEREBELLUM_SYSMON_TOP_N", "5"))
# motion 进程的高频链路段（motion/metrics.py 周期落在共享卷；平台 sysmon 每
# 拍并读）。样本里只放裁剪版（RPC top 几行 + 链路量表全量），完整 RPC 明细
# 走 /system/monitor/rpc 现取——1Hz 全量落盘会把日文件吹到 ~260MB/天。
_MOTION_STATS_PATH = os.environ.get(
    "CEREBELLUM_MOTION_STATS_PATH", "/data/cerebellum/sysmon/motion-stats.json")


def _read_motion_stats(path: str | None = None) -> dict | None:
    """读 motion 侧指标段（None=尚未产出/读失败）。stale>5s 视作 motion 异常。"""
    target = path or _MOTION_STATS_PATH
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    updated = data.get("updated_ms")
    age_ms = time.time() * 1000 - updated if isinstance(updated, (int, float)) else None
    data["age_ms"] = round(age_ms, 1) if age_ms is not None else None
    data["stale"] = bool(age_ms is None or age_ms > 5000)
    return data


def _top_rpc_rows(rpc: dict | None, limit: int = 6) -> list[dict]:
    """RPC 明细 → 落盘裁剪行（按 rate 降序；每行 ~110B）。"""
    if not isinstance(rpc, dict):
        return []
    rows = [{"method": name, **{k: v for k, v in data.items() if k != "count"}}
            for name, data in rpc.items() if isinstance(data, dict)]
    rows.sort(key=lambda r: (r.get("rate_per_min") or 0.0), reverse=True)
    return rows[:limit]
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _read_loadavg() -> tuple[float, float, float]:
    try:
        with open("/proc/loadavg", "r", encoding="ascii") as handle:
            parts = handle.read().split()
        return float(parts[0]), float(parts[1]), float(parts[2])
    except (OSError, ValueError, IndexError):
        try:
            return os.getloadavg()
        except (AttributeError, OSError):
            return 0.0, 0.0, 0.0


def _read_mem_used_pct() -> float | None:
    try:
        values: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    values[key] = int(rest.strip().split()[0])
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", 0)
        if total <= 0:
            return None
        return round((total - available) / total * 100, 1)
    except (OSError, ValueError, IndexError):
        return None


def _read_meminfo_extended(path: str = "/proc/meminfo") -> dict:
    """2026-09-15 生产站点 事故后补的整机内存面：swap 用量、commit 比例、
    dirty/writeback。事故当天 swap 100%、kbcommit 273%、%idle 2.87%，而原采样
    只有 mem_used_pct 一个数，看不出内存已经到墙。全部 best-effort。"""
    wanted = ("MemAvailable", "MemFree", "SwapTotal", "SwapFree",
              "Committed_AS", "CommitLimit", "Dirty", "Writeback")
    values: dict[str, int] = {}
    try:
        with open(path, encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in wanted:
                    try:
                        values[key] = int(rest.strip().split()[0])
                    except (ValueError, IndexError):
                        continue
    except OSError:
        return {}
    out: dict = {}
    if "MemAvailable" in values:
        out["mem_available_mb"] = round(values["MemAvailable"] / 1024.0, 1)
    if "MemFree" in values:
        out["mem_free_mb"] = round(values["MemFree"] / 1024.0, 1)
    swap_total = values.get("SwapTotal") or 0
    swap_free = values.get("SwapFree") or 0
    if swap_total:
        out["swap_used_pct"] = round(
            100.0 * (swap_total - swap_free) / swap_total, 1)
    commit_limit = values.get("CommitLimit") or 0
    if commit_limit:
        out["commit_pct"] = round(
            100.0 * (values.get("Committed_AS") or 0) / commit_limit, 1)
    if "Dirty" in values:
        out["dirty_mb"] = round(values["Dirty"] / 1024.0, 1)
    if "Writeback" in values:
        out["writeback_mb"] = round(values["Writeback"] / 1024.0, 1)
    return out


def _disk_free_pct(path: str = "/") -> float | None:
    try:
        stat = os.statvfs(path)
    except OSError:
        return None
    total = stat.f_blocks * stat.f_frsize
    if not total:
        return None
    return round(100.0 * stat.f_bavail * stat.f_frsize / total, 1)


def _read_cpu_times() -> tuple[int, int] | None:
    """总 CPU 的 (busy_ticks, total_ticks)；读失败返回 None。"""
    try:
        with open("/proc/stat", "r", encoding="ascii") as handle:
            fields = handle.readline().split()
        # user nice system idle iowait irq softirq steal —— idle+iowait 视为闲。
        nums = [int(v) for v in fields[1:9]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return total - idle, total
    except (OSError, ValueError, IndexError):
        return None


def _sample_macos():
    """Use the existing psutil dependency where procfs is unavailable."""
    import psutil

    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    times = psutil.cpu_times()
    cpu = (sum(times) - times.idle, sum(times))
    memory = {
        "mem_used_pct": mem.percent,
        "mem_available_mb": round(mem.available / 1024**2, 1),
        "mem_total_mb": round(mem.total / 1024**2, 1),
        "swap_used_pct": swap.percent if swap.total else None,
    }
    return cpu, memory


def _macos_processes() -> dict[int, dict]:
    import psutil

    result = {}
    own_pid = os.getpid()
    fields = ("name", "ppid", "cpu_times", "memory_info")
    for process in psutil.process_iter(fields):
        item = process.info
        name = item["name"]
        cpu = item["cpu_times"]
        if not name or cpu is None:
            continue
        command = name
        worker_role = None
        if item["ppid"] == own_pid and name.lower().startswith("python"):
            try:
                args = process.cmdline()
                worker_role = _worker_role(args)
                if worker_role == "finalize":
                    command = "record_finalize.py"
            except (psutil.Error, OSError):
                pass
        memory = item["memory_info"]
        result[process.pid] = {
            "name": name, "cmd": command, "ppid": item["ppid"],
            "worker_role": worker_role,
            "ticks": (cpu.user + cpu.system) * _CLK_TCK,
            "rss_kb": memory.rss // 1024 if memory else 0,
            "cls": "platform" if process.pid == own_pid else classify_process(name, command),
        }
    return result


# ── 进程表与归因分类 ─────────────────────────────────────────────────────────

def classify_process(comm: str, cmdline: str) -> str:
    """进程 → 归因类别。只标「现场认得的大件」，不认得的归 other——类别集合是
    面向排障的、刻意短（前端图例与建议文案都是按这个集合写的）。"""
    name = (comm or "").lower()
    cmd = (cmdline or "").lower()
    if "record_finalize" in cmd:
        return "finalize"      # 收尾编码子进程（SCHED_IDLE —— 它的 CPU 是边角料）
    if "motion/server.py" in cmd:
        return "motion"
    if "platform/server.py" in cmd:
        return "platform"
    if any(tok in name for tok in ("teleoperation", "x2robot_control", "databridge",
                                   "recorder", "hal", "realtime_control",
                                   "component_conta", "mediamtx", "trace_vector")):
        return "vendor_ctrl"   # 厂商运行时底载（常驻 ~2-3 核，本身正常）
    if any(tok in name for tok in ("firefox", "chrome", "chromium", "isolated web",
                                   "web content", "plugin-container")):
        return "browser"       # 控制台浏览器（关掉浏览器后消失的那部分）
    if any(tok in cmd for tok in ("vllm", "vla", "asr", "inference", "llama",
                                  "sglang")) or name in ("pt_main_thread",):
        return "inference"     # 模型推理类进程
    if name.startswith("["):   # 内核线程
        return "kernel"
    return "other"


_CATEGORY_LABELS = {
    "finalize": "录制收尾编码（SCHED_IDLE 边角料）",
    "motion": "motion 网关（gRPC/ROS2）",
    "platform": "本平台（录制采样/HTTP/判定）",
    "vendor_ctrl": "厂商控制环（常驻底载）",
    "browser": "控制台浏览器",
    "inference": "模型推理",
    "kernel": "内核线程",
    "other": "其它进程",
}


def _process_row(process, *, name=None, category=None, command=None):
    return {
        "pid_name": name or process["name"], "cpu": process["cpu"],
        "rss_mb": round(process["rss_kb"] / 1024, 1),
        "cls": category or process["cls"],
        "cmd": (process["cmd"] if command is None else command)[:120],
    }


_WORKLOAD_ROLES = (
    "camera_decode", "shared_image", "preview_convert", "preview_encode", "media_transport",
    "observation", "rap_client", "recording", "finalize", "control", "watcher",
    "web", "monitoring", "host_sampler",
)
_WORKLOAD_WINDOW_S = 5.0


def _worker_role(args):
    entrypoints = {os.path.basename(arg) for arg in args[1:3]}
    if "record_finalize.py" in entrypoints:
        return "finalize"
    if entrypoints & {"motion_loop.py", "launch.motion_prewarm_child"}:
        return "control"
    if entrypoints & {"watcher.py", "human_watcher.py"}:
        return "watcher"
    return None


def _platform_owned(processes, root_pid):
    children = {}
    for pid, process in processes.items():
        children.setdefault(process.get("ppid"), []).append(pid)
    # Parents precede children so helper processes can inherit a worker's role.
    owned = {root_pid: None}
    pending = [root_pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in owned:
                owned[child] = None
                pending.append(child)
    return owned


def _platform_process_rows(processes, root_pid, limit, *, owned=None):
    if owned is None:
        owned = _platform_owned(processes, root_pid)
    measured = sorted(
        (pid for pid in owned if pid in processes and "cpu" in processes[pid]),
        key=lambda pid: processes[pid]["cpu"], reverse=True)
    return [_process_row(
        processes[pid],
        name="Cerebellum" if pid == root_pid else f'{processes[pid]["name"]} · {pid}',
        category="finalize" if processes[pid]["cls"] == "finalize" else "platform",
        command="record_finalize.py" if processes[pid]["cls"] == "finalize" else processes[pid]["name"],
    ) for pid in measured[:limit]]


def category_label(cat: str) -> str:
    return _CATEGORY_LABELS.get(cat, cat)


def _iter_procs() -> dict[int, dict]:
    """一轮 /proc 遍历：{pid: {name, cmd, ticks, rss_kb, cls}}。失败进程直接跳过
    （短期进程在两次 stat 间消失是常态，不是错误）。"""
    out: dict[int, dict] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                raw = handle.read().decode("utf-8", "replace")
            rparen = raw.rfind(")")
            if rparen < 0:
                continue
            comm = raw[raw.find("(") + 1:rparen]
            fields = raw[rparen + 2:].split()
            ticks = int(fields[11]) + int(fields[12])  # utime + stime
        except (OSError, ValueError, IndexError):
            continue
        cmdline = ""
        args = []
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                args = handle.read().decode("utf-8", "replace").rstrip("\x00").split("\x00")
                cmdline = " ".join(args).strip()
        except OSError:
            pass
        rss_kb = 0
        try:
            with open(f"/proc/{pid}/status", "r", encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            pass
        out[pid] = {
            "name": comm, "cmd": cmdline, "ticks": ticks, "rss_kb": rss_kb,
            # ppid：2026-09-15 事故后加——孤儿收尾进程（ppid==1）是收尾风暴的
            # 直接来源，面板要点名。
            "ppid": int(fields[1]) if len(fields) > 1 else None,
            "cls": classify_process(comm, cmdline),
            "worker_role": _worker_role(args),
        }
    return out


def _motion_section() -> dict | None:
    """样本的 motion 裁剪段：stale + 链路量表全量 + RPC top 行。"""
    data = _read_motion_stats()
    if data is None:
        return None
    return {
        "stale": data.get("stale"),
        "age_ms": data.get("age_ms"),
        "links": data.get("links") or {},
        "link_age_s": data.get("link_age_s") or {},
        "rpc_top": _top_rpc_rows(data.get("rpc")),
    }


# ── 瓶颈判定（规则集中在这一处，现场数据回来好补）──────────────────────────

def bottleneck_of(sample: dict) -> dict:
    """样本 → 瓶颈标签（始终有值；无显著瓶颈时 kind='ok'）。

    判「卡」的两个面（对应现场「主臂动了从臂慢半拍」的两种成因）：
    1. cpu/load 侧：整机算力拥挤——跟随环本身没有掉队能力，CPU 被抢就被拖慢；
    2. obs 侧：观测供给拖（capture_ms 高/age 超限/hits 不涨）——控制链路在等数据。
    top 进程给出「当时谁在吃」的一手证据；dominant_category 聚合 top5 的归属。"""
    cores = sample.get("cores") or 1
    cpu = sample.get("cpu_busy") or 0.0
    load1 = sample.get("load1") or 0.0
    psi = sample.get("psi") or {}
    psi_cpu = psi.get("cpu_some10")
    obs = sample.get("obs") or {}
    capture = obs.get("last_capture_ms") if obs.get("running") is not False else None
    age = obs.get("age_ms") if obs.get("running") is not False else None
    top = sample.get("top") or []
    issues: list[str] = []
    kind = "ok"
    if capture is not None and capture >= 80:
        kind, issues = "obs_capture", issues + [f"观测抓取 {capture:.0f}ms（≥80ms）"]
    if age is not None and age >= max(500.0, (obs.get("max_age_ms") or 750)):
        kind = "obs_stale" if kind == "ok" else kind
        issues.append(f"观测年龄 {age:.0f}ms（超缓存 TTL）")
    if cpu >= 85 or load1 >= cores or (psi_cpu is not None and psi_cpu >= 60):
        kind = "cpu_saturated" if kind == "ok" else kind
        if cpu >= 85:
            issues.append(f"CPU {cpu:.0f}%")
        if load1 >= cores:
            issues.append(f"load1 {load1:.1f} ≥ 核数 {cores}")
        if psi_cpu is not None and psi_cpu >= 60:
            issues.append(f"PSI cpu {psi_cpu:.0f}%（线程被 CPU 卡住占比）")
    # ── 2026-09-15 生产站点 事故信号（内存/IO/收尾风暴/磁盘）──────────
    # 事故当天 swap 100%、MemAvailable 218MB、PSI mem full 72.9%、收尾 worker
    # 19 个、根分区 86% 已用。这些原采样都没有，是这次补的「一眼认出事故」信号。
    mem_avail = sample.get("mem_available_mb")
    if mem_avail is not None and mem_avail < 1500:
        kind = "mem_pressure" if kind == "ok" else kind
        issues.append(f"可用内存 {mem_avail:.0f}MB（<1500MB）")
    swap_pct = sample.get("swap_used_pct")
    if swap_pct is not None and swap_pct >= 85:
        kind = "mem_pressure" if kind == "ok" else kind
        issues.append(f"swap 已用 {swap_pct:.0f}%（内存到墙）")
    commit_pct = sample.get("commit_pct")
    if commit_pct is not None and commit_pct >= 200:
        kind = "mem_pressure" if kind == "ok" else kind
        issues.append(f"commit {commit_pct:.0f}%（严重超配）")
    psi_mem_full = psi.get("mem_full10")
    if psi_mem_full is not None and psi_mem_full >= 25:
        kind = "mem_pressure" if kind == "ok" else kind
        issues.append(f"PSI mem full {psi_mem_full:.0f}%（全员等内存）")
    psi_io_full = psi.get("io_full10")
    if psi_io_full is not None and psi_io_full >= 50:
        kind = "io_pressure" if kind == "ok" else kind
        issues.append(f"PSI io full {psi_io_full:.0f}%（全员等 IO）")
    fin = sample.get("finalize") or {}
    if (fin.get("count") or 0) > 3:
        kind = "finalize_storm" if kind == "ok" else kind
        orphan_note = (f"，孤儿 {fin['orphans']}"
                       if fin.get("orphans") else "")
        issues.append(f"收尾 worker {fin['count']} 个 / "
                      f"{fin.get('rss_mb') or 0:.0f}MB{orphan_note}")
    disk_free = sample.get("disk_free_pct")
    if disk_free is not None and disk_free < 10:
        kind = "disk_low" if kind == "ok" else kind
        issues.append(f"根分区剩余 {disk_free:.0f}%")
    # top5 按类别聚合（取占比最高的非 vendor_ctrl 类做主导——厂商底载常驻，
    # 归到它身上没有信息增量，除非它自己异常高）。
    by_cat: dict[str, float] = {}
    for proc in top:
        by_cat[proc["cls"]] = by_cat.get(proc["cls"], 0.0) + (proc["cpu"] or 0.0)
    dominant = None
    if by_cat:
        ranked = sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True)
        for cat, share in ranked:
            if cat in ("vendor_ctrl", "kernel") and len(ranked) > 1:
                continue
            dominant = {"category": cat, "label": category_label(cat),
                        "share_pct": round(share, 1)}
            break
        if dominant is None and ranked:
            cat, share = ranked[0]
            dominant = {"category": cat, "label": category_label(cat),
                        "share_pct": round(share, 1)}
    return {"kind": kind, "issues": issues, "dominant": dominant}


# ── 监视器本体 ───────────────────────────────────────────────────────────────

class SystemMonitor:
    """1Hz 采样线程：整机指标 + 平台探针（server 注入）→ 环形缓冲 + jsonl 落盘。

    probe: callable() -> dict（可能抛——采样循环吞掉，坏探针不拖垮整条监视链）；
    返回 {run_busy, task_id, takeover_phase, teleop_active, finalize_active, obs_stats}。
    storage_dir: jsonl 落盘目录（None/"" = 关闭落盘，纯内存）。"""

    def __init__(self, probe=None, *, sample_hz=None, window_s=None,
                 storage_dir=None, top_n=None, thresholds=None):
        self._probe = probe
        # 借鉴厂商 per-model 阈值配置的思路：阈值可由插件清单 runtime.thresholds
        # 覆盖（plugins/host_monitor/plugin.yaml），默认等于原有硬编码值。
        self._thresholds = dict(_probes.DEFAULT_THRESHOLDS)
        if thresholds:
            self._thresholds.update(
                {k: v for k, v in thresholds.items() if k in self._thresholds})
        self._io = _probes.IoProbes()
        self._prev_thermal_total: int | None = None
        self._interval = 1.0 / max(0.2, min(10.0, sample_hz or _SAMPLE_HZ))
        self._window_s = window_s or _WINDOW_S
        self._top_n = max(3, min(10, top_n or _TOP_N))
        self._storage_dir = _default_storage_dir() if storage_dir is None else storage_dir
        maxlen = int(self._window_s / self._interval) + 2
        self._samples: deque[dict] = deque(maxlen=max(60, maxlen))
        self._events: deque[dict] = deque(maxlen=2000)
        # 2026-09-15 事故阈值沿（内存/swap/收尾风暴/磁盘）：只记进入与解除。
        self._prev_signals: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev_cpu: tuple[float, float] | None = None
        self._prev_procs: dict[int, dict] | None = None
        self._prev_wall: float | None = None
        self._prev_scoped_cpu: dict | None = None
        self._sampler_cpu_ns = 0
        self._workload_deltas: deque = deque(maxlen=64)
        self._prev_state: dict = {}
        self._pending_flush: list[dict] = []
        self._last_flush = 0.0
        self._last_sweep_day = ""
        self._probe_fail_count = 0
        # series 结果缓存（2s TTL，键=(minutes, max_points)）：run 期间面板
        # 轮询不再重构建全窗 slim——顶栏探活不再被本端点拖排队。
        self._series_cache: dict = {"key": None, "at": 0.0, "payload": None}
        self._load_history()

    # ── 生命周期 ──

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="sysmon-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._flush(force=True)

    # ── 采样 ──

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            cpu_started = time.thread_time_ns()
            try:
                self._sample_once()
            except Exception:  # noqa: BLE001 - 监视器绝不能拖垮平台
                pass
            finally:
                self._sampler_cpu_ns += time.thread_time_ns() - cpu_started
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.05, self._interval - elapsed))

    def _sample_once(self) -> dict:
        now_s = time.time()
        t_ms = int(now_s * 1000)
        load1, load5, load15 = _read_loadavg()
        macos = sys.platform == "darwin"
        if macos:
            cpu_times, memory = _sample_macos()
        else:
            cpu_times = _read_cpu_times()
            memory = {"mem_used_pct": _read_mem_used_pct(), **_read_meminfo_extended()}
        cpu_busy = None
        if cpu_times and self._prev_cpu:
            d_busy = cpu_times[0] - self._prev_cpu[0]
            d_total = cpu_times[1] - self._prev_cpu[1]
            if d_total > 0:
                cpu_busy = round(d_busy / d_total * 100, 1)
        self._prev_cpu = cpu_times

        procs = _macos_processes() if macos else _iter_procs()
        wall = time.monotonic()
        top: list[dict] = []
        platform_top: list[dict] = []
        owned = _platform_owned(procs, os.getpid())
        d_wall = None
        if self._prev_procs is not None and self._prev_wall is not None:
            d_wall = max(0.05, wall - self._prev_wall)
            for pid, proc in procs.items():
                prev = self._prev_procs.get(pid)
                if not prev:
                    continue
                d_ticks = proc["ticks"] - prev["ticks"]
                if d_ticks < 0:
                    continue
                proc["cpu_ns"] = round(d_ticks / _CLK_TCK * 1e9)
                proc["cpu"] = round(d_ticks / _CLK_TCK / d_wall * 100, 1)
            ranked = sorted(
                (p for p in procs.values() if p.get("cpu", 0) > 0.3),
                key=lambda p: p["cpu"], reverse=True)[: self._top_n]
            top = [_process_row(process) for process in ranked]
            platform_top = _platform_process_rows(procs, os.getpid(), self._top_n, owned=owned)
        self._prev_procs = procs
        self._prev_wall = wall

        state = {}
        obs = None
        if self._probe is not None:
            try:
                state = self._probe() or {}
            except Exception as exc:  # noqa: BLE001 - 坏探针不拖垮采样；前 3 次
                if self._probe_fail_count < 3:   # 落一行日志（静默吞掉曾让
                    self._probe_fail_count += 1  # probe 整包失败零线索可查）。
                    print(f"[sysmon] probe failed: {type(exc).__name__}: {exc}",
                          flush=True)
                state = {"probe_error": True}
            obs = state.get("obs") if isinstance(state.get("obs"), dict) else None

        platform_workloads = self._sample_workloads(procs, owned, d_wall, wall, state)
        io = self._io.sample()

        try:
            psi = {
                "cpu_some10": _read_psi("/proc/pressure/cpu").get("some_avg10"),
                "cpu_full10": _read_psi("/proc/pressure/cpu").get("full_avg10"),
                "io_some10": _read_psi("/proc/pressure/io").get("some_avg10"),
                "io_full10": _read_psi("/proc/pressure/io").get("full_avg10"),
                "mem_some10": _read_psi("/proc/pressure/memory").get("some_avg10"),
                # full = 所有任务都停住的占比——事故当天 mem_full 达 72.9%。
                "mem_full10": _read_psi("/proc/pressure/memory").get("full_avg10"),
            }
        except Exception:  # noqa: BLE001
            psi = {}

        finalize_procs = [p for p in procs.values() if p["cls"] == "finalize"]
        finalize_active = bool(finalize_procs) or bool(state.get("finalize_active"))
        finalize_rss_mb = round(
            sum(p.get("rss_kb") or 0 for p in finalize_procs) / 1024.0, 1)
        finalize_orphans = sum(1 for p in finalize_procs if p.get("ppid") == 1)
        sample = {
            "t_ms": t_ms,
            "cores": os.cpu_count() or 1,
            "load1": load1, "load5": load5, "load15": load15,
            "cpu_busy": cpu_busy,
            **memory,
            "disk_free_pct": _disk_free_pct("/"),
            "finalize": {"count": len(finalize_procs),
                         "rss_mb": finalize_rss_mb,
                         "orphans": finalize_orphans},
            "browser_present": any(p["cls"] == "browser"
                                   for p in procs.values()),
            "run_busy": bool(state.get("run_busy")),
            "task_id": state.get("task_id"),
            "takeover_phase": state.get("takeover_phase"),
            "teleop_active": bool(state.get("teleop_active")),
            "finalize_active": finalize_active,
            "psi": psi,
            # 借鉴厂商 SystemReport 的补充通道（本插件自采，不依赖厂商容器）
            "disk_io": io["disk_io"],
            "network_io": io["network_io"],
            "cpu_freq_mhz": io["cpu_freq_mhz"],
            "thermal_throttle": io["thermal_throttle"],
            "nvme": io["nvme"],
            "tcp_connections": io["tcp_connections"],
            "udp_connections": io["udp_connections"],
            "obs": obs,
            "top": top,
            "platform_top": platform_top,
            "platform_workloads": platform_workloads,
            "motion": _motion_section(),
            "platform_rpc_top": _top_rpc_rows(
                state.get("platform_rpc") if isinstance(
                    state.get("platform_rpc"), dict) else None),
        }
        sample["bottleneck"] = bottleneck_of(sample)
        with self._lock:
            self._samples.append(sample)
            self._detect_events_locked(sample)
            self._pending_flush.append(sample)
        self._flush()
        return sample

    def _sample_workloads(self, procs, owned, d_wall, wall, state):
        scoped_cpu = state.get("scoped_cpu_ns")
        if scoped_cpu is not None:
            scoped_cpu = {**scoped_cpu, "host_sampler": self._sampler_cpu_ns}
        previous, self._prev_scoped_cpu = self._prev_scoped_cpu, scoped_cpu
        if previous is None or scoped_cpu is None or d_wall is None or "cpu_ns" not in procs.get(os.getpid(), {}):
            self._workload_deltas.clear()
            return None

        assigned = {
            role: max(0, scoped_cpu.get(role, 0) - previous.get(role, 0))
            for role in _WORKLOAD_ROLES
        }
        roles = {}
        total = 0
        for pid in owned:
            proc = procs.get(pid, {})
            cpu_ns = proc.get("cpu_ns", 0)
            total += cpu_ns
            role = proc.get("worker_role") or roles.get(proc.get("ppid"))
            if role in assigned:
                roles[pid] = role
                assigned[role] += cpu_ns

        self._workload_deltas.append((wall, d_wall, assigned, total))
        while len(self._workload_deltas) > 1 and self._workload_deltas[0][0] <= wall - _WORKLOAD_WINDOW_S:
            self._workload_deltas.popleft()

        window_ns = sum(point[1] for point in self._workload_deltas) * 1e9
        measured = {
            role: sum(point[2][role] for point in self._workload_deltas)
            for role in _WORKLOAD_ROLES
        }
        measured["other"] = max(0, sum(point[3] for point in self._workload_deltas) - sum(measured.values()))
        return {role: round(cpu_ns / window_ns * 100, 1) for role, cpu_ns in measured.items()}

    def _detect_events_locked(self, sample: dict) -> None:
        prev = self._prev_state
        edges = [
            ("run_busy", "run_start", "run_end", "任务 run"),
            ("teleop_active", "teleop_start", "teleop_end", "遥操会话"),
            ("finalize_active", "finalize_start", "finalize_end", "录制收尾编码"),
        ]
        for key, up, down, label in edges:
            was, now = bool(prev.get(key)), bool(sample.get(key))
            if now and not was:
                self._events.append({"t_ms": sample["t_ms"], "kind": up, "label": label})
            elif was and not now:
                self._events.append({"t_ms": sample["t_ms"], "kind": down, "label": label})
        now_phase = sample.get("takeover_phase") or ""
        if now_phase != (prev.get("takeover_phase") or ""):
            if now_phase:
                self._events.append({
                    "t_ms": sample["t_ms"], "kind": "takeover",
                    "label": f"接管阶段 → {now_phase}"})
        # 事故阈值沿（2026-09-15）：进入/解除各记一条，面板可直接标在时间轴上。
        fin = sample.get("finalize") or {}
        th = self._thresholds
        signals = {
            "mem_low": (sample.get("mem_available_mb") or 1e9) < th["mem_available_mb"],
            "swap_full": (sample.get("swap_used_pct") or 0) >= th["swap_used_pct"],
            "finalize_storm": (fin.get("count") or 0) > th["finalize_storm"],
            "disk_low": (sample.get("disk_free_pct") or 100) < th["disk_free_pct"],
            # 借鉴厂商的热降频计数（thermal_throttle_count）
            "thermal_throttle": self._thermal_delta(sample) >= th["thermal_throttle_delta"],
        }
        labels = {
            "mem_low": "可用内存 <%.1fGB" % (th["mem_available_mb"] / 1024.0),
            "swap_full": "swap ≥%.0f%%" % th["swap_used_pct"],
            "finalize_storm": "收尾 worker >%d" % th["finalize_storm"],
            "disk_low": "磁盘剩余 <%.0f%%" % th["disk_free_pct"],
            "thermal_throttle": "CPU 热降频",
        }
        for key, active in signals.items():
            if active and key not in self._prev_signals:
                self._events.append({"t_ms": sample["t_ms"], "kind": key,
                                     "label": labels[key]})
            elif not active and key in self._prev_signals:
                self._events.append({"t_ms": sample["t_ms"],
                                     "kind": f"{key}_clear",
                                     "label": f"{labels[key]} 解除"})
        self._prev_signals = {k for k, v in signals.items() if v}
        self._prev_state = {
            "run_busy": sample["run_busy"],
            "teleop_active": sample["teleop_active"],
            "finalize_active": sample["finalize_active"],
            "takeover_phase": sample.get("takeover_phase") or "",
        }

    def _thermal_delta(self, sample: dict) -> int:
        """相邻采样的热降频计数增量（首帧无基线记 0）。"""
        thermal = sample.get("thermal_throttle") or {}
        total = thermal.get("total")
        if total is None:
            return 0
        prev = self._prev_thermal_total
        self._prev_thermal_total = total
        if prev is None:
            return 0
        return max(0, total - prev)

    # ── 落盘（按天轮转 + 超期自动清理 + 磁盘补读）──

    def _disk_dir_ready(self) -> str | None:
        if not self._storage_dir:
            return None
        try:
            os.makedirs(self._storage_dir, exist_ok=True)
        except OSError:
            return None
        return self._storage_dir

    def _disk_path(self, day: str | None = None) -> str | None:
        root = self._disk_dir_ready()
        if root is None:
            return None
        day = day or time.strftime("%Y%m%d")
        return os.path.join(root, f"sysmon-{day}.jsonl")

    def _day_of(self, t_ms: float) -> str:
        return time.strftime("%Y%m%d", time.localtime(t_ms / 1000))

    def _sweep_old_logs(self) -> int:
        """删掉超出保留期的日文件（按文件名日期判——mtime 会被截尾续写刷新，不
        可信）。返回删除个数。日界变化时一次 + 启动时一次。"""
        root = self._disk_dir_ready()
        if root is None:
            return 0
        oldest = time.strftime("%Y%m%d", time.localtime(
            time.time() - _RETENTION_DAYS * 86400))
        removed = 0
        try:
            for name in os.listdir(root):
                if not (name.startswith("sysmon-") and name.endswith(".jsonl")):
                    continue
                day = name[len("sysmon-"):-len(".jsonl")]
                if len(day) == 8 and day.isdigit() and day < oldest:
                    try:
                        os.remove(os.path.join(root, name))
                        removed += 1
                    except OSError:
                        pass
        except OSError:
            pass
        if removed:
            self._event("retention_sweep",
                        f"清理超 {int(_RETENTION_DAYS)} 天历史 {removed} 个文件")
        return removed

    def _flush(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_flush < _DISK_FLUSH_S:
            return
        self._last_flush = now
        with self._lock:
            batch, self._pending_flush = self._pending_flush, []
        if not batch:
            return
        # 按样本所属日分组写（跨日界的一批可能落在两个文件）。
        by_day: dict[str, list[dict]] = {}
        for sample in batch:
            by_day.setdefault(self._day_of(sample["t_ms"]), []).append(sample)
        for day, rows in by_day.items():
            path = self._disk_path(day)
            if path is None:
                continue
            try:
                with open(path, "a", encoding="utf-8") as handle:
                    for sample in rows:
                        handle.write(json.dumps(sample, ensure_ascii=False,
                                                separators=(",", ":")) + "\n")
                if os.path.getsize(path) > _DISK_MAX_BYTES:
                    with open(path, "r", encoding="utf-8", errors="replace") as handle:
                        tail = handle.read()[-_DISK_MAX_BYTES // 2:]
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(tail[tail.find("\n") + 1:])
            except OSError:
                continue
        if by_day and self._last_sweep_day != time.strftime("%Y%m%d"):
            self._last_sweep_day = time.strftime("%Y%m%d")
            self._sweep_old_logs()

    def _iter_disk_samples(self, from_ms: float, to_ms: float):
        """按日文件流式读 [from_ms, to_ms] 的落盘样本（含今天的活跃文件）。"""
        root = self._disk_dir_ready()
        if root is None:
            return
        start_day = self._day_of(max(0, from_ms - 1))
        end_day = self._day_of(max(0, to_ms + 1))
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return
        # 旧格式单文件兼容（本功能初版形态 sysmon.jsonl）：同库读取。
        candidates = ["sysmon.jsonl"] + [
            n for n in names
            if n.startswith("sysmon-") and n.endswith(".jsonl")
            and start_day <= n[len("sysmon-"):-len(".jsonl")] <= end_day]
        for name in candidates:
            path = os.path.join(root, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            sample = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if (not isinstance(sample, dict)
                                or not isinstance(sample.get("t_ms"), (int, float))):
                            continue
                        if from_ms <= sample["t_ms"] <= to_ms:
                            yield sample
            except OSError:
                continue

    def _load_history(self) -> None:
        now_ms = int(time.time() * 1000)
        self._history_cutoff_ms = now_ms - round(self._window_s * 1000)
        loaded = 0
        for sample in self._iter_disk_samples(self._history_cutoff_ms, now_ms):
            with self._lock:
                self._samples.append(sample)
            loaded += 1
        if loaded:
            self._event("history_loaded", f"回读历史样本 {loaded} 条")
        self._sweep_old_logs()

    # ── 对外读口 ──

    def _event(self, kind: str, label: str) -> None:
        with self._lock:
            self._events.append({"t_ms": int(time.time() * 1000),
                                 "kind": kind, "label": label})

    def latest(self) -> dict | None:
        with self._lock:
            return dict(self._samples[-1]) if self._samples else None

    def now_payload(self) -> dict:
        latest = self.latest() or {}
        with self._lock:
            events = [dict(ev) for ev in list(self._events)[-20:]]
        return {
            "ok": True,
            "now_ms": int(time.time() * 1000),
            "sampling_hz": round(1.0 / self._interval, 2),
            "window_s": self._window_s,
            "storage_dir": self._storage_dir or None,
            "latest": latest,
            "events": events,
        }

    def series(self, *, minutes: float = 120, max_points: int = 240) -> dict:
        """时间窗内降采样序列 + 事件。max_points 均匀抽取（曲线点预算上限）。
        内存窗只保最近 6h（实时面板常驻内存）——更老的窗自动从按天落盘文件
        补读拼上（3 天保留期内的历史时刻 top 进程/瓶颈判定照样点开可查）。

        性能（2026-09-16 实测教训：run 期间本端点 p50 0.9-1.7s / max 10s，
        占满浏览器连接池，顶栏 healthz 探活排队成 4-5s「平台延迟」）：
        - **先选点再构建**——旧序对窗口内全量样本（1Hz×窗，120min=7200、
          6h=21600）逐条构建肥 slim 字典（含 motion_links 全量），最后才
          抽 max_points；现按原抽点公式先选索引，只构建 ≤max_points 条；
        - **2s TTL 结果缓存**（键 = (minutes, max_points)）——面板 5s 轮询，
          缓存命中直接回；run 期间 GIL 争抢下也不再拖探活连接。"""
        cache_key = (minutes, max_points)
        now = time.time()
        cached = self._series_cache
        if (cached.get("key") == cache_key
                and cached.get("payload") is not None
                and now - cached.get("at", 0.0) < 2.0):
            return cached["payload"]
        window_end = int(now * 1000)
        cutoff = window_end - round(minutes * 60_000)
        with self._lock:
            # Startup has already scanned the entire retained interval, including
            # gaps before its first sample. Only backfill older, uncovered time.
            oldest_mem = self._samples[0]["t_ms"] if self._samples else window_end
            covered_from = (oldest_mem if len(self._samples) == self._samples.maxlen
                            else min(self._history_cutoff_ms, oldest_mem))
            samples = [s for s in self._samples if cutoff <= s["t_ms"] <= window_end]
            events = [dict(ev) for ev in self._events if cutoff <= ev["t_ms"] <= window_end]
        if cutoff < covered_from:
            samples = list(self._iter_disk_samples(cutoff, covered_from - 1)) + samples
        # 先降采样选点（与旧版「构建后抽点」同一公式，均匀抽取），再构建。
        if max_points > 0 and len(samples) > max_points:
            step = len(samples) / max_points
            samples = [samples[int(i * step)] for i in range(max_points - 1)] + [samples[-1]]
        slim: list[dict] = []
        for s in samples:
            obs = s.get("obs") or {}
            motion = s.get("motion") or {}
            links = motion.get("links") or {}
            pose = links.get("pose_publisher") or {}
            state_r = links.get("state_reader") or {}
            cam = links.get("camera_hub") or {}
            slim.append({
                "t_ms": s["t_ms"],
                "load1": s.get("load1"),
                "cpu_busy": s.get("cpu_busy"),
                "mem_used_pct": s.get("mem_used_pct"),
                # 2026-09-15 事故信号（曲线/卡片直接可画）
                "mem_available_mb": s.get("mem_available_mb"),
                "mem_total_mb": s.get("mem_total_mb"),
                "swap_used_pct": s.get("swap_used_pct"),
                "commit_pct": s.get("commit_pct"),
                "disk_free_pct": s.get("disk_free_pct"),
                "finalize_count": (s.get("finalize") or {}).get("count"),
                "finalize_rss_mb": (s.get("finalize") or {}).get("rss_mb"),
                "finalize_orphans": (s.get("finalize") or {}).get("orphans"),
                "disk_io_top": (s.get("disk_io") or [None])[0],
                "net_rx_bps": sum(n.get("rx_bps") or 0
                                  for n in (s.get("network_io") or [])),
                "net_tx_bps": sum(n.get("tx_bps") or 0
                                  for n in (s.get("network_io") or [])),
                "thermal_throttle": (s.get("thermal_throttle") or {}).get("total"),
                "browser_present": s.get("browser_present"),
                "obs_running": obs.get("running"),
                "obs_age_ms": obs.get("age_ms"),
                "obs_capture_ms": obs.get("last_capture_ms"),
                "psi_cpu_some10": (s.get("psi") or {}).get("cpu_some10"),
                "psi_mem_full10": (s.get("psi") or {}).get("mem_full10"),
                "psi_io_full10": (s.get("psi") or {}).get("io_full10"),
                "run_busy": bool(s.get("run_busy")),
                "takeover_phase": s.get("takeover_phase"),
                "teleop_active": bool(s.get("teleop_active")),
                "finalize_active": bool(s.get("finalize_active")),
                "bottleneck": s.get("bottleneck"),
                "top": s.get("top") or [],
                "platform_top": s.get("platform_top") or [],
                "platform_workloads": s.get("platform_workloads"),
                # 高频链路摘要（曲线/卡片共用；完整 RPC 明细走 /rpc 端点现取）
                "motion_stale": motion.get("stale"),
                "pose_publish_hz": pose.get("publish_hz"),
                "pose_superseded_per_s": pose.get("superseded_per_s"),
                "state_pose_hz": state_r.get("pose_hz"),
                "cam_front_hz": cam.get("camera_front_hz"),
                "cam_mb_per_s": cam.get("mb_per_s"),
                "motion_links": links,
                "motion_rpc_top": motion.get("rpc_top") or [],
                "platform_rpc_top": s.get("platform_rpc_top") or [],
            })
        first = slim[0] if slim else None
        last = slim[-1] if slim else None
        payload = {
            "ok": True,
            "cores": (self.latest() or {}).get("cores"),
            "window_start_ms": cutoff,
            "window_end_ms": window_end,
            "from_ms": first["t_ms"] if first else None,
            "to_ms": last["t_ms"] if last else None,
            "count": len(slim),
            "sampling_hz": round(1.0 / self._interval, 2),
            "storage_dir": self._storage_dir or None,
            "samples": slim,
            "events": events,
        }
        self._series_cache = {"key": cache_key, "at": now, "payload": payload}
        return payload

"""host_watchdog 插件入口：把宿主看门狗的证据面接进平台。

为什么不是一个「在容器里跑的插件」
----------------------------------
宿主看门狗（@@plugins/host_watchdog/host/@@，systemd 常驻）的价值恰恰在于它**在容器外**：
2026-09-15 事故时小脑容器最先被压死、日志一起丢，容器内进程只看得到 9 个进程
（宿主 458 个）。把它搬进容器就等于自废武功。

所以本插件是**观察面 / 健康面**，与 plugins/system_monitor 消费厂商话题同构：

* 不启动、不管理宿主看门狗（那是 systemd + deploy/xr-harness-watchdog.service 的事）；
* 只读 @@/var/log/xr-harness/@@ 下游产物（宿主挂载进容器，只读），把
  「看门狗还活着吗 / 最近一次事故是什么 / 有过几次失联 / 崩溃证据几条」
  变成平台可查的插件快照，并进 @@/system/monitor/now@@ 的 @@plugins@@ 段。

零依赖：只用标准库读文件。

读取纪律（2026-09-16 起）：snapshot() 挂在 /system/monitor/now 的请求路径上，
任何文件都只摸一个**有界尾部窗口**或按 (size, mtime) 缓存，绝不在每次仪表盘
轮询时整读/整解析一个会无限增长或可能很大的文件——事故周里 observability
端点本身不能变成负载来源。
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import time

log = logging.getLogger("xr.plugins.host_watchdog")

DEFAULT_STATE_DIR = "/var/log/xr-harness"
STALE_AFTER_S = 6.0
TAIL_BYTES = 65536
SOURCE = "host:watchdog"
# 事故包封顶体积：正常一份是 5 分钟环形窗 ≈ 3MB，超出的按截断摘要回报而不是
# 在 HTTP 请求里整解析。
MAX_INCIDENT_BYTES = 8 * 1024 * 1024


def _read_tail_line(path: str, *, max_bytes: int = TAIL_BYTES) -> dict | None:
    """从文件尾部读取最后一个可解析的 JSON 行（1Hz jsonl 不用整读）。"""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        return data if isinstance(data, dict) else None
    return None


def _read_tail_jsonl(path: str, *, limit: int,
                     max_bytes: int = TAIL_BYTES) -> list[dict]:
    """JSONL 尾部窗口的最后 limit 条可解析行（文件无界增长也只摸一个窗口）。"""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = tail.splitlines()
    if start > 0:
        lines = lines[1:]  # 窗口第一行可能只切到一半，丢掉避免半个 JSON
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out[-max(1, limit):]


def _read_json(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def sample_path(state_dir: str) -> str | None:
    """最新的采样文件（含容量切段的 .HHMMSS 段落：活跃文件刚让位、新段还没
    写第一拍时也能找到最新证据。文件名按「天 → 定长时间缀」成长，字典序与
    时间序一致）。"""
    base = os.path.join(state_dir, "watchdog")
    hits = sorted(glob.glob(os.path.join(base, "watchdog-*.jsonl"))
                  + glob.glob(os.path.join(base, "watchdog-*.jsonl.*")))
    return hits[-1] if hits else None


def latest_sample(state_dir: str = DEFAULT_STATE_DIR, *,
                  now_ms: int | None = None) -> dict:
    """最新一拍的瘦身样本 + 年龄。样本不存在时 age_s=None。"""
    path = sample_path(state_dir)
    if not path:
        return {"path": None, "age_s": None, "sample": None}
    sample = _read_tail_line(path)
    if not sample:
        return {"path": path, "age_s": None, "sample": None}
    wall_ms = sample.get("wall_ms")
    age_s = None
    if isinstance(wall_ms, (int, float)):
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        age_s = round(max(0.0, (now_ms - float(wall_ms)) / 1000.0), 2)
    return {"path": path, "age_s": age_s, "sample": slim_sample(sample)}


def slim_sample(sample: dict) -> dict:
    """只保留排障要用的字段，别把 20 个进程行整包塞进 HTTP 响应。"""
    mem = sample.get("mem") or {}
    disk = sample.get("disk") or {}
    return {
        "wall_ms": sample.get("wall_ms"),
        "iso": sample.get("iso"),
        "seq": sample.get("seq"),
        "load1": sample.get("load1"),
        "load5": sample.get("load5"),
        "load15": sample.get("load15"),
        "cores": sample.get("cores"),
        "mem_available_mb": mem.get("MemAvailable_mb"),
        "swap_used_pct": mem.get("swap_used_pct"),
        "committed_as_mb": mem.get("Committed_AS_mb"),
        "dirty_mb": mem.get("Dirty_mb"),
        "psi": sample.get("psi"),
        "disk_free_pct": (disk.get("/") or {}).get("free_pct")
                         if isinstance(disk.get("/"), dict) else None,
        "thermal": sample.get("thermal"),
        "procs_running": sample.get("procs_running"),
        "procs_blocked": sample.get("procs_blocked"),
        "finalize": sample.get("finalize"),
        "top_cpu": (sample.get("top_cpu") or [])[:5],
        "top_rss": (sample.get("top_rss") or [])[:5],
    }


def _incident_head_fields(path: str) -> dict:
    """超大事故包只从头窗里抠轻量字段（kind/created_ms/hits 都写在 samples 之前，
    这是 writer 端承诺的键序；samples 本体绝不解析）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(16384)
    except OSError:
        return {}
    out: dict = {}
    match = re.search(r'"kind"\s*:\s*"([^"]+)"', head)
    if match:
        out["kind"] = match.group(1)
    match = re.search(r'"created_ms"\s*:\s*(\d+)', head)
    if match:
        out["created_ms"] = int(match.group(1))
    match = re.search(r'"hits"\s*:\s*\[(.*?)\]', head, re.DOTALL)
    if match:
        out["hits"] = re.findall(r'"([^"]*)"', match.group(1))
    return out


# 事故摘要按 (path, size, mtime) 缓存：仪表盘轮询不再每次整解析同一个包。
_INCIDENT_CACHE: dict[str, dict] = {}


def latest_incident(state_dir: str = DEFAULT_STATE_DIR) -> dict | None:
    """最近一个事故包**摘要**（完整 samples 留在文件里，不进响应）。"""
    hits = sorted(glob.glob(os.path.join(state_dir, "incident", "incident-*.json")))
    if not hits:
        return None
    path = hits[-1]
    try:
        stat = os.stat(path)
    except OSError:
        return None
    sig = (stat.st_size, stat.st_mtime_ns)
    cached = _INCIDENT_CACHE.get(path)
    if cached and cached.get("sig") == sig:
        return cached["summary"]
    if stat.st_size > MAX_INCIDENT_BYTES:
        summary = {"path": path, "size_mb": round(stat.st_size / 1e6, 1),
                   "truncated": True, **_incident_head_fields(path)}
        _INCIDENT_CACHE[path] = {"sig": sig, "summary": summary}
        return summary
    data = _read_json(path)
    if not data:
        return {"path": path, "unreadable": True}
    samples = data.get("samples") or []
    summary = {
        "path": path,
        "kind": data.get("kind"),
        "created_ms": data.get("created_ms"),
        "hits": data.get("hits") or [],
        "sample_count": len(samples),
        "window_s": len(samples),
        "dmesg_tail": (data.get("dmesg_tail") or [])[-5:],
        "d_state_pids": sorted((data.get("d_state_stacks") or {}).keys()),
    }
    _INCIDENT_CACHE[path] = {"sig": sig, "summary": summary}
    return summary


def list_freezes(state_dir: str = DEFAULT_STATE_DIR, *, limit: int = 5) -> list:
    """失联区间记录（整机假死/断电的最直接证据）。"""
    hits = sorted(glob.glob(os.path.join(state_dir, "incident", "freeze-*.json")))
    out = []
    for path in reversed(hits[-max(1, limit):]):
        data = _read_json(path) or {}
        out.append({
            "path": path,
            "last_heartbeat_iso": data.get("last_heartbeat_iso"),
            "gap_s": data.get("gap_s"),
            "note": data.get("note"),
        })
    return out


def crash_summary(state_dir: str = DEFAULT_STATE_DIR, *, limit: int = 5) -> dict:
    """崩溃取证目录摘要：apport 元数据 + 事件尾 + journald 状态。"""
    crash_dir = os.path.join(state_dir, "crash")
    metas = sorted(glob.glob(os.path.join(crash_dir, "*.meta.json")),
                   # 按落盘时间而不是文件名排序：名字按字母不能保证「最新」。
                   key=lambda p: (-_mtime(p), p))
    recent = []
    for path in metas[:max(1, limit)]:
        data = _read_json(path) or {}
        recent.append({"path": path, "kind": data.get("kind"),
                       "signal": data.get("SignalName"),
                       "executable": data.get("ExecutablePath")})
    return {
        "crash_files": len(metas),
        "recent": recent,
        "events": _read_tail_jsonl(os.path.join(crash_dir, "crash-events.jsonl"),
                                   limit=limit),
        "journald": _read_json(os.path.join(crash_dir, "journald-state.json")),
    }


class HostWatchdogPlugin:
    """宿主看门狗的观察面（只读，不管理 systemd）。"""

    name = "host_watchdog"

    def __init__(self, manifest=None) -> None:
        self.manifest = manifest
        runtime = getattr(manifest, "runtime", None) or {}
        self._runtime = dict(runtime) if isinstance(runtime, dict) else {}
        self._state_dir = str(self._runtime.get("state_dir") or DEFAULT_STATE_DIR)
        self._stale_after_s = float(
            self._runtime.get("stale_after_s") or STALE_AFTER_S)

    # 观察面插件没有需要起的线程：start/stop 是显式 no-op。
    def start(self) -> bool:
        log.info("host_watchdog 观察面就绪: state_dir=%s", self._state_dir)
        return True

    def stop(self) -> None:
        return None

    def health(self, latest: dict | None = None) -> dict:
        if not os.path.isdir(self._state_dir):
            return {"status": "unavailable",
                    "detail": "宿主看门狗未安装或 /var/log/xr-harness 未挂载",
                    "age_s": None}
        if latest is None:
            latest = latest_sample(self._state_dir)
        if latest["age_s"] is None:
            return {"status": "unavailable",
                    "detail": "无 %s 样本（看门狗未运行？）" % self._state_dir,
                    "age_s": None}
        if latest["age_s"] > self._stale_after_s:
            return {"status": "stale",
                    "detail": "宿主样本超期 %.1fs" % latest["age_s"],
                    "age_s": latest["age_s"]}
        return {"status": "running", "detail": "宿主 1Hz 采样（容器外）",
                "age_s": latest["age_s"]}

    def snapshot(self) -> dict:
        latest = (latest_sample(self._state_dir)
                  if os.path.isdir(self._state_dir) else None)
        state = self.health(latest)
        return {
            "name": self.name,
            "status": state["status"],
            "detail": state["detail"],
            "age_s": state["age_s"],
            "channels": list(getattr(self.manifest, "channels", ()) or ()),
            "state_dir": self._state_dir,
            # health 与 snapshot 共享同一次尾窗口读取，别一拍请求摸两遍盘。
            "sample": (latest or {}).get("sample"),
            "last_incident": latest_incident(self._state_dir),
            "freezes": list_freezes(self._state_dir),
            "crash": crash_summary(self._state_dir),
        }


def create(manifest=None) -> HostWatchdogPlugin:
    return HostWatchdogPlugin(manifest)

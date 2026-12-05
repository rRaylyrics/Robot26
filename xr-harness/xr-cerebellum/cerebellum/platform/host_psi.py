#!/usr/bin/env python3
"""宿主压力采样（2026-09-11「连续快起快停第二轮开始卡」归因）。

为什么是 PSI 而不是 loadavg：loadavg 只说「有多少就绪任务」，PSI 说「有多少
任务真的被 CPU/IO/内存卡住过」。现场是收尾编码把 11 核机器推到 load 21–26，
而活动的 160Hz 位姿发布线程恰好卡在这段被抢占的时间里——发布间隔从 6.26ms
变成 8.8ms 均值、p99 25–33ms，321 帧里 107–118 帧被 newest-wins 顶替。

本模块只做一件事：每 interval 秒往 <RUNS_ROOT>/psi.jsonl 追加一行，字段与
run 的 cycle 台账（vla.log）按时间轴对得上：
    ts / iso / psi_cpu_{some,full} / psi_io_{some,full} / psi_mem_{some,full}
    load1 / load5 / load15 / procs / finalize_procs / active_task

finalize_procs 是本模块的关键字段：它数出容器里正在跑的 record_finalize.py
进程数（收尾编码）。「下一轮 run 是否压在上一轮收尾上」从此有第二条独立证据。

开关：CEREBELLUM_PSI_SAMPLE_S（默认 1.0，0 = 关闭）；
      CEREBELLUM_PSI_MAX_BYTES（默认 32MB，超过则启动时截断续写）。
"""
from __future__ import annotations

import json
import os
import threading
import time

DEFAULT_INTERVAL_S = 1.0
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
_FINALIZE_MARKER = b"record_finalize.py"


def _interval_s() -> float:
    try:
        return max(0.0, float(os.environ.get("CEREBELLUM_PSI_SAMPLE_S",
                                             str(DEFAULT_INTERVAL_S))))
    except ValueError:
        return DEFAULT_INTERVAL_S


def _max_bytes() -> int:
    try:
        return max(0, int(os.environ.get("CEREBELLUM_PSI_MAX_BYTES",
                                         str(DEFAULT_MAX_BYTES))))
    except ValueError:
        return DEFAULT_MAX_BYTES


def read_pressure(path: str = "/proc/pressure/cpu") -> dict:
    """解析 /proc/pressure/<resource>：{"some_avg10":…, "full_avg10":…, …}。

    内核不提供该文件（PSI 未编译）时返回空 dict——采样器照常跑，缺字段不装。
    """
    result: dict[str, float] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return result
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]  # some | full
        for item in parts[1:]:
            key, _, value = item.partition("=")
            if not key or not _:
                continue
            try:
                result[f"{kind}_{key}"] = float(value)
            except ValueError:
                continue
    return result


def count_processes() -> int:
    """当前 PID 命名空间里的进程数（/proc 下纯数字目录）。"""
    try:
        with os.scandir("/proc") as entries:
            return sum(1 for entry in entries if entry.name.isdigit())
    except OSError:
        return 0


def count_finalize_processes() -> int:
    """正在跑的收尾编码进程数（cmdline 命中 record_finalize.py）。

    只读 cmdline，不看 CPU：哪怕它已经被压到 nice 19，只要存在就意味着「有
    编码与活动 run 在时间上重叠」——这正是要留痕的那件事。
    """
    total = 0
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry.name}/cmdline", "rb") as handle:
                        raw = handle.read()
                except OSError:
                    continue
                if _FINALIZE_MARKER in raw:
                    total += 1
    except OSError:
        return 0
    return total


_CLK_TCK = float(getattr(os, "sysconf", lambda _: 100)("SC_CLK_TCK") or 100)


def read_proc_cpu() -> dict[int, float]:
    """本 PID 命名空间里每个进程的累计 CPU 秒（utime+stime）。

    2026-09-12 加：只记总量与 PSI 时，主机压力期只能看出「有东西在抢 CPU」，
    点不出是谁——现场 15:31–15:35 cs 冲到 13 万次/秒而收尾只有 0–2 个进程，
    查不动。有了这份按进程的读数，下一次压力期可以直接点名。

    注意本函数只看得到**容器内**的进程（PID 命名空间）；宿主侧的负载由宿主采样
    脚本 host_top.py 记到同目录的 host_top.jsonl，两份按时间轴对齐。
    """
    out: dict[int, float] = {}
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return out
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        # comm 里可能有空格/右括号：从最后一个 ')' 之后切，字段序号才可靠
        # （man proc：state 起算，utime 在偏移 11、stime 在 12）。
        if isinstance(raw, str):  # 文本模式 open（测试替身/异常环境）也认
            raw = raw.encode()
        close = raw.rfind(b")")
        if close < 0:
            continue
        parts = raw[close + 2:].split()
        try:
            out[int(entry.name)] = (float(parts[11]) + float(parts[12])) / _CLK_TCK
        except (IndexError, ValueError):
            continue
    return out


def proc_name(pid: int) -> str:
    """进程名（comm，截 24 字符）；读不到给 "?"。"""
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8") as handle:
            return handle.read().strip()[:24] or "?"
    except OSError:
        return "?"


def top_processes(previous: dict[int, float], current: dict[int, float],
                  elapsed_s: float, *, limit: int = 5) -> list[dict]:
    """两次快照之间 CPU 占用最高的几个进程（%CPU，单核 = 100%）。

    新出现的进程按「首拍不计」处理（没有上一次读数，硬算会把它的历史 CPU 全算
    进这一秒，恰好是收尾 worker 刚启动时最容易虚高的地方）。"""
    rows = []
    span = max(1e-3, float(elapsed_s))
    for pid, cpu in current.items():
        if pid not in previous:
            continue
        delta = cpu - previous[pid]
        if delta <= 0:
            continue
        rows.append({"pid": pid, "name": proc_name(pid),
                     "cpu_pct": round(100.0 * delta / span, 1)})
    rows.sort(key=lambda row: -row["cpu_pct"])
    return rows[:max(1, int(limit))]


def sample_once(active_task=None) -> dict:
    """一行采样（纯函数式，便于单测直接断言形状）。"""
    load = [0.0, 0.0, 0.0]
    try:
        with open("/proc/loadavg", encoding="utf-8") as handle:
            load = [float(part) for part in handle.read().split()[:3]]
    except (OSError, ValueError):
        pass
    entry = {
        "ts": round(time.time(), 3),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "load1": load[0],
        "load5": load[1],
        "load15": load[2],
        "procs": count_processes(),
        "finalize_procs": count_finalize_processes(),
        "psi_cpu_some": read_pressure("/proc/pressure/cpu").get("some_avg10"),
        "psi_io_some": read_pressure("/proc/pressure/io").get("some_avg10"),
        "psi_io_full": read_pressure("/proc/pressure/io").get("full_avg10"),
        "psi_mem_some": read_pressure("/proc/pressure/memory").get("some_avg10"),
        "psi_mem_full": read_pressure("/proc/pressure/memory").get("full_avg10"),
    }
    if callable(active_task):
        try:
            entry["active_task"] = active_task()
        except Exception:  # noqa: BLE001 - 带任务名只是方便对轴，失败不致命
            entry["active_task"] = None
    return entry


def sampler_path(runs_root: str) -> str:
    return os.path.join(str(runs_root), "psi.jsonl")


def _trim_if_huge(path: str) -> None:
    limit = _max_bytes()
    if limit <= 0:
        return
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, path + ".1")
    except OSError:
        pass


def start_sampler(*, runs_root: str, active_task=None,
                  interval_s: float | None = None) -> threading.Thread | None:
    """起一条守护线程采样；返回线程（未启用时 None）。

    写失败（磁盘满/权限）只吞掉当行：采样是诊断设施，绝不许影响控制面。
    """
    interval = _interval_s() if interval_s is None else max(0.0, float(interval_s))
    if interval <= 0:
        return None
    path = sampler_path(runs_root)
    try:
        os.makedirs(str(runs_root), exist_ok=True)
    except OSError:
        return None
    _trim_if_huge(path)

    def _loop() -> None:
        previous = read_proc_cpu()
        last = time.monotonic()
        while True:
            time.sleep(interval)
            now = time.monotonic()
            current = previous
            try:
                # 采样整体包在 try 里（含读 /proc）：诊断设施绝不上抛、更不许
                # 因为一次读数失败就把采样线程打死——沿用上一拍快照继续走。
                current = read_proc_cpu()
                entry = sample_once(active_task)
                entry["top_procs"] = top_processes(previous, current, now - last)
                line = json.dumps(entry, ensure_ascii=False,
                                  separators=(",", ":"))
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except Exception:  # noqa: BLE001 - 诊断设施不许上抛
                pass
            previous, last = current, now

    thread = threading.Thread(target=_loop, name="host-psi-sampler", daemon=True)
    thread.start()
    return thread


__all__ = [
    "count_finalize_processes",
    "count_processes",
    "read_pressure",
    "read_proc_cpu",
    "top_processes",
    "sample_once",
    "sampler_path",
    "start_sampler",
]

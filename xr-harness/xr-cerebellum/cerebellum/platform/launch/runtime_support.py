#!/usr/bin/env python3
"""启动/子进程支撑：与「谁在跑」有关的纯工具——常量与共享状态全部延迟经 server 解析。

从 platform/server.py（2026-09 拆分第一步）平移，函数体逐字未改：哨兵路径、终局归因
纯判决、子进程 env 组装、失败原因抽取、启动事件等待。

依赖纪律（本包唯一铁律）：模块层不许 import server。server 会 import 本包，任何模块级
反向依赖都会成环；因此凡是要读 server 的模块级名字（EXAMPLES / STARTUP_TIMEOUT /
_SENTINEL_TMP 等）或共享可变状态，一律经 _runtime() 在调用时取——这些都是冷路径，
多一层属性查找毫无影响。这样 server 侧的补丁语义（例如把 _SENTINEL_TMP 指到临时目录）
继续有效：函数搬走，测试与行为零变化。"""

import json
import os
import subprocess
import time
from typing import Any

__all__ = [
    "_await_startup",
    "_classify_run_end",
    "_extract_failure",
    "_sentinel_file",
    "_source_env",
]


def _runtime() -> Any:
    """server 模块本身（延迟取：本包被 server import，模块级反向 import 会成环）。"""
    from . import _server

    return _server()


def _sentinel_file(kind, task_id, suffix=""):
    """哨兵路径的**单点构造**：<哨兵根>/vla_<kind>_<task_id><suffix>。

    suffix 供同一 kind 的多档复用（pause owner 的 dialog/manual 两档）。平台进程里
    任何哨兵路径都必须走这里——手写 f"/tmp/vla_..." 会绕过 server._SENTINEL_TMP，
    测试把哨兵根 patch 到临时目录时会漏到真实 /tmp，部署换根时也会劈成两套命名空间。
    （判定/运动子进程另起进程、拿不到 server 模块，它们的路径由 launcher 经 argv 下发。）
    """
    return f"{_runtime()._SENTINEL_TMP}/vla_{kind}_{task_id}{suffix}"


def _classify_run_end(verdict: str | None, sentinel_body: str | None) -> str | None:
    """终局归因的纯判决：watcher 判定结论（complete/error）优先于哨兵内容。
    判定强制停才是 run 真实终局；之后任何往里写内容的 /stop、/terminate
    （operator 收尾习惯、手柄边沿、brain 卫生调用）都不能把「判定结束」
    窜改成 operator「终止」。哨兵内容只给「没有任何判定结论」的 run 兜底
    （如 operator 中途杀死 watcher 的停驻）。"""
    if verdict in ("complete", "error"):
        return verdict
    if (sentinel_body or "").strip():
        return "terminate"
    return None


def _source_env(*, motion_addr=None):
    """The env the motion/watcher subprocesses get (`run_vla.sh` sources the same set
    in the container). Sibling dirs of the platform dir (vendor, motion) are prepended
    when they exist — container layout /opt/xr-cerebellum/* and a repo checkout
    cerebellum/* both satisfy this; every PYTHONPATH entry is normalized to absolute
    because the subprocess cwd is _runtime().EXAMPLES and relative entries would break there."""
    env = os.environ.copy()
    # Freeze the selected System0 for every child in this run.
    address = (_runtime()._system0_motion_addr() if motion_addr is None else motion_addr)
    if not str(address or "").strip():
        raise ValueError("no selected RAP execution endpoint")
    env["CEREBELLUM_MOTION_ADDR"] = str(address).strip()
    platform_root = os.path.dirname(os.path.abspath(_runtime().EXAMPLES.rstrip(os.sep)))
    prepend = []
    # In the container cerebellum_robot is pip-installed; a checkout instead provides
    # it through the robot sibling's src layout (robot/src/cerebellum_robot).
    for name in ("vendor", "motion", os.path.join("robot", "src")):
        candidate = os.path.join(platform_root, name)
        if os.path.isdir(candidate):
            prepend.append(candidate)
    # _runtime().EXAMPLES（= 平台目录自身）必须在搜索路径里：判定者已由单文件
    # platform/watcher.py 改为 platform/watcher/ 包，按 `python3 -m watcher` 拉起，
    # 而子进程 cwd=_runtime().EXAMPLES 只保证本目录在 sys.path[0] 的旧行为（-m 会把它换成
    # cwd）。显式入路径让两种拉起形态（-m / 直接跑脚本）都能解析到同一个包。
    entries = [os.path.abspath(_runtime().EXAMPLES)] + prepend + [
        os.path.abspath(p) for p in env.get("PYTHONPATH", "").split(os.pathsep) if p
    ]
    env["PYTHONPATH"] = os.pathsep.join(entries)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _extract_failure(log_path, returncode):
    """Best-effort failure reason from the VLA loop's log tail (JSON phase lines + any
    traceback, since stderr is merged into the log). Gives the brain something actionable
    when the task fails to start."""
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            tail = "".join(f.readlines()[-10:]).strip()
    except OSError:
        tail = ""
    suffix = f"\n日志尾部:\n{tail[:700]}" if tail else " (无日志输出)"
    return f"厂商执行链在初始化完成前退出 (rc={returncode})。{suffix}"


def _await_startup(proc, log_path, startup, phase_names=("cycle_validated", "cycle_complete")):
    """Resolve the startup event by tailing the launched process's log + watching the
    process. Sets startup['started']=True when the process emits one of phase_names
    (the VLA loop: cycle_validated/cycle_complete = the maintained vendor bridge
    initialized; a standalone watcher: watcher_start), False if it exits first, leaves
    None on timeout."""
    deadline = time.time() + _runtime().STARTUP_TIMEOUT
    pos = 0
    while time.time() < deadline:
        if proc.poll() is not None:
            startup["started"] = False
            startup["error"] = _extract_failure(log_path, proc.returncode)
            startup["done"].set()
            return
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except OSError:
            chunk = ""
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("phase") in phase_names:
                startup["started"] = True
                startup["done"].set()
                return
        time.sleep(0.3)
    startup["started"] = None  # ambiguous
    startup["error"] = "厂商执行链未在超时内完成初始化；可用 robot_status 核实"
    startup["done"].set()


def _signal_observer_stop(proc):
    """Stop a run-local, non-actuating observer without waiting on its exit."""
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass  # It exited between poll and signal.


def _reap_observer(proc):
    """Bounded collection on the old run thread, outside motion admission."""
    if proc is None:
        return
    try:
        proc.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            # Do not turn an uninterruptible OS process into an infinite join.
            print(f"[monitor] process {proc.pid} still awaiting reap after KILL", flush=True)

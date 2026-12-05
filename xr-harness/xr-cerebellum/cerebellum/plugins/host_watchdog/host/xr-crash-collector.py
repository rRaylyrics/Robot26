#!/usr/bin/env python3
"""xr-crash-collector —— 崩溃 / OOM / 内核异常的宿主取证（systemd timer 每分钟）。

2026-09-15 生产站点：Chrome 主进程 SIGTRAP 整页退出、systemd-journald 两次
SIGABRT、整机假死硬重启。事故后要能回答：浏览器为什么退、机器有没有 OOM、内核
有没有 GPU hang / hung task、journald 还活着吗。这些证据全在容器外，平台监控
看不到，所以单独一个最小的 root oneshot。

产出（追加，按天）：
    /var/log/xr-harness/crash/crash-events.jsonl   每条：ts + kind + 摘要 + 关键字段
    /var/log/xr-harness/crash/<crash-file>.meta.json  apport 崩溃报告的元数据（不含 core）
    /var/log/xr-harness/crash/journald-state.json     本轮 journald 状态
游标（内核事件行哈希、已处理 crash 文件指纹）落在同目录 _cursor.json。

只读 + 追加；任何失败吞掉当条，绝不上抛。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import subprocess
import time

OUT_DIR = "/var/log/xr-harness/crash"
CURSOR = "_cursor.json"
CRASH_GLOB = "/var/crash/*.crash"
_META_KEYS = ("ProblemType", "Date", "Signal", "SignalName", "ExecutablePath",
              "ProcCmdline", "Uname", "CrashCounter")

# 内核里我们关心的行：OOM / hung task / GPU hang / 硬件错误。
_KERNEL_PATTERNS = ("oom", "out of memory", "killed process", "hung task",
                    "blocked for more than", "gpu hang", "i915", "amdgpu",
                    "thermal", "mce", "hardware error")
# 本采集器自己的 unit 名 / Description 会出现在 systemd 的
# "Started/Finished ..." kmsg 行里——若其中含 pattern 词（比如 "OOM"），
# 采集器会把自己的完成消息当证据反复落账，必须显式排除。
_KERNEL_SELF_MARKERS = ("xr-crash-collector", "forensics collector")
# 行哈希游标上限：dmesg ring 本身也就几千行，留两倍富余。
_KERNEL_HASH_CAP = 8_000


def _load_cursor(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cursor(path: str, data: dict) -> None:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def parse_crash_metadata(text: str) -> dict:
    """apport .crash 是 key: value 文本头 + base64 core；只抽头部元数据。

    注意 ProcStatus 是多行块，这里只取我们关心的一行（VmRSS），绝不把 core
    读进来——现场那个 Chrome 报告 66MB，整份复制会二次撑爆磁盘。"""
    meta: dict = {}
    for line in text.splitlines():
        if not line or line.startswith(" "):
            continue
        key, sep, value = line.partition(":")
        if not sep or key not in _META_KEYS + ("ProcStatus",):
            continue
        if key == "ProcStatus":
            continue
        meta[key] = value.strip()[:300]
    for line in text.splitlines():
        # ProcStatus 是缩进的多行块，VmRSS 行前有空格——用 lstrip 认。
        if line.lstrip().startswith("VmRSS:"):
            parts = line.split()
            # 200KB 读窗可能正好把这一行切剩 "VmRSS:"，别让它炸掉整轮采集。
            if len(parts) >= 2:
                meta["VmRSS_kB"] = parts[1]
            break
    return meta


def read_crash_header(path: str, max_bytes: int = 200_000) -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read(max_bytes)
        size = os.path.getsize(path)
    except OSError:
        # whoopsie 可能在 glob 和 stat 之间把文件收走——当本轮没这回事。
        return {}
    meta = parse_crash_metadata(text)
    meta["file"] = os.path.basename(path)
    meta["size_mb"] = round(size / 1e6, 1)
    return meta


def match_kernel_lines(lines: list[str]) -> list[dict]:
    """把 dmesg 行筛成事件；跳过采集器自身的 unit 生命周期噪音。"""
    events: list[dict] = []
    for line in lines:
        low = line.lower()
        if any(marker in low for marker in _KERNEL_SELF_MARKERS):
            continue
        if any(token in low for token in _KERNEL_PATTERNS):
            events.append({"kind": "kernel", "line": line[:400]})
    return events


def read_kernel_events() -> list[dict]:
    try:
        out = subprocess.run(["dmesg", "-T"], capture_output=True, text=True,
                             timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return match_kernel_lines((out.stdout or "").splitlines())[-200:]


def _append_events(events_path: str, events: list[dict]) -> bool:
    """追加事件行。磁盘写失败返回 False，由调用方决定不推进游标（下轮重试）。"""
    if not events:
        return True
    try:
        with open(events_path, "a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False,
                                        separators=(",", ":")) + "\n")
    except OSError:
        return False
    return True


def _crash_fingerprint(path: str) -> str | None:
    """"size:mtime_ns" 指纹。apport 会为同一程序复用同一路径反复落崩溃，
    只看文件名会把第二次起的崩溃全部漏掉；内容或落盘时间变了就算新崩溃。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{st.st_size}:{st.st_mtime_ns}"


def _collect_apport(crash_glob: str, out_dir: str, events_path: str,
                    cursor: dict, now: float) -> int:
    raw_seen = cursor.get("crash_files")
    prev: dict = raw_seen if isinstance(raw_seen, dict) else {}
    # 旧版游标只存文件名列表：把现存在盘的文件按当前指纹收编（不重复落账），
    # 之后同路径再崩溃（指纹变化）就能正常被识别为新事件。
    legacy_names = set(raw_seen) if isinstance(raw_seen, list) else set()
    new_seen: dict[str, str] = {}
    written = 0
    for path in sorted(glob.glob(crash_glob)):
        name = os.path.basename(path)
        fingerprint = _crash_fingerprint(path)
        if fingerprint is None:
            if name in prev:  # 暂时不可见，保留旧游标状态
                new_seen[name] = prev[name]
            continue
        if prev.get(name) == fingerprint or name in legacy_names:
            new_seen[name] = fingerprint
            continue
        meta = read_crash_header(path)
        if not meta:
            continue  # 本轮读不动，不推进游标，下轮重试
        meta["ts"] = int(now * 1000)
        meta["kind"] = "apport_crash"
        try:
            with open(os.path.join(out_dir, f"{name}.meta.json"), "w",
                      encoding="utf-8") as handle:
                json.dump(meta, handle, ensure_ascii=False, indent=1)
        except OSError:
            continue
        if not _append_events(events_path, [meta]):
            continue  # 事件落账失败，不推进游标，下轮重试
        new_seen[name] = fingerprint
        written += 1
    cursor["crash_files"] = new_seen
    return written


def _collect_kernel(events_path: str, cursor: dict, now: float) -> int:
    """内核异常行按行内容哈希去重——同一 boot 内 `dmesg -T` 的行文本稳定，
    没游标时 timer 每分钟会把整个 ring 重放一遍，真证据会被自身噪音淹没。"""
    raw = read_kernel_events()
    hashes = cursor.get("kernel_hashes")
    if not isinstance(hashes, list):
        hashes = []
    hashes = [str(h) for h in hashes]
    known = set(hashes)
    fresh: list[dict] = []
    for event in raw:
        digest = hashlib.sha1(
            event["line"].encode("utf-8", "replace")).hexdigest()
        if digest in known:
            continue
        known.add(digest)
        hashes.append(digest)
        event["ts"] = int(now * 1000)
        fresh.append(event)
    if len(hashes) > _KERNEL_HASH_CAP:
        del hashes[: len(hashes) - _KERNEL_HASH_CAP]
    if not _append_events(events_path, fresh):
        return 0  # 落账失败不推进哈希游标，下轮整体重试
    cursor["kernel_hashes"] = hashes
    return len(fresh)


def collect(out_dir: str = OUT_DIR, *, now: float | None = None,
            crash_glob: str = CRASH_GLOB) -> dict:
    now = time.time() if now is None else now
    os.makedirs(out_dir, exist_ok=True)
    cursor_path = os.path.join(out_dir, CURSOR)
    cursor = _load_cursor(cursor_path)
    events_path = os.path.join(out_dir, "crash-events.jsonl")

    written = _collect_apport(crash_glob, out_dir, events_path, cursor, now)
    written += _collect_kernel(events_path, cursor, now)

    # 3) journald 健康（2026-09-15 它 SIGABRT 过两次，日志随之断档）
    try:
        state = subprocess.run(
            ["systemctl", "is-active", "systemd-journald"],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        state = "unknown"
    journald = {"ts": int(now * 1000), "kind": "journald_state",
                "active": state}
    try:
        with open(os.path.join(out_dir, "journald-state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(journald, handle, ensure_ascii=False, indent=1)
    except OSError:
        pass

    _save_cursor(cursor_path, cursor)
    return {"crash_files": sorted(cursor.get("crash_files") or {}),
            "events_written": written, "journald": state}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default=OUT_DIR)
    args = parser.parse_args(argv)
    try:
        collect(args.out_dir)
    except Exception:  # noqa: BLE001 - 取证失败绝不影响系统
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

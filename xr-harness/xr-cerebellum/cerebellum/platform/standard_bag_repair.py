#!/usr/bin/env python3
"""标准 bag 缺失修复（历史包补账 / 补导）。

背景（2026-09-20 工厂三机批量上传报错「该任务没有标准 bag」起底）：一批
2026-09-15 前后的录制包收尾进程中途被杀——盘上有 _finalize_job.json /
_finalize_progress.json 孤儿、manifest status=error、ended_at_unix_ms=null、
manifest 没有 standard_bag 记账，于是上传/入队按「没导过」拒绝。但原始数据
其实都在，且只有两种形态：

1. tar 已经产出，只差 manifest 记账（收尾死在「写完 tar → 写 manifest」之间）
   —— attach：按 cerebellum_<task_id>*.tar 现物补回 standard_bag 块；
2. frames/ 样本目录（含源 JPEG 或已编码 mp4）齐全，只是 state.json 缺失
   —— rebuild：按目录名 sample-<ms>-<seq> 重建 samples 列表后走
   standard_bag.build_standard_bag 正常重导（mp4 兜底解码是其既有能力）。

纪律：
- 只 import standard_bag / json_store（不 import recordings，避免循环）；
- 幂等：manifest 里已有 ok 且 tar 在盘的包直接 skip；
- rebuild 失败不落 manifest——落了会让 enqueue 按「有 bag」入队再全员
  「tar missing」失败，比 404 更难看；
- 进程内串行闸：HTTP 并发点击时大包补导逐个来，不制造 IO/CPU 风暴；
- 在跑收尾保护：_finalize_job.json / _finalize_progress.json 一新于
  _FRESH_FINALIZE_MS 的包跳过——活的 finalize 快跑完了，别抢。

CLI（容器内直接跑，修完再经平台 API 入队，绝不外进程写队列文件——
upload_queue 是「构造时载入一次」的进程内存态，活着的 server 看不到也
会被它的 compact 重写盖掉）：

    cd /opt/xr-cerebellum/platform && \
        /opt/xr/py_env/bin/python -m standard_bag_repair \
        /data/cerebellum/task_packages [--dry-run] [--task run-xxx] [--json]
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time

try:
    from .data_sources import json_store
    from . import standard_bag
except ImportError:  # 容器内 / 测试直跑：platform 目录在 sys.path
    import data_sources.json_store as json_store
    import standard_bag

_FRESH_FINALIZE_MS = 10 * 60 * 1000  # 收尾标记新于此刻度视为「活的，别抢」
_SAMPLE_DIR_RE = re.compile(r"sample-(\d+)-\d+$")
_FINALIZE_MARKERS = ("_finalize_job.json", "_finalize_progress.json")
_TAR_EXCLUDE_SUFFIXES = (".tmp", ".part")

# 进程内补导串行闸（单例）：大包重导分钟级，HTTP 并发点「上传全部」时排队
# 逐个修，不把三台工厂机的 IO/CPU 打爆。attach（补账）毫秒级，排队无感。
_REPAIR_LOCK = threading.Lock()


def _now_ms():
    return int(time.time() * 1000)


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def existing_bag_name(manifest):
    """manifest 记账的标准 bag 名（与 recordings._standard_bag_name 同规则）。"""
    if not isinstance(manifest, dict):
        return ""
    name = str((manifest.get("standard_bag") or {}).get("bag_name") or "")
    if name:
        return name
    rel = str((manifest.get("files") or {}).get("standard_bag_tar") or "")
    base = os.path.basename(rel)
    return base[:-4] if base.endswith(".tar") else ""


def bag_ok_on_disk(manifest, package_dir):
    """记账 ok 且 tar 实存（size 尽力核对）——幂等 skip 判据。"""
    block = manifest.get("standard_bag")
    if not isinstance(block, dict) or not block.get("ok"):
        return False
    name = existing_bag_name(manifest)
    tar_name = str(block.get("file") or (name + ".tar" if name else ""))
    if not tar_name:
        return False
    return os.path.isfile(os.path.join(package_dir, tar_name))


def find_orphan_tar(package_dir, task_id):
    """收尾死在写 manifest 前的现物 tar（cerebellum_<task_id>*.tar）。"""
    prefix = "cerebellum_" + str(task_id)
    try:
        names = sorted(os.listdir(package_dir))
    except OSError:
        return ""
    for name in names:
        if not name.startswith(prefix) or not name.endswith(".tar"):
            continue
        if any(name.endswith(suffix) for suffix in _TAR_EXCLUDE_SUFFIXES):
            continue
        path = os.path.join(package_dir, name)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return name
    return ""


def derive_samples(package_dir):
    """(samples, source)：state.json 优先，frames/ 目录名扫描兜底。

    samples 形状与收割期一致：[{"timestamp_unix_ms": ms, "path": 包内相对路径}]；
    目录名 sample-<ms>-<seq> 自带时刻，sample.json 必须可读才算数。
    """
    state = json_store.read_dict(os.path.join(package_dir, "state.json"))
    samples = None if state is None else state.get("samples")
    if isinstance(samples, list) and samples:
        usable = [item for item in samples
                  if isinstance(item, dict) and item.get("path")]
        if usable:
            return usable, "state.json"
    frames_dir = os.path.join(package_dir, "frames")
    try:
        names = sorted(os.listdir(frames_dir))
    except OSError:
        return [], ""
    derived = []
    for name in names:
        match = _SAMPLE_DIR_RE.match(name)
        if not match:
            continue
        sample_dir = os.path.join(frames_dir, name)
        if not os.path.isfile(os.path.join(sample_dir, "sample.json")):
            continue
        derived.append({
            "timestamp_unix_ms": int(match.group(1)),
            "path": os.path.join("frames", name),
        })
    return derived, ("frames-scan" if derived else "")


def _fresh_finalize_marker(package_dir, now_ms):
    """活着的收尾进程刚更新过标记文件——这个包别抢，等它自己跑完。"""
    for name in _FINALIZE_MARKERS:
        try:
            mtime_ms = int(os.path.getmtime(
                os.path.join(package_dir, name)) * 1000)
        except OSError:
            continue
        if now_ms - mtime_ms < _FRESH_FINALIZE_MS:
            return name
    return ""


def _report(task_id, action, ok, **fields):
    report = {"task_id": task_id, "action": action, "ok": bool(ok),
              "bag_name": "", "size_bytes": 0, "error": "", "detail": ""}
    report.update(fields)
    return report


def repair_package(package_dir, task_id=None, *, force=False):
    """修一个包：attach > rebuild > 如实报告不可修。返回 report dict。

    全程持串行闸（attach 毫秒级无感，rebuild 分钟级逐个来）。manifest 只有
    在确认产出可用 tar 之后才回写 standard_bag 块 + files.standard_bag_tar。
    """
    with _REPAIR_LOCK:
        try:
            with standard_bag.export_slot(package_dir, blocking=False) as acquired:
                if acquired:
                    return _repair_package_locked(package_dir, task_id, force=force)
                detail = "finalize active (standard bag export)"
        except FileNotFoundError:
            detail = "manifest missing"
        return _report(task_id or os.path.basename(package_dir), "skip", False, detail=detail)


def _repair_package_locked(package_dir, task_id, *, force=False):
    package_dir = os.path.abspath(package_dir)
    task_id = str(task_id or os.path.basename(package_dir))
    manifest_path = os.path.join(package_dir, "manifest.json")
    manifest = json_store.read_dict(manifest_path)
    if manifest is None:
        return _report(task_id, "skip", False, detail="manifest missing")
    mode = manifest.get("recording_mode")
    if mode == "log":
        return _report(task_id, "skip", False, detail="log recording has no training bag")
    if not force and bag_ok_on_disk(manifest, package_dir):
        return _report(task_id, "skip", True,
                       bag_name=existing_bag_name(manifest),
                       detail="already ok")
    if not manifest.get("record_video"):
        return _report(task_id, "skip", False,
                       detail="record_video off; no cerebellum frames")
    marker = _fresh_finalize_marker(package_dir, _now_ms())
    if marker:
        return _report(task_id, "skip", False,
                       detail="finalize active (%s); leave to it" % marker)

    # 1) tar 现物补账：收尾死在「写完 tar → 写 manifest」之间的包。
    tar_name = find_orphan_tar(package_dir, task_id) if mode != "collection" else None
    if tar_name:
        tar_path = os.path.join(package_dir, tar_name)
        block = {
            "schema": standard_bag.BAG_SCHEMA,
            "schema_version": standard_bag.BAG_SCHEMA_VERSION,
            "parser_tag": standard_bag.PARSER_VERIFIED_TAG,
            "ok": True,
            "bag_name": tar_name[:-4],
            "file": tar_name,
            "size_bytes": os.path.getsize(tar_path),
            "topics": {},
            "log_topics": {},
            "error": "",
            "repaired": "attach",
            "repaired_at_unix_ms": _now_ms(),
        }
        manifest["standard_bag"] = block
        files = dict(manifest.get("files") or {})
        files["standard_bag_tar"] = tar_name
        manifest["files"] = files
        json_store.write_json(manifest_path, manifest)
        return _report(task_id, "attach", True, bag_name=block["bag_name"],
                       size_bytes=block["size_bytes"])

    # 2) 重导：samples 从 state.json / frames 目录重建，走正常导出。
    samples, source = derive_samples(package_dir)
    if not samples:
        return _report(task_id, "skip", False,
                       detail="no state.json samples and no frames/ dirs")
    meta = standard_bag.build_standard_bag(
        package_dir,
        task_id,
        str(manifest.get("instruction") or ""),
        manifest.get("started_at_unix_ms"),
        samples,
        metadata={key: manifest.get(key) for key in
                  ("task", "detail", "run_mode", "vla_backend",
                   "card_id", "operator_id", "grounding_id")},
        ended_ms=manifest.get("ended_at_unix_ms"),
        include_source=mode == "collection",
    )
    if not meta.get("ok"):
        # 失败不落 manifest：落了 enqueue 会按「有 bag」入队再集体
        # 「tar missing」，比 404 更难看。状态留给下一次修复重试。
        return _report(task_id, "rebuild", False,
                       bag_name=str(meta.get("bag_name") or ""),
                       error=str(meta.get("error") or "build failed"),
                       detail="samples from %s" % source)
    meta = dict(meta)
    meta["repaired"] = "rebuild(%s)" % source
    meta["repaired_at_unix_ms"] = _now_ms()
    manifest["standard_bag"] = meta
    if meta.get("file"):
        files = dict(manifest.get("files") or {})
        files["standard_bag_tar"] = meta["file"]
        manifest["files"] = files
    # 收尾崩窗的 manifest 连 ended_at_unix_ms 都是空的：补导时同步补账，
    # 让 duration / 校验器也有正常输入（只补缺的，不改已有值）。
    if _int_or_none(manifest.get("ended_at_unix_ms")) is None:
        last_ts = max((_int_or_none(s.get("timestamp_unix_ms"))
                       for s in samples), default=None)
        if last_ts is not None:
            manifest["ended_at_unix_ms"] = last_ts
            started = _int_or_none(manifest.get("started_at_unix_ms"))
            if started is not None:
                manifest["duration_s"] = round(
                    max(0, last_ts - started) / 1000.0, 3)
    json_store.write_json(manifest_path, manifest)
    return _report(task_id, "rebuild", True,
                   bag_name=str(meta.get("bag_name") or ""),
                   size_bytes=int(meta.get("size_bytes") or 0),
                   detail="samples from %s (%d)" % (source, len(samples)))


def repair_tree(root, *, task_ids=None, dry_run=False):
    """整树扫描修复，返回 {"reports": [...], "counts": {...}}。

    dry_run：只诊断（attach 现不看大小、rebuild 只看 samples 能否重建）。
    """
    root = os.path.abspath(root)
    wanted = set(task_ids or [])
    reports = []
    counts = {"attach": 0, "rebuild": 0, "rebuild_fail": 0,
              "skip": 0, "ok_already": 0}
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    for name in names:
        package_dir = os.path.join(root, name)
        if not os.path.isdir(package_dir):
            continue
        if wanted and name not in wanted:
            continue
        manifest = json_store.read_dict(os.path.join(package_dir,
                                                     "manifest.json"))
        if manifest is None:
            continue
        if bag_ok_on_disk(manifest, package_dir):
            counts["ok_already"] += 1
            continue
        if dry_run:
            report = diagnose_package(package_dir, name, manifest)
            reports.append(report)
            counts["dry_" + report["action"]] = (
                counts.get("dry_" + report["action"], 0) + 1)
            continue
        report = repair_package(package_dir, name)
        reports.append(report)
        if report["action"] == "attach" and report["ok"]:
            counts["attach"] += 1
        elif report["action"] == "rebuild" and report["ok"]:
            counts["rebuild"] += 1
        elif report["action"] == "rebuild":
            counts["rebuild_fail"] += 1
        else:
            counts["skip"] += 1
    return {"root": root, "reports": reports, "counts": counts}


def diagnose_package(package_dir, task_id, manifest):
    """dry_run 用诊断：不动盘，只回答「会修成什么样」。"""
    if not manifest.get("record_video"):
        return _report(task_id, "skip", False, detail="record_video off")
    marker = _fresh_finalize_marker(package_dir, _now_ms())
    if marker:
        return _report(task_id, "skip", False,
                       detail="finalize active (%s)" % marker)
    tar_name = find_orphan_tar(package_dir, task_id)
    if tar_name:
        return _report(task_id, "attach", True, bag_name=tar_name[:-4],
                       size_bytes=os.path.getsize(
                           os.path.join(package_dir, tar_name)))
    samples, source = derive_samples(package_dir)
    if samples:
        return _report(task_id, "rebuild", True,
                       detail="samples from %s (%d)" % (source, len(samples)))
    return _report(task_id, "skip", False, detail="no frame data on disk")


def main(argv=None):
    import argparse
    import json
    parser = argparse.ArgumentParser(
        description="repair missing cerebellum standard bags in a "
                    "task_packages tree")
    parser.add_argument("root", help="task_packages root")
    parser.add_argument("--task", action="append", default=[],
                        help="只修指定 task_id（可多次）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只诊断不动盘")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)
    result = repair_tree(args.root, task_ids=args.task or None,
                         dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for report in result["reports"]:
            state = "OK " if report["ok"] else "BAD"
            print("%s %-7s %-24s %-10s %s %s"
                  % (state, report["action"], report["task_id"],
                     report["bag_name"] or "-",
                     report.get("size_bytes") or "-",
                     report.get("detail") or report.get("error") or ""))
        print("counts:", json.dumps(result["counts"], ensure_ascii=False))
    # rebuild_fail 计数给退出码：有真修坏的返回 1（skip 不算坏——那是
    # 「这个包本来就没数据」）。
    return 1 if result["counts"].get("rebuild_fail") else 0


if __name__ == "__main__":
    sys.exit(main())

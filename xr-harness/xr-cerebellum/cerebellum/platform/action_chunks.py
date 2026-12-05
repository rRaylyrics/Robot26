#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""动作块（action chunk）的校验、哈希、差异与短期存储。

为什么单独成模块：`motion_run` 的推理/执行两半（以及旧 `action_infer` / `action_execute`）共用同一套
「动作块是什么」的定义。机器人侧 `bridge._actions` 已经有一套逐行校验
（每行恰好 14 个有限浮点、非空），平台侧若另写一份，两处迟早漂移——所以本
模块把**校验语义**收在这里，机器人侧实现保持原样（它的错误信息被
`robot/tests/` 冻结），平台侧直接复用同一份规则。

一次推理产出的块不只是浮点数：Agent 要能回答「这批 chunks 是哪次推理来的、
用的是什么输入、后来有没有被改」。因此存储记录除 `actions` 外还带
`inputs` / `outputs` 摘要与时间戳，`diff()` 供 `action_execute` 标注
「哪些行被人工改过、改了多少」。

存储只做短期周转（默认 30 分钟 TTL）：Agent 在同一轮会话里推理完、改完、
回传执行，不需要长期持久化。清理是惰性的（读取时顺手删过期文件），避免
引入后台线程。

依赖纪律：仅 stdlib + 同级 json_store / data_root；严禁 import server
（循环依赖禁令），也刻意不 import 机器人包——平台镜像里机器人代码只在部分
部署中存在，本模块必须永远可导入。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time

import data_sources.json_store as json_store
from data_sources.data_root import data_path

#: 一条动作向量的维数：左臂 7（xyz + rpy + 夹爪）+ 右臂 7。与
#: motion/controller.py 的布局、RAP `left_xyz_rpy_gripper,right_xyz_rpy_gripper`
#: 契约一致，改这里等于改协议。
ACTION_DIMENSIONS = 14

#: 与 rap_discovery.execution_descriptor() 公布的 `action.layout` 同一句话。
ACTION_LAYOUT = "left_xyz_rpy_gripper,right_xyz_rpy_gripper"

CHUNKS_ROOT = data_path("action_chunks")
ACTION_ID_RE = re.compile(r"^act-[0-9a-f]{32}$")

#: 过期块的最长保留时间；`CEREBELLUM_ACTION_CHUNK_TTL_S` 覆盖。
DEFAULT_TTL_S = 1800.0


def chunk_ttl_s() -> float:
    """Resolve the on-disk retention window for stored chunks."""
    raw = os.environ.get("CEREBELLUM_ACTION_CHUNK_TTL_S", "").strip()
    if not raw:
        return DEFAULT_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TTL_S
    # 0 或负数等于「立刻过期」，那会让 action_id 机制失去意义；下限设 60s。
    return max(60.0, value)


def validate_action_chunks(chunks) -> list[list[float]]:
    """Normalize and validate a chunk list, or raise ValueError.

    Mirrors `bridge._actions` exactly: every row must hold exactly
    ACTION_DIMENSIONS finite floats, and the list must be non-empty.  Message
    wording is deliberately the robot-side wording so a caller that hits one
    layer and then the other sees the same sentence.
    """
    if not isinstance(chunks, (list, tuple)):
        raise ValueError("actions must be a list of action rows")
    if not isinstance(chunks, (list, tuple)) or not chunks:
        raise ValueError("actions must not be empty")
    output: list[list[float]] = []
    for index, action in enumerate(chunks):
        if not isinstance(action, (list, tuple)):
            raise ValueError(f"action {index} must be a list of numbers")
        try:
            values = [float(value) for value in action]
        except (TypeError, ValueError):
            raise ValueError(
                f"action {index} must contain only numbers") from None
        if len(values) != ACTION_DIMENSIONS:
            raise ValueError(
                f"action {index} must contain exactly {ACTION_DIMENSIONS} values")
        if not all(_finite(value) for value in values):
            raise ValueError(f"action {index} contains a non-finite value")
        output.append(values)
    return output


def _finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def chunks_sha256(chunks) -> str:
    """Stable digest over the exact numeric content of a chunk list."""
    payload = json.dumps(chunks, separators=(",", ":"), sort_keys=True,
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def new_action_id() -> str:
    """Platform-issued identifier for one inference record."""
    return "act-" + hashlib.sha256(
        f"{time.time_ns()}-{os.getpid()}-{id(object())}".encode()
    ).hexdigest()[:32]


def diff(original, edited) -> dict:
    """Describe how `edited` differs from `original`.

    Returns row-level provenance so an agent (or an auditor) can tell an
    untouched model chunk from a hand-edited one without re-running anything.
    Length changes are reported but not expanded row by row.
    """
    original_rows = [list(map(float, row)) for row in (original or [])]
    edited_rows = [list(map(float, row)) for row in (edited or [])]
    changed: list[int] = []
    max_delta = 0.0
    shared = min(len(original_rows), len(edited_rows))
    for index in range(shared):
        before, after = original_rows[index], edited_rows[index]
        if len(before) != len(after) or any(
                a != b for a, b in zip(before, after)):
            changed.append(index)
            for a, b in zip(before, after):
                delta = abs(a - b)
                if delta > max_delta:
                    max_delta = delta
    return {
        "original_sha256": chunks_sha256(original_rows),
        "chunks_sha256": chunks_sha256(edited_rows),
        "edited": bool(changed) or len(original_rows) != len(edited_rows),
        "changed_rows": len(changed),
        "changed_indices": changed,
        "max_abs_delta": max_delta,
        "original_count": len(original_rows),
        "action_count": len(edited_rows),
    }


# ---------------------------------------------------------------- storage ---

def _record_path(action_id: str) -> str:
    return os.path.join(CHUNKS_ROOT, f"{action_id}.json")


def _artifact_dir(action_id: str) -> str:
    return os.path.join(CHUNKS_ROOT, action_id)


def valid_action_id(action_id) -> bool:
    return isinstance(action_id, str) and bool(ACTION_ID_RE.match(action_id))


def save(record: dict) -> str:
    """Persist one inference record; returns its action_id."""
    action_id = record.get("action_id")
    if not valid_action_id(action_id):
        raise ValueError(f"invalid action_id: {action_id!r}")
    os.makedirs(CHUNKS_ROOT, exist_ok=True)
    stored = dict(record)
    stored["stored_at_unix_ms"] = int(time.time() * 1000)
    stored["expires_at_unix_ms"] = int(
        (time.time() + chunk_ttl_s()) * 1000)
    json_store.write_json(_record_path(action_id), stored, fsync=False)
    return action_id


def load(action_id: str) -> dict | None:
    """Read one record; returns None when missing or expired."""
    if not valid_action_id(action_id):
        return None
    record = json_store.read_dict(_record_path(action_id))
    if not record:
        return None
    expires = record.get("expires_at_unix_ms")
    if isinstance(expires, (int, float)) and expires < time.time() * 1000:
        prune(action_id)
        return None
    return record


def prune(action_id: str) -> None:
    """Best-effort removal of one record and its image artifacts."""
    if not valid_action_id(action_id):
        return
    for path in (_record_path(action_id),):
        try:
            os.unlink(path)
        except OSError:
            pass
    directory = _artifact_dir(action_id)
    try:
        for name in os.listdir(directory):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass
        os.rmdir(directory)
    except OSError:
        pass


def sweep() -> int:
    """Drop expired records; returns how many were removed.

    Called opportunistically from save() so the store cannot grow without a
    background thread and without a deployment cron.
    """
    removed = 0
    try:
        names = os.listdir(CHUNKS_ROOT)
    except OSError:
        return 0
    now_ms = time.time() * 1000
    for name in names:
        if not name.endswith(".json"):
            continue
        action_id = name[:-len(".json")]
        if not valid_action_id(action_id):
            continue
        record = json_store.read_dict(_record_path(action_id))
        expires = (record or {}).get("expires_at_unix_ms")
        if isinstance(expires, (int, float)) and expires < now_ms:
            prune(action_id)
            removed += 1
    return removed


def artifact_dir(action_id: str) -> str:
    """Directory holding the images that fed one inference."""
    return _artifact_dir(action_id)


__all__ = [
    "ACTION_DIMENSIONS",
    "ACTION_LAYOUT",
    "CHUNKS_ROOT",
    "artifact_dir",
    "chunk_ttl_s",
    "chunks_sha256",
    "diff",
    "load",
    "new_action_id",
    "prune",
    "save",
    "sweep",
    "valid_action_id",
    "validate_action_chunks",
]

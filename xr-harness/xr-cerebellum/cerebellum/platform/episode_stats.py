#!/usr/bin/env python3
"""数采人效账本（episode_stats）：上传成功即记账，删除数据也不丢时长。

背景
----
数采部署按「操作员 × 采集时长」考核（2026-09-16 用户需求）。时长与署名
原本只落在本机包内 manifest.json——磁盘水位（recordings.
enforce_recordings_watermark）删 tar 不伤它们，但整包删除 / 换机重装后
人效账就没了。对齐 upstream recorder 的做法（PdProcess 上报
EPISODE_UPLOADED：删除可能发生之前就把 duration/operator 报到服务端），
本模块挂在「上传成功」这个安全时点（水位删 tar 的前置条件正是上传审计
ok=true，时序上账本永远先于删除落盘）：

1. 本地 append-only 账本 <RECORDINGS_ROOT>/episode_stats.jsonl：每包一行、
   KB 级。水位回收只动 <root>/<task_id>/ 包目录内部的产物文件，账本在
   root 顶层、永远不删——机器没配云端上报也有完整人效账；
2. 可选云端上报（配置文件存在才启用）：POST 一条 EPISODE_UPLOADED 语义
   的事件。上报失败不丢账——成功标记独立落 episode_stats.reported.jsonl，
   未报的行由 resend_pending 补发（平台启动时一轮 + 记账失败后的节流补发，
   间隔 ≥5 min）。

调用方是 upload_queue.drain_once 的成功分支（旁路、绝不影响上传状态机）；
幂等键 = task_id（缺省回退 bag_name），「重传」路径不会重复落行。

通过 CEREBELLUM_EPISODE_STATS_CONFIG 指向自有服务的私有 JSON 配置：

    {
      "url": "https://pd.example.com/api/device/episode/uploaded",
      "device_sn": "robot-001",   # 可选；缺省 hostname
      "token": "..."              # 可选；Authorization: Bearer
    }

未配置 = 纯本地模式（正常形态，不算错误）。上报 body 字段对齐 upstream
PD 的 EPISODE_UPLOADED：event / source_type / device_sn / task_id /
bag_name / operator_id / card_id / duration_s /
collected_start|end_unix_ms / size_bytes / remote / uploaded_at_unix_ms。
"""

from __future__ import annotations

import json
import os

from data_sources.data_root import data_path
import socket
import threading
import time

# 账本 root 优先级：显式参数 > CEREBELLUM_EPISODE_STATS_LEDGER_ROOT >
# CEREBELLUM_RECORDINGS_ROOT（与 recordings.py 同 env 同缺省）。
_DEFAULT_LEDGER_ROOT = data_path("task_packages")
_LEDGER_NAME = "episode_stats.jsonl"
_REPORTED_NAME = "episode_stats.reported.jsonl"

_DEFAULT_TIMEOUT_S = 10.0
_RESEND_ROUND_LIMIT = 200
# 记账失败后的补发节流：补发线程最多每 5 min 起一轮。
_RESEND_MIN_INTERVAL_S = 300.0

# check-then-append 与补报的全局串行锁（多 drain 线程 / worker 并发记账）。
_LEDGER_LOCK = threading.Lock()
_resend_state = {"last_s": 0.0}


def _env_str(name, default=""):
    raw = os.environ.get(name, "").strip()
    return raw or default


def _now_ms():
    return int(time.time() * 1000)


def _ledger_root():
    root = _env_str("CEREBELLUM_EPISODE_STATS_LEDGER_ROOT")
    if root:
        return root
    return _env_str("CEREBELLUM_RECORDINGS_ROOT", _DEFAULT_LEDGER_ROOT)


def _ledger_paths(root=None):
    base = root if root is not None else _ledger_root()
    return (os.path.join(base, _LEDGER_NAME),
            os.path.join(base, _REPORTED_NAME))


def read_ledger(root=None):
    """账本全量行（dict 列表）；给运维 / 测试读，坏行跳过。"""
    ledger, _ = _ledger_paths(root)
    return _read_jsonl(ledger)


def resolve_stats_config():
    """Read the explicitly configured reporting endpoint, if any."""
    path = _env_str("CEREBELLUM_EPISODE_STATS_CONFIG")
    if not path or not os.path.isfile(path):
        return None, path
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return None, path
    return (config if isinstance(config, dict) else None), path


def _read_jsonl(path):
    rows = []
    if not os.path.isfile(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # 崩溃残留的半截行
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _append_jsonl(path, row):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False,
                                separators=(",", ":")) + "\n")


def _row_key(row):
    return str(row.get("task_id") or row.get("bag_name") or "")


def _manifest_of(package_dir):
    """包 manifest（人效字段的权威来源）；文件不存在返回 None（不记账），
    JSON 坏按空 dict（仍记一行，字段置空）。"""
    path = os.path.join(str(package_dir), "manifest.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _device_sn(config):
    sn = str((config or {}).get("device_sn") or "").strip()
    if sn:
        return sn
    try:
        return socket.gethostname()
    except OSError:
        return ""


def _report_body(row, device_sn):
    body = {
        "event": "EPISODE_UPLOADED",
        "source_type": "device",
        "device_sn": device_sn,
    }
    for key in ("task_id", "bag_name", "operator_id", "card_id",
                "duration_s", "size_bytes", "remote"):
        body[key] = row.get(key)
    # 起止时刻沿用 upstream PD 的 collected_* 命名（人效统计按采集窗口算）。
    body["collected_start_unix_ms"] = row.get("started_at_unix_ms")
    body["collected_end_unix_ms"] = row.get("ended_at_unix_ms")
    body["uploaded_at_unix_ms"] = row.get("uploaded_at_unix_ms")
    return body


def _post_report(config, body, timeout_s=None):
    """POST 一条事件；返回 (ok, error)。任何异常都吞成 error 文本。"""
    import urllib.error
    import urllib.request
    url = str(config.get("url") or "").strip()
    if not url:
        return False, "config missing url"
    raw_timeout = (timeout_s if timeout_s is not None
                   else _env_str("CEREBELLUM_EPISODE_STATS_TIMEOUT_S"))
    try:
        timeout = float(raw_timeout) if raw_timeout else _DEFAULT_TIMEOUT_S
    except ValueError:
        timeout = _DEFAULT_TIMEOUT_S
    headers = {"Content-Type": "application/json"}
    token = str(config.get("token") or "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        return False, "http %d" % int(exc.code)
    except Exception as exc:  # noqa: BLE001 - 上报失败不丢账
        return False, "%s: %s" % (type(exc).__name__, exc)
    if 200 <= status < 300:
        return True, ""
    return False, "http %d" % status


def record_upload_success(package_dir, task_id=None, bag_name=None, *,
                          size_bytes=None, remote="", root=None,
                          config=None):
    """上传成功的人效记账入口：先落本地账本，再尽力云端上报。

    返回 {recorded, reason, reported, report_error}，绝不抛异常——本函数
    跑在上传 worker 的旁路上，任何故障都不能击穿上传状态机。
    package_dir 没有 manifest.json 时整体 no-op（人效字段无来源；也让
    上传队列的单测包不会在真实 /data 落脏行）。"""
    summary = {"recorded": False, "reason": "",
               "reported": False, "report_error": ""}
    try:
        package_dir = str(package_dir)
        task_id = str(task_id).strip() if task_id else ""
        bag_name = str(bag_name or "")
        manifest = _manifest_of(package_dir)
        if manifest is None:
            summary["reason"] = "no_manifest"
            return summary
        task_id_value = task_id or str(manifest.get("task_id") or "") or None
        key = str(task_id_value or bag_name)
        if not key:
            summary["reason"] = "no_identity"
            return summary
        ledger, reported_path = _ledger_paths(root)
        row = None
        with _LEDGER_LOCK:
            existing = {_row_key(r) for r in _read_jsonl(ledger)}
            if key in existing:
                summary["recorded"] = True
                summary["reason"] = "duplicate"
            else:
                row = {
                    "task_id": task_id_value,
                    "bag_name": bag_name,
                    "operator_id": manifest.get("operator_id"),
                    "card_id": manifest.get("card_id"),
                    "duration_s": manifest.get("duration_s"),
                    "started_at_unix_ms": manifest.get("started_at_unix_ms"),
                    "ended_at_unix_ms": manifest.get("ended_at_unix_ms"),
                    "size_bytes": size_bytes,
                    "remote": remote,
                    "package_dir": package_dir,
                    "uploaded_at_unix_ms": _now_ms(),
                }
                _append_jsonl(ledger, row)
                summary["recorded"] = True
            if row is None:
                # duplicate：取回原行（重传场景下仍要补报上一次没报成的）。
                row = next((r for r in _read_jsonl(ledger)
                            if _row_key(r) == key), None)

        cfg = config
        if cfg is None:
            cfg, _ = resolve_stats_config()
        if not (isinstance(cfg, dict) and str(cfg.get("url") or "").strip()):
            return summary  # 纯本地模式（未配置不算错误）
        device_sn = _device_sn(cfg)
        reported_keys = {_row_key(r) for r in _read_jsonl(reported_path)}
        if key in reported_keys:
            summary["reported"] = True
            summary["reason"] = summary["reason"] or "already_reported"
            return summary
        ok, error = _post_report(cfg, _report_body(row, device_sn))
        summary["reported"] = ok
        summary["report_error"] = error
        if ok:
            with _LEDGER_LOCK:
                _append_jsonl(reported_path, {
                    "task_id": key,
                    "reported_at_unix_ms": _now_ms(),
                })
        else:
            _maybe_resend_async()
        return summary
    except Exception as exc:  # noqa: BLE001 - 旁路记账绝不外溢
        summary["reason"] = "%s: %s" % (type(exc).__name__, exc)
        return summary


def resend_pending(root=None, config=None, limit=_RESEND_ROUND_LIMIT):
    """补报账本里未成功上报的行（平台启动 + 记账失败后的节流补发共用）。

    返回 {considered, reported, failed, remaining}，绝不抛。无配置直接
    返回零值（纯本地模式无事可做）。"""
    out = {"considered": 0, "reported": 0, "failed": 0, "remaining": 0}
    try:
        cfg = config
        if cfg is None:
            cfg, _ = resolve_stats_config()
        if not (isinstance(cfg, dict) and str(cfg.get("url") or "").strip()):
            return out
        ledger, reported_path = _ledger_paths(root)
        rows = _read_jsonl(ledger)
        reported_keys = {_row_key(r) for r in _read_jsonl(reported_path)}
        pending = [r for r in rows
                   if _row_key(r) and _row_key(r) not in reported_keys]
        out["remaining"] = len(pending)
        device_sn = _device_sn(cfg)
        for row in pending[:max(0, int(limit))]:
            out["considered"] += 1
            ok, _error = _post_report(cfg, _report_body(row, device_sn))
            if ok:
                with _LEDGER_LOCK:
                    _append_jsonl(reported_path, {
                        "task_id": _row_key(row),
                        "reported_at_unix_ms": _now_ms(),
                    })
                out["reported"] += 1
                out["remaining"] -= 1
            else:
                out["failed"] += 1
    except Exception as exc:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    return out


def _maybe_resend_async():
    """上报失败后的节流补发：≥5 min 一轮，后台线程跑，绝不阻塞调用方。

    补发线程不带 root/config（用 env / 默认路径解析）——生产单一 root 下
    与记账路径一致；测试环境无配置文件时补发直接零值返回。"""
    now = time.time()
    if now - _resend_state["last_s"] < _RESEND_MIN_INTERVAL_S:
        return
    _resend_state["last_s"] = now
    try:
        thread = threading.Thread(target=resend_pending,
                                  name="episode-stats-resend", daemon=True)
        thread.start()
    except Exception:  # noqa: BLE001 - 起线程失败只是少一次补发
        pass

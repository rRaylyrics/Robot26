#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""动作域：把「推理」与「执行」拆成两个原子操作。

为什么要有这一域：平台历史上只有 `POST /run` 一条发车路径——进入
`motion_loop.py` 后，推理与执行在子进程内一体完成（`bridge.vla_infer_and_execute`）。
Agent 因此拿不到「这一次推理的完整输入输出」，也无法把改过的 chunks 递回来。
这里把两半拆开：

* `_action_infer_direct`：**只推理，绝不发车**。复用机器人包里的
  `vla.infer_action_chunk`（与 `motion_loop` 每拍调用的是同一个函数、同一份
  profile），但绝不为单次推理去 spawn `motion_loop`——那会执行动作。
* `_action_execute`：**执行外部给定（含 Agent 改过的）chunks**。复用
  `RobotRpc.execute_action_chunk`——它**不**锚定实时位姿（与
  `bridge.vla_execute_prepared` 的语义不同：后者先读实时位姿再流式下发）。
  语义务必区分：`action_execute` 执行的是「绝对值轨迹」而非「相对当前位姿的偏移」。

观测口径（docs/时间对齐原则.md）：送给模型的帧必须是「这一拍模型真的会看到
的帧」，`t_frame` 取自帧自身的 `timestamp_unix_ms`（帧产生时刻），绝不用读取
时刻冒充；读取时刻另外记在 `read_unix_ms`。空闲时用 `_obs_payload()` 的缓存
帧，在飞 run 时观测缓存同样由 motion_loop 之外的订阅点喂满——两者同源。

依赖纪律：只经 `_srv()` 延迟取 server 侧工具（server 会 import 本模块，模块级
反向依赖会成环）；机器人包按需 import（平台镜像里机器人代码只在部分部署中
存在，缺它时必须给出可读错误而不是 ImportError 崩溃）。
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import copy
from contextlib import contextmanager, nullcontext
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid

import action_chunks
import grasp_contact
import system0 as system0_profiles
from system0_devices import execution_id

__all__ = [
    '_action_infer_direct',
    '_action_execute_direct',
    '_action_run_direct',
    '_action_record_payload',
    '_action_backend_payload',
    'lookup_action_execution',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


#: 推理入参的硬上限，与 vla.infer_action_chunk 的校验一致（提前在平台侧挡住，
#: 免得把 4MB 的请求体先搬一遍再被拒）。
_INSTRUCTION_MAX = 1000
_TIMEOUT_MAX_S = 1800.0
_IMAGE_QUALITY_RANGE = (1, 100)
MAX_ACTION_STEPS_LIMIT = 512

#: 与 cerebellum_robot.vla_profile.FIRST_FRAME_SOURCE 同值；本模块在导入期
#: 不碰机器人包（平台镜像可能没有它），因此这里复制常量而不是 import。
FIRST_FRAME_SOURCE = "task_first_frame"

#: 三路 inline JPEG 常见 4~5MB，超过这个体积 MCP host 往往直接截断响应——
#: 超过就降级为 refs 并写 warning（计划 §风险 2）。
INLINE_BUDGET_BYTES = 3 * 1024 * 1024


class ActionError(ValueError):
    """Bad request or unavailable prerequisite; carries an HTTP status."""

    def __init__(self, message, *, status=400, code="invalid_request"):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)


def _require_system0_selection():
    """Refuse direct/inference motion when a stale provider is selected.

    The registry-level gate keeps read/Web endpoints available; this guard is
    what prevents a normal direct action from silently resolving the env/default
    endpoint after the selected provider disappeared or changed.
    """
    error = str(
        getattr(_srv(), "SYSTEM0_SELECTION_ERROR", "") or "").strip()
    if error:
        raise ActionError(
            "System0 选择已失效，已拒绝动作；请在 /system0 显式重选："
            + error,
            status=409,
            code="system0_selection_invalid",
        )


# ------------------------------------------------------------------ robot ---

# ---- 直驱动作台账（2026-10-26 现场评估）--------------------------------
# 直驱模式（motion_run action/infer/execute）没有 run 生命周期，因此不进
# tasks/mail/events/录制包——Agent 事后无法对账。这里落一份轻量动作流水：
# 每条只记 action_id/指令/结果/命令墙钟（KB 级），随 event 面通过
# platform_read(sections="actions") 暴露，不伪装成任务台账。
_ACTION_JOURNAL_LOCK = threading.Lock()
_ACTION_JOURNAL_MAX_BYTES = 8 * 1024 * 1024


def _journal_path() -> str:
    try:
        from data_sources.data_root import data_path
        return data_path("action_journal.jsonl")
    except Exception:  # noqa: BLE001 - 极端部署下退临时目录
        return os.path.join(os.environ.get("TMPDIR") or "/tmp",
                            "cerebellum-action-journal.jsonl")


def _journal(mode: str, *, action_id: str = "", instruction: str = "",
             ok: bool = True, executed_steps=None, control_dt_s=None,
             first_command_unix_ms=None, last_command_unix_ms=None,
             timing=None, extra=None, task_id: str = "",
             request_id: str = "", executed=None, outcome: str = "",
             terminal: bool | None = None, status: str = "",
             error: str = "", runtime: str = "",
             result_summary=None) -> None:
    """Append one direct-action record (best effort; never breaks the call).

    The same row is the durable local receipt for an execute:
    ``action_status`` can resolve a platform ``action_id``/``request_id`` after
    the call returns, without pretending an inference-only record was executed.
    ``executed`` is intentionally tri-state (True/False/None) so an unknown
    post-dispatch outcome is not reported as a clean pre-dispatch failure.
    """
    entry = {
        "at_unix_ms": int(time.time() * 1000),
        "mode": mode,
        "source": "direct",
        # 统一事件流按 task_id 归并：直驱若挂在某个 run 上（task_id 给了），
        # 这条动作就该出现在那个 run 的时间轴里，而不是只有旁路台账。
        "task_id": task_id or None,
        "action_id": action_id or None,
        "request_id": request_id or None,
        "instruction": (instruction or "")[:200] or None,
        "ok": bool(ok),
        "status": status or None,
        "executed": executed,
        "outcome": outcome or None,
        "terminal": terminal,
        "error": (error or "")[:500] or None,
        "runtime": runtime or None,
        "result": result_summary,
        "executed_steps": executed_steps,
        "control_dt_s": control_dt_s,
        "first_command_unix_ms": first_command_unix_ms or None,
        "last_command_unix_ms": last_command_unix_ms or None,
        "timing": timing,
        **({"extra": extra} if extra else {}),
    }
    entry.setdefault("ts_unix_ms", int(time.time() * 1000))
    path = _journal_path()
    try:
        import json as _json
        with _ACTION_JOURNAL_LOCK:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            try:
                if os.path.getsize(path) > _ACTION_JOURNAL_MAX_BYTES:
                    with open(path, encoding="utf-8") as handle:
                        tail = handle.readlines()[-2000:]
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.writelines(tail)
            except OSError:
                pass
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(_json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 台账是增强，不影响动作
        pass


def read_action_journal(*, limit: int = 20, offset: int = 0) -> dict:
    """最近直驱动作记录（新→旧），供 platform_read(sections="actions")。"""
    import json as _json
    path = _journal_path()
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(_json.loads(line))
                except ValueError:
                    continue
    except OSError:
        rows = []
    total = len(rows)
    rows.reverse()
    start = max(0, int(offset or 0))
    end = start + max(1, min(int(limit or 20), 200))
    return {"ok": True, "rows": rows[start:end], "total": total,
            "path": path}


# ---- 直驱执行幂等台账（MaaS-1017）---------------------------------------
# 执行不是「再推理一次」：一次 confirm 若因超时重试而重复下发，机械臂就会
# 真正走两遍。幂等键/终态放在独立的小型 SQLite 台账里，和可轮转的动作审计
# journal 解耦：UNIQUE claim 在调用任何 actuator RPC 之前 COMMIT，读取/写入
# 失败一律 fail closed（503 idempotency_unavailable），绝不把「查不到」当成
# 「没执行过」。
#
# * 键：显式 request_id 优先；否则 action_id 提供默认幂等。request_id 同时是
#   别名：带 action_id 首次执行生成的回执 request_id，可以原样回传重放。
# * 绑定：键绑定有效 chunks/target/节拍/插值/指令；同键不同载荷 → 409。
# * 时序：preview、守卫/停止检查、预下发拒绝不写台账；真正下发给 robot 之前
#   先持久化 dispatched。终态写入失败时保留 dispatched，响应如实回不确定。
# * 动作审计 journal 仍只做普通审计（best effort），不承担幂等判断，也不再
#   存整份回执 JSON。
_EXECUTION_LOCK = threading.Lock()
_EXECUTION_SOURCE = "action_idempotency_db"
_EXECUTION_RECEIPT_MAX_CHARS = 8192
_EXECUTION_COLUMNS = (
    "claim_key", "request_id", "action_id", "idempotency_source",
    "payload_digest", "status", "ok", "http_status", "code",
    "receipt_json", "created_unix_ms", "updated_unix_ms",
)
_EXECUTION_SELECT = ", ".join(_EXECUTION_COLUMNS)
_EXECUTION_RECEIPT_KEYS = (
    "execution_id", "request_id", "action_id", "idempotency_key",
    "idempotency_source", "status", "ok", "executed", "dispatched",
    "chunks_sha256", "rows", "target", "started_unix_ms",
    "finished_unix_ms", "latency_ms", "http_status", "code", "error",
    "message", "result_ok", "executed_steps",
)


def _execution_db_path() -> str:
    try:
        from data_sources.data_root import data_path
        return data_path("action_idempotency.sqlite3")
    except Exception:  # noqa: BLE001 - extreme deploy fallback
        return os.path.join(os.environ.get("TMPDIR") or "/tmp",
                            "cerebellum-action-idempotency.sqlite3")


def _execution_close(conn):
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _execution_connect():
    """Open/create the durable claim ledger, or raise a hard 503."""
    path = _execution_db_path()
    conn = None
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS direct_execute_claims ("
            "claim_key TEXT PRIMARY KEY,"
            "request_id TEXT NOT NULL UNIQUE,"
            "action_id TEXT,"
            "idempotency_source TEXT NOT NULL DEFAULT '',"
            "payload_digest TEXT NOT NULL,"
            "status TEXT NOT NULL,"
            "ok INTEGER NOT NULL DEFAULT 0,"
            "http_status INTEGER NOT NULL DEFAULT 0,"
            "code TEXT,"
            "receipt_json TEXT,"
            "created_unix_ms INTEGER NOT NULL,"
            "updated_unix_ms INTEGER NOT NULL"
            ")")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS direct_execute_action_idx "
            "ON direct_execute_claims(action_id)")
        # Durable companion for the in-process preview ticket.  A direct
        # preview under an explicit policy must stay enforceable across a
        # unified-app restart: the ticket is recalled instead of silently
        # falling back to built-in, and a disappeared/changed policy is still
        # rejected on the first confirm.  Rows are bounded like the in-memory
        # ledger and expire with the same TTL.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS action_policy_previews ("
            "preview_key TEXT PRIMARY KEY,"
            "fingerprint TEXT NOT NULL,"
            "policy_id TEXT NOT NULL,"
            "policy_version TEXT NOT NULL,"
            "policy_source TEXT,"
            "policy_selected INTEGER NOT NULL DEFAULT 0,"
            "action_id TEXT,"
            "request_id TEXT,"
            "created_unix_ms INTEGER NOT NULL,"
            "expires_unix_ms INTEGER NOT NULL"
            ")")
        return conn
    except (sqlite3.Error, OSError) as exc:
        _execution_close(conn)
        raise ActionError(
            "执行幂等台账不可用，拒绝在无法持久化的情况下下发运动："
            f"{type(exc).__name__}: {exc}",
            status=503,
            code="idempotency_unavailable",
        ) from exc


def _execution_key(req, action_id):
    """Resolve (ledger key, source, explicit request_id) for one execution."""
    request_id = _text(req.get("request_id"), name="request_id", limit=128)
    if request_id:
        return "request:" + request_id, "request_id", request_id
    if action_id:
        return "action:" + action_id, "action_id", ""
    return "", "", ""


def _execution_fingerprint(preview, *, action_id, instruction):
    """Digest the effective payload a key is allowed to execute exactly once."""
    target = preview.get("target") if isinstance(preview.get("target"), dict) else {}
    payload = {
        "version": 1,
        "action_id": action_id or None,
        "chunks_sha256": preview.get("chunks_sha256"),
        "rows": preview.get("rows"),
        "layout": preview.get("layout"),
        "target": target,
        "control_dt_s": preview.get("control_dt_s"),
        "interpolation": preview.get("effective_interpolation"),
        "interpolation_mode": preview.get("interpolation_mode"),
        "instruction": instruction or None,
    }
    policy = preview.get("action_policy")
    if isinstance(policy, dict) and policy:
        # 只有真的选中了动作策略时才进指纹：默认路径的 payload 与历史逐字节
        # 一致，旧 claim 的幂等重放不受影响；同一幂等键换策略/换版本执行 → 409，
        # 插件选定的结果不会与已确认参数脱钩。
        payload["action_policy"] = policy
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _execution_row(row):
    if row is None:
        return None
    data = dict(zip(_EXECUTION_COLUMNS, row))
    try:
        receipt = json.loads(data.pop("receipt_json") or "{}")
    except (TypeError, ValueError):
        receipt = {}
    data["receipt"] = receipt if isinstance(receipt, dict) else {}
    return data


def _execution_select(conn, *, key="", request_id=""):
    by_key = by_request = None
    if key:
        by_key = _execution_row(conn.execute(
            f"SELECT {_EXECUTION_SELECT} FROM direct_execute_claims "
            "WHERE claim_key=?", (key,)).fetchone())
    if request_id:
        by_request = _execution_row(conn.execute(
            f"SELECT {_EXECUTION_SELECT} FROM direct_execute_claims "
            "WHERE request_id=?", (request_id,)).fetchone())
    if (by_key is not None and by_request is not None
            and by_key["claim_key"] != by_request["claim_key"]):
        raise ActionError(
            "幂等台账中的 key 与 request_id 指向不同执行，拒绝下发",
            status=503,
            code="idempotency_unavailable",
        )
    return by_key or by_request


def _execution_lookup(key, request_id=""):
    """Latest committed claim for this key or request_id alias."""
    if not key and not request_id:
        return None
    conn = _execution_connect()
    try:
        return _execution_select(conn, key=key, request_id=request_id)
    except ActionError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise ActionError(
            "执行幂等台账读取失败，拒绝在无法确认是否已执行时下发运动："
            f"{type(exc).__name__}: {exc}",
            status=503,
            code="idempotency_unavailable",
        ) from exc
    finally:
        _execution_close(conn)


def _execution_assert_digest(claim, fingerprint):
    if claim.get("payload_digest") == fingerprint:
        return
    previous = str(claim.get("request_id") or "").strip() or "unknown"
    raise ActionError(
        "同一幂等键已用于不同的执行参数（原 request_id="
        f"{previous}）；本次未下发。若确实要执行这份新内容，请提供新的 request_id。",
        status=409,
        code="idempotency_conflict",
    )


def _execution_claim(key, *, source, request_id, fingerprint, action_id,
                     instruction, chunks_sha256=None, target=None):
    """Durably claim a key before the RPC; return an existing claim if present."""
    if not key:
        return None
    with _EXECUTION_LOCK:
        conn = _execution_connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            previous = _execution_select(conn, key=key, request_id=request_id)
            if previous is not None:
                conn.execute("COMMIT")
                _execution_assert_digest(previous, fingerprint)
                return previous
            now = int(time.time() * 1000)
            conn.execute(
                "INSERT INTO direct_execute_claims ("
                "claim_key, request_id, action_id, idempotency_source,"
                "payload_digest, status, ok, http_status, code, receipt_json,"
                "created_unix_ms, updated_unix_ms"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, request_id, action_id or None, source, fingerprint,
                 "dispatched", 0, 409, "execution_uncertain", None,
                 now, now))
            conn.execute("COMMIT")
            return None
        except ActionError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except sqlite3.IntegrityError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                previous = _execution_select(conn, key=key,
                                             request_id=request_id)
            except (sqlite3.Error, OSError) as exc:
                raise ActionError(
                    "执行幂等台账不可用，拒绝下发运动："
                    f"{type(exc).__name__}: {exc}",
                    status=503,
                    code="idempotency_unavailable",
                ) from exc
            if previous is None:
                raise ActionError(
                    "执行幂等台账无法确认 claim，拒绝下发运动",
                    status=503,
                    code="idempotency_unavailable",
                )
            _execution_assert_digest(previous, fingerprint)
            return previous
        except (sqlite3.Error, OSError) as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise ActionError(
                "执行幂等台账写入失败，拒绝在无法持久化 claim 时下发运动："
                f"{type(exc).__name__}: {exc}",
                status=503,
                code="idempotency_unavailable",
            ) from exc
        finally:
            _execution_close(conn)


def _execution_receipt_json(receipt):
    """Bound the stored terminal receipt; compact claims never expire."""
    compact = {key: receipt.get(key) for key in _EXECUTION_RECEIPT_KEYS
               if key in receipt}
    if isinstance(compact.get("message"), str):
        compact["message"] = compact["message"][:500]
    if isinstance(compact.get("error"), str):
        compact["error"] = compact["error"][:500]
    text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(text) > _EXECUTION_RECEIPT_MAX_CHARS:
        compact = {key: compact.get(key) for key in (
            "execution_id", "request_id", "action_id", "status", "ok",
            "executed", "dispatched", "http_status", "code", "message",
            "error")}
        compact["message"] = str(compact.get("message") or "")[:200]
        compact["error"] = str(compact.get("error") or "")[:200]
        compact["truncated"] = True
        text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    return text


def _execution_record_terminal(key, *, status, ok, http_status, code, receipt):
    """Commit the terminal receipt while keeping the dispatched claim row."""
    if not key:
        return
    with _EXECUTION_LOCK:
        conn = _execution_connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE direct_execute_claims SET status=?, ok=?, http_status=?,"
                " code=?, receipt_json=?, updated_unix_ms=? WHERE claim_key=?",
                (status, 1 if ok else 0, int(http_status), code or None,
                 _execution_receipt_json(receipt), int(time.time() * 1000),
                 key))
            if cursor.rowcount != 1:
                raise ActionError(
                    "执行幂等台账缺少已提交的 dispatched 记录，终态未落盘",
                    status=503,
                    code="idempotency_unavailable",
                )
            conn.execute("COMMIT")
        except ActionError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except (sqlite3.Error, OSError) as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise ActionError(
                "执行幂等台账终态写入失败："
                f"{type(exc).__name__}: {exc}",
                status=503,
                code="idempotency_unavailable",
            ) from exc
        finally:
            _execution_close(conn)


def _execution_receipt(claim):
    """Stable receipt shape shared by replay responses and action_status."""
    receipt = copy.deepcopy(claim.get("receipt") or {})
    status = str(claim.get("status") or "dispatched")
    receipt.update({
        "execution_id": receipt.get("execution_id") or claim.get("request_id"),
        "request_id": claim.get("request_id"),
        "action_id": claim.get("action_id"),
        "idempotency_key": claim.get("claim_key"),
        "idempotency_source": claim.get("idempotency_source"),
        "status": status,
        "ok": bool(claim.get("ok")),
        "dispatched": True,
        "at_unix_ms": claim.get("created_unix_ms"),
        "http_status": claim.get("http_status"),
        "code": claim.get("code"),
    })
    if status == "dispatched":
        receipt.update({"ok": False, "executed": None, "dispatched": True})
    return receipt


def lookup_action_execution(*, action_id="", request_id=""):
    """Durable/local lookup for a direct ``motion_run(mode=execute)`` receipt.

    Integration point for ``motion_action(action_status)``.  The SQLite claim
    ledger is the index (UNIQUE ``request_id`` alias + ``action_id`` index);
    newest claim wins.  ``status`` is ``dispatched`` (no terminal receipt yet,
    do **not** re-execute), ``succeeded``, ``failed`` or ``uncertain``.
    ``terminal=False`` means ambiguous/possibly moving.

    On storage failure this returns ``ok=False`` with
    ``status="unavailable"``: that is *not* proof of absence and must never be
    used to authorize another dispatch.
    """
    action_id = str(action_id or "").strip()
    request_id = str(request_id or "").strip()
    if not action_id and not request_id:
        return {"ok": False, "found": False,
                "error": "需要 action_id 或 request_id"}
    conn = None
    try:
        conn = _execution_connect()
        clauses = []
        params = []
        if action_id:
            clauses.append("action_id=?")
            params.append(action_id)
        if request_id:
            clauses.append("request_id=?")
            params.append(request_id)
        row = conn.execute(
            f"SELECT {_EXECUTION_SELECT} FROM direct_execute_claims "
            "WHERE " + " AND ".join(clauses)
            + " ORDER BY created_unix_ms DESC, rowid DESC LIMIT 1",
            tuple(params)).fetchone()
        claim = _execution_row(row)
    except (ActionError, sqlite3.Error, OSError) as exc:
        return {
            "ok": False,
            "found": False,
            "source": _EXECUTION_SOURCE,
            "status": "unavailable",
            "terminal": False,
            "error": str(exc),
        }
    finally:
        _execution_close(conn)
    if claim is None:
        return {"ok": True, "found": False, "source": _EXECUTION_SOURCE,
                "action_id": action_id or None,
                "request_id": request_id or None}
    receipt = _execution_receipt(claim)
    status = str(receipt.get("status") or "unknown")
    return {
        "ok": True,
        "found": True,
        "source": _EXECUTION_SOURCE,
        "action_id": receipt.get("action_id"),
        "request_id": receipt.get("request_id"),
        "idempotency_key": receipt.get("idempotency_key"),
        "idempotency_source": receipt.get("idempotency_source"),
        "status": status,
        "terminal": status in {"succeeded", "failed", "uncertain"},
        "receipt": receipt,
        "at_unix_ms": receipt.get("at_unix_ms"),
    }


def _normalise_historical_receipt(row: dict) -> dict:
    """Normalize a pre-SQLite or journal-only execute row truthfully."""
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    status = str(row.get("status") or extra.get("execution_status")
                 or extra.get("status") or "").strip().lower()
    if not status:
        status = "succeeded" if row.get("ok") else "failed"
    executed = row.get("executed")
    if "executed" not in row and "executed" in extra:
        executed = extra.get("executed")
    if executed is None and status in {"succeeded", "failed"}:
        executed = True
    outcome = str(row.get("outcome") or extra.get("outcome") or "").strip().lower()
    if not outcome:
        outcome = ("terminal" if status in {"succeeded", "failed", "cancelled"}
                   else "unknown")
    terminal = row.get("terminal")
    if terminal is None:
        terminal = status in {"succeeded", "failed", "cancelled"}
    request_id = (row.get("request_id") or extra.get("request_id")
                  or extra.get("idempotency_key") or "")
    return {
        "source": "direct_action_journal",
        "action_id": row.get("action_id"),
        "request_id": request_id or None,
        "status": status,
        "ok": row.get("ok"),
        "executed": executed,
        "dispatched": bool(row.get("dispatched", True)),
        "outcome": outcome,
        "terminal": bool(terminal),
        "error": row.get("error") or extra.get("error"),
        "started_unix_ms": row.get("started_unix_ms") or row.get("at_unix_ms"),
        "finished_unix_ms": row.get("finished_unix_ms") or row.get("at_unix_ms"),
        "executed_steps": row.get("executed_steps"),
        "result": row.get("result"),
        "runtime": row.get("runtime"),
    }


def lookup_historical_action_status(*, action_id: str = "",
                                    request_id: str = "") -> dict | None:
    """Historical successful/terminal journal fallback + inference-only marker.

    This is only consulted after the durable SQLite claim lookup returns
    not-found.  It keeps old journal rows resolvable without re-authorizing a
    dispatch.  A durable ``dispatched`` claim never reaches this fallback.
    """
    action_id = str(action_id or "").strip()
    request_id = str(request_id or "").strip()
    if not action_id and not request_id:
        return None
    journal = read_action_journal(limit=200)
    for row in journal.get("rows") or []:
        if not isinstance(row, dict) or row.get("mode") != "execute":
            continue
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        row_request = (row.get("request_id") or extra.get("request_id")
                       or extra.get("idempotency_key") or "")
        if ((action_id and row.get("action_id") == action_id)
                or (request_id and row_request == request_id)):
            return _normalise_historical_receipt(row)
    record = action_chunks.load(action_id) if action_id else None
    if record is None and action_id:
        for row in journal.get("rows") or []:
            if row.get("mode") == "infer" and row.get("action_id") == action_id:
                record = row
                break
    if record is not None:
        return {
            "source": "direct_action_inference",
            "inference_only": True,
            "action_id": action_id or record.get("action_id"),
            "request_id": request_id or record.get("request_id"),
            "status": "inferred",
            "ok": False,
            "executed": False,
            "dispatched": False,
            "outcome": "not_dispatched",
            "terminal": True,
            "error": "该 action_id 只有推理记录，没有直驱执行回执",
        }
    return None


def _execution_replay(claim, *, key, fingerprint, preview=None):
    """Answer a duplicate without dispatching it to the robot again."""
    _execution_assert_digest(claim, fingerprint)
    status = str(claim.get("status") or "dispatched")
    receipt = _execution_receipt(claim)
    request_id = claim.get("request_id")
    body = copy.deepcopy(preview) if isinstance(preview, dict) else {}
    body.update({
        "ok": bool(claim.get("ok")),
        "executed": receipt.get("executed"),
        "dispatched": True,
        "requires_confirmation": False,
        "status": status,
        "request_id": request_id,
        "idempotency_key": claim.get("claim_key") or key or None,
        "idempotency_source": claim.get("idempotency_source"),
        "idempotent_replay": True,
        "duplicate": True,
        "reused": True,
        "replay_of_request_id": request_id,
        "receipt": receipt,
    })
    receipt["replayed"] = True
    receipt["replay_of_request_id"] = request_id
    if status == "dispatched":
        message = (
            "同一幂等键已持久化 dispatched，但没有终态回执；为避免重复运动，"
            "本次不再执行。请先用 motion_action(action_status, "
            "params={request_id: ...}) 核对现场；确需重新执行时请提供新的 "
            "request_id。")
        body.update({
            "ok": False,
            "executed": None,
            "status": "dispatched",
            "execution_status": "dispatched",
            "code": "execution_uncertain",
            "error": message,
            "message": message,
        })
        return body, 409
    if status == "succeeded":
        body["message"] = "幂等重放：返回首次成功回执，本次未再次下发运动。"
    else:
        body["code"] = claim.get("code") or receipt.get("code")
        body["error"] = (receipt.get("error")
                         or receipt.get("message")
                         or "首次执行已失败/不确定")
        body["message"] = (
            "幂等重放：首次执行已记为失败/不确定，本次未再次下发运动；"
            "如需有意重试，请提供新的 request_id。")
    return body, int(claim.get("http_status") or (
        200 if status == "succeeded" else 502))


def _robot_symbols():
    """Import the robot package lazily; raise a readable error when absent."""
    try:
        from cerebellum_robot import robot_rpc, vla  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on deployment
        raise ActionError(
            "机器人包 cerebellum_robot 不可用，无法推理或执行动作："
            f"{exc}",
            status=503,
            code="robot_package_unavailable",
        ) from exc
    return robot_rpc, vla


def _release_rpc(rpc) -> None:
    """关闭**本次调用自己开的**客户端；预算租用的共享通道不归调用方关。

    2026-10-26 现场事故：一次 ``motion_run(mode="action")`` 里，推理（
    ``_action_infer_direct``）和执行（``_execute_locked``）各自 ``finally:
    rpc.close()``；而预算执行期 ``_open_rpc`` 返回的是 ``_ReusableRpc`` 租用的
    那一条通道——于是第一轮推理一结束就把共享通道关了，紧接着的 execute 拿到
    已关闭的 channel，必报 ``Cannot invoke RPC: Channel closed!``（MCP 侧 502
    execute_failed，3/3 复现），而单独的 infer / RAP 原子动作都正常。
    现在只在不是租用通道时才关。
    """
    if rpc is None or getattr(rpc, "_budget_leased", False):
        return
    try:
        rpc.close()
    except Exception:  # noqa: BLE001 - best-effort teardown
        pass


_DIRECT_SLOT_LOCAL = threading.local()


def _active_direct_slot():
    return getattr(_DIRECT_SLOT_LOCAL, "ctx", None)


def _direct_routing():
    slot = _active_direct_slot()
    return dict(slot.get("routing") or {}) if slot else None


_HOME_OWNER_LOCAL = threading.local()


@contextmanager
def _declared_home_owner(task_id):
    """Mark only the current home body's own thread as the homing owner.

    This is process-local context, never read from a request payload.  The
    gateway compares it with the live ``_home_operation`` under the same state
    lock, so a client cannot forge ``allow_home``/``home_owner`` to bypass the
    homing barrier.
    """
    previous = getattr(_HOME_OWNER_LOCAL, "task_id", None)
    _HOME_OWNER_LOCAL.task_id = str(task_id or "").strip() or None
    try:
        yield
    finally:
        if previous is None:
            try:
                del _HOME_OWNER_LOCAL.task_id
            except AttributeError:
                pass
        else:
            _HOME_OWNER_LOCAL.task_id = previous


@contextmanager
def _direct_motion_slot(*, actor="", address=None, request_id="",
                        action_id="", purpose="", expected_sources=None):
    """Reserve the single-motion slot and a scoped gateway owner for one call.

    Direct actions are not a side channel around ``/run``: while this context
    is active a pending/active run, homing, teleop or replay owns the same
    ``_run_lock`` and cannot start.  The gateway credential is scoped to the
    selected device and is revoked on exit; an unconfirmed revoke deliberately
    leaves the gateway barrier in place for the next admission attempt.

    ``address`` selects the device the caller is about to drive.  Raw RAP calls
    pass the selected runtime's motion address; omitting it keeps the historical
    selected-System0 behaviour for direct/dynamic action routes.  Request/action
    identity is published with the task id so a concurrent /stop can name the
    exact action it is stopping instead of only reporting a generic run id.

    Nested calls on the same thread (the budget loop calls the single-shot
    executor per round) reuse the outer slot.  Tests/embedded callers without a
    runtime lock keep their historical behaviour (the route still validates
    the request; production always has the lock).
    """
    current = _active_direct_slot()
    if current is not None:
        yield current
        return

    srv = _srv()
    _require_system0_selection()
    lock = getattr(srv, "_run_lock", None)
    if lock is None:
        yield None
        return
    if not lock.acquire(blocking=False):
        raise ActionError(
            "busy: 已有任务、收尾或关节归零占用运动槽位",
            status=409, code="run_busy")

    direct_id = "direct-" + uuid.uuid4().hex[:12]
    request_id = str(request_id or "").strip()
    action_id = str(action_id or "").strip()
    purpose = str(purpose or "").strip() or None
    service = getattr(srv, "_command_service", None)
    owner = None
    routing = None
    reservation_token = None
    published = False
    direct_address = str(address or "").strip() or None
    state_lock = getattr(srv, "_state_lock", None)
    state_ctx = state_lock if state_lock is not None else nullcontext()
    try:
        with state_ctx:
            home_operation = getattr(srv, "_home_operation", None)
            home_owner = getattr(_HOME_OWNER_LOCAL, "task_id", None)
            if (home_operation is not None
                    and str(home_operation) != str(home_owner or "")):
                raise ActionError("关节回零中，不能执行独立动作",
                                  status=409, code="homing")
            if (getattr(srv, "_teleop_state", {}) or {}).get("active"):
                raise ActionError("遥操作会话中，不能执行独立动作",
                                  status=409, code="teleop_active")
            active = getattr(srv, "_active", {}) or {}
            if active.get("task_id") or active.get("instruction") is not None:
                raise ActionError("已有任务在运行或收尾",
                                  status=409, code="run_busy")
            takeover = getattr(srv, "_takeover", {}) or {}
            if takeover.get("phase") in {"requested", "replay", "active"}:
                raise ActionError("接管/回放尚未释放运动权",
                                  status=409, code="takeover_active")
            # Publish the direct identity in the same critical section that
            # checks ownership, so /stop and preempt checks can scope to it.
            if hasattr(srv, "_active"):
                srv._active["task_id"] = direct_id
                srv._active["direct_request_id"] = request_id or None
                srv._active["direct_action_id"] = action_id or None
                srv._active["direct_purpose"] = purpose
                srv._active["direct_address"] = direct_address
                published = True

        try:
            import trajectory_replay
            if trajectory_replay.is_busy():
                raise ActionError("上一段回放尚未释放运动控制权",
                                  status=409, code="replay_busy")
        except ActionError:
            raise
        except Exception:
            pass

        if service is not None:
            if not address:
                address = srv._system0_motion_addr()
            address = str(address).strip()
            direct_address = address
            if published:
                with state_ctx:
                    srv._active["direct_address"] = direct_address
            try:
                env = service.worker_environment({address}, task_id=direct_id,
                    **({'expected_sources': expected_sources} if expected_sources is not None else {}))
                owner = env.get("CEREBELLUM_COMMAND_OWNER")
                if not owner:
                    raise RuntimeError("command service returned no owner")
                # Generation-scoped release is additive: older command
                # services keep the conservative stop-on-release behaviour.
                try:
                    import inspect
                    supports_tokens="with_tokens" in inspect.signature(
                        service.reserve_worker).parameters
                except (TypeError,ValueError):
                    supports_tokens=False
                if supports_tokens:
                    reservation_token=service.reserve_worker(
                        owner,with_tokens=True)
                else:
                    service.reserve_worker(owner)
            except Exception as exc:  # noqa: BLE001 - map gateway contention
                code = str(getattr(exc, "code", "") or "reserve_failed")
                status = 409 if code in {"control_busy", "control_reserved",
                                         "stop_unconfirmed", "owner_revoked"} else 503
                raise ActionError(
                    f"无法取得设备控制权: {type(exc).__name__}: {exc}",
                    status=status, code=code) from exc
            endpoints = list(getattr(service, "endpoints", ()) or ())
            if len(endpoints) >= 2:
                routing = {
                    "owner": owner,
                    "token": env.get("CEREBELLUM_COMMAND_TOKEN"),
                    "command_endpoint": endpoints[0],
                    "control_endpoint": endpoints[1],
                }
                if len(endpoints) >= 3:
                    routing["env_endpoint"] = endpoints[2]
            else:
                raise ActionError(
                    "命令服务缺少 action/control 端点，拒绝在无归属通道执行",
                    status=503, code="command_endpoint_unavailable")

        slot = {"task_id": direct_id, "owner": owner, "service": service,
                "routing": routing, "published": published,
                "reservation_token": reservation_token,
                "address": direct_address or "",
                "request_id": request_id or None, "action_id": action_id or None,
                "purpose": purpose}
        _DIRECT_SLOT_LOCAL.ctx = slot
        yield slot
    finally:
        _DIRECT_SLOT_LOCAL.ctx = None
        release_error = None
        if service is not None and owner:
            try:
                try:
                    import inspect
                    supports_token=("reservation_token" in inspect.signature(
                        service.revoke_worker).parameters)
                except (TypeError,ValueError):
                    supports_token=False
                if reservation_token is not None and supports_token:
                    errors = service.revoke_worker(
                        owner,reservation_token=reservation_token)
                else:
                    errors = service.revoke_worker(owner)
                if errors:
                    release_error = errors
            except Exception as exc:  # noqa: BLE001 - barrier stays set
                release_error = {str(getattr(exc, "code", "release_failed")):
                                 str(exc)}
        # Clear the direct identity before removing its sentinels: a /stop that
        # races cleanup must either find a live identity (and have its file
        # removed here) or find no identity at all, never leave an orphan
        # stop file scoped to a later attempt.
        if published:
            try:
                with state_ctx:
                    active = getattr(srv, "_active", {}) or {}
                    if active.get("task_id") == direct_id:
                        active["task_id"] = None
                        for key in ("direct_request_id", "direct_action_id",
                                    "direct_purpose", "direct_address",
                                    "direct_target_pin"):
                            active.pop(key, None)
            except Exception:  # noqa: BLE001 - local cleanup must continue
                pass
        sentinel = getattr(srv, "_sentinel_file", None)
        if callable(sentinel):
            for kind in ("stop", "hold", "takeover"):
                try:
                    path = sentinel(kind, direct_id)
                    if path and os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass
        if release_error:
            print(f"[direct-action] {direct_id}: control release pending: "
                  f"{release_error}", flush=True)
        try:
            release = getattr(srv, "_release_run_lock", None)
            if callable(release):
                release()
            else:
                lock.release()
        except Exception as exc:  # noqa: BLE001 - never mask the action result
            print(f"[direct-action] {direct_id}: run slot release failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)


def _open_rpc(backend_option):
    """Construct a RobotRpc bound to the selected System 0 motion endpoint.

    The client is intentionally short-lived: one inference or one chunk
    execution per call.  A long-lived shared client would pin a gRPC channel
    across System 0 switches (the endpoint is per-profile) and would make a
    crashed call poison every later Agent call.
    """
    _require_system0_selection()
    leased = _active_budget_rpc()
    if leased is not None:
        # 预算执行期：复用同一条通道（见文件末尾 _ReusableRpc 的说明）。
        return leased
    robot_rpc, _ = _robot_symbols()
    address = _srv()._system0_motion_addr()
    profile_doc = _profile_document(backend_option)
    from action_models.rap import address as model_rap_address
    rap_endpoint = model_rap_address()
    if getattr(_srv(),"_background_started",False) and not rap_endpoint:
        raise ActionError("平台应用 RAP 尚未就绪",status=503,code="application_rap_unavailable")
    return robot_rpc.RobotRpc(
        action_model_rap_address=rap_endpoint,
        action_model_id=str((backend_option or {}).get("id") or ""),
        address=address,
        vla_uri=str((backend_option or {}).get("uri") or "").strip() or None,
        vla_timeout_s=_srv().ACTION_INFER_TIMEOUT_S,
        vla_profile=profile_doc,
        vla_transport_name=str(
            (backend_option or {}).get("transport") or "harrix-msgpack"),
        # 统一模型服务（wallx-unified）的专有旋钮；旧 transport 忽略这些键。
        unified_options=_unified_options(backend_option),
        api_key=None if rap_endpoint else _vla_api_key(backend_option),
        command_routing=_direct_routing(),
    )


def _vla_api_key(backend_option):
    """该后端的鉴权密钥，优先级：条目内联 > 机密侧文件 > 环境变量 VLA_API_KEY。

    为什么不落注册表：vla_backends.json 会被 /config 整份回显、随任务卡导出、
    进部署报告 —— 密钥写进去等于公开。WebUI 里填的那份进 `vla_secrets.json`
    （0600，读面只回尾号）；环境变量是容器级运维路径；条目内联只为兼容
    旧包（不落盘）。
    """
    option = backend_option if isinstance(backend_option, dict) else {}
    inline = str(option.get("api_key") or "").strip()
    if inline:
        return inline
    backend_id = str(option.get("id") or "").strip()
    if backend_id:
        try:
            import data_sources.vla_secrets as vla_secrets
            stored = vla_secrets.api_key_for(backend_id, uri=str(option.get("uri") or "").strip())
        except Exception:  # noqa: BLE001 - 机密侧不可用不该拖垮推理，回落 env
            stored = ""
        if stored:
            return stored
    return str(_srv().os.environ.get("VLA_API_KEY", "") or "").strip()


def _unified_options(backend_option):
    """注册表条目 -> 统一服务专有参数（白名单键，未知键不转发）。

    静态旋钮（policy_mode / num_flow_steps / rtc_mode）从条目配置读；
    flow_init_noise / prev_action_chunk / inference_delay 是**逐帧**的，
    由推理调用方按需覆盖，不在条目上配死。
    """
    option = backend_option if isinstance(backend_option, dict) else {}
    allowed = ("policy_mode", "num_flow_steps", "rtc_mode", "flow_init_noise", "embodiment")
    options = {key: option[key] for key in allowed if option.get(key) not in (None, "")}
    if option.get("transport") == "wallx-public-v2":
        from cerebellum_robot.action_public import request_options
        options.update(request_options(option))
    return options


def _profile_document(backend_option):
    """Registry entry's ``{preset, profile}`` sections, or None for default."""
    option = backend_option if isinstance(backend_option, dict) else {}
    document = {}
    if option.get("preset"):
        document["preset"] = option["preset"]
    if option.get("profile"):
        document["profile"] = option["profile"]
    if option.get("action_contract_digest"):
        document["action_contract_digest"] = option["action_contract_digest"]
    return document or None


def _resolved_profile(backend_option):
    """Resolve the profile the backend declares (or the Wall-X default)."""
    _robot_symbols()
    from cerebellum_robot.vla_profile import resolve_profile

    return resolve_profile(_profile_document(backend_option))


def _action_layout(option):
    return ("left_joint6_gripper,right_joint6_gripper"
            if option.get("transport") == "openpi-joint14" else action_chunks.ACTION_LAYOUT)


def _backend_public(backend_id, option):
    """The registry entry as the Agent sees it in ``backend``."""
    option = option if isinstance(option, dict) else {}
    system0_id = execution_id(getattr(_srv(), '_system0', {}), _srv()._system0_selected_id())
    model_hz, requested_interp, effective_interp = _srv()._vla_execution_timing(
        option, system0_id)
    return {
        "id": backend_id,
        "uri": str(option.get("uri") or ""),
        "transport": str(option.get("transport") or "harrix-msgpack"),
        "image_passing_mode": str(option.get("image_passing_mode") or "base64"),
        "rtc": bool(option.get("rtc")),
        **({"embodiment": option.get("embodiment"),
            "action_reference": "embodiment_body"}
           if option.get("transport") == "wallx-public-v2" else {}),
        "profile": _srv()._control_public(
            _resolved_profile(option)) if option else None,
        "model_control_hz": model_hz,
        "interpolation": requested_interp,
        "effective_interpolation": effective_interp,
        "runtime": {
            "system0": system0_id,
            "motion_addr": _srv()._system0_motion_addr(system0_id),
            "action_layout": _action_layout(option),
            "action_dimensions": action_chunks.ACTION_DIMENSIONS,
            "max_action_steps": MAX_ACTION_STEPS_LIMIT,
        },
    }


def _action_backend_payload(backend_id=None, *, prediction_only=False):
    """Resolve a backend id (+ its public shape) for the caller.

    Empty ``backend_id`` means "whatever System 0 currently resolves to"——the
    same resolution `/run` performs, so a one-word Agent call never has to know
    the registry.
    """
    requested = str(backend_id or "").strip().lower()
    registry = _srv()._vla_backends().get("by_id") or {}
    if requested and requested not in registry:
        raise ActionError("未知 action 模型：" + requested, status=400, code="unknown_backend")
    from cerebellum_robot.action_catalog import same_connection
    resolved = _srv()._system0_vla_backend(None, requested or None)
    equivalent = bool(requested and resolved in registry and same_connection(registry[requested],registry[resolved]))
    selected = (resolved if equivalent else requested) if requested and prediction_only else resolved
    if requested and selected != requested and not equivalent:
        raise ActionError("所选 action 模型连接与当前执行端不兼容", status=409, code="backend_incompatible")
    if not selected:
        raise ActionError(
            "当前 System 0 没有可用的动作后端；请先注册一个后端或切换 System 0",
            status=409,
            code="no_backend",
        )
    option = (_srv()._vla_backends().get("by_id") or {}).get(selected) or {}
    from cerebellum_robot.vla_profile import observation_references
    if observation_references(option):
        option = _srv()._system0_vla_backend(None, selected, return_option=True)
        if option is None:
            raise ActionError("所选模型没有与当前 RAP 设备匹配的观测参考系",
                              status=409, code="backend_incompatible")
    if not str(option.get("uri") or "").strip():
        raise ActionError(
            f"动作后端 {selected} 未配置可用的 ws/wss 地址",
            status=409,
            code="backend_without_uri",
        )
    return selected, option


# ------------------------------------------------------------ observations ---

def _view_frames():
    """Read one frame set plus its per-view provenance.

    Returns ``({source: base64}, {source: provenance}, captured_at_unix_ms)``.
    ``t_frame`` comes from the frame itself (帧产生时刻), never from the read
    clock; the read clock is reported separately as ``read_unix_ms``.
    """
    payload = _srv()._obs_payload(force_fresh=False)
    cache = payload.get("cache") if isinstance(payload.get("cache"), dict) else {}
    read_unix_ms = int(time.time() * 1000)
    images = {}
    provenance = {}
    for image in payload.get("images") or []:
        if not isinstance(image, dict):
            continue
        source = str(image.get("stream_id") or "")
        if not source or not image.get("base64"):
            continue
        images[source] = image["base64"]
        provenance[source] = {
            "stream_id": source,
            "frame_id": image.get("frame_id"),
            "media_type": image.get("media_type") or "image/jpeg",
            "jpeg_bytes": image.get("byte_length"),
            # 帧产生时刻（原则：不能用读取时刻冒充）。
            "t_frame_unix_ms": image.get("timestamp_unix_ms"),
            "read_unix_ms": read_unix_ms,
            "age_ms": cache.get("age_ms"),
            "cache_source": cache.get("source"),
            "cache_sequence": cache.get("sequence"),
            "stale": bool(cache.get("stale")),
        }
    return images, provenance, payload


def _required_sources(profile):
    """Platform-side camera names this profile needs, in declaration order."""
    sources = [str(spec.get("source") or "")
               for spec in (profile.get("views") or [])]
    first = profile.get("task_first_frame") or {}
    if first.get("enabled"):
        sources.append(FIRST_FRAME_SOURCE)
    return [source for source in sources if source]


def _system0_connection():
    """The selected System 0's registry connection (None = simulated base)."""
    return _srv().SYSTEM0_REGISTRY.connections.get(
        execution_id(getattr(_srv(), '_system0', {}), _srv()._system0_selected_id()))


def _state_from_robot(views_state):
    """Robot GetState payload (``{left, right}`` arm dicts) or raise."""
    state = views_state.get("robot") if isinstance(views_state, dict) else None
    if not isinstance(state, dict) or not state.get("left") or not state.get("right"):
        detail = (views_state or {}).get("robot_error") if isinstance(
            views_state, dict) else None
        raise ActionError(
            "读不到机器人实时位姿，拒绝用伪造状态推理"
            + (f"：{detail}" if detail else ""),
            status=503,
            code="state_unavailable",
        )
    return state


# ---------------------------------------------------------------- request ---

def _positive_float(value, *, name, default, maximum):
    try:
        number = float(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ActionError(f"{name} 必须是数字") from None
    if not math.isfinite(number) or number <= 0:
        raise ActionError(f"{name} 必须为正数")
    if maximum is not None and number > maximum:
        raise ActionError(f"{name} 不能超过 {maximum:g}")
    return number


def _int_in_range(value, *, name, default, low, high):
    try:
        number = int(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ActionError(f"{name} 必须是整数") from None
    if not low <= number <= high:
        raise ActionError(f"{name} 必须在 [{low}, {high}] 内")
    return number


def _bool_value(value, *, name, default):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ActionError(f"{name} 必须是布尔值")


def _return_mode(value):
    mode = str(value or "inline").strip().lower()
    if mode not in {"inline", "refs", "none"}:
        raise ActionError("return_images 必须是 inline / refs / none")
    return mode


def _text(value, *, name, limit, required=False):
    text = str(value or "").strip()
    if required and not text:
        raise ActionError(f"{name} 不能为空")
    if len(text) > limit:
        raise ActionError(f"{name} 不能超过 {limit} 字")
    return text


# ----------------------------------------------------------------- infer ---

class _InferPlan:
    """一次推理的**冻结输入**：观测/状态/后端/参数都定死，可被反复复用。

    2026-10-26 新增「并行预演」（preview_runs>1）：同一个当前信息让 VLA 推理 N 次，
    必须保证 N 次用的是**同一批图、同一份状态、同一句 prompt**——否则差异里混进了
    观测漂移，Agent 没法判断随机性。所以把「读观测 + 解析后端 + 校验」抽出来只做
    一次，再对同一份 plan 反复调模型。
    """

    __slots__ = ("instruction", "task", "backend_id", "option", "profile",
                 "task_id", "epoch", "plan_revision", "warnings", "images",
                 "provenance", "obs_payload", "required", "robot_state",
                 "return_mode", "save_artifacts", "timeout_s", "image_quality",
                 "max_action_steps", "skip_first_step", "prompt_variant",
                 "capability_snapshot")

    def prompt_block(self) -> dict:
        return {"instruction": self.instruction, "task": self.task or None,
                "prompt_variant": self.prompt_variant}


def _prepare_inference(req) -> _InferPlan:
    """冻结一次推理所需的全部输入（只读观测，不调模型、不动机械臂）。"""
    if not isinstance(req, dict):
        raise ActionError("invalid json")
    instruction = _text(req.get("instruction"), name="instruction",
                        limit=_INSTRUCTION_MAX)
    task = _text(req.get("task"), name="task", limit=_INSTRUCTION_MAX)
    if not instruction and not task:
        raise ActionError("instruction 与 task 至少给一个")
    return_mode = _return_mode(req.get("return_images"))
    save_artifacts = _bool_value(
        req.get("save_artifacts"), name="save_artifacts", default=True)
    skip_first_step = _bool_value(
        req.get("skip_first_step"), name="skip_first_step", default=True)
    timeout_s = _positive_float(
        req.get("timeout_s"), name="timeout_s",
        default=_srv().ACTION_INFER_TIMEOUT_S, maximum=_TIMEOUT_MAX_S)
    image_quality = _int_in_range(
        req.get("image_quality"), name="image_quality", default=90,
        low=_IMAGE_QUALITY_RANGE[0], high=_IMAGE_QUALITY_RANGE[1])
    max_action_steps = _int_in_range(
        req.get("max_action_steps"), name="max_action_steps", default=32,
        low=1, high=MAX_ACTION_STEPS_LIMIT)

    if _srv().SYSTEM0_REGISTRY.connections and not _system0_connection():
        raise ActionError(
            "当前 System 0 是模拟底座，没有真实机械臂：拒绝推理（也不执行）",
            status=409,
            code="simulated_system0",
        )
    backend_id, option = _action_backend_payload(req.get("backend"), prediction_only=True)
    profile = _resolved_profile(option)
    if option.get("transport") == "wallx-public-v2":
        from cerebellum_robot.action_public import JPEG_QUALITY
        skip_first_step = False
        if req.get("image_quality") in (None, ""):
            image_quality = JPEG_QUALITY
    native_joints = option.get("transport") == "openpi-joint14"
    if native_joints:
        if req.get("skip_first_step") in (None, ""):
            skip_first_step = bool(option.get("skip_first_step", False))
        if req.get("max_action_steps") in (None, ""):
            max_action_steps = int(option.get("action_horizon", 50))
    task_id = _text(req.get("task_id"), name="task_id", limit=128)
    epoch, plan_revision = _fence_view(task_id)

    warnings = []
    images, provenance, obs_payload = _view_frames()
    if obs_payload.get("error"):
        warnings.append(f"observation: {obs_payload['error']}")
    required = (["camera_front", "camera_left", "camera_right"] if native_joints
                else _required_sources(profile))
    camera = next(
        (name for name in required if name != FIRST_FRAME_SOURCE), "")
    missing = [
        name for name in required
        if name not in images and name != FIRST_FRAME_SOURCE
    ]
    if missing:
        raise ActionError(
            "观测缺少该后端 profile 需要的相机：" + ", ".join(missing),
            status=503,
            code="views_unavailable",
        )
    if FIRST_FRAME_SOURCE in required and FIRST_FRAME_SOURCE not in images:
        # 任务首帧是 run 启动时冻结的帧（motion_loop 自己抓）。单次推理没有
        # 这个生命周期，用当前帧顶替并显式告知——静默填一个别的帧会让 Agent
        # 以为模型看到的是任务首帧。
        images[FIRST_FRAME_SOURCE] = images[camera]
        provenance[FIRST_FRAME_SOURCE] = dict(provenance.get(camera) or {})
        warnings.append(
            "profile 要求 task_first_frame：单次推理没有 run 首帧，已用当前 "
            f"{camera} 顶替")
    warnings.extend(_stale_warnings(provenance, required))

    state_payload = _srv()._state_payload()
    robot_state = _state_from_robot(state_payload)

    plan = _InferPlan()
    plan.instruction = instruction
    plan.task = task
    plan.backend_id = backend_id
    plan.option = option
    plan.profile = profile
    plan.task_id = task_id
    plan.epoch, plan.plan_revision = epoch, plan_revision
    plan.warnings = warnings
    plan.images = images
    plan.provenance = provenance
    plan.obs_payload = obs_payload
    plan.required = required
    plan.robot_state = robot_state
    # 推理/预演默认**内联像素**：Agent 要判断「模型看到什么」或横向对比 N 份预演，
    # 图本身是必要上下文（一次调用拿全，比再补一次 attachment 省一轮往返）。
    # 显式 return_images="refs"/"none" 时按调用方要求不返回图片。
    plan.return_mode = return_mode
    plan.save_artifacts = save_artifacts
    plan.timeout_s = timeout_s
    plan.image_quality = image_quality
    plan.max_action_steps = max_action_steps
    plan.skip_first_step = skip_first_step
    plan.prompt_variant = req.get("prompt_variant")
    return plan


def _run_inference(plan: _InferPlan, *, request_id: str = "",
                   save: bool = True) -> dict:
    """对一份冻结输入跑**一次** VLA 推理，返回完整入参/出参记录（不执行）。"""
    instruction, task = plan.instruction, plan.task
    option, profile = plan.option, plan.profile
    images, provenance = plan.images, plan.provenance
    obs_payload, required = plan.obs_payload, plan.required
    robot_state = plan.robot_state
    warnings = list(plan.warnings)
    return_mode, save_artifacts = plan.return_mode, plan.save_artifacts
    timeout_s, image_quality = plan.timeout_s, plan.image_quality
    max_action_steps, skip_first_step = plan.max_action_steps, plan.skip_first_step
    task_id, epoch, plan_revision = plan.task_id, plan.epoch, plan.plan_revision
    backend_id = plan.backend_id

    robot_rpc, _ = _robot_symbols()
    request_id = str(request_id or "").strip() or uuid.uuid4().hex
    action_id = action_chunks.new_action_id()
    t_dispatch_unix_ms = int(time.time() * 1000)
    rpc = None
    try:
        rpc = _open_rpc(option)
        result = rpc.send_vla_request(
            instruction,
            views={name: images[name] for name in required},
            state=robot_state,
            vla_uri=str(option.get("uri") or "") or None,
            request_id=request_id,
            timeout_s=timeout_s,
            image_quality=image_quality,
            skip_first_step=skip_first_step,
            max_action_steps=max_action_steps,
            task=task or None,
            vla_profile=_profile_document(option),
            # Each direct request is isolated and has no previous chunk to condition on.
            use_rtc=False,
            isolated_connection=True,
        )
    except robot_rpc.VLAInferenceError as exc:
        # 推理失败绝不是运动失败：明确告诉 Agent 没有动作被执行过。
        raise ActionError(
            f"推理失败（未执行任何动作）：{exc}", status=502,
            code="inference_failed") from exc
    finally:
        _release_rpc(rpc)
    t_result_unix_ms = int(time.time() * 1000)

    actions = action_chunks.validate_action_chunks(result.get("actions"))
    views = _view_block(provenance, result.get("views"), required,
                        action_id, save_artifacts, return_mode, warnings,
                        images)
    record = {
        "action_id": action_id,
        "request_id": result.get("request_id") or request_id,
        "task_id": task_id or None,
        "instruction": instruction,
        "task": task or None,
        "prompt_variant": result.get("prompt_variant"),
        "epoch": epoch,
        "plan_revision": plan_revision,
        "backend": _backend_public(backend_id, option),
        "inputs": {
            "state": _state_block(result.get("state"), robot_state),
            "views": views,
            "observation_id": obs_payload.get("observation_id"),
        },
        "outputs": {
            "action_count": len(actions),
            "layout": _action_layout(option),
            "dimensions": action_chunks.ACTION_DIMENSIONS,
            "angle_unit": "rad",
            "actions": actions,
            "actions_sha256": action_chunks.chunks_sha256(actions),
            "server_timing": result.get("server_timing") or {},
            "metadata": result.get("metadata") or {},
            "image_preparation": result.get('image_preparation') or {},
            "model_rap": result.get("model_rap") or {},
            "prediction": result.get("prediction") or {},
            "rtc_adaptation": result.get("rtc_adaptation") or {},
        },
        "timing": {
            "t_dispatch_unix_ms": t_dispatch_unix_ms,
            "t_result_unix_ms": t_result_unix_ms,
            "roundtrip_ms": result.get("roundtrip_ms"),
            "latency_ms": t_result_unix_ms - t_dispatch_unix_ms,
            "application_roundtrip_ms": result.get('application_roundtrip_ms'),
            "application_stages": result.get('application_timing') or {},
        },
        "warnings": warnings,
    }
    if save:
        action_chunks.save(record)
    _journal(
        "infer", action_id=action_id if save else "", instruction=instruction, ok=True,
        timing={"roundtrip_ms": result.get("roundtrip_ms"),
                "action_count": len(actions)},
    )
    return record


def _action_infer_direct(req):
    """One inference; returns the full input/output package, never executes."""
    started=time.monotonic()
    plan = _prepare_inference(req)
    record = _run_inference(plan, request_id=req.get("request_id") or "")
    record.setdefault('timing',{})['end_to_end_ms']=(time.monotonic()-started)*1000
    execution = {
        "hint": f"action_execute(action_id=\"{record['action_id']}\")",
        "requires_confirm": True,
        "note": "本调用只推理、未执行；chunks 可修改后原样回传",
    }
    if plan.option.get("transport") == "wallx-public-v2":
        binding=(record.get("outputs",{}).get("prediction") or {}).get("execution_binding")
        execution = {"eligible": bool(binding), "requires_confirm": bool(binding),
                     "note": "已按 RAP 观测坐标与夹爪契约对齐；本调用仅推理，未执行动作" if binding else "尚无 RAP 观测绑定；仅供推理预览"}
    return {
        "ok": True,
        **record,
        "execution": execution,
    }, 200


#: 「并行预演」次数上限：同一份当前信息让 VLA 推理 N 次，Agent 横向对比。
#: 每次推理约 50–300ms（真机实测 47–340ms），上限 8 足够看出随机性分布，
#: 又不会把一次 MCP 调用拖到几秒以上。
PREVIEW_RUNS_MAX = 8


def _preview_inference(req):
    """并行预演：**同一份冻结输入**让 VLA 推理 preview_runs 次，全部打包返回。

    为什么需要它（用户 2026-10-26 定调）：VLA 推理带随机性，一次采样不代表模型
    「真正想要」的轨迹。让同一个当前信息出 N 份 chunks，Agent 横向对比就能看出
    哪段是稳定共识、哪段是抖动，从而决定「直接用」「改一改再用」还是「再采一次」。

    纪律：
      * 只推理，绝不执行（不需要 confirm；也没有「自动执行」这条路）；
      * N 次共用同一批图/同一份状态/同一句 prompt（`observation_id` 相同）；
      * 每份 chunks 都给 sha256 与两两对比（首行/末行最大偏差、行数），
        Agent 不用自己算差异；
      * 每份都落 action_chunks（可单独用 mode="execute" 回放），默认保存。
    """
    if not isinstance(req, dict):
        raise ActionError("invalid json")
    # 预演默认带图（一次调用拿全）；显式 refs/none 才不回像素。
    plan = _prepare_inference({**req, "return_images": req.get("return_images") or "inline"})
    runs = _int_in_range(req.get("preview_runs", req.get("rounds")),
                         name="preview_runs", default=1, low=1, high=PREVIEW_RUNS_MAX)
    save = _bool_value(req.get("save_artifacts"), name="save_artifacts", default=True)
    records = []
    failures = []
    # 复用同一条 gRPC 通道跑 N 次（只推理，不持 run 闸）：N 次握手/预热纯属浪费，
    # 且预演期间通道归本调用所有，单次调用不许关（_release_rpc 的租用标记）。
    with _ReusableRpc(plan.option, req):
        for index in range(runs):
            try:
                record = _run_inference(plan, save=save)
            except ActionError as exc:
                # 单次失败不拖垮整组：如实记录失败次数与原因，成功的照样返回。
                failures.append({"index": index, "error": str(exc),
                                 "code": getattr(exc, "code", None)})
                continue
            record["preview_index"] = index
            records.append(record)
    if not records:
        raise ActionError(
            "并行预演全部失败（未执行任何动作）："
            + "; ".join(item["error"] for item in failures[:3]),
            status=502, code="inference_failed")
    variants = _preview_variants(records)
    return {
        "ok": True,
        "executed": False,
        "mode": "preview",
        "preview_runs": runs,
        "preview_completed": len(records),
        "preview_failures": failures,
        # 共用输入只报一次（图 + prompt + 状态 + 观测 id），不重复 N 遍
        "inputs": records[0].get("inputs"),
        "prompt": plan.prompt_block(),
        "observation_id": (plan.obs_payload or {}).get("observation_id"),
        "captured_at_unix_ms": (plan.obs_payload or {}).get("captured_at_unix_ms"),
        "warnings": plan.warnings,
        "variants": variants,
        "runs": records,
        "next": ("挑一份用：以 mode=\"execute\" 带上该份 action_id 并 confirm=true 提交"
                 "（执行需用户确认，不会自动执行）；或自己改 chunks 后以 mode=\"execute\" 回传；"
                 "要更多样本就加大 preview_runs"),
        "note": "并行预演只推理、绝不执行；N 次用的是同一批图/同一份状态/同一句 prompt。",
    }, 200


def _preview_variants(records):
    """多份 chunks 的稳定性对比：sha、行数、首末行最大偏差、逐行均值偏差。"""
    variants = []
    baseline = None
    for record in records:
        actions = (record.get("outputs") or {}).get("actions") or []
        entry = {
            "preview_index": record.get("preview_index"),
            "action_id": record.get("action_id"),
            "rows": len(actions),
            "chunks_sha256": (record.get("outputs") or {}).get("actions_sha256"),
            "latency_ms": (record.get("timing") or {}).get("latency_ms"),
            "roundtrip_ms": (record.get("timing") or {}).get("roundtrip_ms"),
        }
        if baseline is None:
            baseline = actions
            entry["is_baseline"] = True
        else:
            entry.update(_chunks_delta(baseline, actions))
        variants.append(entry)
    if len(records) > 1:
        # 逐行（每个时间步）跨样本的标准差中位数：越大说明抖动越大
        rows = [len((r.get("outputs") or {}).get("actions") or []) for r in records]
        spread = []
        try:
            import statistics
            common = min(rows) if rows else 0
            if common:
                for step in range(common):
                    values = []
                    for record in records:
                        row = ((record.get("outputs") or {}).get("actions") or [])[step]
                        values.append([float(v) for v in row if isinstance(v, (int, float))])
                    if not values or any(len(v) != len(values[0]) for v in values):
                        continue
                    for column in range(len(values[0])):
                        column_values = [v[column] for v in values]
                        spread.append(statistics.pstdev(column_values))
        except Exception:  # noqa: BLE001 - 对比是增强
            spread = []
        spread.sort()
        summary = {
            "runs": len(records),
            "row_counts": rows,
            "sha_identical": len({v["chunks_sha256"] for v in variants}) == 1,
            "per_step_stdev_median": (round(spread[len(spread) // 2], 6) if spread else None),
            "per_step_stdev_p95": (round(spread[min(len(spread) - 1, int(len(spread) * 0.95))], 6)
                                   if spread else None),
            "note": ("per_step_stdev_* = 同一时间步上各维动作的跨样本标准差（越大抖动越大）；"
                     "改一段再执行前先用它判断哪段可信。"),
        }
        for variant in variants:
            variant["summary"] = summary
    return variants


def _chunks_delta(baseline, actions):
    """与基准样本的差异：行数差 + 首/末行逐维最大绝对差 + 主视角末端最大位移。"""
    def _max_delta(row_a, row_b):
        worst = 0.0
        for value_a, value_b in zip(row_a, row_b):
            if isinstance(value_a, (int, float)) and isinstance(value_b, (int, float)):
                worst = max(worst, abs(float(value_a) - float(value_b)))
        return worst

    if not baseline or not actions:
        return {"rows_delta": len(actions) - len(baseline)}
    return {
        "rows_delta": len(actions) - len(baseline),
        "first_row_max_abs_delta": round(_max_delta(actions[0], baseline[0]), 6),
        "last_row_max_abs_delta": round(_max_delta(actions[-1], baseline[-1]), 6),
    }


def _state_block(normalized_state, robot_state):
    """Model-facing state (normalized) plus the raw robot payload it came from."""
    return {
        "normalized": normalized_state,
        "source": "rap.GetState",
        "t_state_unix_ms": robot_state.get("timestamp_unix_ms"),
        "busy": bool(robot_state.get("busy")),
        "backend": robot_state.get("backend"),
        "raw": _srv()._control_public(robot_state),
    }


def _stale_warnings(provenance, required):
    warnings = []
    for name in required:
        info = provenance.get(name) or {}
        if info.get("stale"):
            warnings.append(f"{name}: 观测缓存已过期")
        age = info.get("age_ms")
        if isinstance(age, (int, float)) and age > 1000:
            warnings.append(f"{name}: 帧龄 {round(age)}ms")
    return warnings


def _view_block(provenance, encoded_views, required, action_id,
                save_artifacts, return_mode, warnings, images):
    """Build ``inputs.views`` and persist the exact JPEGs handed to the model."""
    directory = None
    total = 0
    views = {}
    encoded_views = encoded_views if isinstance(encoded_views, dict) else {}
    # vla.infer_action_chunk 的 views 是按「模型键名」索引的证据表；profile
    # 把平台侧相机 source 映射成模型键，这里按 source 反查一次。
    by_model_key = {
        str((entry or {}).get("source") or ""): {**(entry or {}), "key": key}
        for key, entry in encoded_views.items()
        if isinstance(entry, dict)
    }
    for source in required:
        info = dict(provenance.get(source) or {})
        encoded = by_model_key.get(source)
        if isinstance(encoded, dict):
            # view_info 的键是模型侧键名（profile 里的 key），值是 source/…
            info["model_key"] = encoded.get("key") or source
            info["encoded_sha256"] = encoded.get("sha256")
            info["encoded_bytes"] = encoded.get("encoded_bytes")
        total += int(info.get("jpeg_bytes") or 0)
        views[source] = info
    # 落盘的必须是「实际送进模型的那几张」——所以这里写的是同一个
    # images 快照，不再二次读缓存（二次读可能拿到更新的一拍，artifact 与
    # encoded_sha256 就对不上了）。
    if save_artifacts:
        try:
            directory = action_chunks.artifact_dir(action_id)
            os.makedirs(directory, exist_ok=True)
            for source in list(views):
                raw = images.get(source)
                if not raw:
                    continue
                try:
                    data = base64.b64decode(raw)
                except Exception:  # noqa: BLE001 - artifact is best-effort
                    continue
                path = os.path.join(directory, f"{source}.jpg")
                with open(path, "wb") as handle:
                    handle.write(data)
                views[source]["artifact"] = path
        except OSError as exc:
            warnings.append(f"artifact 落盘失败：{exc}")
    # 体积闸：三路 inline 常达 4~5MB，超出 MCP host 上限会被静默截断。
    mode = return_mode
    if mode == "inline" and total > INLINE_BUDGET_BYTES:
        mode = "refs"
        warnings.append(
            f"inline 体积 {total} 字节超过 {INLINE_BUDGET_BYTES} 上限，已降级为 refs")
    if mode == "inline":
        for source in list(views):
            if images.get(source):
                views[source]["inline_base64"] = images[source]
    return views


def _fence_view(task_id):
    """Epoch / plan revision when this inference is attributed to a live run."""
    if not task_id:
        return None, None
    snapshot = _srv()._snapshot()
    if snapshot.get("active_task_id") != task_id:
        return None, None
    return snapshot.get("active_authority_epoch"), snapshot.get(
        "active_plan_revision")


# --------------------------------------------------------------- execute ---

# ---- 可信动作策略（plugins.motion_providers；统一 catalog 桥接待接）---------
# 真实 direct preview/execute 入口上的可替换纯策略：宿主在解析请求之后、一切
# 校验/diff/预览/幂等指纹/确认/设备动作之前，把「准备 chunks / 执行参数」交给
# 选中的可信 provider。provider 只见纯数据（没有机器人句柄/凭据/srv/写 RPC），
# 返回白名单键的小覆盖；覆盖后的有效参数照常走全部宿主机制——校验、diff、
# 预览、幂等指纹（含策略 ID/版本）、确认、run 闸与设备动作。默认（未选择
# provider）是恒等策略，wire 行为与历史完全一致；多个已启用 provider 缺少
# 明确选择、provider 拒绝或失败一律 fail closed，不静默回落、不 last-wins。

def _motion_providers_module():
    """plugins.motion_providers（把宿主根目录挂上 sys.path 后按需导入）。"""
    import sys
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins import motion_providers
    return motion_providers


def _action_policy_registry():
    """The one unified registry, or ``None`` for an old host without it.

    Only a missing host entry (``AttributeError``) means "unwired, use the
    built-in".  A registry that fails to build (bad profile, import error,
    etc.) must not be folded into "nothing selected": that would silently
    execute the built-in identity policy after the operator configured one.
    """
    try:
        return _srv()._extensions_registry()
    except AttributeError:
        return None
    except Exception as exc:  # noqa: BLE001 - broken registry fails closed
        raise ActionError(
            "动作策略 registry 不可用，拒绝执行："
            f"{type(exc).__name__}: {exc}",
            status=503,
            code="action_policy_unavailable",
        ) from exc


def _resolve_action_policy():
    """(spec, provider, selected)：选中的可信动作策略或内置默认。

    宿主没有统一 registry（未接通/旧桩）→ 内置恒等策略；registry 里多个已
    启用、显式禁用、被坏/重复/未知 profile 阻断、协议不符或 provider 缺契约
    API → 拒绝执行（fail closed），不回落内置。
    """
    module = _motion_providers_module()
    registry = _action_policy_registry()
    try:
        return module.resolve(registry, "action")
    except module.MotionProviderError as exc:
        raise ActionError(
            f"动作策略选择失败，拒绝执行：{exc}",
            status=503,
            code="action_policy_unavailable",
        ) from exc


def _action_policy_request_view(req, *, record, proposed_chunks):
    """The pure, provider-visible request view (also used for its digest)."""
    target = req.get("target") if isinstance(req.get("target"), dict) else {}
    return {
        "action_id": req.get("action_id") or None,
        # 深拷贝：provider 只能看/改自己的副本，不能原地改写调用方的 chunks
        # （record.outputs.actions 或请求体）绕过下面的白名单覆盖与宿主校验。
        "chunks": copy.deepcopy(proposed_chunks),
        "from_record": record is not None,
        "backend": req.get("backend"),
        "reason": req.get("reason"),
        "control_dt_s": req.get("control_dt_s"),
        "interpolation": req.get("interpolation"),
        "interpolation_mode": req.get("interpolation_mode"),
        "max_steps": target.get("max_steps"),
    }


def _apply_action_policy(req, *, record, proposed_chunks):
    """让选中策略在宿主校验之前准备 chunks/执行参数；返回有效请求副本。

    策略输入/输出都是纯数据（契约见 plugins.motion_providers 的模块
    docstring）；返回的覆盖只允许白名单键，落到本请求的副本上。策略必须
    确定性：preview 与随后 confirm=true 的调用看到同一份视图，产出同一份
    有效参数——预览里回显 action_policy 与有效值，幂等指纹绑定两者。

    返回值第四项是**调 provider 之前**的请求视图摘要。provider 可能原地
    改写自己收到的视图（已给副本，不会影响有效参数），因此摘要必须在调用前
    固定；confirm 用同一摘要找回 preview 的短票据，provider 输出变化会因
    指纹不一致而被拒绝。内置路径也返回这份摘要（不写票据），这样旧策略在
    预览后消失时，confirm 能发现「同一请求曾经由显式策略预览过」并拒绝。
    """
    module = _motion_providers_module()
    spec, provider, selected = _resolve_action_policy()
    request_view = _action_policy_request_view(
        req, record=record, proposed_chunks=proposed_chunks)
    view_digest = _policy_request_view_digest(request_view)
    if not selected:
        return spec, req, False, view_digest
    try:
        overrides = module.invoke_provider(
            spec, provider, "action", request_view)
    except module.MotionProviderError as exc:
        raise ActionError(
            f"动作策略失败，拒绝执行：{exc}",
            status=503,
            code="action_policy_failed",
        ) from exc
    if "chunks" in overrides and overrides["chunks"] is None:
        raise ActionError(
            "动作策略返回的 chunks 不能为空；如需保持原值请省略该键",
            status=503,
            code="action_policy_failed",
        )
    effective = dict(req)
    for key in ("chunks", "control_dt_s", "interpolation", "interpolation_mode"):
        if key in overrides:
            effective[key] = overrides[key]
    if "max_steps" in overrides:
        target = dict(req.get("target") if isinstance(req.get("target"), dict) else {})
        target["max_steps"] = overrides["max_steps"]
        effective["target"] = target
    return spec, effective, True, view_digest


# ---- 显式动作策略的 preview→首次 confirm 绑定 ------------------------------
# direct 入口的 preview 与 confirm 各调用一次纯 provider。若 provider 输出或
# 版本在两拍之间变化，confirm 本会按「新」有效参数下发，和操作者刚才看到的
# 预览脱钩。这里用一份**短期、有上限**的票据台账把 preview 的 provider 请求
# 摘要 → 有效执行指纹绑定起来；confirm 必须命中同一摘要且指纹逐字一致，之后
# 票据被原子消费（首次确认）。未命中/过期/指纹不一致都在取运动槽位与打开
# 机器人写 RPC 之前 fail closed。
#
# 票据同时写入原有幂等 SQLite 台账旁边的一张窄表：
# * 统一 app 重启后仍能确认「这次请求确实由显式策略预览过」，不会因为内存
#   台账清空而回落 builtin 直接下发；
# * 重启后策略仍在/版本一致时，首次 confirm 仍可命中同一票据；策略消失/变更
#   则被 409 拒绝，要求重新预览；
# * 默认 builtin 预览只清理同摘要的陈旧票据，不要求 confirm 带 token，也不
#   改变历史 wire/调用形状；新字段/token 一概没有。只有**台账文件明确不存在**
#   （FileNotFoundError）才允许旧 builtin 直发；已有台账但读取/查询失败一律
#   503，因为其中可能存着更早的显式策略预览。
#
# 键复用现有 host 身份（action_id/chunks 等请求视图 + 摘要），不新增 HTTP/MCP
# 字段。provider 的 id/version/source 已进入执行指纹，换策略不能借重放绕过。
_POLICY_PREVIEW_LOCK = threading.Lock()
_POLICY_PREVIEWS = OrderedDict()
_POLICY_PREVIEW_MAX = 512
_POLICY_PREVIEW_TTL_S = 300.0
_POLICY_PREVIEW_COLUMNS = (
    "preview_key", "fingerprint", "policy_id", "policy_version",
    "policy_source", "policy_selected", "action_id", "request_id",
    "created_unix_ms", "expires_unix_ms",
)
_POLICY_PREVIEW_SELECT = ", ".join(_POLICY_PREVIEW_COLUMNS)


def _policy_preview_ttl_s():
    raw = os.environ.get("CEREBELLUM_ACTION_PREVIEW_TTL_S", "").strip()
    if not raw:
        return _POLICY_PREVIEW_TTL_S
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _POLICY_PREVIEW_TTL_S


def _policy_request_view_digest(request_view):
    """Stable digest of the provider-visible request (computed pre-invoke)."""
    encoded = json.dumps(request_view, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _policy_preview_key(view_digest):
    return "action-preview:" + str(view_digest or "")


def _policy_preview_purge_locked(now_ms):
    expired = [key for key, entry in _POLICY_PREVIEWS.items()
               if int(entry.get("expires_unix_ms") or 0) <= now_ms]
    for key in expired:
        _POLICY_PREVIEWS.pop(key, None)


def _policy_preview_storage_error(exc, action="保存"):
    return ActionError(
        f"动作策略预览票据无法{action}，拒绝在无法核验预览的情况下继续："
        f"{type(exc).__name__}: {exc}",
        status=503,
        code="action_preview_unavailable",
    )


def _policy_preview_db_put(entry):
    """Persist one ticket; a storage failure is a hard 503, not a fallback."""
    try:
        conn = _execution_connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO action_policy_previews ("
                + ", ".join(_POLICY_PREVIEW_COLUMNS) + ") VALUES ("
                + ",".join("?" for _ in _POLICY_PREVIEW_COLUMNS) + ")",
                (entry["key"], str(entry["fingerprint"]),
                 str((entry.get("policy") or {}).get("id") or ""),
                 str((entry.get("policy") or {}).get("version") or ""),
                 str((entry.get("policy") or {}).get("source") or ""),
                 1 if entry.get("policy_selected") else 0,
                 entry.get("action_id"), entry.get("request_id"),
                 int(entry["created_unix_ms"]),
                 int(entry["expires_unix_ms"])))
            # Keep the durable ledger bounded exactly like the memory one, so
            # an evicted ticket cannot be recalled from SQLite later.
            overflow = conn.execute(
                "SELECT preview_key FROM action_policy_previews "
                "ORDER BY created_unix_ms DESC, rowid DESC LIMIT -1 OFFSET ?",
                (max(1, int(_POLICY_PREVIEW_MAX)),)).fetchall()
            for (stale_key,) in overflow:
                conn.execute(
                    "DELETE FROM action_policy_previews WHERE preview_key=?",
                    (stale_key,))
        finally:
            _execution_close(conn)
    except ActionError as exc:
        raise _policy_preview_storage_error(exc) from exc
    except (sqlite3.Error, OSError) as exc:
        raise _policy_preview_storage_error(exc) from exc


def _policy_preview_db_present():
    """Whether the durable preview/idempotency DB file exists.

    Only a definite ``FileNotFoundError`` proves there is no existing ledger
    (the compatibility case for a brand-new default deployment).  Every other
    stat error — parent is a file, permission denied, a broken mount — is a
    storage-path anomaly and must fail closed rather than authorize a dispatch.
    """
    path = _execution_db_path()
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _policy_preview_storage_error(exc, "读取") from exc
    return True


def _policy_preview_db_get(key):
    """Recall a ticket written by this or a previous host process."""
    if not _policy_preview_db_present():
        return None
    try:
        conn = _execution_connect()
        try:
            row = conn.execute(
                f"SELECT {_POLICY_PREVIEW_SELECT} FROM action_policy_previews "
                "WHERE preview_key=?", (key,)).fetchone()
        finally:
            _execution_close(conn)
    except ActionError as exc:
        raise _policy_preview_storage_error(exc, "读取") from exc
    except (sqlite3.Error, OSError) as exc:
        raise _policy_preview_storage_error(exc, "读取") from exc
    if row is None:
        return None
    data = dict(zip(_POLICY_PREVIEW_COLUMNS, row))
    data["key"] = data.pop("preview_key")
    data["policy"] = {
        "id": data.pop("policy_id"),
        "version": data.pop("policy_version"),
        "source": data.pop("policy_source"),
    }
    data["policy_selected"] = bool(data.get("policy_selected"))
    return data


def _policy_preview_db_delete(key, *, require=False):
    try:
        conn = _execution_connect()
        try:
            cursor = conn.execute(
                "DELETE FROM action_policy_previews WHERE preview_key=?",
                (key,))
            deleted = int(cursor.rowcount or 0)
        finally:
            _execution_close(conn)
    except ActionError as exc:
        raise _policy_preview_storage_error(exc, "消费") from exc
    except (sqlite3.Error, OSError) as exc:
        raise _policy_preview_storage_error(exc, "消费") from exc
    if require and deleted != 1:
        raise ActionError(
            "动作策略预览票据已被消费或不存在（并发确认/已重启清理）；"
            "本次未下发，请重新预览后确认。",
            status=409,
            code="action_preview_required",
        )
    return deleted


def _policy_preview_db_delete_existing(key, *, require=False):
    """Delete from an existing ledger without creating a fresh DB file."""
    if not _policy_preview_db_present():
        if require:
            raise ActionError(
                "动作策略预览票据已被消费或不存在（并发确认/已重启清理）；"
                "本次未下发，请重新预览后确认。",
                status=409,
                code="action_preview_required",
            )
        return 0
    return _policy_preview_db_delete(key, require=require)


def _policy_preview_remember(entry):
    """Install one already-persisted ticket in the bounded in-process ledger."""
    now_ms = int(time.time() * 1000)
    with _POLICY_PREVIEW_LOCK:
        _policy_preview_purge_locked(now_ms)
        _POLICY_PREVIEWS[entry["key"]] = entry
        _POLICY_PREVIEWS.move_to_end(entry["key"])
        while len(_POLICY_PREVIEWS) > max(1, int(_POLICY_PREVIEW_MAX)):
            _POLICY_PREVIEWS.popitem(last=False)


def _policy_preview_register(*, view_digest, fingerprint, spec, preview,
                             action_id, request_id):
    key = _policy_preview_key(view_digest)
    now_ms = int(time.time() * 1000)
    entry = {
        "key": key,
        "fingerprint": str(fingerprint),
        "policy": {"id": spec.id, "version": spec.version,
                   "source": spec.source},
        "policy_selected": True,
        "action_id": action_id or None,
        "request_id": request_id or None,
        "chunks_sha256": preview.get("chunks_sha256"),
        "rows": preview.get("rows"),
        "control_dt_s": preview.get("control_dt_s"),
        "interpolation": preview.get("interpolation"),
        "effective_interpolation": preview.get("effective_interpolation"),
        "interpolation_mode": preview.get("interpolation_mode"),
        "target": copy.deepcopy(preview.get("target")),
        "created_unix_ms": now_ms,
        "expires_unix_ms": now_ms + int(_policy_preview_ttl_s() * 1000),
    }
    # Durable first: an in-memory ticket must never outlive its restart proof.
    _policy_preview_db_put(entry)
    _policy_preview_remember(entry)
    return key


def _policy_preview_forget(view_digest):
    """Clear a stale explicit-policy marker after a built-in preview.

    Best effort: if an existing ledger is unavailable, the later confirm still
    fails closed rather than authorizing a dispatch whose policy provenance is
    unknown.  A missing DB file is a no-op, so a brand-new default deployment
    does not create the ledger just to clear nothing.
    """
    key = _policy_preview_key(view_digest)
    with _POLICY_PREVIEW_LOCK:
        _POLICY_PREVIEWS.pop(key, None)
    try:
        _policy_preview_db_delete_existing(key)
    except ActionError:
        pass


def _policy_preview_discard(key, *, strict=False):
    if not key:
        return
    with _POLICY_PREVIEW_LOCK:
        _POLICY_PREVIEWS.pop(key, None)
    try:
        _policy_preview_db_delete_existing(key)
    except ActionError:
        if strict:
            raise


def _policy_preview_require(key, fingerprint, *, consume, label="显式动作策略"):
    """Return the matching preview ticket, or fail closed before dispatch.

    ``consume=False`` is the pre-gate check (a rejected run/lock/slot must not
    burn the ticket, so the operator can retry).  ``consume=True`` runs inside
    the motion slot immediately before the durable idempotency claim; it is
    atomic so two simultaneous confirms can never both pass.  A ticket written
    by a previous process is recalled from SQLite, so a unified-app restart
    neither loses an explicit selection nor silently falls back to builtin.
    """
    now_ms = int(time.time() * 1000)
    with _POLICY_PREVIEW_LOCK:
        entry = _POLICY_PREVIEWS.get(key)
    if entry is None:
        entry = _policy_preview_db_get(key)
    if entry is None:
        raise ActionError(
            f"{label}的确认必须对应一次成功预览：没有找到与该请求"
            "匹配的有效预览票据（可能从未预览、已被首次确认消费或已"
            "过期）。本次未下发；请重新预览后再确认。",
            status=409,
            code="action_preview_required",
        )
    if int(entry.get("expires_unix_ms") or 0) <= now_ms:
        with _POLICY_PREVIEW_LOCK:
            _POLICY_PREVIEWS.pop(key, None)
        # Keep the durable marker: a later built-in confirm for the same view
        # must still see that the operator previewed a different policy.
        raise ActionError(
            f"{label}的预览票据已过期。本次未下发；请重新预览后再确认。",
            status=409,
            code="action_preview_expired",
        )
    if str(entry.get("fingerprint") or "") != str(fingerprint or ""):
        policy = entry.get("policy") or {}
        raise ActionError(
            f"{label}在预览之后改变了有效动作（chunks/节拍/插值/"
            "目标上限）或策略版本；预览票据="
            f"{policy.get('id')}@{policy.get('version')}，本次未下发。"
            "请重新预览并确认新的有效动作。",
            status=409,
            code="action_preview_mismatch",
        )
    if consume:
        # The durable delete is the cross-process atomic consume.  It must
        # succeed before any actuator RPC; a lost row means someone else won.
        _policy_preview_db_delete_existing(key, require=True)
        with _POLICY_PREVIEW_LOCK:
            _POLICY_PREVIEWS.pop(key, None)
    return copy.deepcopy(entry)


def _policy_preview_builtin_guard(key, *, label="动作策略"):
    """Reject a built-in confirm whose last preview used an explicit policy.

    The policy may have disappeared between preview and confirm (including
    across a unified-app restart).  Executing the original chunks would run
    something the operator never saw, so this is a 409 that requires a new
    preview.  With no prior policy preview this is a zero-cost no-op and the
    historical direct-confirm call shape still works.

    A missing ledger file is the only compatibility exemption.  If the ledger
    file exists but cannot be read/queried, the error propagates as a 503:
    an old policy preview may be inside it, so a fleet-wide "no selection"
    must never turn storage corruption into permission to move original chunks.
    """
    if not key:
        return
    with _POLICY_PREVIEW_LOCK:
        entry = _POLICY_PREVIEWS.get(key)
    if entry is None:
        entry = _policy_preview_db_get(key)
    if not entry or not entry.get("policy_selected"):
        return
    policy = entry.get("policy") or {}
    raise ActionError(
        f"{label}在预览之后被禁用、移除或替换，但本次确认已回落到内置策略；"
        f"预览票据={policy.get('id')}@{policy.get('version')}。本次未下发；"
        "请重新预览并确认新的策略/有效动作。",
        status=409,
        code="action_policy_changed",
    )


#: 预算循环（motion_run mode="action"）的整段确认也绑定到预览时的策略选择：
#: 每轮 chunks 仍是在确认后新推理的（从未单独预览），但「这次预算会经过哪份
#: 显式策略」必须在 preview/confirm 两拍一致。票据键独立于 direct 入口，默认
#: builtin 仍不需要票据，历史调用形状不变。
_BUDGET_PREVIEW_PREFIX = "action-run-preview:"


def _budget_request_view(req, *, rounds, collect):
    return {
        "mode": "action",
        "rounds": int(rounds),
        "backend": req.get("backend"),
        "instruction": req.get("instruction"),
        "task": req.get("task"),
        "collect": collect,
        "reason": req.get("reason"),
        "control_dt_s": req.get("control_dt_s"),
        "interpolation": req.get("interpolation"),
        "interpolation_mode": req.get("interpolation_mode"),
        "max_steps": req.get("max_steps"),
    }


def _budget_request_digest(req, *, rounds, collect):
    return _policy_request_view_digest(
        _budget_request_view(req, rounds=rounds, collect=collect))


def _budget_binding_fingerprint(req, *, rounds, collect, spec, selected):
    payload = {
        "view": _budget_request_view(req, rounds=rounds, collect=collect),
        "policy": ({"id": spec.id, "version": spec.version,
                    "source": spec.source} if selected else None),
    }
    return _policy_request_view_digest(payload)


def _budget_preview_key(digest):
    return _BUDGET_PREVIEW_PREFIX + str(digest or "")


def _budget_preview_plan(req, *, rounds, collect):
    spec, _provider, selected = _resolve_action_policy()
    digest = _budget_request_digest(req, rounds=rounds, collect=collect)
    fingerprint = _budget_binding_fingerprint(
        req, rounds=rounds, collect=collect, spec=spec, selected=selected)
    return spec, selected, digest, fingerprint


def _budget_preview_store(req, *, spec, selected, digest, fingerprint):
    key = _budget_preview_key(digest)
    now_ms = int(time.time() * 1000)
    entry = {
        "key": key,
        "fingerprint": str(fingerprint),
        "policy": {"id": spec.id, "version": spec.version,
                   "source": spec.source},
        "policy_selected": bool(selected),
        "action_id": None,
        "request_id": req.get("request_id") or None,
        "chunks_sha256": None,
        "rows": None,
        "control_dt_s": None,
        "interpolation": None,
        "effective_interpolation": None,
        "interpolation_mode": None,
        "target": None,
        "created_unix_ms": now_ms,
        "expires_unix_ms": now_ms + int(_policy_preview_ttl_s() * 1000),
    }
    _policy_preview_db_put(entry)
    _policy_preview_remember(entry)
    return key


def _budget_preview_register(req, *, rounds, collect):
    spec, selected, digest, fingerprint = _budget_preview_plan(
        req, rounds=rounds, collect=collect)
    return _budget_preview_store(
        req, spec=spec, selected=selected, digest=digest,
        fingerprint=fingerprint)


def _budget_preview_forget(digest):
    key = _budget_preview_key(digest)
    with _POLICY_PREVIEW_LOCK:
        _POLICY_PREVIEWS.pop(key, None)
    try:
        _policy_preview_db_delete_existing(key)
    except ActionError:
        pass


def _budget_preview_require(key, fingerprint, *, consume):
    return _policy_preview_require(
        key, fingerprint, consume=consume, label="动作预算")


def _budget_preview_builtin_guard(key):
    return _policy_preview_builtin_guard(key, label="动作预算")


#: 该标记只由本模块内部预算循环设置，不能从 HTTP/MCP 请求字段伪造。
_POLICY_AUTO_EXECUTE_LOCAL = threading.local()


@contextmanager
def _policy_auto_execute():
    previous = bool(getattr(_POLICY_AUTO_EXECUTE_LOCAL, "active", False))
    _POLICY_AUTO_EXECUTE_LOCAL.active = True
    try:
        yield
    finally:
        _POLICY_AUTO_EXECUTE_LOCAL.active = previous


def _policy_auto_execute_active():
    return bool(getattr(_POLICY_AUTO_EXECUTE_LOCAL, "active", False))


def _action_execute_direct(req, *, actor=""):
    """Execute a given (possibly hand-edited) chunk list on the robot."""
    if not isinstance(req, dict):
        raise ActionError("invalid json")
    confirm = _bool_value(req.get("confirm"), name="confirm", default=False)
    action_id = _text(req.get("action_id"), name="action_id", limit=64)
    record = None
    if action_id:
        if not action_chunks.valid_action_id(action_id):
            raise ActionError("action_id 格式不合法")
        record = action_chunks.load(action_id)
        if record is None:
            raise ActionError(
                f"action_id {action_id} 不存在或已过期（默认保留 "
                f"{int(action_chunks.chunk_ttl_s())}s）",
                status=404,
                code="action_not_found",
            )
        if (record.get("backend") or {}).get("transport") == "wallx-public-v2":
            previous=(record.get("outputs",{}).get("prediction") or {}).get("execution_binding")
            if not previous:
                raise ActionError("预测缺少 RAP 观测绑定，请重新读取与推理",status=409,code="model_observation_binding_changed")
            bound_rpc=None
            try:
                _,option=_action_backend_payload((record.get('backend') or {}).get('id'),prediction_only=True)
                bound_rpc=_open_rpc(option)
                current=bound_rpc.action_model_binding()
            except (ValueError,AttributeError):current=None
            finally:
                if bound_rpc is not None:_release_rpc(bound_rpc)
            if not previous or current != previous:
                raise ActionError("预测所用 RAP 观测绑定已改变或缺失，请重新读取与推理",status=409,code="model_observation_binding_changed")
            req={**req,"backend":(record.get("backend") or {}).get("id")}
    raw_chunks = req.get("chunks")
    if raw_chunks is None and record is None:
        raise ActionError("action_id 与 chunks 至少给一个")
    # —— 可信策略钩子：在宿主校验/预览/幂等指纹/确认/设备动作之前 ——
    # （「action_id 与 chunks 至少给一个」先挡住：策略不能凭空造 chunks。）
    policy_spec, req, policy_selected, policy_view_digest = _apply_action_policy(
        req, record=record,
        proposed_chunks=(raw_chunks if raw_chunks is not None
                         else (record.get("outputs") or {}).get("actions")))
    raw_chunks = req.get("chunks")
    if raw_chunks is None:
        chunks = action_chunks.validate_action_chunks(
            (record.get("outputs") or {}).get("actions"))
    else:
        chunks = action_chunks.validate_action_chunks(raw_chunks)
    diff = action_chunks.diff(
        ((record or {}).get("outputs") or {}).get("actions"), chunks
    ) if record else None

    control_dt_s = _nonnegative_float(
        req.get("control_dt_s"), name="control_dt_s", default=0.0)
    interpolation = _int_in_range(
        req.get("interpolation"), name="interpolation", default=0, low=0,
        high=system0_profiles.MAX_ACTION_INTERPOLATION)
    interpolation_mode = str(req.get("interpolation_mode") or "linear").strip().lower()
    if interpolation_mode not in {"linear", "cubic", "ease"}:
        raise ActionError("interpolation_mode 必须是 linear / cubic / ease")
    effective_interpolation = _srv()._system0_action_interpolation(
        execution_id(getattr(_srv(), '_system0', {}), _srv()._system0_selected_id()), interpolation)

    target = req.get("target") if isinstance(req.get("target"), dict) else {}
    mode = str(target.get("mode") or "direct").strip().lower()
    if mode != "direct":
        raise ActionError(
            f"target.mode={mode} 尚未支持（第二期：在飞 run 注入需要 hold-ack + "
            "epoch 栅栏）；当前只支持 direct",
            status=400,
            code="unsupported_target",
        )
    max_steps = _int_in_range(
        target.get("max_steps"), name="target.max_steps",
        default=MAX_ACTION_STEPS_LIMIT, low=1, high=MAX_ACTION_STEPS_LIMIT)
    if len(chunks) > max_steps:
        raise ActionError(
            f"chunks 有 {len(chunks)} 行，超过 target.max_steps={max_steps}",
            code="too_many_steps")

    if _srv().SYSTEM0_REGISTRY.connections and not _system0_connection():
        raise ActionError(
            "当前 System 0 是模拟底座，没有可执行的机械臂",
            status=409,
            code="simulated_system0",
        )
    backend_id, option = _action_backend_payload(req.get("backend"))
    if not control_dt_s and record and (record.get("backend") or {}).get("transport") == "wallx-public-v2":
        from cerebellum_robot.action_public import ROW_DT_S
        prediction = record["outputs"].get("prediction") or {}
        row_dt_s = _nonnegative_float(prediction.get("row_dt_s"), name="row_dt_s", default=ROW_DT_S)
        control_dt_s = row_dt_s / max(1, effective_interpolation)
    if not control_dt_s and option.get("transport") == "openpi-joint14":
        control_dt_s = .04
    idempotency_key, idempotency_source, explicit_request_id = _execution_key(
        req, action_id)
    preview = {
        "ok": True,
        "executed": False,
        "requires_confirmation": not confirm,
        "action_id": action_id or None,
        "request_id": explicit_request_id or None,
        "idempotency_key": idempotency_key or None,
        "idempotency_source": idempotency_source or None,
        "rows": len(chunks),
        "layout": _action_layout(option),
        "chunks_sha256": action_chunks.chunks_sha256(chunks),
        "first_row": chunks[0],
        "last_row": chunks[-1],
        "diff": diff,
        "reason": _text(req.get("reason"), name="reason", limit=500) or None,
        "edited": bool(req.get("edited", bool(diff and diff.get("edited")))),
        "target": {
            "mode": mode,
            "max_steps": max_steps,
            "motion_addr": _srv()._system0_motion_addr(),
            "backend": backend_id,
            "capability": "Motion.ExecuteAction",
        },
        "control_dt_s": control_dt_s,
        "interpolation": interpolation,
        "effective_interpolation": effective_interpolation,
        "interpolation_mode": interpolation_mode,
        "message": (
            "未执行：这是预览。确认无误后带 confirm=true 再调用一次。"
            if not confirm else "已受理"),
    }
    if policy_selected:
        # 让确认者看到「这份有效参数是哪个策略准备的」；默认（未选择）不加
        # 键，wire 形状与历史完全一致。
        preview["action_policy"] = {"id": policy_spec.id,
                                    "version": policy_spec.version,
                                    "source": policy_spec.source}
    policy_binding_key = ""
    resolved_action_id = ((record or {}).get("action_id")
                          or preview.get("action_id") or "")
    if policy_selected:
        binding_fingerprint = _execution_fingerprint(
            preview, action_id=resolved_action_id,
            instruction=_instruction_for(record, req))
        if not confirm:
            # 只在显式非 builtin 策略上开票；默认路径不写票据，调用形状
            # 与历史完全一致。
            _policy_preview_register(
                view_digest=policy_view_digest,
                fingerprint=binding_fingerprint,
                spec=policy_spec,
                preview=preview,
                action_id=resolved_action_id,
                request_id=preview.get("request_id"),
            )
        elif not _policy_auto_execute_active():
            # 已完成的幂等重放不需要 preview 票据（首次确认已消费它），但也
            # 必须用同一指纹核对，防止换载荷/换策略后借重放绕过。
            previous = None
            if idempotency_key:
                previous = _execution_lookup(idempotency_key)
                if previous is not None:
                    _execution_assert_digest(previous, binding_fingerprint)
            policy_binding_key = _policy_preview_key(policy_view_digest)
            if previous is None:
                # 门槛之前的手续检查：错配/遗漏/过期都在取得运动槽位与
                # 机器人写权限之前拒绝。真正的“消费”在 _execute_locked
                # 内、幂等 claim 之前原子完成（并发下只有一份能过）。
                _policy_preview_require(
                    policy_binding_key, binding_fingerprint, consume=False)
    elif not confirm:
        # 内置预览会清除同摘要的陈旧显式策略票据：操作者刚看到的确实是
        # builtin 的有效参数，之后的 builtin confirm 可以正常下发。
        _policy_preview_forget(policy_view_digest)
    elif not _policy_auto_execute_active():
        previous = None
        if idempotency_key:
            previous = _execution_lookup(idempotency_key)
        if previous is None:
            # 预览后策略消失/被禁用/被替换，本次已回落 builtin。若该摘要
            # 上一次是显式策略预览，绝不能按原始 chunks 下发；跨统一 app
            # 重启也能从 SQLite 票据里发现。
            _policy_preview_builtin_guard(
                _policy_preview_key(policy_view_digest))
    if not confirm:
        return preview, 200

    # ---- 硬门槛 ----
    # 运动写入与控制面共用同一道闸：run 域被租约占住（另一会话/运维拿着锁）
    # 时 409；agent_mutations_locked 开启时模型 actor 一律 423。两条都在
    # control_plane.request_guard 里，与 /run、/takeover 完全一致。
    with _srv()._control_guarded(("run",), actor=actor):
        with _direct_motion_slot(
                actor=actor, request_id=preview.get("request_id") or "",
                action_id=preview.get("action_id") or "",
                purpose="action_execute"):
            return _execute_locked(
                req, preview, chunks, record, option,
                policy_binding_key=policy_binding_key)


def _execute_locked(req, preview, chunks, record, option, *,
                    policy_binding_key=""):
    """Body of a confirmed execute; caller holds the run-domain gate and slot."""
    action_id = ((record or {}).get("action_id")
                 or preview.get("action_id") or "")
    key = str(preview.get("idempotency_key") or "")
    source = str(preview.get("idempotency_source") or "")
    instruction = _instruction_for(record, req)
    fingerprint = _execution_fingerprint(
        preview, action_id=action_id, instruction=instruction)
    request_id = preview["request_id"] or uuid.uuid4().hex

    # Fast path: a committed claim answers without opening a robot channel.
    # A lookup failure raises 503 here, i.e. before any actuator RPC.  The
    # ownership/stop gate and direct slot have already run, so replay is not a
    # bypass around either.
    if key:
        previous = _execution_lookup(key, request_id=request_id)
        if previous is not None:
            # A completed/uncertain first confirm owns the idempotency answer.
            # Drop any leftover ticket for this view so it can never authorize
            # a second execution under a different request_id.
            _policy_preview_discard(policy_binding_key, strict=True)
            return _execution_replay(
                previous, key=key, fingerprint=fingerprint, preview=preview)

    # First confirm: atomically consume the preview ticket before opening a
    # robot channel or committing the durable dispatched claim.  A concurrent
    # confirm that lost the race fails closed here (409), never dispatches.
    if policy_binding_key:
        _policy_preview_require(
            policy_binding_key, fingerprint, consume=True)

    robot_rpc, _ = _robot_symbols()
    started_unix_ms = int(time.time() * 1000)
    rpc = None
    result = {}
    result_returned = False
    dispatch_started = False
    claimed = False
    error = None
    code = ""
    status = ""
    try:
        rpc = _open_rpc(option)
        if key:
            # COMMIT dispatched before the actuator call.  Any storage failure
            # raises 503 and no motion is sent.
            previous = _execution_claim(
                key, source=source, request_id=request_id,
                fingerprint=fingerprint, action_id=action_id,
                instruction=instruction,
                chunks_sha256=preview.get("chunks_sha256"),
                target=preview.get("target"))
            if previous is not None:
                return _execution_replay(
                    previous, key=key, fingerprint=fingerprint,
                    preview=preview)
            claimed = True
        synchronous_public = ((record or {}).get("backend") or {}).get("transport") == "wallx-public-v2"
        if synchronous_public:
            rpc.bind_model_prediction(record["outputs"]["prediction"])
        dispatch_started = True
        result = rpc.execute_action_chunk(
            chunks,
            skip_endpoint_convergence=None if synchronous_public else True,
            instruction=instruction,
            request_id=request_id,
            control_dt_s=preview["control_dt_s"],
            interpolation=preview["effective_interpolation"],
            interpolation_mode=preview["interpolation_mode"],
            preempt_check=_preempt_check(),
            pause_check=_pause_check(),
        )
        result_returned = True
        result = result if isinstance(result, dict) else {}
    except robot_rpc.MotionFailed as exc:
        payload = getattr(exc, "result", {}) or {}
        result = payload if isinstance(payload, dict) else {}
        error = "动作执行失败：" + str(payload.get("error") or exc)
        code = "motion_failed"
        status = "failed"
    except ActionError as exc:
        # Claim/read/replay errors before the actuator must retain their 503/409
        # status (fail closed).  Only an ActionError after dispatch downgrades
        # to an uncertain terminal receipt.
        if not dispatch_started:
            raise
        error = f"动作执行失败：{type(exc).__name__}: {exc}"
        code = str(getattr(exc, "code", "") or "execute_failed")
        status = "uncertain"
    except Exception as exc:  # noqa: BLE001 - surfaced as a 502 to the caller
        error = f"动作执行失败：{type(exc).__name__}: {exc}"
        code = "execute_failed"
        status = "uncertain" if dispatch_started else "failed"
    finally:
        _release_rpc(rpc)

    finished_unix_ms = int(time.time() * 1000)
    ok = error is None and bool(result.get("ok", True))
    if error is None and not ok:
        code = "motion_failed"
        status = "failed"
        error = ("动作执行失败："
                 + str(result.get("error") or result.get("stop_reason")
                       or "robot reported ok=false"))
    if not status:
        status = "succeeded" if ok else "failed"
    http_status = 200 if ok and error is None else 502
    effective_control_dt_s = preview.get("control_dt_s") or 0.01
    body = {
        **preview,
        "ok": ok,
        "executed": True if ok else (True if result_returned else None),
        "dispatched": dispatch_started,
        "effective_control_dt_s": effective_control_dt_s,
        "requires_confirmation": False,
        "request_id": request_id,
        "idempotency_key": key or None,
        "idempotency_source": source or None,
        "idempotent_replay": False,
        "status": status,
        "started_unix_ms": started_unix_ms,
        "finished_unix_ms": finished_unix_ms,
        "latency_ms": finished_unix_ms - started_unix_ms,
        "result": result,
        "message": ("已执行" if ok else (
            "已下发但未收到确定终态；重试同一 request_id/action_id 不会再次下发。"
            if status == "uncertain" else
            "执行失败；重试同一 request_id/action_id 不会再次下发。")),
    }
    if error is not None:
        body["error"] = error
        body["code"] = code
    body["receipt"] = {
        "execution_id": request_id,
        "request_id": request_id,
        "action_id": action_id or None,
        "idempotency_key": key or None,
        "idempotency_source": source or None,
        "status": status,
        "ok": ok,
        "executed": body.get("executed"),
        "dispatched": dispatch_started,
        "chunks_sha256": preview.get("chunks_sha256"),
        "rows": preview.get("rows"),
        "target": preview.get("target"),
        "started_unix_ms": started_unix_ms,
        "finished_unix_ms": finished_unix_ms,
        "latency_ms": finished_unix_ms - started_unix_ms,
        "http_status": http_status,
        "code": code or None,
        "error": error,
        "message": body.get("message"),
        "result_ok": (result.get("ok")
                      if isinstance(result, dict) else None),
        "executed_steps": (result.get("executed_steps")
                           if isinstance(result, dict) else None),
    }

    # The dispatched claim is already durable.  If the terminal receipt cannot
    # be committed, keep that marker and answer truthfully "uncertain"; never
    # pretend success and never allow the same key to dispatch again.
    if claimed:
        try:
            _execution_record_terminal(
                key, status=status, ok=ok, http_status=http_status,
                code=code, receipt=body["receipt"])
        except Exception as exc:  # noqa: BLE001 - post-dispatch best effort
            persist_error = f"{type(exc).__name__}: {exc}"
            status = "uncertain"
            ok = False
            http_status = 502
            code = "receipt_persist_failed"
            message = (
                "运动已下发给机器人，但终态回执未能持久化；为避免重复运动，"
                "本次按不确定处理。重试同一 request_id/action_id 不会再次下发。")
            body.update({
                "ok": False,
                "status": "uncertain",
                "execution_status": "uncertain",
                "code": code,
                "error": "幂等终态写入失败：" + persist_error,
                "message": message,
            })
            body["receipt"].update({
                "status": "uncertain",
                "ok": False,
                "http_status": http_status,
                "code": code,
                "error": body["error"],
                "message": message,
            })

    # Ordinary audit journal: best effort only, never the idempotency source.
    # This restores the pre-fix row for unkeyed chunks-only moves and keeps
    # keyed moves visible without embedding a large receipt/reply blob.
    if result_returned:
        _journal(
            "execute", action_id=action_id,
            instruction=instruction,
            ok=ok,
            executed_steps=(result.get("executed_steps")
                            if isinstance(result, dict) else None),
            control_dt_s=effective_control_dt_s,
            first_command_unix_ms=(result.get("first_command_unix_ms")
                                   if isinstance(result, dict) else None),
            last_command_unix_ms=(result.get("last_command_unix_ms")
                                  if isinstance(result, dict) else None),
            extra=({"claim_key": key, "request_id": request_id,
                    "status": status} if key else None),
        )
    return body, http_status




def _nonnegative_float(value, *, name, default):
    try:
        number = float(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ActionError(f"{name} 必须是数字") from None
    if not math.isfinite(number) or number < 0:
        raise ActionError(f"{name} 不能为负数")
    return number


def _instruction_for(record, req):
    if record is not None and record.get("instruction"):
        return str(record.get("instruction") or "")
    return _text(req.get("instruction"), name="instruction",
                 limit=_INSTRUCTION_MAX)


def _sentinel(kind):
    return _srv()._sentinel_file(kind, _srv()._active.get("task_id"))


def _preempt_check():
    """Abort a single-shot execute when the operator asks it to stop."""
    kinds = (("stop", "stop"), ("takeover", "takeover"), ("hold", "hold"))

    def check():
        for kind, reason in kinds:
            path = _sentinel(kind)
            if path and os.path.exists(path):
                return reason
        return None

    return check


def _pause_check():
    def check():
        path = _sentinel("pause")
        return bool(path and os.path.exists(path))

    return check


# ----------------------------------------------------------------- record ---

def _action_record_payload(action_id):
    """Read back one inference record (``GET /api/v1/action/<action_id>``)."""
    action_id = str(action_id or "").strip()
    if not action_chunks.valid_action_id(action_id):
        return {"ok": False, "error": "action_id 格式不合法"}, 400
    record = action_chunks.load(action_id)
    if record is None:
        return {"ok": False, "error": "action_id 不存在或已过期"}, 404
    return {"ok": True, **record}, 200


def _action_run_direct(req, *, actor=""):
    """预算式动作执行：一次调用完成「N 轮 观测→推理→执行」或「只推理」。

    语义严格对齐 MCP ``motion_run``：

    * ``execute=False``（或 ``mode="infer"``）：只推理、绝不发车，``rounds`` 必须为 1；
      返回这一次推理的**完整输入 + 完整输出**（views/state/prompt/actions/时间）。
    * ``execute=True``：按 ``rounds`` 多次「观测→推理→执行」，每轮都带各自的输入与
      chunks；``collect`` 决定返回哪些字段（``["chunks","timing"]`` 即只回结束提示）。
    * ``mode="execute"``：执行外部给定的 chunks（来自 ``action_id`` 或 Agent 直接给），
      与 ``_action_execute_direct`` 同一实现，``dry_run`` 时只回预览与 diff。

    并发纪律：只推理不持 run 闸（只读观测 + 软推理）；要动机械臂的两种模式在整个
    预算期间持一次 run 闸，每轮边界检查 stop/pause/hold/takeover 哨兵，提前终止并
    如实回 ``stopped_reason``。gRPC 通道在预算内复用，不再每轮重开。
    """
    if not isinstance(req, dict):
        raise ActionError("invalid json")
    mode = str(req.get("mode") or "").strip().lower()
    dry_run = req.get("dry_run") is True
    confirm = req.get("confirm") is True
    if mode == "execute" or (mode == "" and (req.get("chunks") or req.get("action_id"))
                             and not req.get("instruction") and not req.get("task")):
        # 执行通道：与 action_execute 完全同语义（预览/确认、diff、run 闸）。
        return _action_execute_direct({**req, "confirm": confirm and not dry_run}, actor=actor)
    execute = req.get("execute", True) is not False if mode != "infer" else False
    if dry_run:
        execute = False
    rounds = _int_in_range(req.get("rounds", req.get("budget_steps")), name="rounds",
                           default=1, low=1, high=MAX_ACTION_STEPS_LIMIT)
    if not execute:
        # 不自动执行 = Agent 要拿 chunks 自己改，那就没有「第 2 轮」可言；
        # 但允许**并行预演**（preview_runs>1）：同一份当前信息让 VLA 推理 N 次，
        # 全部 chunks 打包回给 Agent 横向对比（2026-10-26 用户定调）。
        preview, preview_code = _preview_inference({**req, "rounds": rounds})
        return preview, preview_code
    collect = _action_collect(req.get("collect"))
    only_chunks = collect is not None and set(collect) <= {"chunks", "timing"}
    if execute and not confirm:
        # 与 action_execute 一致的两段式保护：没 confirm 不出手，但给出完整预览，
        # Agent 一次 dry_run 就能看清将要发生什么。
        return _action_run_preview(req, rounds=rounds, collect=collect), 200
    body = dict(req)
    body.setdefault("return_images", "inline")
    _budget_spec, budget_selected, budget_digest, budget_fingerprint = (
        _budget_preview_plan(req, rounds=rounds, collect=collect))
    budget_key = _budget_preview_key(budget_digest)
    if budget_selected:
        # Pre-gate check: a missing/mismatched/explicitly changed policy must
        # not take the run gate or a motion slot.  Consumption happens inside
        # the slot, before the first inference/actuator call.
        _budget_preview_require(
            budget_key, budget_fingerprint, consume=False)
    else:
        # The budget preview was taken under an explicit policy that is now
        # gone: never auto-execute the rounds under the builtin identity.
        _budget_preview_builtin_guard(budget_key)
    guard = _srv()._control_guarded(("run",), actor=actor) if execute else nullcontext()
    started = time.time()
    with guard:
        with _direct_motion_slot(
                actor=actor, request_id=str(req.get("request_id") or ""),
                purpose="action_run"):
            if budget_selected:
                _budget_preview_require(
                    budget_key, budget_fingerprint, consume=True)
            result = _action_run_rounds(
                body, rounds=rounds, execute=execute, collect=collect,
                actor=actor)
    finished = time.time()
    result["latency_ms"] = round((finished - started) * 1000, 3)
    if only_chunks and execute:
        # 「只回结束提示」：结果只保留每轮摘要，不带 images/state/actions。
        result["rounds"] = [
            {"index": item.get("index"), "action_id": item.get("action_id"),
             "chunks_sha256": ((item.get("outputs") or {}).get("actions_sha256")),
             "rows": len(((item.get("outputs") or {}).get("actions")) or []),
             "latency_ms": (item.get("timing") or {}).get("latency_ms"),
             "executed": bool(item.get("execution"))}
            for item in result.get("rounds", [])]
    return result, 200


#: ``collect`` 的全部取值（= 响应里允许出现的字段名）。
ACTION_COLLECT_FIELDS = (
    "chunks", "chunks_stream", "frames_input", "frames_after", "pose_start", "pose_end",
    "state", "timing", "prompts", "warnings",
    # 抓夹级接触判定（2026-10-26）：grasped/empty/blocked/free/unknown + 逐爪明细。
    "contact",
)


def _action_collect(raw):
    if raw in (None, "", []):
        return None
    if isinstance(raw, str):
        values = [part.strip() for part in raw.replace(",", " ").split() if part.strip()]
    elif isinstance(raw, (list, tuple)):
        values = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise ActionError("collect 必须是字段名数组")
    unknown = [item for item in values if item not in ACTION_COLLECT_FIELDS]
    if unknown:
        raise ActionError(
            "collect 含未知字段：" + ", ".join(unknown)
            + "（可用：" + ", ".join(ACTION_COLLECT_FIELDS) + "）")
    return values


def _action_run_preview(req, *, rounds, collect):
    """Preview for the auto-executing modes (never moves the robot)."""
    backend_id, option = _action_backend_payload(req.get("backend"))
    warnings = []
    images, provenance, obs_payload = _view_frames()
    required = _required_sources(_resolved_profile(option))
    missing = [name for name in required
               if name != FIRST_FRAME_SOURCE and name not in images]
    if obs_payload.get("error"):
        warnings.append(f"observation: {obs_payload.get('error')}")
    if missing:
        warnings.append("观测缺少该后端 profile 需要的相机：" + ", ".join(missing))
    policy_spec, policy_selected, budget_digest, budget_fingerprint = (
        _budget_preview_plan(req, rounds=rounds, collect=collect))
    payload = {
        "ok": True,
        "mode": "action",
        "preview": True,
        "executed": False,
        "requires_confirmation": True,
        "rounds": rounds,
        "backend": _backend_public(backend_id, option),
        "instruction": _text(req.get("instruction"), name="instruction", limit=_INSTRUCTION_MAX),
        "task": _text(req.get("task"), name="task", limit=_INSTRUCTION_MAX),
        "collect": collect,
        "views": {name: {**provenance.get(name, {}), "present": True} for name in required
                  if name in images},
        "warnings": warnings,
        "message": ("未执行：这是预览。确认后带 confirm=true 再调用一次；"
                    "每轮会重新观测、推理并立即执行 chunks。"),
    }
    if policy_selected:
        # 预算执行的每轮 chunks 会在确认后由该策略准备；预览必须回显，
        # 否则确认者不知道自己的确认会经过哪份策略。默认路径不加键。
        payload["action_policy"] = {"id": policy_spec.id,
                                    "version": policy_spec.version,
                                    "source": policy_spec.source}
        _budget_preview_store(
            req, spec=policy_spec, selected=True, digest=budget_digest,
            fingerprint=budget_fingerprint)
    else:
        # 重新预览 builtin 会清掉同预算的陈旧显式策略票据。
        _budget_preview_forget(budget_digest)
    return payload


def _action_run_rounds(body, *, rounds, execute, collect, actor=""):
    """The budget loop itself (caller already holds the run gate when executing)."""
    robot_rpc, _ = _robot_symbols()
    if _srv().SYSTEM0_REGISTRY.connections and not _system0_connection():
        raise ActionError(
            "当前 System 0 是模拟底座，没有真实机械臂：拒绝执行或推理",
            status=409, code="simulated_system0")
    backend_id, option = _action_backend_payload(body.get("backend"))
    records = []
    stopped = ""
    if execute:
        with _ReusableRpc(option, body):
            records, stopped = _run_rounds_loop(body, rounds=rounds, execute=True,
                                                collect=collect, backend_id=backend_id,
                                                option=option, actor=actor)
    else:
        # 不自动执行的路径已在 _action_run_direct 分流到 _preview_inference；
        # 这里保留 1 轮推理（defensive：直接调本函数的旧调用方行为不变）。
        records, stopped = _run_rounds_loop(body, rounds=1, execute=False,
                                            collect=collect, backend_id=backend_id,
                                            option=option, actor=actor)
    return {
        "ok": stopped not in {"motion_failed"},
        "mode": "action",
        "executed": bool(execute),
        "backend": _backend_public(backend_id, option),
        "rounds": records,
        "rounds_requested": rounds,
        "rounds_completed": len(records),
        "stopped_reason": stopped or None,
        "semantics_warning": (
            "chunks 是左右各 6 个关节角（rad）加原生夹爪目标，逐行按 40 ms 执行，不经过 EEF/IK。"
            if option.get("transport") == "openpi-joint14" else
            "chunks 是绝对末端位姿轨迹：直接按 control_dt_s 下发，不先对齐当前位姿；"
            "要相对运动请先用 mode=\"infer\" 取 chunks，自行换算后再以 mode=\"execute\" 提交"
            "（执行需用户确认）。"
        ),
        "next": (
            "改 chunks 重执行：以 mode=\"execute\" 带上 action_id=... 与 chunks=... 并 confirm=true 提交"
            "（执行需用户确认，不会自动执行）"
            if not execute else
            "继续：以 mode=\"action\" 带 instruction=... 与 rounds=N 并 confirm=true 提交"
            "（执行需用户确认，不会自动执行）"
        ),
    }


def _run_rounds_loop(body, *, rounds, execute, collect, backend_id, option,
                     actor=""):
    """One 观测→推理（→执行）round loop; returns (records, stopped_reason)."""
    records = []
    stopped = ""
    for index in range(rounds):
        if execute and index > 0:
            reason = _budget_reason()
            if reason:
                stopped = reason
                break
        record, code = _action_infer_direct({**body, "budget_steps": None})
        if code >= 400:
            raise ActionError(record.get("error") or "推理失败", status=code,
                              code=record.get("code") or "inference_failed")
        item = {"index": index}
        if collect is None or "chunks" in collect or "chunks_stream" in collect:
            item["outputs"] = record.get("outputs")
        if collect is None or "chunks" in collect:
            item["action_id"] = record.get("action_id")
        if collect is None or "frames_input" in collect:
            item["inputs"] = record.get("inputs")
        if collect is None or "prompts" in collect:
            item["prompt"] = {"instruction": record.get("instruction"),
                              "task": record.get("task"),
                              "prompt_variant": record.get("prompt_variant")}
        if collect is None or "state" in collect:
            item["state"] = (record.get("inputs") or {}).get("state")
        if collect is None or "timing" in collect:
            item["timing"] = record.get("timing")
        if collect is None or "warnings" in collect:
            item["warnings"] = record.get("warnings")
        if execute:
            # 执行前窗口（接触判定的「增量」参考）：只读位姿，不动机器人。
            before_window = None
            if collect is None or "contact" in collect:
                try:
                    before_window = grasp_contact.grasp_window(_pose_snapshot())
                except Exception:  # noqa: BLE001 - 判定是增强，失败不阻断动作
                    before_window = None
            window = {}
            if (record.get("backend") or {}).get("transport") == "wallx-public-v2":
                from cerebellum_robot.action_public import synchronous_execution_rows
                outputs = record["outputs"]
                binding = (outputs.get("prediction") or {}).get("execution_binding")
                window["chunks"] = synchronous_execution_rows(outputs["actions"], binding)
            with _policy_auto_execute():
                execution, code = _action_execute_direct(
                    {**window, "action_id": record.get("action_id"), "confirm": True,
                     "reason": body.get("reason") or "motion_run",
                     "control_dt_s": body.get("control_dt_s") or 0,
                     "interpolation": body.get("interpolation") or 0,
                     "interpolation_mode": body.get("interpolation_mode") or "linear",
                     "target": {"mode": "direct",
                                "max_steps": body.get("max_steps") or MAX_ACTION_STEPS_LIMIT}},
                    actor=actor)
            if code >= 400:
                raise ActionError(execution.get("error") or "执行失败", status=code,
                                  code=execution.get("code") or "motion_failed")
            item["execution"] = {
                "ok": execution.get("ok"), "executed": execution.get("executed"),
                "result": execution.get("result"),
                "latency_ms": execution.get("latency_ms"),
                # 实际下发的节拍/插值（审计轨迹时长与速度用；过去从不回显）。
                # 0 表示"用默认"，robot_rpc 最终按 0.01s 下发——这里回有效值。
                "control_dt_s": execution.get("effective_control_dt_s")
                                or execution.get("control_dt_s"),
                "interpolation": execution.get("effective_interpolation",
                                               execution.get("interpolation")),
                "interpolation_mode": execution.get("interpolation_mode"),
            }
            pose = None
            if collect is not None and ("pose_end" in collect or "state" in collect
                                        or "contact" in collect):
                pose = _pose_snapshot()
                if "pose_end" in collect:
                    item["pose_end"] = pose
                if "state" in collect:
                    item["state_end"] = pose
            if collect is None or "contact" in collect:
                try:
                    if pose is None:
                        pose = _pose_snapshot()
                    window = grasp_contact.grasp_window(pose, execution.get("last_command"))
                    item["contact"] = grasp_contact.evaluate_contact(
                        window, before=before_window)
                except Exception as exc:  # noqa: BLE001 - 判定失败不阻断
                    item["contact"] = {"verdict": "unknown",
                                       "error": f"{type(exc).__name__}: {exc}"}
            if collect is not None and "frames_after" in collect or (
                    collect is None and body.get("return_images") == "inline"):
                inline = str(body.get("return_images") or "").strip().lower() == "inline"
                item["frames_after"] = _after_frames(inline=inline)
        records.append(item)
        if execute and not item["execution"].get("ok"):
            stopped = "motion_failed"
            break
    return records, stopped


def _after_frames(inline: bool = False):
    """Observation frames captured right after one execution round.

    默认只回引用（id + 时刻 + attachment 句柄）；``inline=True`` 时**同时**带上
    每路像素（base64 + media_type）。2026-10-26 现场评估：Agent 每轮都要「执行
    一次 + 再读一次画面」，25 轮里多出 15 次调用就是因为它——`return_images=
    "inline"` 此前对 frames_after 无效。
    """
    try:
        payload = _srv()._obs_payload(force_fresh=True, include_images=bool(inline))
    except Exception as exc:  # noqa: BLE001 - diagnostics are best effort
        return {"error": f"{type(exc).__name__}: {exc}"}
    images = payload.get("images") or []
    body = {
        "observation_id": payload.get("observation_id"),
        "captured_at_unix_ms": payload.get("captured_at_unix_ms"),
        "cache": payload.get("cache") or {},
        "error": payload.get("error"),
        "frames": [
            {
                "stream_id": image.get("stream_id"),
                "frame_id": image.get("frame_id"),
                "timestamp_unix_ms": image.get("timestamp_unix_ms"),
                "byte_length": image.get("byte_length"),
                "ref": "attachment://frame/" + str(image.get("stream_id")) + "/" + str(image.get("frame_id")),
            }
            for image in images if isinstance(image, dict)
        ],
    }
    if inline:
        body["images"] = [
            {
                "stream_id": image.get("stream_id"),
                "frame_id": image.get("frame_id"),
                "timestamp_unix_ms": image.get("timestamp_unix_ms"),
                "media_type": image.get("media_type") or "image/jpeg",
                "byte_length": image.get("byte_length"),
                "base64": image.get("base64"),
            }
            for image in images if isinstance(image, dict) and image.get("base64")
        ]
    return body

def _pose_snapshot():
    """Current robot pose from the motion RPC, or None when unavailable."""
    try:
        robot_rpc, _ = _robot_symbols()
        rpc = _open_rpc(None)
        try:
            state = rpc.get_state()
            # rpc.get_state() 返回的是裸机器人状态 dict（left/right/...），
            # 而 _state_from_robot 要的是 observer 视图 {"robot": ...}——旧代码
            # 直接塞裸 dict，于是 pose_end 每次都报「读不到机器人实时位姿」，
            # 而同一次回执的 execution.final_state 却带着完整 end_pose。
            return _srv()._control_public(_state_from_robot({"robot": state}))
        finally:
            _release_rpc(rpc)
    except Exception as exc:  # noqa: BLE001 - pose is best effort
        return {"error": f"{type(exc).__name__}: {exc}"}


# ---- 预算内复用同一条 gRPC 通道 ---------------------------------------------
#
# 原 `_action_infer_direct` 每次推理都 `_open_rpc` 再 `close`：一次预算 N 轮就要
# 开关 N 次通道（gRPC 握手 + HTTP/2 预热在真机上约 5~15ms×2，且每轮都要重新
# 建 VLA WebSocket 会话）。这里在 `_action_run_rounds` 生命周期内放一个通道
# 覆盖，`_action_infer_direct`/`_action_execute_direct` 用 `_open_rpc` 时直接取
# 它；出了预算立即关闭。覆盖只对**当前线程**生效（thread-local），因此并发的
# 其它请求照旧各自开关通道，不会串用。
_RUN_RPC_LOCAL = threading.local()


class _ReusableRpc:
    """Context manager that lends one RobotRpc to every call inside a budget."""

    def __init__(self, option, body):
        self.option = option
        self.body = body
        self.rpc = None

    def __enter__(self):
        self.rpc = _open_rpc(self.option)
        # 标记"这条通道归预算所有"：预算内的单次调用只借用，不许关。
        try:
            self.rpc._budget_leased = True
        except Exception:  # noqa: BLE001 - 对象可能不允许设属性
            pass
        _RUN_RPC_LOCAL.active = self
        _RUN_RPC_LOCAL.rpc = self.rpc
        return self

    def __exit__(self, *exc_info):
        _RUN_RPC_LOCAL.active = None
        _RUN_RPC_LOCAL.rpc = None
        if self.rpc is not None:
            try:
                self.rpc._budget_leased = False
            except Exception:  # noqa: BLE001
                pass
            _release_rpc(self.rpc)
        return False


def _active_budget_rpc():
    """The RobotRpc borrowed by the enclosing budget, if any."""
    active = getattr(_RUN_RPC_LOCAL, "active", None)
    return getattr(_RUN_RPC_LOCAL, "rpc", None) if active is not None else None


def _budget_reason():
    """Stop/pause/hold/takeover reasons, judging the ACTIVE run only.

    `_preempt_check` 内部的哨兵路径按「当前活动 run」判定；预算执行时平台可能
    没有 run（Agent 直接指挥机械臂），那时不应把旧 run 留下的哨兵当成停止原因。
    因此只有「有活动 task_id」时才转发原因，否则返回 None。
    """
    try:
        if not _srv()._active.get("task_id"):
            return None
    except Exception:  # noqa: BLE001 - missing state must not stop the loop
        return None
    return _preempt_check()()

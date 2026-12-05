#!/usr/bin/env python3
"""录制收尾（finalize）的持久化队列：包的编码/打包/tar 导出脱离 run 线程。

定位
----
recordings._recording_enqueue_finish 在 run 线程里只做秒级 collect（冻结收账/
停会话/归档/拷帧/state.json 落盘），分钟级重头（视频编码、zip、manifest 定稿、
标准 bag tar 导出、自动上传入队）由本队列的 worker 在后台推进。结构对齐
platform/upload_queue.py（JSONL 持久化 + 崩溃恢复 + 退避 + worker 循环 +
pause/resume + clock 注入），差别：

- 记录极简、task_id 为键（一个包 = 一个 run）。上下文不在记录里——worker
  经 recordings._finalize_rebuild_ctx 从包内 manifest/state.json/_finalize_tail.json
  重建（encode_pending_video 已验证的模式），记录永不与包状态背离；
- 软重试：worker 报「延后」（worker 槽忙 / flock 让位耗尽，即
  _encode_videos_in_subprocess 的 defer 语义）不耗 attempts——收尾不丢靠队列
  （2026-09-15 现场 19 并发事故的纪律），只推 60s 再试；
- 硬失败才耗 attempts（默认 3 次→failed）；failed 的包 manifest 停在
  finalizing，平台重启时 sweep_interrupted_recordings 重新入队（新一轮预算）。

并发旋钮层级（别混）：
  CEREBELLUM_FINALIZE_QUEUE_WORKERS     队列 worker 线程数（同时在编的包数）
  CEREBELLUM_FINALIZE_MAX_WORKERS       收尾子进程硬闸（recordings，默认 1）
  CEREBELLUM_FINALIZE_THREADS*/CPUSET*/PARALLEL/CHUNKS  单次编码的进程内资源
默认全部 1/保守档 = 与拆分前相同的防风暴姿态；flock 与子进程闸在 workers>1
时仍是物理护栏。

v1 无 cancel：在传的编码子进程不可安全中断（分片写盘中途 kill = 整包重编），
pending 项由 pause 覆盖；在传项跑完即停。

provider 注入（server 接线）：set_idle_probe / set_takeover_summary 在 drain
时读取（单例可能先于 server 接线被第一条入队创建，绑构造期会拿到 None）。
recordings 与本模块互相 lazy import（recordings._recording_enqueue_finish ←
这里；默认 worker → recordings.finalize_one），无 import 环。
"""

from __future__ import annotations

from cpu_accounting import cpu_scope
import itertools
import json
import os

from data_sources.data_root import data_path
import threading
import time
import uuid

_DEFAULT_QUEUE_DIR = data_path("finalize_queue")
_QUEUE_FILE_NAME = "finalize_queue.jsonl"

_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_BACKOFF_BASE_S = 30.0
_DEFAULT_BACKOFF_CAP_S = 3600.0
_DEFAULT_WORKER_INTERVAL_S = 5.0
# 软重试（deferred）的固定延迟：比硬退避短——defer 是「现在不该编」，不是「编坏了」。
_DEFER_RETRY_S = 60.0

STATE_PENDING = "pending"
STATE_FINALIZING = "finalizing"
STATE_DONE = "done"
STATE_FAILED = "failed"
_STATES = (STATE_PENDING, STATE_FINALIZING, STATE_DONE, STATE_FAILED)

_TMP_SEQUENCE = itertools.count()
_NL = chr(10)

# server 注入的判据槽（drain 时读取；未注入 = None → finalize 侧按缺省处理）。
_IDLE_PROBE = {"fn": None}
_TAKEOVER_SUMMARY = {"fn": None}


def _now_ms():
    return int(time.time() * 1000)


def _manifest_generation(package_dir):
    """Recording generation/token from a package manifest, best effort."""
    try:
        with open(os.path.join(str(package_dir), "manifest.json"),
                  encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError, TypeError):
        return ""
    if not isinstance(manifest, dict):
        return ""
    return str(manifest.get("record_request_id") or "")


def _env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def set_idle_probe(fn):
    """server.main 注入平台空闲判据（recordings._wait_for_finalize_window 用）。"""
    _IDLE_PROBE["fn"] = fn


def set_takeover_summary(fn):
    """server.main 注入接管会话摘要读取器（manifest "takeover" 块用）。"""
    _TAKEOVER_SUMMARY["fn"] = fn


def _default_worker(task_id, package_dir):
    """默认收尾动作：recordings.finalize_one（从包内重建 ctx 并完成定稿）。

    返回 {"ok", "deferred", "error", "manifest"}；任何异常吞成 error——
    worker 循环绝不因单包故障退出。"""
    import recordings
    return recordings.finalize_one(
        task_id,
        takeover_summary=_TAKEOVER_SUMMARY["fn"],
        idle_probe=_IDLE_PROBE["fn"])


class FinalizeQueue:
    """持久化收尾队列；实例本身即一个队列句柄（可多线程共享）。"""

    def __init__(self, queue_dir=None, *, max_attempts=None,
                 backoff_base_s=None, backoff_cap_s=None, worker=None,
                 clock_ms=None):
        if queue_dir is None:
            env_dir = os.environ.get("CEREBELLUM_FINALIZE_QUEUE_DIR", "").strip()
            queue_dir = env_dir or _DEFAULT_QUEUE_DIR
        self._queue_dir = os.path.abspath(queue_dir)
        self._queue_path = os.path.join(self._queue_dir, _QUEUE_FILE_NAME)
        self._max_attempts = (int(max_attempts) if max_attempts is not None
                              else _env_int("CEREBELLUM_FINALIZE_QUEUE_MAX_ATTEMPTS",
                                            _DEFAULT_MAX_ATTEMPTS))
        self._backoff_base_s = (float(backoff_base_s)
                                if backoff_base_s is not None
                                else _env_float(
                                    "CEREBELLUM_FINALIZE_QUEUE_BACKOFF_BASE_S",
                                    _DEFAULT_BACKOFF_BASE_S))
        self._backoff_cap_s = (float(backoff_cap_s)
                               if backoff_cap_s is not None
                               else _env_float(
                                   "CEREBELLUM_FINALIZE_QUEUE_BACKOFF_CAP_S",
                                   _DEFAULT_BACKOFF_CAP_S))
        # worker 为 None 时用模块默认（recordings.finalize_one）；测试可注入 fake。
        self._worker = worker
        self._clock_ms = clock_ms or _now_ms
        self._lock = threading.RLock()
        self._records = {}   # id -> record（保持插入=首次入队顺序）
        self._index = {}     # task_id -> id（入队幂等）
        self._appended = 0   # 自上次重写以来追加的行数
        self._last_ms = 0    # created_ms 单调递增，保证同毫秒入队仍按 FIFO
        # 全局暂停：置位后 drain 不再取新任务；在传项跑到完成（编码子进程
        # 不可安全中断）。持久化成标记文件，重启后仍保持暂停语义。
        self._paused_path = os.path.join(self._queue_dir, "PAUSED")
        self._paused = os.path.isfile(self._paused_path)
        self._claims_suspended = False
        self._load_locked()

    # ------------------------------------------------------------------ 只读属性
    @property
    def queue_dir(self):
        return self._queue_dir

    @property
    def queue_path(self):
        return self._queue_path

    @property
    def max_attempts(self):
        return self._max_attempts

    @property
    def paused(self):
        return self._paused

    # ------------------------------------------------------------------ 持久化
    def _load_locked(self):
        """从 JSONL 尽力恢复：后写覆盖先写，坏行/截断行忽略；
        崩溃残留的 finalizing 回 pending 重新排期（worker 无租约标记，重启即弃）。"""
        self._records = {}
        self._index = {}
        self._appended = 0
        if not os.path.isfile(self._queue_path):
            return
        try:
            with open(self._queue_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                    except ValueError:
                        continue  # 崩溃残留的半截行
                    if not isinstance(raw, dict):
                        continue
                    rec = self._normalize(raw)
                    rid = rec.get("id")
                    if not rid:
                        continue
                    self._records[rid] = rec
                    self._index[str(rec.get("task_id") or "")] = rid
        except OSError:
            return
        self._appended = len(self._records)
        self._last_ms = max(
            (int(rec["created_ms"]) for rec in self._records.values()),
            default=0)
        now = self._clock_ms()
        recovered = []
        for rec in self._records.values():
            if rec.get("state") == STATE_FINALIZING:
                rec["state"] = STATE_PENDING
                rec["next_attempt_ms"] = now
                rec["updated_ms"] = now
                recovered.append(rec)
        for rec in recovered:
            self._append_locked(rec)

    def _normalize(self, raw):
        rec = dict(raw)
        rec["id"] = str(rec.get("id") or uuid.uuid4().hex)
        rec["task_id"] = str(rec.get("task_id") or "")
        rec["package_dir"] = os.path.abspath(str(rec.get("package_dir") or ""))
        rec["generation"] = str(rec.get("generation") or "")
        try:
            rec["attempts"] = max(0, int(rec.get("attempts") or 0))
        except (TypeError, ValueError):
            rec["attempts"] = 0
        try:
            rec["next_attempt_ms"] = int(rec.get("next_attempt_ms") or 0)
        except (TypeError, ValueError):
            rec["next_attempt_ms"] = 0
        state = rec.get("state")
        rec["state"] = state if state in _STATES else STATE_PENDING
        rec["last_error"] = str(rec.get("last_error") or "")
        now = self._clock_ms()
        for field in ("created_ms", "updated_ms"):
            try:
                rec[field] = int(rec.get(field) or now)
            except (TypeError, ValueError):
                rec[field] = now
        return rec

    def _append_locked(self, rec):
        """追加一条记录快照；必要时原子重写压缩。失败静默（尽力持久化）。"""
        try:
            os.makedirs(self._queue_dir, exist_ok=True)
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            with open(self._queue_path, "a", encoding="utf-8") as handle:
                handle.write(line + _NL)
        except OSError:
            return
        self._appended += 1
        if self._appended > max(64, 4 * len(self._records)):
            self._rewrite_locked()

    def _rewrite_locked(self):
        """原子重写整个 JSONL（tmp + os.replace），压缩追加历史。"""
        tmp = "%s.tmp-%d-%d" % (self._queue_path, os.getpid(), next(_TMP_SEQUENCE))
        try:
            os.makedirs(self._queue_dir, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as handle:
                for rec in self._records.values():
                    handle.write(json.dumps(rec, ensure_ascii=False,
                                            separators=(",", ":")) + _NL)
            os.replace(tmp, self._queue_path)
            self._appended = len(self._records)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ------------------------------------------------------------------ 入队
    def _reopen_manifest(self, task_id, package_dir):
        """force 重开时把包 manifest 翻回 finalizing（best-effort，不抛）。

        只翻 error/ready 终态（pending/finalizing 本来就不是终态）；写失败/
        manifest 缺失都静默降级——队列侧重开已生效，worker 侧对重启旧伤
        error 有 finalize_one 的自救路径，普通 error 包最多多一次幂等直过
        （如实降级，不挡重排）。"""
        del task_id  # 路径已含 task_id；参数保留给日志/子类
        try:
            import data_sources.json_store as json_store
            import recordings as _recordings
            path = os.path.join(str(package_dir), "manifest.json")
            manifest = json_store.read_dict(path)
            if not isinstance(manifest, dict):
                return
            if str(manifest.get("status") or "") not in ("error", "ready"):
                return
            manifest["status"] = "finalizing"
            _recordings._write_manifest(path, manifest)
        except Exception:  # noqa: BLE001 - 翻牌失败绝不挡入队主链
            pass

    def enqueue(self, task_id, package_dir=None, *, force=False,
                generation=None):
        """入队一个包的收尾；同一 recording generation 幂等。

        - 同一 generation 且 pending/finalizing：原样返回（不重复入队、不打断
          在传项）；
        - 已存在且 failed：显式 requeue，attempts 清零回 pending；
        - 已存在且 done + 新 generation（或 force=True）：重开回 pending；旧
          task_id 的完成记录不能吞掉同 ID 的新录制；
        - 全新入队 + manifest 已终态（error/ready）+ force=True：把 manifest
          翻回 finalizing（requeue 端点的「重收尾」语义要落到包上——否则
          worker 侧 finalize_one 的幂等直过会让 force 白排。见 9-15 旧伤
          修复：error 包的重新收尾必须两处一起翻）；
        - package_dir 缺省由 RECORDINGS_ROOT 推导（recordings._recording_dir），
          显式传入时以传入为准（测试/迁移包目录用）。
        返回记录副本（dict）。"""
        task_id = str(task_id)
        incoming_generation = str(generation or "")
        if not incoming_generation and package_dir is not None:
            incoming_generation = _manifest_generation(package_dir)
        with self._lock:
            rid = self._index.get(task_id)
            rec = self._records.get(rid) if rid else None
            reopened = False
            changed = False
            if rec is not None:
                current_generation = str(rec.get("generation") or "")
                new_generation = incoming_generation or current_generation
                if rec["state"] == STATE_FAILED:
                    rec["state"] = STATE_PENDING
                    rec["attempts"] = 0
                    rec["last_error"] = ""
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    rec["generation"] = new_generation
                    if package_dir is not None:
                        rec["package_dir"] = os.path.abspath(str(package_dir))
                    changed = True
                elif rec["state"] == STATE_DONE and (
                        force or (incoming_generation
                                  and incoming_generation != current_generation)):
                    rec["state"] = STATE_PENDING
                    rec["attempts"] = 0
                    rec["last_error"] = ""
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    rec["generation"] = new_generation
                    if package_dir is not None:
                        rec["package_dir"] = os.path.abspath(str(package_dir))
                    changed = True
                    reopened = True
                elif rec["state"] == STATE_PENDING and incoming_generation and (
                        incoming_generation != current_generation):
                    # A pending (not in-flight) old generation is safe to
                    # supersede atomically; a finalizing worker is not.
                    rec["generation"] = incoming_generation
                    rec["attempts"] = 0
                    rec["last_error"] = ""
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    if package_dir is not None:
                        rec["package_dir"] = os.path.abspath(str(package_dir))
                    changed = True
                if changed:
                    self._append_locked(rec)
            package_dir_abs = None
            if rec is not None:
                package_dir_abs = rec["package_dir"]
            elif package_dir is not None:
                package_dir_abs = os.path.abspath(str(package_dir))
            else:
                import recordings as _recordings
                package_dir_abs = _recordings._recording_dir(task_id)
            # force 重开（done→pending 或全新入队）时把包 manifest 一并翻回
            # finalizing：requeue 端点的「重收尾」必须落到包上，否则 worker
            # 侧 finalize_one 的幂等直过会让 force 白排。失败只降级为队列侧
            # 重开（重启旧伤 error 另有 finalize_one 的自救路径兜底）。
            if force and (reopened or rec is None):
                self._reopen_manifest(task_id, package_dir_abs)
            if rec is not None:
                return dict(rec)
            raw_now = self._clock_ms()
            created = raw_now
            if created <= self._last_ms:
                created = self._last_ms + 1
            self._last_ms = created
            if package_dir is None:
                # 与 recordings 同 root 约定：缺省包目录 = RECORDINGS_ROOT/<task_id>
                import recordings as _recordings
                package_dir = _recordings._recording_dir(task_id)
            rec = {
                "id": uuid.uuid4().hex,
                "task_id": task_id,
                "package_dir": os.path.abspath(str(package_dir)),
                "generation": incoming_generation,
                "attempts": 0,
                "next_attempt_ms": raw_now,
                "state": STATE_PENDING,
                "last_error": "",
                "created_ms": created,
                "updated_ms": created,
            }
            self._records[rec["id"]] = rec
            self._index[task_id] = rec["id"]
            self._append_locked(rec)
            return dict(rec)

    # ------------------------------------------------------------------ 状态
    def item(self, task_id):
        with self._lock:
            record = self._records.get(self._index.get(task_id))
            return dict(record) if record is not None else None

    def status(self):
        """队列快照：目录/文件路径、各状态计数与全部记录副本。"""
        with self._lock:
            counts = {state: 0 for state in _STATES}
            for rec in self._records.values():
                counts[rec["state"]] = counts.get(rec["state"], 0) + 1
            return {
                "queue_dir": self._queue_dir,
                "queue_path": self._queue_path,
                "paused": self._paused,
                "total": len(self._records),
                "counts": counts,
                "pending": counts[STATE_PENDING],
                "finalizing": counts[STATE_FINALIZING],
                "done": counts[STATE_DONE],
                "failed": counts[STATE_FAILED],
                "items": [dict(rec) for rec in self._records.values()],
            }

    # ------------------------------------------------------------- 暂停/续跑
    def pause(self) -> bool:
        """全局暂停：drain 不再取新任务；在传项跑到完成。返回是否发生了翻转。"""
        with self._lock:
            was = self._paused
            self._paused = True
            try:
                os.makedirs(self._queue_dir, exist_ok=True)
                with open(self._paused_path, "a", encoding="utf-8"):
                    pass
            except OSError:
                pass
            return not was

    def resume(self) -> bool:
        """恢复队列：清暂停标记（drain 由 worker 循环/显式 drain 推进）。"""
        with self._lock:
            was = self._paused
            self._paused = False
            try:
                os.unlink(self._paused_path)
            except OSError:
                pass
            return was

    def set_held(self, task_ids, held):
        """Reserve selected pending packages for an explicit single-task drain."""
        with self._lock:
            records = [self._records.get(self._index.get(task)) for task in task_ids]
            if any(record is None or record["state"] != STATE_PENDING for record in records):
                raise ValueError("all selected recordings must be pending")
            for record in records:
                if record.get("held", False) != held:
                    record["held"] = held
                    record["updated_ms"] = self._clock_ms()
                    self._append_locked(record)

    # ------------------------------------------------------------------ drain
    def _backoff_ms(self, attempts):
        return int(min(self._backoff_cap_s,
                       self._backoff_base_s * (2 ** max(0, attempts - 1))) * 1000)

    def _fail_locked(self, rec, error, now):
        rec["attempts"] = int(rec["attempts"]) + 1
        rec["last_error"] = str(error or "")
        if rec["attempts"] >= self._max_attempts:
            rec["state"] = STATE_FAILED
            rec["next_attempt_ms"] = 0
        else:
            rec["state"] = STATE_PENDING
            rec["next_attempt_ms"] = now + self._backoff_ms(rec["attempts"])
        rec["updated_ms"] = now
        self._append_locked(rec)

    def _due_ids_locked(self, now, limit, *, include_held=False):
        ids = [rec["id"] for rec in self._records.values()
               if rec["state"] == STATE_PENDING
               and (include_held or not rec.get("held"))
               and int(rec["next_attempt_ms"]) <= now]
        ids.sort(key=lambda rid: (self._records[rid]["created_ms"], rid))
        if limit is not None:
            ids = ids[:max(0, int(limit))]
        return ids

    def suspend_claims(self) -> bool:
        """Freeze new claims for an in-process maintenance window if idle."""
        with self._lock:
            if any(rec["state"] == STATE_FINALIZING for rec in self._records.values()):
                return False
            self._claims_suspended = True
            return True

    def resume_claims(self):
        with self._lock:
            self._claims_suspended = False

    def drain_once(self, *, limit=None, worker=None, task_id=None):
        """推进一轮到期收尾，返回本轮实际处理的条目数。

        claim-check：锁内 pending→finalizing 落盘 → 锁外跑 worker（分钟级，
        不阻塞入队/查询）→ 回写。worker 结果映射：
        ok → done；deferred（软重试）→ pending、60s、attempts 不加；
        其余失败 → attempts+1 退避，达上限转 failed（manifest 保持
        finalizing，重启 sweep 重新入队）。"""
        worker = worker or self._worker or _default_worker
        processed = 0
        if self._paused and task_id is None:
            return processed
        with self._lock:
            if self._claims_suspended:
                return processed
            ids = self._due_ids_locked(
                self._clock_ms(), limit if task_id is None else None,
                include_held=task_id is not None)
            if task_id is not None:
                ids = [rid for rid in ids if rid == self._index.get(task_id)]
        for rid in ids:
            with self._lock:
                if self._claims_suspended:
                    break
                rec = self._records.get(rid)
                if rec is None or rec["state"] != STATE_PENDING:
                    continue
                if task_id is None and (self._paused or rec.get("held")):
                    continue
                now = self._clock_ms()
                if int(rec["next_attempt_ms"]) > now:
                    continue
                rec["state"] = STATE_FINALIZING
                rec["updated_ms"] = now
                self._append_locked(rec)
                claimed_task_id = rec["task_id"]
                package_dir = rec["package_dir"]
                generation = str(rec.get("generation") or "")

            # 收尾在锁外（分钟级编码）：入队/查询/暂停不受阻。worker 任何
            # 异常吞成失败回写，循环不死。
            try:
                with cpu_scope("finalize"):
                    outcome = worker(claimed_task_id, package_dir)
                if not isinstance(outcome, dict):
                    outcome = {"ok": bool(outcome)}
                ok = bool(outcome.get("ok"))
                deferred = bool(outcome.get("deferred"))
                error = str(outcome.get("error") or "")
            except Exception as exc:  # noqa: BLE001 - 单包异常绝不击穿 worker
                ok = False
                deferred = False
                error = "%s: %s" % (type(exc).__name__, exc)

            with self._lock:
                rec = self._records.get(rid)
                if (rec is None or rec["state"] != STATE_FINALIZING
                        or str(rec.get("generation") or "") != generation):
                    # reset() or a newer generation superseded this attempt:
                    # its old completion must not mark the new job done.
                    processed += 1
                    continue
                now = self._clock_ms()
                if ok:
                    rec["attempts"] = int(rec["attempts"]) + 1
                    rec["state"] = STATE_DONE
                    rec["last_error"] = ""
                    rec["next_attempt_ms"] = 0
                    rec["updated_ms"] = now
                    self._append_locked(rec)
                elif deferred:
                    # 软重试：不耗预算（defer 是「现在不该编」，不是「编坏了」）。
                    rec["state"] = STATE_PENDING
                    rec["last_error"] = error or "deferred (worker busy)"
                    rec["next_attempt_ms"] = now + int(_DEFER_RETRY_S * 1000)
                    rec["updated_ms"] = now
                    self._append_locked(rec)
                else:
                    self._fail_locked(rec, error, now)
            processed += 1
        return processed

    def run_worker(self, stop_event, interval_s=_DEFAULT_WORKER_INTERVAL_S):
        """后台循环：drain_once -> 等待 interval_s（可被 stop_event 立即打断）。

        单轮任何异常都被吞掉，worker 不退出；stop_event 置位后函数返回。"""
        interval = max(0.0, float(interval_s))
        while not stop_event.is_set():
            try:
                self.drain_once()
            except Exception:  # noqa: BLE001 - worker 必须长寿
                pass
            stop_event.wait(interval)


_DEFAULT_QUEUE_LOCK = threading.Lock()
_DEFAULT_QUEUE = None


def default_queue():
    """进程内默认队列单例：collect 入队与 HTTP worker 共用同一个实例。

    （队列本身是文件持久化的，多实例也能工作；单例只是避免同一进程里两套内存
    视图互相看不见 pending 变化。）"""
    global _DEFAULT_QUEUE
    if _DEFAULT_QUEUE is None:
        with _DEFAULT_QUEUE_LOCK:
            if _DEFAULT_QUEUE is None:
                _DEFAULT_QUEUE = FinalizeQueue()
    return _DEFAULT_QUEUE

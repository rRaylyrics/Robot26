#!/usr/bin/env python3
"""标准 bag 云端上传的持久化队列 + 自动重试 + 断点续传（Gap2 队列化）。

定位
----
platform/standard_bag_upload.py 提供的是单次上传动作（oss2 直传 /
预签名 URL 流式 PUT），调用即尝试、失败即返回。本模块把它升级为
「落盘队列 + 自动重试 + 断点续传」，对齐厂商 recorder 的上传队列语义：

- file_manager.cpp 的 pending_upload_queue_ / upload_failed_bags_queue_：
  入队（去重）、逐条 drain、失败进 failed 队列保留待重传，done 不再碰；
- bag_uploader/upload_logger + upload_helper：每次尝试记录目的地与结果；
- DrainPendingUploads：串行推进，单条失败不清空后续。

与厂商的区别：本队列把「待传/成功/失败」状态落盘为 JSONL，进程重启后
未完成项自动恢复；并显式实现指数退避与文件大小变化触发的重传。

持久化
------
默认目录 /data/cerebellum/upload_queue（环境变量
CEREBELLUM_UPLOAD_QUEUE_DIR 覆盖），队列文件 upload_queue.jsonl。
采用追加式 JSONL：每次状态变更追加一条记录全量快照，加载时按 id
后写覆盖先写；文件行数超过阈值时原子重写压缩（tmp + os.replace）。崩溃
留下的半截末行在加载时被静默丢弃，不会污染队列。

记录字段
--------
id / task_id / package_dir / bag_name / file / size_bytes / attempts /
next_attempt_ms / state(pending|uploading|done|failed) / last_error /
created_ms / updated_ms / remote

线程安全
--------
所有内存状态与文件写都在 threading.RLock 下完成；网络上传在锁外执行，
避免 GB 级 tar 的长耗时阻塞入队与状态查询。同一进程内两个 worker 并发
drain 时，靠「选中 -> 锁内复核 state 并置 uploading」保证同一条只被一个
worker 领取。

重试与恢复语义
--------------
- 成功 -> done，永不再试；
- 失败 -> attempts += 1；未达 max_attempts 回 pending 并按
  min(backoff_cap_s, backoff_base_s * 2**(attempts-1)) 计算
  next_attempt_ms；达到上限转 failed 并保留，等待显式 enqueue
  重新入队（requeue 会清零 attempts）；
- 上传前比对 size_bytes：文件被重写 / 大小变化则重置 attempts 重传，
  实现「换了一份文件就按新文件断点续传」；
- 上传前记录 uploading 的项在进程重启加载时回到 pending（崩溃恢复）；
- uploader 抛出的任何异常都被吞成 last_error，worker 不因单条失败退出。

依赖
----
仅标准库 + standard_bag_upload（默认 uploader）。零第三方依赖。
"""

from __future__ import annotations

import itertools
import json
import os

from data_sources.data_root import data_path
import threading
import time
import uuid

try:  # 兼容 package 导入（platform.upload_queue）与脚本/测试直导
    from . import standard_bag_upload
except ImportError:  # pragma: no cover - 取决于调用方 sys.path
    import standard_bag_upload


_DEFAULT_QUEUE_DIR = data_path("upload_queue")
_QUEUE_FILE_NAME = "upload_queue.jsonl"

_DEFAULT_MAX_ATTEMPTS = 6
_DEFAULT_BACKOFF_BASE_S = 5.0
_DEFAULT_BACKOFF_CAP_S = 3600.0
_DEFAULT_WORKER_INTERVAL_S = 5.0

STATE_PENDING = "pending"
STATE_UPLOADING = "uploading"
STATE_DONE = "done"
STATE_FAILED = "failed"
_STATES = (STATE_PENDING, STATE_UPLOADING, STATE_DONE, STATE_FAILED)

# 同进程 tmp 文件名的唯一化序号。
_TMP_SEQUENCE = itertools.count()
_NL = chr(10)


def _now_ms():
    return int(time.time() * 1000)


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


def _default_uploader(package_dir, bag_name):
    """默认上传动作：复用 standard_bag_upload 的两条通道。"""
    return standard_bag_upload.upload_standard_bag(package_dir, bag_name)


def _normalize_dir(path):
    return os.path.abspath(os.path.expanduser(str(path)))


class UploadQueue:
    """持久化上传队列；实例本身即一个队列句柄（可多线程共享）。"""

    def __init__(self, queue_dir=None, *, max_attempts=None,
                 backoff_base_s=None, backoff_cap_s=None, uploader=None,
                 clock_ms=None):
        if queue_dir is None:
            env_dir = os.environ.get("CEREBELLUM_UPLOAD_QUEUE_DIR", "").strip()
            queue_dir = env_dir or _DEFAULT_QUEUE_DIR
        self._queue_dir = _normalize_dir(queue_dir)
        self._queue_path = os.path.join(self._queue_dir, _QUEUE_FILE_NAME)
        self._max_attempts = (int(max_attempts) if max_attempts is not None
                              else _env_int("CEREBELLUM_UPLOAD_MAX_ATTEMPTS",
                                            _DEFAULT_MAX_ATTEMPTS))
        self._backoff_base_s = (float(backoff_base_s)
                                if backoff_base_s is not None
                                else _env_float("CEREBELLUM_UPLOAD_BACKOFF_BASE_S",
                                                _DEFAULT_BACKOFF_BASE_S))
        self._backoff_cap_s = (float(backoff_cap_s)
                               if backoff_cap_s is not None
                               else _env_float("CEREBELLUM_UPLOAD_BACKOFF_CAP_S",
                                               _DEFAULT_BACKOFF_CAP_S))
        # uploader 为 None 时用模块默认（standard_bag_upload）；测试可注入 fake。
        self._uploader = uploader
        self._clock_ms = clock_ms or _now_ms
        self._lock = threading.RLock()
        self._records = {}   # id -> record（保持插入=首次入队顺序）
        self._index = {}     # (package_dir, bag_name) -> id（入队幂等）
        self._appended = 0   # 自上次重写以来追加的行数
        self._last_ms = 0    # created_ms 单调递增，保证同毫秒入队仍按 FIFO
        # 全局暂停（2026-09-16）：置位后 drain 不再取新任务（在传的到分片边界
        # 停下并保留续传账本）。持久化成标记文件，进程重启后仍保持暂停语义。
        self._paused_path = os.path.join(self._queue_dir, "PAUSED")
        self._paused = os.path.isfile(self._paused_path)
        # 在传项的取消信号：cancel() 置位 → uploader 在分片边界停（见
        # drain_once 的 cancel_check 注入）。
        self._cancel_event = threading.Event()
        self._active_rid = None
        # discard（彻底取消）的在传请求登记：task_id -> True；drain 收尾
        # 消费（删记录）而不是回写 pending/held。见 discard()。
        self._discard_requests = {}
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
    def backoff_base_s(self):
        return self._backoff_base_s

    @property
    def backoff_cap_s(self):
        return self._backoff_cap_s

    # ------------------------------------------------------------------ 持久化
    @staticmethod
    def _key(package_dir, bag_name):
        return (_normalize_dir(package_dir), str(bag_name))

    def _load_locked(self):
        """从 JSONL 尽力恢复：后写覆盖先写，坏行/截断行忽略。"""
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
                    self._index[self._key(rec["package_dir"],
                                          rec["bag_name"])] = rid
        except OSError:
            return
        self._appended = len(self._records)
        self._last_ms = max(
            (int(rec["created_ms"]) for rec in self._records.values()),
            default=0)
        # 进程重启恢复：崩溃时停留在 uploading 的项回到 pending 重新排期。
        now = self._clock_ms()
        recovered = []
        for rec in self._records.values():
            if rec.get("state") == STATE_UPLOADING:
                rec["state"] = STATE_PENDING
                rec["next_attempt_ms"] = now
                rec["updated_ms"] = now
                recovered.append(rec)
        for rec in recovered:
            self._append_locked(rec)

    def _normalize(self, raw):
        rec = dict(raw)
        rec["id"] = str(rec.get("id") or uuid.uuid4().hex)
        rec["package_dir"] = _normalize_dir(rec.get("package_dir") or "")
        rec["bag_name"] = str(rec.get("bag_name") or "")
        rec["file"] = str(rec.get("file") or (rec["bag_name"] + ".tar"))
        rec["task_id"] = rec.get("task_id")
        size = rec.get("size_bytes")
        if size is None:
            rec["size_bytes"] = None
        else:
            try:
                rec["size_bytes"] = int(size)
            except (TypeError, ValueError):
                rec["size_bytes"] = None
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
        rec["remote"] = str(rec.get("remote") or "")
        rec["remote_url"] = str(rec.get("remote_url") or "")
        # 进度透传（2026-09-16 前端要「正在传的进度 %」）：仅内存态，state
        # 变更才落盘——GB 级 tar 的分片回调毫秒级，不能每次都写队列文件。
        try:
            rec["progress_bytes"] = max(0, int(rec.get("progress_bytes") or 0))
        except (TypeError, ValueError):
            rec["progress_bytes"] = 0
        try:
            rec["progress_at_ms"] = int(rec.get("progress_at_ms") or 0)
        except (TypeError, ValueError):
            rec["progress_at_ms"] = 0
        # 断点续传账本（2026-09-16）：取消/失败时 uploader 返回的已传分片
        # （upload_id + parts etag），下轮带 resume 只补缺片；done/换文件清空。
        resume = rec.get("resume")
        rec["resume"] = resume if isinstance(resume, dict) else None
        # held（2026-09-16 取消语义修复）：用户点「取消」= 人工扣住——项停在
        # pending + 账本，worker 永不自动捞起；只有人工「续传/上传所选」或
        # failed 重排才解扣。与「暂停」正交：暂停是全队列闸（resume 一开全
        # 恢复），取消是单项扣（谁取消谁手动续）。
        rec["held"] = bool(rec.get("held"))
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
    def enqueue(self, package_dir, bag_name, *, task_id=None, size_bytes=None,
                force=False, unhold=True):
        """入队一个 bag；以 (package_dir, bag_name) 幂等。

        - held 项：显式入队（unhold=True，人工点了续传/上传）解扣立刻可传；
          自动扫描路径（enqueue_pending，unhold=False）绝不复活用户取消的项。
        - 已存在且 pending/uploading/done：原样返回，不重复入队；
        - 已存在且 done + force=True：显式重传——清零回 pending 重走全程
          （「重传」按钮的语义；2026-09-16 实测点重传无反应即缺这个口子）；
        - 已存在且 failed：视为显式 requeue，清零 attempts 回到 pending；
        - size_bytes 缺省时尽力从磁盘取，取不到留 None（drain 时再补）。
        返回记录副本（dict）。
        """
        package_dir = _normalize_dir(package_dir)
        bag_name = str(bag_name)
        key = self._key(package_dir, bag_name)
        with self._lock:
            rid = self._index.get(key)
            rec = self._records.get(rid) if rid else None
            if rec is not None:
                if task_id is not None and not rec.get("task_id"):
                    rec["task_id"] = task_id
                if unhold and rec.get("held"):
                    rec["held"] = False
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    self._append_locked(rec)
                if rec["state"] == STATE_DONE and force:
                    rec["state"] = STATE_PENDING
                    rec["attempts"] = 0
                    rec["last_error"] = ""
                    rec["remote"] = ""
                    rec["remote_url"] = ""
                    rec["resume"] = None
                    rec["progress_bytes"] = 0
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    if size_bytes is not None:
                        try:
                            rec["size_bytes"] = int(size_bytes)
                        except (TypeError, ValueError):
                            pass
                    self._append_locked(rec)
                if rec["state"] == STATE_FAILED:
                    rec["state"] = STATE_PENDING
                    rec["attempts"] = 0
                    rec["last_error"] = ""
                    rec["remote"] = ""
                    rec["next_attempt_ms"] = self._clock_ms()
                    rec["updated_ms"] = rec["next_attempt_ms"]
                    if size_bytes is not None:
                        try:
                            rec["size_bytes"] = int(size_bytes)
                        except (TypeError, ValueError):
                            pass
                    self._append_locked(rec)
                return dict(rec)
            rec = self._new_record(package_dir, bag_name, task_id, size_bytes)
            self._records[rec["id"]] = rec
            self._index[key] = rec["id"]
            self._append_locked(rec)
            return dict(rec)

    def _new_record(self, package_dir, bag_name, task_id, size_bytes):
        tar_name = bag_name + ".tar"
        if size_bytes is not None:
            try:
                size_bytes = int(size_bytes)
            except (TypeError, ValueError):
                size_bytes = None
        if size_bytes is None:
            try:
                size_bytes = os.path.getsize(os.path.join(package_dir, tar_name))
            except OSError:
                size_bytes = None
        raw_now = self._clock_ms()
        created = raw_now
        if created <= self._last_ms:
            created = self._last_ms + 1
        self._last_ms = created
        return {
            "id": uuid.uuid4().hex,
            "task_id": task_id,
            "package_dir": package_dir,
            "bag_name": bag_name,
            "file": tar_name,
            "size_bytes": size_bytes,
            "attempts": 0,
            "next_attempt_ms": raw_now,
            "state": STATE_PENDING,
            "last_error": "",
            "created_ms": created,
            "updated_ms": created,
            "remote": "",
        }

    def enqueue_pending(self, package_dir, *, task_id=None):
        """扫描 package_dir 下所有 *.tar 并逐个入队，返回记录副本列表。"""
        package_dir = _normalize_dir(package_dir)
        queued = []
        try:
            names = sorted(os.listdir(package_dir))
        except OSError:
            return queued
        for name in names:
            if not name.endswith(".tar"):
                continue
            path = os.path.join(package_dir, name)
            if not os.path.isfile(path):
                continue
            # unhold=False：收尾自动入队不复活用户取消（held）的项。
            queued.append(self.enqueue(package_dir, name[:-4], task_id=task_id,
                                       unhold=False))
        return queued

    # ------------------------------------------------------------------ 状态
    def status(self):
        """返回队列快照：目录/文件路径、各状态计数与全部记录副本。"""
        with self._lock:
            counts = {state: 0 for state in _STATES}
            for rec in self._records.values():
                counts[rec["state"]] = counts.get(rec["state"], 0) + 1
            items = [dict(rec) for rec in self._records.values()]
            return {
                "queue_dir": self._queue_dir,
                "queue_path": self._queue_path,
                "paused": self._paused,
                "total": len(self._records),
                "counts": counts,
                "pending": counts[STATE_PENDING],
                "uploading": counts[STATE_UPLOADING],
                "done": counts[STATE_DONE],
                "failed": counts[STATE_FAILED],
                "items": items,
            }

    def reset(self):
        """清空内存队列并截断持久化文件。"""
        with self._lock:
            self._records = {}
            self._index = {}
            self._appended = 0
            try:
                os.makedirs(self._queue_dir, exist_ok=True)
                with open(self._queue_path, "w", encoding="utf-8"):
                    pass
            except OSError:
                pass

    # ------------------------------------------------------------- 暂停/取消
    def pause(self) -> bool:
        """全局暂停：drain 停止取新任务；在传项到分片边界停下并留续传账本。"""
        with self._lock:
            self._paused = True
            try:
                os.makedirs(self._queue_dir, exist_ok=True)
                open(self._paused_path, "w", encoding="utf-8").close()
            except OSError:
                pass
            # 暂停同时给在传项发取消信号（分片边界停下，账本保留）。
            self._cancel_event.set()
            return self._paused

    def resume(self) -> bool:
        """恢复：清暂停标记；在传/排队项由 drain 正常推进（带账本续传）。"""
        with self._lock:
            self._paused = False
            self._cancel_event.clear()
            try:
                os.unlink(self._paused_path)
            except OSError:
                pass
            return True

    @property
    def paused(self) -> bool:
        return self._paused

    def cancel_active(self, task_id=None) -> bool:
        """取消当前在传项（可选按 task_id 校验）：分片边界停下、账本保留、
        项回 pending（attempt 不计失败）。无在传项时 False。"""
        with self._lock:
            rid = self._active_rid
            if rid is None:
                return False
            rec = self._records.get(rid)
            if rec is None:
                return False
            if task_id is not None and rec.get("task_id") != task_id:
                return False
            self._cancel_event.set()
            return True

    def hold(self, task_id):
        """扣住一条排队项（用户 2026-09-18 要「取消排队」）：held=True，
        worker 永不自动捞起；在传项先发取消信号（分片边界停下留账本），
        回写时同样落 held。返回被扣住的记录副本或 None（无此 task）。

        与 cancel_active 的分工：cancel_active 只打信号（在传项的分片边界
        停下，状态回写由 drain 收尾统一落 held——语义就是本函数）；本函数
        把「还没轮到传的 pending 项」也直接扣住。释放（续传）走 enqueue
        的 unhold 分支。"""
        task_id = str(task_id or "")
        if not task_id:
            return None
        with self._lock:
            for rec in self._records.values():
                if str(rec.get("task_id") or "") != task_id:
                    continue
                if rec["state"] == STATE_UPLOADING:
                    self._cancel_event.set()
                    # 状态回写在 drain 收尾（cancelled 分支落 held）；
                    # 这里先返回当前快照，调用方轮询可见最终态。
                    return dict(rec)
                if rec["state"] == STATE_PENDING:
                    rec["held"] = True
                    rec["last_error"] = "已暂停上传（人工扣住，点继续上传恢复）"
                    rec["updated_ms"] = self._clock_ms()
                    self._append_locked(rec)
                    return dict(rec)
                return dict(rec)
        return None

    def discard(self, task_id):
        """彻底取消一条上传（用户 2026-09-18 要「取消上传任务」）：从队列
        删除该记录（连同续传账本）。与 hold 的区别：hold = 暂停（保留进度
        可继续）；discard = 不要了。

        - pending/failed/held/done 项：立即删除记录，返回被删副本；
        - 在传项：登记请求 + 发取消信号（分片边界停下），drain 收尾把记录
          删除；返回当前快照（state=uploading，轮询到记录消失即完成）；
        - 无此 task 返回 None。tar 文件不动（想再传走 enqueue 重来）。"""
        task_id = str(task_id or "")
        if not task_id:
            return None
        with self._lock:
            for rec in self._records.values():
                if str(rec.get("task_id") or "") != task_id:
                    continue
                if rec["state"] == STATE_UPLOADING:
                    self._discard_requests[task_id] = True
                    self._cancel_event.set()
                    return dict(rec)
                removed = dict(rec)
                rid = rec["id"]
                key = self._key(rec["package_dir"], rec["bag_name"])
                self._records.pop(rid, None)
                self._index.pop(key, None)
                self._discard_requests.pop(task_id, None)
                self._rewrite_locked()
                return removed
        return None

    def _pop_discard_request(self, task_id) -> bool:
        """drain 收尾消费 discard 请求（锁内调用）：有登记即取出并清位。"""
        return bool(self._discard_requests.pop(str(task_id or ""), None))

    # ------------------------------------------------------------------ 退避
    def _backoff_ms(self, attempts):
        base = max(0.0, self._backoff_base_s)
        exponent = max(0, int(attempts) - 1)
        delay = base * (2 ** exponent)
        if self._backoff_cap_s > 0:
            delay = min(delay, self._backoff_cap_s)
        return int(delay * 1000)

    def _fail_locked(self, rec, error, now):
        """记一次失败：attempts+1，未到上限回 pending 排期，到上限转 failed。"""
        rec["attempts"] = int(rec["attempts"]) + 1
        rec["last_error"] = str(error)
        rec["updated_ms"] = now
        if self._max_attempts <= 0 or rec["attempts"] >= self._max_attempts:
            rec["state"] = STATE_FAILED
            rec["next_attempt_ms"] = 0
        else:
            rec["state"] = STATE_PENDING
            rec["next_attempt_ms"] = now + self._backoff_ms(rec["attempts"])
        self._append_locked(rec)

    def _due_ids_locked(self, now, limit):
        due = [rec for rec in self._records.values()
               if rec["state"] == STATE_PENDING
               and not rec.get("held")
               and int(rec["next_attempt_ms"]) <= now]
        due.sort(key=lambda rec: (int(rec["created_ms"]), rec["id"]))
        ids = [rec["id"] for rec in due]
        if limit is not None:
            ids = ids[:max(0, int(limit))]
        return ids

    # ------------------------------------------------------------------ 消费
    def drain_once(self, *, limit=None, uploader=None):
        """推进一轮到期上传，返回本轮实际尝试的条目数。

        - 每条 pending 且 next_attempt_ms <= now 的记录最多处理一次；
        - 文件大小与记录不符 -> 重置 attempts 后按新文件重传；
        - uploader 抛异常吞成 last_error，不影响后续条目与 worker；
        - uploader 缺省用构造时注入者，再缺省用 standard_bag_upload。
        """
        uploader = uploader or self._uploader or _default_uploader
        processed = 0
        if self._paused:
            return processed
        with self._lock:
            ids = self._due_ids_locked(self._clock_ms(), limit)
        for rid in ids:
            with self._lock:
                rec = self._records.get(rid)
                if rec is None or rec["state"] != STATE_PENDING:
                    continue
                now = self._clock_ms()
                if int(rec["next_attempt_ms"]) > now:
                    continue
                package_dir = rec["package_dir"]
                bag_name = rec["bag_name"]
                tar_path = os.path.join(package_dir, rec["file"])
                try:
                    actual_size = os.path.getsize(tar_path)
                except OSError:
                    actual_size = None
                if actual_size is None:
                    self._fail_locked(
                        rec, "standard bag tar missing: %s" % tar_path, now)
                    processed += 1
                    continue
                if rec["size_bytes"] is None:
                    rec["size_bytes"] = actual_size
                elif int(rec["size_bytes"]) != actual_size:
                    # 断点续传/文件被重写：按新文件清零重试预算与旧账本
                    rec["attempts"] = 0
                    rec["size_bytes"] = actual_size
                    rec["last_error"] = ""
                    rec["resume"] = None
                rec["state"] = STATE_UPLOADING
                rec["updated_ms"] = now
                prior = rec.get("resume") if isinstance(rec.get("resume"), dict) else None
                rec["progress_bytes"] = max(
                    0, int((prior or {}).get("consumed_bytes") or 0))
                rec["progress_at_ms"] = now
                self._append_locked(rec)
                resume_state = prior
                self._active_rid = rid
                self._cancel_event.clear()

            # 网络上传在锁外：长耗时不影响入队/查询/其他 worker。进度回调把
            # 分片字节数写回内存记录（节流 ≥500ms 或读满），仅状态变更落盘。
            def _progress(consumed, total, _rid=rid, _last={"ms": 0}):
                now_ms = self._clock_ms()
                if now_ms - _last["ms"] < 500 and consumed < total:
                    return
                _last["ms"] = now_ms
                try:
                    with self._lock:
                        item = self._records.get(_rid)
                        if item is not None and item.get("state") == STATE_UPLOADING:
                            item["progress_bytes"] = max(0, int(consumed))
                            item["progress_at_ms"] = now_ms
                except Exception:  # noqa: BLE001 - 进度绝不影响上传本体
                    pass

            try:
                if uploader is _default_uploader:
                    outcome = standard_bag_upload.upload_standard_bag(
                        package_dir, bag_name, progress_cb=_progress,
                        cancel_check=self._cancel_event.is_set,
                        resume=resume_state)
                else:
                    outcome = uploader(package_dir, bag_name)
                if isinstance(outcome, dict):
                    ok = bool(outcome.get("ok"))
                    error = str(outcome.get("error") or "")
                    remote = str(outcome.get("remote") or "")
                    remote_url = str(outcome.get("remote_url") or "")
                    cancelled = bool(outcome.get("cancelled"))
                    resume_out = outcome.get("resume_state")
                else:
                    ok = bool(outcome)
                    error = ""
                    remote = ""
                    remote_url = ""
                    cancelled = False
                    resume_out = None
                if not ok and not error:
                    error = "uploader reported failure"
            except Exception as exc:  # noqa: BLE001 - 单条异常绝不击穿 worker
                ok = False
                remote = ""
                cancelled = False
                resume_out = None
                error = "%s: %s" % (type(exc).__name__, exc)

            # 人效记账（2026-09-16）：上传成功这个时点先于水位删除（删已上云
            # tar 的前置条件正是上传审计 ok=true），把 operator/duration 落
            # append-only 账本并尽力云端上报——整包删除/换机后人效账仍在。
            # 旁路纪律：锁外、纯失败隔离（episode_stats 内部绝不抛），失败只
            # 打日志，绝不影响下面的上传状态机回写。
            if ok:
                try:
                    import episode_stats
                    episode_stats.record_upload_success(
                        package_dir, task_id=rec.get("task_id"),
                        bag_name=bag_name,
                        size_bytes=None if rec.get("size_bytes") is None
                        else int(rec["size_bytes"]),
                        remote=remote)
                except Exception as exc:  # noqa: BLE001 - 记账失败不上溢
                    print(f"[episode-stats] record failed: "
                          f"{type(exc).__name__}: {exc}", flush=True)

            with self._lock:
                rec = self._records.get(rid)
                self._active_rid = None
                self._cancel_event.clear()
                if rec is None or rec["state"] != STATE_UPLOADING:
                    # 期间被 reset() 清掉或他处改动：放弃回写，但仍计入尝试。
                    processed += 1
                    continue
                now = self._clock_ms()
                if ok:
                    # discard 请求可能在上传尾段才落进来（已传完了）：清掉
                    # 登记避免悬空（记录留 done——数据确实到云端了）。
                    self._discard_requests.pop(str(rec.get("task_id") or ""), None)
                    rec["attempts"] = int(rec["attempts"]) + 1
                    rec["state"] = STATE_DONE
                    rec["last_error"] = ""
                    rec["remote"] = remote
                    rec["remote_url"] = remote_url
                    rec["next_attempt_ms"] = 0
                    rec["updated_ms"] = now
                    rec["progress_bytes"] = int(rec.get("size_bytes") or rec.get("progress_bytes") or 0)
                    rec["progress_at_ms"] = now
                    rec["resume"] = None
                    self._append_locked(rec)
                elif cancelled:
                    # discard 请求（彻底取消，2026-09-18）：用户点「取消上传
                    # 任务」——在传项分片边界停下后把记录从队列删除（连同
                    # 账本），不落 held（要的就是"没有了"）。
                    task_key = str(rec.get("task_id") or "")
                    if self._pop_discard_request(task_key):
                        rid_local = rec["id"]
                        key_local = self._key(rec["package_dir"],
                                              rec["bag_name"])
                        self._records.pop(rid_local, None)
                        self._index.pop(key_local, None)
                        self._rewrite_locked()
                        processed += 1
                        continue
                    # 取消 ≠ 失败 ≠ 暂停（用户 2026-09-16 定调三者差异）：
                    # 取消 = 单项人工扣住（held，worker 永不自动捞起，人工
                    # 续传才解）；暂停 = 全队列闸（resume 全恢复）；失败 =
                    # 指数退避自动重试。不计 attempt、账本留在 rec["resume"]。
                    rec["state"] = STATE_PENDING
                    rec["held"] = True
                    rec["last_error"] = error or "已暂停（人工扣住，点继续上传恢复）"
                    rec["next_attempt_ms"] = now
                    rec["updated_ms"] = now
                    if resume_out:
                        rec["resume"] = resume_out
                        rec["progress_bytes"] = int(
                            resume_out.get("consumed_bytes")
                            or rec.get("progress_bytes") or 0)
                    rec["progress_at_ms"] = now
                    self._append_locked(rec)
                else:
                    if resume_out:
                        rec["resume"] = resume_out
                    self._fail_locked(rec, error, now)
            processed += 1
        return processed

    def run_worker(self, stop_event, interval_s=_DEFAULT_WORKER_INTERVAL_S):
        """后台循环：drain_once -> 等待 interval_s（可被 stop_event 立即打断）。

        单轮任何异常都被吞掉，worker 不退出；stop_event 置位后函数返回。
        """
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
    """进程内默认队列单例：收尾自动入队与 HTTP worker 共用同一个实例。

    （队列本身是文件持久化的，多实例也能工作；单例只是避免同一进程里两套内存
    视图互相看不见 pending 变化。）"""
    global _DEFAULT_QUEUE
    with _DEFAULT_QUEUE_LOCK:
        if _DEFAULT_QUEUE is None:
            _DEFAULT_QUEUE = UploadQueue()
        return _DEFAULT_QUEUE

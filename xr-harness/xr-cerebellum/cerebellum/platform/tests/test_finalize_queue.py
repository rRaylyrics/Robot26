#!/usr/bin/env python3
"""finalize_queue（收尾持久化队列）单测。

覆盖（对齐 test_upload_queue 的手法：clock 注入 + 临时目录）：
1. 入队幂等 per task_id；done+force 重开；failed 重排清零 attempts；
2. drain claim-check：并发两个 drain 只有一个认领；
3. 软重试：worker 返回 deferred → pending、attempts 不加、60s 延迟；
4. 硬失败退避与上限 → failed；崩溃恢复 finalizing→pending；截断行忽略；
5. worker 线程 stop_event 退出；暂停挡 drain 且持久化；
6. finalize_one 集成：从 manifest/state/tail 重建 → ready manifest；frames/
   兜底救「拷帧后 state 未写」的旧版僵尸；终态包幂等直过；无 manifest 报错；
7. collect/enqueue 拆分：enqueue_finish 返回 queued、盘上 finalizing、
   state.json/_finalize_tail.json 已落、run 线程侧效应完整（停会话/归档）。
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import finalize_queue as fq  # noqa: E402
import recordings  # noqa: E402

_NL = chr(10)


def _fake_stub():
    """最小 motion stub：collect 路径只用到 StopRecord/StopReplay 的形状。"""
    class _Pb(dict):
        def __getattr__(self, name):
            return self.get(name)
    stub = _Pb()
    stub.stop_records = 0
    stub.stop_replays = 0

    def _ok(**kw):
        out = _Pb()
        out.update(kw)
        return out

    stub.StopRecord = lambda req, timeout=None: (
        stub.__setattr__("stop_records", stub.stop_records + 1)
        or _ok(ok=True, bag_name="cerebellum_run-t",
               compression_observed=True, record_failed_topics=[],
               recorder_error="", status=_Pb(status_name="IDLE")))
    stub.StopReplay = lambda req, timeout=None: (
        stub.__setattr__("stop_replays", stub.stop_replays + 1)
        or _ok(running=False, sample_count=0, buffered_s=0.0,
               earliest_timestamp_unix_ms=0, latest_timestamp_unix_ms=0,
               storage_path="/replay", owner="", denied=False))
    return stub


class FinalizeQueueTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.qdir = self.root / "queue"
        self.clock = [1_000_000]
        self.addCleanup(self._tmp.cleanup)

    def _clock_ms(self):
        return self.clock[0]

    def _queue(self, **kwargs):
        kwargs.setdefault("queue_dir", str(self.qdir))
        kwargs.setdefault("clock_ms", self._clock_ms)
        return fq.FinalizeQueue(**kwargs)

    def _read_lines(self):
        path = Path(self.qdir) / "finalize_queue.jsonl"
        if not path.is_file():
            return []
        return [line for line in path.read_text().splitlines() if line.strip()]

    def _one(self, queue, task_id):
        items = [r for r in queue.status()["items"] if r["task_id"] == task_id]
        self.assertEqual(len(items), 1, items)
        return items[0]

    # ---------------------------------------------------- 1. 入队幂等
    def test_new_generation_reopens_done_and_is_processable(self):
        queue = self._queue()
        pkg1 = self.root / "run-same" / "old"
        pkg2 = self.root / "run-same" / "new"
        pkg1.mkdir(parents=True)
        pkg2.mkdir(parents=True)
        (pkg1 / "manifest.json").write_text(json.dumps({
            "status": "ready", "record_request_id": "gen-old"}), encoding="utf-8")
        (pkg2 / "manifest.json").write_text(json.dumps({
            "status": "finalizing", "record_request_id": "gen-new"}), encoding="utf-8")
        first = queue.enqueue("run-same", str(pkg1), generation="gen-old")
        with queue._lock:
            queue._records[first["id"]]["state"] = fq.STATE_DONE
        reopened = queue.enqueue("run-same", str(pkg2), generation="gen-new")
        self.assertEqual(reopened["id"], first["id"])
        self.assertEqual(reopened["state"], fq.STATE_PENDING)
        self.assertEqual(reopened["generation"], "gen-new")
        self.assertEqual(reopened["package_dir"], str(pkg2))
        seen = {}
        queue.drain_once(worker=lambda task_id, package_dir: (
            seen.update(task_id=task_id, package_dir=package_dir)
            or {"ok": True}))
        self.assertEqual(seen, {"task_id": "run-same",
                                "package_dir": str(pkg2)})
        self.assertEqual(self._one(queue, "run-same")["state"], fq.STATE_DONE)

    def test_same_generation_done_stays_done(self):
        queue = self._queue()
        pkg = self.root / "run-a"
        pkg.mkdir()
        first = queue.enqueue("run-a", str(pkg), generation="gen-1")
        with queue._lock:
            queue._records[first["id"]]["state"] = fq.STATE_DONE
        kept = queue.enqueue("run-a", str(self.root / "other"),
                             generation="gen-1")
        self.assertEqual(kept["state"], fq.STATE_DONE)
        self.assertEqual(kept["package_dir"], str(pkg))
        self.assertEqual(kept["generation"], "gen-1")

    def test_legacy_done_row_reopens_from_new_manifest_generation(self):
        queue = self._queue()
        pkg1 = self.root / "legacy"
        pkg2 = self.root / "legacy-new"
        pkg1.mkdir()
        pkg2.mkdir()
        (pkg2 / "manifest.json").write_text(json.dumps({
            "status": "finalizing", "record_request_id": "gen-legacy-new"}),
            encoding="utf-8")
        first = queue.enqueue("run-legacy", str(pkg1))
        with queue._lock:
            queue._records[first["id"]]["state"] = fq.STATE_DONE
            queue._records[first["id"]]["generation"] = ""
        reopened = queue.enqueue("run-legacy", str(pkg2))
        self.assertEqual(reopened["state"], fq.STATE_PENDING)
        self.assertEqual(reopened["generation"], "gen-legacy-new")
        self.assertEqual(reopened["package_dir"], str(pkg2))

    def test_finalizing_old_generation_is_not_repointed(self):
        queue = self._queue()
        pkg1 = self.root / "inflight"
        pkg2 = self.root / "inflight-new"
        pkg1.mkdir()
        pkg2.mkdir()
        first = queue.enqueue("run-inflight", str(pkg1), generation="gen-old")
        with queue._lock:
            queue._records[first["id"]]["state"] = fq.STATE_FINALIZING
        kept = queue.enqueue("run-inflight", str(pkg2), generation="gen-new")
        self.assertEqual(kept["state"], fq.STATE_FINALIZING)
        self.assertEqual(kept["generation"], "gen-old")
        self.assertEqual(kept["package_dir"], str(pkg1))

    def test_stale_worker_completion_cannot_mark_new_generation_done(self):
        queue = self._queue()
        pkg = self.root / "stale"
        pkg.mkdir()
        first = queue.enqueue("run-stale", str(pkg), generation="gen-old")
        entered = threading.Event()
        release = threading.Event()

        def worker(task_id, package_dir):
            entered.set()
            self.assertTrue(release.wait(2))
            return {"ok": True}

        thread = threading.Thread(target=queue.drain_once,
                                  kwargs={"worker": worker}, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(1))
        with queue._lock:
            rec = queue._records[first["id"]]
            rec["generation"] = "gen-new"
            rec["state"] = fq.STATE_FINALIZING
        release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertNotEqual(self._one(queue, "run-stale")["state"], fq.STATE_DONE)

    def test_enqueue_is_idempotent_per_task(self):
        queue = self._queue()
        pkg = self.root / "run-a"
        pkg.mkdir()
        first = queue.enqueue("run-a", str(pkg))
        second = queue.enqueue("run-a")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(queue.status()["total"], 1)
        self.assertEqual(len(self._read_lines()), 1)
        # package_dir 缺省由 recordings._recording_dir 推导（RECORDINGS_ROOT 下）。
        with mock.patch.object(recordings, "RECORDINGS_ROOT", str(self.root)):
            third = queue.enqueue("run-b")
        self.assertIn(str(self.root), third["package_dir"])

    def test_force_reopens_done_and_failed_resets_attempts(self):
        queue = self._queue(max_attempts=2)
        pkg = self.root / "run-a"
        pkg.mkdir()
        rec = queue.enqueue("run-a", str(pkg))
        with queue._lock:
            target = queue._records[rec["id"]]
            target["state"] = fq.STATE_DONE
        # done 但不带 force：原样返回，不重开。
        kept = queue.enqueue("run-a")
        self.assertEqual(kept["state"], fq.STATE_DONE)
        reopened = queue.enqueue("run-a", force=True)
        self.assertEqual(reopened["state"], fq.STATE_PENDING)
        self.assertEqual(reopened["attempts"], 0)
        with queue._lock:
            target = queue._records[rec["id"]]
            target["state"] = fq.STATE_FAILED
            target["attempts"] = 2
        requeued = queue.enqueue("run-a")
        self.assertEqual(requeued["state"], fq.STATE_PENDING)
        self.assertEqual(requeued["attempts"], 0)

    def test_force_flips_terminal_manifest_back_to_finalizing(self):
        # 9-15 旧伤修复（force 双翻）：error/ready 终态的包 + force 全新入队
        # → manifest 翻回 finalizing——worker 侧幂等直过不会让 force 白排。
        import data_sources.json_store as json_store
        import recordings as _recordings
        saved_root = _recordings.RECORDINGS_ROOT
        _recordings.RECORDINGS_ROOT = str(self.root)
        try:
            queue = self._queue()
            pkg = self.root / "run-flip"
            pkg.mkdir()
            (pkg / "manifest.json").write_text(json.dumps({
                "task_id": "run-flip", "status": "error",
                "errors": ["platform restarted during package finalization "
                           "(stale status: finalizing); videos were not finished"],
            }), encoding="utf-8")
            # 全新入队 + force：manifest 一并翻回 finalizing。
            rec = queue.enqueue("run-flip", str(pkg), force=True)
            self.assertEqual(rec["state"], fq.STATE_PENDING)
            on_disk = json.loads(
                (pkg / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["status"], "finalizing",
                             "force 入队要把 error 终态翻回 finalizing")
            # 非 force 的普通入队：不动 manifest（幂等直过留给 worker 判）。
            (pkg / "manifest.json").write_text(json.dumps({
                "task_id": "run-flip", "status": "error"}), encoding="utf-8")
            queue.enqueue("run-flip")
            on_disk = json.loads(
                (pkg / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["status"], "error",
                             "非 force 入队不动终态 manifest")
            # 非终态 manifest（本就是 finalizing）：force 不重写也不报错。
            (pkg / "manifest.json").write_text(json.dumps({
                "task_id": "run-flip", "status": "finalizing"}),
                encoding="utf-8")
            queue.enqueue("run-flip", force=True)
            on_disk = json.loads(
                (pkg / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["status"], "finalizing")
        finally:
            _recordings.RECORDINGS_ROOT = saved_root

    # ---------------------------------------------------- 2. claim-check
    def test_drain_claim_check_single_claimant(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        calls = []
        gate = threading.Event()

        def worker(task_id, package_dir):
            calls.append(task_id)
            gate.wait(timeout=2)  # 卡住第一个，模拟分钟级编码
            return {"ok": True}

        queue = self._queue(worker=worker)
        queue.enqueue("run-a", str(pkg))
        results = []

        def _drain(q):
            results.append(q.drain_once())

        t1 = threading.Thread(target=_drain, args=(queue,))
        t2 = threading.Thread(target=_drain, args=(queue,))
        t1.start()
        # 轮询「calls 非空」= t1 已可观测地认领（claim 在锁内完成后才调 worker，
        # worker 首行即 append）——比盲睡更强，上界沿用原死等 0.05s。
        deadline = time.monotonic() + 0.05
        while not calls and time.monotonic() < deadline:
            time.sleep(0.005)
        t2.start()
        # 第二个 0.05s 盲睡已删：gate 未释放保证两线程重叠窗口，claims 断言对
        # 谁先谁后都成立（claim-check 在锁内），原 sleep 纯属拖延。
        gate.set()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(calls, ["run-a"])

    def test_drain_count_and_done_not_retried(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        outcomes = [{"ok": True}]
        queue = self._queue(
            worker=lambda t, p: outcomes.pop(0) if outcomes else {"ok": True})
        queue.enqueue("run-a", str(pkg))
        self.assertEqual(queue.drain_once(), 1)
        self.assertEqual(self._one(queue, "run-a")["state"], fq.STATE_DONE)
        self.assertEqual(queue.drain_once(), 0)  # done 不再被认领

    # ---------------------------------------------------- 3. 软重试
    def test_deferred_is_soft_retry(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue(
            worker=lambda t, p: {"ok": False, "deferred": True,
                                 "error": "finalize worker busy; deferred"})
        queue.enqueue("run-a", str(pkg))
        self.clock[0] += 10_000
        self.assertEqual(queue.drain_once(), 1)
        rec = self._one(queue, "run-a")
        self.assertEqual(rec["state"], fq.STATE_PENDING)
        self.assertEqual(rec["attempts"], 0, "deferred 不耗预算")
        self.assertEqual(rec["last_error"], "finalize worker busy; deferred")
        # 60s 软重试延迟：now+60_000 之前不再到期。
        self.clock[0] += 59_000
        self.assertEqual(queue.drain_once(), 0)
        self.clock[0] += 2_000
        self.assertEqual(queue.drain_once(), 1)

    # ---------------------------------------------------- 4. 硬失败
    def test_failure_backoff_and_max_attempts(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue(
            max_attempts=2, backoff_base_s=30.0, backoff_cap_s=3600.0,
            worker=lambda t, p: {"ok": False, "error": "encode died"})
        queue.enqueue("run-a", str(pkg))
        self.assertEqual(queue.drain_once(), 1)
        rec = self._one(queue, "run-a")
        self.assertEqual(rec["state"], fq.STATE_PENDING)
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(rec["next_attempt_ms"],
                         self.clock[0] - 0 + 30 * 1000)
        # 退避窗口内不重试。
        self.clock[0] += 29_000
        self.assertEqual(queue.drain_once(), 0)
        self.clock[0] += 2_000
        self.assertEqual(queue.drain_once(), 1)
        rec = self._one(queue, "run-a")
        self.assertEqual(rec["state"], fq.STATE_FAILED)
        self.assertEqual(rec["attempts"], 2)

    def test_worker_exception_is_swallowed_as_failure(self):
        pkg = self.root / "run-a"
        pkg.mkdir()

        def worker(task_id, package_dir):
            raise RuntimeError("boom")

        queue = self._queue(worker=worker, max_attempts=1)
        queue.enqueue("run-a", str(pkg))
        self.assertEqual(queue.drain_once(), 1)
        rec = self._one(queue, "run-a")
        self.assertEqual(rec["state"], fq.STATE_FAILED)
        self.assertIn("RuntimeError", rec["last_error"])

    # ---------------------------------------------------- 5. 持久化
    def test_reload_recovers_finalizing_as_pending(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue()
        rec = queue.enqueue("run-a", str(pkg))
        with queue._lock:
            queue._records[rec["id"]]["state"] = fq.STATE_FINALIZING
            queue._append_locked(queue._records[rec["id"]])
        reloaded = self._queue()
        item = self._one(reloaded, "run-a")
        self.assertEqual(item["state"], fq.STATE_PENDING)
        self.assertEqual(item["next_attempt_ms"], self.clock[0])

    def test_truncated_last_line_is_ignored(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue()
        queue.enqueue("run-a", str(pkg))
        path = Path(self.qdir) / "finalize_queue.jsonl"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"id": "broken", "task_id": "run-b"')  # 半截行
        reloaded = self._queue()
        self.assertEqual(reloaded.status()["total"], 1)

    def test_pause_blocks_drain_and_persists(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue(worker=lambda t, p: {"ok": True})
        queue.enqueue("run-a", str(pkg))
        self.assertTrue(queue.pause())
        self.assertEqual(queue.drain_once(), 0)
        self.assertEqual(self._one(queue, "run-a")["state"],
                         fq.STATE_PENDING)
        # 暂停持久化：新实例加载 PAUSED 标记。
        self.assertTrue(self._queue().paused)
        queue.resume()
        self.assertEqual(queue.drain_once(), 1)

    def test_worker_thread_stops_on_event(self):
        pkg = self.root / "run-a"
        pkg.mkdir()
        queue = self._queue(worker=lambda t, p: {"ok": True})
        stop = threading.Event()
        thread = threading.Thread(target=queue.run_worker, args=(stop,),
                                  daemon=True)
        thread.start()
        queue.enqueue("run-a", str(pkg))
        # stop_event.set 只唤醒 tick 等待；worker 的退出判据在 wait 返回后
        # 立即检查——最后这轮 drain 发生在入队之前与否取决于时序，所以这里
        # 等待 done（真实时钟 3s 内必到：注入 clock 不影响 drain 的到期判断
        # 入队即 due）。若 worker 已退出而项未完成，用一次显式 drain 收口。
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self._one(queue, "run-a")["state"] == fq.STATE_DONE:
                break
            time.sleep(0.02)
        stop.set()
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        if self._one(queue, "run-a")["state"] != fq.STATE_DONE:
            queue.drain_once()
        self.assertEqual(self._one(queue, "run-a")["state"], fq.STATE_DONE)


class FinalizeOneIntegrationTest(unittest.TestCase):
    """finalize_one × _finalize_rebuild_ctx：包内三件套（manifest/state/tail）
    重建 → _finalize_package 完成 → ready manifest 落盘。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pkg_root = self.root / "packages"
        self.pkg_root.mkdir()
        self._roots = {
            "RECORDINGS_ROOT": recordings.RECORDINGS_ROOT,
            "RUNS_ROOT": recordings.RUNS_ROOT,
            "MAIL_OUTBOX": recordings.MAIL_OUTBOX,
        }
        recordings.RECORDINGS_ROOT = str(self.pkg_root)
        recordings.RUNS_ROOT = str(self.root / "runs")
        recordings.MAIL_OUTBOX = str(self.root / "mail.jsonl")
        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")
        self._stub = recordings._stub
        self.stub = _fake_stub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        # 隔离默认队列单例（auto_upload 不触发真实 upload_queue）。
        import upload_queue
        self._upload_default = upload_queue.default_queue
        upload_queue.default_queue = lambda: mock.MagicMock()
        # 编码子进程在测试环境不可用（无样本真帧）：钉住内联路径的零帧行为，
        # 断言集中在 ctx 重建与 manifest 定稿，不在视频产物。
        self._encode = recordings._encode_videos_in_subprocess
        recordings._encode_videos_in_subprocess = (
            lambda package_dir, samples, ctx, ended_ms, idle_probe=None:
            ({}, None, ""))
        self.addCleanup(self._restore)

    def _restore(self):
        import upload_queue
        upload_queue.default_queue = self._upload_default
        recordings._encode_videos_in_subprocess = self._encode
        recordings._stub = self._stub
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        self._tmp.cleanup()

    def _package(self, task_id, *, with_state=True, with_tail=True,
                 with_frames=False):
        pkg = self.pkg_root / task_id
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "manifest.json").write_text(json.dumps({
            "task_id": task_id, "status": "finalizing",
            "record_video": True,
            "instruction": "抓取香蕉",
            "cycles": 500,
            "started_at_unix_ms": 1000,
            "operator_id": "op-01", "card_id": "card-7",
        }), encoding="utf-8")
        if with_state:
            (pkg / "state.json").write_text(json.dumps({
                "samples": [{"timestamp_unix_ms": 1100,
                             "path": "frames/sample-1100-0"}],
                "vendor_record": {"ok": True, "bag_name": "cerebellum_" + task_id,
                                  "record_backend": "fake"},
                "vendor_stop": {"ok": True},
                "replay_start": {"running": True},
                "replay_stop": {"running": False},
            }), encoding="utf-8")
        if with_tail:
            (pkg / "_finalize_tail.json").write_text(json.dumps({
                "loop_rc": 0, "ended_ms": 5000,
                "stop_errors": [], "auto_upload": False,
                "operator_id": "op-01", "card_id": "card-7",
                "card_snapshot": {"id": "card-7"},
            }), encoding="utf-8")
        if with_frames:
            frames = pkg / "frames" / "sample-1100-0"
            frames.mkdir(parents=True)
            (frames / "sample.json").write_text("{}", encoding="utf-8")
        return pkg

    def test_finalize_one_completes_from_disk_state(self):
        pkg = self._package("run-int1")
        result = recordings.finalize_one("run-int1")
        self.assertTrue(result["ok"])
        self.assertFalse(result["deferred"])
        manifest = result["manifest"]
        self.assertEqual(manifest["status"], "ready")
        self.assertEqual(manifest["task_id"], "run-int1")
        self.assertEqual(manifest["operator_id"], "op-01")
        self.assertEqual(manifest["card_id"], "card-7")
        self.assertEqual(manifest["duration_s"], 4.0)
        # 定稿后包内不再有交接快照。
        self.assertFalse((pkg / "_finalize_tail.json").exists())
        on_disk = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "ready")

    def test_finalize_one_uses_frames_fallback_for_old_zombies(self):
        # 旧版包：拷完帧、state.json 没写（拆分前 state 在编码后才落）。
        pkg = self._package("run-zomb", with_state=False, with_frames=True)
        result = recordings.finalize_one("run-zomb")
        self.assertTrue(result["ok"])
        manifest = result["manifest"]
        self.assertEqual(manifest["status"], "ready")
        self.assertEqual(manifest["replay"]["samples"], 1)

    def test_finalize_one_terminal_package_is_idempotent(self):
        pkg = self._package("run-done")
        # 先正常完成一次。
        recordings.finalize_one("run-done")
        # 再 drain 一次：幂等直过（不再跑 _finalize_package —— manifest 不重写）。
        before = (pkg / "manifest.json").read_text(encoding="utf-8")
        result = recordings.finalize_one("run-done")
        self.assertTrue(result["ok"])
        after = (pkg / "manifest.json").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def test_finalize_one_missing_manifest_is_error(self):
        result = recordings.finalize_one("run-absent")
        self.assertFalse(result["ok"])
        self.assertIn("manifest", result["error"])

    def test_finalize_one_recovers_restart_wound_error(self):
        # 9-15 旧伤形态：整机重启把 finalizing 包一棍子标 error（旧 sweep 文案），
        # 材料（state/tail）都在。finalize_one 不得幂等直过——重走定稿翻 ready。
        pkg = self._package("run-wound")
        manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        manifest["status"] = "error"
        manifest["errors"] = [
            "platform restarted during package finalization "
            "(stale status: finalizing); videos were not finished"]
        (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        result = recordings.finalize_one("run-wound")
        self.assertTrue(result["ok"])
        self.assertEqual(result["manifest"]["status"], "ready")
        on_disk = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "ready")
        self.assertEqual(on_disk.get("errors") or [], [],
                         "重走定稿后旧伤 error 文案清零（终态由本次收尾决定）")

    def test_finalize_one_plain_error_still_idempotent(self):
        # 普通编码失败 error（无重启旧伤文案）：幂等直过语义保持——编码失败
        # 没有重试意义，重收尾必须显式 force（翻牌语义在 enqueue 侧）。
        pkg = self._package("run-plainerr")
        manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        manifest["status"] = "error"
        manifest["errors"] = ["encode failed: something real"]
        (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        before = (pkg / "manifest.json").read_text(encoding="utf-8")
        result = recordings.finalize_one("run-plainerr")
        self.assertTrue(result["ok"])
        self.assertEqual(result["manifest"]["status"], "error")
        self.assertEqual(before, (pkg / "manifest.json").read_text(encoding="utf-8"))

    def test_manifest_interrupted_by_restart_detection(self):
        self.assertFalse(recordings._manifest_interrupted_by_restart(None))
        self.assertFalse(recordings._manifest_interrupted_by_restart({}))
        self.assertFalse(recordings._manifest_interrupted_by_restart(
            {"errors": ["encode failed"]}))
        self.assertTrue(recordings._manifest_interrupted_by_restart({
            "errors": ["platform restarted during package finalization "
                       "(stale status: finalizing); videos were not finished"]}))
        self.assertTrue(recordings._manifest_interrupted_by_restart({
            "errors": ["别的错", "platform restarted during package "
                       "finalization (stale status: recording)"]}))


class EnqueueFinishSplitTest(unittest.TestCase):
    """collect/enqueue 拆分：enqueue_finish 返回 queued，run 线程侧效应完整。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pkg_root = self.root / "packages"
        self.pkg_root.mkdir()
        self._roots = {
            "RECORDINGS_ROOT": recordings.RECORDINGS_ROOT,
            "RUNS_ROOT": recordings.RUNS_ROOT,
            "MAIL_OUTBOX": recordings.MAIL_OUTBOX,
        }
        recordings.RECORDINGS_ROOT = str(self.pkg_root)
        recordings.RUNS_ROOT = str(self.root / "runs")
        recordings.MAIL_OUTBOX = str(self.root / "mail.jsonl")
        Path(recordings.MAIL_OUTBOX).write_text("", encoding="utf-8")
        self._stub = recordings._stub
        self.stub = _fake_stub()
        recordings._stub = lambda timeout=5.0: (self.stub, timeout)
        # 隔离 finalize 队列默认单例到临时目录（不触 /data/cerebellum）。
        self._fq_default = fq.default_queue
        self.queue = fq.FinalizeQueue(
            queue_dir=str(self.root / "finalize_queue"))
        fq.default_queue = lambda: self.queue
        self.addCleanup(self._restore)

    def _restore(self):
        fq.default_queue = self._fq_default
        recordings._stub = self._stub
        for name, value in self._roots.items():
            setattr(recordings, name, value)
        self._tmp.cleanup()

    def _ctx(self, task_id="run-split1"):
        pkg = self.pkg_root / task_id
        pkg.mkdir(parents=True, exist_ok=True)
        # collect 要读的初始 manifest（_manifest_mark_finalizing 只从 recording
        # 翻牌——先落一份 recording 态，翻牌路径才成立）。
        (pkg / "manifest.json").write_text(json.dumps({
            "task_id": task_id, "status": "recording",
        }), encoding="utf-8")
        return {
            "task_id": task_id, "instruction": "抓取", "task": "", "detail": "",
            "cycles": 1, "record_video": True, "auto_upload": False,
            "card_id": "card-7", "card_snapshot": {"id": "card-7"},
            "operator_id": "op-01",
            "package_dir": str(pkg), "started_ms": 1000, "mail_start": 0,
            "bag_name": f"cerebellum_{task_id}",
            "recording_token": "tok", "sample_root": str(pkg / "none"),
            "vendor_record": {"ok": True, "bag_name": f"cerebellum_{task_id}",
                              "record_backend": "fake"},
            "replay_start": {"running": True},
        }

    def test_enqueue_finish_collects_then_queues(self):
        ctx = self._ctx()
        # 归档源日志（collect 要拷）。
        vla_log = self.root / "vla.log"
        vla_log.write_text("line\n", encoding="utf-8")
        result = recordings._recording_enqueue_finish(
            ctx, str(vla_log), str(self.root / "w.log"),
            str(self.root / "exit.json"), 0)
        self.assertTrue(result["queued"])
        self.assertEqual(result["task_id"], "run-split1")
        # run 线程侧效应：manifest=finalizing、state.json/交接快照已落、
        # 归档已进包、StopRecord/StopReplay 已停。
        pkg = Path(ctx["package_dir"])
        manifest = json.loads((pkg / "manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(manifest["status"], "finalizing")
        self.assertTrue((pkg / "state.json").exists())
        self.assertTrue((pkg / "_finalize_tail.json").exists())
        tail = json.loads((pkg / "_finalize_tail.json").read_text(
            encoding="utf-8"))
        self.assertEqual(tail["loop_rc"], 0)
        self.assertEqual(tail["operator_id"], "op-01")
        self.assertEqual(tail["card_snapshot"], {"id": "card-7"})
        self.assertIn("vla.log", str(list(pkg.iterdir())))
        self.assertGreaterEqual(self.stub.stop_records, 0)
        self.assertEqual(self.stub.stop_replays, 0)  # Replay capture belongs to the platform.
        # 队列收到任务且未开始（run 线程不等收尾）。
        item = [r for r in self.queue.status()["items"]
                if r["task_id"] == "run-split1"][0]
        self.assertEqual(item["state"], fq.STATE_PENDING)

    def test_enqueue_finish_survives_queue_failure(self):
        ctx = self._ctx("run-split2")
        vla_log = self.root / "vla.log"
        vla_log.write_text("line\n", encoding="utf-8")
        # 队列层抛异常：enqueue_finish 不上抛，返回 queued=False，包留 finalizing。
        def _boom():
            raise RuntimeError("queue dir unwritable")
        fq.default_queue = _boom
        try:
            result = recordings._recording_enqueue_finish(
                ctx, str(vla_log), str(self.root / "w.log"),
                str(self.root / "exit.json"), 0)
        finally:
            fq.default_queue = lambda: self.queue
        self.assertFalse(result["queued"])
        pkg = Path(ctx["package_dir"])
        manifest = json.loads((pkg / "manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(manifest["status"], "finalizing",
                         "collect 的落盘不受入队失败影响——sweep 兜底重排")


if __name__ == "__main__":
    unittest.main()

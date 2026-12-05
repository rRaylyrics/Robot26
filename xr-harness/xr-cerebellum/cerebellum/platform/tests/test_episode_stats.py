#!/usr/bin/env python3
"""episode_stats（人效账本）单测。

钉死的行为（对齐 upstream recorder 的「删除前先上报」模式）：
1. 上传成功记账：operator_id/duration_s 等字段取自包 manifest，账本一行；
2. 幂等：同 task 重复记账（重传成功）不重复落行；
3. 顺序：账本先落、云端上报后行；上报失败账本仍在；
4. 上报成功才记 reported；未报的行 resend_pending 补发；
5. 无 manifest 的包整体 no-op（不落脏行）；
6. 未配置云端 = 纯本地模式（recorded 仍为 True、不算错误）；
7. drain 成功后账本出现记录（upload_queue 钩子接线）；
8. 上报异常吞成 report_error，绝不抛给上传 worker。
"""

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import episode_stats as stats  # noqa: E402
import upload_queue as uq  # noqa: E402


class _FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeUrlopen:
    """捕获 POST 调用并按脚本回放 (status, exception)。"""

    def __init__(self, script=None):
        self.calls = []
        self._script = list(script or [])

    def __call__(self, request, timeout=None):
        self.calls.append(request)
        step = self._script.pop(0) if self._script else {"status": 200}
        if isinstance(step, BaseException):
            raise step
        return _FakeResponse(step.get("status", 200))


def _make_package(root, task_id, manifest):
    package_dir = Path(root) / task_id
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    (package_dir / f"cerebellum_{task_id}.tar").write_bytes(b"tar-bytes")
    return package_dir


def _manifest(task_id, operator="op-01", duration_s=82.0):
    return {
        "task_id": task_id,
        "status": "ready",
        "operator_id": operator,
        "card_id": "card-7",
        "duration_s": duration_s,
        "started_at_unix_ms": 1_700_000_000_000,
        "ended_at_unix_ms": 1_700_000_082_000,
    }


class EpisodeStatsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger_root = self.root / "task_packages"
        self.ledger_root.mkdir()
        self.pkg = _make_package(self.root, "run-abc123",
                                 _manifest("run-abc123"))
        self.addCleanup(self._tmp.cleanup)
        # 隔离 env：账本 root 指到 tmp，配置文件路径指到不存在处（纯本地）。
        patcher = mock.patch.dict(
            "os.environ",
            {"CEREBELLUM_EPISODE_STATS_LEDGER_ROOT": str(self.ledger_root),
             "CEREBELLUM_EPISODE_STATS_CONFIG": "/nonexistent/none.json"},
            clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ledger_rows(self):
        return stats.read_ledger(str(self.ledger_root))

    # ------------------------------------------------------- 1. 记账
    def test_record_writes_manifest_fields_to_ledger(self):
        summary = stats.record_upload_success(
            str(self.pkg), task_id="run-abc123",
            bag_name="cerebellum_run-abc123", size_bytes=1234,
            remote="oss://bucket/cerebellum_run-abc123.tar",
            root=str(self.ledger_root))
        self.assertTrue(summary["recorded"])
        self.assertEqual(summary["reason"], "")
        rows = self._ledger_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["task_id"], "run-abc123")
        self.assertEqual(row["bag_name"], "cerebellum_run-abc123")
        self.assertEqual(row["operator_id"], "op-01")
        self.assertEqual(row["card_id"], "card-7")
        self.assertEqual(row["duration_s"], 82.0)
        self.assertEqual(row["started_at_unix_ms"], 1_700_000_000_000)
        self.assertEqual(row["ended_at_unix_ms"], 1_700_000_082_000)
        self.assertEqual(row["size_bytes"], 1234)
        self.assertEqual(row["remote"], "oss://bucket/cerebellum_run-abc123.tar")
        self.assertIn("uploaded_at_unix_ms", row)
        # 纯本地模式（无配置）：不上报、不算错误。
        self.assertFalse(summary["reported"])
        self.assertEqual(summary["report_error"], "")

    # ------------------------------------------------------- 2. 幂等
    def test_record_is_idempotent_per_task(self):
        first = stats.record_upload_success(
            str(self.pkg), task_id="run-abc123", bag_name="bag",
            root=str(self.ledger_root))
        second = stats.record_upload_success(
            str(self.pkg), task_id="run-abc123", bag_name="bag",
            root=str(self.ledger_root))
        self.assertTrue(first["recorded"])
        self.assertTrue(second["recorded"])
        self.assertEqual(second["reason"], "duplicate")
        self.assertEqual(len(self._ledger_rows()), 1)

    def test_record_falls_back_to_manifest_task_id(self):
        # 调用侧没带 task_id：取 manifest 的（upload_queue 的记录里就有）。
        stats.record_upload_success(
            str(self.pkg), bag_name="cerebellum_run-abc123",
            root=str(self.ledger_root))
        rows = self._ledger_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["task_id"], "run-abc123")

    # ------------------------------------------------------- 5. no manifest
    def test_no_manifest_package_is_noop(self):
        bare = self.root / "bare"
        bare.mkdir()
        (bare / "x.tar").write_bytes(b"t")
        summary = stats.record_upload_success(str(bare), task_id="run-bare",
                                              root=str(self.ledger_root))
        self.assertFalse(summary["recorded"])
        self.assertEqual(summary["reason"], "no_manifest")
        self.assertEqual(self._ledger_rows(), [])

    # ------------------------------------------------------- 6. 配置解析
    def test_resolve_config_missing_is_none(self):
        config, path = stats.resolve_stats_config()
        self.assertIsNone(config)
        self.assertIn("none.json", path)

    # ------------------------------------------------- 3/4/8. 云端上报
    def test_stats_do_not_probe_legacy_paths_without_explicit_configuration(self):
        with mock.patch.dict("os.environ", {"CEREBELLUM_EPISODE_STATS_CONFIG": ""}), \
                mock.patch.object(stats.os.path, "isfile") as probe:
            self.assertEqual(stats.resolve_stats_config(), (None, ""))
            probe.assert_not_called()

    def test_report_success_marks_reported(self):
        config = {"url": "http://pd.test/episode", "device_sn": "robot-001"}
        fake = _FakeUrlopen([{"status": 200}])
        with mock.patch.object(urllib.request, "urlopen", fake):
            summary = stats.record_upload_success(
                str(self.pkg), task_id="run-abc123", bag_name="bag",
                root=str(self.ledger_root), config=config)
        self.assertTrue(summary["reported"])
        self.assertEqual(summary["report_error"], "")
        self.assertEqual(len(fake.calls), 1)
        body = json.loads(fake.calls[0].data.decode("utf-8"))
        self.assertEqual(body["event"], "EPISODE_UPLOADED")
        self.assertEqual(body["source_type"], "device")
        self.assertEqual(body["device_sn"], "robot-001")
        self.assertEqual(body["task_id"], "run-abc123")
        self.assertEqual(body["operator_id"], "op-01")
        self.assertEqual(body["duration_s"], 82.0)
        self.assertEqual(body["collected_start_unix_ms"],
                         1_700_000_000_000)
        self.assertEqual(body["collected_end_unix_ms"],
                         1_700_000_082_000)
        # reported 名单落盘：同包再走一次不会重复 POST。
        self.assertTrue(
            (self.ledger_root / "episode_stats.reported.jsonl").is_file())
        fake2 = _FakeUrlopen()
        with mock.patch.object(urllib.request, "urlopen", fake2):
            again = stats.record_upload_success(
                str(self.pkg), task_id="run-abc123", bag_name="bag",
                root=str(self.ledger_root), config=config)
        self.assertEqual(len(fake2.calls), 0)
        self.assertTrue(again["reported"])
        self.assertEqual(again["reason"], "duplicate")

    def test_report_failure_keeps_ledger_and_returns_error(self):
        config = {"url": "http://pd.test/episode"}
        fake = _FakeUrlopen([{"status": 500}])
        with mock.patch.object(urllib.request, "urlopen", fake):
            summary = stats.record_upload_success(
                str(self.pkg), task_id="run-abc123", bag_name="bag",
                root=str(self.ledger_root), config=config)
        self.assertTrue(summary["recorded"])
        self.assertFalse(summary["reported"])
        self.assertEqual(summary["report_error"], "http 500")
        # 账本仍在（本地账是第一道，不受上报失败影响）。
        self.assertEqual(len(self._ledger_rows()), 1)

    def test_report_exception_is_swallowed_not_raised(self):
        config = {"url": "http://pd.test/episode"}
        fake = _FakeUrlopen([OSError("network down")])
        with mock.patch.object(urllib.request, "urlopen", fake):
            summary = stats.record_upload_success(
                str(self.pkg), task_id="run-abc123", bag_name="bag",
                root=str(self.ledger_root), config=config)
        self.assertTrue(summary["recorded"])
        self.assertFalse(summary["reported"])
        self.assertIn("OSError", summary["report_error"])

    def test_resend_pending_reports_unreported_rows(self):
        # 先无配置记一行（纯本地），再配置上报端点补发。
        stats.record_upload_success(
            str(self.pkg), task_id="run-abc123", bag_name="bag",
            root=str(self.ledger_root))
        config = {"url": "http://pd.test/episode", "device_sn": "robot-9"}
        fake = _FakeUrlopen([{"status": 200}])
        with mock.patch.object(urllib.request, "urlopen", fake):
            result = stats.resend_pending(root=str(self.ledger_root),
                                           config=config)
        self.assertEqual(result["considered"], 1)
        self.assertEqual(result["reported"], 1)
        self.assertEqual(result["remaining"], 0)
        # 补发过的行不重复补。
        fake2 = _FakeUrlopen()
        with mock.patch.object(urllib.request, "urlopen", fake2):
            result2 = stats.resend_pending(root=str(self.ledger_root),
                                           config=config)
        self.assertEqual(result2["considered"], 0)
        self.assertEqual(len(fake2.calls), 0)

    def test_resend_pending_without_config_is_zero(self):
        result = stats.resend_pending(root=str(self.ledger_root))
        self.assertEqual(result["considered"], 0)
        self.assertEqual(result["reported"], 0)

    def test_report_body_uses_hostname_when_device_sn_missing(self):
        config = {"url": "http://pd.test/episode"}
        fake = _FakeUrlopen([{"status": 200}])
        with mock.patch.object(urllib.request, "urlopen", fake):
            stats.record_upload_success(
                str(self.pkg), task_id="run-abc123", bag_name="bag",
                root=str(self.ledger_root), config=config)
        body = json.loads(fake.calls[0].data.decode("utf-8"))
        self.assertEqual(body["device_sn"], stats.socket.gethostname())


class UploadQueueHookTest(unittest.TestCase):
    """drain 成功 → episode_stats 账本出现行（钩子接线 + 失败隔离）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pkg = self.root / "pkg"
        self.pkg.mkdir()
        self._write_package()
        self.ledger_root = self.root / "task_packages"
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.dict(
            "os.environ",
            {"CEREBELLUM_EPISODE_STATS_LEDGER_ROOT": str(self.ledger_root),
             "CEREBELLUM_EPISODE_STATS_CONFIG": "/nonexistent/none.json"},
            clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_package(self, task_id="run-hook1"):
        manifest = _manifest(task_id, operator="op-77", duration_s=42.0)
        (self.pkg / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8")
        (self.pkg / "cerebellum_run-hook1.tar").write_bytes(b"tar-bytes")

    def _queue(self, uploader):
        return uq.UploadQueue(queue_dir=str(self.root / "queue"),
                              uploader=uploader,
                              clock_ms=lambda: 1_000_000)

    def test_drain_success_records_episode_stats(self):
        uploader = lambda package_dir, bag_name: {  # noqa: E731
            "ok": True, "remote": "oss://bucket/x.tar", "error": ""}
        queue = self._queue(uploader)
        queue.enqueue(str(self.pkg), "cerebellum_run-hook1",
                      task_id="run-hook1")
        queue.drain_once()
        rows = stats.read_ledger(str(self.ledger_root))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["task_id"], "run-hook1")
        self.assertEqual(row["operator_id"], "op-77")
        self.assertEqual(row["duration_s"], 42.0)
        self.assertEqual(row["remote"], "oss://bucket/x.tar")

    def test_drain_failure_does_not_record(self):
        uploader = lambda package_dir, bag_name: {  # noqa: E731
            "ok": False, "error": "http 500", "remote": ""}
        queue = self._queue(uploader)
        queue.enqueue(str(self.pkg), "cerebellum_run-hook1",
                      task_id="run-hook1")
        queue.drain_once()
        self.assertEqual(stats.read_ledger(str(self.ledger_root)), [])

    def test_stats_failure_does_not_break_upload_state(self):
        # 记账钩子内部抛异常也要被吞掉：done 状态照常落。
        import episode_stats as stats_mod
        def _boom(*args, **kwargs):
            raise RuntimeError("stats broken")
        with mock.patch.object(stats_mod, "record_upload_success", _boom):
            uploader = lambda package_dir, bag_name: {"ok": True}  # noqa: E731
            queue = self._queue(uploader)
            queue.enqueue(str(self.pkg), "cerebellum_run-hook1",
                          task_id="run-hook1")
            queue.drain_once()
        items = [r for r in queue.status()["items"]
                 if r["bag_name"] == "cerebellum_run-hook1"]
        self.assertEqual(items[0]["state"], "done")


if __name__ == "__main__":
    unittest.main()

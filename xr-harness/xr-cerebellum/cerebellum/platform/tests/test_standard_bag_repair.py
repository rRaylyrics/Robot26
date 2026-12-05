#!/usr/bin/env python3
"""标准 bag 缺失修复（platform/standard_bag_repair.py）单测。

钉死的行为：
1. attach：盘上有 cerebellum_<task_id>*.tar 现物 → 只补 manifest 记账；
2. 幂等：manifest ok + tar 在盘 → skip（force 另说）；
3. 安全：record_video=false 无事可修；新鲜 _finalize_job/progress 标记的包
   让给活的收尾；
4. rebuild：state.json samples 优先、frames/ 目录名扫描兜底；成功才落
   manifest（standard_bag 块 + files.standard_bag_tar + 缺的 ended/duration）；
   失败一个键都不写——不制造「账上有 bag、盘上没 tar」的更差局面；
5. 上传/入队 payload 在记账缺 bag 时自动自愈：修得成正常走原路径，修不
   成维持原 404 并附 repair 诊断。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402
import standard_bag_repair as repair  # noqa: E402
import upload_queue  # noqa: E402


def _package(root, task_id, *, manifest_extra=None, tar=False,
             frames=0, state_samples=None):
    package_dir = Path(root) / task_id
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 1,
        "task_id": task_id,
        "status": "error",
        "record_video": True,
        "instruction": "抓方块",
        "started_at_unix_ms": 1789444736000,
        "ended_at_unix_ms": None,
    }
    manifest.update(manifest_extra or {})
    (package_dir / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    if tar:
        (package_dir / ("cerebellum_%s.tar" % task_id)).write_bytes(b"tar!")
    for index in range(frames):
        ts = 1789444737000 + index * 32
        sample_dir = package_dir / "frames" / ("sample-%d-%06d" % (ts, index))
        sample_dir.mkdir(parents=True)
        (sample_dir / "sample.json").write_text(json.dumps({
            "observation_timestamp_unix_ms": ts,
            "images": {"camera_front": {"timestamp_unix_ms": ts}},
        }), encoding="utf-8")
    if state_samples is not None:
        (package_dir / "state.json").write_text(json.dumps({
            "samples": state_samples}), encoding="utf-8")
    return package_dir


def _read_manifest(package_dir):
    return json.loads((Path(package_dir) / "manifest.json").read_text(
        encoding="utf-8"))


class AttachTests(unittest.TestCase):
    def test_orphan_tar_is_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-a", tar=True)
            report = repair.repair_package(str(package_dir))
            self.assertTrue(report["ok"])
            self.assertEqual(report["action"], "attach")
            self.assertEqual(report["bag_name"], "cerebellum_run-a")
            self.assertEqual(report["size_bytes"], 4)
            manifest = _read_manifest(package_dir)
            block = manifest["standard_bag"]
            self.assertTrue(block["ok"])
            self.assertEqual(block["file"], "cerebellum_run-a.tar")
            self.assertEqual(block["repaired"], "attach")
            self.assertEqual(manifest["files"]["standard_bag_tar"],
                             "cerebellum_run-a.tar")

    def test_zero_size_tar_is_not_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-b", tar=True)
            (package_dir / "cerebellum_run-b.tar").write_bytes(b"")
            report = repair.repair_package(str(package_dir))
            self.assertFalse(report["ok"])
            self.assertEqual(report["action"], "skip")  # 也没样本可导


class GuardSkipTests(unittest.TestCase):
    def test_already_ok_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-c", tar=True, manifest_extra={
                "standard_bag": {"ok": True, "bag_name": "cerebellum_run-c",
                                 "file": "cerebellum_run-c.tar"}})
            report = repair.repair_package(str(package_dir))
            self.assertTrue(report["ok"])
            self.assertEqual(report["action"], "skip")
            self.assertEqual(report["detail"], "already ok")

    def test_record_video_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-d",
                                   manifest_extra={"record_video": False})
            report = repair.repair_package(str(package_dir))
            self.assertFalse(report["ok"])
            self.assertIn("record_video off", report["detail"])

    def test_fresh_finalize_marker_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-e", tar=True)
            marker = package_dir / "_finalize_job.json"
            marker.write_text("{}", encoding="utf-8")
            now = time.time()
            os.utime(marker, (now, now))
            report = repair.repair_package(str(package_dir))
            self.assertFalse(report["ok"])
            self.assertIn("finalize active", report["detail"])
            # manifest正文一个键都没被碰
            self.assertNotIn("standard_bag", _read_manifest(package_dir))

    def test_stale_finalize_marker_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-f", tar=True)
            marker = package_dir / "_finalize_job.json"
            marker.write_text("{}", encoding="utf-8")
            old = time.time() - 86400  # 一天的孤儿标记 = 崩窗残留，可修
            os.utime(marker, (old, old))
            report = repair.repair_package(str(package_dir))
            self.assertTrue(report["ok"])
            self.assertEqual(report["action"], "attach")


class RebuildTests(unittest.TestCase):
    def _fake_build_ok(self, package_dir, task_id, *args, **kwargs):
        tar = Path(package_dir) / ("cerebellum_%s.tar" % task_id)
        tar.write_bytes(b"fresh-tar")
        return {"schema": "xr-standard-bag", "schema_version": 1,
                "ok": True, "bag_name": "cerebellum_" + task_id,
                "file": tar.name, "size_bytes": 9,
                "topics": {}, "log_topics": {}, "error": ""}

    def test_state_json_samples_preferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            samples = [{"timestamp_unix_ms": 1789444737000,
                        "path": "frames/sample-1789444737000-000001"}]
            package_dir = _package(tmp, "run-g", frames=2,
                                   state_samples=samples)
            with mock.patch.object(repair.standard_bag, "build_standard_bag",
                                   side_effect=self._fake_build_ok) as build:
                report = repair.repair_package(str(package_dir))
            self.assertTrue(report["ok"])
            self.assertEqual(report["action"], "rebuild")
            self.assertEqual(build.call_args[0][4], samples)  # state.json 优先
            manifest = _read_manifest(package_dir)
            self.assertTrue(manifest["standard_bag"]["ok"])
            self.assertEqual(manifest["files"]["standard_bag_tar"],
                             "cerebellum_run-g.tar")

    def test_frames_scan_fallback_and_ended_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-h", frames=3)  # 无 state.json
            with mock.patch.object(repair.standard_bag, "build_standard_bag",
                                   side_effect=self._fake_build_ok) as build:
                report = repair.repair_package(str(package_dir))
            self.assertTrue(report["ok"])
            derived = build.call_args[0][4]
            self.assertEqual(len(derived), 3)
            self.assertEqual(derived[0]["timestamp_unix_ms"], 1789444737000)
            self.assertEqual(derived[0]["path"],
                             os.path.join("frames",
                                          "sample-1789444737000-000000"))
            manifest = _read_manifest(package_dir)
            # ended/duration 崩窗缺账被补上（最大样本时刻 = 1789444737064）
            self.assertEqual(manifest["ended_at_unix_ms"], 1789444737064)
            self.assertAlmostEqual(manifest["duration_s"], 1.064, places=3)

    def test_failed_rebuild_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-i", frames=1)
            with mock.patch.object(repair.standard_bag, "build_standard_bag",
                                   return_value={"ok": False,
                                                 "error": "rosbags missing"}):
                report = repair.repair_package(str(package_dir))
            self.assertFalse(report["ok"])
            self.assertEqual(report["error"], "rosbags missing")
            self.assertNotIn("standard_bag", _read_manifest(package_dir))

    def test_no_frame_data_is_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-j")  # 没 tar 没 frames
            report = repair.repair_package(str(package_dir))
            self.assertFalse(report["ok"])
            self.assertIn("no state.json samples", report["detail"])


class TreeTests(unittest.TestCase):
    def test_repair_tree_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _package(tmp, "run-ok", tar=True, manifest_extra={
                "standard_bag": {"ok": True, "bag_name": "cerebellum_run-ok",
                                 "file": "cerebellum_run-ok.tar"}})
            _package(tmp, "run-attach", tar=True)
            _package(tmp, "run-rebuild", frames=1)
            _package(tmp, "run-stuck")  # 修不了
            with mock.patch.object(repair.standard_bag, "build_standard_bag",
                                   side_effect=RebuildTests()._fake_build_ok):
                result = repair.repair_tree(tmp)
            self.assertEqual(result["counts"]["ok_already"], 1)
            self.assertEqual(result["counts"]["attach"], 1)
            self.assertEqual(result["counts"]["rebuild"], 1)
            self.assertEqual(result["counts"]["skip"], 1)

    def test_dry_run_touches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-dry", tar=True)
            before = (package_dir / "manifest.json").read_text(encoding="utf-8")
            result = repair.repair_tree(tmp, dry_run=True)
            after = (package_dir / "manifest.json").read_text(encoding="utf-8")
            self.assertEqual(before, after)
            self.assertEqual(result["counts"]["dry_attach"], 1)


class PayloadAutoRepairTests(unittest.TestCase):
    """recordings 的 upload/enqueue：记账缺 bag → 自动自愈 → 原路径继续。"""

    def test_enqueue_self_heals_attach(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = _package(tmp, "run-heal", tar=True)
            fake = mock.MagicMock()
            fake.enqueue.return_value = {"id": "q1", "state": "pending"}
            fake.status.return_value = {"counts": {"pending": 1}}
            with mock.patch.object(recordings, "RECORDINGS_ROOT", tmp),                  mock.patch.object(upload_queue, "default_queue",
                                   return_value=fake):
                code, payload = recordings._standard_bag_enqueue_payload(
                    "run-heal")
            self.assertEqual(code, 200)
            self.assertTrue(payload["ok"])
            fake.enqueue.assert_called_once()
            self.assertEqual(fake.enqueue.call_args[0][1], "cerebellum_run-heal")
            self.assertEqual(_read_manifest(package_dir)["standard_bag"]
                             ["repaired"], "attach")

    def test_enqueue_still_404_when_unrepairable(self):
        with tempfile.TemporaryDirectory() as tmp:
            _package(tmp, "run-hopeless")  # 没 tar 没 frames
            with mock.patch.object(recordings, "RECORDINGS_ROOT", tmp):
                code, payload = recordings._standard_bag_enqueue_payload(
                    "run-hopeless")
            self.assertEqual(code, 404)
            self.assertIn("没有标准 bag", payload["error"])
            self.assertFalse(payload["repair"]["ok"])
            self.assertIn("no state.json samples",
                          payload["repair"]["detail"])

    def test_repair_route_and_payload_enqueue(self):
        route = recordings.recording_standard_bag_route
        self.assertEqual(route("/recordings/run-a/standard_bag/repair"),
                         ("run-a", "repair"))
        with tempfile.TemporaryDirectory() as tmp:
            _package(tmp, "run-fix", tar=True)
            fake = mock.MagicMock()
            fake.enqueue.return_value = {"id": "q9", "state": "pending"}
            fake.status.return_value = {"counts": {"pending": 1}}
            with mock.patch.object(recordings, "RECORDINGS_ROOT", tmp),                  mock.patch.object(upload_queue, "default_queue",
                                   return_value=fake):
                code, payload = recordings._standard_bag_repair_payload(
                    "run-fix", {"enqueue": True})
            self.assertEqual(code, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["repair"]["action"], "attach")
            self.assertEqual(payload["item"]["id"], "q9")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""platform/validators.py 单测（合成包目录，不依赖 cv2 / 真 JPEG）。

每个厂商校验器各覆盖通过/失败，另覆盖包目录不存在的降级、环境变量开关与
阈值覆盖、坏 state.json 不抛异常。JPEG 用几字节假数据即可——校验器只数
文件个数、不解析图像内容。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import validators  # noqa: E402

BASE_TS = 1700000000000


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _samples(count, *, fps=30.0, start=BASE_TS, fingerprints=False):
    out = []
    for i in range(count):
        entry = {
            "timestamp_unix_ms": int(round(start + i * 1000.0 / fps)),
            "path": "frames/sample-%d-%06d" % (start + i, i + 1),
        }
        if fingerprints:
            entry["front_md5"] = "fp-%02d" % i
        out.append(entry)
    return out


def _motion_state():
    return {"left": {"joints_pos": [0.1, 0.2, 0.3]},
            "right": {"end_pose": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]}}


def _native_episode(samples, state=None):
    state = state if state is not None else _motion_state()
    return {
        "schema": "xr-native-episode",
        "schema_version": 1,
        "frames": [
            {"timestamp_unix_ms": s.get("timestamp_unix_ms"),
             "path": s.get("path"),
             "state": state}
            for s in samples
        ],
    }


class _Base(unittest.TestCase):
    TASK_ID = "run-test"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / self.TASK_ID

    def package(self, samples, *, jpegs=None, manifest=None, write_state=True,
                write_manifest=True, native_episode=None, sample_jsons=None,
                extra_files=None):
        self.root.mkdir(parents=True, exist_ok=True)
        for sample in samples:
            rel = sample.get("path")
            if rel:
                (self.root / rel).mkdir(parents=True, exist_ok=True)
        if write_state:
            _write_json(self.root / "state.json", {"samples": samples})
        if write_manifest:
            _write_json(self.root / "manifest.json",
                        manifest if manifest is not None else {})
        if native_episode is not None:
            _write_json(self.root / "native_episode.json", native_episode)
        for camera, indices in (jpegs or {}).items():
            for i in indices:
                rel = samples[i].get("path")
                if not rel:
                    continue
                target = self.root / rel / validators.RECORD_CAMERA_FILES[camera]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(
                    ("fake-jpeg-%d-%s" % (i, camera)).encode("ascii"))
        for index, document in (sample_jsons or {}).items():
            rel = samples[index].get("path")
            if rel:
                _write_json(self.root / rel / "sample.json", document)
        for name, data in (extra_files or {}).items():
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return self.root

    def healthy(self, *, fps=30.0, count=10, manifest_extra=None,
                native_episode=True):
        samples = _samples(count, fps=fps, fingerprints=True)
        manifest = {
            "schema_version": 1,
            "task_id": self.TASK_ID,
            "status": "ready",
            "record_video": True,
            "duration_s": round(max(0, count - 1) / fps, 3),
            "standard_bag": {"ok": True,
                             "file": "cerebellum_%s.tar" % self.TASK_ID},
        }
        if manifest_extra:
            manifest.update(manifest_extra)
        episode = _native_episode(samples) if native_episode else None
        tar = {"cerebellum_%s.tar" % self.TASK_ID: b"tar-bytes"}
        self.package(
            samples,
            jpegs={c: range(count) for c in validators.RECORD_CAMERA_NAMES},
            manifest=manifest, native_episode=episode, extra_files=tar)
        return samples, manifest


class CameraFrameCountTest(_Base):
    def _manifest(self, videos=None):
        manifest = {"record_video": True}
        if videos is not None:
            manifest["videos"] = videos
        return manifest

    def test_all_cameras_present_passes(self):
        samples = _samples(10, fingerprints=True)
        self.package(samples, manifest=self._manifest(),
                     jpegs={c: range(10) for c in validators.RECORD_CAMERA_NAMES})
        result = validators.camera_frame_count(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["counts"],
                         {"front": 10, "left": 10, "right": 10})
        self.assertEqual(result["expected"], 10)
        self.assertEqual(result["expected_source"], "samples")

    def test_shortage_above_default_threshold_fails(self):
        samples = _samples(10, fingerprints=True)
        self.package(samples, manifest=self._manifest(),
                     jpegs={"front": range(10), "left": range(3),
                            "right": range(10)})
        result = validators.camera_frame_count(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "error")
        self.assertIn("left", result["failures"])
        self.assertGreater(result["shortage_pct"]["left"], 5.0)

    def test_threshold_override_can_pass(self):
        samples = _samples(10, fingerprints=True)
        self.package(samples, manifest=self._manifest(),
                     jpegs={"front": range(10), "left": range(3),
                            "right": range(10)})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_MAX_SHORTAGE_PCT": "90"}):
            result = validators.camera_frame_count(self.root)
        self.assertTrue(result["ok"], result)

    def test_video_accounting_used_when_jpegs_stripped(self):
        samples = _samples(10, fingerprints=True)
        videos = {c: {"frames": 10} for c in validators.RECORD_CAMERA_NAMES}
        self.package(samples, manifest=self._manifest(videos=videos))
        result = validators.camera_frame_count(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["sources"],
                         {"front": "video", "left": "video", "right": "video"})

    def test_duration_fallback_sets_expected(self):
        self.package([], manifest={"record_video": True, "duration_s": 1.0})
        result = validators.camera_frame_count(self.root)
        self.assertEqual(result["expected"], 30)
        self.assertEqual(result["expected_source"], "duration_x_hz")
        self.assertFalse(result["ok"])


class CameraConsistencyTest(_Base):
    def test_equal_counts_pass(self):
        samples = _samples(6)
        self.package(samples, manifest={"record_video": True},
                     jpegs={c: range(6) for c in validators.RECORD_CAMERA_NAMES})
        result = validators.camera_consistency(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["missing"], [])

    def test_missing_whole_camera_fails(self):
        samples = _samples(6)
        self.package(samples, manifest={"record_video": True},
                     jpegs={"front": range(6), "left": range(6)})
        result = validators.camera_consistency(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "error")
        self.assertIn("right", result["missing"])

    def test_unequal_but_present_is_warning(self):
        samples = _samples(10)
        self.package(samples, manifest={"record_video": True},
                     jpegs={"front": range(10), "left": range(5),
                            "right": range(10)})
        result = validators.camera_consistency(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warning")
        self.assertGreater(result["spread_pct"], 5.0)


class CameraDuplicateFramesTest(_Base):
    """逐路重复帧比例（2026-09）：左右腕「看着不到 30fps」的可对账数字。"""

    def _samples_with_seq(self, count, *, left_every=1, right_every=1):
        """front 每拍换帧；left/right 每 N 拍才换一次（模拟腕部流跟不上）。"""
        samples = _samples(count)
        for i, entry in enumerate(samples):
            entry["front_seq"] = 1000 + i
            entry["left_seq"] = 500 + i // left_every
            entry["right_seq"] = 700 + i // right_every
        return samples

    def test_all_cameras_advancing_pass(self):
        samples = self._samples_with_seq(10)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_duplicate_frames(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["worst_pct"], 0.0)
        self.assertEqual(result["cameras"]["left"]["longest_run"], 0)

    def test_stalled_wrist_camera_is_warning_with_run_length(self):
        # 左腕每 3 拍才换一次：相邻重复 2/3 ≈ 66.7%，最长连续 2。
        samples = self._samples_with_seq(10, left_every=3)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_duplicate_frames(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warning")   # 恒 warning：绝不回滚包
        self.assertEqual(result["worst_camera"], "left")
        self.assertAlmostEqual(result["worst_pct"], 66.667, places=2)
        self.assertEqual(result["cameras"]["left"]["longest_run"], 2)
        self.assertEqual(result["cameras"]["front"]["repeat_pct"], 0.0)

    def test_threshold_is_env_overridable(self):
        # 10 拍里左腕只重复 1 次（1/9 ≈ 11.1%）：阈值 20% 放过，阈值 5% 报警。
        samples = _samples(10)
        for i, entry in enumerate(samples):
            entry["front_seq"] = 1000 + i
            entry["left_seq"] = 500 + (i if i < 5 else i - 1)
            entry["right_seq"] = 700 + i
        self.package(samples, manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_DUPLICATE_PCT": "20"}):
            loose = validators.camera_duplicate_frames(self.root)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_DUPLICATE_PCT": "5"}):
            strict = validators.camera_duplicate_frames(self.root)
        self.assertTrue(loose["ok"], loose)
        self.assertAlmostEqual(loose["worst_pct"], 11.111, places=2)
        self.assertFalse(strict["ok"])
        self.assertEqual(strict["level"], "warning")

    def test_falls_back_to_camera_stamps_without_sequence(self):
        # 旧包无 *_seq：退回头戳相等判重（左右腕头戳被复用 = 同一张图）。
        samples = _samples(6)
        for i, entry in enumerate(samples):
            entry["front_ts_unix_ms"] = BASE_TS + i * 33
            entry["left_ts_unix_ms"] = BASE_TS + (i // 2) * 33
            entry["right_ts_unix_ms"] = BASE_TS + i * 33
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_duplicate_frames(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["worst_camera"], "left")
        self.assertEqual(result["cameras"]["left"]["identity"], "ts")
        self.assertEqual(result["cameras"]["left"]["longest_run"], 1)

    def test_no_identity_at_all_is_not_applicable(self):
        samples = _samples(6)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_duplicate_frames(self.root)
        self.assertTrue(result["ok"], result)
        self.assertIn("duplicate check skipped", result["detail"])
        self.assertIsNone(result["worst_camera"])

    def test_disabled_by_environment(self):
        samples = self._samples_with_seq(10, left_every=3)
        self.package(samples, manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_CAMERA_DUPLICATE_FRAMES":
                              "0"}):
            result = validators.camera_duplicate_frames(self.root)
        self.assertTrue(result["ok"], result)
        self.assertIn("disabled", result["detail"])


class CameraSyncSkewTest(_Base):
    """三视角配对偏差（2026-09）：「三视角时间帧没对齐」的可对账数字。"""

    def _samples_with_stamps(self, count, *, left_offset_ms=0, right_offset_ms=0):
        samples = _samples(count)
        for i, entry in enumerate(samples):
            front = BASE_TS + i * 33
            entry["front_ts_unix_ms"] = front
            entry["left_ts_unix_ms"] = front - left_offset_ms
            entry["right_ts_unix_ms"] = front + right_offset_ms
        return samples

    def test_tight_pairing_passes(self):
        samples = self._samples_with_stamps(10, left_offset_ms=5, right_offset_ms=8)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_sync_skew(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["worst_camera"], "right")
        self.assertEqual(result["worst_p95_ms"], 8.0)
        self.assertEqual(result["cameras"]["left"]["count"], 10)

    def test_stale_wrist_pairing_is_warning(self):
        # 左腕恒配到 60ms 前的帧（> 默认 40ms 上限）——现场「三视角没对齐」形态。
        samples = self._samples_with_stamps(10, left_offset_ms=60)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_sync_skew(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warning")   # 恒 warning：绝不回滚包
        self.assertEqual(result["worst_camera"], "left")
        self.assertEqual(result["worst_p95_ms"], 60.0)
        self.assertIn("stale frame", result["detail"])

    def test_threshold_is_env_overridable(self):
        samples = self._samples_with_stamps(10, left_offset_ms=60)
        self.package(samples, manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_SYNC_SKEW_MS": "80"}):
            result = validators.camera_sync_skew(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["tolerance_ms"], 80.0)

    def test_percentiles_over_a_skewed_distribution(self):
        # 10 拍里 9 拍配得很准、1 拍配到 200ms 前的旧帧：p50 仍小、max 暴露它，
        # p95 取到第 10 个（index 9）——这正是「偶发旧帧」要被看见的形态。
        samples = self._samples_with_stamps(10)
        samples[-1]["left_ts_unix_ms"] = samples[-1]["front_ts_unix_ms"] - 200
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_sync_skew(self.root)
        self.assertEqual(result["cameras"]["left"]["p50_ms"], 0.0)
        self.assertEqual(result["cameras"]["left"]["max_ms"], 200.0)
        self.assertFalse(result["ok"])

    def test_no_stamps_is_not_applicable(self):
        samples = _samples(6)
        self.package(samples, manifest={"record_video": True})
        result = validators.camera_sync_skew(self.root)
        self.assertTrue(result["ok"], result)
        self.assertIn("check skipped", result["detail"])
        self.assertIsNone(result["worst_camera"])

    def test_disabled_by_environment(self):
        samples = self._samples_with_stamps(6, left_offset_ms=60)
        self.package(samples, manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_CAMERA_SYNC_SKEW": "0"}):
            result = validators.camera_sync_skew(self.root)
        self.assertTrue(result["ok"], result)
        self.assertIn("disabled", result["detail"])


class TopicSemanticTest(_Base):
    def test_valid_samples_and_state_pass(self):
        samples = _samples(4)
        self.package(samples, manifest={"record_video": True},
                     native_episode=_native_episode(samples))
        result = validators.topic_semantic(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state_nonempty"], 4)

    def test_missing_timestamp_or_path_fails(self):
        samples = _samples(3)
        samples[1].pop("path")
        samples[2].pop("timestamp_unix_ms")
        episode = {"frames": [{"state": _motion_state()} for _ in samples]}
        self.package(samples, manifest={"record_video": True},
                     native_episode=episode)
        result = validators.topic_semantic(self.root)
        self.assertFalse(result["ok"])
        self.assertGreaterEqual(result["missing_path"], 1)
        self.assertGreaterEqual(result["missing_timestamp"], 1)

    def test_empty_state_fails(self):
        samples = _samples(3)
        episode = {"frames": [{"state": {}} for _ in samples]}
        self.package(samples, manifest={"record_video": True},
                     native_episode=episode)
        result = validators.topic_semantic(self.root)
        self.assertFalse(result["ok"])
        self.assertIn("no non-empty joint/pose state", result["detail"])

    def test_state_fallback_to_sample_json(self):
        samples = _samples(2)
        self.package(samples, manifest={"record_video": True},
                     sample_jsons={0: {"state": _motion_state()}})
        result = validators.topic_semantic(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state_nonempty"], 1)

    def test_video_disabled_without_samples_is_ok(self):
        self.package([], manifest={"record_video": False})
        result = validators.topic_semantic(self.root)
        self.assertTrue(result["ok"], result)


class StaticFramesTest(_Base):
    def test_distinct_frames_pass(self):
        samples = _samples(6, fingerprints=True)
        self.package(samples, manifest={"record_video": True})
        result = validators.static_frames(self.root)
        self.assertTrue(result["ok"], result)

    def test_repetitive_frames_warn(self):
        samples = _samples(10, fingerprints=True)
        for sample in samples:
            sample["front_md5"] = "same"
        self.package(samples, manifest={"record_video": True})
        result = validators.static_frames(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warning")
        self.assertEqual(result["ratio"], 1.0)

    def test_computed_fingerprint_from_jpeg(self):
        samples = _samples(3)
        for sample in samples:
            sample.pop("front_md5", None)
        self.package(samples, manifest={"record_video": True},
                     jpegs={"front": range(3)})
        result = validators.static_frames(self.root)
        self.assertEqual(result["fingerprints"], 3)
        self.assertTrue(result["ok"], result)

    def test_ratio_threshold_override(self):
        samples = _samples(10, fingerprints=True)
        for sample in samples:
            sample["front_md5"] = "same"
        self.package(samples, manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_STATIC_RATIO": "1.0"}):
            result = validators.static_frames(self.root)
        self.assertTrue(result["ok"], result)

    def test_missing_fingerprints_skip(self):
        samples = _samples(3)
        self.package(samples, manifest={"record_video": True})
        result = validators.static_frames(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["fingerprints"], 0)


class SampleRateTest(_Base):
    def test_30hz_passes(self):
        self.package(_samples(10, fps=30.0), manifest={"record_video": True})
        result = validators.sample_rate(self.root)
        self.assertTrue(result["ok"], result)
        self.assertAlmostEqual(result["measured_hz"], 30.0, places=1)

    def test_10hz_warns(self):
        self.package(_samples(10, fps=10.0), manifest={"record_video": True})
        result = validators.sample_rate(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warning")
        self.assertGreater(result["deviation_pct"], 5.0)

    def test_threshold_override(self):
        self.package(_samples(10, fps=10.0), manifest={"record_video": True})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_SAMPLE_RATE_PCT": "100"}):
            result = validators.sample_rate(self.root)
        self.assertTrue(result["ok"], result)

    def test_insufficient_samples_ok(self):
        self.package(_samples(1), manifest={"record_video": True})
        result = validators.sample_rate(self.root)
        self.assertTrue(result["ok"], result)


class StandardBagTest(_Base):
    TAR = "cerebellum_run-test.tar"

    def test_ok_with_existing_tar_passes(self):
        self.package(_samples(2),
                     manifest={"standard_bag": {"ok": True, "file": self.TAR}},
                     extra_files={self.TAR: b"tar"})
        result = validators.standard_bag(self.root)
        self.assertTrue(result["ok"], result)

    def test_failed_export_is_error(self):
        self.package(_samples(2), manifest={
            "standard_bag": {"ok": False, "error": "rosbags not installed"}})
        result = validators.standard_bag(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "error")
        self.assertIn("rosbags", result["detail"])

    def test_missing_tar_is_error(self):
        self.package(_samples(2),
                     manifest={"standard_bag": {"ok": True, "file": self.TAR}})
        result = validators.standard_bag(self.root)
        self.assertFalse(result["ok"])
        self.assertIn("missing", result["detail"])

    def test_absent_key_not_applicable(self):
        self.package(_samples(2), manifest={"record_video": False})
        result = validators.standard_bag(self.root)
        self.assertTrue(result["ok"], result)


class ValidatePackageTest(_Base):
    EXPECTED = sorted(["camera_frame_count", "camera_consistency",
                       "camera_duplicate_frames", "camera_sync_skew",
                       "topic_semantic", "static_frames", "sample_rate",
                       "standard_bag"])

    def test_healthy_package_passes(self):
        self.healthy()
        report = validators.validate_package(self.root)
        self.assertEqual(report["schema"], "cerebellum-package-validation")
        self.assertEqual(report["schema_version"], 1)
        self.assertIsInstance(report["checked_ms"], int)
        self.assertGreaterEqual(report["checked_ms"], 0)
        self.assertEqual(sorted(report["validators"]), self.EXPECTED)
        for name, result in report["validators"].items():
            self.assertTrue(result["ok"], (name, result))
            self.assertIn(result["level"], ("error", "warning"))
            self.assertTrue(result["detail"])
        self.assertTrue(report["ok"], report["warnings"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["task_id"], self.TASK_ID)

    def test_missing_package_dir_degrades(self):
        missing = Path(self.tmp.name) / "does-not-exist"
        report = validators.validate_package(str(missing))
        self.assertFalse(report["ok"])
        self.assertTrue(report["warnings"])
        self.assertEqual(sorted(report["validators"]), self.EXPECTED)
        for result in report["validators"].values():
            self.assertFalse(result["ok"])
            self.assertEqual(result["level"], "error")
        # 连 None / 非法类型也不能抛。
        self.assertFalse(validators.validate_package(None)["ok"])
        self.assertFalse(validators.validate_package(123)["ok"])

    def test_warning_only_keeps_top_level_ok(self):
        self.healthy(fps=10.0)
        report = validators.validate_package(self.root)
        self.assertTrue(report["ok"], report["warnings"])
        self.assertFalse(report["validators"]["sample_rate"]["ok"])
        self.assertEqual(report["validators"]["sample_rate"]["level"], "warning")
        self.assertTrue(report["warnings"])

    def test_broken_state_json_does_not_raise(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "state.json").write_text("not-json{", encoding="utf-8")
        _write_json(self.root / "manifest.json", {"record_video": True})
        report = validators.validate_package(self.root)
        self.assertFalse(report["validators"]["topic_semantic"]["ok"])
        self.assertTrue(any("topic_semantic" in item
                            for item in report["warnings"]),
                        report["warnings"])

    def test_env_switch_disables_validator(self):
        self.healthy(manifest_extra={
            "standard_bag": {"ok": False, "error": "boom"}})
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_STANDARD_BAG": "0"}):
            report = validators.validate_package(self.root)
        self.assertTrue(report["validators"]["standard_bag"]["ok"])
        self.assertIn("disabled",
                      report["validators"]["standard_bag"]["detail"])

    def test_master_switch_disables_all(self):
        self.healthy()
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_VALIDATE_ENABLED": "0"}):
            report = validators.validate_package(self.root)
        self.assertTrue(report["ok"])
        for result in report["validators"].values():
            self.assertTrue(result["ok"])

    def test_explicit_manifest_and_task_id_override(self):
        samples = _samples(2)
        self.package(samples, manifest={"record_video": True})
        report = validators.validate_package(
            self.root, task_id="override", manifest={"record_video": True})
        self.assertEqual(report["task_id"], "override")


if __name__ == "__main__":
    unittest.main()

"""录制优化（借鉴厂商）：视频档位 / 编码器选择 / 单遍 ffmpeg。"""
from __future__ import annotations

import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parent.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import recordings  # noqa: E402


class VideoModeTests(unittest.TestCase):
    def test_mode_default_is_eager(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CEREBELLUM_RECORD_VIDEO_MODE", None)
            self.assertEqual(recordings._record_video_mode(), "eager")

    def test_mode_defer_and_invalid_falls_back_to_eager(self):
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_RECORD_VIDEO_MODE": "defer"}):
            self.assertEqual(recordings._record_video_mode(), "defer")
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_RECORD_VIDEO_MODE": "nonsense"}):
            # 非法值绝不静默丢视频：按最贵的 eager 处理
            self.assertEqual(recordings._record_video_mode(), "eager")


class EncoderSelectionTests(unittest.TestCase):
    def test_encoder_default_auto(self):
        os.environ.pop("CEREBELLUM_RECORD_ENCODER", None)
        self.assertEqual(recordings._record_encoder(), "auto")

    def test_encoder_explicit_values(self):
        for raw in ("cv2", "ffmpeg", "auto"):
            with mock.patch.dict(os.environ,
                                 {"CEREBELLUM_RECORD_ENCODER": raw}):
                self.assertEqual(recordings._record_encoder(), raw)
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_RECORD_ENCODER": "weird"}):
            self.assertEqual(recordings._record_encoder(), "auto")

    def test_vaapi_device_can_be_disabled(self):
        with mock.patch.dict(os.environ, {"CEREBELLUM_RECORD_VAAPI": "0"}):
            self.assertIsNone(recordings._vaapi_device())

    def test_cv2_encoder_never_calls_ffmpeg(self):
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_RECORD_ENCODER": "cv2"}):
            with mock.patch.object(recordings, "_encode_camera_video_ffmpeg",
                                   side_effect=AssertionError("must not run")):
                with mock.patch.object(recordings, "_encode_camera_video_cv2",
                                       return_value={"frames": 1}) as cv2_path:
                    out = recordings._encode_camera_video("/p", "front", [],
                                                          30.0, 0)
        self.assertEqual(out, {"frames": 1})
        cv2_path.assert_called_once()

    def test_auto_without_vaapi_uses_cv2(self):
        with mock.patch.dict(os.environ,
                             {"CEREBELLUM_RECORD_ENCODER": "auto"}):
            with mock.patch.object(recordings, "_vaapi_device",
                                   return_value=None):
                with mock.patch.object(recordings, "_encode_camera_video_cv2",
                                       return_value={"frames": 2}) as cv2_path:
                    out = recordings._encode_camera_video("/p", "front", [],
                                                          30.0, 0)
        self.assertEqual(out, {"frames": 2})
        cv2_path.assert_called_once()


class SkipEncodeTests(unittest.TestCase):
    def test_inline_skip_encode_returns_no_videos_and_keeps_jpegs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            sample_dir = os.path.join(tmp, "s0")
            os.makedirs(sample_dir)
            jpeg = os.path.join(sample_dir, "camera_front.jpg")
            with open(jpeg, "wb") as handle:
                handle.write(b"\xff\xd8jpeg\xff\xd9")
            samples = [{"timestamp_unix_ms": 1, "path": "s0"}]
            ctx = {"record_video": False, "skip_encode": True}
            with mock.patch.object(recordings, "_make_recording_videos") as enc:
                videos, native, _err = recordings._encode_videos_inline(
                    tmp, samples, ctx, 10)
            enc.assert_not_called()
            self.assertEqual(videos, {})
            self.assertIsNone(native)
            # defer 档源 JPEG 必须留着（回看页逐帧面的像素来源）
            self.assertTrue(os.path.exists(jpeg))

    def test_subprocess_job_carries_skip_encode(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ctx = {"task_id": "run-x", "record_video": True, "skip_encode": True,
                   "started_ms": 0, "vendor_record": {}}
            written = {}
            real_write = recordings._write_manifest

            def capture(path, payload):
                written["payload"] = payload
                return real_write(path, payload)

            with mock.patch.object(recordings, "_write_manifest", capture):
                with mock.patch.object(recordings, "_begin_finalize_window",
                                       return_value=(mock.Mock(), 0.0)):
                    with mock.patch.object(recordings, "_finalize_workers_sem"):
                        with mock.patch.object(recordings, "_continue_orphan_finalizers"):
                            with mock.patch("subprocess.Popen",
                                            side_effect=OSError("no spawn")):
                                recordings._encode_videos_in_subprocess(
                                    tmp, [], ctx, 10)
            self.assertTrue(written["payload"]["skip_encode"])


@unittest.skipIf(shutil.which("ffmpeg") is None, "ffmpeg 不在 PATH")
class FfmpegEncoderTests(unittest.TestCase):
    def test_single_pass_writes_playable_mp4(self):
        cv2 = __import__("cv2")
        np = __import__("numpy")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ordered = []
            for i in range(12):
                name = "s%02d" % i
                os.makedirs(os.path.join(tmp, name))
                img = np.zeros((64, 96, 3), dtype=np.uint8)
                img[:, :, 0] = (i * 20) % 256
                ok, buf = cv2.imencode(".jpg", img)
                self.assertTrue(ok)
                with open(os.path.join(tmp, name, "camera_front.jpg"), "wb") as fh:
                    fh.write(buf.tobytes())
                ordered.append({"timestamp_unix_ms": i * 33, "path": name})
            with mock.patch.dict(os.environ, {"CEREBELLUM_RECORD_VAAPI": "0"}):
                info = recordings._encode_camera_video_ffmpeg(
                    tmp, "front", ordered, 30.0, 0)
            self.assertIsNotNone(info)
            self.assertEqual(info["frames"], 12)
            self.assertEqual(info["placement"], "index")
            output = os.path.join(tmp, "front.mp4")
            self.assertTrue(os.path.exists(output))
            cap = cv2.VideoCapture(output)
            self.assertTrue(cap.isOpened())
            cap.release()


if __name__ == "__main__":
    unittest.main()

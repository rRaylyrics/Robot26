"""platform 侧接入通道层**规范帧**契约的契约测试（M2 2026-09-17）。

四链合一的平台侧落点：`memory_lane.grab_snapshot()` 原先手写 9 个快照键
（front/left/right 的 base64 + 三路的头戳/戳来源/坐标系），现在从**一套规范帧**
派生。本文件钉两件事：

1. 规范帧搬迁（proto 属性 → 规范字段名）逐字段正确，且**键集合恒等于**
   `bindings.frame_source.FRAME_FIELDS`；
2. `grab_snapshot()` 的**输出键与取值逐字不变**——下游 watcher / 录制 / 回放按它读，
   这次重构不许改可见行为（含"缺头戳 → ts_source=fallback"这条 F4 语义）。

不连 motion：`motion_client.call` 被替换成假响应。
"""

from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path
from unittest import mock


PLATFORM_DIR = Path(__file__).resolve().parents[1]
CEREBELLUM_DIR = PLATFORM_DIR.parent
for path in (str(PLATFORM_DIR), str(CEREBELLUM_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import memory_lane  # noqa: E402
from bindings import frame_source as fs  # noqa: E402
from bindings import vendor_camera  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0jpeg-body"


class _Image:
    def __init__(self, data=JPEG, format="jpeg", frame_id="cam_front",
                 timestamp_unix_ms=1700000000123, timestamp_source="header"):
        self.data = data
        self.format = format
        self.frame_id = frame_id
        self.timestamp_unix_ms = timestamp_unix_ms
        self.timestamp_source = timestamp_source


class _Obs:
    def __init__(self, **kwargs):
        for field in ("camera_front", "camera_left", "camera_right"):
            setattr(self, field, _Image(**kwargs))
        self.timestamp_unix_ms = 1700000000123
        self.error = ""


class CanonicalFrameShiftTests(unittest.TestCase):
    def test_attribute_shift_produces_canonical_frames(self):
        frames = memory_lane._canonical_frames_from_obs(_Obs())
        self.assertEqual(set(frames), set(vendor_camera.RGB_STREAMS))
        for stream, frame in frames.items():
            with self.subTest(stream=stream):
                self.assertEqual(set(frame), set(fs.FRAME_FIELDS))
                self.assertEqual(frame["data"], JPEG)
                self.assertEqual(frame["format"], "jpeg")
                self.assertEqual(frame["frame_id"], "cam_front")
                self.assertEqual(frame["timestamp_unix_ms"], 1700000000123)
                self.assertEqual(frame["timestamp_source"], "header")

    def test_zero_stamp_and_missing_source_survive(self):
        """头戳缺失（旧后端）如实留 0 / ""——不许在这里补一个假时刻。"""
        frames = memory_lane._canonical_frames_from_obs(
            _Obs(timestamp_unix_ms=0, timestamp_source=""))
        front = frames["camera_front"]
        self.assertEqual(front["timestamp_unix_ms"], 0)
        self.assertEqual(front["timestamp_source"], "")

    def test_missing_image_attribute_degrades_to_empty_frame(self):
        class _Partial:
            camera_front = None
            camera_left = _Image()
            camera_right = _Image()

        frames = memory_lane._canonical_frames_from_obs(_Partial())
        self.assertEqual(frames["camera_front"]["data"], b"")
        self.assertEqual(frames["camera_left"]["data"], JPEG)


class GrabSnapshotShapeTests(unittest.TestCase):
    """输出字典的键集合与取值口径——迁移前后必须一致。"""

    def _grab(self, **kwargs):
        obs = _Obs(**kwargs)
        with mock.patch.object(memory_lane.motion_client, "call",
                               return_value=obs):
            return memory_lane.grab_snapshot("127.0.0.1:50054", timeout=1.0)

    def test_snapshot_keys_are_unchanged(self):
        snapshot = self._grab()
        expected = {
            "ts", "ts_source",
            "front", "left", "right",
            "front_ts_unix_ms", "left_ts_unix_ms", "right_ts_unix_ms",
            "front_ts_source", "left_ts_source", "right_ts_source",
            "front_frame_id", "left_frame_id", "right_frame_id",
        }
        self.assertEqual(set(snapshot), expected)

    def test_snapshot_values_are_base64_jpeg(self):
        snapshot = self._grab()
        for key in ("front", "left", "right"):
            self.assertEqual(base64.b64decode(snapshot[key]), JPEG)

    def test_headered_frames_give_header_ts_source(self):
        snapshot = self._grab()
        self.assertEqual(snapshot["ts_source"], "header")
        self.assertAlmostEqual(snapshot["ts"], 1700000000.123, places=3)
        for key in ("front", "left", "right"):
            self.assertEqual(snapshot[f"{key}_ts_unix_ms"], 1700000000123)
            self.assertEqual(snapshot[f"{key}_ts_source"], "header")
            self.assertEqual(snapshot[f"{key}_frame_id"], "cam_front")

    def test_zero_stamp_falls_back_to_wall_clock(self):
        """F4 语义：缺头戳 ⇒ ts 用读取时刻并标 fallback（不冒充帧产生时刻）。"""
        snapshot = self._grab(timestamp_unix_ms=0, timestamp_source="")
        self.assertEqual(snapshot["ts_source"], "fallback")
        self.assertEqual(snapshot["front_ts_unix_ms"], 0)
        self.assertEqual(snapshot["front_ts_source"], "")
        self.assertGreater(snapshot["ts"], 1_600_000_000.0)

    def test_with_state_still_attaches_state(self):
        obs = _Obs()
        state = type("S", (), {
            "left": type("A", (), {"gripper": 1.0, "end_pose": [1, 2, 3],
                                   "joints_vel": [0.0]})(),
            "right": type("A", (), {"gripper": 0.0, "end_pose": [4, 5, 6],
                                    "joints_vel": [0.0]})(),
            "timestamp_unix_ms": 1700000000123,
        })()

        def _call(name, *_args, **_kwargs):
            return state if name == "GetState" else obs

        with mock.patch.object(memory_lane.motion_client, "call",
                               side_effect=_call):
            snapshot = memory_lane.grab_snapshot("127.0.0.1:50054", timeout=1.0,
                                                 with_state=True)
        self.assertEqual(snapshot["state"]["left"]["gripper"], 1.0)
        self.assertEqual(snapshot["state_ts_unix_ms"], 1700000000123)


if __name__ == "__main__":
    unittest.main()

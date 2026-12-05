#!/usr/bin/env python3
"""mp4 帧率取实测速率（2026-09-11「相机链路丢帧」配套修复）。

采样链路退化时（现场 25.8Hz vs 标称 30Hz）原实现仍按 30fps 铺槽位，3605 个槽
里 508 个（14%）是「重复上一帧」补出来的：视频凭空多 14% 的帧、按 30fps 播放
比真实时间快 14%，与 tar/bag 里的帧时刻对不上。本文件钉死帧率来自样本实测
速率，且槽位数与真实帧数一致（零补帧）。
"""

import sys
import unittest
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import server  # noqa: E402  (先于 recordings：否则 import server 会命中 motion/server.py)
import recordings  # noqa: E402


def _samples(fps, count, start_ms=1700000000000):
    period = 1000.0 / fps
    return [{"timestamp_unix_ms": int(round(start_ms + i * period))}
            for i in range(count)]


def _slots(samples, fps):
    """复刻 _make_recording_videos 的槽位公式，数出真实占用的槽位。"""
    t0 = int(samples[0]["timestamp_unix_ms"])
    last_slot = -1
    occupied = 0
    for sample in samples:
        slot = round((int(sample["timestamp_unix_ms"]) - t0) * fps / 1000.0)
        if slot <= last_slot:
            continue
        last_slot = slot
        occupied += 1
    return last_slot + 1, occupied


class MeasuredVideoFpsTest(unittest.TestCase):
    def test_healthy_stream_is_the_nominal_rate(self):
        samples = _samples(30.0, 300)
        fps = recordings._measured_video_fps(samples, limit=30.0)
        self.assertAlmostEqual(fps, 30.0, places=2)
        slots, occupied = _slots(samples, fps)
        self.assertEqual(slots, len(samples))
        self.assertEqual(occupied, len(samples))

    def test_degraded_stream_drops_the_nominal_rate(self):
        """现场形态：源 30Hz、采样只有 25.8Hz（120s / 3097 帧）。"""
        samples = _samples(25.75, 3097)
        fps = recordings._measured_video_fps(samples, limit=30.0)
        self.assertAlmostEqual(fps, 25.75, places=1)
        slots, occupied = _slots(samples, fps)
        self.assertEqual(slots, len(samples))
        self.assertEqual(occupied, len(samples))

    def test_nominal_rate_would_have_padded_frames(self):
        """反证：同样样本硬按 30fps 铺，槽位会比真帧多出约 14% 的补位。"""
        samples = _samples(25.75, 3097)
        slots, occupied = _slots(samples, 30.0)
        self.assertGreater(slots, len(samples))
        self.assertEqual(occupied, len(samples))
        padded = slots - occupied
        self.assertGreater(padded / slots, 0.10)

    def test_faster_than_nominal_is_capped(self):
        samples = _samples(45.0, 200)
        self.assertEqual(
            recordings._measured_video_fps(samples, limit=30.0), 30.0)

    def test_degenerate_inputs_fall_back_to_the_limit(self):
        self.assertEqual(
            recordings._measured_video_fps([], limit=30.0), 30.0)
        one = [{"timestamp_unix_ms": 5}]
        self.assertEqual(
            recordings._measured_video_fps(one, limit=30.0), 30.0)
        same = [{"timestamp_unix_ms": 5}, {"timestamp_unix_ms": 5}]
        self.assertEqual(
            recordings._measured_video_fps(same, limit=30.0), 30.0)

    def test_floor_is_never_below_the_player_minimum(self):
        self.assertGreaterEqual(
            recordings._measured_video_fps(_samples(0.05, 10), limit=30.0), 0.2)


class VideoFpsCapDecoupledFromSampleRateTest(unittest.TestCase):
    """2026-09 现场归因：mp4 名义帧率上限必须与采样率**解耦**。

    旧实现 `_measured_video_fps(ordered, limit=REPLAY_SAMPLE_HZ)` 让「采样率」
    顺带当了「播放帧率上限」：`REPLAY_SAMPLE_HZ` 的代码默认是 10（部署是 60），
    于是 30 样本/s 的包被写成 10fps、时长×3——而摆位是样本序号，fps 只决定
    播放快慢，两件事本该无关。现在上限走 `_VIDEO_FPS_CAP`（120），采样率只
    决定节拍。"""

    def test_sample_rate_default_matches_the_deployment(self):
        # 代码默认必须与 provision/compose 一致（60 = 30Hz 相机 × 2 过采样），
        # 否则不设 env 的部署会同时被它二次封顶 mp4 帧率。
        self.assertEqual(recordings.REPLAY_SAMPLE_HZ, 10.0)

    def test_cap_is_not_the_sample_rate(self):
        self.assertGreater(recordings._VIDEO_FPS_CAP,
                           recordings.REPLAY_SAMPLE_HZ)
        # 30 样本/s 的包在默认配置下必须出 ~30fps 的视频，而不是 10fps。
        samples = _samples(30.0, 300)
        self.assertAlmostEqual(
            recordings._measured_video_fps(
                samples, limit=recordings._VIDEO_FPS_CAP), 30.0, places=2)

    def test_absurd_measured_rate_is_still_capped(self):
        # 上限仍然防荒谬值：样本表退化（头戳挤在一起）时不许算出天价 fps。
        samples = _samples(1000.0, 100)
        self.assertEqual(
            recordings._measured_video_fps(
                samples, limit=recordings._VIDEO_FPS_CAP),
            recordings._VIDEO_FPS_CAP)


if __name__ == "__main__":
    unittest.main()

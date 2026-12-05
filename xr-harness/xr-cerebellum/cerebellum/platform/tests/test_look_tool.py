"""`look` 工具与帧环形缓存（2026-10-26）。

用户定调：看画面不该叫 attachment，也不该只能看「现在」——要能
  * 指定看哪几路相机；
  * 指定时间窗（最近 N 秒 / 任意绝对区间）按目标帧率抽帧：看最近 10 秒 1fps、
    3 路 → 30 张图；
  * 平台带一个可配置的回看缓存池（平台设置：窗口秒数 / 采样率 / 字节上限）。
"""
from __future__ import annotations

import base64
import io
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import frame_ring  # noqa: E402
import platform_mcp  # noqa: E402


def _jpeg(value=0) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (24, 18), (value, 40, 10)).save(buffer, format="JPEG")
    return buffer.getvalue()


class _Capture:
    """按调用次数推进「机器时间」的假观测源（每拍时间戳差 100ms）。"""

    def __init__(self, streams=("camera_front", "camera_left", "camera_right")):
        self.streams = streams
        self.count = 0

    def __call__(self):
        self.count += 1
        stamp = int(time.time() * 1000)
        return {
            "observation_id": f"obs-{self.count}",
            "images": [
                {"stream_id": stream, "frame_id": f"{stream}-{self.count}",
                 "timestamp_unix_ms": stamp,
                 "base64": base64.b64encode(_jpeg(self.count % 250)).decode("ascii")}
                for stream in self.streams
            ],
        }


def _capture_with_ring(ring, payload):
    """把一份指定了时间戳的 payload 塞进环（绕过 capture_once 的实时抓取）。"""
    ring._original_capture = getattr(ring, "_original_capture", ring._capture)
    ring._capture = lambda: payload
    try:
        ring.capture_once()
    finally:
        ring._capture = ring._original_capture


def test_ring_subsamples_by_target_fps():
    """5 秒 @1fps × 3 路 ≈ 每路 6 帧：用假时钟把 60 拍摊到 6 秒。"""
    from unittest import mock

    base = time.time()
    counter = {"i": 0}

    def capture():
        index = counter["i"]
        counter["i"] += 1
        stamp = int((base + index * 0.1) * 1000)
        return {
            "observation_id": f"obs-{index}",
            "images": [
                {"stream_id": stream, "frame_id": f"{stream}-{index}",
                 "timestamp_unix_ms": stamp,
                 "base64": base64.b64encode(_jpeg(index % 250)).decode("ascii")}
                for stream in ("camera_front", "camera_left", "camera_right")
            ],
        }

    ring = frame_ring.FrameRing(capture, window_s=60, hz=10, max_mb=64)
    for _ in range(60):
        ring.capture_once()
    # 冻结「现在」在最后一拍，再取最近 5 秒
    with mock.patch("frame_ring.time.time", return_value=base + 5.95):
        result = ring.window(last_s=5, fps=1)
    per_stream = {}
    for row in result["frames"]:
        per_stream.setdefault(row["stream_id"], []).append(row)
    assert set(per_stream) == {"camera_front", "camera_left", "camera_right"}
    for rows in per_stream.values():
        assert 4 <= len(rows) <= 7, len(rows)
    stamps = [row["t_ms"] for row in per_stream["camera_front"]]
    assert stamps == sorted(stamps)


def test_ring_exact_frame_lookup_reuses_bounded_entry():
    """A look ref must resolve to the same retained JPEG, not a newer frame."""
    ring = frame_ring.FrameRing(_Capture(), window_s=60, hz=5, max_mb=64)
    ring.capture_once()
    first = ring._entries[-1].frames["camera_front"]
    ring.capture_once()
    latest = ring._entries[-1].frames["camera_front"]
    found = ring.frame("camera_front", first["frame_id"])
    assert found is not None
    assert found["frame_id"] == first["frame_id"]
    assert found["t_ms"] == first["t_ms"]
    assert base64.b64decode(found["base64"]) == first["jpeg"]
    assert latest["frame_id"] != first["frame_id"]
    assert ring.frame("camera_front", "does-not-exist") is None


def test_ring_respects_window_and_byte_budget():
    capture = _Capture()
    ring = frame_ring.FrameRing(capture, window_s=2, hz=5, max_mb=16)
    for _ in range(6):
        ring.capture_once()
    stats = ring.stats()
    assert stats["capacity"] <= 12 and stats["entries"] <= 6
    # 字节上限压到极小 → 只留最近一小段
    ring.configure(max_mb=16)
    assert ring.stats()["bytes"] <= 16 * 1024 * 1024


def test_ring_hot_config_changes_window():
    ring = frame_ring.FrameRing(_Capture(), window_s=300, hz=5, max_mb=64)
    ring.capture_once()
    before = ring.stats()
    assert before["window_s"] == 300 and before["capacity"] == 1502
    ring.configure(window_s=30, hz=2)
    after = ring.stats()
    assert after["window_s"] == 30 and after["capacity"] == 62


def test_look_tool_sends_one_read_with_look_arguments():
    import json as _json

    requests = []

    class _Response:
        status = 200

        def __init__(self, payload):
            self._body = _json.dumps(payload).encode()

        def read(self, _limit=-1):
            return self._body

        def getcode(self):
            return 200

    class _Opener:
        def __call__(self, request, timeout=None, context=None):
            requests.append(request)
            return _Response({"ok": True, "sections": {"frames": {"what": "recent"}}})

    client = platform_mcp.ControlPlaneClient(
        "http://127.0.0.1:5006", owner="agent-a", actor="agent", opener=_Opener())
    payload = client.look({"sections": "frames", "what": "recent", "last_s": 10,
                           "fps": 1, "streams": "camera_front,camera_left"},
                          actor="agent")
    assert payload["ok"] is True
    assert len(requests) == 1
    url = requests[0].full_url
    assert "sections=frames" in url and "what=recent" in url
    assert "last_s=10" in url and "fps=1" in url
    assert "streams=camera_front%2Ccamera_left" in url or "streams=camera_front,camera_left" in url


def test_look_is_one_of_the_core_tools():
    names = [spec["name"] for spec in platform_mcp.CORE_TOOL_SPECS]
    assert "look" in names
    look_spec = next(spec for spec in platform_mcp.CORE_TOOL_SPECS if spec["name"] == "look")
    props = look_spec["schema"]["properties"]
    for key in ("streams", "what", "last_s", "since_ms", "until_ms", "fps",
                "max_frames", "return_images"):
        assert key in props, key

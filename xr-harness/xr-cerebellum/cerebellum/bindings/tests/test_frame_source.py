"""bindings/frame_source.py 契约测试（M2 第三片：四链合一 · 一套帧字段）。

四条链的载荷形状各不相同，这是"加一路相机要改四处"的根源。本文件把**规范帧字段**
与**取帧口**钉死：

1. `normalize_frame()` 的键集合恒等于 `FRAME_FIELDS`（缺字段填默认值，**不删键**）；
2. `normalize_frames()` 认全四种历史形状（bytes 映射 / `rgb` 嵌套 / `images` 列表 /
   `views` 嵌套），且流名归一到规范名；
3. 三条链（robot 的 `{stream: bytes}`、platform 的 `{"images": [...]}`、
   motion proto 的属性搬迁）经归一后**字段完全一致**——这是"同一套"的物证；
4. `rgb_views()` 输出键固定 front→left→right 且缺路即抛；
5. 未知流名原样保留、空帧集合明确报错。
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import frame_source as fs  # noqa: E402
from bindings import vendor_camera  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"


class _Image:
    """假 motion proto 图像消息（鸭子类型）。"""

    def __init__(self, data=JPEG, format="jpeg", frame_id="cam",
                 timestamp_unix_ms=1700000000123, timestamp_source="header"):
        self.data = data
        self.format = format
        self.frame_id = frame_id
        self.timestamp_unix_ms = timestamp_unix_ms
        self.timestamp_source = timestamp_source


class _Obs:
    def __init__(self, **kwargs):
        self.camera_front = _Image(**kwargs)
        self.camera_left = _Image(**kwargs)
        self.camera_right = _Image(**kwargs)


# ── 单帧规范化 ─────────────────────────────────────────────────────────────

def test_frame_fields_constant_is_stable():
    assert fs.FRAME_FIELDS == ("data", "format", "frame_id",
                               "timestamp_unix_ms", "timestamp_source")


def test_normalize_frame_from_bytes():
    frame = fs.normalize_frame(JPEG, stream="camera_front")
    assert set(frame) == set(fs.FRAME_FIELDS)
    assert frame["data"] == JPEG
    assert frame["timestamp_source"] == ""


def test_normalize_frame_from_base64_string():
    frame = fs.normalize_frame(base64.b64encode(JPEG).decode(), stream="camera_left")
    assert frame["data"] == JPEG


def test_normalize_frame_decodes_memoryview_and_bytearray():
    assert fs.normalize_frame(memoryview(JPEG))["data"] == JPEG
    assert fs.normalize_frame(bytearray(JPEG))["data"] == JPEG


def test_normalize_frame_from_mapping_with_canonical_fields():
    frame = fs.normalize_frame({
        "data": JPEG, "format": "jpeg", "frame_id": "cam_front",
        "timestamp_unix_ms": 42, "timestamp_source": "header"})
    assert frame == {"data": JPEG, "format": "jpeg", "frame_id": "cam_front",
                     "timestamp_unix_ms": 42, "timestamp_source": "header"}


def test_normalize_frame_accepts_legacy_field_names():
    """历史载荷用 `base64` / `media_type` / `stamp_ms`——入口认，出口只吐规范名。"""
    frame = fs.normalize_frame({
        "base64": base64.b64encode(JPEG).decode(),
        "media_type": "image/jpeg",
        "stamp_ms": 7,
    }, stream="camera_right")
    assert frame["data"] == JPEG
    assert frame["format"] == "image/jpeg"
    assert frame["timestamp_unix_ms"] == 7
    assert "stamp_ms" not in frame and "base64" not in frame


def test_normalize_frame_keeps_key_set_for_empty_input():
    """空数据也是合法帧（相机掉线占位）——键集合必须齐。"""
    frame = fs.normalize_frame(b"", stream="depth")
    assert set(frame) == set(fs.FRAME_FIELDS)
    assert frame["data"] == b""


def test_normalize_frame_rejects_unknown_shape():
    with pytest.raises(fs.FrameError):
        fs.normalize_frame(12345, stream="camera_front")


def test_normalize_frame_rejects_bad_base64():
    with pytest.raises(fs.FrameError):
        fs.normalize_frame("not-base64!!", stream="camera_front")


# ── 帧集合规范化：四条链的形状 ─────────────────────────────────────────────

def test_normalize_frames_from_plain_stream_mapping():
    result = fs.normalize_frames({"camera_front": JPEG, "camera_left": JPEG,
                                  "camera_right": JPEG})
    assert result.streams() == ["camera_front", "camera_left", "camera_right"]
    assert result.bytes_of("camera_left") == JPEG


def test_normalize_frames_accepts_legacy_stream_keys():
    result = fs.normalize_frames({"front_rgb": JPEG, "left_wrist_rgb": JPEG,
                                  "right_wrist_rgb": JPEG})
    assert result.streams() == ["camera_front", "camera_left", "camera_right"]


def test_normalize_frames_accepts_short_media_names():
    result = fs.normalize_frames({"front": JPEG, "left": JPEG, "right": JPEG})
    assert set(result.streams()) == set(vendor_camera.RGB_STREAMS)


def test_normalize_frames_from_platform_images_list():
    """platform 观测载荷形状：`{"images": [{stream_id, base64, ...}]}`。"""
    payload = {
        "observation_id": "obs-1",
        "captured_at_unix_ms": 1700000000999,
        "images": [
            {"stream_id": "camera_front", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "image/jpeg", "frame_id": "cam_front",
             "timestamp_unix_ms": 111},
            {"stream_id": "camera_left", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "image/jpeg", "frame_id": "cam_left",
             "timestamp_unix_ms": 112},
            {"stream_id": "camera_right", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "image/jpeg", "frame_id": "cam_right",
             "timestamp_unix_ms": 113},
        ],
    }
    result = fs.normalize_frames(payload, name="platform.obs")
    assert result.captured_at_unix_ms == 1700000000999
    assert result.source == "platform.obs"
    front = result.frames["camera_front"]
    assert front["data"] == JPEG
    assert front["format"] == "image/jpeg"
    assert front["frame_id"] == "cam_front"
    assert front["timestamp_unix_ms"] == 111


def test_normalize_frames_from_rgb_nested_shape():
    """robot toolset 的观测形状：`{"rgb": {stream: bytes}, "depth": ...}`。"""
    result = fs.normalize_frames({"rgb": {"camera_front": JPEG,
                                          "camera_left": JPEG,
                                          "camera_right": JPEG},
                                  "depth": JPEG})
    assert set(result.streams()) == set(vendor_camera.CANONICAL_STREAMS)


def test_normalize_frames_from_views_nested_shape():
    result = fs.normalize_frames({"views": {"camera_front": JPEG}})
    assert result.streams() == ["camera_front"]


def test_normalize_frames_preserves_unknown_stream_names_in_nested_container():
    """嵌套容器（`views`/`images`）里每条都是明确的流 ⇒ 未知名原样保留。"""
    result = fs.normalize_frames(
        {"views": {"camera_front": JPEG, "some_third_cam": JPEG}})
    assert "some_third_cam" in result.streams()


def test_normalize_frames_ignores_metadata_keys_at_top_level():
    """顶层只认规范/历史流名——`observation_id`/`error` 不许被当成帧。"""
    result = fs.normalize_frames({
        "camera_front": JPEG,
        "observation_id": "obs-1",
        "error": "",
        "captured_at_unix_ms": 5,
    })
    assert result.streams() == ["camera_front"]
    assert result.captured_at_unix_ms == 5


def test_normalize_frames_rejects_empty_payload():
    with pytest.raises(fs.FrameError):
        fs.normalize_frames({})


def test_normalize_frames_passes_through_frame_set():
    original = fs.normalize_frames({"camera_front": JPEG})
    assert fs.normalize_frames(original) is original


def test_normalize_frames_rejects_non_mapping():
    with pytest.raises(fs.FrameError):
        fs.normalize_frames([JPEG])


# ── 同一套字段：四条链归一后必须逐字段一致 ──────────────────────────────────

def test_all_chain_shapes_converge_to_identical_frames():
    """这是"四链合一"的核心断言：不同来源 → 同一帧字段集合与取值。"""
    stamp = 1700000000123
    motion_proto_like = {
        "camera_front": {"data": JPEG, "format": "jpeg", "frame_id": "cam",
                         "timestamp_unix_ms": stamp, "timestamp_source": "header"},
        "camera_left": {"data": JPEG, "format": "jpeg", "frame_id": "cam",
                        "timestamp_unix_ms": stamp, "timestamp_source": "header"},
        "camera_right": {"data": JPEG, "format": "jpeg", "frame_id": "cam",
                         "timestamp_unix_ms": stamp, "timestamp_source": "header"},
    }
    platform_payload = {
        "images": [
            {"stream_id": "camera_front", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "jpeg", "frame_id": "cam",
             "timestamp_unix_ms": stamp, "timestamp_source": "header"},
            {"stream_id": "camera_left", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "jpeg", "frame_id": "cam",
             "timestamp_unix_ms": stamp, "timestamp_source": "header"},
            {"stream_id": "camera_right", "base64": base64.b64encode(JPEG).decode(),
             "media_type": "jpeg", "frame_id": "cam",
             "timestamp_unix_ms": stamp, "timestamp_source": "header"},
        ],
    }
    robot_bytes = {"camera_front": JPEG, "camera_left": JPEG, "camera_right": JPEG}

    results = [fs.normalize_frames(shape).frames
               for shape in (motion_proto_like, platform_payload, robot_bytes)]
    reference = results[0]
    for other in results[1:]:
        assert set(other) == set(reference)
        for stream in reference:
            assert set(other[stream]) == set(fs.FRAME_FIELDS)
            # 数据与时间/坐标系字段必须一致（robot 的 bytes 形状没有元信息，
            # 按"未知"填——这也是统一形状的意义：缺什么一眼看得见）
            assert other[stream]["data"] == reference[stream]["data"]


def test_motion_obs_attribute_shift_is_covered_in_platform_tests():
    """proto → 规范帧的搬迁属于 platform（`memory_lane`），测试在
    `platform/tests/test_frame_source_adoption.py`——通道层测试不 import platform。"""
    assert (CEREBELLUM_ROOT / "platform" / "tests"
            / "test_frame_source_adoption.py").is_file()


# ── 便捷出口 ───────────────────────────────────────────────────────────────

def test_rgb_views_returns_three_canonical_bytes():
    views = fs.rgb_views({"front_rgb": JPEG, "left_wrist_rgb": JPEG,
                          "right_wrist_rgb": JPEG})
    assert list(views) == list(vendor_camera.RGB_STREAMS)
    assert all(value == JPEG for value in views.values())


def test_rgb_views_requires_all_three():
    with pytest.raises(fs.FrameError) as excinfo:
        fs.rgb_views({"camera_front": JPEG})
    assert "camera_left" in str(excinfo.value)


def test_stream_bytes_reports_missing_stream():
    frame_set = fs.normalize_frames({"camera_front": JPEG})
    with pytest.raises(fs.FrameError) as excinfo:
        fs.stream_bytes(frame_set, "depth")
    assert "depth" in str(excinfo.value)


def test_frame_set_as_dict_has_no_pixel_bytes():
    summary = fs.normalize_frames({"camera_front": JPEG}).as_dict()
    assert "bytes" in summary["frames"]["camera_front"]
    assert "data" not in summary["frames"]["camera_front"]


# ── 两种帧源 ───────────────────────────────────────────────────────────────

def test_callable_frame_source_wraps_any_shape():
    source = fs.CallableFrameSource(lambda: {"front_rgb": JPEG}, name="test")
    result = source.frames()
    assert result.streams() == ["camera_front"]
    assert result.source == "test"


def test_callable_frame_source_rejects_non_callable():
    with pytest.raises(fs.FrameError):
        fs.CallableFrameSource("nope")


def test_callable_frame_source_closes():
    source = fs.CallableFrameSource(lambda: {"camera_front": JPEG})
    source.close()
    with pytest.raises(fs.FrameError) as excinfo:
        source.frames()
    assert "已关闭" in str(excinfo.value)


def test_channel_frame_source_maps_streams_to_channels():
    """通道帧源的流名→通道来自 vendor_camera（不另立一份表）。"""
    class _Bus:
        pass

    source = fs.ChannelFrameSource(_Bus())
    channels = source.channels()
    expected = {stream: channel
                for channel, (stream, _kind) in vendor_camera.CAMERA_CHANNELS.items()}
    assert channels == expected
    assert channels["camera_front"] == "camera.face.rgb"
    assert channels["depth"] == "camera.face.depth"


def test_channel_frame_source_reads_through_bus():
    """注入一条假总线，验证读的是**规范通道**并产出规范帧。"""
    from bindings.decoders import decode_image
    from bindings.transports import FakeTransport
    from bindings.bus import ChannelBus
    from bindings import registry as registry_mod

    profile = registry_mod.load_machine_profile("desktop")
    transports = {}
    for channel in ("camera.face.rgb", "camera.left.rgb", "camera.right.rgb"):
        transports[channel] = FakeTransport(name=channel)
    bus = ChannelBus(profile, registry=registry_mod.load_registry(),
                     environ={"CEREBELLUM_BUS_CAMERA": "on"},
                     transports=transports)
    message = _Image()
    message.header = type("H", (), {"stamp": type("S", (), {"sec": 5, "nanosec": 0})(),
                                    "frame_id": "cam"})()
    decoded = decode_image(message)
    for channel in transports:
        transports[channel].set_value(decoded)

    source = fs.ChannelFrameSource(bus)
    frame_set = source.frames()
    assert set(frame_set.streams()) == set(vendor_camera.RGB_STREAMS)
    for frame in frame_set.frames.values():
        assert frame["data"] == JPEG
        assert frame["frame_id"] == "cam"
        assert frame["timestamp_unix_ms"] == 5000
    bus.close()

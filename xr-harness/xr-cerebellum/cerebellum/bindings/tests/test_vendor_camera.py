"""bindings/vendor_camera.py 契约测试（M2 2026-09-17：相机族进通道层）。

相机是"一套相机三个键名"的重灾区，所以本文件钉三件事：

1. **话题只有一处**：解析出来的 4 条话题必须逐字等于迁移前写死在
   `motion/camera_hub.py` 里的那 4 条（物证：话题搬家没改行为）；
2. **流名只有一套**：`canonical_stream()` 把历史键名（`front_rgb` /
   `left_wrist_rgb` / `right_wrist_rgb` / `front`…）归一到 `camera_front` 等规范名，
   未知名字原样返回（边界上不许把陌生名字静默吞掉）；
3. **纪律门会响**：kind 不符 / 缺 topic / 声明的 video 能力没人订相机，都要报错。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings import vendor_camera  # noqa: E402

# 迁移前 motion/camera_hub.py `DEFAULT_CAMERA_TOPICS` 的**原件**（只读对照）。
MIGRATION_BASELINE_TOPICS = {
    "camera_front": "/camera_head_front/color/image_raw/compressed",
    "camera_left": "/camera1/usb_cam1/image_raw/image_compressed",
    "camera_right": "/camera3/usb_cam3/image_raw/image_compressed",
    "depth": "/camera_head_front/depth/image_raw/compressedDepth",
}

# 迁移前 robot/src/cerebellum_robot/ros2_views.py 的三路（应与上面 RGB 三路一致）。
MIGRATION_BASELINE_VLA_TOPICS = {
    "camera_front": "/camera_head_front/color/image_raw/compressed",
    "camera_left": "/camera1/usb_cam1/image_raw/image_compressed",
    "camera_right": "/camera3/usb_cam3/image_raw/image_compressed",
}


def _desktop_profile() -> dict:
    return registry_mod.load_machine_profile("desktop")


# ── 话题搬家没改行为 ───────────────────────────────────────────────────────

def test_camera_topics_match_migration_baseline():
    topics = vendor_camera.camera_topics(_desktop_profile())
    assert topics == MIGRATION_BASELINE_TOPICS


def test_vla_topics_exclude_depth_and_match_baseline():
    topics = vendor_camera.camera_topics(_desktop_profile(), include_depth=False)
    assert topics == MIGRATION_BASELINE_VLA_TOPICS


def test_motion_camera_hub_constants_come_from_bindings():
    """`motion/camera_hub.py` 的常量必须就是通道层解析出来的那份（不是副本）。"""
    sys.path.insert(0, str(CEREBELLUM_ROOT / "motion"))
    import camera_hub  # noqa: PLC0415

    assert camera_hub.DEFAULT_CAMERA_TOPICS == MIGRATION_BASELINE_TOPICS
    assert tuple(camera_hub.CAMERA_STREAMS) == vendor_camera.CANONICAL_STREAMS
    assert tuple(camera_hub.RGB_STREAMS) == vendor_camera.RGB_STREAMS


def test_vla_provider_default_topics_come_from_bindings():
    sys.path.insert(0, str(CEREBELLUM_ROOT / "robot" / "src"))
    from cerebellum_robot import ros2_views  # noqa: PLC0415

    assert ros2_views.DEFAULT_CAMERA_TOPICS == MIGRATION_BASELINE_VLA_TOPICS


def test_camera_source_files_contain_no_vendor_literals():
    """源码级不变量：这两个文件里不许再出现厂商话题字面量。"""
    for relative in ("motion/camera_hub.py",
                     "robot/src/cerebellum_robot/ros2_views.py"):
        text = (CEREBELLUM_ROOT / relative).read_text(encoding="utf-8")
        for literal in MIGRATION_BASELINE_TOPICS.values():
            assert literal not in text, f"{relative} 仍带厂商字面量 {literal}"


# ── 流名归一 ───────────────────────────────────────────────────────────────

def test_canonical_stream_maps_legacy_brain_ids():
    assert vendor_camera.canonical_stream("front_rgb") == "camera_front"
    assert vendor_camera.canonical_stream("left_wrist_rgb") == "camera_left"
    assert vendor_camera.canonical_stream("right_wrist_rgb") == "camera_right"


def test_canonical_stream_maps_short_media_names():
    assert vendor_camera.canonical_stream("front") == "camera_front"
    assert vendor_camera.canonical_stream("left") == "camera_left"
    assert vendor_camera.canonical_stream("right") == "camera_right"


def test_canonical_stream_is_idempotent_for_canonical_names():
    for stream in vendor_camera.CANONICAL_STREAMS:
        assert vendor_camera.canonical_stream(stream) == stream
    for channel in vendor_camera.CAMERA_CHANNELS:
        assert vendor_camera.canonical_stream(channel) == channel


def test_canonical_stream_passes_unknown_names_through():
    assert vendor_camera.canonical_stream("somethird_cam") == "somethird_cam"
    assert vendor_camera.canonical_stream("") == ""
    assert vendor_camera.canonical_stream(None) == ""


def test_is_rgb_stream_accepts_aliases_but_not_depth():
    assert vendor_camera.is_rgb_stream("front_rgb") is True
    assert vendor_camera.is_rgb_stream("camera_front") is True
    assert vendor_camera.is_rgb_stream("depth") is False
    assert vendor_camera.is_rgb_stream("camera.face.depth") is False


# ── 映射表 ─────────────────────────────────────────────────────────────────

def test_camera_channels_cover_four_streams():
    assert vendor_camera.camera_channel_names() == [
        "camera.face.depth", "camera.face.rgb", "camera.left.rgb", "camera.right.rgb",
    ]
    streams = vendor_camera.camera_stream_keys()
    assert streams["camera_front"] == "camera.face.rgb"
    assert streams["depth"] == "camera.face.depth"


def test_camera_stream_keys_are_one_to_one():
    mapping = vendor_camera.camera_stream_keys()
    assert len(set(mapping.values())) == len(mapping)
    assert set(mapping) == set(vendor_camera.CANONICAL_STREAMS)


def test_camera_table_carries_channel_metadata():
    table = vendor_camera.camera_table(_desktop_profile())
    front = table["camera_front"]
    assert front["channel"] == "camera.face.rgb"
    assert front["kind"] == "video.rgb"
    assert front["direction"] == "in"
    assert front["rate_hz"] == 30
    assert front["owner"] == "vendor"
    assert front["topic"].startswith("/")


# ── 纪律门 ─────────────────────────────────────────────────────────────────

def test_kind_mismatch_is_rejected():
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    registry["channels"]["camera.left.rgb"]["kind"] = "video.depth"
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_camera.camera_table(profile, registry=registry)
    assert "kind" in str(excinfo.value)


def test_service_form_on_readable_channel_is_rejected():
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings["camera.left.rgb"] = {"owner": "vendor", "service": "/camera/left"}
    profile["bindings_channels"] = bindings
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_camera.validate_camera_bindings(profile, table, {})
    # 相机是 in（我们读）通道：只接受 topic（订阅）/ url（轮询）/ internal；
    # 裸 service（一次请求一次应答）明确拒绝，并给出替代写法。
    message = str(excinfo.value)
    assert "不接受 service" in message
    assert "url（轮询）" in message


def test_declared_video_capability_without_camera_binding_is_rejected():
    """声明了 video 能力却没绑相机 ⇒ 报错（"声明了能力却没人订相机"）。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings.pop("camera.right.rgb")
    profile["bindings_channels"] = bindings
    profile["planned"] = [name for name in profile.get("planned") or []
                          if name != "camera.right.rgb"]
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_camera.validate_camera_bindings(profile, table, {})
    assert "camera.right.rgb" in str(excinfo.value)


def test_planned_camera_channel_is_allowed():
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings.pop("camera.right.rgb")
    profile["bindings_channels"] = bindings
    profile["planned"] = [*(profile.get("planned") or []), "camera.right.rgb"]
    table = registry_mod.resolve_channels(profile, registry)
    vendor_camera.validate_camera_bindings(profile, table, {})  # 不抛即通过


def test_channel_referenced_by_two_streams_is_rejected():
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    table = registry_mod.resolve_channels(profile, registry)
    resolved = {
        "camera_front": {"channel": "camera.face.rgb", "topic": "/a"},
        "depth": {"channel": "camera.face.rgb", "topic": "/a"},
    }
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_camera.validate_camera_bindings(profile, table, resolved)
    assert "camera.face.rgb" in str(excinfo.value)


def test_machine_without_cameras_yields_empty_table():
    """mock 机器没有相机 ⇒ 空表、不报错（它没声明 video 能力）。"""
    profile = registry_mod.load_machine_profile("mock")
    assert vendor_camera.camera_table(profile) == {}
    assert vendor_camera.camera_topics(profile) == {}


# ── 与总线/解码器的衔接 ────────────────────────────────────────────────────

def test_camera_channels_are_in_camera_family_and_have_image_decoder():
    from bindings import bus as bus_mod
    from bindings import decoders

    for channel in vendor_camera.CAMERA_CHANNELS:
        assert bus_mod.family_of(channel) == "camera"
    assert decoders.decoder_for("video.rgb") is decoders.decode_image
    assert decoders.decoder_for("video.depth") is decoders.decode_image

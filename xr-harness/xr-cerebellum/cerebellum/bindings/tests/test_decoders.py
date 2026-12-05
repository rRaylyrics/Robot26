"""bindings/decoders.py 契约测试（M1 第四片：值规范化）。

这一层是"厂商消息格式不进全仓"的关键闸门：**消费方只认规范字段名**。所以本文件
逐条钉死每个 kind 的规范形状，并加一条"规范 ↔ 解码器"的一致性测试——`system0_registry.yaml`
的 `schema.fields` 与 `decoders.CANONICAL_FIELDS` 必须逐字相同，改了一边另一边会红。

另外钉两条容易踩的语义：
- **缺字段用 NaN，不删键**（键集合必须稳定，`value_equal()` 靠它判"多给/少给字段"）；
- **NaN ≠ 0**：厂商用 NaN 表示"该轴无数据"，而 0 是合法位姿/合法全闭夹爪。
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import decoders  # noqa: E402
from bindings import registry as registry_mod  # noqa: E402


# ── 假 wire 消息（鸭子类型：只要求属性，不 import rclpy）────────────────────

class _Vec:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class _Stamp:
    def __init__(self, sec=1, nanosec=500_000_000):
        self.sec = sec
        self.nanosec = nanosec


class _Header:
    def __init__(self, frame_id="world", stamp=None):
        self.frame_id = frame_id
        self.stamp = stamp if stamp is not None else _Stamp()


def _pose_stamped(x=1.0, y=2.0, z=3.0):
    return _Vec(
        header=_Header(),
        pose=_Vec(position=_Vec(x=x, y=y, z=z),
                  orientation=_Vec(x=0.0, y=0.0, z=0.0, w=1.0)),
    )


def _wrench_stamped():
    return _Vec(
        header=_Header(),
        wrench=_Vec(force=_Vec(x=1.0, y=2.0, z=3.0),
                    torque=_Vec(x=4.0, y=5.0, z=6.0)),
    )


def _joint_state(position=(1.0, 2.0), velocity=(0.1, 0.2), effort=(0.5, 0.6)):
    return _Vec(position=list(position), velocity=list(velocity), effort=list(effort))


# ── 规范 ↔ 解码器一致性 ────────────────────────────────────────────────────

def test_canonical_fields_match_registry_schema():
    """规范里的 schema.fields 与解码器的规范形状必须逐字相同（改一边就红）。"""
    registry = registry_mod.load_registry()
    channels = registry["channels"]
    checked = 0
    for name, spec in channels.items():
        schema = spec.get("schema") or {}
        fields = schema.get("fields")
        if not fields or not all(isinstance(f, str) for f in fields):
            continue
        kind = str(spec.get("kind") or "")
        expected = decoders.canonical_fields(kind)
        if not expected:
            continue
        assert tuple(fields) == tuple(expected), (
            f"{name}（kind={kind}）规范 schema.fields={fields} 与解码器 "
            f"{list(expected)} 不一致")
        checked += 1
    assert checked >= 4, f"应至少覆盖 pose/joints/wrench（实际 {checked} 条）"


def test_effort_semantics_is_current_where_declared():
    """规范说 effort=电流，解码器就必须把 effort 映射到 cur（不是原样叫 effort）。"""
    registry = registry_mod.load_registry()
    joints = [name for name, spec in registry["channels"].items()
              if isinstance(spec, dict) and spec.get("kind") == "joints"]
    assert joints, "规范里应有 joints 通道"
    for name in joints:
        schema = registry["channels"][name].get("schema") or {}
        assert schema.get("effort_semantics") == "current", name


# ── pose ───────────────────────────────────────────────────────────────────

def test_decode_pose_flattens_position_and_orientation():
    value = decoders.decode_pose(_pose_stamped(x=0.1, y=0.2, z=0.3))
    assert value == {"x": 0.1, "y": 0.2, "z": 0.3,
                     "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0}


def test_decode_pose_accepts_bare_pose_without_header():
    value = decoders.decode_pose(_Vec(
        position=_Vec(x=1.0, y=2.0, z=3.0),
        orientation=_Vec(x=0.0, y=0.0, z=0.0, w=1.0)))
    assert value["x"] == 1.0 and value["qw"] == 1.0


def test_decode_pose_missing_axis_is_nan_not_zero():
    """缺轴 = NaN；0 是合法位姿，不能被冒充。"""
    message = _Vec(pose=_Vec(position=_Vec(x=1.0, y=2.0, z=3.0),
                             orientation=_Vec(x=0.0, y=0.0, z=0.0)))  # 没有 w
    value = decoders.decode_pose(message)
    assert set(value) == set(decoders.CANONICAL_FIELDS["pose"])
    assert math.isnan(value["qw"])
    assert value["x"] == 1.0


# ── joints ─────────────────────────────────────────────────────────────────

def test_decode_joints_maps_effort_to_cur():
    value = decoders.decode_joints(_joint_state())
    assert value == {"pos": [1.0, 2.0], "vel": [0.1, 0.2], "cur": [0.5, 0.6]}


def test_decode_joints_without_effort_keeps_empty_cur():
    """上游整段缺 effort ⇒ cur 为空段（与旧 Ros2StateReader 的语义一致）。"""
    message = _Vec(position=[1.0], velocity=[0.0], effort=[])
    assert decoders.decode_joints(message)["cur"] == []


def test_decode_joints_without_velocity_is_empty_not_error():
    message = _Vec(position=[1.0, 2.0], velocity=[], effort=[0.1])
    value = decoders.decode_joints(message)
    assert value["pos"] == [1.0, 2.0] and value["vel"] == []


def test_decoder_for_joints_is_callable_without_extra_args():
    decoder = decoders.decoder_for("joints")
    assert decoder is not None
    assert decoder(_joint_state())["cur"] == [0.5, 0.6]


# ── wrench ─────────────────────────────────────────────────────────────────

def test_decode_wrench_flattens_force_and_torque():
    value = decoders.decode_wrench(_wrench_stamped())
    assert value == {"fx": 1.0, "fy": 2.0, "fz": 3.0,
                     "tx": 4.0, "ty": 5.0, "tz": 6.0}


def test_decode_wrench_accepts_bare_wrench():
    value = decoders.decode_wrench(_Vec(
        force=_Vec(x=1.0, y=0.0, z=0.0), torque=_Vec(x=0.0, y=0.0, z=0.0)))
    assert value["fx"] == 1.0


# ── 标量（夹爪开合 / 扳机）─────────────────────────────────────────────────

def test_decode_scalar_takes_first_position():
    assert decoders.decode_scalar(_joint_state(position=(1.53,), velocity=(), effort=())) == 1.53


def test_decode_scalar_reads_float64_data():
    assert decoders.decode_scalar(_Vec(data=0.25)) == 0.25


def test_decode_scalar_missing_is_nan_not_zero():
    """夹爪 0 是"全闭"这个合法状态，缺数据必须是 NaN。"""
    value = decoders.decode_scalar(_Vec(position=[]))
    assert math.isnan(value)


def test_decode_scalar_non_numeric_position_is_nan():
    assert math.isnan(decoders.decode_scalar(_Vec(position=["bad"])))


# ── 手柄 ───────────────────────────────────────────────────────────────────

def test_decode_joystick_uses_registry_field_list():
    registry = registry_mod.load_registry()
    fields = registry["channels"]["input.joystick.left"].get("fields")
    message = _Vec(joy_button=1, sw1=0, sw2=1, sw3=0, sw4=0, joystick_x=0.5)
    value = decoders.decode_joystick(message, fields=fields)
    assert list(value) == list(fields)
    assert value["joy_button"] == 1.0 and value["joystick_x"] == 0.5


def test_decode_joystick_missing_key_is_nan():
    value = decoders.decode_joystick(_Vec(joy_button=1))
    assert math.isnan(value["joystick_x"])


# ── 图像 ───────────────────────────────────────────────────────────────────

def test_decode_image_keeps_bytes_and_metadata():
    message = _Vec(data=b"\x89PNG", format="png", header=_Header(frame_id="camera_front"))
    value = decoders.decode_image(message)
    assert value["data"] == b"\x89PNG"
    assert value["format"] == "png"
    assert value["frame_id"] == "camera_front"
    assert value["timestamp_unix_ms"] == 1500


def test_decode_image_encoding_fallback():
    message = _Vec(data=b"x", encoding="16UC1", header=_Header())
    assert decoders.decode_image(message)["format"] == "16UC1"


# ── 分发 ───────────────────────────────────────────────────────────────────

def test_decoder_for_unknown_kind_returns_none():
    assert decoders.decoder_for("no-such-kind") is None
    assert decoders.decoder_for("") is None


def test_decode_message_passthrough_for_unknown_kind():
    """没有解码器时**原样返回**（调用方自行判断），不伪造规范形状。"""
    message = _Vec(anything=1)
    assert decoders.decode_message(message, "no-such-kind") is message


def test_canonical_fields_unknown_kind_is_empty():
    assert decoders.canonical_fields("nope") == ()

"""XR Harness 通道层（bindings）——**值规范化**（wire message → 规范通道值）。

## 为什么需要这一层

厂商每条通道的"线上形状"都不一样：位姿是 `PoseStamped` 的嵌套
`pose.position.x`，力是 `WrenchStamped` 的 `wrench.force.x`，关节/夹爪都是
`JointState` 但一个要 position/velocity/effort、一个只要 position[0]。如果让每个
消费方各自去认这些嵌套结构，那就等于**把厂商消息格式泄漏进全仓**——正是本迁移要
消灭的东西。

所以：`system0_registry.yaml` 的 `schema.fields` 就是**规范形状**（唯一事实），
本模块负责把它翻译成厂商 wire 消息上的取值路径。消费方只会看到：

```
pose           -> {"x","y","z","qx","qy","qz","qw"}
joints         -> {"pos": [...], "vel": [...], "cur": [...]}
wrench         -> {"fx","fy","fz","tx","ty","tz"}
gripper_opening-> float
trigger_value  -> float
joystick       -> {"joy_button","sw1","sw2","sw3","sw4","joystick_x"}
video.rgb/depth-> {"data": bytes, "format":..., "frame_id":..., "timestamp_unix_ms":...}
```

**缺字段用 NaN 顶位，不删键**：通道值的键集合必须稳定（`value_equal()` 靠它判
"多给/少给字段"），而 NaN 在本项目里是有语义的——厂商用 NaN 表示"该轴无数据"
（`docs/BINDINGS_MIGRATION.md` 的比对纪律）。

纪律：本模块**不** import motion/platform/robot；只依赖标准库与厂商 wire 消息对象
（鸭子类型：只要有属性即可，不需要 import 具体消息类）。
"""

from __future__ import annotations

import math
from typing import Any, Callable, Mapping, Sequence

__all__ = [
    "DecodeError",
    "canonical_fields",
    "decoder_for",
    "decode_pose",
    "decode_joints",
    "decode_wrench",
    "decode_scalar",
    "decode_joystick",
    "decode_image",
    "decode_message",
]

# 规范形状的字段表（与 system0_registry.yaml 的 schema.fields 一一对应）。
# 放在这里当"可执行副本"，并由测试与规范逐字比对——规范改了而这里没改会红。
CANONICAL_FIELDS: dict[str, tuple[str, ...]] = {
    "pose": ("x", "y", "z", "qx", "qy", "qz", "qw"),
    "joints": ("pos", "vel", "cur"),
    "wrench": ("fx", "fy", "fz", "tx", "ty", "tz"),
    "joystick": ("joy_button", "sw1", "sw2", "sw3", "sw4", "joystick_x"),
}

_MISSING = float("nan")


class DecodeError(ValueError):
    """wire 消息与声明的 kind/type 对不上（不是"没数据"，是配置/实现错）。"""


def canonical_fields(kind: str) -> tuple[str, ...]:
    return CANONICAL_FIELDS.get(str(kind), ())


def _get(obj: Any, *path: str, default: Any = None) -> Any:
    """按属性路径取值；任一环缺失返回 default（不抛，留给调用方决定语义）。"""
    current = obj
    for name in path:
        if current is None:
            return default
        current = getattr(current, name, None)
    return default if current is None else current


def _float(value: Any, default: float = _MISSING) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else result


def _floats(values: Any) -> list[float]:
    if values is None:
        return []
    try:
        return [float(value) for value in values]
    except (TypeError, ValueError):
        return []


# ── 各族规范化 ──────────────────────────────────────────────────────────────

def decode_pose(message: Any) -> dict[str, float]:
    """`PoseStamped`/`Pose` → 规范七个自由度。缺轴用 NaN（不是 0——0 是合法位姿）。"""
    pose = _get(message, "pose", default=message)
    position = _get(pose, "position")
    orientation = _get(pose, "orientation")
    return {
        "x": _float(_get(position, "x")),
        "y": _float(_get(position, "y")),
        "z": _float(_get(position, "z")),
        "qx": _float(_get(orientation, "x")),
        "qy": _float(_get(orientation, "y")),
        "qz": _float(_get(orientation, "z")),
        "qw": _float(_get(orientation, "w")),
    }


def decode_joints(message: Any,
                  *, effort_semantics: str = "current") -> dict[str, list[float]]:
    """`JointState` → `{pos, vel, cur}`。

    `effort_semantics: current`（规范里写明）——厂商把关节**电流**放在
    `effort` 字段里；这里只是换名，不做量纲换算（换算属于消费方/标定）。
    `effort` 缺失时 `cur` 为空列表（旧 `Ros2StateReader` 也是这个语义：
    "上游整段缺省就保持空段"）。
    """
    effort = _floats(getattr(message, "effort", None))
    return {
        "pos": _floats(getattr(message, "position", None)),
        "vel": _floats(getattr(message, "velocity", None)),
        "cur": effort if str(effort_semantics) == "current" else [],
    }


def decode_wrench(message: Any) -> dict[str, float]:
    """`WrenchStamped`/`Wrench` → 六个分量。"""
    wrench = _get(message, "wrench", default=message)
    force = _get(wrench, "force")
    torque = _get(wrench, "torque")
    return {
        "fx": _float(_get(force, "x")),
        "fy": _float(_get(force, "y")),
        "fz": _float(_get(force, "z")),
        "tx": _float(_get(torque, "x")),
        "ty": _float(_get(torque, "y")),
        "tz": _float(_get(torque, "z")),
    }


def decode_scalar(message: Any) -> float:
    """`JointState.position[0]` / `Float64.data` → 单个浮点（夹爪开合、扳机）。

    取不到就是 NaN —— "没有数据"必须与"数据是 0"区分开：夹爪 0 是合法的全闭。
    """
    position = getattr(message, "position", None)
    if position:
        try:
            return float(position[0])
        except (TypeError, ValueError):
            return _MISSING
    data = getattr(message, "data", None)
    if isinstance(data, (int, float)):
        return float(data)
    return _MISSING


def decode_joystick(message: Any, *, fields: Sequence[str] | None = None) -> dict[str, Any]:
    """厂商手柄消息 → `{joy_button, sw1..sw4, joystick_x}`（字段表来自规范）。"""
    names = tuple(fields) if fields else CANONICAL_FIELDS["joystick"]
    result: dict[str, Any] = {}
    for name in names:
        value = getattr(message, name, None)
        if value is None:
            result[name] = _MISSING
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            result[name] = float(value)
        else:
            result[name] = value
    return result


def decode_image(message: Any) -> dict[str, Any]:
    """图像消息 → 规范帧字段（`{data, format, frame_id, timestamp_unix_ms}`）。

    字段名与 motion proto / platform 观测载荷保持一致——**统一叫
    `timestamp_unix_ms`**（此前这里叫 `stamp_ms`，会导致同一种东西三个名字）。

    `data` 一律转成 `bytes`：rclpy 把 `uint8[]` 字段给成 `array.array('B')`
    （真机首次联调实测，2026-09-17），也见过 `memoryview`。通道层对下游的承诺是
    "字节"，不该让每个消费方自己去认这三种形态。
    """
    data = getattr(message, "data", None)
    if data is not None and not isinstance(data, bytes):
        try:                                  # memoryview / array.array('B') / buffer
            data = bytes(memoryview(data))
        except TypeError:
            data = bytes(data)
    frame_id = str(_get(message, "header", "frame_id", default="") or "")
    stamp = _get(message, "header", "stamp")
    timestamp_unix_ms = 0
    if stamp is not None:
        timestamp_unix_ms = int(getattr(stamp, "sec", 0) or 0) * 1000 + \
            int(getattr(stamp, "nanosec", 0) or 0) // 1_000_000
    fmt = str(getattr(message, "format", "") or _get(message, "encoding", default="") or "")
    return {"data": data, "format": fmt, "frame_id": frame_id,
            "timestamp_unix_ms": timestamp_unix_ms}


# kind → 解码器（缺 schema.fields 的 kind 也能解，只是不做字段名映射）
_KIND_DECODERS: dict[str, Callable[..., Any]] = {
    "pose": decode_pose,
    "pose_cmd": decode_pose,
    "joints": decode_joints,
    "wrench": decode_wrench,
    "gripper_opening": decode_scalar,
    "gripper_cmd": decode_scalar,
    "trigger_value": decode_scalar,
    "joystick": decode_joystick,
    "video.rgb": decode_image,
    "video.depth": decode_image,
}


def decoder_for(kind: str, wire_type: str | None = None) -> Callable[..., Any] | None:
    """按规范 kind 选解码器（`wire_type` 目前只用于报错信息与未来细分）。

    找不到对应解码器时返回 `None`——调用方（传输层）会退回"原样透传"，并在
    读数里如实标记（`source`/日志），**不**伪造规范形状。
    """
    decoder = _KIND_DECODERS.get(str(kind or ""))
    if decoder is None:
        return None
    if decoder is decode_joints:
        # 规范里的 effort_semantics 决定 cur 的来源；缺省 current（见 registry）
        def joints(message: Any) -> dict[str, list[float]]:
            return decode_joints(message, effort_semantics="current")
        return joints
    return decoder


def decode_message(message: Any, kind: str,
                   *, wire_type: str | None = None,
                   fields: Sequence[str] | None = None) -> Any:
    """便捷入口（测试与诊断用）：无解码器时原样返回消息。"""
    if str(kind) == "joystick" and fields:
        return decode_joystick(message, fields=fields)
    decoder = decoder_for(kind, wire_type)
    if decoder is None:
        return message
    return decoder(message)

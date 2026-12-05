"""XR Harness 通道层（bindings）——**帧源**：一套帧字段、一个取帧口。

## 为什么有这一层

相机在系统里原有四条链，各写各的载荷：

| 位置 | 载荷形状 |
|---|---|
| motion `camera_hub` → proto | `camera_front.data` + `timestamp_unix_ms` + `timestamp_source` + `frame_id` |
| platform 观测缓存 | `images[{stream_id, base64, byte_length, frame_id, timestamp_unix_ms}]` |
| watcher `grab_snapshot` | `front/left/right` + `{front,left,right}_ts_unix_ms` + `_ts_source` + `_frame_id` |
| robot `ros2_views` | `{key: bytes}`（只剩字节，时间戳/坐标系全丢） |

同一张图在四个地方叫四个名字、带四组字段 ⇒ 加一路相机要改四处，换一台机器要
对四遍。本模块把**帧字段**与**取帧口**定成一套：

```
规范帧（FrameSet.frames[stream]）：
  data                bytes      编码后的图（JPEG/PNG/compressedDepth，原样过桥）
  format              str        编码名（"jpeg" / "16UC1" …）
  frame_id            str        ROS 坐标系名（诊断用，非逐帧唯一）
  timestamp_unix_ms   int        帧产生时刻（头戳）；0 = 未知
  timestamp_source    str        header / fallback / ""（未知）
流名（stream）：camera_front / camera_left / camera_right / depth
```

历史键名（`front_rgb` / `front` / proto 字段名）由 `canonical_stream()` 在**入口**
归一——调用方不用先统一，`normalize_frames()` 接任何一套。

## 两种帧源

- `CallableFrameSource(fn)`：把"任意能给出帧集合的可调用对象"包成规范帧源。
  **这是生产首选**——motion 的 `camera_hub` 是全系统**唯一**的 ROS2 相机订阅点，
  其余进程（platform / watcher / robot 工具集）都是它的客户端，包一层即可。
- `ChannelFrameSource(bus)`：直接走通道层总线读 `camera.*.rgb`（受
  `CEREBELLUM_BUS_CAMERA` 族开关控制，缺省 off）。给"与 ROS2 同进程、但要按通道
  取帧"的场景用；**不是**默认推荐——多一个订阅点就多一份 DDS 开销。

纪律：本模块**不** import motion/platform/robot。它只依赖 `bindings` 内部的
`vendor_camera`（流名/话题）与 `decoders`（单帧规范化）。
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from . import decoders
from .vendor_camera import (
    CAMERA_CHANNELS,
    CANONICAL_STREAMS,
    DEPTH_STREAM,
    RGB_STREAMS,
    canonical_stream,
)

__all__ = [
    "FRAME_FIELDS",
    "FrameError",
    "FrameSet",
    "FrameSource",
    "CallableFrameSource",
    "ChannelFrameSource",
    "normalize_frame",
    "normalize_frames",
    "rgb_views",
    "stream_bytes",
]

# 规范帧字段（唯一一套；`normalize_frame()` 的输出键集合就是它）。
FRAME_FIELDS: tuple[str, ...] = (
    "data", "format", "frame_id", "timestamp_unix_ms", "timestamp_source",
)

# 兼容字段名：同样的东西在历史载荷里的别名（只在这里认，不往外传）。
_DATA_KEYS = ("data", "base64", "image", "jpeg", "bytes")
_STAMP_KEYS = ("timestamp_unix_ms", "stamp_ms", "ts_unix_ms", "timestamp_ms")
_FORMAT_KEYS = ("format", "media_type", "mime_type", "encoding")


class FrameError(RuntimeError):
    """帧集合不可用（缺流 / 数据为空 / 形状不认识）。"""


@dataclass
class FrameSet:
    """一次取帧的结果：规范帧 + 整包元信息。"""

    frames: dict[str, dict] = field(default_factory=dict)
    captured_at_unix_ms: int = 0
    timestamp_source: str = "header"
    source: str = ""

    def streams(self) -> list[str]:
        return sorted(self.frames)

    def rgb(self) -> dict[str, dict]:
        return {name: self.frames[name] for name in RGB_STREAMS if name in self.frames}

    def bytes_of(self, stream: str) -> bytes:
        """某个流的编码字节；缺失即抛（**不**返回空 bytes——空图是合法输入）。"""
        key = canonical_stream(stream)
        frame = self.frames.get(key)
        if frame is None:
            raise FrameError(f"帧集合缺少 {key}（现有：{', '.join(self.streams()) or '无'}）")
        return bytes(frame["data"])

    def missing_rgb(self) -> list[str]:
        return [name for name in RGB_STREAMS if name not in self.frames]

    def require_rgb(self) -> "FrameSet":
        missing = self.missing_rgb()
        if missing:
            raise FrameError("帧集合缺少三路 RGB: " + ", ".join(missing))
        return self

    def as_dict(self) -> dict:
        """给日志/自检用的摘要（**不含**像素字节）。"""
        return {
            "source": self.source,
            "captured_at_unix_ms": self.captured_at_unix_ms,
            "timestamp_source": self.timestamp_source,
            "frames": {
                name: {
                    "format": frame["format"],
                    "frame_id": frame["frame_id"],
                    "timestamp_unix_ms": frame["timestamp_unix_ms"],
                    "timestamp_source": frame["timestamp_source"],
                    "bytes": len(frame["data"]),
                }
                for name, frame in sorted(self.frames.items())
            },
        }


class FrameSource(Protocol):
    def frames(self, timeout_s: float = 0.0) -> FrameSet: ...

    def close(self) -> None: ...


def _decode_data(value: Any, *, stream: str) -> bytes:
    if value is None:
        return b""
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise FrameError(f"{stream} 的 base64 数据无法解码: {exc}") from exc
    raise FrameError(
        f"{stream} 的帧数据形状不认识（{type(value).__name__}）："
        f"需要 bytes / base64 字符串")


def _first(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def normalize_frame(value: Any, *, stream: str = "",
                    timestamp_source: str = "") -> dict:
    """任何"一帧" → 规范帧（键集合 == `FRAME_FIELDS`）。

    接受：bytes / base64 字符串 / 带 `data|base64|image` 的映射 /
    带 `stamp_ms` 的映射（历史名）。缺的字段按"未知"填（`""` / `0`），
    **不删键**——键集合稳定，消费方才不用到处 `getattr`。
    """
    name = canonical_stream(stream) if stream else str(stream)
    if isinstance(value, (bytes, bytearray, memoryview, str)):
        return {
            "data": _decode_data(value, stream=name or "frame"),
            "format": "",
            "frame_id": "",
            "timestamp_unix_ms": 0,
            "timestamp_source": timestamp_source,
        }
    if not isinstance(value, Mapping):
        raise FrameError(
            f"{name or 'frame'} 的帧形状不认识（{type(value).__name__}）："
            f"需要 bytes / base64 / 映射")
    frame = {
        "data": _decode_data(_first(value, _DATA_KEYS), stream=name or "frame"),
        "format": str(_first(value, _FORMAT_KEYS) or ""),
        "frame_id": str(value.get("frame_id") or ""),
        "timestamp_unix_ms": int(_first(value, _STAMP_KEYS) or 0),
        "timestamp_source": str(
            value.get("timestamp_source") or timestamp_source or ""),
    }
    return frame


def normalize_frames(source: Any, *, captured_at_unix_ms: int | None = None,
                     timestamp_source: str = "", name: str = "") -> FrameSet:
    """把任意帧集合 → `FrameSet`（流名一律归一到规范名）。

    接受的输入形状（覆盖现有四条链）：
      - `{stream: bytes}` / `{stream: {data|base64, ...}}`（robot、通道层）
      - `{"rgb": {stream: ...}, ...}`（robot toolset 的观测字典）
      - `{"images": [{stream_id, base64, ...}]}`（platform 观测载荷）
      - `{"views": {stream: ...}}`
    未知流名**原样保留**（不静默丢弃也不改名成某一路）。
    """
    if isinstance(source, FrameSet):
        return source
    payload: Mapping[str, Any]
    if isinstance(source, Mapping):
        payload = source
    else:
        raise FrameError(
            f"{name or 'frames'} 需要映射，收到 {type(source).__name__}")

    nested_key = None
    nested = None
    for key in ("images", "views", "rgb", "frames", "cameras"):
        candidate = payload.get(key)
        if candidate is not None:
            nested_key, nested = key, candidate
            break
    if isinstance(nested, list):
        items: list[tuple[str, Any]] = []
        for item in nested:
            if not isinstance(item, Mapping):
                continue
            stream = canonical_stream(
                item.get("stream_id") or item.get("id") or item.get("view") or "")
            if stream:
                items.append((stream, item))
    elif isinstance(nested, Mapping):
        items = [(canonical_stream(key), value) for key, value in nested.items()]
    else:
        items = []

    # 与嵌套容器**同级**的流键也算（robot 工具集的观测就是
    # `{"rgb": {...}, "depth": <bytes>}`——只认嵌套会把 depth 丢掉）。
    seen = {stream for stream, _value in items}
    for key, value in payload.items():
        if key == nested_key or not isinstance(key, str):
            continue
        stream = canonical_stream(key)
        if stream not in CANONICAL_STREAMS or stream in seen:
            continue
        items.append((stream, value))
        seen.add(stream)

    if not items:
        raise FrameError(f"{name or 'frames'} 里没有可识别的帧")

    frames: dict[str, dict] = {}
    for stream, value in items:
        if not stream:
            continue
        frames[stream] = normalize_frame(value, stream=stream,
                                        timestamp_source=timestamp_source)

    captured = captured_at_unix_ms
    if captured is None:
        raw = payload.get("captured_at_unix_ms") or payload.get("timestamp_unix_ms")
        try:
            captured = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            captured = 0
    result = FrameSet(
        frames=frames,
        captured_at_unix_ms=int(captured or 0),
        timestamp_source=str(
            payload.get("timestamp_source") or timestamp_source or "header"),
        source=str(name or payload.get("source") or ""),
    )
    if not frames:
        raise FrameError(f"{name or 'frames'} 里没有可识别的帧")
    return result


def rgb_views(frame_set: Any) -> dict[str, bytes]:
    """`FrameSet`（或任意帧集合）→ **三路 RGB 字节** 的规范映射（VLA 直接吃）。

    键固定是 `camera_front/left/right`，顺序固定 front→left→right；缺路直接抛。
    """
    normalized = normalize_frames(frame_set)
    normalized.require_rgb()
    return {name: bytes(normalized.frames[name]["data"]) for name in RGB_STREAMS}


def stream_bytes(frame_set: Any, stream: str) -> bytes:
    return normalize_frames(frame_set).bytes_of(stream)


class CallableFrameSource:
    """把任意"能给帧集合"的可调用对象包成规范帧源（生产首选）。

    `capture()` 返回的形状由 `normalize_frames()` 认（四条链的都认），因此
    platform / watcher / robot 都能直接把自己现成的取帧函数塞进来，得到同一套帧字段。
    """

    def __init__(self, capture: Callable[[], Any], *, name: str = "callable",
                 timeout_s: float = 5.0):
        if not callable(capture):
            raise FrameError("capture 必须可调用")
        self._capture = capture
        self.name = str(name)
        self.timeout_s = float(timeout_s)
        self._closed = False

    def frames(self, timeout_s: float = 0.0) -> FrameSet:
        if self._closed:
            raise FrameError(f"帧源 {self.name} 已关闭")
        raw = self._capture()
        return normalize_frames(raw, name=self.name)

    def close(self) -> None:
        self._closed = True


class ChannelFrameSource:
    """走通道层总线读 `camera.*.rgb` / `camera.face.depth` 的帧源。

    受族开关 `CEREBELLUM_BUS_CAMERA` 控制（缺省 off ⇒ 读它直接报"族未启用"）。
    给"与 ROS2 同进程、按通道取帧"的场景用：话题、解码器、开关节省全来自通道层。
    """

    def __init__(self, bus=None, *, profile_id: str | None = None,
                 include_depth: bool = False, name: str = "channel"):
        if bus is None:
            from .bus import open_bus  # noqa: PLC0415 - 避免循环 import
            bus = open_bus(profile_id)
            self._owns_bus = True
        else:
            self._owns_bus = False
        self.bus = bus
        self.name = str(name)
        self.include_depth = bool(include_depth)

    def channels(self) -> dict[str, str]:
        """流名 → 规范通道（从 `vendor_camera.CAMERA_CHANNELS` 反查，不另立一份表）。"""
        return {stream: channel for channel, (stream, _kind) in CAMERA_CHANNELS.items()}

    def frames(self, timeout_s: float = 0.0) -> FrameSet:
        wanted = list(RGB_STREAMS) + ([DEPTH_STREAM] if self.include_depth else [])
        channels = self.channels()
        frames: dict[str, dict] = {}
        captured = 0
        for stream in wanted:
            channel = channels.get(stream)
            if channel is None:
                continue
            reading = self.bus.read(channel, timeout_s=timeout_s)
            value = reading.value
            if isinstance(value, Mapping) and "data" in value:
                frame = normalize_frame(value, stream=stream,
                                        timestamp_source="header")
            else:  # 没有解码器时的兜底：按原始消息形状（不该发生）
                frame = normalize_frame(decoders.decode_message(
                    value, "video.rgb"), stream=stream,
                    timestamp_source="header")
            frames[stream] = frame
            captured = max(captured, int(frame["timestamp_unix_ms"]))
        if not frames:
            raise FrameError("通道层没有可读的相机通道（族开关 off 或本机无相机绑定）")
        return FrameSet(frames=frames, captured_at_unix_ms=captured,
                        timestamp_source="header", source=self.name)

    def close(self) -> None:
        if self._owns_bus:
            try:
                self.bus.close()
            except Exception:  # noqa: BLE001 - 关停失败不向上抛
                pass

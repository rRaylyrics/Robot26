"""XR Harness 通道层（bindings）——相机族绑定（规范通道 → 厂商图像话题）。

**本文件解决的具体问题**：厂商相机话题字面量曾在两处各写一遍
（`motion/camera_hub.py` 的 `DEFAULT_CAMERA_TOPICS` 与
`robot/src/cerebellum_robot/ros2_views.py` 的同名常量），而"一套相机三个键名"
（`camera_front` / `front_rgb` / `camera.face`）散落在 platform 的翻译表、grounding
的提示词顺序、WebUI 组件里。相机族进通道层后：

- **话题只有一处**：`machine_profiles/<id>/bindings.yaml`，本模块只做映射；
- **流名只有一套**：`camera_front` / `camera_left` / `camera_right` / `depth`
  （规范 `naming.camera_keys` 就是这么定的）；历史键名只允许出现在本文件的
  `LEGACY_STREAM_ALIASES` 里，由 `canonical_stream()` 在边界上归一。

## 通道 ↔ 流名

| 规范通道 | 流名 | 规范 kind |
|---|---|---|
| `camera.face.rgb` | `camera_front` | `video.rgb` |
| `camera.left.rgb` | `camera_left` | `video.rgb` |
| `camera.right.rgb` | `camera_right` | `video.rgb` |
| `camera.face.depth` | `depth` | `video.depth` |

注意 `face` ↔ `front` 是**同一台相机**的两种叫法：通道语法用实体名（`camera_face`），
流名用方位名（`camera_front`）。这个对应关系必须显式登记，不能靠"看名字猜"。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "CAMERA_CHANNELS",
    "CANONICAL_STREAMS",
    "RGB_STREAMS",
    "DEPTH_STREAM",
    "LEGACY_STREAM_ALIASES",
    "canonical_stream",
    "camera_channel_names",
    "camera_stream_keys",
    "camera_table",
    "camera_topics",
    "is_rgb_stream",
]

# 规范通道 → (流名, 期望 kind)
CAMERA_CHANNELS: dict[str, tuple[str, str]] = {
    "camera.face.rgb": ("camera_front", "video.rgb"),
    "camera.left.rgb": ("camera_left", "video.rgb"),
    "camera.right.rgb": ("camera_right", "video.rgb"),
    "camera.face.depth": ("depth", "video.depth"),
}

CANONICAL_STREAMS: tuple[str, ...] = (
    "camera_front", "camera_left", "camera_right", "depth",
)
RGB_STREAMS: tuple[str, ...] = ("camera_front", "camera_left", "camera_right")
DEPTH_STREAM = "depth"

# 历史键名 → 规范流名。**唯一允许出现旧名的地方**：platform 的观测载荷、grounding
# 提示词、WebUI 组件曾用 `front_rgb`/`left_wrist_rgb`/`right_wrist_rgb`。消费方在
# 边界上调 `canonical_stream()` 归一，内部一律用规范流名。
LEGACY_STREAM_ALIASES: dict[str, str] = {
    "front_rgb": "camera_front",
    "left_wrist_rgb": "camera_left",
    "right_wrist_rgb": "camera_right",
    "front": "camera_front",
    "left": "camera_left",
    "right": "camera_right",
}


def canonical_stream(name: str) -> str:
    """把任意历史/别名键名归一成规范流名；未知名字**原样返回**。

    不抛异常是刻意的：调用点在 HTTP/WebUI 边界上，一个陌生的流名应该被如实带回
    并让上层拒绝，而不是在这里变成 500。未知名字原样返回也便于上层日志显示。
    """
    raw = str(name or "").strip()
    if not raw:
        return raw
    if raw in CAMERA_CHANNELS or raw in CANONICAL_STREAMS:
        return raw
    return LEGACY_STREAM_ALIASES.get(raw, raw)


def is_rgb_stream(name: str) -> bool:
    return canonical_stream(name) in RGB_STREAMS


def camera_channel_names() -> list[str]:
    return sorted(CAMERA_CHANNELS)


def camera_stream_keys() -> dict[str, str]:
    """流名 → 规范通道（反向表；`camera_topics()` 需要的方向）。"""
    return {stream: channel for channel, (stream, _kind) in CAMERA_CHANNELS.items()}


def camera_table(profile_or_id: Any = None, *,
                 registry: Mapping[str, Any] | None = None,
                 strict: bool = True) -> dict[str, dict]:
    """本机相机族通道表：**流名** → {channel, topic, type, kind, rate_hz, owner}。

    只返回本机绑定表里登记过的相机通道。`strict` 会跑 `validate_camera_bindings()`。
    """
    registry = registry if registry is not None else registry_mod.load_registry()
    profile = registry_mod.as_profile(profile_or_id)
    table = registry_mod.resolve_channels(profile, registry)
    result: dict[str, dict] = {}
    for channel, (stream, expected_kind) in CAMERA_CHANNELS.items():
        spec = table.get(channel)
        if spec is None:
            continue
        kind = spec.get("kind")
        if kind is not None and str(kind) != expected_kind:
            raise registry_mod.ProfileError(
                f"相机通道 {channel} 的规范 kind={kind!r} 与通道层登记的 "
                f"{expected_kind!r} 不一致（要么改规范，要么改 vendor_camera 映射）"
            )
        binding = spec.get("binding")
        if binding is None:
            continue
        result[stream] = {
            "channel": channel,
            "topic": str(binding.get("topic") or ""),
            "type": binding.get("type"),
            "kind": kind,
            "rate_hz": spec.get("rate_hz"),
            "direction": spec.get("direction"),
            "owner": binding.get("owner"),
            # 服务形式与地址（M2）：`topic` 只是其中一种；HTTP 网关的相机没有话题。
            "form": registry_mod.binding_form(binding),
            "target": registry_mod.binding_target(binding),
            "binding": binding,
        }
    if strict:
        validate_camera_bindings(profile, table, result)
    return result


def validate_camera_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
    resolved: Mapping[str, Mapping[str, Any]],
) -> None:
    """相机族纪律门：

      1. 图像是高频流，**只能订阅话题**（`owner: vendor` 必须带 `topic`），
         不允许用 `service:`；
      2. 声明的 `video.*` 能力引用到的相机通道，若既没绑定、也没进 planned ⇒
         报错（"声明了 video.front 能力但相机没人订"）；
      3. 流名不得两两指向同一条通道（否则同一台相机会被订两遍）。
    """
    stream_by_channel: dict[str, str] = {}
    for stream, entry in resolved.items():
        channel = str(entry["channel"])
        previous = stream_by_channel.get(channel)
        if previous is not None and previous != stream:
            raise registry_mod.ProfileError(
                f"同一条相机通道 {channel} 被两个流名引用：{previous} 与 {stream}")
        stream_by_channel[channel] = stream

    declared_camera_channels: set[str] = set()
    declared = profile.get("capabilities")
    if isinstance(declared, Mapping) and declared:
        try:
            catalog = registry_mod.load_capability_catalog()
        except registry_mod.ProfileError:
            catalog = None
        menu = (catalog or {}).get("capabilities") or {}
        for cap_id in declared:
            body = menu.get(cap_id)
            if not isinstance(body, Mapping):
                continue
            declared_camera_channels.update(
                name for name in registry_mod.capability_channels(body)
                if name in CAMERA_CHANNELS
            )

    planned = set(profile.get("planned") or [])
    for channel in sorted(declared_camera_channels):
        spec = channel_table.get(channel)
        if spec is None:
            continue
        binding = spec.get("binding")
        if binding is not None:
            if str(binding.get("owner") or "") == "internal":
                continue  # 进程内实现（如 mock 机器直接把帧喂进来）
            # 服务形式门（M2）：topic（订阅）/ url（轮询，如 HTTP 网关给的 JPEG）/
            # internal 都行；裸 service 明确拒绝。
            registry_mod.require_readable_binding(channel, binding)
            continue
        if channel in planned or str(spec.get("status") or "") == "planned":
            continue
        raise registry_mod.ProfileError(
            f"相机通道 {channel} 被声明的能力引用，但既没有绑定、也没在 "
            f"bindings.yaml 的 planned 里登记——这台机器声明了 video 能力却没人"
            f"订相机"
        )


def camera_topics(profile_or_id: Any = None, *,
                  registry: Mapping[str, Any] | None = None,
                  strict: bool = True,
                  include_depth: bool = True) -> dict[str, str]:
    """`{流名: 厂商 ROS2 话题}` —— **话题形式**相机绑定的唯一出口。

    只返回 `topic:` 形式的绑定：HTTP 网关式 System0 直接给 JPEG（没有话题），
    它的帧由总线/`frame_source` 读，不该出现在话题表里（否则订阅方会订一个空话题）。
    """
    table = camera_table(profile_or_id, registry=registry, strict=strict)
    return {
        stream: str(entry["topic"])
        for stream, entry in table.items()
        if str(entry.get("form") or "") == "topic"
        and (include_depth or stream != DEPTH_STREAM)
    }

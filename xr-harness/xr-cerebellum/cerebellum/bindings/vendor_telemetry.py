"""XR Harness 通道层（bindings）——遥测族绑定（主机/进程/存储指标话题）。

**本文件解决的具体问题**：厂商 `system_monitor` 插件
（`plugins/system_monitor/plugin.py`）把三条遥测话题写死在常量里：

    /system_monitor/system_report、/system_monitor/process_load、
    /system_monitor/storage_capacity

插件目录虽然被门禁视作"允许放厂商名"的位置，但**写死的话题意味着换机器/换监控
版本就得改插件代码**——而这正是目标里要消掉的东西。规范里这三条通道早就登记了
（`telemetry.host` / `telemetry.host.process` / `telemetry.host.storage`），
本模块把"话题从哪来"接上档案。

## 映射表

| 键名（对外词汇） | 规范通道 |
|---|---|
| `host` | `telemetry.host` |
| `process` | `telemetry.host.process` |
| `storage` | `telemetry.host.storage` |

## 失败策略

遥测是**只读观测**：本机没有监控节点时返回空表，插件照旧降级为
`unavailable`（它本来就这么设计）。通道层不可用时退回内置兜底表并打印警告——
指标没了不影响控制面，但也不该在换机器时静默消失。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "TELEMETRY_CHANNELS",
    "telemetry_topics",
    "validate_telemetry_bindings",
]

# 键名 → 规范通道。
TELEMETRY_CHANNELS: dict[str, str] = {
    "host": "telemetry.host",
    "process": "telemetry.host.process",
    "storage": "telemetry.host.storage",
}

# 规范通道 → (期望 kind, 期望方向)
_TELEMETRY_KINDS: dict[str, tuple[str, str]] = {
    "telemetry.host": ("host_telemetry", "in"),
    "telemetry.host.process": ("host_process_telemetry", "in"),
    "telemetry.host.storage": ("host_storage_telemetry", "in"),
}

# 内置兜底（**只在本层**）：当前部署机的三条话题。
_BUILTIN_FALLBACK: dict[str, str] = {
    "host": "/system_monitor/system_report",
    "process": "/system_monitor/process_load",
    "storage": "/system_monitor/storage_capacity",
}


def validate_telemetry_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
) -> None:
    """遥测族纪律门：in 通道只能是 topic / http / internal；kind/direction 与规范一致。"""
    for channel, (expected_kind, expected_direction) in _TELEMETRY_KINDS.items():
        spec = channel_table.get(channel)
        if spec is None:
            continue
        kind = spec.get("kind")
        if kind is not None and str(kind) != expected_kind:
            raise registry_mod.ProfileError(
                f"遥测通道 {channel} 的规范 kind={kind!r} 与通道层登记的 "
                f"{expected_kind!r} 不一致")
        direction = spec.get("direction")
        if direction is not None and str(direction) != expected_direction:
            raise registry_mod.ProfileError(
                f"遥测通道 {channel} 的规范 direction={direction!r}，"
                f"遥测族要求 {expected_direction!r}")
        binding = spec.get("binding")
        if binding is None:
            continue
        if str(binding.get("owner") or "") == "internal":
            continue
        registry_mod.require_readable_binding(channel, binding)


def telemetry_topics(profile_or_id: Any = None, *,
                     registry: Mapping[str, Any] | None = None,
                     warn=None) -> dict[str, str]:
    """`{键名: 厂商话题}` —— 遥测采集插件的话题**唯一来源**。

    只返回 `topic:` 形式的绑定；本机没有该指标时该键缺席（插件按 unavailable 处理）。
    """
    emit = warn if callable(warn) else _default_warn
    try:
        registry = registry if registry is not None else registry_mod.load_registry()
        profile = registry_mod.as_profile(profile_or_id)
        table = registry_mod.resolve_channels(profile, registry)
        validate_telemetry_bindings(profile, table)
    except Exception as exc:  # noqa: BLE001 - 遥测缺了不影响控制面
        emit(
            f"[channel-layer] 遥测族解析失败（{type(exc).__name__}: {exc}）——"
            f"退回内置默认表（当前部署机的值）；请检查 machine_profiles/")
        return dict(_BUILTIN_FALLBACK)

    # 本机如实声明"没有"的通道不进结果：consumer 不会去订一条死话题，
    # 审计也不再报假 MISSING（差集是配置的一部分，见 profile.yaml 的 absent_channels）。
    absent = registry_mod.absent_channels(profile, registry)
    result: dict[str, str] = {}
    for key, channel in TELEMETRY_CHANNELS.items():
        if channel in absent:
            emit(f"[channel-layer] {channel} 本机声明为 absent：{absent[channel]}")
            continue
        spec = table.get(channel)
        binding = (spec or {}).get("binding") or {}
        if registry_mod.binding_form(binding) != "topic":
            continue
        topic = str(binding.get("topic") or "").strip()
        if topic:
            result[key] = topic
    return result


def _default_warn(message: str) -> None:
    import sys  # noqa: PLC0415

    print(message, file=sys.stderr, flush=True)

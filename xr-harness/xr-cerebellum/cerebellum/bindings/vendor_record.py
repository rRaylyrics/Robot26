"""XR Harness 通道层（bindings）——录制族绑定（厂商 RecorderAct 服务族 + 状态话题）。

**本文件解决的具体问题**：`motion/record_backend.py` 曾把厂商录制的
**6 个服务名 + 1 个状态话题**全部写死在 `Ros2RecordBackend.__init__` 里
（`/bag_recorder/recorder_act|recorder_upload|upload_bags_batch|recorder_bag_inventory|
recorder_bag_check|recorder_bag_delete`、`/recorder/bag_record_status`）。
录像是任务包的一部分，换机器就该只改档案——服务名散落在 motion 里做不到这一点。

## 服务族（`service_family`）形式

一个通道声明整族：

```yaml
record.bag:
  direction: out
  kind: recording
  binding:
    owner: vendor
    service_prefix: /bag_recorder
    services: {act: recorder_act, upload: recorder_upload, ...}
    status_topic: /recorder/bag_record_status
```

`recorder_interface()` 把它解析成 `{"services": {键: 全名}, "status_topic": …}`，
调用方只认**键名**（`act` / `upload` / …），不认厂商拼写。

## 与别的族一致的失败策略

本机没有录像机（如 mock / 演练机）⇒ 空表（调用方按"这台机器没有录像能力"处理，
不建客户端）。通道层不可用 ⇒ 退回本文件的内置兜底表并打印警告——录像属于任务数据，
宁可照旧录也不要在换机器时静默丢数据。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "RECORDER_CHANNEL",
    "RECORDER_SERVICE_KEYS",
    "recorder_interface",
    "validate_record_bindings",
]

RECORDER_CHANNEL = "record.bag"

# 服务族的键名（本模块对外词汇）。顺序即调用方建客户端的顺序。
RECORDER_SERVICE_KEYS: tuple[str, ...] = (
    "act", "upload", "upload_batch", "inventory", "check", "delete",
)

# 内置兜底（**只在本层**）：与话题/服务族同样的纪律。
_BUILTIN_FALLBACK: dict[str, Any] = {
    "prefix": "/bag_recorder",
    "services": {
        "act": "/bag_recorder/recorder_act",
        "upload": "/bag_recorder/recorder_upload",
        "upload_batch": "/bag_recorder/upload_bags_batch",
        "inventory": "/bag_recorder/recorder_bag_inventory",
        "check": "/bag_recorder/recorder_bag_check",
        "delete": "/bag_recorder/recorder_bag_delete",
    },
    "status_topic": "/recorder/bag_record_status",
}


def validate_record_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
) -> None:
    """录制族纪律门：必须是 service_family 形式，前缀/服务名/状态话题都要有。"""
    spec = channel_table.get(RECORDER_CHANNEL)
    if spec is None:
        return
    binding = spec.get("binding")
    if binding is None:
        return
    if str(binding.get("owner") or "") == "internal":
        return
    form = registry_mod.binding_form(binding)
    if form != "service_family":
        raise registry_mod.ProfileError(
            f"录制通道 {RECORDER_CHANNEL} 的绑定必须是 service_family 形式"
            f"（需要 service_prefix + services），收到 {form!r}"
            f"（字段 {sorted(binding)}）")
    prefix = str(binding.get("service_prefix") or "").strip()
    services = binding.get("services")
    if not prefix:
        raise registry_mod.ProfileError(
            f"录制通道 {RECORDER_CHANNEL} 的 service_family 缺 service_prefix")
    if not isinstance(services, Mapping) or not services:
        raise registry_mod.ProfileError(
            f"录制通道 {RECORDER_CHANNEL} 的 service_family 缺 services 映射")
    missing = sorted(set(RECORDER_SERVICE_KEYS) - set(services))
    if missing:
        raise registry_mod.ProfileError(
            f"录制通道 {RECORDER_CHANNEL} 的 services 缺键: {', '.join(missing)}"
            f"（需要 {', '.join(RECORDER_SERVICE_KEYS)}）")


def recorder_interface(profile_or_id: Any = None, *,
                       registry: Mapping[str, Any] | None = None,
                       warn=None) -> dict[str, Any]:
    """`{"prefix", "services": {键: 全名}, "status_topic"}` —— 录制接口的唯一来源。

    本机没有录像能力 ⇒ 返回 `{}`（调用方据此不建客户端）。通道层不可用 ⇒ 退回内置
    兜底表 + 一行警告。
    """
    emit = warn if callable(warn) else _default_warn
    try:
        registry = registry if registry is not None else registry_mod.load_registry()
        profile = registry_mod.as_profile(profile_or_id)
        table = registry_mod.resolve_channels(profile, registry)
        validate_record_bindings(profile, table)
    except Exception as exc:  # noqa: BLE001 - 录像属于任务数据，宁可照旧也不静默丢
        emit(
            f"[channel-layer] 录制族解析失败（{type(exc).__name__}: {exc}）——"
            f"退回内置默认表（当前部署机的值）；请检查 machine_profiles/")
        return {key: (dict(value) if isinstance(value, dict) else value)
                for key, value in _BUILTIN_FALLBACK.items()}

    spec = table.get(RECORDER_CHANNEL)
    binding = (spec or {}).get("binding") or {}
    if registry_mod.binding_form(binding) != "service_family":
        return {}
    prefix = str(binding.get("service_prefix") or "").strip().rstrip("/")
    raw_services = binding.get("services") or {}
    services: dict[str, str] = {}
    for key in RECORDER_SERVICE_KEYS:
        name = str(raw_services.get(key) or "").strip()
        if not name:
            continue
        services[key] = name if name.startswith("/") else f"{prefix}/{name}"
    interface: dict[str, Any] = {"prefix": prefix, "services": services}
    status_topic = str(binding.get("status_topic") or "").strip()
    if status_topic:
        interface["status_topic"] = status_topic
    return interface


def _default_warn(message: str) -> None:
    import sys  # noqa: PLC0415

    print(message, file=sys.stderr, flush=True)

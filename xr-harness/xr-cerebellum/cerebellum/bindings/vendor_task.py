"""XR Harness 通道层（bindings）——任务/接管服务族（厂商服务名 → 规范通道）。

**本文件解决的具体问题**：motion 侧曾把两个厂商**服务名**写死在代码里

- `motion/backend/session_mixin.py` → `/application/request/task_operation`
  （还有同族的 `get_current_task_info`）；
- `motion/backend/standby_mixin.py` → `/databridge/enable_control`
  （接管时把双臂+夹爪交给厂商直通的那次调用）。

服务名和话题名一样，是"这台机器怎么接"的事实。写死在 motion 里意味着换机器要改
motion 代码——正是目标里要消掉的东西。它们现在在规范里登记为 `out` 通道
（`task.vendor` / `task.current_info` / `teleop.databridge_control`），由本模块解析。

2026-09-19 起抓夹零点校准（`calibration.gripper_zero` → 厂商
`/gripper_auto_zero/start`，std_srvs/Trigger）也经本族查表——独立维护操作
（CalibrateGripperZero RPC / 平台设置页按钮，用户定调不并归位），该服务出生即
登记在档案里，不经历"先写死在 motion 再迁移"的阶段。

## 与其它 vendor_* 模块的差别

这里解析出来的是**服务名**（gRPC/ROS2 service），不是话题、也不是值。所以本模块
只提供"名字 → 名字"的查表：调用方仍然自己决定用哪个 ROS2 类型、怎么调、怎么重试
（那是动作语义，不属于通道层）。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "TASK_SERVICE_CHANNELS",
    "TASK_SERVICES",
    "task_services",
    "validate_task_bindings",
]

# 键名（本模块对外词汇）→ 规范通道。
TASK_SERVICES: dict[str, str] = {
    "task_operation": "task.vendor",
    "current_task_info": "task.current_info",
    "databridge_enable": "teleop.databridge_control",
    # 抓夹零点校准（独立维护操作）：motion 用本键取厂商服务名，不写死
    "gripper_zero": "calibration.gripper_zero",
}

# 规范通道 → (期望 kind, 期望方向)
TASK_SERVICE_CHANNELS: dict[str, tuple[str, str]] = {
    "task.vendor": ("vendor_task", "out"),
    "task.current_info": ("vendor_task_info", "in"),
    "teleop.databridge_control": ("action_bool", "out"),
    "calibration.gripper_zero": ("vendor_calibration", "out"),
}

# 内置兜底（**只在本层**）：与话题族同样的纪律——厂商名只许住在这里。
# 档案读不到时服务名不至于变成空串（空串会去 create_client("") 报错，被误读成
# "厂商没这服务"）。
_BUILTIN_FALLBACK: dict[str, str] = {
    "task_operation": "/application/request/task_operation",
    "current_task_info": "/application/request/get_current_task_info",
    "databridge_enable": "/databridge/enable_control",
    "gripper_zero": "/gripper_auto_zero/start",
}


def validate_task_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
) -> None:
    """任务服务族纪律门：kind 与方向必须与规范一致；`service:` 形式必须有值。"""
    for channel, (expected_kind, expected_direction) in TASK_SERVICE_CHANNELS.items():
        spec = channel_table.get(channel)
        if spec is None:
            continue
        kind = spec.get("kind")
        if kind is not None and str(kind) != expected_kind:
            raise registry_mod.ProfileError(
                f"任务服务通道 {channel} 的规范 kind={kind!r} 与通道层登记的 "
                f"{expected_kind!r} 不一致")
        direction = spec.get("direction")
        if direction is not None and str(direction) != expected_direction:
            raise registry_mod.ProfileError(
                f"任务服务通道 {channel} 的规范 direction={direction!r}，"
                f"通道层要求 {expected_direction!r}")
        binding = spec.get("binding")
        if binding is None:
            continue
        if str(binding.get("owner") or "") == "internal":
            continue
        if registry_mod.binding_form(binding) != "service":
            raise registry_mod.ProfileError(
                f"任务服务通道 {channel} 的绑定必须是 service 形式"
                f"（收到 {sorted(binding)}）")


def task_services(profile_or_id: Any = None, *,
                  registry: Mapping[str, Any] | None = None,
                  warn=None) -> dict[str, str]:
    """`{键名: 厂商服务名}` —— motion 任务/接管服务名的**唯一来源**。

    只返回 `service:` 形式的绑定；本机没有某个服务时该键缺席（调用方按"这台机器
    没有这个服务"处理）。档案不可用时退回内置默认表并打印警告——与输入族同一纪律。
    """
    emit = warn if callable(warn) else _default_warn
    try:
        registry = registry if registry is not None else registry_mod.load_registry()
        profile = registry_mod.as_profile(profile_or_id)
        table = registry_mod.resolve_channels(profile, registry)
        validate_task_bindings(profile, table)
    except Exception as exc:  # noqa: BLE001 - 接管/任务编排不能因档案损坏而失能
        emit(
            f"[channel-layer] 任务服务族解析失败（{type(exc).__name__}: {exc}）——"
            f"退回内置默认表（当前部署机的值）；请检查 machine_profiles/")
        return dict(_BUILTIN_FALLBACK)

    result: dict[str, str] = {}
    for key, channel in TASK_SERVICES.items():
        spec = table.get(channel)
        binding = (spec or {}).get("binding") or {}
        if registry_mod.binding_form(binding) != "service":
            continue
        service = str(binding.get("service") or "").strip()
        if service:
            result[key] = service
    if not result:
        emit("[channel-layer] 本机任务服务族没有任何 service 绑定")
    return result


def _default_warn(message: str) -> None:
    import sys  # noqa: PLC0415

    print(message, file=sys.stderr, flush=True)

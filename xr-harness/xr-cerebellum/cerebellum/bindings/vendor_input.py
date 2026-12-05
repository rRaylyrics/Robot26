"""XR Harness 通道层（bindings）——人工输入族绑定（手柄 / 主臂扳机）。

**本文件解决的具体问题**：platform 的接管/判定按键模块
（`platform/domains/input_buttons.py`）曾把 4 条厂商话题写死成**默认值**
（左右手柄话题、左右主臂夹爪话题）。默认值只在那台机器上对——换一台机器，
接管键、判定键、扳机全部静默失效，而这恰恰是操作员唯一的介入通道。

所以把它们搬到这里（**厂商名唯一合法落点**），由机器档案解析：

| 规范通道 | 典型话题（desktop） | 用途 |
|---|---|---|
| `input.joystick.left` / `.right` | `/left_joystick/input`、`/right_joystick/input` | 接管键 / 判定键（SW1–SW4 / joy_button） |
| `master_gripper.left/right.trigger` | `/master_left_gripper/joint_states` | 扳机值（接管对齐判断） |

## 与 motion 状态读口不同的失败策略（刻意）

`Ros2StateReader` 缺话题是**硬失败**（它是数据生产者，订错话题比起不来更危险）。
这里是 platform 的**人工控制入口**：少了它，操作员就没了接管手段，而平台还得活着
报警。所以解析失败时退回本文件里登记的**内置默认表**并打印一行醒目警告——厂商名
只存在于这一层，内部实现照旧零字面量。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "INPUT_CHANNELS",
    "INPUT_KEYS",
    "input_topics",
    "validate_input_bindings",
]

# 键名（本模块对外词汇）→ 规范通道。键名与 platform 的注入点一一对应。
INPUT_KEYS: dict[str, str] = {
    "takeover_button": "input.joystick.right",
    "execution_button": "input.joystick.left",
    "master_gripper_left": "master_gripper.left.trigger",
    "master_gripper_right": "master_gripper.right.trigger",
}

# 规范通道 → (期望 kind, 期望方向)。与规范核对，防"接错通道"。
INPUT_CHANNELS: dict[str, tuple[str, str]] = {
    "input.joystick.left": ("joystick", "in"),
    "input.joystick.right": ("joystick", "in"),
    "master_gripper.left.trigger": ("trigger_value", "in"),
    "master_gripper.right.trigger": ("trigger_value", "in"),
}

# 内置兜底（**只在本层**）：档案读不到时保证接管键不至于无声失效。
# 这是"当前部署机"的值；换机器请改 machine_profiles/<id>/bindings.yaml。
_BUILTIN_FALLBACK: dict[str, str] = {
    "takeover_button": "/right_joystick/input",
    "execution_button": "/left_joystick/input",
    "master_gripper_left": "/master_left_gripper/joint_states",
    "master_gripper_right": "/master_right_gripper/joint_states",
}


def validate_input_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
) -> None:
    """输入族纪律门：in 通道只能是 topic / http / internal；kind 必须与规范一致。"""
    planned = set(profile.get("planned") or [])
    for channel, (expected_kind, expected_direction) in INPUT_CHANNELS.items():
        spec = channel_table.get(channel)
        if spec is None:
            continue
        kind = spec.get("kind")
        if kind is not None and str(kind) != expected_kind:
            raise registry_mod.ProfileError(
                f"输入通道 {channel} 的规范 kind={kind!r} 与通道层登记的 "
                f"{expected_kind!r} 不一致")
        direction = spec.get("direction")
        if direction is not None and str(direction) != expected_direction:
            raise registry_mod.ProfileError(
                f"输入通道 {channel} 的规范 direction={direction!r}，"
                f"输入族要求 {expected_direction!r}")
        binding = spec.get("binding")
        if binding is None:
            if channel in planned or str(spec.get("status") or "") == "planned":
                continue
            # 没绑定也不算错：这台机器可能真的没有手柄/主臂（见 mock 档案）。
            continue
        if str(binding.get("owner") or "") == "internal":
            continue
        registry_mod.require_readable_binding(channel, binding)


def input_topics(profile_or_id: Any = None, *,
                 registry: Mapping[str, Any] | None = None,
                 warn=None) -> dict[str, str]:
    """`{键名: 厂商话题}` —— platform 人工输入入口的**唯一来源**。

    只返回 ROS2 话题形式的绑定（HTTP/内部实现没有话题，此时该键缺席，
    调用方按"这台机器没有这个输入"处理）。档案不可用时退回内置默认表，
    并通过 `warn` 回调（或 stderr）打印一行醒目警告——**不静默**。
    """
    emit = warn if callable(warn) else _default_warn
    try:
        registry = registry if registry is not None else registry_mod.load_registry()
        profile = registry_mod.as_profile(profile_or_id)
        table = registry_mod.resolve_channels(profile, registry)
        validate_input_bindings(profile, table)
    except Exception as exc:  # noqa: BLE001 - 人工入口必须活下来
        emit(
            f"[channel-layer] 输入族话题解析失败（{type(exc).__name__}: {exc}）——"
            f"退回内置默认表（当前部署机的值）；请检查 machine_profiles/")
        return dict(_BUILTIN_FALLBACK)

    result: dict[str, str] = {}
    for key, channel in INPUT_KEYS.items():
        spec = table.get(channel)
        binding = (spec or {}).get("binding") or {}
        if registry_mod.binding_form(binding) != "topic":
            continue
        topic = str(binding.get("topic") or "").strip()
        if topic:
            result[key] = topic
    if not result:
        emit(
            "[channel-layer] 本机输入族没有任何 ROS2 话题绑定"
            "（手柄/主臂可能不存在，或走的是非话题形式）")
    return result


def _default_warn(message: str) -> None:
    import sys  # noqa: PLC0415

    print(message, file=sys.stderr, flush=True)

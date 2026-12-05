"""XR Harness 通道层（bindings）——状态族绑定（厂商数据话题 → 规范通道）。

**本文件解决的具体问题**：`motion/backend/core.py` 的 `Ros2StateReader` 曾自带 8 条
厂商话题字面量（`/left_arm/end_pose` 等，棘轮基线里记 8 条违规）。状态族是第一个
可以**完全不改变行为**就迁进通道层的族——因为读口本身就是"订阅 → 缓存 → 组装"，
换掉话题来源即可，数据形状与时间戳语义原样不动。

## 通道 ↔ 读口键

| 规范通道 | 读口键 `(side, kind)` | 规范 kind |
|---|---|---|
| `arm.left.pose` / `arm.right.pose` | `(left|right, pose)` | `pose` |
| `arm.left.joints` / `arm.right.joints` | `(left|right, joints)` | `joints` |
| `arm.left.wrench` / `arm.right.wrench` | `(left|right, wrench)` | `wrench` |
| `gripper.left.opening` / `gripper.right.opening` | `(left|right, gripper)` | `gripper_opening` |
| `master_arm.left.pose` / `master_arm.right.pose` | `(master_left|master_right, pose)` | `pose` |
| `master_gripper.left.trigger` / `master_gripper.right.trigger` | `(master_left|master_right, gripper)` | `trigger_value` |

## 两组通道：控制环读口 vs 遥操输入镜像

上表 12 条都是"我们读"的 in 通道，但**消费方不同**，这个区别是 2026-09-17 真机部署
换来的教训：

* **`CONTROL_STATE_CHANNELS`（8 条）**：`Ros2StateReader` 的读口——左右臂位姿/关节/
  力 + 夹爪开合。控制环靠它算 `RobotStateData`，**缺一条就不该起**（订不到正确话题
  比进程起不来危险）。这一组的话题是 `reader_topics()` 的返回值。
* **`MASTER_STATE_CHANNELS`（4 条）**：主臂/主夹爪的**遥操输入镜像**。它是"操作员
  那侧现在什么姿势"，控制环不消费；真机上厂商当前 build 也不发布这 4 条话题
  （真机审计 `missing` 恰为它们）。

⚠️ **为什么必须分组**：迁移时把 12 条一起塞给 `Ros2StateReader`，于是启动会等
`/master_*/...` 并且 `get_state()` 要求它们"新鲜"——真机上没有发布者 ⇒ motion
启动超时崩溃（2026-09-17 首次重建镜像时发生，见 docs/BINDINGS_MIGRATION.md §9.11）。
主臂通道属于**通道层**（谁要读谁读、缺了就如实报 unavailable），不属于控制环读口。

纪律：这里**只做映射，不含话题字面量**——话题从机器档案的绑定里取。注册表里多出
一条状态族通道却没在本表登记 ⇒ 明确报错（否则"新加的状态通道谁也没读"会静默发生）。
"""

from __future__ import annotations

from typing import Any, Mapping

from . import registry as registry_mod

__all__ = [
    "STATE_CHANNELS",
    "CONTROL_STATE_CHANNELS",
    "MASTER_STATE_CHANNELS",
    "state_channel_names",
    "state_reader_keys",
    "state_table",
    "state_topics",
    "reader_topics",
    "validate_state_bindings",
]

# 规范通道 → (读口键, 期望 kind, 是否只读反馈)
#   master_arm.* / master_gripper.* 是主臂（示教臂）反馈，同样是"我们读"的 in 通道。
STATE_CHANNELS: dict[str, tuple[tuple[str, str], str]] = {
    "arm.left.pose": (("left", "pose"), "pose"),
    "arm.right.pose": (("right", "pose"), "pose"),
    "arm.left.joints": (("left", "joints"), "joints"),
    "arm.right.joints": (("right", "joints"), "joints"),
    "arm.left.wrench": (("left", "wrench"), "wrench"),
    "arm.right.wrench": (("right", "wrench"), "wrench"),
    "gripper.left.opening": (("left", "gripper"), "gripper_opening"),
    "gripper.right.opening": (("right", "gripper"), "gripper_opening"),
    "master_arm.left.pose": (("master_left", "pose"), "pose"),
    "master_arm.right.pose": (("master_right", "pose"), "pose"),
    "master_gripper.left.trigger": (("master_left", "gripper"), "trigger_value"),
    "master_gripper.right.trigger": (("master_right", "gripper"), "trigger_value"),
}

#: `Ros2StateReader` 的读口（控制环消费的 8 条，缺一即不该起）。
CONTROL_STATE_CHANNELS: tuple[str, ...] = (
    "arm.left.pose",
    "arm.right.pose",
    "arm.left.joints",
    "arm.right.joints",
    "arm.left.wrench",
    "arm.right.wrench",
    "gripper.left.opening",
    "gripper.right.opening",
)

#: 遥操输入镜像（主臂/主夹爪反馈）：走通道层，**不进控制环读口**（真机当前 build
#: 不发布这 4 条；控制环因为它们起不来是迁移引入的回归，见模块头注释）。
MASTER_STATE_CHANNELS: tuple[str, ...] = (
    "master_arm.left.pose",
    "master_arm.right.pose",
    "master_gripper.left.trigger",
    "master_gripper.right.trigger",
)

# 下游执行通道（我们下发，如 arm.*.pose_cmd / gripper.*.cmd）不属于"状态读口"，
# 因此不在 STATE_CHANNELS 里；validate_state_bindings() 只检查登记过的读通道，
# 不会把它们误判成漏配。


def state_channel_names() -> list[str]:
    return sorted(STATE_CHANNELS)


def state_reader_keys() -> dict[tuple[str, str], str]:
    """控制环读口键 → 规范通道（`Ros2StateReader` 需要的方向，**只有 8 条**）。"""
    return {key: channel
            for channel, (key, _kind) in STATE_CHANNELS.items()
            if channel in CONTROL_STATE_CHANNELS}


def state_table(profile_or_id: Any = None, *,
                registry: Mapping[str, Any] | None = None,
                catalog: Mapping[str, Any] | None = None,
                strict: bool = True) -> dict[tuple[str, str], dict]:
    """本机状态族通道表：读口键 → {channel, topic, type, direction, kind, binding}。

    只返回**本机绑定表里登记过**的状态通道；`status: planned` 的跳过（由
    `validate_state_bindings()` 按"声明的能力是否引用它"决定要不要报错）。
    """
    registry = registry if registry is not None else registry_mod.load_registry()
    profile = registry_mod.as_profile(profile_or_id)
    table = registry_mod.resolve_channels(profile, registry)
    result: dict[tuple[str, str], dict] = {}
    for channel, (key, expected_kind) in STATE_CHANNELS.items():
        spec = table.get(channel)
        if spec is None:
            continue  # 规范里没有这条通道（另一台机器可能没有主臂）
        kind = spec.get("kind")
        if kind is not None and str(kind) != expected_kind:
            raise registry_mod.ProfileError(
                f"状态通道 {channel} 的规范 kind={kind!r} 与通道层登记的 "
                f"{expected_kind!r} 不一致（要么改规范，要么改 vendor_state 映射）"
            )
        binding = spec.get("binding")
        if binding is None:
            continue  # 未绑定/planned：不冒充有数据
        if str(binding.get("owner") or "") == "internal":
            continue  # 进程内实现：没有话题可订
        result[key] = {
            "channel": channel,
            "topic": str(binding.get("topic") or ""),
            "type": binding.get("type"),
            "direction": spec.get("direction"),
            "kind": kind,
            "binding": binding,
            "owner": binding.get("owner"),
        }
    if strict:
        validate_state_bindings(profile, table, result, catalog=catalog)
    return result


def validate_state_bindings(
    profile: Mapping[str, Any],
    channel_table: Mapping[str, Mapping[str, Any]],
    resolved: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    catalog: Mapping[str, Any] | None = None,
) -> None:
    """状态族纪律门（在通道层自检里也跑一遍）：

      1. 状态族 in 通道**只有订阅**这一种形态——厂商绑定必须带 `topic`，
         不允许用 `service:`（状态是高频流，服务调用撑不住）；
      2. **被声明的能力**里用到的状态通道，若既没绑定、也没进 planned ⇒ 报错
         （"声明了 arm.motion 但 pose 通道没人读"是最常见的漏配）；
         能力没声明的状态通道不管——一台机器不必列举自己没有的东西；
      3. 读口键不得重复指向两条通道（否则 `get_state()` 会有一条永远不生效）。
    """
    key_by_channel: dict[str, tuple[str, str]] = {}
    for key, entry in resolved.items():
        channel = str(entry["channel"])
        previous = key_by_channel.get(channel)
        if previous is not None and previous != key:
            raise registry_mod.ProfileError(
                f"同一条状态通道 {channel} 被两个读口键引用：{previous} 与 {key}"
                f"（读口键与通道必须一一对应）"
            )
        key_by_channel[channel] = key

    # 只对"这台机器声明了的能力"所引用的状态通道做漏配检查。
    declared_state_channels: set[str] = set()
    declared = profile.get("capabilities")
    if isinstance(declared, Mapping) and declared:
        try:
            catalog = catalog if catalog is not None else \
                registry_mod.load_capability_catalog()
        except registry_mod.ProfileError:
            catalog = None
        menu = (catalog or {}).get("capabilities") or {}
        for cap_id in declared:
            body = menu.get(cap_id)
            if not isinstance(body, Mapping):
                continue
            declared_state_channels.update(
                name for name in registry_mod.capability_channels(body)
                if name in STATE_CHANNELS
            )

    planned = set(profile.get("planned") or [])
    for channel in sorted(declared_state_channels):
        spec = channel_table.get(channel)
        if spec is None:
            continue
        binding = spec.get("binding")
        if binding is not None:
            if str(binding.get("owner") or "") == "internal":
                # 进程内实现：值不来自话题/HTTP，`state_topics()` 里自然不会有它
                # （motion 侧因此不需要给它订任何话题）。
                continue
            # 服务形式门（M2）：topic（订阅）/ url（轮询）/ internal 都行；
            # 裸 service 撑不起高频状态流 —— 由 require_readable_binding 明确拒绝。
            registry_mod.require_readable_binding(channel, binding)
            continue
        if channel in planned or str(spec.get("status") or "") == "planned":
            continue
        raise registry_mod.ProfileError(
            f"状态通道 {channel} 被声明的能力引用，但既没有绑定、也没在 "
            f"bindings.yaml 的 planned 里登记——这条通道没人读，声明它的能力"
            f"不该算可用"
        )


def state_topics(profile_or_id: Any = None, *,
                 registry: Mapping[str, Any] | None = None,
                 catalog: Mapping[str, Any] | None = None,
                 strict: bool = True) -> dict[tuple[str, str], str]:
    """`{读口键: 厂商话题}`：**本机绑定过的全部状态通道**（含主臂 4 条）。

    这是"从机器档案取话题"的唯一出口：`motion` 侧不再需要任何话题字面量。
    ⚠️ 它是**通道层视图**（通道表、审计、总线按它订），不是控制环读口——
    控制环读口用 `reader_topics()`（少 4 条主臂镜像）。两者混用会导致 motion
    去等真机不发布的主臂话题（§9.11 的部署回归）。
    """
    return {
        key: str(entry["topic"])
        for key, entry in state_table(
            profile_or_id, registry=registry, catalog=catalog,
            strict=strict).items()
    }


def reader_topics(profile_or_id: Any = None, *,
                  registry: Mapping[str, Any] | None = None,
                  catalog: Mapping[str, Any] | None = None,
                  strict: bool = True) -> dict[tuple[str, str], str]:
    """`Ros2StateReader` 的读口话题：**只含控制环消费的 8 条**。

    主臂/主夹爪（`MASTER_STATE_CHANNELS`）不在其中——它们是遥操输入镜像，
    控制环不消费，真机也未必发布；把它们塞给读口会让 motion 启动超时。
    """
    allowed = state_reader_keys()
    return {
        key: topic
        for key, topic in state_topics(
            profile_or_id, registry=registry, catalog=catalog,
            strict=strict).items()
        if key in allowed
    }

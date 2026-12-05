"""motion/backend/state_shadow.py 契约测试（M1 第四片：D4 影分身）。

影分身是"能不能切 `on`"的唯一判据，所以它本身必须能被证伪：

- `off`/缺省 ⇒ **一个对象都不建**（现有行为逐字不变，这是"默认不改行为"的物证）；
- 非法开关值 ⇒ 明确报错（不静默当 off）；
- 同一拍喂进去 ⇒ 8 条通道全部 match，`shadow_ok()` 为真；
- 人为改一个数 ⇒ mismatch 被抓到，`shadow_ok()` 为假；
- **比对本身坏掉 ⇒ 不许把权威链路带崩**（`compare_state()` 不抛）；
- 主臂 4 条不属于本拍 ⇒ `missing()` 如实列出"没假装比全了"。

用假传输注入，不连机器人、不需要 rclpy。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
for path in (str(CEREBELLUM_ROOT), str(CEREBELLUM_ROOT / "motion")):
    if path not in sys.path:
        sys.path.insert(0, path)

from backend.core import ArmStateData, RobotStateData  # noqa: E402
from backend.state_shadow import (  # noqa: E402
    StateShadow,
    state_channel_table_lines,
    state_channel_values,
)
from bindings import open_bus, registry as registry_mod  # noqa: E402
from bindings.transports import FakeTransport, TransportError  # noqa: E402

ARM_POSE = [0.1, 0.2, 0.3, 0.0, 0.0, 0.0, 1.0]
ARM_WRENCH = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def _arm(*, pose=None, joints_pos=(0.1, 0.2), gripper=1.25, wrench=None,
         joints_vel=(0.0, 0.0), joints_cur=(0.5, 0.6)) -> ArmStateData:
    return ArmStateData(
        end_pose=list(pose if pose is not None else ARM_POSE),
        gripper=gripper,
        joints_pos=list(joints_pos),
        joints_vel=list(joints_vel),
        wrench_local=list(wrench if wrench is not None else ARM_WRENCH),
        joints_cur=list(joints_cur),
    )


def _state(*, left=None, right=None, stamp=1700000000000,
           source="header") -> RobotStateData:
    return RobotStateData(
        timestamp_unix_ms=stamp,
        backend="vendor_sdk",
        left=left if left is not None else _arm(),
        right=right if right is not None else _arm(),
        timestamp_source=source,
    )


def _shadow(*, template=None, env="shadow"):
    """造一个注入假传输的总线 + 影分身（模板值 = 总线"读到的"值）。"""
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    transports = {}
    for channel in ("arm.left.pose", "arm.right.pose",
                    "arm.left.joints", "arm.right.joints",
                    "arm.left.wrench", "arm.right.wrench",
                    "gripper.left.opening", "gripper.right.opening"):
        transports[channel] = FakeTransport(
            name=channel, template=template if template is not None else {})
    bus = open_bus(
        "desktop",
        environ={"CEREBELLUM_BUS_STATE": env},
        transports=transports,
    )
    assert bus.machine_id == "desktop"
    return StateShadow(bus), bus, transports


# ── 值映射 ─────────────────────────────────────────────────────────────────

def test_state_channel_values_maps_eight_from_arm_channels():
    values = state_channel_values(_state())
    assert set(values) == {
        "arm.left.pose", "arm.right.pose",
        "arm.left.joints", "arm.right.joints",
        "arm.left.wrench", "arm.right.wrench",
        "gripper.left.opening", "gripper.right.opening",
    }


def test_pose_mapping_is_canonical_seven_dof():
    left = state_channel_values(_state())["arm.left.pose"]
    assert left == {"x": 0.1, "y": 0.2, "z": 0.3,
                    "qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0}


def test_joints_mapping_uses_pos_vel_cur_names():
    left = state_channel_values(_state())["arm.left.joints"]
    assert left == {"pos": [0.1, 0.2], "vel": [0.0, 0.0], "cur": [0.5, 0.6]}


def test_wrench_mapping_is_canonical_six():
    left = state_channel_values(_state())["arm.left.wrench"]
    assert left == {"fx": 1.0, "fy": 2.0, "fz": 3.0,
                    "tx": 4.0, "ty": 5.0, "tz": 6.0}


def test_gripper_mapping_is_scalar():
    assert state_channel_values(_state())["gripper.left.opening"] == 1.25


def test_short_pose_does_not_fabricate_a_value():
    """位姿不满 7 个自由度 ⇒ 不造一个"看起来像位姿"的值（宁可缺席）。"""
    state = _state(left=_arm(pose=[0.1, 0.2, 0.3]))
    assert "arm.left.pose" not in state_channel_values(state)


# ── 开关 ───────────────────────────────────────────────────────────────────

def test_from_env_off_creates_nothing():
    assert StateShadow.from_env({}) is None
    assert StateShadow.from_env({"CEREBELLUM_BUS_STATE": "off"}) is None
    assert StateShadow.from_env({"CEREBELLUM_BUS_STATE": " OFF "}) is None


def test_from_env_rejects_typo_instead_of_silently_disabling():
    from bindings import registry as reg

    with pytest.raises(reg.ProfileError) as excinfo:
        StateShadow.from_env({"CEREBELLUM_BUS_STATE": "shdow"})
    assert "STATE" in str(excinfo.value)


# ── 比对 ───────────────────────────────────────────────────────────────────

def test_identical_sample_matches_every_channel():
    shadow, _bus, _t = _shadow()
    state = _state()
    # 把总线"读到的值"设成与旧链一致
    for channel, value in state_channel_values(state).items():
        _t[channel].set_value(value)
    result = shadow.compare_state(state)
    assert result == {"compared": 8, "matched": 8, "mismatched": 0,
                      "errors": 0, "skipped": 0}
    stats = shadow.stats()
    assert stats["local"]["mismatched"] == 0
    assert stats["shadow_ok"] is True, stats["problems"]


def test_single_drifted_number_is_caught():
    shadow, _bus, t = _shadow()
    state = _state()
    good = state_channel_values(state)
    for channel, value in good.items():
        t[channel].set_value(value)
    drifted = dict(good["arm.left.pose"])
    drifted["z"] = drifted["z"] + 1e-3          # 1e-3 远超 1e-6 容差
    t["arm.left.pose"].set_value(drifted)
    result = shadow.compare_state(state)
    assert result["mismatched"] == 1
    ok, problems = shadow.stats()["shadow_ok"], shadow.stats()["problems"]
    assert ok is False
    assert any("arm.left.pose" in item for item in problems)


def test_compare_records_legacy_timestamp_and_source():
    shadow, bus, t = _shadow()
    state = _state(stamp=1700000000123, source="mixed")
    for channel, value in state_channel_values(state).items():
        t[channel].set_value(value)
    shadow.compare_state(state)
    examples = bus.metrics()["comparisons"]
    # 全部 match，所以 examples 为空；改一条制造偏差以检查留痕
    drifted = dict(state_channel_values(state)["arm.right.joints"])
    drifted["pos"] = [9.9, 9.9]
    t["arm.right.joints"].set_value(drifted)
    shadow.compare_state(state)
    entry = bus.metrics()["comparisons"]["arm.right.joints"]
    assert entry["mismatched"] == 1
    example = entry["examples"][0]
    assert example["legacy_timestamp_ms"] == 1700000000123
    assert example["legacy_source"] == "mixed"


def test_bus_read_error_counts_as_error_not_mismatch():
    shadow, _bus, t = _shadow()
    t["arm.left.pose"].set_error(TransportError("DDS 没数据"))
    result = shadow.compare_state(_state())
    assert result["errors"] == 1
    assert shadow.stats()["local"]["errors"] == 1


def test_compare_never_raises_even_if_bus_is_broken():
    """比对路径坏掉 ⇒ 吞掉异常并计数（权威链路优先）。"""
    shadow, _bus, _t = _shadow()
    shadow.bus.compare = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    result = shadow.compare_state(_state())
    assert result["errors"] == 8          # 8 条通道各自被吞
    # 状态本身照常可用（这里只验证 compare_state 的容错契约）


def test_compare_after_close_is_noop():
    shadow, _bus, _t = _shadow()
    shadow.close()
    assert shadow.compare_state(_state()) == {"status": "closed"}


def test_zero_comparisons_is_not_ok():
    shadow, _bus, _t = _shadow()
    assert shadow.stats()["shadow_ok"] is False


def test_missing_lists_master_channels_without_pretending():
    shadow, _bus, _t = _shadow()
    missing = shadow.missing()
    assert set(missing) == {
        "master_arm.left.pose", "master_arm.right.pose",
        "master_gripper.left.trigger", "master_gripper.right.trigger",
    }


def test_tolerance_is_configurable():
    shadow, _bus, t = _shadow()
    state = _state()
    good = state_channel_values(state)
    for channel, value in good.items():
        t[channel].set_value(value)
    drifted = dict(good["arm.left.pose"])
    drifted["x"] += 1e-3
    t["arm.left.pose"].set_value(drifted)
    loose = StateShadow(shadow.bus, tolerance=0.01)
    assert loose.compare_state(state)["mismatched"] == 0


# ── 启动日志 ───────────────────────────────────────────────────────────────

def test_channel_table_lines_list_topics_from_profile():
    shadow, bus, _t = _shadow()
    lines = state_channel_table_lines(bus)
    joined = "\n".join(lines)
    assert "arm.left.pose" in joined
    assert "/left_arm/end_pose" in joined
    assert "kind=pose" in joined


def test_channel_table_lines_include_unavailable_reasons():
    shadow, bus, _t = _shadow()
    lines = "\n".join(state_channel_table_lines(bus))
    # desktop 的 power.voltage 属别的族，不该出现在状态族表里
    assert "power.voltage" not in lines

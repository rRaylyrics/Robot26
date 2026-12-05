"""bindings/vendor_state.py 契约测试（M1 2026-09-17）。

状态族是第一个迁进通道层的族：**行为必须一模一样**，只是话题来源从 motion 的
字面量变成机器档案。本文件守三件事：

1. desktop 档案解析出的 12 条状态通道 → 话题，必须逐条等于迁移前
   `motion/backend/core.py` 里那 8 条（+ 主臂 4 条），一个字符都不许差；
2. 型号差异（mock 机器没有主臂）不报错，但"声明了却没人读"必须报错；
3. 规范 kind 与通道层登记的 kind 必须一致——否则 `get_state()` 组装出来的
   字段语义会悄悄错位（pose 当成 joints 是最典型的一种）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings import vendor_state  # noqa: E402

# 迁移前 motion/backend/core.py `Ros2StateReader._TOPICS` 的**原件**（只读对照，
# 永不改）：这份测试就是"迁移没改行为"的物证。
MIGRATION_BASELINE_TOPICS = {
    ("left", "pose"): "/left_arm/end_pose",
    ("right", "pose"): "/right_arm/end_pose",
    ("left", "joints"): "/left_arm/joint_states",
    ("right", "joints"): "/right_arm/joint_states",
    ("left", "wrench"): "/left_arm/wrench_ext_local",
    ("right", "wrench"): "/right_arm/wrench_ext_local",
    ("left", "gripper"): "/left_gripper/joint_states",
    ("right", "gripper"): "/right_gripper/joint_states",
}


def _desktop_profile() -> dict:
    return registry_mod.load_machine_profile("desktop")


def _mock_profile() -> dict:
    return registry_mod.load_machine_profile("mock")


def test_desktop_state_topics_match_migration_baseline():
    topics = vendor_state.state_topics(_desktop_profile())
    for key, topic in MIGRATION_BASELINE_TOPICS.items():
        assert topics[key] == topic, f"读口 {key} 的话题与迁移前不一致"


def test_desktop_state_table_covers_master_arm_and_gripper():
    table = vendor_state.state_table(_desktop_profile())
    assert table[("master_left", "pose")]["channel"] == "master_arm.left.pose"
    assert table[("master_right", "pose")]["channel"] == "master_arm.right.pose"
    assert table[("master_left", "gripper")]["channel"] == \
        "master_gripper.left.trigger"
    assert table[("master_right", "gripper")]["channel"] == \
        "master_gripper.right.trigger"


def test_state_table_reports_channel_and_binding_source():
    table = vendor_state.state_table(_desktop_profile())
    entry = table[("left", "pose")]
    assert entry["channel"] == "arm.left.pose"
    assert entry["direction"] == "in"
    assert entry["kind"] == "pose"
    assert entry["owner"] == "vendor"
    assert entry["topic"].startswith("/")


def test_state_channel_names_are_namespaced_and_unique():
    names = vendor_state.state_channel_names()
    assert len(names) == len(set(names))
    assert all("." in name for name in names)
    assert "arm.left.pose" in names


def test_reader_keys_are_one_to_one_with_channels():
    mapping = vendor_state.state_reader_keys()
    assert len(set(mapping.values())) == len(mapping)
    assert mapping[("left", "gripper")] == "gripper.left.opening"


def test_reader_keys_are_the_control_readout_only():
    """§9.11：控制环读口恰好 8 条；主臂/主夹爪是通道层的镜像，不在读口里。

    `state_topics()`（通道层视图，12 条）与 `reader_topics()`（控制环读口，8 条）
    必须是两个不同的东西——混用会让 motion 去等真机不发布的主臂话题。
    """
    reader = vendor_state.state_reader_keys()
    assert set(reader) == {
        ("left", "pose"), ("right", "pose"),
        ("left", "joints"), ("right", "joints"),
        ("left", "wrench"), ("right", "wrench"),
        ("left", "gripper"), ("right", "gripper"),
    }
    assert not any(str(key[0]).startswith("master") for key in reader)
    assert set(vendor_state.CONTROL_STATE_CHANNELS).isdisjoint(
        vendor_state.MASTER_STATE_CHANNELS)
    assert set(vendor_state.CONTROL_STATE_CHANNELS) | set(
        vendor_state.MASTER_STATE_CHANNELS) == set(vendor_state.STATE_CHANNELS)


def test_reader_topics_exclude_master_mirror_but_state_topics_keep_it():
    all_topics = vendor_state.state_topics()
    reader_topics = vendor_state.reader_topics()
    channel_to_key = {channel: key
                      for channel, (key, _kind) in vendor_state.STATE_CHANNELS.items()}
    assert set(all_topics) == set(channel_to_key.values())
    assert len(reader_topics) == len(vendor_state.CONTROL_STATE_CHANNELS) == 8
    assert len(all_topics) == 12
    for channel in vendor_state.MASTER_STATE_CHANNELS:
        key = channel_to_key[channel]
        assert key not in reader_topics, channel
        assert key in all_topics, channel


def test_mock_profile_state_channels_are_internal_not_topics():
    """mock 机器（CI）只声明 arm/gripper 运动能力，状态通道绑的是 owner: internal。

    它不该因为"没有主臂"而报错，也不该凭空长出厂商话题——`state_topics()` 对
    mock 是空表（motion 侧因此不会给它订任何话题）。
    """
    profile = _mock_profile()
    table = registry_mod.resolve_channels(profile)
    resolved = vendor_state.state_table(profile)
    assert resolved == {}
    assert vendor_state.state_topics(profile) == {}
    # 显式跑一遍纪律门：不抛即通过
    vendor_state.validate_state_bindings(profile, table, resolved)


def test_kind_mismatch_is_rejected():
    """规范把 arm.left.pose 的 kind 改成 joints ⇒ 必须报错（防字段语义错位）。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    registry["channels"]["arm.left.pose"]["kind"] = "joints"
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_state.state_table(profile, registry=registry)
    assert "kind" in str(excinfo.value)


def test_service_form_on_readable_channel_is_rejected():
    """状态通道绑了个没有 topic 的绑定（比如误写 service）⇒ 必须报错。

    用 desktop 档案（能力声明引用全部状态通道）才走到这条门。
    """
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings["arm.left.pose"] = {"owner": "vendor", "service": "/left_arm/state"}
    profile["bindings_channels"] = bindings
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_state.validate_state_bindings(profile, table, {})
    message = str(excinfo.value)
    assert "不接受 service" in message
    assert "url（轮询）" in message


def test_state_channel_declared_but_unbound_and_not_planned_is_rejected():
    """能力引用的状态通道既没绑定也没进 planned ⇒ 报错（"声明了能力却没人读"）。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings.pop("arm.right.joints")
    profile["bindings_channels"] = bindings
    profile["planned"] = [name for name in profile.get("planned") or []
                          if name != "arm.right.joints"]
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_state.validate_state_bindings(profile, table, {})
    assert "arm.right.joints" in str(excinfo.value)


def test_state_channel_planned_is_allowed():
    """同一情况但登记进 planned ⇒ 允许（新机器分批接线的正常状态）。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings.pop("arm.right.joints")
    profile["bindings_channels"] = bindings
    profile["planned"] = [*(profile.get("planned") or []), "arm.right.joints"]
    table = registry_mod.resolve_channels(profile, registry)
    vendor_state.validate_state_bindings(profile, table, {})  # 不抛即通过


def test_unreferenced_state_channel_is_not_gated():
    """没被任何声明能力引用的状态通道不参与漏配门。

    这条守的是"一台机器不必列举自己没有的东西"——mock 档案只声明
    arm.motion/gripper.motion，不该被 desktop 才有的主臂通道拖红。
    """
    profile = _mock_profile()
    registry = registry_mod.load_registry()
    table = registry_mod.resolve_channels(profile, registry)
    vendor_state.validate_state_bindings(profile, table, {})  # 不抛即通过


def test_channel_mapped_to_two_reader_keys_is_rejected():
    """同一条状态通道被两个读口键引用 ⇒ 报错（读口键与通道必须一一对应）。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    table = registry_mod.resolve_channels(profile, registry)
    resolved = {
        ("left", "pose"): {"channel": "arm.left.pose", "topic": "/a"},
        ("left", "joints"): {"channel": "arm.left.pose", "topic": "/a"},
    }
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_state.validate_state_bindings(profile, table, resolved)
    assert "arm.left.pose" in str(excinfo.value)


def test_repeated_mapping_of_same_key_is_not_treated_as_conflict():
    """`state_topics()` 默认结果（每条通道一个键）必须能过门 —— 门本身不能误报。"""
    profile = _desktop_profile()
    registry = registry_mod.load_registry()
    table = registry_mod.resolve_channels(profile, registry)
    resolved = vendor_state.state_table(profile, registry=registry, strict=False)
    vendor_state.validate_state_bindings(profile, table, resolved)  # 不抛即通过

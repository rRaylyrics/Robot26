"""RAP MAP 投影层：按 profile + 角色/side 解析，不写死机型实例名。

rap-runtime 的统一注册表用 arm.1/arm.2（slave）+ handle.1/handle.2（master，
kind input-device）和 rap://arm-state/v1、rap://move-eef-traj/v1 这类规范契约；
平台内部仍用 {role}_{side} 视图。这里钉住：解析依据是 semantics → 设备 kind →
id token，与具体机器的实例命名无关；未桥接能力不伪造。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cerebellum_robot import rap_transport  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402


def _struct(value):
    return ParseDict(value, Struct())


def _cap(instance, capability, profile, kind, *, semantics=None, input_schema=None,
         output_schema=None):
    if output_schema is None and kind == "state":
        # 臂/夹爪 state 的真实 output：臂带 end_pose/joints_pos，夹爪只有 position 等；
        # 夹具默认按臂给（夹爪用例显式覆盖）。
        output_schema = {"type": "object", "properties": {
            "end_pose": {"type": "array"}, "joints_pos": {"type": "array"},
            "gripper": {"type": "number"}}}
    return pb.CapabilityInstance(
        instance_id=instance, capability=capability,
        definition=pb.CapabilityDefinition(
            profile=profile, summary=f"{instance}.{capability}", kind=kind,
            input=_struct(input_schema or {"type": "object", "properties": {}}),
            output=_struct(output_schema or {"type": "object", "properties": {}}),
            semantics=_struct(semantics or {})),
    )


def _device(instance, kind, parent=""):
    return pb.Device(instance_id=instance, type=kind, parent_id=parent)


def _canonical_description(*, arm_ids=("arm.1", "arm.2"),
                           handle_ids=("handle.1", "handle.2"),
                           with_semantics=True):
    devices = [_device("robot.1", "robot")]
    caps = []
    for index, (arm, handle) in enumerate(zip(arm_ids, handle_ids)):
        side = "left" if index == 0 else "right"
        devices += [_device(arm, "arm", "robot.1"), _device(handle, "input-device", "robot.1")]
        semantics = {"role": "slave", "side": side} if with_semantics else {}
        caps.append(_cap(arm, "state", "rap://arm-state/v1", "state", semantics=semantics))
        caps.append(_cap(arm, "move-eef-traj", "rap://move-eef-traj/v1", "action",
                         semantics={"role": "slave", "side": side} if with_semantics else {}))
        caps.append(_cap(arm, "set-gripper", "rap://set-gripper/v1", "action",
                         semantics={"role": "slave", "side": side} if with_semantics else {}))
        caps.append(_cap(handle, "state", "rap://arm-state/v1", "state",
                         semantics={"role": "master", "side": side} if with_semantics else {}))
        caps.append(_cap(handle, "move-joints", "rap://move-joints/v1", "action",
                         semantics={"role": "master", "side": side} if with_semantics else {},
                         input_schema={"type": "object", "properties": {
                             "joint_positions": {"type": "array"},
                             "steps": {"type": "integer"},
                             "gripper": {"type": "number"}}}))
    caps.append(_cap("gripper.1", "state", "rap://gripper-state/v1", "state",
                     semantics={"role": "slave", "side": "left"} if with_semantics else {},
                     output_schema={"type": "object", "properties": {
                         "position": {"type": "number"}, "force_n": {"type": "number"}}}))
    caps.append(_cap("robot.1", "return-home", "rap://return-home/v1", "action",
                     semantics={"arms": ["arm.1", "arm.2", "handle.1", "handle.2"],
                                "control_scope": "robot"},
                     input_schema={"type": "object", "properties": {
                         "duration_s": {"type": "number"}}}))
    caps.append(_cap("robot.1", "calibrate", "rap://calibrate/v1", "action",
                     semantics={"required_instances": ["arm.1", "arm.2"],
                                "control_scope": "robot"},
                     input_schema={"type": "object", "properties": {
                         "target": {"type": "string"}}}))
    caps.append(_cap("arm-pair.1", "move-eef-traj", "rap://follow-trajectory/v1", "action",
                     semantics={"target_groups": [["arm.1", "arm.2"],
                                                  ["handle.1", "handle.2"],
                                                  ["handle.1", "handle.2", "arm.1", "arm.2"]]},
                     input_schema={"type": "object", "properties": {
                         "steps": {"type": "array"}}}))
    for name, side in (("camera.front", "front"), ("camera.left_wrist", "left"),
                       ("camera.right_wrist", "right")):
        devices.append(_device(name, "camera", "robot.1"))
        caps.append(_cap(name, "rgb", "rap://rgb-image/v1", "observation",
                         semantics={"side": side}))
    return pb.Description(protocol_version="2", runtime_id="ex001-desktop",
                          devices=devices, capabilities=caps)


def _by_key(description):
    return {(cap.instance_id, cap.capability): cap for cap in description.capabilities}


def test_projection_uses_roles_and_sides_not_instance_names():
    projected, tx, tx_actions = rap_transport.project_unified(_canonical_description())
    caps = _by_key(projected)
    for side in ("left", "right"):
        assert (f"slave_{side}", "state") in caps
        # 臂 state（不是 gripper.N 的 position/force_n）
        assert "end_pose" in caps[(f"slave_{side}", "state")].definition.output["properties"]
        assert (f"master_{side}", "state") in caps
        assert (f"slave_{side}", "follow_trajectory") in caps
        assert (f"slave_{side}", "set_gripper_position") in caps
    # 旧契约 profile（平台下游按 profile 匹配）
    assert caps[("slave_left", "follow_trajectory")].definition.profile == \
        "rap://motion/arm-ee-trajectory/v1"
    assert caps[("slave_left", "state")].definition.profile == "rap://state/arm/v1"
    assert caps[("slave_left", "state")].definition.semantics["arm_role"] == "slave"
    assert caps[("slave_left", "state")].definition.semantics["side"] == "left"
    # 出站翻译回真实实例/能力（不是写死表）
    assert tx[("slave_left", "follow_trajectory")] == ("arm.1", "move-eef-traj")
    assert tx[("slave_right", "state")] == ("arm.2", "state")
    assert tx[("master_right", "state")] == ("handle.2", "state")


def test_projection_resolves_arbitrary_instance_names_via_semantics():
    """换机型：id 完全不叫 arm.N/handle.N，也能按 semantics 解析。"""
    desc = _canonical_description(arm_ids=("dex.7", "dex.8"), handle_ids=("wheel.3", "wheel.4"))
    projected, tx, tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    assert ("slave_left", "state") in caps and ("slave_right", "state") in caps
    assert tx[("slave_left", "follow_trajectory")][0] == "dex.7"
    assert tx[("master_right", "state")][0] == "wheel.4"


def test_falls_back_to_device_type_and_id_tokens_without_semantics():
    desc = _canonical_description(with_semantics=False)
    projected, tx, tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    # 设备树 kind：arm → slave，input-device → master；id 后缀 1/2 → 左右
    assert ("slave_left", "follow_trajectory") in caps
    assert ("master_right", "state") in caps
    assert tx[("slave_right", "follow_trajectory")][0] == "arm.2"


def test_single_arm_machine_does_not_fabricate_the_missing_side():
    desc = _canonical_description(arm_ids=("arm.1",), handle_ids=("handle.1",))
    projected, _tx, _tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    assert ("slave_left", "follow_trajectory") in caps
    assert ("slave_right", "follow_trajectory") not in caps
    assert ("slave_right", "state") not in caps


def test_projected_pairs_share_input_schema_and_semantics():
    """平台 discovery 强校验两臂/两动作契约一致：投影出来的旧契约视图必须
    除 side/arm_role 外完全相同（源 Describe 里各实例的 input schema/semantics
    可能不同——例如统一 runtime 只给第一台臂完整 schema）。"""
    desc = _canonical_description()
    # 模拟真实 Describe：arm.2 的 action 能力只带 identity 语义、input 精简
    per_side = []
    for cap in desc.capabilities:
        if cap.instance_id == "arm.2" and cap.capability in {"move-eef-traj", "set-gripper"}:
            cap.definition.input.CopyFrom(_struct({"type": "object", "properties": {}}))
            cap.definition.semantics.CopyFrom(_struct({"arm_role": "slave", "side": "right"}))
        per_side.append(cap)
    desc.capabilities.clear()
    desc.capabilities.extend(per_side)
    projected, tx, tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    for capability in ("follow_trajectory", "set_gripper_position", "state"):
        left = caps[("slave_left", capability)]
        right = caps[("slave_right", capability)]
        assert left.definition.input == right.definition.input
        left_sem = dict(left.definition.semantics)
        right_sem = dict(right.definition.semantics)
        left_sem.pop("side"), right_sem.pop("side")
        left_sem.pop("arm_role"), right_sem.pop("arm_role")
        assert left_sem == right_sem
    # 出站仍按每一侧的真实来源翻译
    assert tx[("slave_left", "follow_trajectory")][0] == "arm.1"
    assert tx[("slave_right", "follow_trajectory")][0] == "arm.2"


def test_master_joint_action_and_native_pair_follow_are_bridged():
    """四臂解耦机型的可用路径不能在投影层被丢掉：主臂 move-joints（关节级镜像）
    与 arm-pair 的 follow-trajectory（RAP 原生对组跟随）都要进平台视图。"""
    projected, tx, tx_actions = rap_transport.project_unified(_canonical_description())
    caps = _by_key(projected)
    for side in ("left", "right"):
        joint = caps[(f"master_{side}", "move_joints")]
        assert joint.definition.profile == rap_transport.JOINT_PROFILE
        assert joint.definition.semantics["arm_role"] == "master"
        assert "joint_positions" in joint.definition.input["properties"]
        assert tx[(f"master_{side}", "move_joints")][1] == "move-joints"
    native = caps[("arm-pair", "follow_trajectory")]
    assert native.definition.profile == rap_transport.PAIR_FOLLOW_PROFILE
    groups = [set(group) for group in native.definition.semantics["target_groups"]]
    assert {"slave_left", "slave_right"} in groups
    assert {"master_left", "master_right"} in groups
    assert {"master_left", "master_right", "slave_left", "slave_right"} in groups
    assert tx[("arm-pair", "follow_trajectory")] == ("arm-pair.1", "move-eef-traj")


def test_robot_level_home_and_calibrate_are_projected_per_arm():
    """robot.1 级聚合能力（Home/Calibrate）要投影成 per-arm 视图，出站再合并回
    robot.1 的一条动作（平台 legacy 契约是 per-arm 的）。"""
    projected, tx, tx_actions = rap_transport.project_unified(_canonical_description())
    caps = _by_key(projected)
    for role in ("master", "slave"):
        for side in ("left", "right"):
            key = (f"{role}_{side}", "return_home")
            assert key in caps
            assert caps[key].definition.profile == "rap://motion/arm-home/v1"
            assert tx_actions[key] == "return_home"
            assert tx[key] == ("robot.1", "return-home")
    for side in ("left", "right"):
        key = (f"slave_{side}", "calibrate_gripper_zero")
        assert key in caps
        assert caps[key].definition.profile == "rap://motion/arm-gripper-zero/v1"
        assert tx_actions[key] == "calibrate_gripper_zero"
        assert tx[key] == ("robot.1", "calibrate")
    # Home 的目标组覆盖四臂（平台 ReturnHome 依赖 target_groups 选组）
    home = caps[("slave_left", "return_home")].definition.semantics
    assert {"master_left", "master_right", "slave_left", "slave_right"} in [
        set(group) for group in home["target_groups"]]


def test_legacy_descriptor_is_not_projected():
    legacy = pb.Description(protocol_version="2", runtime_id="legacy",
                            devices=[_device("slave_left", "arm")],
                            capabilities=[
                                _cap("slave_left", "state", "rap://state/arm/v1", "state",
                                     semantics={"arm_role": "slave", "side": "left"}),
                                _cap("slave_left", "follow_trajectory",
                                     "rap://motion/arm-ee-trajectory/v1", "action")])
    assert rap_transport._needs_projection(legacy) is False
    canonical = _canonical_description()
    assert rap_transport._needs_projection(canonical) is True


def test_rekey_passes_unknown_targets_through():
    _projected, tx, tx_actions = rap_transport.project_unified(_canonical_description())
    target = pb.TargetRef(instance_id="camera.front", capability="rgb")
    assert rap_transport._rekey(target, tx) == ("camera.front", "rgb")
    assert rap_transport._rekey(pb.TargetRef(instance_id="slave_left", capability="state"),
                                tx) == ("arm.1", "state")


def test_projection_keeps_step_limits_absent_or_exact():
    """SDK step metadata is optional and per-source: no defaults, no inheritance."""
    projected, _tx, _tx_actions = rap_transport.project_unified(_canonical_description())
    caps = _by_key(projected)
    for side in ("left", "right"):
        semantics = caps[(f"slave_{side}", "follow_trajectory")].definition.semantics
        assert "max_position_step_m" not in semantics
        assert "max_rotation_step_rad" not in semantics

    # Asymmetric sources: each side keeps only its own declared axis.
    desc = _canonical_description()
    for cap in desc.capabilities:
        if cap.capability == "move-eef-traj" and cap.instance_id == "arm.1":
            cap.definition.semantics.update({"max_position_step_m": .0123})
        if cap.capability == "move-eef-traj" and cap.instance_id == "arm.2":
            cap.definition.semantics.update({"max_rotation_step_rad": .456})
    projected, _tx, _tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    left = caps[("slave_left", "follow_trajectory")].definition.semantics
    right = caps[("slave_right", "follow_trajectory")].definition.semantics
    assert left["max_position_step_m"] == pytest.approx(.0123)
    assert "max_rotation_step_rad" not in left
    assert "max_position_step_m" not in right
    assert right["max_rotation_step_rad"] == pytest.approx(.456)

    # Right absent must not inherit the left template's declared axes.
    desc = _canonical_description()
    for cap in desc.capabilities:
        if cap.capability == "move-eef-traj" and cap.instance_id == "arm.1":
            cap.definition.semantics.update({"max_position_step_m": .0123,
                                             "max_rotation_step_rad": .456})
    projected, _tx, _tx_actions = rap_transport.project_unified(desc)
    caps = _by_key(projected)
    right = caps[("slave_right", "follow_trajectory")].definition.semantics
    assert "max_position_step_m" not in right
    assert "max_rotation_step_rad" not in right

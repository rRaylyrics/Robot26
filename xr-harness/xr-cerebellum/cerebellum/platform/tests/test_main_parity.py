"""以 origin/main 为准的原生路径契约（平台侧）。

main 线（统一注册表 / arm-home）的描述符必须继续得到与 main 相同的
execution contract、接口表、VLA 兼容判定与功能画像；分支新增的机型能力
（RoboDojo move-eef、Desktop 四臂 home、joint7）只增不改。
"""
import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct

import rap_discovery
import system0_features
import system0_requirements as req


def legacy_description():
    """main 线 EX001 形态：legacy 实例名 + arm-home + 三路相机。"""
    result = pb.Description(protocol_version="2", runtime_id="desktop-example")
    arms = ("slave_left", "slave_right")
    master = ("master_left", "master_right")

    def add(instance, capability, profile, kind, semantics=None, schema=None, output=None):
        return result.capabilities.add(
            instance_id=instance, capability=capability, verification="simulated",
            definition=pb.CapabilityDefinition(
                profile=f"rap://{profile}/v1", kind=kind,
                semantics=struct(semantics or {}), input=struct(schema or {}),
                output=struct(output or {})))

    state_semantics = {"pose_format": "xyz_xyzw", "position_unit": "m",
                       "angle_unit": "rad", "gripper_unit": "rad",
                       "reference_frame": "adapter_robot_base"}
    action_semantics = {"layout": "xyz_rpy_gripper", "position_unit": "m",
                        "angle_unit": "rad", "gripper_unit": "rad",
                        "gripper_range": [-.1, 4.0], "pausable": True,
                        "reference_frame": "adapter_robot_base",
                        "max_position_step_m": .08,
                        "max_rotation_step_rad": 1.0471975511965976,
                        "max_rate_hz": 20, "target_groups": [list(arms)]}
    for arm in arms:
        add(arm, "follow_trajectory", "motion/arm-ee-trajectory", "action",
            {**action_semantics, "side": arm.split("_")[1], "arm_role": "slave"},
            {"properties": {"interpolation": {"maximum": 20},
                            "steps": {"maxItems": 256},
                            "control_dt_s": {"minimum": .01}}})
        add(arm, "state", "state/arm", "state",
            {**state_semantics, "side": arm.split("_")[1], "arm_role": "slave"})
        add(arm, "set_gripper_position", "motion/arm-gripper-position", "action",
            {"target_groups": [list(arms)], "gripper_unit": "rad", "gripper_range": [-.1, 4.0]},
            {"properties": {"position": {"type": "number"}, "duration_s": {"type": "number"}}})
        add(arm, "calibrate_gripper_zero", "motion/arm-gripper-zero", "action",
            {"target_groups": [list(arms)]})
    for arm in (*arms, *master):
        # main 线的 return_home 是四臂目标（ALL_ARMS）；target_groups 同时声明
        # 双臂与四臂两种可驱动组。
        add(arm, "return_home", "motion/arm-home", "action",
            {"target_groups": [list(arms), [*master, *arms]]},
            {"properties": {"timeout_s": {"type": "number"}}})
    for arm in master:
        add(arm, "state", "state/arm", "state",
            {**state_semantics, "side": arm.split("_")[1], "arm_role": "master"})
        add(arm, "hand_guiding", "motion/arm-hand-guiding", "action", {})
    for name in ("front", "left_wrist", "right_wrist"):
        add(f"camera.{name}", "rgb", "vision/rgb-image", "observation")
    return result


def execute(description):
    return rap_discovery.execution_descriptor(
        {"id": "legacy", "motion_addr": "robot:50055"}, description)


def test_legacy_descriptor_keeps_main_contract_and_interfaces():
    result = execute(legacy_description())
    assert result["motion_contract"] == "rap://motion/dual-arm-ee-trajectory/v1"
    assert result["action"]["layout"] == "left_xyz_rpy_gripper,right_xyz_rpy_gripper"
    assert result["action"]["dimensions"] == 14
    assert result["state"]["pose_format"] == "xyz_xyzw"
    assert result["capabilities"]["joint_zero_available"] is True
    interfaces = set(result["interfaces"])
    assert {"ReturnHome", "SetGrippers", "CalibrateGripperZero"} <= interfaces
    assert "SetActionPaused" in interfaces
    assert [camera["id"] for camera in result["cameras"]] == [
        "camera_front", "camera_left", "camera_right"]


def test_legacy_descriptor_can_still_run_the_harrix_vla():
    result = execute(legacy_description())
    assert rap_discovery.supports_vla(result, {"transport": "harrix-msgpack"})


def test_legacy_descriptor_requirements_and_features_match_main():
    descriptor = execute(legacy_description())
    assert req.match(descriptor, "slave")["ok"]
    master = req.match(descriptor, "master")
    assert master["ok"]
    assert "hand_guiding.left" not in master["missing"]
    features = {item["id"]: item for item in
                system0_features.report({}, descriptor)["features"]}
    for feature in ("state", "camera", "run", "home", "gripper"):
        assert features[feature]["available"], feature
    assert not features["env"]["available"]


def test_robodojo_move_eef_contract_is_preserved():
    """RoboDojo 的 EEF 契约/EEF VLA 是分支的必要扩展（VLA 注册表不能存 joint14）。"""
    source = (rap_discovery.__file__)
    with open(source, encoding="utf-8") as handle:
        text = handle.read()
    assert "rap://robodojo/move-eef/v2" in text
    descriptor = {"motion_contract": "rap://robodojo/move-eef/v2",
                  "cameras": [{"id": "camera_front"}, {"id": "camera_left"},
                              {"id": "camera_right"}]}
    assert rap_discovery.supports_vla(descriptor, {"transport": "harrix-msgpack"})

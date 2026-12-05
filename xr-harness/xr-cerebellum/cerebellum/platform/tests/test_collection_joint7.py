"""Collection 关节机型（EX002）→ 平台 joint7 执行契约的通用适配测试。"""
from google.protobuf.json_format import MessageToDict

from cerebellum_robot.rap_control import _joint_slave_targets
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct
from cerebellum.platform import rap_discovery, system0_requirements
from data_sources.system0_registry import validate_descriptor


def description():
    result = pb.Description(protocol_version="2", runtime_id="joint7-test")
    result.devices.add(instance_id="robot", type="robot")
    result.devices.add(instance_id="left", type="arm", parent_id="robot")
    result.devices.add(instance_id="right", type="arm", parent_id="robot")
    result.devices.add(instance_id="camera.front", type="camera", parent_id="robot")
    for side in ("left", "right"):
        result.capabilities.add(instance_id=side, capability="state",
            definition=pb.CapabilityDefinition(profile="rap://state/arm/v1", kind="state",
                output=struct({"type": "object", "properties": {
                    "joints_pos": {"type": "array"}}}),
                semantics=struct({"side": side, "arm_role": "slave", "max_rate_hz": 20, "position_unit": "m", "pose_format": "xyz_xyzw", "gripper_unit": "rad"})))
        result.capabilities.add(instance_id=side, capability="move_joints",
            definition=pb.CapabilityDefinition(profile="rap://motion/joint-position/v1",
                kind="action", input=struct({"type": "object", "properties": {
                    "joint_positions": {"type": "array"}}}),
                output=struct({"type": "object"}),
                semantics=struct({"joint_unit": "rad"})))
        stream = result.capabilities.add(instance_id=f"camera.{side}_wrist",
            capability="rgb_stream", definition=pb.CapabilityDefinition(
                profile="rap://vision/rgb-stream/v1", kind="state"))
        stream.channels.add(transport="whep", endpoint=f"/live/{side}/whep", port=25938)
    result.capabilities.add(instance_id="camera.front", capability="rgb",
        definition=pb.CapabilityDefinition(profile="rap://vision/rgb-image/v1",
            kind="observation", summary="front"))
    return result


def test_joint7_descriptor_and_slave_match():
    desc = rap_discovery.joint7_descriptor(
        {"id": "ex002", "motion_addr": "192.0.2.1:50057"}, description())
    assert desc["kind"] == "humanoid"
    assert desc["motion_contract"] == "cerebellum.motion.v1/dual-arm-joint7"
    assert [c["id"] for c in desc["cameras"]] == ["camera_front", "camera_left", "camera_right"]
    validate_descriptor(desc, "ex002")
    assert system0_requirements.match(desc, "slave")["ok"]


def test_joint_slave_targets_keep_seven_axes_and_duration():
    config = {"outputs": ["left", "right"], "control_dt_s": 0.1}
    targets = _joint_slave_targets(config, [
        {"joints_pos": [0.1] * 7}, {"joints_pos": [-0.2] * 7}])
    assert [t.instance_id for t in targets] == ["left", "right"]
    assert [t.capability for t in targets] == ["move_joints", "move_joints"]
    assert [len(t.action["joint_positions"]) for t in targets] == [7, 7]
    assert all(t.action["duration_s"] == 0.1 for t in targets)


def test_feature_report_is_ordered_by_feature_side_capability():
    from cerebellum.platform import system0_features
    desc = rap_discovery.joint7_descriptor(
        {"id": "ex002", "motion_addr": "192.0.2.1:50057"}, description())
    report = system0_features.report({}, desc)
    by_id = {item["id"]: item for item in report["features"]}
    assert report["execution_side"] == "slave"
    assert by_id["state"]["side"] == "slave" and by_id["state"]["available"] is True
    assert by_id["camera"]["side"] == "slave" and by_id["camera"]["available"] is True
    assert by_id["run"]["side"] == "slave" and by_id["run"]["available"] is True
    # 能力事实没有的项必须如实不可用，不能因机型名字放行
    assert by_id["env"]["available"] is False
    assert by_id["recording"]["available"] is False


def test_degraded_activation_uses_live_capability_facts():
    from cerebellum.platform import system0_features
    desc = rap_discovery.joint7_descriptor(
        {"id": "ex002", "motion_addr": "192.0.2.1:50057"}, description())
    caps = desc["rap_capabilities"]
    availability = {}
    for cap in caps:
        availability[(cap["instance_id"], cap["capability"])] = "available"
    availability[("base", "odometry")] = "unavailable"
    ready, missing = system0_features.live_activation_ready(desc, availability)
    assert ready is True and missing == []
    availability[("left", "move_joints")] = "unavailable"
    ready, missing = system0_features.live_activation_ready(desc, availability)
    assert ready is False and "trajectory.left" in missing

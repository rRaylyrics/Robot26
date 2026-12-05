"""能力驱动执行适配器：EEF 轨迹 / 绝对位姿 / 关节位置，不按机型名。"""
from cerebellum_robot import motion_bridge
from cerebellum_robot.rap_control import output_targets
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct
from google.protobuf.json_format import MessageToDict
from cerebellum.platform import system0_features


def descriptor(action_profile, action_name, action_schema):
    result = pb.Description(protocol_version="2", runtime_id="adapter-test")
    result.devices.add(instance_id="robot", type="robot")
    for side in ("left", "right"):
        result.devices.add(instance_id=side, type="arm", parent_id="robot")
        result.capabilities.add(instance_id=side, capability="state",
            definition=pb.CapabilityDefinition(profile="rap://state/arm/v1", kind="state",
                output=struct({"type": "object", "properties": {"end_pose": {"type": "array"},
                    "gripper": {"type": "number"}, "joints_pos": {"type": "array"}}}),
                semantics=struct({"side": side, "arm_role": "slave", "max_rate_hz": 20,
                    "position_unit": "m", "pose_format": "xyz_xyzw", "gripper_unit": "rad"})))
        result.capabilities.add(instance_id=side, capability=action_name,
            definition=pb.CapabilityDefinition(profile=action_profile, kind="action",
                input=struct(action_schema), output=struct({"type": "object"}),
                semantics=struct({"side": side, "arm_role": "slave", "pose_format": "xyz_xyzw",
                    "layout": "xyz_rpy_gripper", "position_unit": "m", "angle_unit": "rad",
                    "gripper_unit": "rad"})))
    raw = MessageToDict(result, preserving_proto_field_name=True)
    raw["rap_capabilities"] = raw.pop("capabilities", [])
    raw["rap_devices"] = raw.pop("devices", [])
    return raw


def test_trajectory_arrival_requires_both_follower_arms():
    desc = descriptor("rap://motion/arm-ee-trajectory/v1", "follow_trajectory",
                      {"properties": {"completion": {"enum": ["commands_sent", "target_reached"]}}})
    assert motion_bridge.supports_trajectory_arrival(desc)
    trajectory = next(c for c in desc["rap_capabilities"] if c["capability"] == "follow_trajectory")
    trajectory["definition"]["input"]["properties"]["completion"]["enum"].remove("target_reached")
    assert not motion_bridge.supports_trajectory_arrival(desc)
    assert not motion_bridge.supports_trajectory_arrival({})


def test_select_adapter_by_declared_action():
    eef = descriptor("rap://motion/arm-ee-trajectory/v1", "follow_trajectory",
                     {"type": "object", "properties": {"steps": {"type": "array"}}})
    assert motion_bridge.select_adapter(eef)["id"] == "eef_trajectory"
    pose = descriptor("rap://motion/arm-ee-pose/v1", "move_eef",
                      {"type": "object", "properties": {"target_pose": {"type": "array"}}})
    assert motion_bridge.select_adapter(pose)["id"] == "absolute_pose"
    joints = descriptor("rap://motion/joint-position/v1", "move_joints",
                        {"type": "object", "properties": {"joint_positions": {"type": "array"}}})
    assert motion_bridge.select_adapter(joints)["id"] == "joint_positions"
    assert motion_bridge.describe(joints)["ok"] is True


def test_pose_feature_and_target_shape():
    pose = descriptor("rap://motion/arm-ee-pose/v1", "move_eef",
                      {"type": "object", "properties": {"target_pose": {"type": "array"}}})
    report = system0_features.report({}, pose)
    by_id = {item["id"]: item for item in report["features"]}
    assert by_id["pose_map"]["available"] is True
    config = {"outputs": ["left", "right"], "output_capabilities": ["move_eef"] * 2,
              "control_dt_s": .02, "interpolation": 0}
    targets = output_targets(config, [[.1, .2, .3, 0, 0, 0, .5], [.4, .5, .6, 0, 0, 0, .6]])
    assert [t.capability for t in targets] == ["move_eef", "move_eef"]
    assert len(targets[0].action["target_pose"]) == 7
    assert targets[0].action["gripper"] == .5


def test_joint_feature_reports_joint_mapping_only():
    joints = descriptor("rap://motion/joint-position/v1", "move_joints",
                        {"type": "object", "properties": {"joint_positions": {"type": "array"}}})
    by_id = {item["id"]: item for item in system0_features.report({}, joints)["features"]}
    assert by_id["joint_map"]["available"] is True
    assert by_id["pose_map"]["available"] is False


def test_input_modes_distinguish_handles_from_pose_joint_sources():
    from cerebellum.platform import system0_requirements
    slave_like = descriptor("rap://motion/joint-position/v1", "move_joints",
                            {"type": "object", "properties": {"joint_positions": {"type": "array"}}})
    modes = system0_requirements.input_modes(slave_like)
    assert modes["handles"] is False
    assert modes["pose_source"] is True
    assert modes["joint_source"] is True
    assert modes["default"] is None


def test_master_role_state_only_defaults_to_pose_source():
    """Mac 虚拟主臂：只有 state、但声明 arm_role=master，平台应默认姿态源。"""
    from cerebellum.platform import system0_requirements
    desc = descriptor("rap://motion/arm-ee-trajectory/v1", "follow_trajectory", {})
    for cap in desc["rap_capabilities"]:
        if cap.get("capability") == "state":
            cap["definition"]["semantics"]["arm_role"] = "master"
    modes = system0_requirements.input_modes(desc)
    assert modes["handles"] is False
    assert modes["pose_source"] is True
    assert modes["source_roles"] == ["master"]
    assert modes["default"] == "pose_source"

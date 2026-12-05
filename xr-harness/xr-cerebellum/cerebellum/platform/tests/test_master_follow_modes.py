"""主从跟随路径解析：native / 平台姿态级 / 平台关节级 / 不可用。

按用户定义：角色是应用层的事实，机器只提供能力事实。只要存在任一可执行路径
（RAP 声明原生对组跟随、主臂有姿态级动作、或主臂有 move-joints + 从臂有
joints_pos），就不能判「主从跟随不可用」。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import system0_requirements as req  # noqa: E402


def _cap(instance, capability, kind, profile, *, semantics=None, input_props=None,
         output_props=None):
    return {
        "instance_id": instance, "capability": capability,
        "definition": {"kind": kind, "profile": profile,
                       "semantics": semantics or {},
                       "input": {"type": "object", "properties": input_props or {}},
                       "output": {"type": "object", "properties": output_props or {}}},
    }


def _arm_state(instance, role, side):
    return _cap(instance, "state", "state", "rap://state/arm/v1",
                semantics={"arm_role": role, "side": side, "pose_format": "xyz_xyzw",
                           "position_unit": "m", "angle_unit": "rad",
                           "gripper_unit": "rad", "reference_frame": "robot_base",
                           "max_rate_hz": 20},
                output_props={"end_pose": {"type": "array"},
                              "joints_pos": {"type": "array"},
                              "gripper": {"type": "number"}})


def _pose_action(instance, role, side):
    return _cap(instance, "follow_trajectory", "action",
                "rap://motion/arm-ee-trajectory/v1",
                semantics={"arm_role": role, "side": side,
                           "layout": "xyz_rpy_gripper", "position_unit": "m",
                           "angle_unit": "rad", "gripper_unit": "rad",
                           "reference_frame": "robot_base",
                           "max_position_step_m": 0.08,
                           "max_rotation_step_rad": 1.0,
                           "target_groups": [[f"{role}_left", f"{role}_right"]],
                           "synchronous_targets": True},
                input_props={"steps": {"type": "array"},
                             "control_dt_s": {"type": "number", "minimum": 0.005},
                             "interpolation": {"type": "integer", "maximum": 20}})


def _joint_action(instance, side):
    return _cap(instance, "move_joints", "action",
                "rap://motion/arm-joint-trajectory/v1",
                semantics={"arm_role": "master", "side": side,
                           "joint_mapping": "identity_assumed"},
                input_props={"joint_positions": {"type": "array"},
                             "steps": {"type": "integer", "minimum": 1},
                             "gripper": {"type": "number"}})


def _pair_follow(instance="arm-pair", groups=None):
    return _cap(instance, "follow_trajectory", "action",
                req.PAIR_FOLLOW_PROFILE,
                semantics={"target_groups": groups or [
                    ["slave_left", "slave_right"],
                    ["master_left", "master_right"],
                    ["master_left", "master_right", "slave_left", "slave_right"]]},
                input_props={"steps": {"type": "array"}})


def _descriptor(runtime_id, caps, devices=None):
    return {"runtime_id": runtime_id,
            "rap_devices": devices or [],
            "rap_capabilities": caps}


def _master_only_joints(runtime_id="master-rig"):
    return _descriptor(runtime_id, [
        _arm_state("master_left", "master", "left"),
        _arm_state("master_right", "master", "right"),
        _joint_action("master_left", "left"),
        _joint_action("master_right", "right"),
    ])


def _slave_arms(runtime_id="slave-rig"):
    return _descriptor(runtime_id, [
        _arm_state("slave_left", "slave", "left"),
        _arm_state("slave_right", "slave", "right"),
    ])


def test_joint_level_mirror_is_a_platform_fallback_not_unavailable():
    master = _master_only_joints()
    slave = _slave_arms()
    result = req.follow_modes(master, slave)
    assert result["mode"] == "platform_joint"
    assert "platform_joint" in result["modes"]
    assert result["warnings"]  # 同构假设要如实写出来
    assert "follow.available" not in result["missing"]
    assert req.master_follow_supported(master, slave) is True


def test_pose_level_path_wins_over_joint_level():
    master = _descriptor("master-rig", [
        _arm_state("master_left", "master", "left"),
        _arm_state("master_right", "master", "right"),
        _pose_action("master_left", "master", "left"),
        _pose_action("master_right", "master", "right"),
        _joint_action("master_left", "left"),
        _joint_action("master_right", "right"),
    ])
    result = req.follow_modes(master, _slave_arms())
    assert result["mode"] == "platform_pose"
    assert result["modes"][:2] == ["platform_pose", "platform_joint"]


def test_bimanual_pose_follow_needs_both_source_arms():
    master = _descriptor('master-rig', [
        _arm_state('master_left','master','left'),
        _arm_state('master_right','master','right'),
        _pose_action('master_left','master','left'),
        _pose_action('master_right','master','right')])
    single = _descriptor('single',[_arm_state('slave_left','slave','left')])
    result = req.follow_modes(master,single)
    assert result['mode'] is None
    assert 'pose_source.state.right' in result['missing']


def test_native_pair_follow_is_preferred_on_the_same_runtime():
    caps = [
        _arm_state("master_left", "master", "left"),
        _arm_state("master_right", "master", "right"),
        _arm_state("slave_left", "slave", "left"),
        _arm_state("slave_right", "slave", "right"),
        _pair_follow(),
    ]
    machine = _descriptor("ex001-desktop", caps)
    result = req.follow_modes(machine, machine)
    assert result["mode"] == "native"
    assert result["same_runtime"] is True


def test_cross_machine_cannot_use_pair_native_but_can_use_platform_paths():
    master = _master_only_joints("master-rig")
    slave = _slave_arms("slave-rig")
    result = req.follow_modes(master, slave)
    assert result["same_runtime"] is False
    assert result["mode"] == "platform_joint"
    native = next(item for item in result["requirements"] if item["key"] == "native.follow")
    assert native["satisfied"] is False


def test_no_readable_or_commandable_path_reports_missing_reasons():
    master = _descriptor("master-rig", [_arm_state("master_left", "master", "left")])
    slave = _slave_arms()
    result = req.follow_modes(master, slave)
    assert result["mode"] is None
    assert "follow.available" in result["missing"]
    assert "joints.right" in result["missing"]


def test_same_runtime_flag_must_come_from_connection_identity():
    """两台同型号统一 RAP 的 runtime_id 相同；平台必须显式传 same_runtime=False，
    否则会把另一台机器当成同机并误用原生对组跟随。"""
    caps = [_arm_state("master_left", "master", "left"),
            _arm_state("master_right", "master", "right"),
            _pair_follow()]
    machine = _descriptor("ex001-desktop", caps)
    other = _descriptor("ex001-desktop", caps)
    assert req.follow_modes(machine, machine)["mode"] == "native"
    cross = req.follow_modes(machine, other, same_runtime=False)
    assert cross["same_runtime"] is False
    assert cross["mode"] != "native"

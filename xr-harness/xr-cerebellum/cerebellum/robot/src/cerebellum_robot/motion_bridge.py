"""能力驱动的执行适配器选择：平台不按机型名决定如何驱动从端。

从端 RAP MAP 声明的动作能力决定适配器：

- ``follow_trajectory`` → EEF 轨迹适配器（一次多步轨迹）
- ``move_eef``         → 绝对位姿适配器（target_pose）
- ``move_joints``      → 关节位置适配器（joint_positions）

主端只需提供可读的左右臂 state（位姿或关节）；平台负责把动作转成从端
声明的 schema。没有对应动作能力的组合必须如实拒绝，不隐式降级。
"""
from __future__ import annotations

from .rap_arm_mapping import role_caps

ADAPTERS = {
    "eef_trajectory": {
        "id": "eef_trajectory", "label": "EEF 轨迹",
        "capability": "follow_trajectory", "action": "multi_step_pose",
    },
    "absolute_pose": {
        "id": "absolute_pose", "label": "绝对位姿",
        "capability": "move_eef", "action": "target_pose",
    },
    "joint_positions": {
        "id": "joint_positions", "label": "关节位置",
        "capability": "move_joints", "action": "joint_positions",
    },
}

SERIAL_POSE_CONTRACT = 'cerebellum.motion.v1/dual-arm-serial-eef'


def serial_pose_adapter(descriptor):
    """An actual per-row EEF writer, distinct from a dense trajectory service."""
    if _pair(descriptor, 'follow_trajectory'):
        return None
    pair = _pair(descriptor, 'move_eef')
    if not pair:
        return None
    for cap in pair:
        definition=cap.get('definition') or {}
        semantics={**(definition.get('semantics') or {}),**(cap.get('parameters') or {})}
        fields=(definition.get('input') or {}).get('properties') or {}
        pose=fields.get('target_pose') or {}
        if (definition.get('access','write')!='write' or semantics.get('pose_format')!='xyz_xyzw' or semantics.get('position_unit')!='m'
                or not semantics.get('reference_frame') or pose.get('minItems')!=7 or pose.get('maxItems')!=7
                or semantics.get('gripper_unit')!='normalized_0_1' or semantics.get('gripper_range')!=[0,1]
                or 'commands_sent' not in fields.get('completion',{}).get('enum',[])
                or 'gripper' not in fields):
            return None
    return {'id':'serial_pose','targets':pair,'rtc':False,
            'timing':'one native pose operation per row; native control interval, not a dense RTC timebase'}


def supports_trajectory_arrival(descriptor):
    pair = _pair(descriptor, 'follow_trajectory')
    if not pair:
        return False
    for cap in pair:
        properties = cap['definition'].get('input', {}).get('properties', {})
        if 'target_reached' not in properties.get('completion', {}).get('enum', []):
            return False
    return True


def _pair(descriptor, capability):
    caps = role_caps(descriptor, "slave").get(("action", capability), {}) or {}
    pair = [caps.get(side) for side in ("left", "right")]
    return pair if all(pair) else []


def select_adapter(slave_descriptor):
    """按从端声明的能力返回适配器元数据；不猜机型、不跨能力降级。"""
    for capability, adapter_id in (
            ("follow_trajectory", "eef_trajectory"),
            ("move_eef", "absolute_pose"),
            ("move_joints", "joint_positions")):
        pair = _pair(slave_descriptor, capability)
        if pair:
            return {**ADAPTERS[adapter_id], "targets": pair}
    return None


def describe(slave_descriptor):
    adapter = select_adapter(slave_descriptor)
    if adapter is None:
        return {"ok": False, "error": "slave declares no supported action adapter"}
    return {"ok": True, **{key: adapter[key] for key in ("id", "label", "capability", "action")}}

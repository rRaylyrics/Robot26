"""RAP wire transport for the platform's existing task and observation models.

Connection negotiates RAP v2/v3 on the network. motion_pb2 remains an internal
data model; device execution stays in the selected RAP service.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import math
import os
import queue
import re
import threading
import time
import uuid

import grpc

from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct
from google.protobuf.empty_pb2 import Empty

from . import motion_pb2 as model
from .rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from .platform_observations import ObservationClientError
from .rap_desktop import STATE_PROFILES, HOME_PROFILES


def _rtc_read_timed_out(exc):
    if isinstance(exc, ObservationClientError):
        return exc.code in ("status_deadline_exceeded", "deadline_exceeded")
    return isinstance(exc, grpc.RpcError) and exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED


def _state_gripper_metadata(capability):
    semantics = MessageToDict(capability.definition.semantics)
    # This exact, published normalization statement defines the feedback
    # domain on the official contract. Recognize its declared meaning; never
    # infer it from model identity, joint ranges or observed numeric values.
    normalized = ('official normalized gripper target: 0 closed, 1 open; '
                  'the official action manager maps it to its raw joint range')
    if semantics.get('gripper_normalization') == normalized:
        semantics = dict(semantics)
        semantics.setdefault('gripper_range',[0,1])
        semantics.setdefault('gripper_unit','normalized_0_1')
    return semantics

CAMERAS = {name: pb.TargetRef(instance_id=device, capability=capability)
           for name, device, capability in (("camera_front", "camera.front", "rgb"),
               ("camera_left", "camera.left_wrist", "rgb"), ("camera_right", "camera.right_wrist", "rgb"),
               ("depth", "camera.front", "depth"))}

_CAMERA_ROLE_SLOTS = {
    "primary_front_view": "camera_front", "front_view": "camera_front",
    "head": "camera_front", "front": "camera_front", "face": "camera_front",
    "left_wrist_view": "camera_left", "left_wrist": "camera_left",
    "right_wrist_view": "camera_right", "right_wrist": "camera_right",
}
_CAMERA_SLOT_ORDER = ("camera_front", "camera_left", "camera_right")


def _camera_slot(instance_id, semantics):
    # `role` is the published view slot; `view` is the same fact on the device
    # node for adapters that keep capability bodies free of per-instance values.
    role = semantics.get("role") or semantics.get("view")
    if isinstance(role, list):
        role = next((item for item in role if isinstance(item, str)), None)
    if isinstance(role, str):
        slot = _CAMERA_ROLE_SLOTS.get(role)
        if slot:
            return slot
    token = str(instance_id or "").rsplit(".", 1)[-1].lower()
    if "left" in token or token in ("wrist_left", "wrist1"):
        return "camera_left"
    if "right" in token or token in ("wrist_right", "wrist2"):
        return "camera_right"
    if "front" in token or "face" in token or "head" in token:
        return "camera_front"
    return None


def camera_targets(description, *, rgb_only=True):
    """Map declared RGB observations to the platform's canonical view names.

    A machine with one camera is valid: its single RGB capability becomes
    ``camera_front``. With two or three cameras the declared role/name selects
    the slot; the first camera is promoted to front when none declares it.
    """
    devices = {d.instance_id: d for d in description.devices}
    entries = []
    depth = None
    for cap in description.capabilities:
        if cap.definition.kind != "observation":
            continue
        if cap.capability == "depth":
            if not rgb_only and cap.instance_id.startswith("camera.front"):
                depth = pb.TargetRef(instance_id=cap.instance_id, capability="depth")
            continue
        if cap.capability != "rgb":
            continue
        device = devices.get(cap.instance_id)
        if device is not None and device.type == "camera_group":
            continue
        message = getattr(device, "semantics", None) if device is not None else None
        semantics = MessageToDict(message) if message is not None else {}
        semantics.update(MessageToDict(cap.definition.semantics))
        slot = _camera_slot(cap.instance_id, semantics)
        entries.append((slot, cap))
    if not entries:
        return {name: target for name, target in CAMERAS.items()
                if not rgb_only or name != "depth"}
    if len(entries) == 1:
        slots = {"camera_front": entries[0][1]}
    else:
        slots = {}
        for slot, cap in entries:
            if slot is None or slot in slots:
                slot = next((name for name in _CAMERA_SLOT_ORDER if name not in slots), None)
            if slot is not None:
                slots[slot] = cap
        if "camera_front" not in slots:
            first = entries[0][1]
            slots = {name: cap for name, cap in slots.items() if cap is not first}
            slots["camera_front"] = first
    result = {name: pb.TargetRef(instance_id=cap.instance_id, capability=cap.capability)
              for name, cap in slots.items()}
    if depth is not None:
        result["depth"] = depth
    return result
SLAVE_ARMS = ("slave_left", "slave_right")
ALL_ARMS = ("master_left", "master_right", *SLAVE_ARMS)
ARM_STATE_TARGETS = [pb.TargetRef(instance_id=arm, capability="state") for arm in SLAVE_ARMS]
_ARM_ROLES = ("master", "slave")
_ARM_SIDES = ("left", "right")


#: Frozen v2 Desktop IDs and their role/side.  New declarations publish kind
#: IDs with device semantics; this table exists only to keep saved cards and
#: historical Describes readable, and must never be extended for a new machine.
_LEGACY_ARM_IDS = {
    "master_left": ("master", "left"),
    "master_right": ("master", "right"),
    "slave_left": ("slave", "left"),
    "slave_right": ("slave", "right"),
    "left": (None, "left"),
    "right": (None, "right"),
    "arm_left": (None, "left"),
    "arm_right": (None, "right"),
}


def arm_identity(instance_id, semantics=None):
    """Resolve (arm_role, side) for one capability instance.

    Declared semantics are authoritative.  Only the frozen v2 Desktop IDs are
    mapped explicitly; no new identity is derived from an entity name.
    Non-arm instances return (None, None).
    """
    declared = dict(semantics or {})
    role = declared.get("arm_role")
    side = declared.get("side")
    if role in _ARM_ROLES and side in _ARM_SIDES:
        return role, side
    if side in _ARM_SIDES:
        return None, side
    return _LEGACY_ARM_IDS.get(str(instance_id or ""), (None, None))


def capability_key(value):
    return f"{value.instance_id}.{value.capability}"


def validate_read_targets(targets):
    if (not isinstance(targets, list) or len(targets) > 64
            or any(not isinstance(t, dict) or set(t) != {"instance_id", "capability"}
                   or any(not isinstance(v, str) or not v.strip() for v in t.values())
                   or "." in t["capability"] for t in targets)):
        raise ValueError("targets must contain instance_id/capability pairs")
    if len({(t["instance_id"], t["capability"]) for t in targets}) != len(targets):
        raise ValueError("duplicate targets")


def action_targets(capability, actions):
    return [dict(instance_id=device, capability=capability, action=action)
            for device, action in actions.items()]


def trajectory_targets(action):
    if any(len(row) != 14 for row in action["steps"]):
        raise ValueError("platform trajectory rows must contain 14 values")
    return action_targets("follow_trajectory", {
        arm: {**action, "steps": [row[offset:offset + 7] for row in action["steps"]]}
        for arm, offset in zip(SLAVE_ARMS, (0, 7))})


def struct(value):
    return ParseDict(value, Struct())


# ── RAP MAP 规范化解析 / 旧契约投影（2026-11-01 重写）────────────────────
# 依据 rap-runtime 的 `docs/map`（kinds + profiles）与 Describe 的 semantics：
# 平台只按「契约 profile + 角色/side」解析，**不写死机型实例名**。
# EX001 的 slave 臂叫 arm.1/arm.2、主端叫 handle.1/handle.2（kind input-device）；
# 换一台机（arm.3/arm.4、单臂、机器人名字不同）也一样能解析。
# 优先顺序：semantics.role/arm_role + semantics.side → 设备树 type → 实例名 token。
# 旧契约 runtime 不需要投影（_needs_projection=False，原样使用）。
_ARM_ROLES = ("master", "slave")
_ARM_SIDES = ("left", "right")

#: RAP MAP 的 profile → 平台内部能力族（families）。旧契约 profile 是兼容别名。
_PROFILE_FAMILY = {
    "rap://arm-state/v1": "state",
    "rap://state/arm/v1": "state",
    "rap://dual-arm-state/v1": "dual_state",
    "rap://move-eef-traj/v1": "trajectory",
    "rap://follow-trajectory/v1": "trajectory",
    "rap://motion/arm-ee-trajectory/v1": "trajectory",
    "rap://move-joints/v1": "joints",
    "rap://follow-trajectory/v1": "pair_follow",
    "rap://set-gripper/v1": "gripper",
    "rap://gripper-move/v1": "gripper",
    "rap://motion/arm-gripper-position/v1": "gripper",
    "rap://calibrate/v1": "calibrate",
    "rap://return-home/v1": "return_home",
    "rap://rgb-image/v1": "rgb",
    "rap://vision/rgb-image/v1": "rgb",
    "rap://depth-image/v1": "depth",
}
_LEGACY_PROFILES = {
    "rap://state/arm/v1",
    "rap://motion/arm-ee-trajectory/v1",
    "rap://motion/arm-gripper-position/v1",
    "rap://vision/rgb-image/v1",
}
_CAPABILITY_FAMILY = {
    "state": "state",
    "follow_trajectory": "trajectory",
    "set_gripper_position": "gripper",
    "calibrate_gripper_zero": "calibrate",
    "return_home": "return_home",
    "rgb": "rgb",
    "depth": "depth",
}
#: 平台内部为「主从跟随」新增的两条契约（RAP MAP 的 profile 在平台内的投影名）：
#: - 关节级镜像：从臂 joints_pos → 主臂 move-joints（四个臂解耦后主臂唯一可被
#:   命令的姿态入口）；
#: - 原生对组跟随：RAP 自己在 arm-pair 上声明 follow-trajectory/v1，并用
#:   target_groups 指明哪些臂对/四臂混合组可以被一键驱动。
PAIR_FOLLOW_PROFILE = "rap://motion/arm-pair-follow/v1"
JOINT_PROFILE = "rap://motion/arm-joint-trajectory/v1"
#: 回位（关节归零）的两份原生契约：collection Desktop 四臂用前者的 duration_s，
#: main 线/统一注册表用后者的 timeout_s + target_groups。两者互斥、不可混用过滤。
DESKTOP_HOME_PROFILE = "rap://motion/desktop-four-arm-home/v1"
ARM_HOME_PROFILE = "rap://motion/arm-home/v1"
_PROFILES = {"arm_state": "rap://arm-state/v1",
             "arm_state_legacy": "rap://state/arm/v1",
             "traj": "rap://move-eef-traj/v1",
             "traj_legacy": "rap://motion/arm-ee-trajectory/v1",
             "gripper_move": "rap://set-gripper/v1",
             "gripper_move_legacy": "rap://motion/arm-gripper-position/v1",
             "rgb": "rap://rgb-image/v1",
             "rgb_legacy": "rap://vision/rgb-image/v1",
             "home_legacy": "rap://motion/arm-home/v1",
             "calibrate_legacy": "rap://motion/arm-gripper-zero/v1"}

#: 平台旧契约里主/从臂的实例名（平台内部约定，出站时翻译回真实实例）。
_LEGACY_ARM = {(role, side): f"{role}_{side}" for role in _ARM_ROLES for side in _ARM_SIDES}
#: 旧契约相机实例名 → 规范化相机名（platform CAMERAS 用）。
_LEGACY_CAMERA = {"front": "camera.front", "left": "camera.left_wrist",
                  "right": "camera.right_wrist"}


def _capability_family(cap):
    """能力族：profile 优先（RAP MAP），其次按能力名（旧契约）。"""
    profile = str(getattr(cap.definition, "profile", "") or "")
    family = _PROFILE_FAMILY.get(profile)
    if family:
        return family, profile
    family = _CAPABILITY_FAMILY.get(str(getattr(cap, "capability", "") or ""))
    return family, profile


def _capability_semantics(cap):
    try:
        if cap.definition.HasField("semantics"):
            return MessageToDict(cap.definition.semantics)
    except (ValueError, TypeError):
        pass
    return {}


def _device_map(description):
    return {device.instance_id: {"type": str(device.type or "").lower(),
                                 "parent_id": device.parent_id}
            for device in description.devices}


def _resolve_role_side(cap, devices):
    """Resolve (arm_role, side) from semantics → device type → id tokens.

    RAP MAP 把 role/side 定义在实例参数里（machine.yaml `instances[*].params`），
    Describe 通常随 semantics 下发；没下发时用设备 kind（arm / input-device）和
    实例名 token 兜底，仍然与具体机型无关。
    """
    semantics = _capability_semantics(cap)
    role = semantics.get("arm_role") or semantics.get("role")
    side = semantics.get("side")
    if role in _ARM_ROLES and side in _ARM_SIDES:
        return role, side
    device_type = (devices.get(cap.instance_id) or {}).get("type", "")
    if role not in _ARM_ROLES:
        if device_type == "arm":
            role = "slave"
        elif device_type in {"input-device", "handle", "leader"}:
            role = "master"
    tokens = [token for token in re.split(r"[._/\-]", str(cap.instance_id).lower()) if token]
    if role not in _ARM_ROLES:
        if any(token in {"master", "leader", "handle"} for token in tokens):
            role = "master"
        elif "slave" in tokens or "arm" in tokens:
            role = "slave"
    if side not in _ARM_SIDES:
        for token in reversed(tokens):
            if token in _ARM_SIDES:
                side = token
                break
            if token in {"1", "left", "l"}:
                side = "left"
                break
            if token in {"2", "right", "r"}:
                side = "right"
                break
    return role, side


def _camera_name(cap, family):
    tokens = [token for token in re.split(r"[._/\-]", str(cap.instance_id).lower()) if token]
    for token in tokens:
        if token in _LEGACY_CAMERA:
            name = _LEGACY_CAMERA[token]
            return "depth" if family == "depth" else name
        if token in {"front", "head", "primary", "chassis", "forward"}:
            return "depth" if family == "depth" else "camera.front"
    return None


def _needs_projection(description):
    """Project the historical v2 MAP ABI; v3 keeps its native declarations."""
    if description.protocol_version != "2":
        return False
    profiles = {str(getattr(cap.definition, "profile", "") or "")
                for cap in description.capabilities}
    return bool({profile for profile in profiles
                 if profile in _PROFILE_FAMILY and profile not in _LEGACY_PROFILES})


def _legacy_input(schema, *, steps_items=7):
    """把统一 profile 的 input schema 补成平台旧契约要求的形状（JSON 可序列化）。"""
    schema = MessageToDict(schema)
    properties = dict(schema.get("properties") or {})
    steps = dict(properties.get("steps") or {})
    steps.setdefault("type", "array")
    steps["items"] = {"type": "array", "minItems": steps_items, "maxItems": steps_items}
    steps.setdefault("maxItems", 1000)
    properties["steps"] = steps
    control_dt = dict(properties.get("control_dt_s") or {"type": "number"})
    control_dt.setdefault("minimum", 0.005)
    properties["control_dt_s"] = control_dt
    interp = dict(properties.get("interpolation") or {"type": "integer"})
    interp.setdefault("maximum", 20)
    properties["interpolation"] = interp
    properties.setdefault("completion", {"type": "string",
                                         "enum": ["target_reached", "commands_sent"]})
    return {"type": "object", "properties": properties,
            "required": [name for name in ("steps", "control_dt_s", "completion")
                         if name in properties]}


def project_unified(description):
    """canonical Description → (旧契约 Description, 出站 target 翻译表)。

    投影表按「角色/side」建，实例名不参与判断：任何机型只要能解析出
    主/从臂与 side，就得到平台认识的 ``{role}_{side}`` 视图；出站时用
    ``tx`` 把 ``(legacy_instance, legacy_capability)`` 翻回真实实例/能力。
    未桥接的能力不伪造（例如 hand-guiding 缺失就让平台如实显示）。
    """
    devices = _device_map(description)
    groups = {}
    cameras = {}
    pair_follows = []
    robot_home = None       # robot.1 return-home（semantics.arms 覆盖全部四臂）
    robot_calibrate = None  # robot.1 calibrate（required_instances 覆盖从臂）
    for cap in description.capabilities:
        family, _profile = _capability_family(cap)
        if family in {"state", "trajectory", "gripper", "joints", "calibrate", "return_home"}:
            role, side = _resolve_role_side(cap, devices)
            if role is None or side is None:
                # robot 级聚合动作（Home/Calibrate）没有 side：单独收，后面投影成
                # per-arm 视图并在出站时合并回 robot.1 的一条动作。
                semantics = _capability_semantics(cap)
                if family == "return_home" and semantics.get("arms"):
                    robot_home = robot_home or cap
                elif family == "calibrate" and semantics.get("required_instances"):
                    robot_calibrate = robot_calibrate or cap
                continue
            if family == "state" and not (
                    {"end_pose", "joints_pos"}
                    & set((MessageToDict(cap.definition.output).get("properties") or {}))):
                # 同一侧可能同时声明「臂 state」和「夹爪 state」（gripper.1 也带
                # arm_role/side）；平台的 {role}_{side}.state 必须是臂状态，
                # 否则会被夹爪的 position/force_n 覆盖掉 end_pose/joints_pos。
                continue
            groups.setdefault((role, side), {})[family] = cap
        elif family == "pair_follow":
            pair_follows.append(cap)
        elif family in {"rgb", "depth"}:
            name = _camera_name(cap, family)
            if name:
                cameras.setdefault((name, family), cap)

    tx = {}
    tx_actions = {}
    items = []
    projected_devices = []
    for device in description.devices:
        projected_devices.append(pb.Device(instance_id=device.instance_id,
                                           type=device.type, parent_id=device.parent_id))

    def emit(legacy_instance, capability, profile, *, summary, kind, source,
             semantics_extra=None, input_schema=None, replace_semantics=False,
             tx_action=None):
        semantics = ({} if replace_semantics else dict(_capability_semantics(source)))
        semantics.update(semantics_extra or {})
        items.append(pb.CapabilityInstance(
            instance_id=legacy_instance, capability=capability,
            definition=pb.CapabilityDefinition(
                profile=profile, summary=summary, kind=kind,
                input=(struct(input_schema) if input_schema is not None else source.definition.input),
                output=source.definition.output, semantics=struct(semantics))))
        tx[(legacy_instance, capability)] = (source.instance_id, source.capability)
        if tx_action is not None:
            tx_actions[(legacy_instance, capability)] = tx_action

    # 平台 discovery 对 state/trajectory 的单位/参考系有硬校验；RAP MAP 里这些
    # 是 arm kind 的必填参数，Describe 一般会带。缺省时用规范默认值补齐（同一台
    # 机器的两臂/动作必须一致，否则平台会拒绝），不是按机型猜。
    unit_defaults = {"pose_format": "xyz_xyzw", "position_unit": "m",
                     "angle_unit": "rad", "gripper_unit": "rad",
                     "reference_frame": "robot_base"}
    canonical_state_semantics = {}
    for families in groups.values():
        if "state" in families:
            canonical_state_semantics = dict(_capability_semantics(families["state"]))
            break
    for key, value in unit_defaults.items():
        canonical_state_semantics.setdefault(key, value)

    # 1) 双臂 state：canonical 侧每台臂一枚，投影成 {role}_{side}.state
    for (role, side), families in sorted(groups.items()):
        state = families.get("state")
        if state is None:
            continue
        legacy = _LEGACY_ARM[(role, side)]
        semantics = {**canonical_state_semantics, "side": side, "arm_role": role}
        emit(legacy, "state", _PROFILES["arm_state_legacy"],
             summary=f"{role} arm state", kind="state", source=state,
             semantics_extra=semantics, replace_semantics=True)

    # 2) 从臂执行能力：轨迹 / 夹爪，动作目标仍是双从臂（平台一次发两臂）
    slave_sides = [side for (role, side) in groups if role == "slave"]
    template_traj = next((groups[("slave", side)]["trajectory"] for side in slave_sides
                          if "trajectory" in groups[("slave", side)]), None)
    template_gripper = next((groups[("slave", side)]["gripper"] for side in slave_sides
                             if "gripper" in groups[("slave", side)]), None)
    if template_traj is not None:
        base_semantics = _capability_semantics(template_traj)
        base_semantics.update(
            layout="xyz_rpy_gripper",
            position_unit=base_semantics.get("position_unit", "m"),
            angle_unit=base_semantics.get("angle_unit", "rad"),
            reference_frame=base_semantics.get("reference_frame",
                                               canonical_state_semantics.get("reference_frame")),
            pose_format=base_semantics.get("pose_format", "xyz_rpy"),
            gripper_unit="rad", gripper_range=base_semantics.get("gripper_range", [-0.1, 4.0]),
            target_groups=[["slave_left", "slave_right"]],
        )
        common_semantics = dict(base_semantics)
        for key in ("max_position_step_m", "max_rotation_step_rad"):
            common_semantics.pop(key, None)
        for side in slave_sides:
            source = groups[("slave", side)].get("trajectory")
            if source is None:
                continue
            arm_semantics = dict(common_semantics)
            source_semantics = _capability_semantics(source)
            for key in ("max_position_step_m", "max_rotation_step_rad"):
                if key in source_semantics:
                    arm_semantics[key] = source_semantics[key]
            emit(_LEGACY_ARM[("slave", side)], "follow_trajectory", _PROFILES["traj_legacy"],
                 summary=f"slave arm trajectory ({side})", kind="action",
                 source=source,
                 input_schema=_legacy_input(template_traj.definition.input),
                 semantics_extra={**arm_semantics, "side": side, "arm_role": "slave"},
                 replace_semantics=True)
    if template_gripper is not None:
        base_semantics = _capability_semantics(template_gripper)
        base_semantics.setdefault("target_groups", [["slave_left", "slave_right"]])
        for side in slave_sides:
            source = groups[("slave", side)].get("gripper")
            if source is None:
                continue
            emit(_LEGACY_ARM[("slave", side)], "set_gripper_position",
                 _PROFILES["gripper_move_legacy"],
                 summary=f"slave arm gripper ({side})", kind="action",
                 source=source, input_schema=MessageToDict(template_gripper.definition.input),
                 semantics_extra={**base_semantics, "side": side, "arm_role": "slave"},
                 replace_semantics=True)

    # 2.5) 主臂关节动作：handle 只暴露 move-joints；主从跟随（镜像）要用它
    template_joints = next((groups[("master", side)]["joints"] for side in ("left", "right")
                            if ("master", side) in groups and "joints" in groups[("master", side)]), None)
    if template_joints is not None:
        joint_schema = MessageToDict(template_joints.definition.input)
        for side in ("left", "right"):
            source = groups.get(("master", side), {}).get("joints")
            if source is None:
                continue
            emit(_LEGACY_ARM[("master", side)], "move_joints", JOINT_PROFILE,
                 summary=f"master arm joints ({side})", kind="action", source=source,
                 input_schema=joint_schema,
                 semantics_extra={"side": side, "arm_role": "master",
                                  "joint_mapping": "identity_assumed"},
                 replace_semantics=True)

    # 2.6) 原生对组跟随：arm-pair 的 follow-trajectory/v1 + target_groups
    #      （目标组在投影里换成平台的 {role}_{side} 名字，出站按 tx 翻回真实实例）。
    if pair_follows:
        instance_to_legacy = {}
        for (role, side), families in groups.items():
            for family in ("state", "joints", "trajectory", "gripper"):
                cap = families.get(family)
                if cap is not None:
                    instance_to_legacy.setdefault(cap.instance_id, _LEGACY_ARM[(role, side)])
        template_pair = pair_follows[0]
        pair_semantics = _capability_semantics(template_pair)
        raw_groups = pair_semantics.get("target_groups") or []
        legacy_groups = [[instance_to_legacy.get(name, name) for name in group]
                         for group in raw_groups]
        pair_semantics.update(
            layout="xyz_rpy_gripper",
            position_unit=pair_semantics.get("position_unit", "m"),
            angle_unit=pair_semantics.get("angle_unit", "rad"),
            reference_frame=pair_semantics.get("reference_frame",
                                               canonical_state_semantics.get("reference_frame")),
            target_groups=legacy_groups)
        emit("arm-pair", "follow_trajectory", PAIR_FOLLOW_PROFILE,
             summary="native arm-pair follow trajectory", kind="action",
             source=template_pair,
             input_schema=MessageToDict(template_pair.definition.input),
             semantics_extra=pair_semantics, replace_semantics=True)

    # 3) 相机：canonical 的 rgb/depth 投影到平台认识的 camera.* 实例名
    for (name, family), cap in sorted(cameras.items()):
        legacy_instance = name
        capability = "depth" if family == "depth" else "rgb"
        emit(legacy_instance, capability, _PROFILES["rgb_legacy"],
             summary=cap.definition.summary, kind=cap.definition.kind or "observation",
             source=cap)

    # 4) robot 级聚合动作 → per-arm 视图（出站合并回 robot.1 的一条动作）
    sorted_arms = sorted(groups)
    if robot_home is not None and sorted_arms:
        all_legacy = [_LEGACY_ARM[(role, side)] for role, side in sorted_arms]
        home_semantics = _capability_semantics(robot_home)
        home_semantics.update(target_groups=[all_legacy], synchronous_targets=True)
        home_schema = {"type": "object", "properties": {"duration_s": {"type": "number"}}}
        for role, side in sorted_arms:
            legacy = _LEGACY_ARM[(role, side)]
            emit(legacy, "return_home", _PROFILES["home_legacy"],
                 summary=f"{role} arm return home", kind="action", source=robot_home,
                 input_schema=home_schema,
                 semantics_extra={**home_semantics, "side": side, "arm_role": role},
                 replace_semantics=True, tx_action="return_home")
    if robot_calibrate is not None:
        slave_legacy = [_LEGACY_ARM[("slave", side)] for side in ("left", "right")
                        if ("slave", side) in groups]
        if slave_legacy:
            calibrate_semantics = _capability_semantics(robot_calibrate)
            calibrate_semantics.update(target_groups=[slave_legacy],
                                       synchronous_targets=True)
            calibrate_schema = {"type": "object",
                                "properties": {"target": {"type": "string"}}}
            for side in ("left", "right"):
                if ("slave", side) not in groups:
                    continue
                legacy = _LEGACY_ARM[("slave", side)]
                emit(legacy, "calibrate_gripper_zero", _PROFILES["calibrate_legacy"],
                     summary=f"slave {side} gripper zero calibration", kind="action",
                     source=robot_calibrate, input_schema=calibrate_schema,
                     semantics_extra={**calibrate_semantics, "side": side,
                                      "arm_role": "slave"},
                     replace_semantics=True, tx_action="calibrate_gripper_zero")

    projected = pb.Description(protocol_version="2", runtime_id=description.runtime_id,
                               devices=projected_devices, capabilities=items)
    return projected, tx, tx_actions


def _home_duration_limits(caps):
    """duration_s 的 schema 上下界（Desktop four-arm home: 1..30）。"""
    for cap in caps:
        properties = ((MessageToDict(cap.definition.input) or {}).get("properties") or {})
        spec = properties.get("duration_s") or {}
        low = float(spec.get("minimum") or 1.0)
        high = float(spec.get("maximum") or 30.0)
        return low, high
    return 1.0, 30.0


def _rekey(target, tx):
    """旧契约 target → 统一 runtime 真实 target（按投影表；查不到原样透传）。"""
    instance = getattr(target, "instance_id", None)
    capability = getattr(target, "capability", None)
    if isinstance(target, dict):
        instance = target.get("instance_id")
        capability = target.get("capability")
    mapped = tx.get((instance, capability))
    if mapped is None:
        return instance, capability
    return mapped


class _RapRtcSession:
    """One persistent RAP ExecuteAction bidi stream used as an RTC chunk queue.

    RAP has no separate Submit/Get/Finish RPCs: the stream itself is the
    session, each ActionInput with ``chunk`` is a future trajectory chunk, and
    the server answers ``chunk_accepted`` immediately (before playback).  The
    reader thread below keeps the latest ActionStatus and hands chunk ACKs to
    the synchronous platform calls.
    """

    def __init__(self, transport, session_id: str):
        self.transport = transport
        self.session_id = session_id
        self.request_id = session_id
        self._outgoing: queue.Queue = queue.Queue()
        # This private reader consumes typed status, windows and terminal receipts.
        # The public motion stream keeps its full native-wire diagnostic envelope.
        from .rap_connection import Motion
        options = {"capture_native_wire": False} if isinstance(transport.motion, Motion) else {}
        self.call = transport.motion.ExecuteAction(self._request_iterator(), **options)
        self.write_lock = threading.Lock()
        self.lock = threading.Lock()
        self.progress = threading.Condition(self.lock)
        self.last_feedback_at = 0.0
        self.events: queue.Queue = queue.Queue()
        self.sequence = 0
        self.status = None
        self.reader_error = ""
        self.terminal = threading.Event()
        # terminal_event distinguishes a protocol terminal event from the
        # reader merely ending (socket failure, downstream cancellation).
        # Only the former is evidence that the gateway confirmed the stop.
        self.terminal_event = False
        self.terminal_type = ""
        # Immutable snapshot of the actual terminal stream event. Progress
        # polling may overwrite self.status with a stale response; only this
        # copy is stop evidence.
        self.terminal_status = None
        self.accepting = True
        self.last_chunk_request_id = ""
        self.last_load_steps = 0
        self.last_load_authoritative = False
        self.accepted_start = 0
        self.accepted_end = 0
        self.control_dt_s = 0.0
        self.interpolation = 1
        # Per-chunk measured command windows emitted by the RAP runtime.  The
        # platform drains this after each cycle and writes rtc_chunk_window
        # rows, so replay can use real command walls instead of motion_ms.
        self.chunk_windows: list[dict] = []
        self.reader = threading.Thread(
            target=self._read, name="rap-rtc-reader", daemon=True)
        self.reader.start()

    def _request_iterator(self):
        while True:
            item = self._outgoing.get()
            if item is None:
                return
            yield item

    def _read(self):
        try:
            for event in self.call:
                with self.lock:
                    self.status = event.action
                    self.last_feedback_at = time.monotonic()
                    self.progress.notify_all()
                    if event.type in ("completed", "failed", "cancelled"):
                        terminal_status = pb.ActionStatus()
                        terminal_status.CopyFrom(event.action)
                        self.terminal_status = terminal_status
                        self.terminal_event = True
                        self.terminal_type = event.type
                if event.type == "chunk_window":
                    try:
                        payload = MessageToDict(event.action.result)
                    except Exception:
                        payload = {}
                    if isinstance(payload, dict):
                        payload["sequence"] = int(
                            getattr(event.action, "executing_sequence", 0) or 0)
                        with self.lock:
                            self.chunk_windows.append(payload)
                    continue
                # Progress is a latest-value signal. ACK and terminal receipts
                # stay in FIFO order without a backlog of obsolete ticks.
                if event.type != "progress":
                    self.events.put(event)
                if event.type in ("completed", "failed", "cancelled"):
                    self.terminal.set()
        except Exception as exc:  # noqa: BLE001 - surfaced through events/status
            self.reader_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.terminal.set()
            self.events.put(None)

    def stop_accepting(self) -> None:
        """Close the queue before a finish attempt.

        A failed stop confirmation retains this session for retry, but it must
        never admit another chunk: the previous stop is still unconfirmed.
        """
        with self.write_lock:
            self.accepting = False

    def shutdown(self, timeout: float = 1.0) -> bool:
        """Cancel the transport stream and reap its reader thread.

        Cancelling the socket is not stop evidence; callers invoke this only
        after observing a terminal event.
        """
        try:
            self._outgoing.put_nowait(None)
        except Exception:  # noqa: BLE001 - queue is already closed
            pass
        try:
            self.call.cancel()
        except Exception:  # noqa: BLE001 - the stream may already be finished
            pass
        if self.reader is not threading.current_thread():
            self.reader.join(timeout)
        return not self.reader.is_alive()

    def next_chunk_ack(self, sequence: int, timeout: float, *, require_load: bool = False, queued_at=None, timing=None):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RAP chunk load ACK timed out")
            try:
                event = self.events.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("RAP chunk load ACK timed out") from exc
            if event is None:
                raise RuntimeError(self.reader_error or "RAP ExecuteAction stream ended")
            if event.type == "chunk_loaded":
                payload = MessageToDict(event.action.result) if event.action.HasField("result") else {}
                if (int(event.action.executing_sequence or 0) == sequence
                        and int(payload.get("sequence", -1)) == sequence):
                    return event
                continue
            if event.type == "chunk_accepted" and event.action.accepted_sequence == sequence:
                if require_load:
                    if timing is not None:
                        timing.setdefault("admission_ack_ms", round((time.monotonic() - queued_at) * 1000, 3))
                    # Admission is not a load.  Dense callers must wait for the
                    # device-computed chunk_loaded window.
                    continue
                return event
            if event.type in ("completed", "failed", "cancelled"):
                raise RuntimeError(
                    event.action.error or f"RAP action {event.type} before chunk ACK")

    def write_chunk(self, targets, *, replace_pending: bool, prefix_steps: int,
                    origin_published_steps: int, control_dt_s: float,
                    interpolation: int, timeout: float = 3.0,
                    require_load: bool = False, timing: dict | None = None,
                    input_timeout_ms: int = 10000):
        # Admission and the queue write are one critical section against
        # stop_accepting(). A chunk that was already admitted races with the
        # stop RPC by design; a chunk after the finish attempt never reaches
        # the transport.
        write_started = time.monotonic()
        with self.write_lock:
            if not self.accepting:
                raise RuntimeError("RTC session is closing")
            self.sequence += 1
            sequence = self.sequence
            request = pb.ActionInput(
                request_id=self.request_id,
                sequence=sequence,
                # RTC keeps the ExecuteAction stream open while the model captures
                # and infers the next chunk. Two seconds is shorter than a slow
                # local VLA round-trip and turns a healthy-but-slow inference into
                # "control input timed out"; keep the runtime's generous ceiling.
                input_timeout_ms=int(os.environ.get("RAP_RTC_INPUT_TIMEOUT_MS", str(input_timeout_ms))),
                targets=targets,
                chunk=pb.ActionChunk(
                    stream_id=self.session_id,
                    replace_pending=bool(replace_pending),
                    prefix_steps=int(prefix_steps or 0),
                    origin_published_steps=int(origin_published_steps or 0),
                    control_dt_s=float(control_dt_s or 0.0),
                    interpolation=int(interpolation or 1),
                ),
            )
            self._outgoing.put(request)
            queued_at = time.monotonic()
        if timing is not None:
            timing["queue_ms"] = round((queued_at - write_started) * 1000.0, 3)
        try:
            return self.next_chunk_ack(sequence, timeout, require_load=require_load, queued_at=queued_at, timing=timing)
        finally:
            if timing is not None:
                # Measured to the ACK (or to the failure) even when the reader
                # raises, so a slow/rejected first load is not left unattributed.
                timing["ack_wait_ms"] = round(
                    (time.monotonic() - queued_at) * 1000.0, 3)

    def terminal_proof(self):
        """Return a copy of the captured terminal event, or None."""
        with self.lock:
            if not self.terminal_event or self.terminal_status is None:
                return None
            proof = pb.ActionStatus()
            proof.CopyFrom(self.terminal_status)
            return proof

    def wait_terminal(self, timeout: float = 10.0):
        if not self.terminal.wait(timeout):
            raise TimeoutError("RAP RTC stream did not finish")
        proof = self.terminal_proof()
        if proof is None:
            raise RuntimeError(
                self.reader_error or "RAP RTC stream ended without a terminal event")
        return proof

    def published_steps(self) -> int:
        # The terminal event is the last stream snapshot.  A progress poll that
        # started before it may still deliver a stale running cursor; once the
        # immutable terminal copy exists, it is the only valid cursor.
        with self.lock:
            status = (self.terminal_status
                      if self.terminal_event and self.terminal_status is not None
                      else self.status)
            return int(getattr(status, "published_steps", 0) or 0)

    def drain_chunk_windows(self) -> list[dict]:
        with self.lock:
            windows, self.chunk_windows = self.chunk_windows, []
        return windows


class RapTransport:
    _arm_sides = ("left", "right")

    def __init__(self, channel, *, address=None, command_routing=None, metrics_peer=None):
        from .rap_connection import Connection
        backend = Connection(channel, metrics_peer=metrics_peer or address)
        # Describe is control-plane metadata, not an observation stream.  Keep
        # the raw state stub so discovery never depends on the platform
        # observation IPC / resident service being installed (that ownership is
        # for Read/GetStatus only).  A missing observation endpoint must not
        # turn "describe this RAP endpoint" into a 503 activation failure.
        self._describe_state = backend.state
        self.state = backend.state
        if address is not None:
            from .platform_observations import Reader
            self.state = Reader(address, self.state)
        self.motion = backend.motion
        if address is not None:
            from .platform_commands import Motion
            routing = dict(command_routing or {})
            self.motion = Motion(address,self.motion,**routing)
        self.env = backend.env
        if address is not None:
            from .platform_commands import Env
            env_routing = {key: value for key, value in routing.items()
                           if key in ("owner", "token", "env_endpoint")}
            self.env = Env(address,self.env,**env_routing)
        self._arms = None
        self._arm_sides = ("left", "right")
        self._projected = None
        self._tx_map = {}
        self._tx_actions = {}
        self._rtc_lock = threading.Lock()
        self._rtc_sessions: dict[str, _RapRtcSession] = {}
        # Finished session tombstones: late submits must be rejected and status
        # queries after stop still answer with the final cursor.
        self._rtc_finished: dict[str, dict] = {}
        # Measured chunk windows that arrived before the terminal event are
        # drained by the platform after finish. Retain them past the session
        # tombstone so that final drain is not lost.
        self._rtc_finished_windows: dict[str, list[dict]] = {}
        self._gripper_bounds: dict[str, tuple[float, float]] = {}
        # follow_trajectory instances that negotiated the dense prefix contract.
        self._dense_rtc: dict[str, dict] = {}
        self._capabilities_loaded = False
        self._state_metadata = {}
        self._action_binding_lock = threading.Lock()
        self._action_binding_cache = None
        self._action_observation_binding = None

    def close(self):
        for stub in (self.motion,self.env):
            close=getattr(stub,'close',None)
            if close is not None: close()

    def describe(self, timeout=3):
        result = self._describe_state.Describe(pb.DescribeRequest(), timeout=timeout)
        self._command_pose_fields = None
        if result.protocol_version not in ('2','3'):
            raise ValueError(f'unsupported RAP protocol: {result.protocol_version}')
        self._remember_gripper_bounds(result)
        self._state_metadata = {
            (cap.instance_id, cap.capability): _state_gripper_metadata(cap)
            for cap in result.capabilities
            if cap.capability == 'state' and cap.definition.kind == 'state'}
        if _needs_projection(result):
            self._projected, self._tx_map, self._tx_actions = project_unified(result)
            return self._projected
        self._projected = None
        # The full V3 connection already resolved the frozen application aliases
        # using native device semantics. Resolve them before RTC capability
        # negotiation as well as before the wire call; old IDs must not hide a
        # canonical target's dense contract.
        connection = getattr(self._describe_state, 'c', None)
        aliases = getattr(connection, 'aliases', {})
        capabilities = getattr(connection, 'capabilities', {})
        self._tx_map = {(alias, name): (actual, name)
                        for alias, actual in aliases.items()
                        for ident, name in capabilities if ident == actual}
        self._native_description = getattr(connection, 'description', result)
        self._state_metadata.update({
            (cap.instance_id, cap.capability): _state_gripper_metadata(cap)
            for cap in self._native_description.capabilities
            if cap.capability == 'state' and cap.definition.kind == 'state'})
        self._tx_actions = {}
        return result

    def action_binding(self, timeout=3, *, sources=None, observed_description=None):
        """Reuse declared binding facts for the same resident arm streams."""
        from .action_binding import resolve

        with self._action_binding_lock:
            native = getattr(self, '_native_description', None)
            cached = self._action_binding_cache
            observed = self._action_observation_binding
            changed = observed is not None and sources != observed[0]
            versioned = cached is None or all(arm['state_binding'] and arm['action_binding']
                                              for arm in cached[1]['arms'].values())
            if sources is None or changed or native is None or not versioned:
                self.describe(timeout)
                native = getattr(self, '_native_description', None)
            if native is None:
                raise ValueError('action model requires a declared RAP native description')
            if cached is None or cached[0] is not native:
                binding = resolve(MessageToDict(native, preserving_proto_field_name=True))
                self._action_binding_cache = (native, binding)
            else:
                binding = cached[1]
            if sources is not None:
                if observed is not None and not changed and observed[1] != binding:
                    raise ValueError('RAP binding changed while the old state sources are still active')
                if observed_description is not None and observed_description is not native:
                    captured = cached[1] if cached is not None and cached[0] is observed_description else resolve(
                        MessageToDict(observed_description, preserving_proto_field_name=True))
                    if captured != binding:
                        raise ValueError('RAP binding changed after selecting the model observation')
                self._action_observation_binding = (sources, binding)
            return binding

    def _remember_gripper_bounds(self, description):
        """Cache declared follow-trajectory bounds and dense-prefix contract."""
        bounds = {}
        dense = {}
        background = set()
        for cap in description.capabilities:
            if cap.capability != "follow_trajectory":
                continue
            semantics = MessageToDict(cap.definition.semantics)
            value = semantics.get("gripper_range")
            if (isinstance(value, (list, tuple)) and len(value) == 2
                    and all(isinstance(item, (int, float)) and not isinstance(item, bool)
                            for item in value)):
                bounds[cap.instance_id] = (float(value[0]), float(value[1]))
            properties = MessageToDict(cap.definition.input).get("properties", {})
            if "background" in properties.get("recording_completion", {}).get("enum", ()):
                background.add(cap.instance_id)
            contract = semantics.get("dense_rtc")
            if (isinstance(contract, dict)
                    and int(contract.get("version", 0) or 0) >= 1
                    and contract.get("prefix_unit", "control_ticks") == "control_ticks"):
                dense[cap.instance_id] = contract
        self._gripper_bounds = bounds
        self._dense_rtc = dense
        self._background_recording = background
        self._capabilities_loaded = True

    def _clamp_rtc_rows(self, rows, timing=None):
        if not self.__dict__.get("_capabilities_loaded", False):
            describe_started = time.monotonic()
            try:
                self.describe()
            except Exception:
                pass
            finally:
                if timing is not None:
                    timing["describe_calls"] = int(timing.get("describe_calls", 0)) + 1
                    timing["describe_ms"] = round(
                        (time.monotonic() - describe_started) * 1000.0, 3)
        for instance, offset in (("slave_left", 0), ("slave_right", 7)):
            bounds = self._gripper_bounds.get(instance)
            if bounds is None:
                continue
            low, high = bounds
            for row in rows:
                if row[offset + 6] is not None:
                    row[offset + 6] = max(low, min(high, row[offset + 6]))
        return rows

    def _tx_target(self, target):
        instance, capability = _rekey(target, getattr(self, "_tx_map", {}))
        if isinstance(target, dict):
            return {**target, "instance_id": instance, "capability": capability}
        return pb.TargetRef(instance_id=instance, capability=capability)

    def _tx_targets(self, targets):
        return [self._tx_target(target) for target in targets]

    def _tx_action(self, legacy_instance, capability, action):
        """旧契约动作 → 真实 runtime 动作（robot 级聚合能力的参数改名/取值）。"""
        transform = (getattr(self, "_tx_actions", None) or {}).get(
            (legacy_instance, capability))
        if transform == "return_home":
            # 投影后的 robot 级 home 不带覆盖字段：把平台本地 timeout_s 改名成
            # duration_s 会得到 55s，超过 Desktop home schema 的 30s 上限；
            # main 对原生 home 也从不带覆盖字段。
            return {}
        if transform == "calibrate_gripper_zero":
            return {"target": "gripper_zero"}
        return action

    def _wire_targets(self, targets, *, background_recording=False):
        """平台 target → wire target：翻译实例/能力名 + 动作变换 + 合并重复目标。

        robot 级聚合能力被投影成 per-arm 视图后，Home/Calibrate 会带多条
        per-arm target；这里把翻译后落在同一 (instance, capability) 的目标合并
        成一条（4 臂 Home → robot.1 一条；2 臂校准 → robot.1 一条）。动作不一致
        时如实报错，绝不静默挑一个。
        """
        wire = []
        for target in targets:
            if isinstance(target, dict):
                payload = dict(target.get("action") or {})
                payload = self._tx_action(target.get("instance_id"),
                                          target.get("capability"), payload)
                converted = self._tx_target(target)
                wire.append(pb.ActionTarget(instance_id=converted["instance_id"],
                                            capability=converted["capability"],
                                            action=struct(payload)))
            else:
                converted = self._tx_target(target)
                wire.append(pb.ActionTarget(instance_id=converted.instance_id,
                                            capability=converted.capability,
                                            action=target.action))
        merged = {}
        for item in wire:
            key = (item.instance_id, item.capability)
            previous = merged.get(key)
            if previous is None:
                merged[key] = item
                continue
            if MessageToDict(item.action) != MessageToDict(previous.action):
                raise ValueError(
                    f"projected RAP targets disagree on {key[0]}.{key[1]} action")
        targets = list(merged.values())
        supported = self.__dict__.get("_background_recording", ())
        if background_recording and targets and all(
                t.capability == "follow_trajectory" and t.instance_id in supported
                and "recording_completion" not in t.action for t in targets):
            for target in targets:
                target.action.update({"recording_completion": "background"})
        return targets

    @staticmethod
    def _env_state(snapshot):
        # Keep the platform HTTP state shape while the wire uses typed EnvState.
        result = MessageToDict(snapshot.state)
        result['episode_id'] = snapshot.episode_id
        if snapshot.HasField('recording'):
            result['recording'] = MessageToDict(snapshot.recording)
        return result

    def env_snapshot(self, include_score=False, timeout=3):
        snapshot = self.env.GetState(pb.EnvStateRequest(include_score=include_score), timeout=timeout)
        result = {'state': self._env_state(snapshot)}
        if include_score and not snapshot.HasField('score'):
            raise RuntimeError('RAP returned no requested environment score')
        if snapshot.HasField('score'):
            result['score'] = MessageToDict(snapshot.score)
        return result

    def env_read(self, method, timeout=3):
        if method not in ("Describe", "GetState", "GetScore"):
            raise ValueError("unknown Env read")
        if method == 'Describe':
            return MessageToDict(self.env.Describe(Empty(), timeout=timeout))
        snapshot = self.env_snapshot(include_score=method == 'GetScore', timeout=timeout)
        return snapshot['score' if method == 'GetScore' else 'state']

    def env_reset(self, *, task="", seed=None, expected_episode_id="", request_id=None, timeout=300, expected_source=None, options=None):
        request = pb.EnvResetRequest(request_id=request_id or uuid.uuid4().hex,
            task=task, expected_episode_id=expected_episode_id)
        if seed is not None:
            request.seed = seed
        if options is not None:
            if not isinstance(options, dict):
                raise ValueError('reset options must be an object')
            request.options.update(options)
        source_args = ({'expected_source': expected_source}
                       if expected_source is not None else {})
        return self._env_state(self.env.Reset(request, timeout=timeout, **source_args))

    def arm_targets(self, timeout=3):
        """左右两条臂槽位：必须解析到执行侧（从臂），不能是主臂/手柄。

        2026-11-02 事故：这里按 side 解析时用「后写覆盖」，Describe 里
        slave_* 声明在 master_* 之前，于是 left/right 被覆盖成 master_left/
        master_right。任务模型塞进 VLA 观测的 state 从此是**不动的主臂位姿**
        （joints_pos 为空、gripper 恒为手柄 1.0），每拍推理都基于同一个初始
        位姿重新出 chunk，实机表现为 chunk 之间「缩回去再伸出来」的抽搐。
        main 对旧契约固定用 SLAVE_ARMS，本实现按语义解析时必须显式优先
        arm_role=slave；只有该侧根本没有 slave 声明时才接受无角色的单侧候选。
        """
        if self._arms is None:
            description = self.describe(timeout)
            caps = description.capabilities
            native = self.__dict__.get('_native_description', description)
            if native.protocol_version == "3":
                from .rap_arm_mapping import role_caps
                raw = MessageToDict(native, preserving_proto_field_name=True)
                view = {"protocol_version": "3", "rap_devices": raw.get("devices", []),
                        "rap_capabilities": raw.get("capabilities", [])}
                states = role_caps(view, "slave").get(("state", "state"), {})
                self._arm_sides = tuple(side for side in ("left", "right") if states.get(side))
                if not self._arm_sides:
                    raise ValueError("RAP does not declare an unambiguous left/right arm state")
                self._arms = tuple(states[side]["instance_id"] for side in self._arm_sides)
                return [pb.TargetRef(instance_id=arm, capability="state") for arm in self._arms]
            devices = {device.instance_id: device for device in native.devices}
            candidates = {"left": [], "right": []}
            for cap in caps:
                if cap.capability != "state":
                    continue
                device = devices.get(cap.instance_id)
                if device is not None and device.type != "arm":
                    continue
                semantics = MessageToDict(cap.definition.semantics)
                message = getattr(device, "semantics", None) if device is not None else None
                device_semantics = MessageToDict(message) if message is not None else {}
                side = device_semantics.get("side") or semantics.get("side")
                role = device_semantics.get("arm_role") or semantics.get("arm_role")
                if device_semantics.get("class") == "haptic":
                    role = "master"
                elif device_semantics.get("class") == "follower":
                    role = "slave"
                if side in candidates and (device is not None or
                        cap.definition.profile in STATE_PROFILES):
                    candidates[side].append((role, cap.instance_id))
            chosen = {}
            for side, items in candidates.items():
                slaves = [instance for role, instance in items if role == "slave"]
                if slaves:
                    chosen[side] = slaves[0]
                elif len(items) == 1:
                    # 没有角色区分时不猜测：该侧只有一个 state/arm 就用它。
                    chosen[side] = items[0][1]
            if chosen:
                self._arms = tuple(chosen[side] for side in ('left', 'right') if side in chosen)
                self._arm_sides = tuple(side for side in ('left', 'right') if side in chosen)
            elif all(any(c.instance_id == side and c.capability == "state"
                         and c.definition.profile == "rap://robodojo/arm-state/v2" for c in caps)
                     for side in ("left", "right")):
                self._arms = ("left", "right")
            else:
                self._arms = SLAVE_ARMS
        return [pb.TargetRef(instance_id=arm, capability="state") for arm in self._arms]

    def status(self, timeout=3):
        return self._status(pb.StatusRequest(), 'runtime', timeout)

    def action_status(self, query, timeout=3):
        return self._status(pb.StatusRequest(action=query), 'action', timeout)

    def _status(self, request, kind, timeout):
        call = self.state.GetStatus(request, timeout=timeout)
        try:
            response = next(call)
            if response.WhichOneof('result') != kind:
                raise RuntimeError(f'RAP returned no {kind} status')
            return getattr(response, kind)
        except StopIteration as exc:
            raise RuntimeError('RAP returned no status snapshot') from exc
        finally:
            call.cancel()

    def control(self, command, query, timeout=10):
        response = self.motion.Control(pb.ControlRequest(**{command: query}), timeout=timeout)
        kind = 'stopped' if command == 'stop' else 'action'
        if response.WhichOneof('result') != kind:
            raise RuntimeError(f'RAP returned no {kind} control result')
        return getattr(response, kind)

    def Health(self, request=None, timeout=3, **kwargs):
        status = self.status(timeout)
        unavailable = [c for c in status.capabilities if c.availability == "unavailable"]
        return model.HealthResponse(healthy=status.healthy, busy=status.busy,
            robot_ready=status.healthy, version="rap.v2", backend="rap",
            error="; ".join(filter(None, [status.control_error,
                *(f"{capability_key(c)}: {c.reason}" for c in unavailable)])))

    def _once(self, method, targets, timeout, **options):
        call = method(pb.ReadRequest(targets=self._tx_targets(targets), **options), timeout=timeout)
        try:
            return next(call)
        finally:
            call.cancel()

    def _robot_state(self, frame, targets=None):
        targets = targets or ARM_STATE_TARGETS
        command_fields = {}
        if self.__dict__.get("command_pose_feedback"):
            command_fields = self.__dict__.get("_command_pose_fields")
            if command_fields is None:
                from .rap_arm_mapping import role_caps, output_caps, command_pose_field
                native = self.__dict__.get("_native_description")
                raw = MessageToDict(native, preserving_proto_field_name=True) if native is not None else {}
                view = {"protocol_version": raw.get("protocol_version"),
                        "rap_devices": raw.get("devices", []), "rap_capabilities": raw.get("capabilities", [])}
                outputs = output_caps(view, "slave")
                command_fields = {state["instance_id"]: command_pose_field(state, outputs.get(side))
                    for side, state in role_caps(view, "slave").get(("state", "state"), {}).items() if state}
                self._command_pose_fields = command_fields
        if getattr(self, '_projected', None) is not None:
            # 投影模式下 runtime 回的是真实实例（arm.1/arm.2），按请求顺序取两臂。
            if (len(frame.samples) != 2 or any(s.WhichOneof("payload") != "values"
                                               for s in frame.samples)):
                raise ValueError("RAP returned unexpected arm state targets")
            pairs = [("left", frame.samples[0]), ("right", frame.samples[1])]
        else:
            samples = {capability_key(s.target): s for s in frame.samples}
            if (len(frame.samples) != len(targets) or set(samples) != {capability_key(t) for t in targets}
                    or any(s.WhichOneof("payload") != "values" for s in frame.samples)):
                raise ValueError("RAP returned unexpected arm state targets")
            pairs = [(side, samples[capability_key(ref)]) for side, ref in zip(self._arm_sides, targets)]
        stamps = {s.timestamp_source for s in frame.samples}
        result = model.RobotState(timestamp_unix_ms=min(s.timestamp_unix_ns for s in frame.samples) // 1_000_000,
                                  timestamp_source=next(iter(stamps)) if len(stamps) == 1 else "mixed", backend="rap")
        for side, sample in pairs:
            arm = MessageToDict(sample.values)
            target = getattr(result, side)
            target.gripper = arm["gripper"]
            metadata = self.__dict__.get('_state_metadata', {}).get(
                (sample.target.instance_id, sample.target.capability), {})
            bounds = metadata.get('gripper_range')
            if (isinstance(bounds, list) and len(bounds) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                            and math.isfinite(v) for v in bounds)
                    and bounds[0] < bounds[1]):
                target.gripper_range.extend(bounds)
            unit = metadata.get('gripper_unit')
            if isinstance(unit, str):
                target.gripper_unit = unit
            if arm.get('policy_state') is not None:
                target.policy_state.extend(arm['policy_state'])
                target.policy_pose_reference = str(arm.get('policy_pose_reference') or '')
                if 'gripper_native' in arm:
                    # policy_state is a command-space vector, not the measured
                    # joint feedback used by a checkpoint-calibrated model.
                    target.policy_state[-1] = target.gripper
            if "gripper_native" in arm:
                target.gripper_native = arm["gripper_native"]
            for field in ("end_pose", "joints_pos", "joints_vel", "wrench_local"):
                if field == "end_pose" and command_fields:
                    from .rap_arm_mapping import measured_pose
                    getattr(target, field).extend(measured_pose(arm, command_fields.get(sample.target.instance_id, "end_pose")))
                else:
                    getattr(target, field).extend(arm.get(field, []))
            try:
                target.gripper_effort = float(arm.get("gripper_effort") or 0.0)
            except (TypeError, ValueError):
                target.gripper_effort = 0.0
            target.joints_cur.extend(arm.get("joints_effort") or [])
        return result

    def GetState(self, request=None, timeout=3, *, display_status_age_s=None, **kwargs):
        targets = self.arm_targets(timeout)
        result = self._robot_state(self._once(self.state.Read, targets, timeout), targets)
        status = None
        if display_status_age_s is not None:
            cached = getattr(self.state, 'display_runtime_status', None)
            if cached is not None:
                status = cached(timeout=timeout, max_age_s=display_status_age_s)
        result.busy = (status if status is not None else self.status(timeout)).busy
        return result

    def StreamState(self, request, timeout=None, **kwargs):
        targets = self.arm_targets()
        # A newly attached high-rate consumer must not seed its trajectory with
        # an idle cached sample up to 500ms old. Request freshness relative to
        # its cadence; all consumers still share the same upstream producer.
        rate = request.rate_hz or 5
        max_age_ms = max(100, min(500, int(2000 / rate))) if rate > 0 else 500
        call = self.state.Read(pb.ReadRequest(targets=self._tx_targets(targets),
            mode=pb.CONTINUOUS, rate_hz=request.rate_hz, max_age_ms=max_age_ms), timeout=timeout)
        try:
            for frame in call:
                yield self._robot_state(frame, targets)
        finally:
            call.cancel()

    def GetObs(self, request, timeout=3, **kwargs):
        description = self.describe(timeout)
        camera_map = camera_targets(description, rgb_only=request.rgb_only)
        targets = list(camera_map.values())
        frame = self._once(self.state.Read, targets, timeout)
        samples = {capability_key(s.target): s for s in frame.samples}
        if len(frame.samples) != len(targets) or set(samples) != {capability_key(t) for t in targets}:
            raise ValueError("RAP returned unexpected observation targets")
        result = model.RobotObservation()
        for name, target in camera_map.items():
            sample = samples[capability_key(target)]
            if sample.WhichOneof("payload") != "data":
                raise ValueError(f"RAP returned non-binary image: {capability_key(target)}")
            getattr(result, name).CopyFrom(model.EncodedImage(data=sample.data,
                format=sample.encoding, frame_id=sample.frame_id,
                timestamp_unix_ms=sample.timestamp_unix_ns // 1_000_000,
                timestamp_source=sample.timestamp_source))
        result.timestamp_unix_ms = min(s.timestamp_unix_ns for s in frame.samples) // 1_000_000
        return result

    def execute(self, targets, *, event_callback=None, **options):
        return self.execute_batches([targets], event_callback=event_callback, **options)

    def execute_batches(self, batches, *, request_id=None, timeout=60,
                preempt_check=None, pause_check=None, poll_s=0.05,
                event_callback=None, background_recording=False):
        """One input then EOF; consume feedback through terminal cleanup.

        Pause/cancel callbacks belong to the task scheduler. A scoped cancellation
        waits for the server's terminal event; it never stops a different owner.
        """
        request_id = request_id or uuid.uuid4().hex
        poll_s = min(.5, max(.005, poll_s))
        while pause_check and pause_check():
            reason = preempt_check() if preempt_check else None
            if reason:
                return pb.ActionStatus(request_id=request_id, status="cancelled"), 0, reason
            time.sleep(poll_s)
        reason = preempt_check() if preempt_check else None
        if reason:
            return pb.ActionStatus(request_id=request_id, status="cancelled"), 0, reason
        requests = (pb.ActionInput(request_id=request_id, sequence=i,
            targets=self._wire_targets(targets, background_recording=background_recording and i == 1))
                    for i, targets in enumerate(batches, 1))
        call = self.motion.ExecuteAction(requests, timeout=None)
        current = [None]

        def consume():
            for event in call:
                if event_callback is not None:
                    # Evidence failures are contained by the caller; a missing
                    # diagnostic sink must not cancel or duplicate a real Write.
                    try:
                        event_callback(event)
                    except Exception:
                        pass
                current[0] = event.action
            if current[0] is None or current[0].status == "running":
                raise RuntimeError("RAP stream ended without a terminal action status")
            return current[0]

        started = time.monotonic()
        active_time = 0.0
        previous = started
        paused = False
        worker = ThreadPoolExecutor(max_workers=1)
        future = worker.submit(consume)
        try:
            while True:
                try:
                    terminal = future.result(timeout=poll_s)
                    return terminal, (time.monotonic() - started) * 1000, reason
                except FutureTimeout:
                    now = time.monotonic()
                    if not paused:
                        active_time += now - previous
                    previous = now
                    if timeout is not None and active_time > timeout:
                        raise TimeoutError("RAP action active execution timed out")
                    status = current[0]
                    if status is None or status.status != "running":
                        continue
                    reason = preempt_check() if preempt_check else None
                    if reason:
                        terminal = self.control('cancel',
                            pb.ActionQuery(action_id=status.action_id), timeout=10)
                        return terminal, (time.monotonic() - started) * 1000, reason
                    desired = bool(pause_check and pause_check())
                    if desired != paused:
                        try:
                            self.control('pause' if desired else 'resume',
                                pb.ActionQuery(action_id=status.action_id), timeout=3)
                        except grpc.RpcError as error:
                            if desired and error.code() == grpc.StatusCode.UNIMPLEMENTED:
                                # No native pause: cancel only this chunk, then
                                # let the scheduler wait and infer fresh on resume.
                                terminal = self.control('cancel',
                                    pb.ActionQuery(action_id=status.action_id), timeout=10)
                                return terminal, (time.monotonic() - started) * 1000, "paused"
                            if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
                                raise
                            terminal = self.action_status(
                                pb.ActionQuery(action_id=status.action_id), timeout=3)
                            if terminal.status == "running":
                                raise
                            return terminal, (time.monotonic() - started) * 1000, reason
                        paused = desired
        except Exception:
            status = current[0]
            if status is not None and status.status == "running":
                self.control('cancel', pb.ActionQuery(action_id=status.action_id), timeout=10)
            raise
        finally:
            call.cancel()
            worker.shutdown(wait=True)

    def _operation(self, targets, request_id, timeout):
        status, elapsed, _ = self.execute(targets, request_id=request_id, timeout=timeout)
        return model.OperationResponse(ok=status.status == "succeeded", request_id=status.request_id,
            elapsed_ms=elapsed, error=status.error, final_state=self.GetState())

    def ReturnHome(self, request, timeout=70, **kwargs):
        """Run the native home action; the profile decides the action fields.

        Two mutually exclusive native contracts:

        * ``desktop-four-arm-home`` (collection Desktop): robot-scope action with
          ``duration_s``, target set declared via ``required_instances``/``arms``.
        * ``arm-home`` (main-line unified registry): ``timeout_s`` only, driveable
          groups declared via ``semantics.target_groups``.

        They must not share a group filter: the merged version interpreted the
        legacy ``target_groups`` (a list of groups) as a set element and raised
        ``TypeError: unhashable type: 'list'``, which broke joint zero on every
        runtime using the main-line arm-home contract.
        """
        caps = {cap.instance_id: cap for cap in self.describe().capabilities
                if cap.capability == "return_home" and cap.definition.kind == "action"}
        desktop = {instance: cap for instance, cap in caps.items()
                   if cap.definition.profile in HOME_PROFILES}
        if desktop:
            if request.gripper_open_position or request.gripper_open_duration_s:
                raise ValueError("desktop four-arm home has no gripper overrides")
            semantics = [MessageToDict(cap.definition.semantics) for cap in desktop.values()]
            groups = [item.get("required_instances") or item.get("arms") or []
                      for item in semantics]
            groups = [group for group in groups if group and set(group) <= set(desktop)]
            if not groups:
                raise ValueError("RAP Describe has no supported native return_home target group")
            arms = max(groups, key=len)
            duration_s = float(getattr(request, "duration_s", 0.0) or 0.0)
            action = {}
            if duration_s > 0:
                low, high = _home_duration_limits(desktop.values())
                action = {"duration_s": min(high, max(low, duration_s))}
            return self._operation(
                action_targets("return_home", {arm: action for arm in arms}),
                request.request_id, timeout)
        legacy = {instance: cap for instance, cap in caps.items()
                  if cap.definition.profile == ARM_HOME_PROFILE}
        if not legacy:
            raise ValueError("RAP Describe has no supported native return_home target group")
        # main：原生 arm-home 不接受时长/夹爪覆盖字段。
        if request.duration_s or request.gripper_open_position or request.gripper_open_duration_s:
            raise ValueError("native RAP return_home does not accept duration or gripper overrides")
        groups = [group for cap in legacy.values()
                  for group in MessageToDict(cap.definition.semantics).get("target_groups", [])
                  if group and set(group) <= legacy.keys()]
        groups = [group for group in groups if all(
            set(group) in [set(g) for g in
                           MessageToDict(legacy[arm].definition.semantics).get("target_groups", [])]
            for arm in group)]
        if not groups:
            raise ValueError("RAP Describe has no supported native return_home target group")
        arms = max(groups, key=len)
        action = {"timeout_s": min(60.0, max(.1, timeout - 5))}
        return self._operation(action_targets("return_home", {arm: action for arm in arms}),
                               request.request_id, timeout)

    def SetGrippers(self, request, timeout=30, **kwargs):
        if [t.instance_id for t in self.arm_targets()] == ["left", "right"]:
            # RoboDojo exposes grippers as child devices; timing is in native
            # 25 Hz control steps, not Desktop's duration_s action field.
            steps = max(1, math.ceil(request.duration_s / .04)) if request.duration_s else 10
            return self._operation(action_targets("set_gripper_position", {
                f"{side}.gripper": {"position": position, "steps": steps}
                for side, position in (("left", request.left), ("right", request.right))}),
                request.request_id, timeout)
        timing = {"duration_s": request.duration_s} if request.duration_s else {}
        return self._operation(action_targets("set_gripper_position", {
            "slave_left": {**timing, "position": request.left},
            "slave_right": {**timing, "position": request.right}}), request.request_id, timeout)

    def CalibrateGripperZero(self, request, timeout=60, **kwargs):
        status, elapsed, _ = self.execute(action_targets("calibrate_gripper_zero", {arm: {} for arm in SLAVE_ARMS}),
            request_id=request.request_id, timeout=timeout)
        return model.CalibrateGripperZeroResponse(ok=status.status == "succeeded",
            request_id=status.request_id, elapsed_ms=elapsed, error=status.error)

    def SafeStop(self, request, timeout=10, **kwargs):
        self.control('stop', pb.StopRequest(reason=request.reason), timeout=timeout)
        return model.OperationResponse(ok=True)

    # ── 连续 RTC 分块：映射到 ExecuteAction 的 ActionInput.chunk ──────────
    def _rtc_session(self, session_id: str, *, create: bool = False, timing=None):
        with self._rtc_lock:
            session = self._rtc_sessions.get(session_id)
            # Admission and finish tombstoning share this lock. A finish that
            # arrives before the first chunk must close the id against a late
            # cold start; otherwise the first chunk would create a new stream
            # after the platform already reported it stopped.
            if (session is None and create
                    and session_id not in self._rtc_finished):
                session = _RapRtcSession(self, session_id)
                self._rtc_sessions[session_id] = session
                if timing is not None:
                    timing["session_created"] = True
            elif timing is not None:
                timing["session_created"] = False
            return session

    def _drop_rtc_session(self, session_id: str):
        with self._rtc_lock:
            return self._rtc_sessions.pop(session_id, None)

    @staticmethod
    def _dense_load_evidence(payload, *, sequence, rows_total, interpolation,
                             origin, prefix, first_chunk, row_ticks=None):
        """Validate the device-computed load window; never invent one.

        The submitted rows are the N future model rows (row zero is the
        separate anchor).  Local command index 0 is that anchor boundary and is
        never emitted, so the admitted future window is local 1..N*I and the
        exclusive end is exactly ``1 + N*I``.
        """
        try:
            if payload.get("loaded") is not True or payload.get("admitted") is not True:
                return None, "device did not confirm the RTC chunk load"
            if int(payload.get("sequence", -1)) != sequence:
                return None, "RTC load ACK has a different sequence"
            if int(payload.get("origin_published_steps", -1)) != origin:
                return None, "RTC load ACK has a different origin"
            if int(payload.get("prefix_steps", -1)) != prefix:
                return None, "RTC load ACK has a different prefix"
            if int(payload.get("interpolation", interpolation)) != interpolation:
                return None, "RTC load ACK has a different interpolation"
            load = int(payload["load_published_steps"])
            skip = int(payload["skip_steps"])
            start = int(payload["accepted_start"])
            end = int(payload["accepted_end"])
            remaining = int(payload["remaining_steps"])
        except (KeyError, TypeError, ValueError):
            return None, "RTC load ACK lacks a complete device load window"
        if load < 0 or skip < 0:
            return None, "RTC load ACK has a negative cursor"
        if skip != load - origin:
            return None, "RTC load ACK is not causal with the published cursor"
        if skip > prefix:
            return None, "RTC prefix expired before the replacement loaded"
        if first_chunk and (load or origin or skip or prefix):
            return None, "first dense RTC chunk must load at origin zero"
        expected_end = 1 + (sum(row_ticks) if row_ticks is not None else rows_total * interpolation)
        if start != skip + 1 or end != expected_end or remaining != end - start:
            return None, "RTC load ACK control window does not match the submitted chunk"
        return {
            "load_published_steps": load,
            "skip_steps": skip,
            "accepted_start": start,
            "accepted_end": end,
            "remaining_steps": remaining,
        }, ""

    @staticmethod
    def _rtc_local_reject(*, session_id, request_id, error, timings_ms):
        """Rejection before ``write_chunk``: no candidate was sent to the device.

        This is the only local zero-execution proof.  Timeout/socket failures
        after dispatch use :meth:`_rtc_failure_receipt` and must stay unknown.
        """
        return {
            "ok": False, "active": False,
            "session_id": session_id, "request_id": request_id,
            "published_steps": 0, "published_steps_known": False,
            "published_authoritative": False, "terminal_event": False,
            "preload_rejected": True, "error": error,
            "timings_ms": timings_ms,
        }

    @staticmethod
    def _rtc_failure_receipt(session, *, session_id, request_id, error,
                             published_fallback=None, timings_ms=None):
        """Build a rejected-load receipt without inventing a successful load.

        The terminal stream event is the only authoritative progress once it
        exists.  Without it (timeout, socket loss) the current cursor is
        unknown: report zero as unknown instead of the previous load, and keep
        the session active/unknown so no caller can mistake this for a stop.
        The last accepted load/window are copied unchanged.
        """
        proof = session.terminal_proof()
        if proof is not None:
            published = int(getattr(proof, "published_steps", 0) or 0)
            stream_status = proof.status
        elif published_fallback is not None:
            published = int(published_fallback)
            stream_status = ""
        else:
            published = 0
            stream_status = ""
        return {
            "ok": False,
            "active": True,
            "session_id": session_id,
            "request_id": request_id,
            "published_steps": published,
            "published_steps_known": proof is not None or published_fallback is not None,
            "published_authoritative": proof is not None,
            "load_published_steps": int(session.last_load_steps or 0),
            "load_authoritative": bool(session.last_load_authoritative),
            "accepted_start": int(session.accepted_start),
            "accepted_end": int(session.accepted_end),
            "control_dt_s": float(session.control_dt_s or 0.0),
            "sequence": int(session.sequence),
            "queue_drained": False,
            "stream_status": stream_status,
            "terminal_event": proof is not None,
            "error": error,
            "timings_ms": dict(timings_ms or {}),
        }

    def submit_rtc_chunk(
        self, actions, *, session_id: str, request_id: str, instruction: str = "",
        anchor=None, control_dt_s: float = 0.0, interpolation: int = 1,
        first_chunk: bool = False, source_request_id: str = "",
        origin_published_steps: int = 0, prefix_steps: int = 0, cmd_frame: str = "", row_ticks=None,
    ) -> dict:
        submit_started = time.monotonic()
        # Stage attribution only: monotonic clocks, no RPC, no extra work.
        # "prepare" is local row/target construction; "session" is the cold
        # ExecuteAction stream construction; "ack_wait" is the load round-trip
        # that also contains the platform's preflight idle check.
        timing: dict = {"describe_ms": 0.0, "describe_calls": 0}
        rows = self._clamp_rtc_rows([list(row) for row in actions], timing=timing)
        if not rows:
            return self._rtc_local_reject(
                session_id=session_id, request_id=request_id,
                error="RTC chunk has no steps", timings_ms=timing)
        rows_total = len(rows)
        interpolation = max(1, int(interpolation or 1))
        dense_meta = bool(prefix_steps or origin_published_steps)
        anchor_row = None
        if anchor is not None:
            try:
                anchor_row = [float(value) for value in anchor]
            except (TypeError, ValueError):
                return self._rtc_local_reject(
                    session_id=session_id, request_id=request_id,
                    error="RTC anchor must contain 14 finite numbers",
                    timings_ms=timing)
            if (len(anchor_row) != 14
                    or not all(math.isfinite(value) for value in anchor_row)):
                return self._rtc_local_reject(
                    session_id=session_id, request_id=request_id,
                    error="RTC anchor must contain 14 finite numbers",
                    timings_ms=timing)
        # Preserve the old RTC wire contract: full 14-dim rows are split by the
        # existing trajectory helper, then projected/translated like any action.
        trajectory = {
            "steps": rows,
            "control_dt_s": float(control_dt_s or 0.01),
            "interpolation": interpolation,
            "interpolation_mode": "linear",
            "completion": "commands_sent",
        }
        if row_ticks is not None:
            if (len(row_ticks) != rows_total
                    or any(type(t) is not int or t < interpolation for t in row_ticks)):
                raise ValueError("invalid RTC row tick counts")
            trajectory['rtc_row_ticks'] = row_ticks
        if cmd_frame:
            trajectory['cmd_frame'] = cmd_frame
        targets = self._wire_targets(trajectory_targets(trajectory), background_recording=first_chunk)
        # Dense is a capability of every target in the synchronized batch, never
        # a best-effort subset: one old device would replay the pinned prefix.
        dense_supported = bool(targets) and all(
            target.instance_id in self.__dict__.get("_dense_rtc", {})
            for target in targets)
        if dense_meta and not dense_supported:
            return self._rtc_local_reject(
                session_id=session_id, request_id=request_id,
                error="device did not negotiate dense RTC prefix execution; "
                      "refusing to replay an already-published prefix",
                timings_ms=timing)
        if dense_supported:
            if first_chunk and anchor_row is None:
                return self._rtc_local_reject(
                    session_id=session_id, request_id=request_id,
                    error="first dense RTC chunk requires an explicit row-zero anchor",
                    timings_ms=timing)
            if anchor_row is not None:
                # Existing action Struct plumbing: the anchor is the model's row
                # zero boundary, carried once for the synchronized batch.  It is
                # not an extra command and the device never emits it.
                for target in targets:
                    target.action.update({"anchor": anchor_row})
        timing["prepare_ms"] = round(
            (time.monotonic() - submit_started) * 1000.0, 3)
        session_started = time.monotonic()
        session = self._rtc_session(
            session_id, create=bool(first_chunk), timing=timing)
        timing["session_ms"] = round(
            (time.monotonic() - session_started) * 1000.0, 3)
        if session is None:
            with self._rtc_lock:
                closed = session_id in self._rtc_finished
            return self._rtc_local_reject(
                session_id=session_id, request_id=request_id,
                error=("RTC session is closed" if closed
                       else "RTC session does not exist"),
                timings_ms=timing)
        # A negotiated dense device must answer with chunk_loaded.  Admission
        # alone is not evidence that the prefix was skipped at the real cursor.
        require_load = dense_supported
        write_timing: dict = {}
        write_started = time.monotonic()
        try:
            scale = self.__dict__.get('_simulation_time_scale', 1)
            wall_dt = control_dt_s / scale if isinstance(scale, (int, float)) and scale > 0 else control_dt_s
            event = session.write_chunk(
                targets,
                replace_pending=not bool(first_chunk),
                prefix_steps=prefix_steps,
                origin_published_steps=origin_published_steps,
                control_dt_s=control_dt_s,
                interpolation=interpolation,
                require_load=require_load,
                timing=write_timing,
                timeout=max(3.0, wall_dt + 1.0),
                input_timeout_ms=min(60000, max(10000, math.ceil((rows_total * wall_dt + 1) * 1000))),
            )
        except Exception as exc:  # noqa: BLE001 - platform recovers by identity
            # The session is still registered until a terminal stop is
            # confirmed, so report it as active/unknown rather than stopped.
            # If the stream already published its terminal event, use that
            # immutable cursor; otherwise progress stays explicitly unknown.
            write_timing.setdefault(
                "ack_wait_ms", round(
                    (time.monotonic() - write_started) * 1000.0, 3))
            timing.update(write_timing)
            timing["total_ms"] = round(
                (time.monotonic() - submit_started) * 1000.0, 3)
            return self._rtc_failure_receipt(
                session, session_id=session_id, request_id=request_id,
                error=f"{type(exc).__name__}: {exc}", timings_ms=timing)
        timing.update(write_timing)
        timing["total_ms"] = round(
            (time.monotonic() - submit_started) * 1000.0, 3)
        timing["ack_type"] = str(event.type or "")
        status = event.action
        payload = (MessageToDict(status.result)
                   if status.HasField("result") else {})
        if require_load:
            evidence, error = self._dense_load_evidence(
                payload, sequence=int(session.sequence), rows_total=rows_total,
                interpolation=interpolation,
                origin=int(origin_published_steps or 0),
                prefix=int(prefix_steps or 0),
                first_chunk=bool(first_chunk), row_ticks=row_ticks,
            )
            if error:
                return self._rtc_failure_receipt(
                    session, session_id=session_id, request_id=request_id,
                    error=error,
                    published_fallback=int(status.published_steps or 0),
                    timings_ms=timing)
            load = int(evidence["load_published_steps"])
            accepted_start = int(evidence["accepted_start"])
            accepted_end = int(evidence["accepted_end"])
            remaining = int(evidence["remaining_steps"])
            skip = int(evidence["skip_steps"])
        else:
            # Legacy non-dense chunks keep their historical admission semantics.
            load = int(getattr(status, "published_steps", 0) or 0)
            accepted_end = 1 + rows_total * interpolation
            accepted_start = 1 if first_chunk else max(
                1, load - int(origin_published_steps) + 1)
            remaining = max(0, accepted_end - accepted_start)
            skip = 0
        session.last_chunk_request_id = request_id
        session.last_load_steps = load
        session.last_load_authoritative = bool(require_load)
        session.accepted_start = accepted_start
        session.accepted_end = accepted_end
        session.control_dt_s = float(control_dt_s or 0.0)
        session.interpolation = interpolation
        return {
            "ok": True,
            "active": status.status == "running",
            "session_id": session_id,
            "request_id": request_id,
            "control_dt_s": float(control_dt_s or 0.0),
            "published_steps": load,
            "load_published_steps": load,
            "load_authoritative": bool(require_load),
            "skip_steps": skip,
            "accepted_start": accepted_start,
            "accepted_end": accepted_end,
            "remaining_steps": remaining,
            "queue_drained": False,
            "observation_clock_valid": False,
            "observation_published_steps": load,
            "sequence": int(session.sequence),
            "error": "" if status.status == "running" else status.error,
            "timings_ms": timing,
        }

    def drain_rtc_chunk_windows(self, session_id: str) -> list[dict]:
        session = self._rtc_session(session_id)
        if session is not None:
            return session.drain_chunk_windows()
        with self._rtc_lock:
            return self._rtc_finished_windows.pop(session_id, [])

    def rtc_published_cursor(self, session_id, request_id):
        """Latest observed tick for this loaded chunk. No socket or device read."""
        session = self._rtc_session(session_id)
        if session is None:
            return None
        with session.lock:
            status = session.status
            if (session.last_chunk_request_id != request_id or status is None
                    or session.terminal_event or status.status != "running"
                    or status.executing_sequence != session.sequence):
                return None
            return int(status.published_steps)

    def get_rtc_state(
        self, session_id: str, *, observation_timestamp_unix_ms: int = 0,
        progress_after=None,
    ) -> dict:
        session = self._rtc_session(session_id)
        if session is None:
            with self._rtc_lock:
                finished = dict(self._rtc_finished.get(session_id) or {})
            if finished:
                return {**finished, "ok": True, "active": False,
                        "remaining_steps": 0, "queue_drained": True}
            return {"ok": False, "active": False, "session_id": session_id,
                    "request_id": "", "published_steps": 0,
                    "queue_drained": True, "error": "unknown RTC session"}
        # Once the stream published a terminal event, that copy is the only
        # valid status. A polling RPC started before the terminal may return a
        # stale "running" snapshot afterwards; it must not overwrite the proof.
        status = session.terminal_proof()
        if status is None and progress_after is not None:
            sequence, cursor = progress_after
            def new_progress():
                sample = session.status
                return session.terminal_event or (
                    sample is not None and sample.executing_sequence == sequence
                    and sample.published_steps > cursor)
            with session.progress:
                if session.progress.wait_for(new_progress, timeout=min(.025, 2 * session.control_dt_s)):
                    status = session.terminal_status if session.terminal_event else session.status
                elif (session.status is not None and session.status.status == "running"
                      and session.status.executing_sequence == sequence
                      and time.monotonic() - session.last_feedback_at < .1):
                    # One quiet controller tick is normal. Return the confirmed
                    # cursor and let the cadence loop wait for the next push.
                    status = session.status
        if status is None:
            try:
                query = pb.ActionQuery(request_id=session.request_id)
                if progress_after is None:
                    status = self.action_status(query)
                else:
                    # A status Read must not consume the entire playback tail.
                    # If a push arrived during the Read, prefer its newer cursor.
                    with session.lock:
                        feedback_at = session.last_feedback_at
                    try:
                        status = self.action_status(query, timeout=.15)
                    except (grpc.RpcError, ObservationClientError) as exc:
                        with session.lock:
                            sample = session.status
                            if (not _rtc_read_timed_out(exc) or sample is None
                                    or sample.executing_sequence != sequence
                                    or session.last_feedback_at <= feedback_at):
                                raise
                            status = sample
                terminal_status = session.terminal_proof()
                if terminal_status is not None:
                    status = terminal_status
                else:
                    with session.lock:
                        # Re-check under the same lock the reader uses. The
                        # terminal may have arrived after the probe above but
                        # before this assignment; the poll's older running
                        # snapshot must not replace the terminal cursor.
                        if (session.terminal_event
                                and session.terminal_status is not None):
                            status = session.terminal_status
                        elif (progress_after is not None and status.status == "running" and session.status is not None
                              and session.last_feedback_at > feedback_at
                              and session.status.executing_sequence == sequence
                              and session.status.published_steps >= status.published_steps):
                            status = session.status
                        else:
                            session.status = status
            except Exception as exc:  # noqa: BLE001 - action may have just been evicted
                terminal_status = session.terminal_proof()
                if terminal_status is None:
                    # A failed status poll is not stop evidence. Keep the
                    # session active/unknown; only the stream terminal can
                    # close it, and the caller can retry by session identity.
                    return {"ok": False, "active": True, "session_id": session_id,
                            "request_id": session.last_chunk_request_id,
                            "published_steps": session.published_steps(),
                            "published_authoritative": False,
                            "queue_drained": False,
                            "progress_read_timeout": progress_after is not None and _rtc_read_timed_out(exc),
                            "error": f"{type(exc).__name__}: {exc}"}
                status = terminal_status
        published = int(status.published_steps or 0)
        running = status.status == "running"
        accepted = int(getattr(status, "accepted_sequence", 0) or 0)
        executed = int(getattr(status, "executed_sequence", 0) or 0)
        executing = int(getattr(status, "executing_sequence", 0) or 0)
        queued = int(getattr(status, "queue_depth", 0) or 0)
        # A *running* open stream is drained when every accepted chunk has
        # finished and nothing is queued. Active playback and cold startup both
        # keep executed < accepted; a terminal action is always drained. The
        # old expression ANDed ``not running`` into the sequence clause, so a
        # running stream whose current chunk was fully consumed was never
        # reported as drained and the platform kept using an exhausted plan.
        drained = (not running) or (
            accepted > 0 and executed >= accepted and queued == 0
        )
        # RAP currently exposes the latest publish wall clock, not camera
        # exposure. Treat the sample as valid and anchor on the published tick;
        # the platform's ±2 interpolation fallback keeps this conservative.
        observation_valid = bool(observation_timestamp_unix_ms)
        return {
            "ok": running or status.status in ("succeeded", "cancelled", "failed"),
            "active": running,
            "session_id": session_id,
            "request_id": session.last_chunk_request_id,
            "control_dt_s": session.control_dt_s,
            "published_steps": published,
            "load_published_steps": session.last_load_steps,
            "load_authoritative": session.last_load_authoritative,
            "accepted_start": session.accepted_start,
            "accepted_end": session.accepted_end,
            # accepted_start/end are local to this chunk; published is global
            # across the stream. Subtract only progress since its actual load.
            "remaining_steps": (0 if drained else max(
                0, session.accepted_end - session.accepted_start
                - max(0, published - session.last_load_steps))),
            "queue_drained": drained,
            "observation_clock_valid": observation_valid,
            "observation_published_steps": published,
            "stream_status": status.status,
            "accepted_sequence": accepted,
            "executed_sequence": executed,
            "executing_sequence": executing,
            "queue_depth": queued,
            "published_unix_ms": int(getattr(status, "published_unix_ms", 0) or 0),
            "observation_unix_ms": int(getattr(status, "observation_unix_ms", 0) or 0),
            "error": status.error or "",
        }

    def finish_rtc_stream(self, session_id: str, *, drain: bool = False) -> dict:
        # Lookup and the unknown-id tombstone are one critical section with
        # _rtc_session(create=True). Otherwise a first chunk could register
        # between a None lookup and this tombstone, leaving an active stream
        # behind an active=false finish receipt.
        with self._rtc_lock:
            session = self._rtc_sessions.get(session_id)
            finished = None
            if session is None:
                finished = dict(self._rtc_finished.get(session_id) or {})
                if not finished:
                    finished = {
                        "session_id": session_id, "request_id": "",
                        "control_dt_s": 0.0, "published_steps": 0,
                        "load_published_steps": 0, "accepted_start": 0,
                        "accepted_end": 0, "ok": True, "error": "",
                    }
                    self._rtc_finished[session_id] = finished
                    while len(self._rtc_finished) > 32:
                        oldest = next(iter(self._rtc_finished))
                        self._rtc_finished.pop(oldest)
                        self._rtc_finished_windows.pop(oldest, None)
        if session is None:
            return {"active": False, **finished}
        published = session.published_steps()

        def tombstone(ok: bool, error: str, **fields):
            terminal = session.terminal_proof()
            if terminal is not None and terminal.HasField("result"):
                recording = MessageToDict(terminal.result).get("recording")
                if recording:
                    fields["recording"] = recording
            record = {
                "session_id": session_id,
                "request_id": session.last_chunk_request_id,
                "control_dt_s": session.control_dt_s,
                "published_steps": published,
                "load_published_steps": session.last_load_steps,
                "load_authoritative": session.last_load_authoritative,
                "accepted_start": session.accepted_start,
                "accepted_end": session.accepted_end,
                "ok": bool(ok),
                "error": error,
                **fields,
            }
            with self._rtc_lock:
                # First confirmed finish owns the tombstone. Concurrent drain
                # and cancel calls may both observe the same terminal event;
                # neither may resurrect or overwrite the closed session.
                if session_id not in self._rtc_finished:
                    # The terminal event is the last stream event. Drain while
                    # holding the tombstone lock so exactly the winning finish
                    # preserves windows that arrived while finish was in flight.
                    final_windows = session.drain_chunk_windows()
                    self._rtc_finished[session_id] = record
                    if final_windows:
                        self._rtc_finished_windows[session_id] = final_windows
                    while len(self._rtc_finished) > 32:
                        oldest = next(iter(self._rtc_finished))
                        self._rtc_finished.pop(oldest)
                        self._rtc_finished_windows.pop(oldest, None)
                if self._rtc_sessions.get(session_id) is session:
                    self._rtc_sessions.pop(session_id)
            return {"active": False, **record}

        # Once a finish is attempted this session cannot accept a new chunk.
        # A failure below retains it for retry/safe-stop, still closed.
        session.stop_accepting()
        error = ""
        if drain:
            try:
                if not session.terminal.is_set():
                    session._outgoing.put(None)
                status = session.wait_terminal(timeout=10.0)
                published = int(getattr(status, "published_steps", published) or published)
                ok = status is not None and status.status == "succeeded"
                session.shutdown()
                return tombstone(
                    ok, "" if ok else (getattr(status, "error", "")
                                       or "RTC drain did not succeed"))
            except Exception as exc:  # noqa: BLE001
                # A socket cancel is not stop evidence. Keep the stream and
                # the session so a later drain/cancel can still confirm it.
                return {"ok": False, "active": True, "session_id": session_id,
                        "published_steps": published,
                        "error": f"{type(exc).__name__}: {exc}"}

        with session.lock:
            already_terminal = session.terminal_event
        if not already_terminal:
            try:
                self.control('cancel', pb.ActionQuery(request_id=session.request_id),
                             timeout=5)
            except Exception as exc:  # noqa: BLE001
                # The cancel RPC may time out even though the runtime later
                # publishes its terminal event. Wait for that proof instead of
                # treating the RPC error as a successful stop.
                error = f"{type(exc).__name__}: {exc}"
        try:
            # Cancelling the downstream stream before this event used to erase
            # the gateway's terminal proof. wait_terminal only accepts an
            # actual completed/failed/cancelled event; a closed socket or a
            # reader failure is explicitly not confirmation.
            status = session.wait_terminal(timeout=5.0)
            if status is None or status.status not in ("succeeded", "cancelled", "failed"):
                raise RuntimeError("RTC cancellation returned no terminal action status")
            published = int(getattr(status, "published_steps", published) or published)
        except Exception as exc:  # noqa: BLE001
            # Retain the session for explicit retry/stop. It is not accepting
            # chunks and is still absent from the finished tombstones.
            detail = "; ".join(filter(None, (error, f"{type(exc).__name__}: {exc}")))
            return {"ok": False, "active": True, "session_id": session_id,
                    "published_steps": published, "error": detail}
        session.shutdown()
        # A cancel that ends in a real action failure must not be reported as a
        # clean stop: the platform logs this error, so a safety rejection is
        # visible instead of only a stale publish clock. A platform-initiated
        # ``cancelled`` terminal is still a successful stop.
        ok = status.status in ("succeeded", "cancelled")
        failure = "" if ok else (getattr(status, "error", "") or
                                 f"RTC action {status.status or 'ended'} without error")
        return tombstone(ok, failure, action_status=status.status)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(f"RAP does not expose {name}")

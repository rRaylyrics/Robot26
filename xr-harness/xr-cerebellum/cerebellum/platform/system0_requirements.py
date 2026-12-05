"""Platform teleoperation requirements, matched against actual RAP arm devices.

Master/slave are application roles. Explicit Desktop groups retain their roles;
neutral arms are selected by side and capabilities, independent of ID prefixes.
"""
import math

from cerebellum_robot.rap_arm_mapping import arm_state_identity, is_native_v3, role_caps, output_caps, gripper_caps
from cerebellum_robot.rap_desktop import HAND_GUIDING_PROFILES, action_profiles

STATE_PROFILE = "rap://state/arm/v1"
TRAJECTORY_PROFILE = "rap://motion/arm-ee-trajectory/v1"
HAND_GUIDING_PROFILE = "rap://motion/arm-hand-guiding/v1"
#: 平台内部跟随契约（投影层把 RAP MAP 的能力投影成这两种，见 rap_transport）：
#: - JOINT_PROFILE：主臂 move-joints，从臂 joints_pos → 关节级镜像；
#: - PAIR_FOLLOW_PROFILE：RAP 原生 arm-pair follow-trajectory（target_groups 指名组）。
JOINT_PROFILE = "rap://motion/arm-joint-trajectory/v1"
PAIR_FOLLOW_PROFILE = "rap://motion/arm-pair-follow/v1"
GRIPPER_PROFILE = "rap://motion/arm-gripper-position/v1"

_RATE_CAP = 20.0
_RATE_FLOOR = 10.0


_role_caps = role_caps


def _requirement(key, label, satisfied, detail="", *, optional=False):
    """一条需求；``optional=True`` 的不计入 missing（可用性只看必需项）。

    hand_guiding 是「原生手引导」这类增强，平台自己的遥操/跟随路径只需要
    可读 state + 可命令动作；机器没声明它时如实展示为可选缺失，不再判不可用。
    """
    return {"key": key, "label": label, "satisfied": bool(satisfied),
            "detail": detail, "optional": bool(optional)}


def _state_requirements(descriptor, role, sides=("left", "right")):
    """The arm state pair plan() reads as teleop input (one per side)."""
    caps = _role_caps(descriptor, role).get(("state", "state"), {})
    requirements = []
    for side in sides:
        cap = caps.get(side)
        if cap is None:
            requirements.append(_requirement(
                f"state.{side}", f"{role}_{side}.state", False,
                f"缺少 {STATE_PROFILE} 的 {role}_{side} state 能力"))
            continue
        semantics = cap["definition"].get("semantics", {})
        problems = []
        if semantics.get("position_unit") != "m":
            problems.append("position_unit 应为 m")
        if semantics.get("gripper_unit") not in (None, "rad", "normalized_0_1"):
            problems.append("不支持的夹爪单位")
        if semantics.get("pose_format") != "xyz_xyzw":
            problems.append("pose_format 应为 xyz_xyzw")
        requirements.append(_requirement(
            f"state.{side}", f"{cap['instance_id']}.state", not problems, "；".join(problems)))
    return requirements


def _trajectory_requirements(descriptor, role, sides=("left", "right")):
    """The follow_trajectory pair plan() drives as teleop output."""
    caps = output_caps(descriptor, role)
    requirements = []
    instances = []
    for side in sides:
        cap = caps.get(side)
        if cap is None:
            requirements.append(_requirement(
                f"trajectory.{side}", f"{role}_{side}.follow_trajectory", False,
                f"缺少 {TRAJECTORY_PROFILE} 的 {role}_{side} follow_trajectory 能力"))
            continue
        instances.append(cap["instance_id"])
        semantics = cap["definition"].get("semantics", {})
        problems = []
        if cap.get("capability") == "move_eef":
            if semantics.get("position_unit") != "m" or semantics.get("pose_format") != "xyz_xyzw":
                problems.append("move_eef 需要 m / xyz_xyzw")
            if "target_pose" not in cap["definition"].get("input", {}).get("properties", {}):
                problems.append("缺 target_pose 输入模式")
            requirements.append(_requirement(
                f"trajectory.{side}", f"{cap['instance_id']}.move_eef", not problems, "；".join(problems)))
            continue
        if semantics.get("layout") != "xyz_rpy_gripper":
            problems.append("layout 应为 xyz_rpy_gripper")
        # Motion step limits are optional SDK metadata, not an availability
        # gate.  Missing/None values remain delegated to the SDK; only an
        # explicitly declared value must be finite, positive, and non-bool.
        for key, label in (("max_position_step_m", "max_position_step_m"),
                           ("max_rotation_step_rad", "max_rotation_step_rad")):
            if key not in semantics:
                continue
            value = semantics[key]
            if value is None:
                continue
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                problems.append(f"{label} 应为有限正数")
        bounds = semantics.get("gripper_range")
        if bounds is not None and (not isinstance(bounds, list) or len(bounds) != 2 or bounds[1] <= bounds[0]):
            problems.append("gripper_range 无效")
        schema = cap["definition"].get("input", {}).get("properties", {})
        if not isinstance(schema.get("control_dt_s", {}).get("minimum"), (int, float)):
            problems.append("缺 control_dt_s.minimum 输入模式")
        if not isinstance(schema.get("interpolation", {}).get("maximum"), (int, float)):
            problems.append("缺 interpolation.maximum 输入模式")
        requirements.append(_requirement(
            f"trajectory.{side}", f"{cap['instance_id']}.follow_trajectory", not problems,
            "；".join(problems)))
    pair = requirements and all(item["satisfied"] for item in requirements)
    if pair and len(sides) > 1 and not all(cap["definition"].get("semantics", {}).get("synchronous_targets") for cap in caps.values()):
        supported = all(cap["definition"].get("semantics", {}).get("synchronous_targets") or
                        set(instances) in [set(group) for group in cap["definition"].get(
                            "semantics", {}).get("target_groups", [])] for cap in caps.values())
        requirements.append(_requirement(
            "trajectory.target_groups", "目标组需包含所选双臂对",
            supported, "" if supported else "target_groups 未声明该双臂组合"))
    return requirements


def _hand_guiding_requirements(descriptor, role):
    caps = role_caps(descriptor, role).get(("state", "state"), {})
    available = {cap["instance_id"] for cap in (descriptor or {}).get("rap_capabilities", [])
                 if cap.get("capability") == "hand_guiding"
                 and cap.get("definition", {}).get("profile") in HAND_GUIDING_PROFILES}
    requirements = []
    for side in ("left", "right"):
        ident = (caps.get(side) or {}).get("instance_id", f"{role}_{side}")
        requirements.append(_requirement(
            f"hand_guiding.{side}", f"{ident}.hand_guiding", ident in available,
            "" if ident in available else "未声明原生手引导（可选；平台遥操/跟随不依赖）",
            optional=True))
    return requirements


def _rate_requirements(descriptor, role):
    """The teleop input-rate floor plan() enforces on the master state pair."""
    caps = _role_caps(descriptor, role).get(("state", "state"), {})
    caps = {side: cap for side, cap in caps.items() if cap}
    rates = [float((cap["definition"].get("semantics") or {}).get("max_rate_hz", _RATE_CAP))
             for cap in caps.values()] or [_RATE_CAP]
    rate = min(_RATE_CAP, *rates)
    return ([{"key": "rate", "label": f"状态流频率 ≥ {_RATE_FLOOR:.0f} Hz（可用 {rate:g} Hz）",
              "satisfied": rate >= _RATE_FLOOR, "detail": ""}],
            rate)


def _joint7_slave_requirements(descriptor, role="slave"):
    """关节级从端：左右臂 state/arm + move_joints（joint_positions 输入）。"""
    states = _arm_caps(descriptor, role)
    actions = _joint_action_caps(descriptor, role)
    requirements = []
    ok_all = True
    for side in ("left", "right"):
        state = states.get(side)
        output = ((state or {}).get("definition") or {}).get("output", {}).get("properties", {})
        readable = bool(state) and "joints_pos" in output
        action = actions.get(side)
        schema = ((action or {}).get("definition") or {}).get("input", {}).get("properties", {})
        writable = bool(action) and isinstance(schema.get("joint_positions"), dict)
        requirements.append(_requirement(
            f"joint7.{side}.state", f"{side}_slave.joints_pos", readable,
            "" if readable else "从端 state 未声明 joints_pos"))
        requirements.append(_requirement(
            f"joint7.{side}.action", f"{side}_slave.move_joints", writable,
            "" if writable else "从端缺少 move_joints（joint_positions 输入）"))
        ok_all = ok_all and readable and writable
    return requirements, ok_all


def input_modes(descriptor):
    """Report input modes based on the state fields each mode consumes."""
    descriptor = descriptor or {}
    caps = descriptor.get("rap_capabilities") or []
    devices = {d["instance_id"]: d for d in descriptor.get("rap_devices") or []}
    native = is_native_v3(descriptor)
    source_roles = set()
    for cap in caps:
        role, side = arm_state_identity(cap, devices.get(cap["instance_id"], {}), native=native)
        if role and side in ("left", "right"):
            source_roles.add(role)

    guiding = {cap.get("instance_id") for cap in caps
               if cap.get("capability") == "hand_guiding"
               and (cap.get("definition") or {}).get("profile") in HAND_GUIDING_PROFILES}
    selected_inputs = role_caps(descriptor, "master").get(("state", "state"), {})
    handles = all((selected_inputs.get(side) or {}).get("instance_id") in guiding
                  for side in ("left", "right"))
    fields = [((selected_inputs.get(side) or {}).get("definition", {}).get("output") or {})
              .get("properties", {}) for side in ("left", "right")]
    pose_source = all("end_pose" in output for output in fields)
    joint_source = all("joints_pos" in output for output in fields)
    default_pose = "master" in source_roles or any(
        (devices.get(cap["instance_id"], {}).get("semantics") or {}).get("class") == "haptic"
        for cap in selected_inputs.values() if cap)
    return {
        "handles": handles,
        "pose_source": pose_source,
        "joint_source": joint_source,
        "source_roles": sorted(source_roles),
        # A state-only machine may still be a valid operator source if it
        # explicitly declares the master role (for example the Mac virtual
        # master arms). Do not default arbitrary slave-like state to pose mode.
        "default": ("handles" if handles else
                    ("pose_source" if pose_source and default_pose else None)),
    }

def match(descriptor, side, follow=False, input_mode=None):
    """Requirement report for one machine in one platform role.

    ``side`` is ``"master"`` (操作输入侧) or ``"slave"`` (执行输出侧); the
    returned ``requirements`` list is the full plan()-equivalent contract so
    the UI can show satisfied and missing entries with reasons.
    """
    role = str(side or "").strip().lower()
    sides = ("left", "right")
    # Native Agent execution may own one arm; teleoperation still requires its pair.
    if (role == "slave" and (descriptor or {}).get("action", {}).get("space") == "rap_targets"
            and (descriptor or {}).get("capabilities", {}).get("teleop_available") is False):
        sides = tuple((descriptor.get("state") or {}).get("arm_sides") or sides)
    requirements = _state_requirements(descriptor, role, sides)
    rate_hz = None
    if role == "master":
        modes = input_modes(descriptor)
        chosen = input_mode or modes.get("default") or "handles"
        if follow:
            # plan(follow=True) flips roles: the master machine outputs the
            # trajectory while the slave machine streams its own state.
            requirements += _trajectory_requirements(descriptor, "master")
        elif chosen == "handles":
            rate_requirements, rate_hz = _rate_requirements(descriptor, "master")
            # main 语义：hand_guiding 是原生的可选增强，缺它只如实标可选缺失，
            # 不判主端不可用、也不阻断遥操（平台自己转发 state→action）。
            requirements += _hand_guiding_requirements(descriptor, "master") + rate_requirements
        else:
            rate_requirements, rate_hz = _rate_requirements(descriptor, "master")
            role = "master"
            states = _arm_caps(descriptor, role)
            field = "end_pose" if chosen == "pose_source" else "joints_pos"
            for side in ("left", "right"):
                output = ((states.get(side) or {}).get("definition") or {}).get(
                    "output", {}).get("properties", {})
                ok = field in output
                requirements.append(_requirement(
                    f"input.{chosen}.{side}", f"{side} {field}", ok,
                    "" if ok else f"缺少 {field}"))
            requirements += rate_requirements
    elif role == "slave":
        # 有 EEF 轨迹用 EEF；没有则按 collection 关节机型契约判定 joint7 从端。
        trajectory = _trajectory_requirements(descriptor, "slave", sides)
        trajectory_ok = all(item["satisfied"] for item in trajectory)
        joint7, joint7_ok = _joint7_slave_requirements(descriptor, "slave")
        if trajectory_ok:
            requirements += trajectory
        elif joint7_ok:
            requirements += joint7
        else:
            requirements += trajectory
    else:
        raise ValueError("side must be master or slave")
    missing = [item["key"] for item in requirements
               if not item["satisfied"] and not item.get("optional")]
    return {"ok": not missing, "side": role, "follow": bool(follow),
            "input_modes": input_modes(descriptor),
            "rate_hz": rate_hz, "requirements": requirements, "missing": missing,
            "state_targets": [{"instance_id": c["instance_id"], "capability": "state"}
                              for c in _role_caps(descriptor, role).get(("state", "state"), {}).values() if c]}


def state_rate_hz(descriptor, role):
    """The usable state-stream rate for one role's arm pair (plan()'s rate)."""
    return _rate_requirements(descriptor, role)[1]


def gripper_supported(descriptor):
    """Gripper nodes may be children of arms, rather than arm capabilities."""
    caps = gripper_caps(descriptor)
    return len(caps) == 2 and all((c.get("definition") or {}).get("profile") in (
        action_profiles(("arm-gripper-position",)) | {"rap://robodojo/set-gripper/v2",
            "rap://x2real/official/left/gripper/set_gripper_position/v2",
            "rap://x2real/official/right/gripper/set_gripper_position/v2"}) for c in caps.values())


def _arm_caps(descriptor, role):
    return role_caps(descriptor, role).get(("state", "state"), {}) or {}


def _joint_action_caps(descriptor, role):
    return role_caps(descriptor, role).get(("action", "move_joints"), {}) or {}


def _native_pair_groups(descriptor):
    """RAP 原生对组跟随：arm-pair 上声明的 target_groups（投影后已是平台名字）。"""
    groups = []
    for cap in (descriptor or {}).get("rap_capabilities") or []:
        definition = cap.get("definition") or {}
        if definition.get("profile") != PAIR_FOLLOW_PROFILE:
            continue
        semantics = definition.get("semantics") or {}
        for group in semantics.get("target_groups") or []:
            groups.append(set(group))
    return groups


def _joint_requirements(master, slave):
    """关节级镜像：从臂 state.joints_pos → 主臂 move-joints.joint_positions。"""
    requirements = []
    master_joints = _joint_action_caps(master, "master")
    slave_states = _arm_caps(slave, "slave")
    for side in ("left", "right"):
        cap = master_joints.get(side)
        schema = ((cap or {}).get("definition") or {}).get("input", {}).get("properties", {})
        ok = bool(cap) and isinstance(schema.get("joint_positions"), dict)
        requirements.append(_requirement(
            f"joints.{side}", f"{side}_master.move_joints", ok,
            "" if ok else "主端缺少 move-joints（joint_positions 输入）"))
        state = slave_states.get(side)
        output = ((state or {}).get("definition") or {}).get("output", {}).get("properties", {})
        readable = bool(state) and "joints_pos" in output
        requirements.append(_requirement(
            f"joints.{side}.source", f"{side}_slave.joints_pos", readable,
            "" if readable else "从端 state 未声明 joints_pos"))
    return requirements


def follow_modes(master_descriptor, slave_descriptor, *, same_runtime=None):
    """主从跟随（从臂位姿 → 主臂跟随）的可用路径，按优先级给结论。

    角色由应用层定义；这里只按「能力事实 + RAP MAP 契约」判路径，不猜机型：

    1. ``native``：同一 RAP runtime 上 arm-pair 声明了 follow-trajectory/v1，
       且 target_groups 覆盖主臂对 → 直接让 RAP 自己驱动；
    2. ``platform_pose``：主臂各有姿态级动作（move_eef / follow_trajectory）→
       平台读从臂 state、按 14 维动作块驱动主臂；
    3. ``platform_joint``：主臂只有 move-joints → 平台读从臂 joints_pos 透传
       （同构假设，写进 warnings，运行时按长度校验）；
    4. 都不满足才不可用，并列出缺项。
    """
    master = master_descriptor or {}
    slave = slave_descriptor or {}
    if same_runtime is None:
        # 没有连接信息时退回 runtime_id（单机/自带描述的场景）；平台调用方
        # 应当按「两个选择是不是同一个 System0 连接」显式传入。
        same_runtime = bool(master.get("runtime_id")) and (
            master.get("runtime_id") == slave.get("runtime_id"))
    master_arm_ids = {cap["instance_id"] for cap in _arm_caps(master, "master").values() if cap}
    requirements = []
    warnings = []

    native_ok = bool(same_runtime and master_arm_ids
                      and master_arm_ids in _native_pair_groups(master))
    requirements.append(_requirement(
        "native.follow", "RAP 原生对组跟随（arm-pair target_groups）", native_ok,
        "" if native_ok else "需要同一 runtime 上有 arm-pair follow-trajectory 且目标组含主臂对"))

    pose_requirements = _trajectory_requirements(master, "master")
    source_requirements = [
        {**item,'key':'pose_source.'+item['key']}
        for item in _state_requirements(slave,'slave')]
    pose_ok = bool(pose_requirements) and all(
        item["satisfied"] for item in pose_requirements+source_requirements)
    requirements += pose_requirements
    requirements += source_requirements

    joint_requirements = _joint_requirements(master, slave)
    joint_ok = all(item["satisfied"] for item in joint_requirements)
    requirements += joint_requirements
    if joint_ok:
        warnings.append("关节级镜像按同构透传（RAP 未声明 DOF/关节顺序，运行时按长度校验）")

    modes = []
    if native_ok:
        modes.append("native")
    if pose_ok:
        modes.append("platform_pose")
    if joint_ok:
        modes.append("platform_joint")
    mode = modes[0] if modes else None
    requirements.append(_requirement(
        "follow.available", "任一跟随路径可用", bool(modes),
        "" if modes else "原生/姿态级/关节级三条路径都不满足"))
    return {"mode": mode, "modes": modes, "same_runtime": same_runtime,
            "warnings": warnings, "requirements": requirements,
            "missing": [item["key"] for item in requirements
                        if not item["satisfied"] and not item.get("optional")]}


def master_follow_supported(descriptor, slave_descriptor=None):
    """主从跟随是否可用（任一模式）。机器清单没有「另一侧」时按同机判断。"""
    return follow_modes(descriptor, slave_descriptor if slave_descriptor is not None
                        else descriptor)["mode"] is not None

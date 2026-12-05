"""平台功能 → 主/从端 → RAP MAP 能力 的声明式目录。

顺序固定为：功能（feature） → 归属端（master/slave/both） → 依赖的 RAP 能力。
平台只按 Describe 的能力事实判可用，不按机型/实例名写分支。
"""
from __future__ import annotations

from cerebellum_robot.rap_arm_mapping import role_caps, gripper_caps
import system0_requirements as req


def _has_arm_action(descriptor, capability):
    if _descriptor(descriptor).get('rpc_service')=='rap.v3.RAP':
        return bool(_native_actions(descriptor,{capability}))
    caps = role_caps(descriptor, 'slave').get(('action', capability), {})
    return any(caps.values())


def _native_actions(item,names):
    descriptor=_descriptor(item)
    if descriptor.get('rpc_service')!='rap.v3.RAP':return []
    caps=descriptor.get('rap_capabilities') or []
    explicit=any((c.get('definition') or {}).get('access') for c in caps)
    return [c for c in caps if c.get('capability') in names
            and (c.get('definition') or {}).get('kind')=='action'
            and ((c.get('definition') or {}).get('access')=='write' if explicit
                 else (c.get('definition') or {}).get('access')!='read')]


_CAMERA_ROLE_SLOTS = {
    "primary_front_view": "camera_front", "front_view": "camera_front",
    "head": "camera_front", "front": "camera_front", "face": "camera_front",
    "left_wrist_view": "camera_left", "left_wrist": "camera_left",
    "right_wrist_view": "camera_right", "right_wrist": "camera_right",
}


def _camera_slots(descriptor):
    """Canonical camera slots from the frame descriptor or raw RAP facts.

    Native v3 profiles have no legacy ``cameras`` list; derive the slots from
    the declared RGB observations and their device/view semantics instead.
    """
    cameras = (descriptor or {}).get("cameras")
    if cameras:
        return {camera.get("id") for camera in cameras}
    devices = {device.get("instance_id"): device
               for device in (descriptor or {}).get("rap_devices", [])}
    slots = set()
    for cap in (descriptor or {}).get("rap_capabilities", []):
        definition = cap.get("definition") or {}
        if definition.get("kind") != "observation" or cap.get("capability") != "rgb":
            continue
        ident = cap.get("instance_id") or ""
        semantics = definition.get("semantics") or {}
        device_semantics = (devices.get(ident) or {}).get("semantics") or {}
        declared = semantics.get("role") or semantics.get("view") \
            or device_semantics.get("view") or device_semantics.get("role")
        if isinstance(declared, list):
            declared = next((item for item in declared if isinstance(item, str)), None)
        slot = _CAMERA_ROLE_SLOTS.get(declared) if isinstance(declared, str) else None
        if slot is None:
            token = ident.rsplit(".", 1)[-1].lower()
            if token in ("wrist1", "wrist_left"):
                slot = "camera_left"
            elif token in ("wrist2", "wrist_right"):
                slot = "camera_right"
            elif "front" in token or "head" in token or token == "camera":
                slot = "camera_front"
        if slot:
            slots.add(slot)
    return slots


def _feature(fid, label, side, dependencies):
    return {"id": fid, "label": label, "side": side, "requires": dependencies}


#: 每个平台功能都必须在这里说明「归属哪一端」和「依赖哪些 RAP 能力」。
#: 依赖里的 key 是平台语义名，profile/capability 是 RAP MAP 的能力事实。
FEATURES = [
    _feature("state", "状态读取", "slave",
             [("state", "state", "设备状态")]),
    _feature("camera", "相机画面", "slave",
             [("vision/rgb-image", "rgb", "前/腕部相机")]),
    _feature("run", "动作执行", "slave",
             [("motion/arm-ee-trajectory", "follow_trajectory", "逐臂轨迹、关节或位姿动作"),
              ("state/arm", "state", "执行端状态")]),
    _feature("env", "Env/Reset", "slave",
             [("env/reset", "reset", "Env.Reset")]),
    _feature("recording", "录像", "slave",
             [("recording", "record", "录像能力")]),
    _feature("teleop.input", "遥操输入", "master",
             [("state/arm", "state", "主端双臂状态")]),
    _feature("teleop.follow", "主从跟随", "both",
             [("state/arm", "state", "两端状态"),
              ("motion/arm-ee-trajectory", "follow_trajectory", "从端动作")]),
    _feature("gripper", "夹爪", "slave",
             [("motion/arm-gripper-position", "set_gripper_position", "夹爪动作")]),
    _feature("pose_map", "位姿映射（EEF）", "slave",
             [("motion/arm-ee-trajectory", "follow_trajectory", "EEF 轨迹"),
              ("motion/arm-ee-pose", "move_eef", "绝对位姿")]),
    _feature("joint_map", "关节映射", "slave",
             [("motion/joint-position", "move_joints", "关节位置")]),
    _feature("home", "回位", "slave",
             [("motion/arm-home", "ReturnHome", "回位接口")]),
    _feature("calibration", "夹爪零点校准", "slave",
             [("motion/arm-gripper-zero", "CalibrateGripperZero", "校准接口")]),
    _feature("base", "底盘移动", "slave",
             [("state/odometry", "odometry", "底盘里程计"),
              ("motion/base-relative-xy", "move", "相对移动"),
              ("motion/base-relative-yaw", "rotate", "相对旋转")]),
]


def _descriptor(item):
    """Accept either a System0 profile (descriptor nested) or a raw descriptor."""
    if not isinstance(item, dict):
        return {}
    nested = item.get("descriptor")
    return nested if isinstance(nested, dict) and nested else item


def _satisfied(feature_id, master, slave):
    """按能力事实判断单个功能；slave 是执行侧，master 是输入侧。"""
    same = bool(_descriptor(master).get("runtime_id")) and _descriptor(master).get("runtime_id") == _descriptor(slave).get("runtime_id")
    if feature_id == "state":
        ok = any((cap.get('definition') or {}).get('kind') == 'state'
                 for cap in _descriptor(slave).get('rap_capabilities') or [])
        return ok, "" if ok else "从端未声明可读状态"
    if feature_id == "camera":
        slots = _camera_slots(slave)
        ok = {"camera_front"} <= slots
        return ok, "" if ok else "从端缺 camera_front"
    if feature_id == "run":
        descriptor=_descriptor(slave)
        if descriptor.get('rpc_service')=='rap.v3.RAP':
            from system0_devices import readable_targets
            readable={(t['instance_id'],t['capability']) for t in readable_targets(descriptor)}
            states={c.get('instance_id') for c in descriptor.get('rap_capabilities') or []
                    if (c.get('definition') or {}).get('kind')=='state'
                    and (c.get('instance_id'),c.get('capability')) in readable}
            native=_native_actions(descriptor,{'follow_trajectory','move_joints','move_eef','joint_command','effort'})
            ok=any(c.get('instance_id') in states for c in native)
            return ok,'' if ok else '从端未声明同一设备的可写动作与可读状态'
        # 执行侧只要有一条原生动作通路就能跑：EEF 轨迹 / 关节 / 绝对位姿。
        # （RoboDojo 的 move-eef 契约、joint7 的 move_joints 都算，不再只看
        # follow_trajectory；细节缺项仍由 match() 在详情里如实给出。）
        actions = role_caps(slave, "slave")
        paths = {
            "follow_trajectory": actions.get(("action", "follow_trajectory"), {}),
            "move_joints": actions.get(("action", "move_joints"), {}),
            "move_eef": actions.get(("action", "move_eef"), {}),
        }
        states = actions.get(('state', 'state'), {})
        ok = any(cap and states.get(side) for caps in paths.values()
                 for side, cap in caps.items())
        return ok, "" if ok else "从端未声明同一臂的动作与状态"
    if feature_id == "env":
        descriptor = _descriptor(slave)
        environments = {d.get('instance_id') for d in descriptor.get('rap_devices') or []
                        if d.get('type') == 'environment'}
        reset = any(
            cap.get('instance_id') in environments and cap.get('capability') == 'reset'
            and ((cap.get('definition') or {}).get('kind') == 'action'
                 or ((cap.get('definition') or {}).get('kind') == 'service'
                     and (cap.get('definition') or {}).get('access') == 'write'))
            for cap in descriptor.get('rap_capabilities') or [])
        ok = bool(descriptor.get('env')) or reset
        return ok, "" if ok else "从端未声明环境重置"
    if feature_id == "recording":
        descriptor = _descriptor(slave)
        caps = descriptor.get("platform_features") or {}
        interfaces = set(descriptor.get("interfaces") or [])
        recorded = bool(caps.get("recording")) or (
            {"StartRecord", "GetRecordStatus"} <= interfaces)
        return recorded, "" if recorded else "从端无录像能力"
    if feature_id == "teleop.input":
        report = req.match(master, "master")
        return report["ok"], "；".join(report["missing"])
    if feature_id == "teleop.follow":
        mode = req.follow_modes(master, slave, same_runtime=same)
        return mode["mode"] is not None, "；".join(mode.get("missing") or [])
    if feature_id == "gripper":
        caps = gripper_caps(slave)
        ok = bool(caps)
        return ok, "" if ok else "从端未声明夹爪动作"
    if feature_id == "pose_map":
        ok = (_has_arm_action(slave, 'follow_trajectory')
              or _has_arm_action(slave, 'move_eef'))
        return ok, "" if ok else "从端未声明 follow_trajectory / move_eef"
    if feature_id == "joint_map":
        descriptor=_descriptor(slave)
        ok = (bool(_native_actions(descriptor,{'move_joints'}))
              if descriptor.get('rpc_service')=='rap.v3.RAP'
              else _has_arm_action(slave, 'move_joints'))
        return ok, "" if ok else "从端未声明 move_joints"
    if feature_id == "home":
        from rap_discovery import _declared_home_available
        import joint_home
        descriptor = _descriptor(slave)
        if joint_home.rows(descriptor):
            return True, ""
        interfaces = set(descriptor.get("interfaces") or slave.get("interfaces") or [])
        if descriptor.get('rpc_service')=='rap.v3.RAP':
            declared=_declared_home_available(descriptor.get('rap_capabilities'))
            return declared,'' if declared else '从端未声明覆盖实际运动设备的 return_home'
        if "ReturnHome" in interfaces or _declared_home_available(descriptor.get('rap_capabilities')):
            return True, ""
        # 没有原生 ReturnHome 时平台用 move_joints 归零（RoboDojo/joint7），
        # 能力事实有左右臂关节动作就算有归零能力，卡片不能与实际行为矛盾。
        joints = role_caps(slave, "slave").get(("action", "move_joints"), {}) or {}
        ok = bool(joints.get("left") and joints.get("right"))
        return ok, "" if ok else "从端无 ReturnHome / move_joints"
    if feature_id == "calibration":
        interfaces = set(slave.get("interfaces") or [])
        ok = "CalibrateGripperZero" in interfaces
        return ok, "" if ok else "从端无 CalibrateGripperZero"
    if feature_id == "base":
        base_caps = {(cap.get("instance_id"), cap.get("capability"))
                     for cap in _descriptor(slave).get("rap_capabilities", [])}
        ok = {("base", "odometry"), ("base", "move"), ("base", "rotate")} <= base_caps
        return ok, "" if ok else "从端未声明 base odometry/move/rotate"
    return False, "unknown feature"


def report(master, slave, availability=None):
    """返回功能优先的可用性报告；availability 为 GetStatus 的逐能力事实。"""
    master = master or {}
    slave = slave or {}
    items = []
    for feature in FEATURES:
        ok, reason = _satisfied(feature["id"], master, slave)
        if ok and availability is not None and feature["id"] == "base":
            required = [cap for cap in slave.get("rap_capabilities", [])
                        if cap.get("instance_id") == "base"
                        and cap.get("capability") in ("odometry", "move", "rotate")]
            missing = [f"base.{cap.get('capability')}" for cap in required
                       if availability.get((cap.get("instance_id"), cap.get("capability")))
                       != "available"]
            if missing:
                ok = False
                reason = "实时不可用：" + "、".join(missing)
        items.append({**feature, "available": bool(ok), "reason": reason})
    return {"order": ["feature", "side", "requires", "available"],
            "features": items,
            "execution_side": "slave",
            "master": master.get("id"), "slave": slave.get("id")}


def live_activation_ready(descriptor, availability):
    """健康门降级用：按执行所需能力事实判断能否激活（不要求整机 healthy）。

    availability: {(instance_id, capability): "available"|...}，来自 GetStatus。
    """
    descriptor = descriptor or {}
    required = []
    for side in ("left", "right"):
        cap = role_caps(descriptor, "slave").get(("state", "state"), {}).get(side)
        if cap:
            required.append((cap["instance_id"], cap.get("capability", "state"), f"state.{side}"))
    actions = (role_caps(descriptor, "slave").get(("action", "follow_trajectory"), {})
               or role_caps(descriptor, "slave").get(("action", "move_joints"), {}))
    for side in ("left", "right"):
        cap = actions.get(side)
        if cap:
            required.append((cap["instance_id"], cap.get("capability"), f"trajectory.{side}"))
    if any(camera.get("id") == "camera_front" for camera in descriptor.get("cameras", [])):
        front = next((cap for cap in descriptor.get("rap_capabilities", [])
                      if cap.get("instance_id") == "camera.front"
                      and cap.get("definition", {}).get("kind") == "observation"), None)
        if front:
            required.append(("camera.front", front.get("capability"), "camera.front"))
    missing = [label for instance, capability, label in required
               if availability.get((instance, capability)) != "available"]
    return (bool(required) and not missing), missing

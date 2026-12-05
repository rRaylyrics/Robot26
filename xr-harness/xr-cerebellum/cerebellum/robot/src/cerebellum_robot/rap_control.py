"""RAP arm mapping and teleoperation. All movement uses ExecuteAction targets."""
import math
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import grpc
from google.protobuf.json_format import MessageToDict

from .rap_transport import (JOINT_PROFILE, PAIR_FOLLOW_PROFILE, RapTransport,
                             action_targets, struct)
from .rap_arm_mapping import role_caps, output_caps, gripper_range, command_pose_field, measured_pose
from .rap_desktop import HAND_GUIDING_PROFILES, NATIVE_TELEOP_PROFILES
from . import motion_bridge
from .rap_protocol import rap_pb2 as pb

# 臂状态新鲜度门（秒）：超过这么久没有新状态帧就停遥操。默认 1.0s——远程 RAP
# 跨 Wi-Fi 的现场实测里，0.5s 对两条无线链路偏紧（偶发 >0.5s 的 AP 重传/漫游
# 空档就会误杀遥操）；放宽到 1s 只影响「多久判定断流」，断流后仍然立即停，
# 不会拿过期位姿继续发指令。可用环境变量覆盖，夹在 0.3–10s。
DEFAULT_STALE_TIMEOUT_S = 1.0
_STALE_TIMEOUT_ENV = "CEREBELLUM_RAP_STALE_TIMEOUT_S"


def stale_timeout_s():
    raw = os.environ.get(_STALE_TIMEOUT_ENV)
    try:
        value = float(raw) if raw not in (None, "") else DEFAULT_STALE_TIMEOUT_S
    except (TypeError, ValueError):
        value = DEFAULT_STALE_TIMEOUT_S
    return min(10.0, max(0.3, value))


# 远端连接通道选项：keepalive 让「对端死掉/链路黑洞」能在秒级被发现，
# 与状态新鲜度门互为兜底（一个看数据帧、一个看 HTTP/2 链路本身）。
_GRPC_CHANNEL_OPTIONS = (
    ("grpc.keepalive_time_ms", 10000),
    ("grpc.keepalive_timeout_ms", 5000),
    ("grpc.keepalive_permit_without_calls", 1),
    ("grpc.http2.max_pings_without_data", 0),
    ("grpc.http2.min_time_between_pings_ms", 10000),
    ("grpc.http2.min_ping_interval_without_data_ms", 10000),
)


def pair(description, kind, role):
    caps = (role_caps(description, role).get(("state", "state"), {})
            if kind == "state" else output_caps(description, role))
    result = []
    for side in ("left", "right"):
        cap = caps.get(side)
        if cap is None:
            raise ValueError(f"RAP requires one {role} {side} {kind} capability")
        semantics = cap["definition"].get("semantics", {})
        if semantics.get("position_unit") != "m":
            raise ValueError("RAP arm mapping requires metres")
        if kind == "state" and semantics.get("gripper_unit") not in (None, "rad", "normalized_0_1"):
            raise ValueError("RAP arm mapping has unsupported gripper units")
        if kind == "state" or cap.get("capability") == "move_eef":
            if semantics.get("pose_format") != "xyz_xyzw":
                raise ValueError("RAP arm mapping requires xyz_xyzw poses")
        elif semantics.get("layout") != "xyz_rpy_gripper" or semantics.get("angle_unit") != "rad":
            raise ValueError("RAP arm mapping requires xyz_rpy_gripper actions in radians")
        result.append(cap)
    return result


def _addr(profile):
    """一个 System0 选择的连接地址（同机判定的唯一可靠依据）。"""
    return str(((profile or {}).get("connection") or {}).get("motion_addr") or "")


def _pair_follow_cap(descriptor, arm_ids):
    """RAP 原生对组跟随：arm-pair 上声明 follow-trajectory 且目标组覆盖这些臂。"""
    wanted = set(arm_ids)
    for cap in (descriptor or {}).get("rap_capabilities") or []:
        definition = cap.get("definition") or {}
        if definition.get("profile") != PAIR_FOLLOW_PROFILE:
            continue
        groups = [set(group) for group in
                  (definition.get("semantics") or {}).get("target_groups") or []]
        if wanted in groups:
            return cap
    return None


def _joint_caps(descriptor, role):
    """主臂的关节动作（move-joints）两枚，用来做关节级镜像。"""
    caps = role_caps(descriptor, role).get(("action", "move_joints"), {}) or {}
    ordered = [caps.get(side) for side in ("left", "right")]
    return ordered if all(ordered) else []


def _adapter_meta(mode, descriptor):
    """执行适配器元数据：由能力决定，不按机型名字。"""
    if mode in ("joint", "joint_slave"):
        return {key: motion_bridge.ADAPTERS["joint_positions"][key]
                for key in ("id", "label", "capability", "action")}
    if mode == "native":
        return {"id": "native_pair_follow", "label": "RAP 原生对组跟随",
                "capability": "follow_trajectory", "action": "native_pair"}
    selected = motion_bridge.select_adapter(descriptor)
    if selected:
        return {key: selected[key] for key in ("id", "label", "capability", "action")}
    return {"id": "unsupported", "label": "无可用适配器", "capability": "", "action": ""}


def plan(source, destination, *, follow=False, reverse_gripper=False,
         input_mode="handles", input_role="master", prefer_native=True):
    """Resolve connected System0 choices on activation, never guess an endpoint.

    ``follow=True`` 是主从跟随（读从臂 state → 命令主臂跟随），角色由应用层
    定义；路径按能力事实选，优先级：

    1. ``native``：同一 runtime 上 arm-pair 声明了 follow-trajectory 且目标组
       覆盖主臂对 → 让 RAP 自己驱动（一份 14 维对组动作）；
    2. ``platform_pose``：主臂各有姿态级动作（move_eef / follow_trajectory）→
       平台按 14 维动作块驱动；
    3. ``platform_joint``：主臂只有 move-joints → 平台读从臂 joints_pos 透传。
    """
    src, dst = source["descriptor"], destination["descriptor"]
    if follow and dst.get("motion_contract") == "rap://robodojo/move-joints/v2":
        raise ValueError("原生关节模型动作尚不支持主臂镜像；可使用 RAP State 遥操作")
    mode = "pose"
    if not follow:
        inputs = pair(src, "state", input_role)
        output_states = pair(dst, "state", "slave")
        if input_mode == "joint_source":
            joint_caps = _joint_caps(dst, "slave")
            if not joint_caps:
                raise ValueError("joint source requires slave move_joints")
            outputs = joint_caps
            mode = "joint_slave"
        elif input_mode == "pose_source":
            try:
                outputs = pair(dst, "action", "slave")
            except ValueError:
                outputs = output_caps(dst, "slave")
                if not all(outputs.get(side) for side in ("left", "right")):
                    raise ValueError("pose source requires a slave pose/trajectory action")
                outputs = [outputs["left"], outputs["right"]]
            mode = "pose"
        else:
            try:
                outputs = pair(dst, "action", "slave")
            except ValueError:
                joint_caps = _joint_caps(dst, "slave")
                if not joint_caps:
                    raise
                outputs = joint_caps
                mode = "joint_slave"
        pair_cap = None
    else:
        inputs = pair(dst, "state", "slave")
        master_states = pair(src, "state", "master")
        # runtime_id 是机型/运行时名字，两台同型号机器会相同；同机判定必须看
        # 实际连接地址，否则会把跨机当同机（原生对组/单次 ExecuteAction 都会错）。
        same_runtime = (_addr(source) == _addr(destination))
        pair_cap = (_pair_follow_cap(src, [c["instance_id"] for c in master_states])
                    if same_runtime else None)
        pose_caps = output_caps(src, "master")
        has_pose = all(pose_caps.get(side) for side in ("left", "right"))
        joint_caps = _joint_caps(src, "master")
        if pair_cap is not None:
            mode = "native"
            outputs, output_states = master_states, master_states
        elif has_pose:
            mode = "pose"
            outputs, output_states = pair(src, "action", "master"), master_states
        elif joint_caps:
            mode = "joint"
            outputs, output_states = joint_caps, master_states
        else:
            raise ValueError(
                "master arms offer no follow path: need arm-pair follow-trajectory, "
                "pose-level action (move_eef/follow_trajectory) or move-joints")
        source, destination = destination, source
        src, dst = dst, src
    src_ids = [c["instance_id"] for c in inputs]
    dst_ids = [c["instance_id"] for c in outputs]
    same = _addr(source) == _addr(destination)
    if same and set(src_ids) & set(dst_ids):
        raise ValueError("input and output arms must be distinct on the same RAP")
    guiding = []
    if not follow:
        # hand_guiding 是「让主臂可被手拖/重力补偿」的原生增强，不是遥操数据链
        # 的必需项：主臂能读 state、从臂能被命令，平台自己的转发就能工作。
        available = {c["instance_id"] for c in src.get("rap_capabilities", [])
                     if c.get("capability") == "hand_guiding"
                     and c["definition"]["profile"] in HAND_GUIDING_PROFILES}
        # hand_guiding 只是「让主臂可被手拖/重力补偿」的原生增强，不是遥操数据
        # 链的必需项：主臂能读 state、从臂能被命令，平台自己的转发就能工作。
        # 是否把 handles 作为可选输入方式由 system0_requirements.input_modes 判，
        # plan() 对缺失一律降级为 guiding=[]，不拒绝整条链路。
        guiding = [key for key in src_ids if key in available] if input_mode == "handles" else []
    if mode == "pose":
        for cap in outputs:
            groups = cap["definition"]["semantics"].get("target_groups", [])
            if (set(dst_ids) not in [set(group) for group in groups]
                    and not cap["definition"]["semantics"].get("synchronous_targets")):
                raise ValueError("RAP output does not support the selected target group")
    rate = min(20, *(c["definition"]["semantics"].get("max_rate_hz", 20) for c in inputs))
    if rate < 10:
        raise ValueError("teleoperation requires arm State at 10 Hz or more")
    if mode == "joint_slave":
        return {"source": source["connection"]["motion_addr"],
                "destination": destination["connection"]["motion_addr"],
                "inputs": src_ids, "outputs": dst_ids, "guiding": [],
                "same_runtime": same, "rate_hz": rate, "mode": mode,
                "control_dt_s": max(.1, 1 / rate), "interpolation": 0,
                "step_limits": [None, None], "output_capabilities": ["move_joints"] * 2,
                "adapter": _adapter_meta("joint_slave", dst),
                "input_mode": input_mode, "input_role": input_role,
                "grippers": [False, False], "gripper_ranges": [[0, 1], [0, 1]],
                "gripper_source_ranges": [[0, 1], [0, 1]], "reverse_gripper": False}

    if follow and mode in ("native", "joint"):
        # 关节/原生对组两条路径不做姿态插值的硬校验：joint 是关节透传，native
        # 由 RAP 自己按对组执行；gripper 仍按「从臂 state 量程 → 主臂 state 量程」映射。
        writable, ranges, source_ranges = [], [], []
        for input_cap, state_cap in zip(inputs, output_states):
            source_range = gripper_range(dst, input_cap)
            target_range = gripper_range(src, state_cap)
            writable.append(bool(source_range and target_range))
            ranges.append(target_range or [0, 1])
            source_ranges.append(source_range or [0, 1])
        config = {"source": source["connection"]["motion_addr"],
                  "destination": destination["connection"]["motion_addr"],
                  "inputs": src_ids, "outputs": [c["instance_id"] for c in output_states],
                  "guiding": [], "same_runtime": same, "rate_hz": rate,
                  "control_dt_s": 1 / rate, "interpolation": 0, "mode": mode,
                  "step_limits": [None, None],
                  "output_capabilities": (["follow_trajectory"] * 2 if mode == "native"
                                          else ["move_joints"] * 2),
                  "adapter": _adapter_meta(mode, dst),
                  "input_mode": input_mode, "input_role": input_role,
                  "grippers": writable, "gripper_ranges": ranges,
                  "gripper_source_ranges": source_ranges,
                  "reverse_gripper": bool(reverse_gripper)}
        if mode == "native":
            config["pair_instance"] = pair_cap["instance_id"]
            config["pair_capability"] = pair_cap.get("capability", "follow_trajectory")
        return config

    native = [c.get("capability") == "move_eef" for c in outputs]
    schemas = [c["definition"].get("input", {}).get("properties", {}) for c in outputs]
    if any(is_native and "target_pose" not in schema for is_native, schema in zip(native, schemas)):
        raise ValueError("RAP move_eef requires target_pose input")
    minimum_dt = max(s.get("control_dt_s", {}).get("minimum", .005) for s in schemas)
    maximum_interpolation = min(s.get("interpolation", {}).get("maximum", 20) for s in schemas)
    ticks = min(int(maximum_interpolation)+1, int(1/rate/minimum_dt))
    if ticks < 2:
        raise ValueError("RAP trajectory timing cannot sustain the input rate")
    limits = [[c["definition"]["semantics"].get(key) for key in
               ("max_position_step_m", "max_rotation_step_rad")] for c in outputs]
    # Optional SDK publication metadata, not a platform availability gate.
    # Missing axes stay None and are delegated to the SDK; declared values are
    # forwarded exactly as typed/declared.  Only malformed declarations fail.
    for limit, is_native in zip(limits, native):
        if is_native:
            continue
        for value in limit:
            if value is None:
                continue
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(
                    "RAP output position and rotation step limits must be positive and finite when declared")
    writable, ranges, source_ranges = [], [], []
    for input_cap, output_cap, state_cap, schema, is_native in zip(inputs, outputs, output_states, schemas, native):
        ins = input_cap["definition"].get("semantics", {})
        outs = output_cap["definition"].get("semantics", {})
        source_range = gripper_range(src, input_cap)
        target_range = gripper_range(dst, state_cap)
        can_map = bool(target_range and source_range)
        writable.append(bool(outs.get("gripper_writable", True) and can_map
                             and (not is_native or "gripper" in schema)))
        ranges.append(target_range or [0, 1])
        source_ranges.append(source_range)
    config = {"source": source["connection"]["motion_addr"],
            "destination": destination["connection"]["motion_addr"],
            "inputs": src_ids, "outputs": dst_ids, "guiding": guiding,
            "same_runtime": same, "rate_hz": rate, "mode": mode,
            "control_dt_s": 1/rate/ticks, "interpolation": ticks-1,
            "step_limits": [None if is_native else limit for limit, is_native in zip(limits, native)],
            "output_capabilities": [c.get("capability", "follow_trajectory") for c in outputs],
            "output_pose_fields": [command_pose_field(state, action) for state, action in zip(output_states, outputs)],
            "input_pose_fields": ([command_pose_field(state, output_caps(src, "slave").get(side))
                for state, side in zip(inputs, ("left", "right"))] if follow else ["end_pose", "end_pose"]),
            "output_options": [{"mode": "track"} if (
                "track" in schema.get("mode", {}).get("enum", [])
                and cap["definition"].get("semantics", {}).get("track_completion") == "commands_sent")
                else {} for cap, schema in zip(outputs, schemas)],
            "adapter": _adapter_meta(mode, dst),
            "input_mode": input_mode, "input_role": input_role,
            "grippers": writable, "gripper_ranges": ranges, "gripper_source_ranges": source_ranges,
            "reverse_gripper": bool(reverse_gripper)}
    # The device owns the low-latency native bridge. Same address alone is
    # insufficient: only select a declared action for these exact physical arms.
    if prefer_native and not follow and same and input_mode == "handles" and not reverse_gripper:
        for cap in src.get("rap_capabilities", []):
            definition = cap.get("definition", {})
            semantics = definition.get("semantics", {})
            if (definition.get("profile") in NATIVE_TELEOP_PROFILES
                    and definition.get("kind") == "action"
                    and semantics.get("source_instances") == src_ids
                    and semantics.get("destination_instances") == dst_ids):
                config.update(mode="native_teleop", platform_mode=mode,
                    platform_adapter=config["adapter"],
                    native_target={"instance_id": cap["instance_id"], "capability": cap["capability"]},
                    adapter={"id": "native_teleoperation", "label": "RAP 原厂同机遥操",
                             "capability": cap["capability"], "action": "native_teleop"})
                break
    return config


def multiply(a, b):
    x,y,z,w = a; X,Y,Z,W = b
    return [w*X+x*W+y*Z-z*Y, w*Y-x*Z+y*W+z*X, w*Z+x*Y-y*X+z*W, w*W-x*X-y*Y-z*Z]


def inverse(q):
    return [-q[0], -q[1], -q[2], q[3]]


def rpy(q):
    x,y,z,w = q
    return [math.atan2(2*(w*x+y*z), 1-2*(x*x+y*y)),
            math.asin(max(-1, min(1, 2*(w*y-z*x)))),
            math.atan2(2*(w*z+x*y), 1-2*(y*y+z*z))]


def quaternion(angles):
    r,p,y = (v/2 for v in angles)
    sr,sp,sy = map(math.sin,(r,p,y)); cr,cp,cy = map(math.cos,(r,p,y))
    return [sr*cp*cy-cr*sp*sy, cr*sp*cy+sr*cp*sy, cr*cp*sy-sr*sp*cy, cr*cp*cy+sr*sp*sy]


def states(frame, ids):
    if len(frame.samples) != len(ids) or {s.target.instance_id for s in frame.samples} != set(ids):
        raise ValueError("RAP returned unexpected arm states")
    result = {}
    for sample in frame.samples:
        if (sample.target.capability != "state" or sample.WhichOneof("payload") != "values"
                or sample.timestamp_unix_ns <= 0):
            raise ValueError("RAP returned invalid arm state payload")
        value = MessageToDict(sample.values)
        pose = value.get("end_pose", [])
        if (len(pose) != 7 or not all(math.isfinite(v) for v in [*pose, value.get("gripper", 0)])
                or not .9 <= math.sqrt(sum(v*v for v in pose[3:])) <= 1.1):
            raise ValueError("RAP returned invalid arm pose/gripper")
        length = math.sqrt(sum(v*v for v in pose[3:]))
        value["end_pose"] = pose[:3] + [v/length for v in pose[3:]]
        result[sample.target.instance_id] = value
    return [result[key] for key in ids]


def read(transport, ids):
    call = transport.state.Read(pb.ReadRequest(
        targets=[pb.TargetRef(instance_id=key, capability="state") for key in ids]), timeout=3)
    try:
        return states(next(call), ids)
    finally:
        call.cancel()


def command_states(values, fields=None):
    return [{**value, "end_pose": measured_pose(value, field)}
            for value, field in zip(values, fields or ["end_pose"] * len(values))]


def with_follow_reference(config, transport_for):
    """Capture one coordinate transform for all chunks and gestures of a task."""
    if not config or config.get("mode") not in ("pose", "native") or config.get("pose_reference"):
        return config
    source = transport_for(config["source"])
    inputs, outputs = config["inputs"], config["outputs"]
    if config["same_runtime"]:
        samples = read(source, inputs + outputs)
        src, dst = samples[:len(inputs)], samples[len(inputs):]
    else:
        destination = transport_for(config["destination"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(read, destination, outputs)
            src, dst = read(source, inputs), pending.result()
    src = command_states(src, config.get("input_pose_fields"))
    dst = command_states(dst, config.get("output_pose_fields"))
    reference = {"source": [{k: arm[k] for k in ("end_pose", "policy_state", "policy_pose_reference")
                             if k in arm} for arm in src],
                 "destination": [{"end_pose": arm["end_pose"]} for arm in dst]}
    return {**config, "pose_reference": reference}


def _mirror_command_frame(states, ordered):
    result = list(states)
    # Policy commands may use the episode's initial EE frame, while Read's
    # end_pose is world-relative. Rebase using that same sample's explicitly
    # declared policy pose, never mixing coordinates or guessing a frame.
    for index, action in enumerate(ordered):
        frame = action.get("cmd_frame", "native")
        if frame == "init_ee_pose":
            state = result[index]
            policy = state.get("policy_state")
            if (state.get("policy_pose_reference") != frame or not isinstance(policy, list)
                    or len(policy) != 7 or not all(isinstance(v, (int, float))
                        and not isinstance(v, bool) and math.isfinite(v) for v in policy)):
                raise ValueError("mirror requires declared init_ee_pose policy state")
            result[index] = {**state, "end_pose": policy[:3] + quaternion(policy[3:6])}
        elif frame != "native":
            raise ValueError(f"unsupported mirror command frame: {frame}")
    return result


class Mapping:
    def __init__(self, config, source, destination):
        self.config, self.source, self.destination = config, source, destination

    def rows(self, values):
        result = []
        for i, (value, src, dst) in enumerate(zip(values, self.source, self.destination)):
            a, b, current = src["end_pose"], dst["end_pose"], value["end_pose"]
            rotation = multiply(b[3:], inverse(a[3:]))
            delta = multiply(multiply(rotation, [current[j]-a[j] for j in range(3)]+[0]), inverse(rotation))
            pose = [b[j]+delta[j] for j in range(3)] + rpy(multiply(rotation, current[3:]))
            grip = None
            if self.config["grippers"][i]:
                low, high = self.config["gripper_ranges"][i]
                src_low, src_high = self.config["gripper_source_ranges"][i]
                opening = max(0, min(1, (value["gripper"]-src_low)/(src_high-src_low)))
                if self.config.get("reverse_gripper"):
                    opening = 1-opening
                grip = low + opening*(high-low)
            result.append(pose+[grip])
        return result


def bounded_rows(rows, feedback, limits):
    """Legacy compatibility passthrough: the SDK owns pose/motion limits.

    ``step_limits`` is accepted only as legacy metadata.  This function does not
    clip, blend, or shrink a target pose: real declared SDK limits are forwarded
    to and enforced by the SDK, while absent limits are delegated to the SDK.
    Rows are returned unchanged and the caller's rows are never mutated.
    """
    del feedback, limits
    return list(rows)

def output_targets(config, rows):
    targets = []
    names = config.get("output_capabilities", ["follow_trajectory"]*len(config["outputs"]))
    options = config.get("output_options", [{} for _ in names])
    for key, name, row, extra in zip(config["outputs"], names, rows, options):
        if name == "move_eef":
            action = {"target_pose": row[:3] + quaternion(row[3:6]), "completion": "commands_sent"}
            if row[6] is not None:
                action["gripper"] = row[6]
        else:
            action = {"steps": [row], "control_dt_s": config["control_dt_s"],
                      "interpolation": config["interpolation"], "completion": "commands_sent"}
        targets.append(pb.ActionTarget(instance_id=key, capability=name, action=struct({**action, **extra})))
    return targets


def _joint_slave_targets(config, source_state):
    """通用 joint7 从端：主臂 state.joints_pos → 从臂 move_joints。"""
    targets = []
    duration = max(.1, float(config.get("control_dt_s") or .1))
    for key, value in zip(config["outputs"], source_state):
        joints = list(value.get("joints_pos") or [])
        if not joints:
            raise ValueError("joint slave requires joints_pos from master RAP arm state")
        targets.append(pb.ActionTarget(instance_id=key, capability="move_joints",
            action=struct({"joint_positions": joints, "duration_s": duration,
                           "steps": 1, "completion": "commands_sent"})))
    return targets



class Teleoperation:
    """Latest-state forwarding with owned actions, bounded input age and cleanup."""
    def __init__(self, config):
        self.config = config
        # SDK cold activation can take several seconds; State freshness remains 500 ms.
        self.request_id = "teleop-" + uuid.uuid4().hex
        self.stop_event, self.ready, self.done = threading.Event(), threading.Event(), threading.Event()
        self.condition = threading.Condition()
        self.latest = {}
        self.received = {}
        self.progress = 0
        self.error = ""
        self.closed = False
        self.action = None
        self.guide_ready, self.guide_done = threading.Event(), threading.Event()
        self.guide_progress = 0
        self.guide_action = None
        self.stale_timeout_s = stale_timeout_s()
        self.channels = [grpc.insecure_channel(config[key], options=_GRPC_CHANNEL_OPTIONS)
                         for key in ("source", "destination")]
        self.source, self.destination = (RapTransport(c, address=config[key])
                                         for c, key in zip(self.channels, ("source", "destination")))

    # ── 断流诊断：把「哪一侧、断了多久、对端地址」写进错误，而不是让 gRPC 的
    #    "Exception iterating requests!"（请求生成器抛异常的包装）盖住真因。 ──
    def _peer(self, side):
        return str(self.config.get(side) or "?")

    def _side_label(self, side):
        return "主端(操作输入侧)" if side == "source" else "从端(执行输出侧)"

    def _stale_message(self, side, age_s, *, detail=""):
        message = (f"RAP {self._side_label(side)} 臂状态断流 {age_s:.2f}s"
                   f"（{self._peer(side)}；阈值 {self.stale_timeout_s:.1f}s）")
        return f"{message}：{detail}" if detail else message

    def _oldest_state_age(self):
        side = min(self.received, key=lambda key: self.received[key])
        return side, time.monotonic() - self.received[side]

    def _raise_if_stale(self):
        side, age = self._oldest_state_age()
        if age <= self.stale_timeout_s:
            return
        message = self._stale_message(side, age)
        if self.error != message:
            self.error = message
            print(f"[teleop] {message}", flush=True)
        raise RuntimeError(message)

    def _note_error(self, message):
        """记下第一现场（_read 与请求生成器可能同时撞上，保留最具体的那条）。"""
        if not self.error:
            self.error = message
            print(f"[teleop] {message}", flush=True)

    def start(self):
        inputs = read(self.source, self.config["inputs"])
        outputs = command_states(read(self.destination, self.config["outputs"]),
                                 self.config.get("output_pose_fields"))
        if self.config.get("mode") == "joint_slave":
            missing = [side for side, value in zip(self.config["inputs"], inputs)
                       if not value.get("joints_pos")]
            if missing:
                raise ValueError(
                    "joint slave requires master arm joints_pos; selected master has none: "
                    + ", ".join(missing))
        self.mapping = None if self.config.get("mode") == "joint_slave" else Mapping(
            self.config, inputs, outputs)
        self.latest = {"source": inputs, "destination": outputs}
        self.received = dict.fromkeys(self.latest, time.monotonic())
        self.readers = [threading.Thread(target=self._read, args=(side, ids), daemon=True)
                        for side, ids in (("source", self.config["inputs"]),
                                          ("destination", self.config["outputs"]))]
        self.worker = threading.Thread(target=self._run, daemon=True)
        for reader in self.readers:
            reader.start()
        self.worker.start()
        if not self.ready.wait(10) or self.error:
            self.stop()
            raise RuntimeError(self.error or "RAP teleoperation did not start")
        return self

    def _guiding_targets(self):
        return [pb.ActionTarget(instance_id=key, capability="hand_guiding", action=struct({}))
                for key in self.config.get("guiding", [])]

    def _guide_requests(self):
        sequence = 1
        while not self.stop_event.is_set():
            with self.condition:
                while sequence > self.guide_progress + 1 and not self.stop_event.is_set():
                    self.condition.wait(.05)
                if self.stop_event.is_set():
                    break
            yield pb.ActionInput(request_id=self.request_id+"-input", sequence=sequence,
                input_timeout_ms=10000, targets=self._guiding_targets())
            sequence += 1
        # Half-close requests and keep the response side available for the
        # terminal action event while stop() cancels this particular action.
        return

    def _guide(self):
        try:
            for event in self.source.motion.ExecuteAction(self._guide_requests()):
                with self.condition:
                    self.guide_action = event.action
                    self.guide_progress = event.action.executed_sequence
                    self.condition.notify_all()
                if self.guide_progress:
                    self.guide_ready.set()
                if event.action.status == "failed":
                    raise RuntimeError(event.action.error)
            if not self.stop_event.is_set():
                raise RuntimeError("input hand guiding ended")
        except Exception as exc:
            if not self.stop_event.is_set():
                self._note_error(str(exc))
                self.stop_event.set()
        finally:
            self.guide_ready.set()
            self.guide_done.set()

    def _read(self, side, ids):
        config = self.config
        call = getattr(self, side).state.Read(pb.ReadRequest(
            targets=[pb.TargetRef(instance_id=key, capability="state") for key in ids],
            mode=pb.CONTINUOUS, rate_hz=config["rate_hz"]))
        stamps = {}
        changed = {key: time.monotonic() for key in ids}
        try:
            for frame in call:
                values = states(frame, ids)
                if side == "destination":
                    values = command_states(values, config.get("output_pose_fields"))
                current = {s.target.instance_id: s.timestamp_unix_ns for s in frame.samples}
                now = time.monotonic()
                for key, stamp in current.items():
                    if stamp < stamps.get(key, 0):
                        raise RuntimeError(
                            f"RAP {self._side_label(side)} 状态时钟回退（{self._peer(side)}）：{key}")
                    if stamp != stamps.get(key):
                        changed[key] = now
                    if now - changed[key] > self.stale_timeout_s:
                        raise RuntimeError(self._stale_message(side, now - changed[key], detail=key))
                with self.condition:
                    if current != stamps:
                        self.latest[side], self.received[side] = values, now
                        stamps = current
                    self.condition.notify_all()
                if self.stop_event.is_set():
                    break
            if not self.stop_event.is_set():
                raise RuntimeError(
                    f"RAP {self._side_label(side)} 臂状态流被对端结束（{self._peer(side)}）")
        except Exception as exc:
            if not self.stop_event.is_set():
                self._note_error(str(exc))
                self.stop_event.set()
        finally:
            call.cancel()

    def _requests(self):
        sequence = 1
        period = 1 / float(self.config["rate_hz"])
        next_send = time.monotonic()
        while not self.stop_event.is_set():
            if self.stop_event.wait(max(0, next_send - time.monotonic())):
                break
            with self.condition:
                while sequence > self.progress + 1 and not self.stop_event.is_set():
                    self.condition.wait(.05)
                    if not self.stop_event.is_set():
                        self._raise_if_stale()
                if self.stop_event.is_set():
                    break
                self._raise_if_stale()
                if self.config.get("mode") == "native_teleop":
                    targets = [pb.ActionTarget(**self.config["native_target"], action=struct({}))]
                    rows = None
                elif self.config.get("mode") == "joint_slave":
                    targets = _joint_slave_targets(self.config, self.latest["source"])
                    rows = None
                else:
                    rows = self.mapping.rows(self.latest["source"])
            if self.config.get("mode") not in ("joint_slave", "native_teleop"):
                targets = output_targets(self.config, rows)
            if self.config["same_runtime"] and self.config.get("mode") != "native_teleop":
                targets += self._guiding_targets()
            # Fast simulation ACKs must not accelerate the operator's declared
            # sampling cadence or replay the same input at an unbounded rate.
            next_send = time.monotonic() + period
            yield pb.ActionInput(request_id=self.request_id, sequence=sequence,
                                input_timeout_ms=10000, targets=targets)
            sequence += 1
        # A normal stop ends requests without aborting gRPC feedback. The
        # gateway needs that feedback, including the terminal stop receipt.
        return

    def _run(self):
        try:
            if self.config.get("mode") != "joint_slave" and self.config.get("guiding") and not self.config["same_runtime"]:
                self.guide_worker = threading.Thread(target=self._guide, daemon=True)
                self.guide_worker.start()
                if not self.guide_ready.wait(8) or self.error:
                    raise RuntimeError(self.error or "input hand guiding did not start")
            for event in self.destination.motion.ExecuteAction(self._requests()):
                self.action = event.action
                with self.condition:
                    self.progress = event.action.executed_sequence
                    self.condition.notify_all()
                if self.progress:
                    self.ready.set()
                if event.action.status == "failed":
                    raise RuntimeError(event.action.error)
            if not self.stop_event.is_set():
                raise RuntimeError(
                    f"RAP {self._side_label('destination')} 动作流被对端结束"
                    f"（{self._peer('destination')}）")
        except Exception as exc:
            if not self.stop_event.is_set():
                self._note_error(str(exc))
        finally:
            self.stop_event.set()
            self.ready.set()
            self.done.set()

    @staticmethod
    def _confirm_stopped(transport, request_id, action):
        """Read back the same operation after a lost Cancel response."""
        action_id = action.action_id if action is not None else ""
        query = (pb.ActionQuery(action_id=action_id) if action_id
                 else pb.ActionQuery(request_id=request_id))
        status = transport.action_status(query, timeout=3)
        if (status.request_id != request_id or (action_id and status.action_id != action_id)
                or status.status not in {"succeeded", "failed", "cancelled"}
                or status.error.startswith("stop failed:")):
            raise RuntimeError("RAP teleoperation terminal state is unconfirmed")
        runtime = transport.status(timeout=3)
        if runtime.busy or runtime.control_error:
            raise RuntimeError(runtime.control_error or "RAP still owns motion")

    def stop(self):
        if self.closed:
            return
        self.stop_event.set()
        with self.condition:
            self.condition.notify_all()
        owned = [(self.destination, self.request_id, self.action)]
        if hasattr(self, "guide_worker"):
            owned.append((self.source, self.request_id+"-input", self.guide_action))
        errors = []
        for transport, request_id, action in owned:
            try:
                status = transport.control('cancel', pb.ActionQuery(request_id=request_id), timeout=10)
                if status.status == "running":
                    raise RuntimeError("RAP teleoperation still owns motion")
                if status.error.startswith("stop failed:"):
                    raise RuntimeError(status.error)
            except grpc.RpcError as exc:
                if exc.code() in (grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAVAILABLE):
                    try:
                        self._confirm_stopped(transport, request_id, action)
                    except Exception as confirmation_error:
                        errors.append(confirmation_error)
                elif exc.code() != grpc.StatusCode.NOT_FOUND:
                    errors.append(exc)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]
        if hasattr(self, "worker") and not self.done.wait(10):
            raise RuntimeError("RAP teleoperation cleanup timed out")
        if hasattr(self, "guide_worker") and not self.guide_done.wait(10):
            raise RuntimeError("RAP input hand guiding cleanup timed out")
        for channel in self.channels:
            channel.close()
        self.closed = True


def _joint_mirror_targets(config, source_state):
    """关节级镜像：把从臂当前 joints_pos 透传给主臂 move-joints。

    RAP 没声明主/从关节的对应关系时按同构处理（config 由 plan() 记录
    mode=platform_joint）；运行期由 RAP 侧校验关节数与量纲，失败会如实报错。
    """
    targets = []
    for index, (key, value) in enumerate(zip(config["outputs"], source_state)):
        joints = list(value.get("joints_pos") or [])
        if not joints:
            raise ValueError("joint mirror requires source joints_pos from RAP arm state")
        action = {"joint_positions": joints, "steps": 1, "completion": "commands_sent"}
        if index < len(config["grippers"]) and config["grippers"][index]:
            low, high = config["gripper_ranges"][index]
            src_low, src_high = config["gripper_source_ranges"][index]
            opening = max(0, min(1, (float(value.get("gripper", 0)) - src_low) / (src_high - src_low)))
            if config.get("reverse_gripper"):
                opening = 1 - opening
            action["gripper"] = low + opening * (high - low)
        targets.append(pb.ActionTarget(instance_id=key, capability="move_joints",
                                       action=struct(action)))
    return targets


def _execute_mirror(transport, destination, primary_targets, mirrored, config, kwargs):
    """把「从臂动作」与「主臂镜像动作」一起发；同 runtime 一次原子提交。"""
    if config["same_runtime"]:
        return transport.execute(primary_targets + mirrored, **kwargs)
    failed = threading.Event()
    original = kwargs.get("preempt_check")

    def preempt():
        return "paired RAP action ended" if failed.is_set() else original() if original else None

    def execute(client, selected, suffix):
        try:
            result = client.execute(selected, **{**kwargs, "preempt_check": preempt,
                "request_id": (kwargs.get("request_id") or uuid.uuid4().hex) + suffix})
            if result[0].status != "succeeded":
                failed.set()
            return result
        except Exception:
            failed.set()
            raise

    with ThreadPoolExecutor(max_workers=2) as workers:
        output = workers.submit(execute, destination, mirrored, "-follow")
        primary = workers.submit(execute, transport, primary_targets, "")
        result, follow_result = primary.result(), output.result()
    if follow_result[0].status != "succeeded":
        raise RuntimeError(follow_result[0].error or "paired RAP follow did not complete")
    return result


def mirror(transport, targets, config, **kwargs):
    """Build mirrored arm targets from State; one batch on the same runtime.

    按 ``config["mode"]`` 分三种（plan() 决定）：
    * ``native``：一份 14 维对组动作打到 arm-pair，RAP 自己驱动主臂对；
    * ``joint``：从臂 joints_pos 透传到主臂 move-joints；
    * ``pose``（默认）：姿态级 14 维动作块，兼容原有桌面主从机。
    """
    mode = str(config.get("mode") or "pose")
    with grpc.insecure_channel(config["destination"]) as channel:
        destination = transport if config["same_runtime"] else RapTransport(channel, address=config["destination"])
        # Application aliases must be resolved before matching native config IDs,
        # just as they are before Write. Describe owns this mapping.
        targets = transport._tx_targets(targets)
        inputs = [transport._tx_target(pb.TargetRef(instance_id=key, capability="state")).instance_id
                  for key in config["inputs"]]
        actions = {t["instance_id"]: t["action"] for t in targets}
        if len(actions) != len(targets) or len(set(inputs)) != len(inputs) or set(inputs) != set(actions):
            raise ValueError("mirror inputs must match the declared primary action targets")
        ordered = [actions[key] for key in inputs]
        source_state = command_states(read(transport, inputs), config.get("input_pose_fields"))
        if mode == "joint":
            return _execute_mirror(transport, destination, targets,
                                   _joint_mirror_targets(config, source_state),
                                   config, kwargs)
        reference = config.get("pose_reference")
        source_state = _mirror_command_frame(source_state, ordered)
        if reference:
            source_origin = _mirror_command_frame(reference["source"], ordered)
            destination_origin = reference["destination"]
        else:
            source_origin = source_state
            destination_origin = command_states(read(destination, config["outputs"]), config.get("output_pose_fields"))
        mapping = Mapping(config, source_origin, destination_origin)
        output_rows = [[], []]
        values = [dict(s) for s in source_state]
        sequences = []
        for action in ordered:
            if "steps" in action:
                sequences.append(action["steps"])
            elif "target_pose" in action:
                pose = action["target_pose"]
                sequences.append([pose[:3] + rpy(pose[3:]) + [action.get("gripper")]])
            else:
                raise ValueError("mirror requires declared pose or trajectory targets")
        if not sequences[0] or len({len(rows) for rows in sequences}) != 1:
            raise ValueError("mirrored arms require equal nonempty row counts")
        for rows in zip(*sequences):
            for i, row in enumerate(rows):
                previous = values[i]["end_pose"][:3] + rpy(values[i]["end_pose"][3:]) + [values[i]["gripper"]]
                dense = [a if a is not None else b for a,b in zip(row, previous)]
                values[i] = {"end_pose": dense[:3] + quaternion(dense[3:6]), "gripper": dense[6]}
            for bucket, row in zip(output_rows, mapping.rows(values)):
                bucket.append(row)
        if mode == "native":
            pair_rows = [left[:7] + right[:7] for left, right in zip(output_rows[0], output_rows[1])]
            action = {"steps": pair_rows,
                      "control_dt_s": config.get("control_dt_s", .01),
                      "interpolation": config.get("interpolation", 0),
                      "completion": "commands_sent"}
            mirrored = [pb.ActionTarget(instance_id=config["pair_instance"],
                                        capability=config.get("pair_capability", "follow_trajectory"),
                                        action=struct(action))]
        else:
            # Rows now use the destination's native coordinates. Source-only
            # cmd_frame must not leak into a different device's action schema.
            mirrored = []
            for index, (key, action, rows) in enumerate(zip(config["outputs"], ordered, output_rows)):
                name = config.get("output_capabilities", ["follow_trajectory"] * 2)[index]
                if name == "move_eef":
                    if len(rows) != 1:
                        raise ValueError("serial pose mirror requires one primary row per operation")
                    values = {"target_pose": rows[0][:3] + quaternion(rows[0][3:6]),
                              "completion": "commands_sent"}
                    if rows[0][6] is not None:
                        values["gripper"] = rows[0][6]
                    values.update(config.get("output_options", [{}, {}])[index])
                else:
                    values = {"control_dt_s": config["control_dt_s"],
                              "interpolation": config["interpolation"],
                              **{k: action[k] for k in ("control_dt_s", "interpolation", "interpolation_mode") if k in action},
                              "completion": "commands_sent", "steps": rows}
                mirrored.append(pb.ActionTarget(instance_id=key, capability=name, action=struct(values)))
        return _execute_mirror(transport, destination, targets, mirrored, config, kwargs)

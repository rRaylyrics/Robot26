import copy
from contextlib import ExitStack
import threading
import time
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import grpc
import pytest

from cerebellum_robot.rap_control import Mapping, Teleoperation, bounded_rows, mirror, plan, quaternion, with_follow_reference
from cerebellum_robot.rap_transport import RapTransport, struct, trajectory_targets
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def arm(x=0, grip=0, yaw=0):
    return {"end_pose": [x, 0, 0, *quaternion([0, 0, yaw])], "gripper": grip}


def config(source="", destination="", same=False):
    return dict(source=source, destination=destination, inputs=["master_left", "master_right"],
                outputs=["slave_left", "slave_right"], grippers=[True, True], gripper_ranges=[[0, 4]]*2, gripper_source_ranges=[[0, 4]]*2,
                guiding=["master_left", "master_right"],
                step_limits=[[.08, 1.0471975511965976]]*2,
                same_runtime=same, rate_hz=20, control_dt_s=.005, interpolation=9)


class Robot(rpc.StateServicer, rpc.MotionServicer):
    def __init__(self):
        self.values = {key: arm() for key in ("master_left", "master_right", "slave_left", "slave_right")}
        self.chunks = []; self.action = None; self.cancelled = threading.Event()
        self.frozen = False; self.stamp = time.time_ns(); self.follow_fraction = 0
        self.sdk_max_position_step = None
        self.received_rows = []
        self.server = grpc.server(ThreadPoolExecutor(max_workers=8))
        rpc.add_StateServicer_to_server(self, self.server); rpc.add_MotionServicer_to_server(self, self.server)
        self.address = f"127.0.0.1:{self.server.add_insecure_port('127.0.0.1:0')}"
        self.server.start()

    def Read(self, request, context):
        while context.is_active():
            if not self.frozen: self.stamp = time.time_ns()
            yield pb.DataFrame(samples=[pb.Sample(target=t, timestamp_unix_ns=self.stamp,
                values=struct(copy.deepcopy(self.values[t.instance_id]))) for t in request.targets])
            if request.mode != pb.CONTINUOUS: return
            time.sleep(.02)

    def ExecuteAction(self, requests, context):
        try:
            for request in requests:
                if self.action is None:
                    self.action = pb.ActionStatus(action_id=request.request_id, request_id=request.request_id, status="running")
                    yield pb.ActionEvent(type="accepted", action=self.action)
                if self.cancelled.is_set(): break
                self.chunks.append(request)
                for target in request.targets:
                    if target.capability != "follow_trajectory":
                        continue
                    row = list(target.action["steps"][-1])
                    measured = self.values[target.instance_id]["end_pose"]
                    # Record before any SDK guard: proves the platform forwarded
                    # the mapped target whole instead of pre-shrinking it.
                    self.received_rows.append((target.instance_id, list(row)))
                    limit = self.sdk_max_position_step
                    if limit is not None:
                        distance = sum((a-b)**2 for a, b in zip(row[:3], measured[:3]))**.5
                        if distance > limit:
                            # Real SDK-side rejection, not a platform clip/assert.
                            context.abort(
                                grpc.StatusCode.INVALID_ARGUMENT,
                                "DeskSDK: max_position_step_m=%s exceeded by %.6f m"
                                % (limit, distance))
                    if self.follow_fraction:
                        measured[:3] = [a+self.follow_fraction*(b-a)
                                        for a, b in zip(measured[:3], row[:3])]
                time.sleep(.02)
                self.action.executed_sequence = request.sequence
                yield pb.ActionEvent(type="progress", action=self.action)
        except Exception:
            pass
        finally:
            if self.action is not None:
                self.action.status = "cancelled" if self.cancelled.is_set() else "succeeded"
        if self.action is not None:
            yield pb.ActionEvent(type="cancelled" if self.cancelled.is_set() else "completed", action=self.action)

    def Control(self, request, context):
        assert request.WhichOneof('command') == 'cancel'
        if self.action is None: context.abort(grpc.StatusCode.NOT_FOUND, "not accepted")
        self.cancelled.set(); self.action.status = "cancelled"
        return pb.ControlResponse(action=self.action)

    def close(self):
        self.server.stop(0).wait()


@pytest.fixture
def robots():
    source, destination = Robot(), Robot()
    yield source, destination
    source.close(); destination.close()


def wait(predicate, timeout=3):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        if predicate(): return
        time.sleep(.01)
    raise AssertionError("condition not reached")


@pytest.mark.parametrize("status,busy,error,other_request,should_release", [
    ("cancelled", False, "", False, True),
    ("running", False, "", False, False),
    ("cancelled", True, "", False, False),
    ("failed", False, "stop failed: device busy", False, False),
    ("cancelled", False, "", True, False),
])
def test_teleop_stop_reads_the_owned_operation_after_cancel_timeout(
        robots, monkeypatch, status, busy, error, other_request, should_release):
    from unittest.mock import Mock

    class LostCancel(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.DEADLINE_EXCEEDED

    source, output = robots
    session = Teleoperation(config(source.address, output.address, same=True))
    session.action = pb.ActionStatus(action_id="owned-operation", request_id=session.request_id)
    monkeypatch.setattr(session.destination, "control", Mock(side_effect=LostCancel()))
    read = Mock(return_value=pb.ActionStatus(
        action_id="owned-operation", request_id="different" if other_request else session.request_id,
        status=status, error=error))
    monkeypatch.setattr(session.destination, "action_status", read)
    monkeypatch.setattr(session.destination, "status", Mock(return_value=pb.RuntimeStatus(busy=busy)))
    try:
        if should_release:
            session.stop()
            assert session.closed
        else:
            with pytest.raises(RuntimeError):
                session.stop()
            assert not session.closed
        assert read.call_args.args[0].action_id == "owned-operation"
    finally:
        for channel in session.channels:
            channel.close()


def test_relative_pose_rotation_gripper_and_readonly_master():
    cfg = config(); cfg["grippers"][1] = False
    mapping = Mapping(cfg, [arm(1, 2), arm(1)], [arm(3, 1, 1.57079632679), arm(3)])
    rows = mapping.rows([arm(1.1, 2.3), arm(1.1)])
    assert rows[0][:3] == pytest.approx([3, .1, 0])
    assert rows[0][6] == pytest.approx(2.3)
    assert rows[1][6] is None


def test_teleop_uses_both_selected_connections_and_rebases_without_jump(robots):
    source, output = robots
    source.values["master_left"] = arm(.2)
    output.values["slave_left"] = arm(.4, 1)
    session = Teleoperation(config(source.address, output.address)).start()
    try:
        first = output.chunks[0].targets[0].action["steps"][0]
        assert first[0] == pytest.approx(.4)
        source.values["master_left"] = arm(.21, .3)
        wait(lambda: output.chunks[-1].targets[0].action["steps"][0][0] > .405)
        assert output.chunks[-1].targets[0].action["steps"][0][6] == pytest.approx(.3)
        assert source.chunks
        assert all(t.capability == "hand_guiding" for t in source.chunks[0].targets)
        assert all(len(chunk.targets) == 2 for chunk in output.chunks)
    finally:
        session.stop()
    assert output.cancelled.is_set()
    assert source.cancelled.is_set()
    count = len(output.chunks); time.sleep(.1)
    assert len(output.chunks) == count


@pytest.mark.parametrize("side", [0, 1])
def test_frozen_state_terminates_action_without_replay(robots, side):
    source, output = robots
    session = Teleoperation(config(source.address, output.address)).start()
    robots[side].frozen = True
    try:
        wait(session.done.is_set)
        assert session.error
        count = len(output.chunks); time.sleep(.1)
        assert len(output.chunks) == count
    finally:
        session.stop()


def test_same_runtime_follow_uses_one_atomic_four_arm_batch(robots):
    robot, _ = robots
    cfg = config(robot.address, robot.address, True)
    cfg.update(inputs=["slave_left", "slave_right"], outputs=["master_left", "master_right"], grippers=[False]*2)
    with grpc.insecure_channel(robot.address) as channel:
        transport = RapTransport(channel)
        result = mirror(transport, trajectory_targets({"steps": [[.02,0,0,0,0,0,1]*2], "control_dt_s": .01}), cfg)
    assert result[0].status == "succeeded"
    assert len(robot.chunks) == 1
    assert {t.instance_id for t in robot.chunks[0].targets} == set(robot.values)
    assert robot.chunks[0].targets[2].action["steps"][0][6] is None


@pytest.mark.parametrize("same", [True, False])
def test_follow_reference_survives_tracking_error_between_chunks(robots, same):
    source, peer = robots
    output = source if same else peer
    cfg = config(source.address, output.address, same)
    cfg.update(mode="pose", inputs=["slave_left", "slave_right"],
               outputs=["master_left", "master_right"], grippers=[False]*2)
    for key in cfg["outputs"]:
        output.values[key] = arm(x=.1)
    targets = trajectory_targets({"steps": [[.02, 0, 0, 0, 0, 0, 1]*2], "control_dt_s": .01})
    with ExitStack() as stack:
        transports = {addr: RapTransport(stack.enter_context(grpc.insecure_channel(addr)))
                      for addr in {source.address, output.address}}
        cfg = with_follow_reference(cfg, transports.__getitem__)
        for measured_master in (.1, .113):
            for key in cfg["outputs"]:
                output.values[key] = arm(x=measured_master)
            mirror(transports[source.address], targets, cfg)
            received = dict(output.received_rows)
            assert received["master_left"][0] == pytest.approx(.12)
            assert received["master_right"][0] == pytest.approx(.12)


def test_cross_runtime_follow_sends_actions_to_both_endpoints(robots):
    source, output = robots
    cfg = config(source.address, output.address)
    cfg.update(inputs=["slave_left", "slave_right"], outputs=["master_left", "master_right"], grippers=[False]*2)
    with grpc.insecure_channel(source.address) as channel:
        result = mirror(RapTransport(channel), trajectory_targets({"steps": [[.02,0,0,0,0,0,1]*2], "control_dt_s": .01}), cfg)
    assert result[0].status == "succeeded"
    assert len(source.chunks) == len(output.chunks) == 1
    assert [t.instance_id for t in output.chunks[0].targets] == cfg["outputs"]


def test_canonical_mirror_rebases_policy_frame_without_changing_primary(robots):
    source, output = robots
    source.values = {key: {**arm(8), "policy_pose_reference": "init_ee_pose",
                          "policy_state": [.1, 0, 0, 0, 0, 0, .5]}
                     for key in ("arm1", "arm2")}
    for key in ("master_left", "master_right"):
        output.values[key] = arm(.4)
    cfg = config(source.address, output.address)
    cfg.update(inputs=["arm1", "arm2"], outputs=["master_left", "master_right"], grippers=[False]*2)
    action = {"steps": [[.12, 0, 0, 0, 0, 0, .5]*2], "control_dt_s": .01,
              "cmd_frame": "init_ee_pose"}
    original = copy.deepcopy(action)
    with grpc.insecure_channel(source.address) as channel:
        transport = RapTransport(channel)
        transport._tx_map = {(alias, cap): (actual, cap)
                             for alias, actual in zip(("slave_left", "slave_right"), cfg["inputs"])
                             for cap in ("state", "follow_trajectory")}
        result = mirror(transport, trajectory_targets(action), cfg)
    assert result[0].status == "succeeded"
    assert action == original
    assert [t.instance_id for t in source.chunks[0].targets] == cfg["inputs"]
    assert source.chunks[0].targets[0].action["cmd_frame"] == "init_ee_pose"
    for target in output.chunks[0].targets:
        assert target.action["steps"][0][0] == pytest.approx(.42)
        assert "cmd_frame" not in target.action


@pytest.mark.parametrize("fault", ["target", "frame", "missing_policy", "nonfinite_policy"])
def test_invalid_mirror_mapping_rejects_before_either_write(robots, fault):
    source, output = robots
    cfg = config(source.address, output.address)
    cfg.update(inputs=["slave_left", "slave_right"], outputs=["master_left", "master_right"], grippers=[False]*2)
    action = {"steps": [[0, 0, 0, 0, 0, 0, .5]*2], "cmd_frame": "init_ee_pose"}
    for key in cfg["inputs"]:
        source.values[key].update(policy_pose_reference="init_ee_pose", policy_state=[0]*7)
    if fault == "target": cfg["inputs"][0] = "wrong"
    if fault == "frame": action["cmd_frame"] = "unknown"
    if fault == "missing_policy": source.values["slave_left"].pop("policy_pose_reference")
    if fault == "nonfinite_policy": source.values["slave_left"]["policy_state"][0] = float("nan")
    with grpc.insecure_channel(source.address) as channel:
        with pytest.raises(ValueError):
            mirror(RapTransport(channel), trajectory_targets(action), cfg)
    assert source.chunks == output.chunks == []


def test_plan_resolves_capabilities_at_activation_and_rejects_self_mapping():
    def profile(name, role):
        caps = []
        ids = [f"{role}_{side}" for side in ("left", "right")]
        for side, key in zip(("left", "right"), ids):
            for kind in ("state", "action"):
                caps.append({"instance_id": key, "definition": {"kind": kind,
                    "profile": "rap://state/arm/v1" if kind == "state" else "rap://motion/arm-ee-trajectory/v1",
                    "semantics": dict(arm_role=role, side=side, position_unit="m", angle_unit="rad",
                        gripper_unit="rad", pose_format="xyz_xyzw", layout="xyz_rpy_gripper",
                        gripper_range=[0,4], max_rate_hz=20, target_groups=[ids],
                        max_position_step_m=.08, max_rotation_step_rad=1.0471975511965976)}})
        return {"descriptor": {"runtime_id": name, "rap_capabilities": caps},
                "connection": {"motion_addr": name+":50055"}}
    source, output = profile("input", "master"), profile("output", "slave")
    # 原生手引导是可选项：没有它也能规划（平台自己转发）。
    without_guide = plan(source, output)
    assert without_guide["guiding"] == []
    source["descriptor"]["rap_capabilities"] += [dict(instance_id=key, capability="hand_guiding",
        definition=dict(profile="rap://motion/arm-hand-guiding/v1", kind="action"))
        for key in ("master_left", "master_right")]
    resolved = plan(source, output)
    assert resolved["inputs"] == ["master_left", "master_right"]
    assert resolved["outputs"] == ["slave_left", "slave_right"]
    assert resolved["guiding"] == resolved["inputs"]
    assert resolved["step_limits"] == [[.08, 1.0471975511965976]]*2
    assert resolved["control_dt_s"] * (resolved["interpolation"]+1) == pytest.approx(.05)
    with pytest.raises(ValueError, match="input and output arms must be distinct"):
        plan(output, output)
    output["descriptor"]["rap_capabilities"][1]["definition"]["semantics"]["position_unit"] = "mm"
    with pytest.raises(ValueError, match="metres"):
        plan(source, output)


def test_plan_matches_arms_by_instance_id_prefix_without_declared_arm_role():
    # 桌面 runtime 家族从不声明 arm_role/side：pair() 凭 instance_id 前缀匹配。
    def profile(name, role):
        caps = []
        ids = [f"{role}_{side}" for side in ("left", "right")]
        for kind in ("state", "action"):
            caps.append({"instance_id": ids[0], "capability": "state" if kind == "state" else "follow_trajectory",
                "definition": {"kind": kind,
                    "profile": "rap://state/arm/v1" if kind == "state" else "rap://motion/arm-ee-trajectory/v1",
                    "semantics": dict(position_unit="m", angle_unit="rad",
                        gripper_unit="rad", pose_format="xyz_xyzw", layout="xyz_rpy_gripper",
                        gripper_range=[0,4], max_rate_hz=20, target_groups=[ids],
                        max_position_step_m=.08, max_rotation_step_rad=1.0471975511965976)}})
            caps.append({"instance_id": ids[1], "capability": "state" if kind == "state" else "follow_trajectory",
                "definition": dict(caps[-1]["definition"])})
        caps += [dict(instance_id=key, capability="hand_guiding",
            definition=dict(profile="rap://motion/arm-hand-guiding/v1", kind="action"))
            for key in (f"{role}_left", f"{role}_right")]
        return {"descriptor": {"runtime_id": name, "rap_capabilities": caps},
                "connection": {"motion_addr": name+":50055"}}
    source, output = profile("input", "master"), profile("output", "slave")
    resolved = plan(source, output)
    assert resolved["inputs"] == ["master_left", "master_right"]
    assert resolved["outputs"] == ["slave_left", "slave_right"]
    # 声明语义依旧优先于前缀：arm_role+side 都声明时不再看前缀。
    source["descriptor"]["rap_capabilities"][0]["definition"]["semantics"].update(arm_role="slave", side="left")
    with pytest.raises(ValueError, match="left"):
        plan(source, output)


def test_same_runtime_teleop_combines_gravity_and_slave_trajectory(robots):
    robot, _ = robots
    session = Teleoperation(config(robot.address, robot.address, True)).start()
    try:
        targets = robot.chunks[0].targets
        assert {(t.instance_id, t.capability) for t in targets} == {
            ("master_left", "hand_guiding"), ("master_right", "hand_guiding"),
            ("slave_left", "follow_trajectory"), ("slave_right", "follow_trajectory")}
    finally:
        session.stop()
    assert robot.cancelled.is_set()


@pytest.mark.parametrize("requests", [Teleoperation._requests, Teleoperation._guide_requests])
def test_operator_stop_half_closes_teleop_inputs(requests):
    session = SimpleNamespace(stop_event=threading.Event(), config={"rate_hz": 20}, error="")
    session.stop_event.set()
    assert list(requests(session)) == []


def test_input_hand_guiding_failure_stops_output_stream(robots):
    source, output = robots
    session = Teleoperation(config(source.address, output.address)).start()
    source.close()
    try:
        wait(session.done.is_set)
        assert session.error
        count = len(output.chunks); time.sleep(.1)
        assert len(output.chunks) == count
    finally:
        # Source is unreachable: cleanup must report uncertainty, not claim release.
        with pytest.raises(grpc.RpcError):
            session.stop()
    assert output.cancelled.is_set()
    assert not session.closed


def test_large_master_move_passes_through_without_platform_clipping(robots):
    # 2026-11-12: SDK owns motion limits. The platform must forward the mapped
    # target pose, not shrink it into half/quarter-step platform increments.
    source, output = robots
    output.follow_fraction = 1.0
    output.sdk_max_position_step = None
    session = Teleoperation(config(source.address, output.address)).start()
    try:
        source.values["master_left"] = arm(.3)
        wait(lambda: output.values["slave_left"]["end_pose"][0] == pytest.approx(.3, abs=1e-6))
        assert output.values["slave_left"]["end_pose"][0] == pytest.approx(.3, abs=1e-6)
        # Latest-state tracking still works after a second large move.
        source.values["master_left"] = arm(.6)
        wait(lambda: output.values["slave_left"]["end_pose"][0] == pytest.approx(.6, abs=1e-6))
        assert output.values["slave_left"]["end_pose"][0] == pytest.approx(.6, abs=1e-6)
    finally:
        session.stop()



def test_bounded_rows_is_sdk_authority_passthrough_without_pose_clipping():
    # 2026-11-12: motion limits belong to the SDK. Even when callers pass
    # explicit SDK bounds, the platform must not shrink/blend the command pose.
    rows = [[10.0, -20.0, 30.0, 3.0, -4.0, 5.0, 1.0],
            [-5.0, 6.0, -7.0, -.1, .2, -.3, .4]]
    original = [list(row) for row in rows]
    result = bounded_rows(rows, [arm(), arm()], [[.001, .001], [.001, .001]])
    assert result == rows
    assert rows == original
    assert result is not rows



def test_no_guessed_workspace_clamp():
    row = [-.083, 0, 0, 0, 0, 0, 2]
    assert bounded_rows([row], [arm(-.077)], [[.08, 1]])[0] == pytest.approx(row)


def test_neutral_eef_output_stream_and_gripper_units(robots):
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor, master_descriptor, trajectory_cap
    from cerebellum_robot.rap_control import output_targets
    source, output = robots
    src = master_descriptor()
    # Desktop state uses radians; its trajectory declares the physical range.
    src["rap_capabilities"] += [trajectory_cap(key, ["master_left", "master_right"])
                                for key in ("master_left", "master_right")]
    dst = neutral_descriptor(native=True)
    dst["runtime_id"] = "simulation"
    cfg = plan({"descriptor": src, "connection": {"motion_addr": source.address}},
               {"descriptor": dst, "connection": {"motion_addr": output.address}})
    assert cfg["outputs"] == ["arm1", "arm2"]
    assert cfg["output_capabilities"] == ["move_eef", "move_eef"]
    assert cfg["gripper_source_ranges"] == [[0,4], [0,4]]
    output.values.update({ident: {**arm(.4, .386), "gripper_native": .5} for ident in cfg["outputs"]})
    session = Teleoperation(cfg).start()
    try:
        first = output.chunks[0].targets[0]
        assert first.instance_id == "arm1" and first.capability == "move_eef"
        assert list(first.action["target_pose"]) == pytest.approx([.4,0,0,0,0,0,1])
        assert first.action["gripper"] == 0  # absolute opening, independent of the initial output
        assert "steps" not in first.action and "interpolation" not in first.action
        source.values["master_left"] = arm(.01, .4)
        wait(lambda: output.chunks[-1].targets[0].action["gripper"] > .09)
        assert output.chunks[-1].targets[0].action["gripper"] == pytest.approx(.1)
        assert list(output.chunks[-1].targets[0].action["target_pose"])[:3] == pytest.approx([.41,0,0])
        assert all([t.instance_id for t in c.targets] == cfg["outputs"] for c in output.chunks)
    finally:
        session.stop()


def test_neutral_trajectory_uses_actual_ids_and_master_subscription():
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor, hand_guiding_cap
    from cerebellum_robot.rap_arm_mapping import role_caps
    src, dst = neutral_descriptor(), neutral_descriptor()
    src["rap_capabilities"] += [hand_guiding_cap(key) for key in ("arm1", "arm2")]
    dst["runtime_id"] = "other"
    cfg = plan({"descriptor": src, "connection": {"motion_addr": "source"}},
               {"descriptor": dst, "connection": {"motion_addr": "destination"}})
    assert cfg["guiding"] == cfg["inputs"] == cfg["outputs"] == ["arm1", "arm2"]
    assert cfg["output_capabilities"] == ["follow_trajectory"]*2


def test_native_vla_mirroring_is_not_confused_with_state_teleoperation():
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor, master_descriptor
    src = {"descriptor": master_descriptor(), "connection": {"motion_addr": "input"}}
    dst = {"descriptor": {**neutral_descriptor(True), "motion_contract": "rap://robodojo/move-joints/v2"},
           "connection": {"motion_addr": "output"}}
    with pytest.raises(ValueError, match="主臂镜像"):
        plan(src, dst, follow=True)


@pytest.mark.parametrize("reverse", [False, True])
def test_gripper_full_travel_ignores_initial_offset_and_maps_same_unit_ranges(reverse):
    cfg = config()
    cfg.update(gripper_source_ranges=[[0,4.5]]*2, reverse_gripper=reverse)
    mapping = Mapping(cfg, [arm(grip=1), arm(grip=3)], [arm(grip=2), arm(grip=.5)])
    for raw, expected in ((0,0), (2.25,2), (4.5,4), (5,4)):
        rows = mapping.rows([arm(grip=raw)]*2)
        assert [row[6] for row in rows] == pytest.approx([4-expected if reverse else expected]*2)


@pytest.mark.parametrize("reverse", [False, True])
def test_normalized_master_state_stream_maps_full_slave_travel(robots, reverse):
    source, output = robots
    cfg = config(source.address, output.address)
    cfg.update(gripper_source_ranges=[[0,1]]*2, reverse_gripper=reverse)
    source.values["master_left"] = arm(grip=.25)
    output.values["slave_left"] = arm(grip=2.7)
    session = Teleoperation(cfg).start()
    try:
        for opening in (.25, 1, .5, 0):
            source.values["master_left"] = arm(grip=opening)
            expected = (1-opening if reverse else opening)*4
            wait(lambda: abs(output.chunks[-1].targets[0].action["steps"][0][6]-expected)<1e-6)
        assert not session.done.is_set(), session.error
    finally:
        session.stop()


# ── 主从跟随三条路径（native / 姿态级 / 关节级）2026-11-01 ──────────────

def _follow_profile(name, *, master_joints=False, pair_follow=False, master_pose=False):
    """构造一台机器的描述：从臂 state 必有；主臂按参数带 move_joints/姿态动作。"""
    caps = []
    slave_ids = ["slave_left", "slave_right"]
    master_ids = ["master_left", "master_right"]
    for side, key in zip(("left", "right"), slave_ids):
        caps.append({"instance_id": key, "capability": "state",
                     "definition": {"kind": "state", "profile": "rap://state/arm/v1",
                     "semantics": dict(arm_role="slave", side=side, position_unit="m",
                         angle_unit="rad", gripper_unit="rad", pose_format="xyz_xyzw",
                         reference_frame="robot_base", max_rate_hz=20)}})
    for side, key in zip(("left", "right"), master_ids):
        caps.append({"instance_id": key, "capability": "state",
                     "definition": {"kind": "state", "profile": "rap://state/arm/v1",
                     "semantics": dict(arm_role="master", side=side, position_unit="m",
                         angle_unit="rad", gripper_unit="rad", pose_format="xyz_xyzw",
                         reference_frame="robot_base", max_rate_hz=20)}})
        if master_joints:
            caps.append({"instance_id": key, "capability": "move_joints",
                         "definition": {"kind": "action",
                             "profile": "rap://motion/arm-joint-trajectory/v1",
                             "semantics": dict(arm_role="master", side=side),
                             "input": {"properties": {
                                 "joint_positions": {"type": "array"},
                                 "steps": {"type": "integer"},
                                 "gripper": {"type": "number"}}}}})
        if master_pose:
            caps.append({"instance_id": key, "capability": "follow_trajectory",
                         "definition": {"kind": "action",
                             "profile": "rap://motion/arm-ee-trajectory/v1",
                             "semantics": dict(arm_role="master", side=side, layout="xyz_rpy_gripper",
                                 position_unit="m", angle_unit="rad", gripper_unit="rad",
                                 reference_frame="robot_base", max_position_step_m=.08,
                                 max_rotation_step_rad=1.0, target_groups=[master_ids],
                                 synchronous_targets=True),
                             "input": {"properties": {"steps": {"type": "array"},
                                 "control_dt_s": {"type": "number", "minimum": .005},
                                 "interpolation": {"type": "integer", "maximum": 20}}}}})
    if pair_follow:
        caps.append({"instance_id": "arm-pair", "capability": "follow_trajectory",
                     "definition": {"kind": "action",
                         "profile": "rap://motion/arm-pair-follow/v1",
                         "semantics": {"target_groups": [slave_ids, master_ids,
                                                          master_ids + slave_ids]},
                         "input": {"properties": {"steps": {"type": "array"}}}}})
    return {"descriptor": {"runtime_id": name, "rap_capabilities": caps},
            "connection": {"motion_addr": name + ":50055"}}


def test_follow_plan_picks_joint_mode_when_master_only_has_move_joints():
    master = _follow_profile("master-rig", master_joints=True)
    slave = _follow_profile("slave-rig")
    cfg = plan(master, slave, follow=True)
    assert cfg["mode"] == "joint"
    assert cfg["outputs"] == ["master_left", "master_right"]
    assert cfg["output_capabilities"] == ["move_joints", "move_joints"]
    assert cfg["inputs"] == ["slave_left", "slave_right"]
    assert cfg["same_runtime"] is False


def test_follow_plan_prefers_native_pair_follow_on_same_runtime():
    machine = _follow_profile("ex001-desktop", master_joints=True, pair_follow=True)
    cfg = plan(machine, machine, follow=True)
    assert cfg["mode"] == "native"
    assert cfg["same_runtime"] is True
    assert cfg["pair_instance"] == "arm-pair"
    assert cfg["pair_capability"] == "follow_trajectory"
    assert cfg["outputs"] == ["master_left", "master_right"]


def test_follow_plan_keeps_pose_mode_when_master_declares_pose_actions():
    master = _follow_profile("master-rig", master_joints=True, master_pose=True)
    slave = _follow_profile("slave-rig")
    cfg = plan(master, slave, follow=True)
    assert cfg["mode"] == "pose"
    assert cfg["output_capabilities"] == ["follow_trajectory", "follow_trajectory"]


def test_joint_mirror_passes_slave_joints_to_master_move_joints(robots):
    source, output = robots
    for key in ("slave_left", "slave_right"):
        source.values[key]["joints_pos"] = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    cfg = config(source.address, output.address)
    cfg.update(mode="joint", inputs=["slave_left", "slave_right"],
               outputs=["master_left", "master_right"], step_limits=[None, None],
               output_capabilities=["move_joints", "move_joints"],
               gripper_source_ranges=[[0, 4], [0, 4]])
    with grpc.insecure_channel(source.address) as channel:
        result = mirror(RapTransport(channel),
                        trajectory_targets({"steps": [[0]*14], "control_dt_s": .01}), cfg)
    assert result[0].status == "succeeded"
    joint_targets = [t for t in output.chunks[0].targets if t.capability == "move_joints"]
    assert [t.instance_id for t in joint_targets] == ["master_left", "master_right"]
    assert list(joint_targets[0].action["joint_positions"]) == [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]


def test_native_pair_mirror_sends_one_atomic_four_arm_batch(robots):
    robot, _ = robots
    cfg = config(robot.address, robot.address, True)
    cfg.update(mode="native", inputs=["slave_left", "slave_right"],
               outputs=["master_left", "master_right"], grippers=[False, False],
               step_limits=[None, None],
               output_capabilities=["follow_trajectory", "follow_trajectory"],
               pair_instance="arm-pair", pair_capability="follow_trajectory")
    with grpc.insecure_channel(robot.address) as channel:
        result = mirror(RapTransport(channel),
                        trajectory_targets({"steps": [[.02, 0, 0, 0, 0, 0, 1] * 2],
                                            "control_dt_s": .01}), cfg)
    assert result[0].status == "succeeded"
    assert len(robot.chunks) == 1
    pair = [t for t in robot.chunks[0].targets if t.instance_id == "arm-pair"]
    assert len(pair) == 1 and pair[0].capability == "follow_trajectory"
    rows = list(pair[0].action["steps"])
    assert len(rows) == 1 and len(rows[0]) == 14


def test_same_machine_is_decided_by_address_not_runtime_id():
    """两台同型号统一 RAP 的 runtime_id 相同（都是 ex001-desktop），但它们是
    两台机器：同机判定必须看连接地址，否则跨机会被当成同机（原生对组 /
    单次 ExecuteAtomic 都会指错 endpoint）。"""
    master = _follow_profile("ex001-desktop", master_joints=True, pair_follow=True)
    slave = _follow_profile("ex001-desktop", master_joints=True, pair_follow=True)
    master["connection"]["motion_addr"] = "10.0.0.1:50065"
    slave["connection"]["motion_addr"] = "10.0.0.2:50065"
    cfg = plan(master, slave, follow=True)
    assert cfg["same_runtime"] is False
    assert cfg["mode"] != "native"
    # 同一地址才是同机：原生对组优先。
    same = plan(master, master, follow=True)
    assert same["same_runtime"] is True and same["mode"] == "native"


# ── SDK motion-limit authority (2026-11-12) ──────────────────────────────
_ABSENT_STEP = object()


def _desktop_v3_plan_profile(*, position_step=_ABSENT_STEP, rotation_step=_ABSENT_STEP):
    """Desktop V3 EEF: valid typed frame/units/schema, optional step metadata absent."""
    caps = []
    for role, ids in (("master", ("master_left", "master_right")),
                      ("slave", ("slave_left", "slave_right"))):
        for side, key in zip(("left", "right"), ids):
            caps.append({"instance_id": key, "capability": "state",
                         "definition": {"kind": "state", "profile": "rap://state/arm/v1",
                             "semantics": dict(arm_role=role, side=side,
                                 position_unit="m", angle_unit="rad", gripper_unit="rad",
                                 pose_format="xyz_xyzw", reference_frame="robot_base",
                                 max_rate_hz=20)}})
    for side, key in zip(("left", "right"), ("slave_left", "slave_right")):
        semantics = dict(arm_role="slave", side=side, layout="xyz_rpy_gripper",
                         position_unit="m", angle_unit="rad", gripper_unit="rad",
                         reference_frame="robot_base",
                         target_groups=[["slave_left", "slave_right"]])
        if position_step is not _ABSENT_STEP:
            semantics["max_position_step_m"] = position_step
        if rotation_step is not _ABSENT_STEP:
            semantics["max_rotation_step_rad"] = rotation_step
        caps.append({"instance_id": key, "capability": "follow_trajectory",
                     "definition": {"kind": "action",
                         "profile": "rap://motion/arm-ee-trajectory/v1",
                         "semantics": semantics,
                         "input": {"properties": {
                             "steps": {"type": "array"},
                             "control_dt_s": {"type": "number", "minimum": .005},
                             "interpolation": {"type": "integer", "maximum": 20}}}}})
    return {"descriptor": {"runtime_id": "ex001-desktop", "rap_capabilities": caps},
            "connection": {"motion_addr": "ex001-desktop:50055"}}


def test_plan_accepts_desktop_v3_eef_without_step_safety_fields():
    cfg = plan(_desktop_v3_plan_profile(), _desktop_v3_plan_profile())
    assert cfg["outputs"] == ["slave_left", "slave_right"]
    assert cfg["step_limits"] == [[None, None], [None, None]]
    assert cfg["control_dt_s"] > 0 and cfg["interpolation"] >= 1


def test_plan_does_not_invent_an_absent_step_limit_axis():
    cfg = plan(_desktop_v3_plan_profile(), _desktop_v3_plan_profile(position_step=.03))
    assert cfg["step_limits"] == [[.03, None], [.03, None]]
    cfg = plan(_desktop_v3_plan_profile(), _desktop_v3_plan_profile(
        position_step=.03, rotation_step=.4))
    assert cfg["step_limits"] == [[.03, .4], [.03, .4]]


@pytest.mark.parametrize("value", [0, -1.0, float("inf"), float("nan"), True, "0.1"])
def test_plan_rejects_malformed_declared_step_limits(value):
    with pytest.raises(ValueError, match="positive and finite"):
        plan(_desktop_v3_plan_profile(), _desktop_v3_plan_profile(position_step=value))


def test_native_sdk_rejects_unclipped_large_step_and_does_not_advance_output(robots):
    # 2026-11-12: explicit fake-SDK guard must reject the whole forwarded
    # target via real gRPC status; the platform must not pre-shrink it.
    source, output = robots
    output.follow_fraction = 1.0
    output.sdk_max_position_step = .08
    session = Teleoperation(config(source.address, output.address)).start()
    try:
        source.values["master_left"] = arm(.3)
        wait(lambda: session.done.is_set(), timeout=3)
        received = [row for key, row in output.received_rows if key == "slave_left"]
        assert received, "fake SDK received no follow_trajectory row"
        assert received[-1][0] == pytest.approx(.3, abs=1e-6)
        assert output.values["slave_left"]["end_pose"][0] == pytest.approx(0.0, abs=1e-6)
        assert session.error
        assert "INVALID_ARGUMENT" in session.error and "DeskSDK" in session.error
        # The stream error is the terminal authority here.  session.action
        # may retain the last accepted-action status; do not read it alone
        # as success (reported as a remaining propagation limitation).
        assert session.done.is_set() and session.error
    finally:
        session.stop()


def test_command_tool_feedback_requires_the_measured_tcp_without_changing_ee():
    from cerebellum_robot.rap_control import command_states
    value = arm(.4)
    with pytest.raises(ValueError, match='measured tcp_pose'):
        command_states([value], ['tcp_pose'])
    value['tcp_pose'] = arm(.5)['end_pose']
    command = command_states([value], ['tcp_pose'])[0]
    assert command['end_pose'][0] == .5
    assert value['end_pose'][0] == .4  # Models and raw recordings keep the EE sample.

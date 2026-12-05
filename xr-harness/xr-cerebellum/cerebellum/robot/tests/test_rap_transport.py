"""RAP transport contract over a real gRPC socket, without robot hardware."""
import time
import pytest
from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.rap_transport import trajectory_targets


def test_reads_keep_sensor_time_and_binary_images(service):
    from cerebellum_robot.motion_pb2 import GetObsRequest, StreamStateRequest
    state = service.transport.GetState()
    assert state.timestamp_unix_ms == 1234 and state.timestamp_source == "header"
    assert list(state.left.end_pose) == [1, 2, 3, 0, 0, 0, 1]
    obs = service.transport.GetObs(GetObsRequest(rgb_only=True))
    assert obs.camera_left.data == b"original-jpeg" and not obs.depth.data
    assert len(list(service.transport.StreamState(StreamStateRequest(rate_hz=10)))) == 3


@pytest.mark.parametrize('rate,max_age_ms', [(20, 100), (10, 200), (2, 500), (0, 400)])
def test_state_stream_requests_cadence_freshness(service, monkeypatch, rate, max_age_ms):
    from cerebellum_robot.motion_pb2 import StreamStateRequest
    read = service.transport.state.Read
    requests = []
    def capture(request, **kwargs):
        requests.append(request)
        return read(request, **kwargs)
    monkeypatch.setattr(service.transport.state, 'Read', capture)
    assert len(list(service.transport.StreamState(StreamStateRequest(rate_hz=rate)))) == 3
    assert requests[0].max_age_ms == max_age_ms
    assert requests[0].rate_hz == rate


def test_chunk_uses_native_rap_and_preserves_nulls(service):
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk([[None, 0] * 7], control_dt_s=.01, request_id="r1")
    assert result["ok"] and result["executed_steps"] == 7
    request, = service.requests
    assert [(t.instance_id, t.capability) for t in request.targets] == [
        ("slave_left", "follow_trajectory"), ("slave_right", "follow_trajectory")]
    assert all(t.action["completion"] == "commands_sent" for t in request.targets)
    assert request.sequence == 1
    assert request.targets[0].action["steps"][0][0] is None
    assert request.targets[0].action["steps"][0][1] == 0
    assert result["delivered_steps"] is None  # RAP did not report a delivery count.


def test_state_deadline_does_not_discard_rap_execution_receipt(service, monkeypatch):
    from cerebellum_robot.platform_observations import ObservationClientError

    def delayed_state():
        raise ObservationClientError("status_deadline_exceeded", "Stream removed")

    with RobotRpc(service.address) as client:
        monkeypatch.setattr(client, "get_state", delayed_state)
        result = client.execute_action_chunk([[None, 0] * 7], control_dt_s=.01, request_id="r-state")
    assert result["ok"] and result["executed_steps"] == 7
    assert result["final_state"] is None
    assert result["final_state_error"] == "status_deadline_exceeded"
    assert len(service.requests) == 1


def test_chunk_reports_measured_command_window(service):
    """执行窗口实测：RAP 结果里的首/末条命令墙钟要原样进 motion dict。

    回放时间轴只有拿到这两个数才会把 cycle 块标成 measured（否则按 elapsed
    推算，现场最多差 1.7s）。
    """
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk([[0] * 14], control_dt_s=.01,
                                             request_id="r-window")
    assert result["first_command_unix_ms"] == 1_793_000_000_000
    assert result["last_command_unix_ms"] == 1_793_000_000_500


def test_chunk_without_window_falls_back_to_unknown(service):
    """旧 runtime 不回报窗口 → 0（下游退回推算，不编造时间）。"""
    service.command_window = None
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk([[0] * 14], control_dt_s=.01,
                                             request_id="r-nowin")
    assert result["first_command_unix_ms"] == 0
    assert result["last_command_unix_ms"] == 0


def test_bogus_window_is_normalized_to_unknown(service):
    """坏档（负值/毫秒量级不对）一律归零：时间轴上宁缺勿假。"""
    service.command_window = (-1_793_004_769, 0)
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk([[0] * 14], control_dt_s=.01,
                                             request_id="r-bogus")
    assert result["first_command_unix_ms"] == 0
    assert result["last_command_unix_ms"] == 0


def test_camera_targets_normalize_one_or_three_views():
    from google.protobuf.struct_pb2 import Struct
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot.rap_transport import camera_targets

    def description(cameras):
        result = pb.Description(protocol_version="2", runtime_id="x")
        for instance, role in cameras:
            semantics = Struct()
            semantics.update({"role": role})
            result.capabilities.add(instance_id=instance, capability="rgb",
                definition=pb.CapabilityDefinition(kind="observation",
                    profile="rap://vision/rgb-image/v1", semantics=semantics))
        return result

    one = camera_targets(description([("camera.webcam", "head")]))
    assert {name: target.instance_id for name, target in one.items()} == {
        "camera_front": "camera.webcam"}
    three = camera_targets(description([
        ("camera.front", "head"), ("camera.left_wrist", "left_wrist"),
        ("camera.right_wrist", "right_wrist")]))
    assert {name: target.instance_id for name, target in three.items()} == {
        "camera_front": "camera.front", "camera_left": "camera.left_wrist",
        "camera_right": "camera.right_wrist"}


def test_trajectory_splits_each_row_without_changing_order():
    targets = trajectory_targets({"steps": [list(range(14)), [None] * 14], "control_dt_s": .02})
    assert targets[0]["action"]["steps"] == [list(range(7)), [None] * 7]
    assert targets[1]["action"]["steps"] == [list(range(7, 14)), [None] * 7]
    with pytest.raises(ValueError, match="14 values"):
        trajectory_targets({"steps": [[0] * 13]})


def test_home_and_grippers_use_one_request_with_all_targets(service):
    from cerebellum_robot.motion_pb2 import ReturnHomeRequest, SetGrippersRequest
    service.transport.ReturnHome(ReturnHomeRequest())
    request, = service.requests
    assert [t.instance_id for t in request.targets] == ["master_left", "master_right", "slave_left", "slave_right"]
    assert all(t.capability == "return_home" and t.action["timeout_s"] == 60 for t in request.targets)
    service.requests.clear()
    service.transport.SetGrippers(SetGrippersRequest(left=.4, right=.8, duration_s=1))
    request, = service.requests
    assert [t.instance_id for t in request.targets] == ["slave_left", "slave_right"]
    assert [t.action["position"] for t in request.targets] == [.4, .8]
    assert all(t.capability == "set_gripper_position" and t.action["duration_s"] == 1 for t in request.targets)


def test_arm_targets_prefers_slave_arms_over_master_handles():
    """VLA 观测必须是执行侧从臂，不能是遥操主臂/手柄。

    2026-11-02 事故：按 side 解析时后写覆盖，slave_* 之后声明的 master_*
    把左右槽位覆盖成主臂；VLA 每拍吃到的 state 是主臂位姿（joints_pos 为空、
    gripper 恒为手柄值），chunk 之间「缩回去再伸出来」。
    """
    from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
    from cerebellum_robot.rap_transport import RapTransport, struct

    def description(order):
        result = pb.Description(protocol_version="2", runtime_id="desk")
        for instance, role, side in order:
            result.capabilities.add(instance_id=instance, capability="state",
                definition=pb.CapabilityDefinition(kind="state",
                    profile="rap://state/arm/v1",
                    semantics=struct({"arm_role": role, "side": side})))
        return result

    slave_then_master = [("slave_left", "slave", "left"), ("slave_right", "slave", "right"),
                         ("master_left", "master", "left"), ("master_right", "master", "right")]
    master_then_slave = list(reversed(slave_then_master))
    for order in (slave_then_master, master_then_slave):
        transport = object.__new__(RapTransport)
        transport._arms = None
        transport.describe = lambda timeout=3, order=order: description(order)
        assert [t.instance_id for t in transport.arm_targets()] == [
            "slave_left", "slave_right"]

    # 没有任何角色声明、每侧只有一个 state/arm：退化为该侧实例。
    transport = object.__new__(RapTransport)
    transport._arms = None
    transport.describe = lambda timeout=3: description([("arm_left", None, "left"),
                                                        ("arm_right", None, "right")])
    assert [t.instance_id for t in transport.arm_targets()] == ["arm_left", "arm_right"]


@pytest.mark.parametrize('profile', [
    'rap://motion/desktop-four-arm-home/v1',
    'rap://desktop/motion/desktop-four-arm-home/device/v1',
    'rap://desktop/motion/desktop-four-arm-home/device/v2',
])
def test_desktop_four_arm_home_carries_duration_and_no_gripper_fields(profile):
    """Desktop 四臂 home 的原生字段是 duration_s；时长按 schema 夹取。"""
    from cerebellum_robot.motion_pb2 import ReturnHomeRequest
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot.rap_transport import RapTransport, struct
    arms = ("master_left", "master_right", "slave_left", "slave_right")
    caps = [pb.CapabilityInstance(instance_id=arm, capability="return_home",
        definition=pb.CapabilityDefinition(kind="action",
            profile=profile,
            input=struct({"type": "object", "properties": {
                "duration_s": {"type": "number", "minimum": 1, "maximum": 30}}}),
            semantics=struct({"required_instances": list(arms), "arms": list(arms)})))
        for arm in arms]
    description = pb.Description(protocol_version="2", capabilities=caps)
    transport = object.__new__(RapTransport)
    transport.describe = lambda timeout=3: description
    captured = {}
    def operation(targets, request_id, timeout):
        captured["targets"], captured["timeout"] = targets, timeout
        return "ok", 0.0, None
    transport._operation = operation
    transport.ReturnHome(ReturnHomeRequest(request_id="home-duration", duration_s=2.0))
    assert [t["instance_id"] for t in captured["targets"]] == list(arms)
    assert all(t["action"] == {"duration_s": 2.0} for t in captured["targets"])
    transport.ReturnHome(ReturnHomeRequest(request_id="home-clamp", duration_s=99.0))
    assert all(t["action"] == {"duration_s": 30.0} for t in captured["targets"])
    transport.ReturnHome(ReturnHomeRequest(request_id="home-default"))
    assert all(t["action"] == {} for t in captured["targets"])
    with pytest.raises(ValueError, match="gripper"):
        transport.ReturnHome(ReturnHomeRequest(request_id="home-gripper",
                                               gripper_open_position=.5))


def test_legacy_arm_home_rejects_duration_override(service):
    """main 语义：原生 arm-home 不接受时长/夹爪覆盖字段。"""
    from cerebellum_robot.motion_pb2 import ReturnHomeRequest
    with pytest.raises(ValueError, match="does not accept duration"):
        service.transport.ReturnHome(ReturnHomeRequest(request_id="home-duration", duration_s=2.0))


def test_preempt_cancels_only_owned_action(service):
    service.delay = 2
    with RobotRpc(service.address) as client:
        result = client.execute_action_chunk([[0] * 14], preempt_check=lambda: "new plan" if service.busy else None)
    assert result["preempted"] and service.cancelled.is_set()
    assert service.stop_count == 0 and not service.busy


def test_initial_pause_does_not_send_motion(service):
    result = service.transport.execute([dict(instance_id="slave_left", capability="follow_trajectory", action={})], pause_check=lambda: True,
                                       preempt_check=lambda: "cancelled before start")
    assert result[0].status == "cancelled" and service.requests == []


def test_pause_resume_uses_action_identity(service):
    service.delay = .3
    started = time.monotonic()
    result = service.transport.execute([dict(instance_id="slave_left", capability="follow_trajectory", action={})],
        pause_check=lambda: .05 < time.monotonic() - started < .2, poll_s=.01)
    assert result[0].status == "succeeded" and service.pauses == [True, False]


def test_unsupported_native_pause_cancels_only_current_chunk(service, monkeypatch):
    import grpc
    class UnsupportedPause(grpc.RpcError):
        def code(self): return grpc.StatusCode.UNIMPLEMENTED
    original = service.transport.control
    commands = []
    def control(command, query, **kwargs):
        commands.append((command, query.action_id))
        if command == 'pause': raise UnsupportedPause()
        return original(command, query, **kwargs)
    monkeypatch.setattr(service.transport, 'control', control)
    service.delay = 2
    result = service.transport.execute([dict(instance_id="slave_left", capability="follow_trajectory", action={})],
        pause_check=lambda: service.busy, poll_s=.01)
    assert result[0].status == 'cancelled' and result[2] == 'paused'
    assert commands == [('pause', 'a1'), ('cancel', 'a1')]
    assert service.cancelled.is_set() and service.stop_count == 0


def test_cold_transport_allows_optional_description_lookup():
    from cerebellum_robot.rap_transport import RapTransport
    transport = object.__new__(RapTransport)
    assert getattr(transport, "_native_description", None) is None


def test_unsupported_methods_do_not_fall_back(service):
    with pytest.raises(NotImplementedError):
        service.transport.Teleoperation(None)


def test_timeout_cancels_owned_action_before_return(service):
    service.delay = 3
    with pytest.raises(TimeoutError):
        service.transport.execute([dict(instance_id="slave_left", capability="follow_trajectory", action={})], timeout=.1, poll_s=.01)
    assert service.cancelled.is_set() and service.stop_count == 0


def test_callback_error_cancels_owned_action(service):
    service.delay = 3
    def callback():
        if service.busy:
            raise ValueError("scheduler failed")
    with pytest.raises(ValueError, match="scheduler failed"):
        service.transport.execute([dict(instance_id="slave_left", capability="follow_trajectory", action={})], preempt_check=callback)
    assert service.cancelled.is_set() and service.stop_count == 0


def test_public_state_stream_closes_cleanly(service):
    with RobotRpc(service.address) as client:
        stream = client.stream_state(10)
        assert next(stream)["left"]["gripper"] == .7
        stream.close()


def test_status_control_reject_malformed_success_and_close_stream(service):
    from unittest.mock import MagicMock, patch
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot.motion_pb2 import SafeStopRequest
    for responses in ([], [pb.StatusResponse()], [pb.StatusResponse(action=pb.ActionStatus())]):
        stream = MagicMock()
        stream.__next__.side_effect = iter(responses)
        with patch.object(service.transport.state, 'GetStatus', return_value=stream), pytest.raises(RuntimeError):
            service.transport.status()
        stream.cancel.assert_called_once()
    with patch.object(service.transport.motion, 'Control', return_value=pb.ControlResponse()), pytest.raises(RuntimeError):
        service.transport.SafeStop(SafeStopRequest())


def test_control_error_is_exposed_in_health(service):
    from unittest.mock import patch
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    with patch.object(service.transport, 'status', return_value=pb.RuntimeStatus(control_error='stop failed')):
        health = service.transport.Health()
    assert not health.healthy and health.error == 'stop failed' and health.version == 'rap.v2'


@pytest.mark.parametrize("fault", ["missing", "duplicate", "wrong_capability", "wrong_payload"])
def test_state_reconstruction_checks_both_arm_targets(fault):
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot.rap_transport import RapTransport, struct
    samples = [pb.Sample(target=pb.TargetRef(instance_id=arm, capability="state"),
        timestamp_unix_ns=stamp, timestamp_source="header",
        values=struct({"end_pose": [0, 0, 0, 0, 0, 0, 1], "gripper": value}))
        for arm, stamp, value in (("slave_left", 2_000_000, .4), ("slave_right", 3_000_000, .8))]
    # _robot_state 现在是实例方法（投影模式下按请求顺序取两臂）：这里给一个
    # 不连网的裸实例，走旧契约（非投影）分支即可。
    bare = object.__new__(RapTransport)
    bare._projected = None
    bare._tx_map = {}
    good = bare._robot_state(pb.DataFrame(samples=list(reversed(samples))))
    assert good.timestamp_unix_ms == 2 and good.left.gripper == .4 and good.right.gripper == .8
    if fault == "missing":
        samples.pop()
    elif fault == "duplicate":
        samples[1].target.CopyFrom(samples[0].target)
    elif fault == "wrong_capability":
        samples[1].target.capability = "rgb"
    else:
        samples[1].data = b"image"
    with pytest.raises(ValueError, match="arm state targets"):
        bare._robot_state(pb.DataFrame(samples=samples))


def test_explicit_arrival_wait_remains_opt_in(service):
    with RobotRpc(service.address) as client:
        client.execute_action_chunk([[None]*14], skip_endpoint_convergence=False)
    assert all(t.action["completion"] == "target_reached" for t in service.requests[0].targets)


def test_projected_robot_level_actions_merge_per_arm_targets():
    """Home/Calibrate 被投影成 per-arm 后，出站要合并回 robot.1 的一条动作。"""
    from cerebellum_robot.rap_transport import RapTransport
    arms = ("master_left", "master_right", "slave_left", "slave_right")
    transport = object.__new__(RapTransport)
    transport._projected = object()
    transport._tx_map = {(arm, "return_home"): ("robot.1", "return-home") for arm in arms}
    transport._tx_map.update({(arm, "calibrate_gripper_zero"): ("robot.1", "calibrate")
                              for arm in ("slave_left", "slave_right")})
    transport._tx_map.update({(arm, "set_gripper_position"): ("robot.1", "set-gripper")
                              for arm in ("slave_left", "slave_right")})
    transport._tx_actions = {**{(arm, "return_home"): "return_home" for arm in arms},
                             **{(arm, "calibrate_gripper_zero"): "calibrate_gripper_zero"
                                for arm in ("slave_left", "slave_right")}}
    home = transport._wire_targets([
        {"instance_id": arm, "capability": "return_home", "action": {"timeout_s": 55}}
        for arm in arms])
    assert len(home) == 1
    assert home[0].instance_id == "robot.1" and home[0].capability == "return-home"
    # 投影后的 robot 级 home 不下发覆盖字段（main 语义）：把平台本地 timeout_s
    # 改名成 duration_s 会得到 55s，超过 Desktop home schema 的上限。
    assert not home[0].action
    calibrate = transport._wire_targets([
        {"instance_id": arm, "capability": "calibrate_gripper_zero", "action": {}}
        for arm in ("slave_left", "slave_right")])
    assert len(calibrate) == 1
    assert calibrate[0].instance_id == "robot.1" and calibrate[0].capability == "calibrate"
    assert calibrate[0].action["target"] == "gripper_zero"
    # 投影后的 home 不带覆盖字段，逐臂 timeout_s 差异不会造成「动作不一致」；
    # 仍然合并成 robot.1 的一条动作（main 语义）。
    mixed = transport._wire_targets([
        {"instance_id": "slave_left", "capability": "return_home", "action": {"timeout_s": 10}},
        {"instance_id": "slave_right", "capability": "return_home", "action": {"timeout_s": 20}}])
    assert len(mixed) == 1 and mixed[0].instance_id == "robot.1"
    with pytest.raises(ValueError, match="disagree"):
        transport._wire_targets([
            {"instance_id": "slave_left", "capability": "set_gripper_position",
             "action": {"position": .1}},
            {"instance_id": "slave_right", "capability": "set_gripper_position",
             "action": {"position": .9}}])

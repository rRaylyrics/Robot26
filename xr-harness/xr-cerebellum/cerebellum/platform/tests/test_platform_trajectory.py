"""Replay against public RPCs only; all movement here uses in-process fake robots."""
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import grpc
import pytest

import trajectory_replay as replay
from cerebellum_robot import motion_pb2 as pb, motion_pb2_grpc as pbg


def state(x=0, stamp=None, busy=False):
    arm = {"end_pose": [x, 0, .3, 0, 0, 0, 1], "gripper": .4,
           "joints_pos": [0] * 7}
    return {"left": dict(arm), "right": dict(arm), "busy": busy,
            "timestamp_unix_ms": stamp if stamp is not None else int(time.time() * 1000),
            "error": ""}


def wait_for(predicate, timeout=2):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition timed out"
        time.sleep(.005)


class FakeRobot:
    def __init__(self):
        self.x = .04
        self.calls = []
        self.busy = False
        self.closed = False
        self.cancelled = 0

    def get_state(self):
        return state(self.x, busy=self.busy)

    def execute_action_chunk(self, actions, **kwargs):
        self.busy = True
        self.calls.append((actions, kwargs))
        try:
            for _ in range(20):
                if kwargs["preempt_check"]():
                    self.cancelled += 1
                    return {"preempted": True, "ok": False}
                time.sleep(.002)
            self.x = actions[-1][0]
            return {"ok": True, "preempted": False,
                    "final_state": self.get_state()}
        finally:
            self.busy = False

    def safe_stop(self, reason):
        self.busy = False

    def close(self):
        self.closed = True


class FailingRobot(FakeRobot):
    def execute_action_chunk(self, actions, **kwargs):
        raise RuntimeError("motion transport failed")


class LaggingRobot(FakeRobot):
    def __init__(self):
        super().__init__()
        self.maximum_command_gap = 0.0

    def execute_action_chunk(self, actions, **kwargs):
        reference = self.x
        for action in actions:
            target = float(action[0])
            gap = abs(target - reference)
            self.maximum_command_gap = max(self.maximum_command_gap, gap)
            assert gap <= replay.REPLAY_COMMAND_POSITION_M + 1e-6
            reference = target
        self.calls.append((actions, kwargs))
        target = float(actions[-1][0])
        self.x += (target - self.x) * .35
        return {"ok": True, "preempted": False,
                "final_state": self.get_state()}


class BiasedRobot(FakeRobot):
    """Simulate a Cartesian controller with a persistent IK/filter residual."""

    def execute_action_chunk(self, actions, **kwargs):
        target = float(actions[-1][0])
        self.calls.append((actions, kwargs))
        # This 13 mm residual is deliberately just outside the old 12 mm
        # per-setpoint reached threshold.  Real replay must still accumulate
        # and continue instead of waiting forever on the first tiny target.
        self.x = target + .013
        return {"ok": True, "preempted": False,
                "final_state": self.get_state()}


def populated(tmp_path, client=None):
    robot = client or FakeRobot()
    trajectory = replay.Trajectory("run-a", "original:50054", replay.EE_LAYOUT,
                                   tmp_path, client=robot)
    now = int(time.time() * 1000)
    for i in range(5):
        trajectory._append(replay.state_point(state(i * .01, now - (5 - i) * 34),
                                              replay.EE_LAYOUT))
    return trajectory, robot


@pytest.mark.parametrize("layout", [replay.EE_LAYOUT, replay.JOINT_LAYOUT])
def test_measured_state_maps_to_declared_action_layout(layout):
    point = replay.state_point(state(.12), layout)
    assert len(point["actions"]) == 14
    assert point["actions"][6] == .4
    assert point["actions"][0] == (.12 if layout == replay.EE_LAYOUT else 0)
    assert point["source"] == "measured_state"


def test_measured_state_uses_adapter_declared_physical_gripper_range():
    value = state()
    value["left"]["gripper"] = 3.742
    value["right"]["gripper"] = 1.35
    point = replay.state_point(
        value, replay.EE_LAYOUT,
        state_gripper_range=(-0.1, 4.0),
        action_gripper_range=(-0.1, 4.0),
    )
    assert point["actions"][6] == 3.742
    assert point["actions"][13] == 1.35


def test_feedback_outside_adapter_declared_gripper_range_is_rejected():
    value = state()
    value["left"]["gripper"] = 4.11
    with pytest.raises(ValueError, match="outside the System0 range"):
        replay.state_point(
            value, replay.EE_LAYOUT,
            state_gripper_range=(-0.1, 4.0),
            action_gripper_range=(-0.1, 4.0),
        )


def test_feedback_endpoint_overshoot_is_clamped_to_declared_action_range():
    value = state()
    value["left"]["gripper"] = 4.005
    point = replay.state_point(
        value, replay.EE_LAYOUT,
        state_gripper_range=(-0.1, 4.1),
        action_gripper_range=(-0.1, 4.0),
    )
    assert point["actions"][6] == 4.0


@pytest.mark.parametrize("bad", ["stale", "future", "nan", "quaternion", "gripper", "error"])
def test_invalid_feedback_never_becomes_an_action(bad):
    value = state()
    if bad == "stale": value["timestamp_unix_ms"] -= 2500
    if bad == "future": value["timestamp_unix_ms"] += 1000
    if bad == "nan": value["left"]["end_pose"][0] = float("nan")
    if bad == "quaternion": value["left"]["end_pose"][3:] = [0] * 4
    if bad == "gripper": value["left"]["gripper"] = 1.5
    if bad == "error": value["error"] = "state unavailable"
    with pytest.raises(ValueError): replay.state_point(value, replay.EE_LAYOUT)


def test_euler_wrap_uses_short_path():
    a, b = [0.] * 14, [0.] * 14
    a[5], b[5] = math.pi - .01, -math.pi + .01
    target = replay.interpolate([{"actions": a}, {"actions": b}], .5, replay.EE_LAYOUT)
    assert abs(target[5] - math.pi) < 1e-9


def test_replay_cursor_target_is_bounded_by_fresh_feedback():
    now = int(time.time() * 1000)
    points = [replay.state_point(state(i * .05, now - (5 - i)), replay.EE_LAYOUT)
              for i in range(5)]
    feedback = points[-1]["actions"]
    cursor = replay.bounded_replay_cursor(
        points, 4.0, 0.0, feedback, replay.EE_LAYOUT)
    assert cursor == 0
    reference = feedback
    for target in replay.replay_action_chunk(
            points, 4.0, cursor, replay.EE_LAYOUT):
        position, rotation = replay.replay_target_errors(
            target, reference, replay.EE_LAYOUT)
        assert position <= replay.REPLAY_COMMAND_POSITION_M + 1e-6
        assert rotation <= replay.REPLAY_COMMAND_ROTATION_RAD + 1e-6
        reference = target


def test_feedback_cursor_alignment_stays_inside_commanded_span():
    now = int(time.time() * 1000)
    points = [replay.state_point(state(i * .01, now - (10 - i)), replay.EE_LAYOUT)
              for i in range(10)]
    feedback = points[6]["actions"]
    assert replay.align_replay_cursor(
        points, 9.0, 2.0, feedback, replay.EE_LAYOUT) == pytest.approx(6.0)
    assert replay.align_replay_cursor(
        points, 2.0, 9.0, feedback, replay.EE_LAYOUT) == pytest.approx(6.0)


def test_lagging_robot_cannot_accumulate_an_unsafe_replay_gap(tmp_path):
    robot = LaggingRobot()
    trajectory = replay.Trajectory(
        "lagging", "fake", replay.EE_LAYOUT, tmp_path, client=robot)
    now = int(time.time() * 1000)
    for i in range(20):
        trajectory._append(replay.state_point(
            state(i * .02, now - (20 - i) * 40), replay.EE_LAYOUT))
    robot.x = .38
    try:
        trajectory.start_replay(max_speed_ratio=8)
        for _ in range(5):
            trajectory.update(-1)
            time.sleep(.08)
        wait_for(lambda: len(robot.calls) >= 8)
        assert trajectory.status()["active"]
        assert trajectory.cursor < 19
        assert robot.maximum_command_gap <= replay.REPLAY_COMMAND_POSITION_M + 1e-6
    finally:
        trajectory.close()


def test_replay_does_not_stall_on_persistent_cartesian_residual(tmp_path):
    robot = BiasedRobot()
    trajectory = replay.Trajectory(
        "biased", "fake", replay.EE_LAYOUT, tmp_path, client=robot)
    now = int(time.time() * 1000)
    for i in range(20):
        trajectory._append(replay.state_point(
            state(i * .01, now - (20 - i) * 40), replay.EE_LAYOUT))
    robot.x = .19
    try:
        trajectory.start_replay(max_speed_ratio=3)
        for _ in range(5):
            trajectory.update(-1)
            time.sleep(.08)
        wait_for(lambda: len(robot.calls) >= 8)
        assert trajectory.cursor < 18
        assert trajectory.status()["active"]
    finally:
        trajectory.close()


def test_reverse_neutral_forward_and_branch_are_platform_owned(tmp_path):
    trajectory, robot = populated(tmp_path)
    try:
        trajectory.start_replay()
        assert not robot.calls  # Entering replay does not command a jump to a historical point.
        trajectory.update(-1)
        wait_for(lambda: trajectory.cursor < 4.8)
        trajectory.update(0)
        wait_for(lambda: not robot.busy)
        count = len(robot.calls)
        time.sleep(.06)
        assert len(robot.calls) == count
        before = trajectory.cursor
        trajectory.update(1)
        wait_for(lambda: trajectory.cursor > before)
        result = trajectory.finish_replay("replay_confirmed")
        assert not result["active"]
        assert (tmp_path / "trajectory_branches.jsonl").is_file()
        assert trajectory.points[-1]["branch_anchor"]
        assert all(call[1]["interpolation"] == 1 for call in robot.calls)
        assert all(call[1]["skip_endpoint_convergence"] for call in robot.calls)
        assert all(len(call[0]) == replay.REPLAY_COMMAND_STEPS
                   for call in robot.calls)
        assert any(any(row != call[0][0] for row in call[0][1:])
                   for call in robot.calls)
        assert all(all(v is not None for v in call[0][0]) for call in robot.calls)
        assert not (tmp_path / "trajectory.jsonl").exists()  # No false command-ground-truth file.
    finally:
        trajectory.close()


def test_cancel_waits_for_inflight_chunk_before_releasing_owner(tmp_path):
    trajectory, robot = populated(tmp_path)
    try:
        trajectory.start_replay()
        trajectory.update(-1)
        wait_for(lambda: robot.busy)
        result = trajectory.finish_replay("cancelled")
        assert not robot.busy and not result["active"]
        assert robot.cancelled == 1
    finally:
        trajectory.close()


def test_stale_axis_stops_advancing(tmp_path):
    trajectory, robot = populated(tmp_path)
    try:
        trajectory.start_replay()
        trajectory.update(-1)
        wait_for(lambda: len(robot.calls) > 0)
        with trajectory.lock:
            trajectory.axis_at = time.monotonic() - 1
        wait_for(lambda: not robot.busy)
        previous = trajectory.cursor
        time.sleep(.08)
        assert trajectory.cursor == previous
    finally:
        trajectory.close()


def test_replay_worker_failure_is_reported_inactive(tmp_path):
    trajectory, robot = populated(tmp_path, FailingRobot())
    try:
        trajectory.start_replay()
        trajectory.update(-1)
        wait_for(lambda: bool(trajectory.error))
        result = trajectory.status()
        assert not result["ok"]
        assert not result["active"]
        assert result["speed"] == 0
        assert "motion transport failed" in result["error"]
        with pytest.raises(RuntimeError, match="replay is not active"):
            trajectory.update(-1)
    finally:
        trajectory.close()


def test_gap_in_feedback_is_rejected_without_motion(tmp_path):
    trajectory, robot = populated(tmp_path)
    trajectory.points[1]["timestamp_unix_ms"] -= 1000
    try:
        with pytest.raises(RuntimeError, match="feedback gap"):
            trajectory.start_replay()
        assert not robot.calls
    finally:
        trajectory.close()


def test_busy_robot_prevents_teleop_handoff(tmp_path):
    trajectory, robot = populated(tmp_path)
    trajectory.start_replay()
    robot.busy = True
    with pytest.raises(RuntimeError, match="still busy"):
        trajectory.finish_replay("replay_confirmed")
    assert trajectory.replaying
    robot.busy = False
    trajectory.close()


def test_sampling_does_not_record_replay_as_new_history(tmp_path):
    trajectory, robot = populated(tmp_path)
    trajectory.start_capture()
    try:
        wait_for(lambda: len(trajectory.points) > 5)
        trajectory.start_replay()
        count = len(trajectory.points)
        trajectory.update(-1)
        time.sleep(.1)
        assert len(trajectory.points) == count
    finally:
        trajectory.close()


def test_task_registry_and_follow_restore_are_isolated(tmp_path):
    with mock.patch.object(replay, "RobotRpc", side_effect=lambda *a, **k: FakeRobot()):
        a = replay.begin("a", "old:50054", replay.EE_LAYOUT, tmp_path / "a")
        b = replay.begin("b", "new:50057", replay.EE_LAYOUT, tmp_path / "b")
    a.restore_follow = mock.Mock()
    restore = a.restore_follow
    replay.finish("a", "an-older-capture")
    assert replay.get("a") is a and not a.client.closed
    replay.finish("a")
    restore.assert_called_once()
    assert replay.get("b") is b and not b.client.closed
    assert a.address == "old:50054" and b.address == "new:50057"
    replay.finish("b")


def test_real_grpc_replay_needs_no_remote_replay_service(tmp_path):
    from cerebellum_robot.rap_protocol import rap_pb2 as rap, rap_pb2_grpc as api
    from cerebellum_robot.rap_transport import struct

    class BasicSystem0(api.MotionServicer, api.StateServicer):
        def __init__(self):
            self.x, self.commands, self.busy = .04, 0, False

        def Describe(self, request, context):
            return rap.Description(protocol_version='2', runtime_id='replay-test', capabilities=[
                rap.CapabilityInstance(instance_id=side, capability='state',
                    definition=rap.CapabilityDefinition(kind='state', profile='rap://state/arm-state/v1'))
                for side in ('slave_left', 'slave_right')])

        def GetStatus(self, request, context):
            yield rap.StatusResponse(runtime=rap.RuntimeStatus(healthy=True, busy=self.busy))

        def Read(self, request, context):
            arms = {side: {"end_pose": [self.x, 0, .3, 0, 0, 0, 1],
                           "gripper": .4, "joints_pos": [0] * 7}
                    for side in ("left", "right")}
            yield rap.DataFrame(samples=[rap.Sample(target=rap.TargetRef(instance_id=f"slave_{side}", capability="state"),
                timestamp_unix_ns=time.time_ns(), values=struct(arms[side])) for side in ("left", "right")])

        def ExecuteAction(self, requests, context):
            request, = requests
            assert [(t.instance_id, t.capability) for t in request.targets] == [
                ("slave_left", "follow_trajectory"), ("slave_right", "follow_trajectory")]
            action = request.targets[0].action
            assert action["completion"] == "commands_sent"
            assert len(action["steps"]) == replay.REPLAY_COMMAND_STEPS
            assert all(len(row) == 7 for target in request.targets for row in target.action["steps"])
            self.commands += 1
            self.x = action["steps"][-1][0]
            yield rap.ActionEvent(type="completed", action=rap.ActionStatus(
                action_id="replay", request_id=request.request_id, status="succeeded",
                result=struct({"executed_steps": len(action["steps"])})))

    service = BasicSystem0()
    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    api.add_MotionServicer_to_server(service, server)
    api.add_StateServicer_to_server(service, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    client = replay.RobotRpc(f"127.0.0.1:{port}", vla_log_path="")
    trajectory, _ = populated(tmp_path, client)
    try:
        trajectory.start_replay()
        trajectory.update(-1)
        wait_for(lambda: service.x < .04 or bool(trajectory.error))
        assert not trajectory.error
        trajectory.finish_replay("replay_confirmed")
        assert service.x < .04
        assert not trajectory.replaying
    finally:
        trajectory.close()
        server.stop(0).wait()


def test_stream_capture_never_polls_and_releases_subscription(tmp_path):
    class StreamingRobot(FakeRobot):
        def __init__(self):
            super().__init__()
            self.streams = 0
            self.released = 0
        def get_state(self):
            raise AssertionError('stream-capable history must not poll')
        def stream_state(self, rate_hz, timeout_s):
            assert 0 < rate_hz <= 20
            assert timeout_s == 1
            self.streams += 1
            try:
                while True:
                    yield state()
                    time.sleep(.01)
            finally:
                self.released += 1
    robot = StreamingRobot()
    trajectory = replay.Trajectory('stream', 'fake', replay.EE_LAYOUT, tmp_path,
                                   client=robot, stream_state_available=True)
    trajectory.start_capture()
    wait_for(lambda: len(trajectory.points) >= 3)
    trajectory.close()
    assert robot.streams == robot.released == 1
    assert not trajectory.capture_worker.is_alive()


def test_non_stream_backend_uses_getstate(tmp_path):
    robot = FakeRobot()
    trajectory = replay.Trajectory('poll', 'fake', replay.EE_LAYOUT, tmp_path, client=robot)
    trajectory.start_capture()
    wait_for(lambda: len(trajectory.points) >= 2)
    trajectory.close()
    assert trajectory.points


@pytest.mark.parametrize('delivered', [True, False])
def test_managed_stream_deadline_distinguishes_rotation_from_silence(tmp_path, delivered):
    class BoundedRobot(FakeRobot):
        def get_state(self):
            raise AssertionError('stream rotation must not fall back to polling')
        def stream_state(self, rate_hz, timeout_s):
            if delivered:
                yield state()
            trajectory.stop_capture.set()
            raise TimeoutError('platform observation deadline exceeded')
    trajectory = replay.Trajectory('bounded', 'fake', replay.EE_LAYOUT, tmp_path,
                                   client=BoundedRobot(), stream_state_available=True)
    trajectory.start_capture()
    trajectory.capture_worker.join(timeout=2)
    try:
        assert not trajectory.capture_worker.is_alive()
        assert len(trajectory.points) == int(delivered)
        assert trajectory.sample_errors == int(not delivered)
        assert trajectory.status()['ok'] is delivered
        if not delivered:
            assert 'deadline exceeded' in trajectory.status()['error']
    finally:
        trajectory.close()
def test_platform_replay_borrows_root_and_retains_busy_on_failed_release(tmp_path,monkeypatch):
    from types import SimpleNamespace
    import server
    from execution.gateway import Gateway,ControlError
    from test_command_gateway import Connection,action
    from domains import takeover
    connection=Connection();gateway=Gateway(lambda:['fake'],connect=lambda _:connection)
    gateway.reserve('fake','model-task')
    robot=FakeRobot();robot.follow_config=None;robot.command_owner='replay-owner'
    trajectory=replay.Trajectory('task','fake',replay.EE_LAYOUT,tmp_path,client=robot)
    trajectory._append(replay.state_point(state(0,int(time.time()*1000)-20),replay.EE_LAYOUT))
    monkeypatch.setattr(server,'_command_service',SimpleNamespace(gateway=gateway,task_owner=lambda _:'model-task'))
    monkeypatch.setattr(takeover,'_platform_trajectory',lambda:trajectory)
    monkeypatch.setitem(replay._tasks,'task',trajectory)
    try:
        takeover._platform_replay_control_start()
        assert gateway.snapshot('fake')['holder']=='replay-owner'
        with pytest.raises(ControlError,match='control_reserved'):
            list(gateway.execute('fake','model-task',action()))
        connection.fail_stop=True
        with pytest.raises(RuntimeError,match='release unconfirmed'):
            trajectory.finish_replay('stop')
        assert replay.is_busy('fake')
        assert trajectory.generation==0
        assert gateway.snapshot('fake')['holder']=='replay-owner'
        connection.fail_stop=False
        trajectory.finish_replay('retry')
        assert trajectory.generation==1
        assert not replay.is_busy('fake')
        assert gateway.snapshot('fake')['holder']=='model-task'
    finally:
        connection.fail_stop=False
        trajectory.close();gateway.close()


def test_replay_start_failure_returns_borrowed_reservation(tmp_path):
    from execution.gateway import Gateway
    from execution.ownership import ControlReservation
    from test_command_gateway import Connection
    connection=Connection();gateway=Gateway(lambda:['fake'],connect=lambda _:connection)
    gateway.reserve('fake','model-task')
    robot=FakeRobot();robot.follow_config=None
    trajectory=replay.Trajectory('task','fake',replay.EE_LAYOUT,tmp_path,client=robot)
    control=ControlReservation(gateway,'model-task',owner='replay-owner')
    try:
        # Only one anchor exists, so startup refuses before creating a worker.
        with pytest.raises(RuntimeError,match='no measured trajectory'):
            trajectory.start_replay(control=control)
        assert trajectory.control is None and not trajectory.replaying
        assert gateway.snapshot('fake')['holder']=='model-task'
    finally:trajectory.close();gateway.close()

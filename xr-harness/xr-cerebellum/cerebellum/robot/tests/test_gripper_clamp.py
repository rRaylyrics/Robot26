"""VLA gripper overshoot must not abort an otherwise valid RAP trajectory."""
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct
from cerebellum_robot.robot_rpc import _clamp_follow_grippers


def test_gripper_rows_are_clamped_to_declared_action_range():
    caps = []
    for instance in ("slave_left", "slave_right"):
        caps.append(pb.CapabilityInstance(
            instance_id=instance, capability="follow_trajectory",
            definition=pb.CapabilityDefinition(
                kind="action", profile="rap://motion/arm-ee-trajectory/v1",
                semantics=struct({"gripper_range": [-0.1, 4.0]}))))
    rows = [[0, 0, 0, 0, 0, 0, 4.067, 0, 0, 0, 0, 0, 0, -0.2]]
    _clamp_follow_grippers(rows, caps)
    assert rows[0][6] == 4.0
    assert rows[0][13] == -0.1


def test_missing_or_null_rows_are_left_alone():
    caps = [pb.CapabilityInstance(
        instance_id="slave_left", capability="follow_trajectory",
        definition=pb.CapabilityDefinition(
            kind="action", profile="rap://motion/arm-ee-trajectory/v1",
            semantics=struct({"gripper_range": [0, 4.0]})))]
    rows = [[0, 0, 0, 0, 0, 0, None, 0, 0, 0, 0, 0, 0, 99.0]]
    _clamp_follow_grippers(rows, caps)
    assert rows[0][6] is None
    assert rows[0][13] == 99.0


def test_transport_rtc_rows_use_cached_adapter_bounds():
    from cerebellum_robot.rap_transport import RapTransport

    transport = object.__new__(RapTransport)
    transport._gripper_bounds = {"slave_left": (-0.1, 4.0), "slave_right": (-0.1, 4.0)}
    rows = [[0, 0, 0, 0, 0, 0, 4.067, 0, 0, 0, 0, 0, 0, 4.2]]
    transport._clamp_rtc_rows(rows)
    assert rows[0][6] == 4.0
    assert rows[0][13] == 4.0

from __future__ import annotations

import socket
import sys
from concurrent import futures
from pathlib import Path

import grpc
import pytest


MOTION_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MOTION_ROOT))

import legacy_rpc  # noqa: E402
import motion_pb2 as motion_pb  # noqa: E402
import motion_pb2_grpc as motion_pbg  # noqa: E402
import robocontrol_service_pb2 as legacy_pb  # noqa: E402
import robocontrol_service_pb2_grpc as legacy_pbg  # noqa: E402
from backend import ArmStateData, RobotStateData  # noqa: E402
from controller import ActionController, InvalidArgument, SafetyConfig  # noqa: E402


class Context:
    @staticmethod
    def is_active() -> bool:
        return True


class FakeMotion(motion_pbg.CerebellumMotionServicer):
    def __init__(self):
        self.gripper_request = None
        self.action_request = None
        self.desktop_compat = None

    @staticmethod
    def Health(request, context):
        del request, context
        return motion_pb.HealthResponse(
            healthy=True,
            version="compat-test",
            backend="shared-backend",
            robot_ready=True,
            lease_held=False,
            lease_client_id="",
        )

    def SetGrippers(self, request, context):
        del context
        self.gripper_request = request
        return motion_pb.OperationResponse(
            ok=True,
            request_id=request.request_id,
        )

    def ExecuteLegacyActionChunk(
        self, request, context, *, desktop_compat: bool
    ):
        del context
        self.action_request = request
        self.desktop_compat = desktop_compat
        return motion_pb.ExecuteActionChunkResponse(
            ok=True,
            request_id=request.request_id,
            requested_steps=len(request.steps),
            executed_steps=len(request.steps),
        )

    @staticmethod
    def StreamState(request, context):
        del request, context
        yield motion_pb.RobotState(
            timestamp_unix_ms=123,
            backend="shared-backend",
        )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_legacy_proto_matches_latest_lease_free_contract():
    service = legacy_pb.DESCRIPTOR.services_by_name["RobocontrolService"]
    assert [method.name for method in service.methods] == [
        "Health",
        "GetState",
        "GetObs",
        "CameraPointToAction",
        "StreamState",
        "GetReplayStatus",
        "StartReplay",
        "StopReplay",
        "GetReplayFrame",
        "StreamReplay",
        "ExecuteActionChunk",
        "SetGrippers",
        "SafeStop",
        "ReturnHome",
        "GetRecordStatus",
        "StartRecord",
        "StopRecord",
    ]
    for message in legacy_pb.DESCRIPTOR.message_types_by_name.values():
        assert not any(
            field.name.startswith("lease_") for field in message.fields
        )
    action = legacy_pb.DESCRIPTOR.message_types_by_name[
        "ExecuteActionChunkRequest"
    ]
    assert action.fields_by_name["desktop_compat"].number == 9


def test_legacy_requests_delegate_to_one_motion_servicer_without_leases():
    motion = FakeMotion()
    adapter = legacy_rpc.LegacyRobocontrolServicer(motion)
    context = Context()

    gripper_response = adapter.SetGrippers(
        legacy_pb.SetGrippersRequest(
            request_id="gripper-1",
            left=2.0,
            right=3.0,
            duration_s=1.0,
        ),
        context,
    )
    assert gripper_response.ok
    assert motion.gripper_request.lease_token == ""

    action_response = adapter.ExecuteActionChunk(
        legacy_pb.ExecuteActionChunkRequest(
            request_id="chunk-1",
            steps=[legacy_pb.ActionStep(values=[0.0] * 14)],
            desktop_compat=True,
        ),
        context,
    )
    assert action_response.ok
    assert motion.action_request.lease_token == ""
    assert motion.desktop_compat is True

    states = list(
        adapter.StreamState(legacy_pb.StreamStateRequest(rate_hz=5), context)
    )
    assert len(states) == 1
    assert states[0].backend == "shared-backend"


def test_desktop_compat_bypasses_rpc_workspace_and_step_guards():
    controller = object.__new__(ActionController)
    controller.config = SafetyConfig(max_position_step_m=0.01)
    action = [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0] * 2

    with pytest.raises(InvalidArgument, match="outside"):
        controller._normalize_actions([action])
    normalized = controller._normalize_actions(
        [action], enforce_workspace=False
    )

    arm = ArmStateData(
        end_pose=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
        gripper=2.0,
    )
    state = RobotStateData(
        timestamp_unix_ms=1,
        backend="mock",
        left=arm,
        right=arm,
    )
    with pytest.raises(InvalidArgument, match="translation step"):
        controller._commands(normalized, state, 1, "linear")
    commands = controller._commands(
        normalized,
        state,
        1,
        "linear",
        validate_steps=False,
    )
    assert len(commands) == 1


def test_new_and_legacy_service_names_share_one_grpc_port():
    motion = FakeMotion()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    motion_pbg.add_CerebellumMotionServicer_to_server(motion, server)
    legacy_rpc.add_legacy_service_to_server(motion, server)
    port = _free_port()
    assert server.add_insecure_port(f"127.0.0.1:{port}") == port
    server.start()
    try:
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        modern = motion_pbg.CerebellumMotionStub(channel).Health(
            motion_pb.HealthRequest(), timeout=2
        )
        legacy = legacy_pbg.RobocontrolServiceStub(channel).Health(
            legacy_pb.HealthRequest(), timeout=2
        )
        assert modern.backend == "shared-backend"
        assert legacy.backend == "shared-backend"
    finally:
        server.stop(grace=0).wait()

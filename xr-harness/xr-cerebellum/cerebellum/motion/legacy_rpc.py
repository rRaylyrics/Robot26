"""Compatibility adapter for the lease-free RobocontrolService API.

The adapter deliberately owns no robot backend, controller, recorder, lease,
or heartbeat.  It translates the legacy protobuf messages and delegates every
operation to the already-registered CerebellumMotion servicer so both APIs
share one motion lock and one hardware-control session.
"""

from __future__ import annotations

from typing import TypeVar

from google.protobuf.message import Message

import motion_pb2 as motion_pb
import robocontrol_service_pb2 as legacy_pb
import robocontrol_service_pb2_grpc as legacy_pbg


MessageT = TypeVar("MessageT", bound=Message)


def _transcode(message: Message, target_type: type[MessageT]) -> MessageT:
    """Convert wire-compatible messages whose packages differ."""

    result = target_type()
    result.ParseFromString(message.SerializeToString())
    return result


class LegacyRobocontrolServicer(legacy_pbg.RobocontrolServiceServicer):
    """Expose the latest lease-free legacy RPC through one motion runtime."""

    def __init__(self, motion_servicer):
        self._motion = motion_servicer

    def _unary(
        self,
        method_name: str,
        request: Message,
        context,
        request_type: type[Message],
        response_type: type[MessageT],
    ) -> MessageT:
        modern_request = _transcode(request, request_type)
        modern_response = getattr(self._motion, method_name)(
            modern_request, context
        )
        return _transcode(modern_response, response_type)

    def _stream(
        self,
        method_name: str,
        request: Message,
        context,
        request_type: type[Message],
        response_type: type[MessageT],
    ):
        modern_request = _transcode(request, request_type)
        for response in getattr(self._motion, method_name)(
            modern_request, context
        ):
            yield _transcode(response, response_type)

    def Health(self, request, context):
        return self._unary(
            "Health",
            request,
            context,
            motion_pb.HealthRequest,
            legacy_pb.HealthResponse,
        )

    def GetState(self, request, context):
        return self._unary(
            "GetState",
            request,
            context,
            motion_pb.GetStateRequest,
            legacy_pb.RobotState,
        )

    def GetObs(self, request, context):
        return self._unary(
            "GetObs",
            request,
            context,
            motion_pb.GetObsRequest,
            legacy_pb.RobotObservation,
        )

    def CameraPointToAction(self, request, context):
        return self._unary(
            "CameraPointToAction",
            request,
            context,
            motion_pb.CameraPointToActionRequest,
            legacy_pb.CameraPointToActionResponse,
        )

    def StreamState(self, request, context):
        yield from self._stream(
            "StreamState",
            request,
            context,
            motion_pb.StreamStateRequest,
            legacy_pb.RobotState,
        )

    def GetReplayStatus(self, request, context):
        return self._unary(
            "GetReplayStatus",
            request,
            context,
            motion_pb.GetReplayStatusRequest,
            legacy_pb.ReplayStatus,
        )

    def StartReplay(self, request, context):
        return self._unary(
            "StartReplay",
            request,
            context,
            motion_pb.StartReplayRequest,
            legacy_pb.ReplayStatus,
        )

    def StopReplay(self, request, context):
        return self._unary(
            "StopReplay",
            request,
            context,
            motion_pb.StopReplayRequest,
            legacy_pb.ReplayStatus,
        )

    def GetReplayFrame(self, request, context):
        return self._unary(
            "GetReplayFrame",
            request,
            context,
            motion_pb.GetReplayFrameRequest,
            legacy_pb.ReplaySample,
        )

    def StreamReplay(self, request, context):
        yield from self._stream(
            "StreamReplay",
            request,
            context,
            motion_pb.StreamReplayRequest,
            legacy_pb.ReplaySample,
        )

    def ExecuteActionChunk(self, request, context):
        modern_request = _transcode(
            request, motion_pb.ExecuteActionChunkRequest
        )
        modern_response = self._motion.ExecuteLegacyActionChunk(
            modern_request,
            context,
            desktop_compat=bool(request.desktop_compat),
        )
        return _transcode(
            modern_response, legacy_pb.ExecuteActionChunkResponse
        )

    def SetGrippers(self, request, context):
        return self._unary(
            "SetGrippers",
            request,
            context,
            motion_pb.SetGrippersRequest,
            legacy_pb.OperationResponse,
        )

    def SafeStop(self, request, context):
        return self._unary(
            "SafeStop",
            request,
            context,
            motion_pb.SafeStopRequest,
            legacy_pb.OperationResponse,
        )

    def ReturnHome(self, request, context):
        return self._unary(
            "ReturnHome",
            request,
            context,
            motion_pb.ReturnHomeRequest,
            legacy_pb.OperationResponse,
        )

    def GetRecordStatus(self, request, context):
        return self._unary(
            "GetRecordStatus",
            request,
            context,
            motion_pb.GetRecordStatusRequest,
            legacy_pb.RecordStatus,
        )

    def StartRecord(self, request, context):
        return self._unary(
            "StartRecord",
            request,
            context,
            motion_pb.StartRecordRequest,
            legacy_pb.RecordOperationResponse,
        )

    def StopRecord(self, request, context):
        return self._unary(
            "StopRecord",
            request,
            context,
            motion_pb.StopRecordRequest,
            legacy_pb.RecordOperationResponse,
        )


def add_legacy_service_to_server(motion_servicer, server) -> None:
    legacy_pbg.add_RobocontrolServiceServicer_to_server(
        LegacyRobocontrolServicer(motion_servicer), server
    )

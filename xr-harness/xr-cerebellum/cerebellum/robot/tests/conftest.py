"""RAP transport contract over a real gRPC socket, without robot hardware."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty

from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport, struct


class Service(rpc.MotionServicer, rpc.StateServicer):
    def __init__(self):
        self.requests = []
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.pauses = []
        self.busy = False
        self.stop_count = 0
        self.delay = .05
        self.paused = False
        # 首/末条命令真墙钟（2026-10-26）：None = 旧 runtime 不回报（客户端应退 0）。
        self.command_window = (1_793_000_000_000, 1_793_000_000_500)

    def Describe(self, request, context):
        return pb.Description(protocol_version="2", capabilities=[pb.CapabilityInstance(
            instance_id=arm, capability="follow_trajectory", definition=pb.CapabilityDefinition(
                semantics=struct({"pausable": True}))) for arm in ("slave_left", "slave_right")] + [
            pb.CapabilityInstance(instance_id=arm, capability="return_home", definition=pb.CapabilityDefinition(
                kind="action", profile="rap://motion/arm-home/v1",
                semantics=struct({"target_groups": [["master_left", "master_right"], ["slave_left", "slave_right"],
                                ["master_left", "master_right", "slave_left", "slave_right"]]})))
            for arm in ("master_left", "master_right", "slave_left", "slave_right")])

    def GetStatus(self, request, context):
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True, busy=self.busy))

    def Read(self, request, context):
        if all(t.capability != 'state' for t in request.targets):
            yield from self._observations(request, context)
            return
        for i in range(3 if request.mode == pb.CONTINUOUS else 1):
            assert [(t.instance_id, t.capability) for t in request.targets] == [
                ("slave_left", "state"), ("slave_right", "state")]
            yield pb.DataFrame(sequence=i+1, samples=[pb.Sample(target=t,
                timestamp_unix_ns=1_234_567_890, timestamp_source="header", clock_id="robot",
                values=struct({"end_pose": [1, 2, 3, 0, 0, 0, 1], "gripper": .7,
                               "joints_pos": [1] * 6})) for t in request.targets])

    def _observations(self, request, context):
        yield pb.DataFrame(samples=[pb.Sample(target=t, timestamp_unix_ns=2_000_000,
            timestamp_source="header", encoding="jpeg", data=b"original-jpeg") for t in request.targets])

    def ExecuteAction(self, requests, context):
        self.requests.extend(requests)
        first = self.requests[-1]
        self.busy = True
        status = pb.ActionStatus(action_id="a1", request_id=first.request_id,
            targets=[pb.TargetRef(instance_id=t.instance_id, capability=t.capability) for t in first.targets],
            status="running", accepted_sequence=1)
        yield pb.ActionEvent(type="accepted", action=status)
        remaining = self.delay
        while context.is_active() and not self.cancelled.is_set() and remaining > 0:
            time.sleep(.005)
            if not self.paused:
                remaining -= .005
        self.busy = False
        self.done.set()
        status.status = "cancelled" if self.cancelled.is_set() else "succeeded"
        status.executed_sequence = 0 if self.cancelled.is_set() else 1
        payload = {"completion": "commands_sent", "executed_steps": 7}
        if self.command_window is not None:
            payload["first_command_unix_ms"], payload["last_command_unix_ms"] = (
                self.command_window)
        status.result.CopyFrom(struct(payload))
        yield pb.ActionEvent(type="completed", action=status)

    def Control(self, request, context):
        command = request.WhichOneof('command')
        if command == 'cancel':
            assert request.cancel.action_id == "a1"
            self.cancelled.set()
            assert self.done.wait(1)
            return pb.ControlResponse(action=pb.ActionStatus(action_id="a1", status="cancelled"))
        if command in ('pause', 'resume'):
            self.paused = command == 'pause'
            self.pauses.append(self.paused)
            return pb.ControlResponse(action=pb.ActionStatus(action_id=getattr(request, command).action_id,
                status="running", pause_requested=self.paused))
        assert command == 'stop'
        self.stop_count += 1
        return pb.ControlResponse(stopped=Empty())


@pytest.fixture
def service():
    value = Service()
    server = grpc.server(ThreadPoolExecutor(max_workers=8))
    rpc.add_MotionServicer_to_server(value, server)
    rpc.add_StateServicer_to_server(value, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    value.address = f"127.0.0.1:{port}"
    with grpc.insecure_channel(value.address) as channel:
        value.transport = RapTransport(channel)
        yield value
    server.stop(0).wait()

"""Pause/resume stop confirmation across the real gateway bridge.

The historical failure was an SDK-side race: ``finish_rtc_stream`` sent a
scoped cancel, then cancelled the downstream ExecuteAction stream immediately.
That erased the gateway's terminal event (and its idle confirmation), so the
next RTC cold start received FAILED_PRECONDITION "stream ended without
confirmed stop".  These tests use a real gRPC RAP runtime and the real platform
gateway IPC servers, with no robot hardware.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty

from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport, struct
from execution.gateway import Gateway
from execution.ipc import Server


class _Action:
    def __init__(self, request_id):
        self.cancel = threading.Event()
        self.busy = True
        self.published = 0


class Runtime(rpc.MotionServicer, rpc.StateServicer):
    """RAP runtime whose cancel ACK precedes the stream's terminal event.

    The real runtime confirms backend stop before answering Control(cancel),
    but the terminal ActionEvent is queued on the ExecuteAction stream and can
    arrive after that RPC response.  The delay makes the old race deterministic.
    """

    def __init__(self, terminal_delay=0.25):
        self.terminal_delay = terminal_delay
        self.lock = threading.Lock()
        self.actions = {}
        self.chunks = []
        self.controls = []
        self.terminal_sent = threading.Event()
        self.busy = False

    def Describe(self, request, context):
        return pb.Description(protocol_version="2", capabilities=[
            pb.CapabilityInstance(
                instance_id=arm, capability="follow_trajectory",
                definition=pb.CapabilityDefinition(
                    profile="rap://motion/arm-ee-trajectory/v1",
                    semantics=struct({"gripper_range": [-1, 1]})))
            for arm in ("slave_left", "slave_right")])

    def GetStatus(self, request, context):
        with self.lock:
            busy = any(action.busy for action in self.actions.values())
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True, busy=busy))

    def Control(self, request, context):
        command = request.WhichOneof("command")
        self.controls.append(command)
        if command == "cancel":
            request_id = request.cancel.request_id
            with self.lock:
                action = self.actions.get(request_id)
            if action is None:
                context.abort(grpc.StatusCode.NOT_FOUND, "unknown action")
            action.cancel.set()
            # Deliberately claim the terminal status before the stream event.
            return pb.ControlResponse(action=pb.ActionStatus(
                request_id=request_id, status="cancelled"))
        if command == "stop":
            with self.lock:
                for action in self.actions.values():
                    action.cancel.set()
                    action.busy = False
            return pb.ControlResponse(stopped=Empty())
        return pb.ControlResponse(action=pb.ActionStatus(status="running"))

    def ExecuteAction(self, requests, context):
        first = next(requests)
        action = _Action(first.request_id)
        with self.lock:
            self.actions[first.request_id] = action
            self.chunks.append(first)
        status = pb.ActionStatus(
            request_id=first.request_id, action_id="action-" + first.request_id,
            status="running", accepted_sequence=first.sequence)
        try:
            yield pb.ActionEvent(type="accepted", action=status)
            yield pb.ActionEvent(type="chunk_accepted", action=status)
            action.cancel.wait(5)
            # A cancel ACK may already have been returned.  The backend stays
            # busy until stop cleanup finishes; only then is the stream's
            # terminal event published and runtime idle observable.
            time.sleep(self.terminal_delay)
            action.busy = False
            status.status = "cancelled"
            status.published_steps = action.published
            self.terminal_sent.set()
            yield pb.ActionEvent(type="cancelled", action=status)
        finally:
            action.busy = False


def _rows(count=3):
    return [[0.0] * 14 for _ in range(count)]


@pytest.fixture
def bridge():
    runtime = Runtime()
    pool = ThreadPoolExecutor(max_workers=8)
    upstream = grpc.server(pool)
    rpc.add_MotionServicer_to_server(runtime, upstream)
    rpc.add_StateServicer_to_server(runtime, upstream)
    port = upstream.add_insecure_port("127.0.0.1:0")
    upstream.start()
    address = f"127.0.0.1:{port}"
    gateway = Gateway(lambda: [address])
    command_server = Server(gateway).start()
    channel = grpc.insecure_channel(address)
    transport = RapTransport(channel, address=address)
    try:
        yield runtime, gateway, transport, address
    finally:
        channel.close()
        command_server.close()
        upstream.stop(0).wait()
        pool.shutdown(wait=True)


def _submit(transport, session_id, request_id):
    return transport.submit_rtc_chunk(
        _rows(), session_id=session_id, request_id=request_id,
        instruction="", anchor=[0.0] * 14,
        control_dt_s=0.01, interpolation=1, first_chunk=True,
    )


def test_finish_waits_for_gateway_terminal_then_next_session_is_admitted(bridge):
    runtime, gateway, transport, address = bridge
    first = _submit(transport, "session-one", "request-one")
    assert first["ok"] and first["active"]
    session = transport._rtc_session("session-one")
    assert session is not None

    started = time.monotonic()
    receipt = transport.finish_rtc_stream("session-one")
    elapsed = time.monotonic() - started

    assert receipt["ok"] is True
    assert receipt["active"] is False
    # It waited for the stream terminal rather than returning on cancel ACK.
    assert elapsed >= runtime.terminal_delay * 0.8
    assert runtime.terminal_sent.is_set()
    assert not session.reader.is_alive()
    snapshot = gateway.snapshot(address)
    assert snapshot["owner"] is None and snapshot["blocked"] == ""

    # The next pause/resume cold start must pass admission immediately; the
    # old code left device.blocked set and failed here with FAILED_PRECONDITION.
    second = _submit(transport, "session-two", "request-two")
    assert second["ok"] and second["active"], second
    assert gateway.snapshot(address)["request_id"] == "session-two"
    final = transport.finish_rtc_stream("session-two")
    assert final["ok"] is True and final["active"] is False


def test_finish_before_first_chunk_closes_the_id_against_late_cold_start():
    # No socket: this is the admission race between a pause finish and the
    # first RTC submit that has not created its ExecuteAction stream yet.
    transport = object.__new__(RapTransport)
    transport._rtc_lock = threading.Lock()
    transport._rtc_sessions = {}
    transport._rtc_finished = {}
    transport._gripper_bounds = {"slave_left": (-1.0, 1.0),
                                 "slave_right": (-1.0, 1.0)}
    transport._projected = None
    transport._tx_map = {}
    transport._tx_actions = {}
    receipt = transport.finish_rtc_stream("never-started")
    assert receipt["ok"] is True and receipt["active"] is False
    late = transport.submit_rtc_chunk(
        _rows(), session_id="never-started", request_id="late",
        instruction="", anchor=[0.0] * 14,
        control_dt_s=0.01, interpolation=1, first_chunk=True,
    )
    assert late["ok"] is False and late["active"] is False
    assert "closed" in late["error"]

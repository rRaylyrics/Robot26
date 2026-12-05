"""RAP State.Read quota attribution and bounded retry regression.

The deployed RAP runtime enforces a process-wide eight data-stream limit.
Other platform consumers (cameras, recording, status, a second client) can fill
those slots, so a read-only /state GetState may get RESOURCE_EXHAUSTED. That
must stay a short, attributable quota failure, not become the generic
"platform observation deadline exceeded" after a retry storm.

The fake RAP below enforces the same process-wide limit. The platform's real
observation Service/IPC/Reader path is used unchanged.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
import pytest

from cerebellum_robot import platform_observations as client
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport
from observations.ipc import Server
from observations.service import Service, RAP_QUOTA_CODE, RAP_QUOTA_DETAIL
from observations.store import ObservationError, SourceKey, Store


LIMIT = 8


class QuotaRuntime(rpc.StateServicer):
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.rejected = 0
        self.attempts = Counter()

    def Describe(self, request, context):
        description = pb.Description(protocol_version="2")
        for index in range(4):
            cap = description.capabilities.add(
                instance_id=f"camera{index}", capability="rgb")
            cap.definition.kind = "observation"
        for side in ("left", "right"):
            cap = description.capabilities.add(instance_id=side, capability="state")
            cap.definition.kind = "state"
            cap.definition.profile = "rap://state/arm/v1"
            cap.definition.semantics.update({"side": side, "arm_role": "slave"})
        return description

    def Read(self, request, context):
        target = request.targets[0]
        with self.lock:
            self.attempts[target.instance_id] += 1
            if self.active >= LIMIT:
                self.rejected += 1
                context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                              "at most eight data streams")
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            while context.is_active():
                sample = pb.Sample(
                    target=target,
                    timestamp_unix_ns=time.time_ns(),
                    timestamp_source="header",
                    clock_id="fake-device",
                )
                if target.capability == "observation":
                    sample.data = b"\x89PNG\r\n\x1a\n"
                    sample.encoding = "png"
                else:
                    sample.values.update({
                        "gripper": 0.25,
                        "end_pose": [0, 0, 0, 0, 0, 0, 1],
                        "joints_pos": [0] * 7,
                    })
                yield pb.DataFrame(samples=[sample])
                if request.mode == pb.ONCE:
                    return
                time.sleep(0.02)
        finally:
            with self.lock:
                self.active -= 1

    def GetStatus(self, request, context):
        yield pb.StatusResponse(
            runtime=pb.RuntimeStatus(healthy=True, busy=False))


class ExternalStreams:
    """A second RAP client holding its own long-lived streams."""

    def __init__(self, address, count):
        self.stop = threading.Event()
        self.channels = []
        self.threads = [
            threading.Thread(target=self._hold, args=(address, index), daemon=True)
            for index in range(count)
        ]
        for thread in self.threads:
            thread.start()

    def _hold(self, address, index):
        channel = grpc.insecure_channel(address)
        self.channels.append(channel)
        call = rpc.StateStub(channel).Read(pb.ReadRequest(
            targets=[pb.TargetRef(instance_id=f"external-{index}", capability="state")],
            mode=pb.CONTINUOUS,
            rate_hz=5,
        ))
        try:
            for _frame in call:
                if self.stop.is_set():
                    break
        finally:
            call.cancel()

    def close(self):
        self.stop.set()
        for thread in self.threads:
            thread.join(1)
        for channel in self.channels:
            channel.close()


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _runtime_and_address():
    runtime = QuotaRuntime()
    upstream = grpc.server(ThreadPoolExecutor(32))
    rpc.add_StateServicer_to_server(runtime, upstream)
    port = upstream.add_insecure_port("127.0.0.1:0")
    upstream.start()
    return runtime, upstream, f"127.0.0.1:{port}"


def test_state_read_quota_is_short_error_not_generic_timeout_and_recovers():
    runtime, upstream, address = _runtime_and_address()
    service = Service(allowed=lambda: [address], sample_hz=5,
                      quota_backoff_s=(0.05, 0.1, 0.2))
    server = Server(service).start()
    external = None
    transport = None
    channel = None
    try:
        cameras = [pb.TargetRef(instance_id=f"camera{i}", capability="rgb")
                   for i in range(4)]
        # Four platform-owned continuous camera sources.
        service.snapshot(address, pb.ReadRequest(targets=cameras), timeout=3)
        assert _wait(lambda: runtime.active == 4)

        # A separate client fills the remaining four process-wide slots.
        external = ExternalStreams(address, 4)
        assert _wait(lambda: runtime.active == LIMIT)

        # Use the real IPC path a platform worker uses; /state GetState reaches
        # RAP State.Read(ONCE) through this Reader.
        client.install_local(None)
        channel = grpc.insecure_channel(address)
        transport = RapTransport(channel, address=address)
        started = time.monotonic()
        with pytest.raises(client.ObservationClientError) as error:
            transport.GetState(timeout=1.5)
        elapsed = time.monotonic() - started

        assert error.value.code == RAP_QUOTA_CODE
        assert str(error.value) == RAP_QUOTA_DETAIL
        assert elapsed < 0.5, elapsed
        # Each state worker retries at 0, .05, .15, .35 s under this backoff,
        # so a sub-0.5 s call permits at most four rejected attempts per worker.
        # Bound the retry storm without depending on exact thread scheduling.
        assert runtime.attempts["left"] <= 4, runtime.attempts
        assert runtime.attempts["right"] <= 4, runtime.attempts
        assert runtime.rejected <= 8, runtime.rejected
        assert service.stats["quota_exhausted"] >= 1

        # GetState can return after the first source fails; wait for both state
        # failures to be recorded instead of assuming thread scheduling order.
        def quota_recorded():
            status = [item for item in service.store.status()
                      if item["instance"] in ("left", "right")]
            return len(status) == 2 and all(
                item["error_code"] == RAP_QUOTA_CODE for item in status)

        assert _wait(quota_recorded), service.store.status()

        # A fresh accepted state sample is the only recovery signal. Release
        # the external streams; recovered workers may hold continuous slots, so
        # do not assert a transient runtime.active value. The store errors
        # clearing proves both same-epoch sources reconverged.
        external.close()
        external = None

        def recovered():
            status = [item for item in service.store.status()
                      if item["instance"] in ("left", "right")]
            return bool(status) and all(not item["error"] for item in status)

        assert _wait(recovered, timeout=3), service.store.status()
        state = transport.GetState(timeout=1.5)
        assert state.left.gripper == pytest.approx(0.25)
        assert state.right.gripper == pytest.approx(0.25)
        assert all(not item["error_code"] for item in service.store.status())
    finally:
        if transport is not None:
            transport.close()
        if channel is not None:
            channel.close()
        if external is not None:
            external.close()
        server.close()
        upstream.stop(0).wait()


def test_non_quota_resource_exhaustion_keeps_generic_source_failure():
    store = Store()
    key = SourceKey("robot", "left", "state")
    epoch = store.begin(key)
    store.fail(key, epoch, "environment reset in progress; resubscribe after reset")
    with pytest.raises(ObservationError) as error:
        store.snapshot([key], timeout_s=0.2)
    assert error.value.code == "source_unavailable"
    assert "at most eight data streams" not in str(error.value)


@pytest.mark.parametrize('detail', ['at most eight data streams', 'at most sixteen Read streams'])
def test_media_discovery_quota_is_attributed_to_rap_not_whep_startup(detail):
    """A quota-blocked rgb_stream discovery must not become a WHEP error."""
    class QuotaRpc(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.RESOURCE_EXHAUSTED

        def details(self):
            return detail

    class FakeState:
        def __init__(self):
            self.capabilities = []

        def Read(self, request, timeout=None):
            self.capabilities.append(request.targets[0].capability)
            raise QuotaRpc()

    class FakeDevice:
        def __init__(self):
            self.state = FakeState()

        def describe(self, timeout=3):
            description = pb.Description(protocol_version="2")
            description.capabilities.add(
                instance_id="camera", capability="rgb",
                definition=pb.CapabilityDefinition(kind="observation"))
            description.capabilities.add(
                instance_id="camera", capability="rgb_stream",
                definition=pb.CapabilityDefinition(kind="state"))
            return description

    store = Store()
    key = SourceKey("robot", "camera", "rgb")
    epoch = store.begin(key)
    device = FakeDevice()
    service = Service(allowed=lambda: ["robot"],
                      device_factory=lambda address: device,
                      store=store, quota_backoff_s=(0.05,))
    cap = pb.CapabilityInstance(
        instance_id="camera", capability="rgb",
        definition=pb.CapabilityDefinition(kind="observation"))
    stop = threading.Event()
    thread = threading.Thread(target=service._source,
                              args=(key, epoch, cap, stop), daemon=True)
    thread.start()
    try:
        assert _wait(lambda: any(
            item["error_code"] == RAP_QUOTA_CODE for item in store.status()))
        assert service.stats["fallbacks"] == 0, service.stats
        assert service.stats["fallback_reason"] != "whep_startup_error"
        # Discovery was quota-rejected, then the RAP loop attributed the same
        # quota failure to the actual rgb source.
        assert device.state.capabilities[0] == "rgb_stream"
        assert "rgb" in device.state.capabilities[1:]
    finally:
        stop.set()
        thread.join(1)
        service.stop_event.set()


def test_quota_error_clears_on_device_switch():
    store = Store()
    old = SourceKey("old-robot", "left", "state")
    old_epoch = store.begin(old)
    store.fail(old, old_epoch, RAP_QUOTA_DETAIL,
               code=RAP_QUOTA_CODE, detail=RAP_QUOTA_DETAIL)
    with pytest.raises(ObservationError) as error:
        store.snapshot([old], timeout_s=0.2)
    assert error.value.code == RAP_QUOTA_CODE

    # A platform device switch retires the old connection; the new device's
    # sources must not inherit its error banner or epoch.
    store.remove_connection("old-robot")
    assert store.status() == []
    new = SourceKey("new-robot", "left", "state")
    new_epoch = store.begin(new)
    store.publish(new, new_epoch, b"fresh", timestamp_ns=time.time_ns(),
                  clock_id="device", timestamp_source="header")
    selected = store.snapshot([new], timeout_s=0.2)
    assert selected[0].source == new
    assert store.status()[0]["error"] == ""
    assert store.status()[0]["error_code"] == ""


def test_quota_failure_does_not_return_pre_failure_sample_as_fresh():
    store = Store()
    key = SourceKey("robot", "left", "state")
    epoch = store.begin(key)
    old = store.publish(key, epoch, b"old", timestamp_ns=time.time_ns(),
                        clock_id="device", timestamp_source="header")
    store.fail(key, epoch, RAP_QUOTA_DETAIL,
               code=RAP_QUOTA_CODE, detail=RAP_QUOTA_DETAIL)

    with pytest.raises(ObservationError) as error:
        store.snapshot([key], timeout_s=0.2)
    assert error.value.code == RAP_QUOTA_CODE
    assert error.value.args[0] == RAP_QUOTA_DETAIL

    fresh = store.publish(key, epoch, b"new", timestamp_ns=time.time_ns(),
                          clock_id="device", timestamp_source="header")
    selected = store.snapshot([key], timeout_s=0.2)
    assert selected[0] is fresh and selected[0].identity != old.identity
    assert all(not item["error_code"] for item in store.status())


@pytest.mark.parametrize('detail,reason,expected', [
    ('at most sixteen Read streams', None, True),
    ('data Read subscription capacity exceeded (32)', None, True),
    ('shared read source capacity exceeded', None, True),
    ('read buffer byte budget exceeded', None, True),
    ('opaque server message', 'read_source_limit', True),
    ('data Read subscription capacity exceeded (32)', 'environment_reset', False),
    ('environment reset in progress; resubscribe after reset', None, False),
    ('read snapshot exceeds transport message limit', 'read_frame_too_large', False),
])
def test_machine_reason_and_older_server_quota_messages(detail, reason, expected):
    from observations.service import _is_quota_rejection

    class Rejected(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.RESOURCE_EXHAUSTED

        def details(self):
            return detail

        def trailing_metadata(self):
            return [('rap-error-reason', reason)] if reason else None

    assert _is_quota_rejection(Rejected()) is expected

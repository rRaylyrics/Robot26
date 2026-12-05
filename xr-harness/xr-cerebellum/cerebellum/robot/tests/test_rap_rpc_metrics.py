from concurrent.futures import ThreadPoolExecutor
import threading

import grpc
import pytest

from cerebellum_robot import rap_rpc_metrics as metrics
from cerebellum_robot.rap_connection import Connection
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def test_native_rpc_metrics_preserve_streams_and_distinguish_errors(monkeypatch):
    registry = metrics._Registry()
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    failed = threading.Event()
    record_failure = registry.finished

    def on_failure(peer, method, status, *, stream=False):
        record_failure(peer, method, status, stream=stream)
        if status == grpc.StatusCode.UNAVAILABLE:
            failed.set()

    monkeypatch.setattr(registry, "finished", on_failure)

    class Endpoint(rpc.RAPServicer):
        def Describe(self, request, context):
            return pb.Description(protocol_version="3", runtime_id="metrics-test")

        def Read(self, request, context):
            yield pb.DataFrame(sequence=1)
            if request.mode == pb.CONTINUOUS:
                context.abort(grpc.StatusCode.UNAVAILABLE, "test failure")
            yield pb.DataFrame(sequence=2)

        def Write(self, requests, context):
            for request in requests:
                yield pb.WriteEvent(type="accepted")

    with ThreadPoolExecutor() as workers:
        server = grpc.server(workers)
        rpc.add_RAPServicer_to_server(Endpoint(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            address = f"127.0.0.1:{port}"
            with grpc.insecure_channel(address) as channel:
                connection = Connection(channel, metrics_peer=address)
                from cerebellum_robot.rap_protocol import rap_pb2 as legacy
                assert connection.state.Describe(legacy.DescribeRequest()).runtime_id == "metrics-test"
                call = connection.state.GetStatus(legacy.StatusRequest(), summary=True)
                assert next(call).WhichOneof("result") == "runtime"
                read = connection.stub.Read(pb.ReadRequest(), timeout=2)
                assert [frame.sequence for frame in read] == [1, 2]
                broken = connection.stub.Read(pb.ReadRequest(mode=pb.CONTINUOUS), timeout=2)
                assert next(broken).sequence == 1
                with pytest.raises(grpc.RpcError, match="test failure"):
                    next(broken)
                assert failed.wait(2)
                request = pb.WriteInput(request_id="write-metrics-test")
                write = connection.stub.Write(iter([request]), timeout=2)
                assert [event.type for event in write] == ["accepted"]
                snapshot = registry.snapshot(address)
                assert snapshot["Describe"]["count"] == 1
                assert snapshot["RuntimeStatus"]["count"] == 1
                assert snapshot["Read"]["count"] == 2
                assert snapshot["Read"]["errors"] == 1
                assert snapshot["Read"]["latency_samples"] == 2
                assert snapshot["Write"]["count"] == 1
                assert snapshot["Write"]["p99_ms"] is not None
                assert registry.snapshot("other")["Read"]["count"] == 0
                received = (
                    2 * pb.Description(protocol_version="3", runtime_id="metrics-test").ByteSize()
                    + 2 * pb.DataFrame(sequence=1).ByteSize()
                    + pb.DataFrame(sequence=2).ByteSize() + pb.WriteEvent(type="accepted").ByteSize()
                )
                sent = (pb.DescribeRequest(profile="rap://platform/runtime-status-summary").ByteSize()
                        + pb.ReadRequest(mode=pb.CONTINUOUS).ByteSize() + request.ByteSize())
                assert registry.traffic_snapshot(address) == {
                    "rx_bps": round(received / metrics.TRAFFIC_WINDOW_S, 1),
                    "tx_bps": round(sent / metrics.TRAFFIC_WINDOW_S, 1),
                }
                assert registry.traffic_snapshot("other") == {"rx_bps": 0, "tx_bps": 0}
        finally:
            server.stop(0).wait()


def test_rolling_window_expires_calls_latencies_and_errors(monkeypatch):
    registry = metrics._Registry()
    t = 1000.0
    monkeypatch.setattr(metrics, "monotonic", lambda: t)

    registry.opened("peer", "Read", stream=True)
    registry.responded("peer", "Read", t - .05)
    registry.finished("peer", "Read", grpc.StatusCode.CANCELLED)
    registry.finished("peer", "Read", grpc.StatusCode.DEADLINE_EXCEEDED)
    assert registry.snapshot("peer")["Read"] == {
        "count": 1, "errors": 1, "active_streams": 1, "latency_samples": 1, "avg_ms": 50.0, "p99_ms": 50.0,
    }
    t += metrics.WINDOW_S
    assert registry.snapshot("peer")["Read"] == {
        "count": 0, "errors": 0, "active_streams": 1, "latency_samples": 0, "avg_ms": None, "p99_ms": None,
    }

    registry.finished("peer", "Read", grpc.StatusCode.CANCELLED, stream=True)
    assert registry.snapshot("peer")["Read"]["active_streams"] == 0


def test_payload_rates_use_their_own_window_and_peer(monkeypatch):
    registry = metrics._Registry()
    now = 1000
    monkeypatch.setattr(metrics, "monotonic", lambda: now)
    registry.opened("peer", "Read")
    registry.record_payload("peer", rx_bytes=600)
    registry.record_payload("other", rx_bytes=900)
    now += 1
    registry.record_payload("peer", tx_bytes=60)
    assert registry.traffic_snapshot("peer") == {"rx_bps": 100, "tx_bps": 10}
    assert registry.traffic_snapshot("other") == {"rx_bps": 150, "tx_bps": 0}
    now += metrics.TRAFFIC_WINDOW_S - 1
    assert registry.traffic_snapshot("peer") == {"rx_bps": 0, "tx_bps": 10}
    assert registry.snapshot("peer")["Read"]["count"] == 1

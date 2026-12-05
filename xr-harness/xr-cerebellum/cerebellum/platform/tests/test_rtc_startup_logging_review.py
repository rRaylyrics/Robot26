"""Startup attribution must not put a potentially blocking logger before ACKs."""
from types import SimpleNamespace
from cerebellum_robot.rap_protocol import rap_pb2 as pb
import execution.gateway as module


def test_diagnostic_sink_is_deferred_until_after_terminal_release(monkeypatch):
    writes = []
    monkeypatch.setattr(module, '_log_rtc_start', lambda **fields: writes.append(fields))
    class Call:
        def __iter__(self):
            for kind, status in [('accepted', 'running'), ('completed', 'succeeded')]:
                yield pb.ActionEvent(type=kind, action=pb.ActionStatus(request_id='request', status=status))
        def cancel(self): pass
    connection = SimpleNamespace(idle=lambda _: None,
        motion=SimpleNamespace(ExecuteAction=lambda _: Call()), close=lambda: None)
    gateway = module.Gateway(lambda: ['robot'], connect=lambda _: connection)
    request = pb.ActionInput(request_id='request', sequence=1, chunk=pb.ActionChunk(stream_id='stream'))
    stream = gateway.execute('robot', 'owner', [request])
    try:
        assert next(stream).type == 'accepted'
        assert writes == [], 'logging must not delay forwarding the first ACK'
        assert next(stream).type == 'completed'
        assert writes == [], 'terminal proof must also be forwarded before diagnostics'
        assert list(stream) == []
        assert len(writes) == 1
    finally:
        stream.close()
        gateway.close()

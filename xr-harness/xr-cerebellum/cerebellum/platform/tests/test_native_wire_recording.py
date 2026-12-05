"""Native-wire envelope parsing with real SDK 84f serialization."""
import sys
from pathlib import Path

from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import action_recording  # noqa: E402
from cerebellum_robot import rap_connection  # noqa: E402
from cerebellum_robot.rap_protocol import rap_pb2 as pb  # noqa: E402
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3  # noqa: E402


def _capability():
    return v3.CapabilityInstance(instance_id="arm", capability="pick",
        binding_digest="b", definition=v3.CapabilityDefinition(
            profile="rap://profiles/pick",
            semantics=ParseDict({"dense_rtc": {
                "version": 1, "prefix_unit": "control_ticks",
                "load_ack": "chunk_loaded"}}, Struct())),
        contract=v3.ContractRef(uri="rap://contracts/pick@1", digest="d"),
        identity=v3.Identity(scope="robot", local_id="arm-1"))


class _State:
    def Describe(self, request, **kwargs):
        return None


class _Stub:
    def __init__(self, events):
        self.events = events

    def Write(self, inputs, **kwargs):
        list(inputs)
        return iter(self.events)


class _Connection:
    version = "3"

    def __init__(self, events):
        self.pb = v3
        self.capabilities = {("arm", "pick"): _capability()}
        self.description = v3.Description(protocol_version="3",
                                          runtime_id="runtime-1")
        self.state = _State()
        self.stub = _Stub(events)

    def negotiate(self, timeout=5):
        return None

    def target(self, device, capability, values):
        return v3.WriteTarget(instance_id=device, capability=capability,
                              values=ParseDict(values, Struct()))


def _request(sequence=1, stream="stream-1"):
    value = pb.ActionInput(request_id="req-1", sequence=sequence,
                           input_timeout_ms=500,
        targets=[pb.ActionTarget(instance_id="arm", capability="pick",
                                 action=ParseDict({"x": 1}, Struct()))])
    value.chunk.stream_id = stream
    value.chunk.origin_published_steps = 0
    value.chunk.prefix_steps = 1
    value.chunk.control_dt_s = 0.02
    value.chunk.interpolation = 1
    return value


def _mapped(events, requests):
    connection = _Connection(events)
    return list(rap_connection.Motion(connection).ExecuteAction(
        iter(requests), timeout=1))


def _progress_with_roles():
    event = v3.WriteEvent(type="progress")
    op = event.operation
    op.operation_id = "op-1"
    op.request_id = "req-1"
    op.status = "running"
    op.accepted_sequence = 2
    op.executing_sequence = 1
    op.executed_sequence = 1
    op.published_steps = 1
    op.result.update({"command_clock_id": "cmd-clock",
                      "first_command_unix_ms": 1000,
                      "last_command_unix_ms": 1200})
    return event


def test_accepted_new_chunk_is_not_executing_old_chunk():
    wire = _mapped([_progress_with_roles()],
                   [_request(1, "stream-1"), _request(2, "stream-2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 5000, sink=lambda r: None)
    event = buf._compact_event("ep", "event", wire)
    buf.observe("ep", "event", wire)
    assert event["native_clock_id"] == "cmd-clock"
    assert event["native_executing"]["stream_id"] == "stream-1"
    assert event["native_accepted"]["stream_id"] == "stream-2"
    assert event["steps"] == 1
    assert event["native_first_command_ms"] == 1000
    buf.drain_events()
    assert buf.report()["native_wire_evidence"][0]["raw_event_b64"]

    frame = action_recording.BufferedFrame(
        "f-uncertain", 2100, 1100, "cmd-clock", {}, 1)
    assert buf.add_frame(frame) is False
    report = buf.note_transport_loss(
        "req-1", receipt_ms=5000, source_start_ms=1000,
        source_end_ms=1200, clock_id="cmd-clock")
    assert report["uncertain_committed_frames"] == 1
    assert report["uncertain_committed_source_ranges"] == [[1100, 1101]]


def test_accepted_only_and_missing_presence_are_unknown_not_zero():
    event = v3.WriteEvent(type="progress")
    event.operation.request_id = "req-1"
    event.operation.accepted_sequence = 2
    event.operation.executing_sequence = 0
    wire = _mapped([event], [_request(1, "stream-1"),
                              _request(2, "stream-2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 5000, sink=lambda r: None)
    compact = buf._compact_event("ep", "event", wire)
    assert compact["native_accepted_only"] is True
    assert compact["steps"] is None
    assert compact["executed_steps"] is None
    # No execution evidence: an added frame stays buffered.
    buf.add_frame(action_recording.BufferedFrame(
        "f-1", 2000, 2000, "", {}, 1))
    buf.drain()
    assert buf.report()["stats"]["committed_frames"] == 0


def test_native_chunk_window_source_bounds_commit_confirmed():
    event = v3.WriteEvent(type="chunk_window")
    op = event.operation
    op.request_id = "req-1"
    op.accepted_sequence = 1
    op.executing_sequence = 1
    op.result.update({"command_time_source": "cmd-clock",
                      "first_command_unix_ms": 1000,
                      "last_command_unix_ms": 1200})
    wire = _mapped([event], [_request(1, "stream-1")])[0]
    rows = []
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 5000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0)
    buf.add_frame(action_recording.BufferedFrame(
        "f-1", 2000, 1100, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wire)
    buf.drain()
    assert len(rows) == 1
    assert rows[0]["confirmed"] is True
    assert rows[0]["match"] == "source_clock_same"


def _ledger_event(kind, status, *, second_comparable=True):
    event = v3.WriteEvent(type=kind)
    op = event.operation
    op.operation_id = "op-ledger"
    op.request_id = "req-1"
    op.status = status
    op.accepted_sequence = 2
    op.executing_sequence = 2
    op.result.update({
        "first_command_unix_ms": 1000,
        "last_command_unix_ms": 5200,
        "command_clock_id": "cmd-clock",
        "ack_ledger": {
            "chunks_total": 2,
            "chunks_retained": 2,
            "chunks_dropped": 0,
            "chunks_truncated": False,
            "chunk_sequence_gap": False,
            "unknown": False,
            "incomplete": status != "succeeded",
            "complete": status == "succeeded",
            "chunks": [
                {"sequence": 1, "chunk_id": "c1",
                 "first_command_unix_ms": 1000,
                 "last_command_unix_ms": 1200,
                 "command_clock_id": "cmd-clock",
                 "confirmed_executed_steps": 10,
                 "window_comparable": True},
                {"sequence": 2, "chunk_id": "c2",
                 "first_command_unix_ms": 5000,
                 "last_command_unix_ms": 5200,
                 "command_clock_id": "cmd-clock",
                 "confirmed_executed_steps": 10,
                 "window_comparable": second_comparable},
            ],
        },
    })
    return event


def test_terminal_ledger_commits_separate_chunk_windows_not_whole_gap():
    rows = []
    wire = _mapped([_ledger_event("completed", "succeeded")],
                   [_request(1, "s1"), _request(2, "s2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 6000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0, max_frames=10)
    for index, (source, clock) in enumerate((
            (1100, "cmd-clock"), (3000, "cmd-clock"), (5100, "cmd-clock"))):
        buf.add_frame(action_recording.BufferedFrame(
            f"f-{index}", 6000 + index, source, clock, {}, 1))
    buf.observe("ep", "event", wire)
    buf.drain()
    assert [row["frame_id"] for row in rows] == ["f-0", "f-2"]
    assert all(row["confirmed"] for row in rows)
    report = buf.close(ended_ms=6000)
    assert report["stats"]["ledger_window_duplicates"] == 0
    # A repeated terminal/ledger event cannot duplicate committed windows.
    assert report["stats"]["ledger_chunks"] == 2


def test_failed_ledger_commits_uncertain_and_unknown_chunk_is_degraded():
    rows = []
    wire = _mapped([_ledger_event("failed", "failed",
                                  second_comparable=False)],
                   [_request(1, "s1"), _request(2, "s2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 6000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0, max_frames=10)
    buf.add_frame(action_recording.BufferedFrame(
        "f-0", 6000, 1100, "cmd-clock", {}, 1))
    buf.add_frame(action_recording.BufferedFrame(
        "f-1", 6001, 5100, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wire)
    buf.drain()
    assert [row["frame_id"] for row in rows] == ["f-0"]
    assert rows[0]["uncertain"] is True
    report = buf.close(ended_ms=6000)
    assert report["stats"]["ledger_unknown_chunks"] >= 1
    assert report["truncated"] is True


def test_chunk_window_ledger_with_wholeop_span_does_not_fill_thinking_gap():
    rows = []
    wire = _mapped([_ledger_event("chunk_window", "succeeded")],
                   [_request(1, "s1"), _request(2, "s2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 6000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0, max_frames=10)
    for index, source in enumerate((1100, 3000, 5100)):
        buf.add_frame(action_recording.BufferedFrame(
            f"g-{index}", 6000 + index, source, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wire)
    buf.drain()
    assert [row["frame_id"] for row in rows] == ["g-0", "g-2"]
    assert all(row["confirmed"] for row in rows)


def test_repeated_ledger_delivery_deduplicates_windows():
    rows = []
    wire = _mapped([_ledger_event("completed", "succeeded")],
                   [_request(1, "s1"), _request(2, "s2")])[0]
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 6000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0, max_frames=10)
    for index, source in enumerate((1100, 5100)):
        buf.add_frame(action_recording.BufferedFrame(
            f"d-{index}", 6000 + index, source, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wire)
    buf.observe("ep", "event", wire)
    buf.drain()
    assert [row["frame_id"] for row in rows] == ["d-0", "d-1"]
    assert buf.report()["stats"]["ledger_window_duplicates"] >= 2


def test_executed_sequence_is_not_confirmed_control_steps():
    def event(sequence, executed):
        value = v3.WriteEvent(type="progress")
        value.operation.request_id = "req-1"
        value.operation.accepted_sequence = sequence
        value.operation.executing_sequence = sequence
        value.operation.executed_sequence = executed
        return value
    wires = _mapped([event(1, 7), event(2, 8)],
                    [_request(1, "s1"), _request(2, "s2")])
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 5000, sink=lambda r: None)
    first = buf._compact_event("ep", "event", wires[0])
    second = buf._compact_event("ep", "event", wires[1])
    assert first["native_executed_sequence"] == 7
    assert second["native_executed_sequence"] == 8
    assert first["steps"] is None and second["steps"] is None
    assert first["executed_steps"] is None
    assert second["executed_steps"] is None
    buf.add_frame(action_recording.BufferedFrame(
        "es-1", 2000, 2000, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wires[0])
    buf.observe("ep", "event", wires[1])
    buf.drain()
    assert buf.report()["stats"]["committed_frames"] == 0


def test_legacy_ledger_chunk_count_without_coverage_flags_is_unknown():
    event = v3.WriteEvent(type="completed")
    event.operation.request_id = "req-1"
    event.operation.status = "succeeded"
    event.operation.accepted_sequence = 1
    event.operation.executing_sequence = 1
    event.operation.result.update({
        "ack_ledger": {
            "chunk_count": 1,
            "chunks": [{"sequence": 1, "chunk_id": "legacy-1",
                        "first_command_unix_ms": 1000,
                        "last_command_unix_ms": 1000,
                        "command_clock_id": "cmd-clock",
                        "confirmed_executed_steps": 1,
                        "window_comparable": True}],
        }})
    wire = _mapped([event], [_request(1, "s1")])[0]
    parsed = action_recording._parse_native_wire(wire)
    assert parsed["native_ledger_coverage"]["chunk_count"] == 1
    assert parsed["native_ledger_coverage"]["coverage_declared"] is False
    rows = []
    buf = action_recording.ActionWindowBuffer(
        enabled=True, now_ms=lambda: 5000, sink=rows.append,
        pre_roll_ms=0, post_roll_ms=0)
    buf.add_frame(action_recording.BufferedFrame(
        "l-1", 2000, 1000, "cmd-clock", {}, 1))
    buf.observe("ep", "event", wire)
    buf.drain()
    assert len(rows) == 1
    assert buf.report()["stats"]["ledger_coverage_unknown"] == 1


def test_unknown_version_and_bad_base64_do_not_crash_or_confirm():
    unknown = pb.ActionEvent(type="progress", native_wire=ParseDict({
        "version": "rap.native_wire/2", "source": "rap.v3.WriteEvent"}, Struct()))
    bad = pb.ActionEvent(type="progress", native_wire=ParseDict({
        "version": "rap.native_wire/1", "source": "rap.v3.WriteEvent",
        "correlation": {"state": "exact", "roles": {
            "executing": {"sequence": "1", "state": "exact",
                          "input": {"input": {"request_id": "req-1"}}}}},
        "raw": {"event_b64": "not-base64"}}, Struct()))
    for wire in (unknown, bad):
        rows = []
        buf = action_recording.ActionWindowBuffer(
            enabled=True, now_ms=lambda: 5000, sink=rows.append)
        buf.observe("ep", "event", wire)
        buf.add_frame(action_recording.BufferedFrame(
            "f-1", 2000, 1000, "cmd-clock", {}, 1))
        buf.drain()
        assert rows == []
        report = buf.close(ended_ms=5000)
        assert report["state"] != "committed"
        assert report["stats"]["native_wire_invalid"] >= 1


def test_successful_finite_native_command_window_records_without_rtc_progress():
    event = v3.WriteEvent(type='completed')
    event.operation.request_id = 'req-1';event.operation.operation_id = 'finite-1'
    event.operation.status = 'succeeded';event.operation.accepted_sequence = 1;event.operation.executed_sequence = 1
    event.operation.result.update({'executed_steps': 47, 'command_clock_id': 'native-clock',
        'first_command_unix_ms': 1000, 'last_command_unix_ms': 2000})
    request = _request();request.ClearField('chunk')
    wire = _mapped([event], [request])[0]
    rows = []
    buf = action_recording.ActionWindowBuffer(enabled=True, now_ms=lambda: 5000,
        sink=rows.append, pre_roll_ms=0,post_roll_ms=0)
    buf.add_frame(action_recording.BufferedFrame('finite-frame', 3000, 1500, 'native-clock', {}, 1))
    buf.observe('ep','event',wire);buf.drain()
    assert len(rows)==1 and rows[0]['confirmed'] and rows[0]['match']=='source_clock_same'
    buf.observe('ep','event',wire);buf.drain()
    assert len(rows)==1

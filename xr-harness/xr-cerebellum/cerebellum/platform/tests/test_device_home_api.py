"""Explicit /joint_zero machine target must not touch the selected Desktop."""
from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace
from unittest import mock

import server
from client import runtime
from domains import rap
from routes.run_control_mixin import RunControlMixin
from cerebellum_robot.rap_protocol import rap_pb2 as pb


G_ID = "x2real-artixon-g-native"


def _row(side: str) -> dict:
    return {
        "instance_id": side,
        "capability": "return_home",
        "verification": "untested",
        "definition": {
            "profile": f"rap://example/official/{side}/return_home/v1",
            "kind": "action",
            "summary": "home",
            "semantics": {
                "home_source": "measured initial joint snapshot of this episode",
                "gripper": "held",
            },
            "input": {
                "type": "object",
                "additionalProperties": False,
                "required": ["duration_s"],
                "properties": {"duration_s": {
                    "type": "number", "exclusiveMinimum": 0.0,
                    "maximum": 10.0}},
            },
            "output": {},
        },
    }


PUBLIC = {
    "protocol_version": "3",
    "runtime_id": "runtime-home",
    "capabilities": [_row("left"), _row("right")],
}
G_PROFILE = {
    "id": G_ID,
    "joint_zero_available": True,
    "descriptor": {"interfaces": [], "rap_capabilities": PUBLIC["capabilities"]},
}
DESKTOP = {
    "id": "desktop",
    "joint_zero_available": True,
    "descriptor": {"interfaces": ["ReturnHome"], "rap_capabilities": []},
}


class FakeTransport:
    calls: list[list[dict]] = []
    fail_first_unknown = False
    block_next = False
    entered = threading.Event()
    release = threading.Event()

    def __init__(self, *args, **kwargs):
        pass

    def execute(self, targets, request_id=None, timeout=None, preempt_check=None):
        FakeTransport.calls.append([dict(target) for target in targets])
        if FakeTransport.fail_first_unknown and len(FakeTransport.calls) == 1:
            raise RuntimeError("stream dropped after possible dispatch")
        if FakeTransport.block_next and len(FakeTransport.calls) == 1:
            FakeTransport.entered.set()
            assert FakeTransport.release.wait(2.0)
        side = targets[0]["instance_id"]
        return pb.ActionStatus(
            request_id=request_id, status="succeeded",
            action_id=f"act-{side}"), 1.0, ""


@contextlib.contextmanager
def _setup(probe=None):
    FakeTransport.calls = []
    FakeTransport.fail_first_unknown = False
    FakeTransport.block_next = False
    FakeTransport.entered = threading.Event()
    FakeTransport.release = threading.Event()
    connections = {
        "desktop": {"id": "desktop", "motion_addr": "desktop:1"},
        G_ID: {"id": G_ID, "motion_addr": "g:1"},
        "nohome": {"id": "nohome", "motion_addr": "nohome:1"},
    }

    def resolve(connection):
        if connection["id"] == "nohome":
            return {"id": "nohome", "joint_zero_available": False,
                    "descriptor": {"interfaces": [], "rap_capabilities": []}}
        return G_PROFILE

    registry = SimpleNamespace(connections=connections,
                               probe=probe or resolve)
    with mock.patch.object(server, "SYSTEM0_REGISTRY", registry), \
         mock.patch.object(server, "SYSTEM0_BY_ID", {"desktop": DESKTOP}), \
         mock.patch.object(server, "_system0_selected_id", return_value="desktop"), \
         mock.patch.object(server, "_system0_capability", return_value=True), \
         mock.patch.object(server, "_settings_snapshot",
                           return_value={"home_duration_s": 2.0}), \
         mock.patch.object(server, "_request_control_refresh", lambda: None), \
         mock.patch.object(server, "_run_lock", threading.Lock()), \
         mock.patch.object(server, "_state_lock", threading.Lock()), \
         mock.patch.object(server, "_active", {}), \
         mock.patch.object(server, "_teleop_state", {}), \
         mock.patch.object(server, "_takeover", {}), \
         mock.patch.object(server, "_command_service", None), \
         mock.patch.object(server, "_home_operation", None), \
         mock.patch.object(server, "_home_operation_info", None), \
         mock.patch.object(server, "_home_last_result", None), \
         mock.patch.object(server, "SYSTEM0_SELECTION_ERROR", ""), \
         mock.patch.object(rap, "_select_runtime",
                           return_value={"id": G_ID, "motion_addr": "g:1"}), \
         mock.patch.object(rap, "_describe_once",
                           return_value=(object(), PUBLIC, "")), \
         mock.patch.object(rap, "_channel",
                           return_value=SimpleNamespace(close=lambda: None)), \
         mock.patch("cerebellum_robot.rap_transport.RapTransport", FakeTransport):
        yield


def _wait_home_done(timeout=5.0):
    deadline = time.time() + timeout
    while server._home_operation is not None and time.time() < deadline:
        time.sleep(0.01)


def test_explicit_g_target_serial_and_duration_preserved_while_desktop_selected():
    with _setup():
        selected_before = dict(server.SYSTEM0_BY_ID)
        payload, code = runtime._joint_zero_payload(
            "start", machine_id=G_ID, duration_s=8)
        assert code == 200 and payload["machine_id"] == G_ID
        _wait_home_done()
        assert server.SYSTEM0_BY_ID == selected_before
        assert [call[0]["instance_id"] for call in FakeTransport.calls] == [
            "left", "right"]
        assert all(call[0]["action"] == {"duration_s": 8.0}
                   for call in FakeTransport.calls)
        query, qcode = runtime._joint_zero_payload("query")
        stop, scode = runtime._joint_zero_payload("stop")
    assert scode == 200
    assert "未发送 Stop" in stop["note"]
    assert qcode == 200
    assert query["machine_id"] == G_ID
    assert query["operation_id"] == payload["operation_id"]
    assert [arm["instance_id"] for arm in query["arms"]] == ["left", "right"]
    assert all(arm["result"]["action_id"] for arm in query["arms"])


def test_unknown_and_no_home_targets_are_rejected_with_zero_write():
    with _setup():
        unknown, code = runtime._joint_zero_payload("start", machine_id="missing")
        assert code == 404 and "unknown" not in unknown["error"].lower()
        nohome, code = runtime._joint_zero_payload("start", machine_id="nohome")
        assert code == 409
        assert FakeTransport.calls == []


def test_explicit_unknown_terminal_does_not_dispatch_next_arm_or_desktop():
    with _setup():
        FakeTransport.fail_first_unknown = True
        payload, code = runtime._joint_zero_payload(
            "start", machine_id=G_ID, duration_s=2)
        assert code == 200
        _wait_home_done()
        query, _ = runtime._joint_zero_payload("query")
    assert len(FakeTransport.calls) == 1
    assert [arm["instance_id"] for arm in query["arms"]] == ["left", "right"]
    assert query["arms"][0]["ok"] is False
    assert query["arms"][1]["skipped"] is True
    assert query["machine_id"] == G_ID


class _Handler(RunControlMixin):
    def __init__(self):
        self.sent = None

    def _send(self, code, payload):
        self.sent = (code, payload)


def test_mixin_rejects_explicit_bad_machine_id_and_duration_types():
    with _setup():
        for bad in ("", "   ", None, 123, []):
            handler = _Handler()
            assert handler._post_run_control(
                "/joint_zero", {"operation": "start", "machine_id": bad}, False)
            assert handler.sent[0] == 400
        for bad in (None, "2", True, {}):
            handler = _Handler()
            assert handler._post_run_control(
                "/joint_zero", {"operation": "start", "machine_id": G_ID,
                                "duration_s": bad}, False)
            assert handler.sent[0] == 400
        handler = _Handler()
        assert handler._post_run_control(
            "/joint_zero", {"operation": "start", "duration_s": 2}, False)
        assert handler.sent[0] == 400
        assert "machine_id" in handler.sent[1]["error"]
        assert FakeTransport.calls == []


def test_query_during_second_operation_hides_previous_arms():
    with _setup():
        first, code = runtime._joint_zero_payload(
            "start", machine_id=G_ID, duration_s=2)
        assert code == 200
        _wait_home_done()
        old = runtime._joint_zero_payload("query")[0]
        assert len(old["arms"]) == 2

        FakeTransport.calls = []
        FakeTransport.block_next = True
        FakeTransport.entered.clear()
        FakeTransport.release.clear()
        second, code = runtime._joint_zero_payload(
            "start", machine_id=G_ID, duration_s=2)
        assert code == 200
        assert FakeTransport.entered.wait(2.0)
        during = runtime._joint_zero_payload("query")[0]
        assert during["operation_id"] == second["operation_id"]
        assert during["operation_id"] != first["operation_id"]
        assert during["machine_id"] == G_ID
        assert during["arms"] == []
        assert during["result"] is None
        FakeTransport.release.set()
        _wait_home_done()
        after = runtime._joint_zero_payload("query")[0]
    assert after["operation_id"] == second["operation_id"]
    assert len(after["arms"]) == 2
    assert all(arm["result"]["action_id"] for arm in after["arms"])


def test_declared_synchronous_home_uses_one_write_for_both_arms():
    import copy
    caps = copy.deepcopy(PUBLIC['capabilities'])
    for cap in caps:
        cap['definition']['semantics'].update(synchronous_targets=True,
            target_groups=[['left','right']])
    profile = {**G_PROFILE, 'descriptor': {'interfaces': [], 'rap_capabilities': caps}}
    with _setup(probe=lambda connection: profile):
        reply, status = runtime._joint_zero_payload('start', machine_id=G_ID, duration_s=2)
        assert status == 200
        _wait_home_done()
        result = runtime._joint_zero_payload('query')[0]
        assert len(FakeTransport.calls) == 1
        assert {t['instance_id'] for t in FakeTransport.calls[0]} == {'left','right'}
        assert all(t['action'] == {'duration_s': 2.0} for t in FakeTransport.calls[0])
        assert all(a['ok'] for a in result['arms'])
        assert len({a['result']['action_id'] for a in result['arms']}) == 1


def test_synchronous_home_failure_reports_one_error_for_the_batch():
    rows = PUBLIC['capabilities']
    failure = {'ok': False, 'error': 'ReturnHome arrival could not be confirmed'}
    with _setup(), mock.patch.object(rap, 'control_rap_operation', return_value=(failure, 422)):
        result = runtime._declared_home_serial('batch-error', G_ID, rows, _groups=[rows])

    assert result['failed_arms'] == ['left', 'right']
    assert result['error'] == f"left, right: {failure['error']}"


def test_one_member_missing_sync_declaration_keeps_independent_home():
    import copy
    caps = copy.deepcopy(PUBLIC['capabilities'])
    caps[0]['definition']['semantics'].update(synchronous_targets=True,
        target_groups=[['left','right']])
    with _setup():
        result = runtime._declared_home('incomplete-group',G_ID,caps,duration_override=2)
        assert result['ok']
        assert len(FakeTransport.calls) == 2



def test_required_home_group_includes_every_declared_body_part_in_one_write():
    import copy
    caps = [_row(name) for name in ['arm1','arm2','head1','leg1']]
    for cap in caps:
        cap['definition']['semantics']['required_instances'] = ['arm1','arm2','head1','leg1']
    with _setup(), mock.patch.object(rap, '_describe_once',
            return_value=(object(), {**PUBLIC, 'capabilities': caps}, '')):
        result = runtime._declared_home('body-home',G_ID,caps,duration_override=2)
        assert result['ok']
        assert len(FakeTransport.calls) == 1
        assert {t['instance_id'] for t in FakeTransport.calls[0]} == {'arm1','arm2','head1','leg1'}
        assert all(a['ok'] for a in result['arms'])



def test_home_requests_closed_grippers_only_when_declared_by_the_native_schema():
    import copy
    caps=copy.deepcopy(PUBLIC['capabilities'])
    for cap in caps:
        cap['definition']['semantics'].update(synchronous_targets=True,target_groups=[['left','right']],
            gripper_position_convention='normalized_opening_0_closed_1_open')
        cap['definition']['input']['properties']['gripper_position']={'type':'number','minimum':0,'maximum':1}
    with _setup(), mock.patch.object(rap,'_describe_once',return_value=(object(),{**PUBLIC,'capabilities':caps},'')):
        result=runtime._declared_home('close-grippers',G_ID,caps,duration_override=2)
        assert result['ok']
        assert len(FakeTransport.calls)==1
        assert all(t['action']=={'duration_s':2.,'gripper_position':0.} for t in FakeTransport.calls[0])



def test_home_does_not_guess_gripper_direction_from_numeric_range():
    import copy
    caps=copy.deepcopy(PUBLIC['capabilities'])
    for cap in caps:cap['definition']['input']['properties']['gripper_position']={'type':'number','minimum':0,'maximum':1}
    with _setup(), mock.patch.object(rap,'_describe_once',return_value=(object(),{**PUBLIC,'capabilities':caps},'')):
        result=runtime._declared_home('unknown-gripper',G_ID,caps,duration_override=2)
        assert result['ok']
        assert all('gripper_position' not in t['action'] for call in FakeTransport.calls for t in call)

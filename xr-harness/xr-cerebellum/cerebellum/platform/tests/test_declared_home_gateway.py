"""Declared per-arm home must pass its own homing gate, not a shortcut.

The only fakes are the SDK/transport boundary (fake RapTransport), Describe and
the selected runtime connection.  The real rap domain, single-owner direct slot,
schema validation and gateway result shaping stay in the path.
"""
from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import server
from domains import action_ops, rap
from client import runtime
from cerebellum_robot.rap_protocol import rap_pb2 as pb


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
                "gripper": "held; the gripper is not part of return_home",
            },
            "input": {
                "type": "object",
                "additionalProperties": False,
                "required": ["duration_s"],
                "properties": {"duration_s": {"type": "number", "exclusiveMinimum": 0.0}},
            },
            "output": {},
        },
    }


PUBLIC = {
    "protocol_version": "3",
    "runtime_id": "runtime-home",
    "capabilities": [_row("left"), _row("right")],
}
PROFILE = {
    "id": "x2",
    "descriptor": {
        "interfaces": [],
        "rap_capabilities": PUBLIC["capabilities"],
    },
}


class FakeTransport:
    calls: list[list[dict]] = []
    fail_first_unknown = False
    first_status = "succeeded"

    def __init__(self, *args, **kwargs):
        pass

    def execute(self, targets, request_id=None, timeout=None, preempt_check=None):
        FakeTransport.calls.append([dict(target) for target in targets])
        if FakeTransport.fail_first_unknown and len(FakeTransport.calls) == 1:
            raise RuntimeError("stream dropped after possible dispatch")
        side = targets[0]["instance_id"]
        status = (FakeTransport.first_status
                  if len(FakeTransport.calls) == 1 else "succeeded")
        return pb.ActionStatus(
            request_id=request_id, status=status,
            action_id=f"act-{side}"), 1.0, ""


@contextlib.contextmanager
def _setup(*, home_operation=None, lock=None):
    FakeTransport.calls = []
    FakeTransport.fail_first_unknown = False
    FakeTransport.first_status = "succeeded"
    run_lock = lock or threading.RLock()
    with mock.patch.object(server, "SYSTEM0_BY_ID", {"x2": PROFILE}), \
         mock.patch.object(server, "_system0", {'system0': 'settings-anchor', 'slave': {'system0': 'x2'}}), \
         mock.patch.object(server, "_system0_selected_id", return_value="x2"), \
         mock.patch.object(server, "_system0_capability", return_value=True), \
         mock.patch.object(server, "_settings_snapshot",
                           return_value={"home_duration_s": 2.0}), \
         mock.patch.object(server, "_request_control_refresh", lambda: None), \
         mock.patch.object(server, "_run_lock", run_lock), \
         mock.patch.object(server, "_state_lock", threading.RLock()), \
         mock.patch.object(server, "_active", {}), \
         mock.patch.object(server, "_teleop_state", {}), \
         mock.patch.object(server, "_takeover", {}), \
         mock.patch.object(server, "_command_service", None), \
         mock.patch.object(server, "_home_operation", home_operation), \
         mock.patch.object(server, "SYSTEM0_SELECTION_ERROR", ""), \
         mock.patch.object(rap, "_select_runtime",
                           return_value={"id": "x2", "motion_addr": "fake:1"}), \
         mock.patch.object(rap, "_describe_once",
                           return_value=(object(), PUBLIC, "")), \
         mock.patch.object(rap, "_channel",
                           return_value=SimpleNamespace(close=lambda: None)), \
         mock.patch("cerebellum_robot.rap_transport.RapTransport", FakeTransport):
        yield run_lock


def _wait_home_done(timeout=5.0):
    deadline = time.time() + timeout
    while server._home_operation is not None and time.time() < deadline:
        time.sleep(0.01)


def test_auto_home_sets_live_owner_and_dispatches_two_real_gateway_calls(capsys):
    with _setup():
        assert runtime._auto_home_internal("manual-gate-test") is True
        _wait_home_done()
    assert [call[0]["instance_id"] for call in FakeTransport.calls] == ["left", "right"]
    assert all(len(call) == 1 and call[0]["capability"] == "return_home"
               for call in FakeTransport.calls)
    assert all(call[0]["action"] == {"duration_s": 2.0} for call in FakeTransport.calls)
    output = capsys.readouterr().out
    assert "arm left ok=True" in output and "arm right ok=True" in output
    assert "request_id=platform-home-manual-gate-test-left" in output
    assert "request_id=platform-home-manual-gate-test-right" in output


def test_unknown_first_arm_stops_and_marks_remaining_skipped(capsys):
    with _setup():
        FakeTransport.fail_first_unknown = True
        assert runtime._auto_home_internal("manual-unknown-test") is True
        _wait_home_done()
    assert len(FakeTransport.calls) == 1
    output = capsys.readouterr().out
    assert "arm left ok=False" in output and "outcome=unknown" in output
    assert "arm right ok=False skipped=True" in output


def test_homing_gate_rejects_ordinary_and_foreign_owner_but_allows_live_owner():
    with _setup(home_operation="home-1"):
        with pytest.raises(action_ops.ActionError) as ordinary:
            with action_ops._direct_motion_slot(request_id="ordinary"):
                pass
        assert ordinary.value.code == "homing"
        with pytest.raises(action_ops.ActionError) as foreign:
            with action_ops._declared_home_owner("someone-else"):
                with action_ops._direct_motion_slot(request_id="foreign"):
                    pass
        assert foreign.value.code == "homing"
        with action_ops._declared_home_owner("home-1"):
            with action_ops._direct_motion_slot(request_id="home-own") as slot:
                assert slot is not None


def test_run_busy_still_wins_over_the_home_owner_exemption():
    lock = threading.Lock()
    lock.acquire()
    try:
        with _setup(home_operation="home-1", lock=lock):
            with action_ops._declared_home_owner("home-1"):
                with pytest.raises(action_ops.ActionError) as busy:
                    with action_ops._direct_motion_slot(request_id="home-busy"):
                        pass
            assert busy.value.code == "run_busy"
    finally:
        lock.release()


def test_missing_duration_setting_sends_nothing():
    with _setup(home_operation="home-duration"), \
         mock.patch.object(server, "_settings_snapshot", return_value={}):
        with action_ops._declared_home_owner("home-duration"):
            info = runtime._declared_home_serial(
                "home-duration", "x2", PROFILE["descriptor"]["rap_capabilities"])
    assert info["ok"] is False
    assert "duration_s" in info["error"]
    assert FakeTransport.calls == []


@pytest.mark.parametrize("settings, requested, action", [
    ({}, None, {}),
    ({"home_duration_s": 3.0}, None, {"duration_s": 3.0}),
    ({"home_duration_s": 2.0}, 3.4, {"duration_s": 3.4}),
])
def test_synchronized_home_accepts_optional_duration(settings, requested, action):
    instances = ["arm1", "arm2", "arm3", "arm4"]
    rows = [_row(instance) for instance in instances]
    for row in rows:
        row["definition"]["input"].update(required=[], properties={
            "duration_s": {"type": "number", "minimum": 1.0, "maximum": 30.0},
        })
        row["definition"]["semantics"]["required_instances"] = instances
    with _setup(home_operation="desktop-home"), \
         mock.patch.dict(PROFILE["descriptor"], rap_capabilities=rows), \
         mock.patch.dict(PUBLIC, capabilities=rows), \
         mock.patch.object(server, "_settings_snapshot", return_value=settings):
        result = runtime._motion_return_home("desktop-home", system0_id="x2", duration_s=requested)
    assert result["ok"], result
    assert result["completed_arms"] == instances
    assert FakeTransport.calls == [[
        {"instance_id": instance, "capability": "return_home", "action": action}
        for instance in instances
    ]]


def test_cancelled_first_arm_skips_remaining_arm():
    with _setup(home_operation="cancel-test"):
        FakeTransport.first_status = "cancelled"
        with action_ops._declared_home_owner("cancel-test"):
            info = runtime._declared_home_serial(
                "cancel-test", "x2", PROFILE["descriptor"]["rap_capabilities"])
    assert len(FakeTransport.calls) == 1
    assert info["ok"] is False
    assert info["failed_arms"] == ["left"]
    assert info["skipped_arms"] == ["right"]
    assert info["arms"][1]["skipped"] is True
    assert info["arms"][1]["reason"] == "previous arm outcome unknown; not dispatched"


def test_clean_failed_first_arm_still_allows_second_and_partial():
    with _setup(home_operation="partial-test"):
        FakeTransport.first_status = "failed"
        with action_ops._declared_home_owner("partial-test"):
            info = runtime._declared_home_serial(
                "partial-test", "x2", PROFILE["descriptor"]["rap_capabilities"])
    assert len(FakeTransport.calls) == 2
    assert info["ok"] is False
    assert info["partial"] is True
    assert info["completed_arms"] == ["right"]
    assert info["failed_arms"] == ["left"]
    assert info["skipped_arms"] == []
    assert info["arms"][0]["result"]["status"] == "failed"

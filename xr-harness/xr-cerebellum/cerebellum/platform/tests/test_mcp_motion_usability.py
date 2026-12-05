"""MCP/RAP motion usability and safety regressions (2026-11-09).

The tests use only loopback-free fakes: a fake System0 registry, fake Describe
payloads, a fake command service/gateway and fake RAP transports.  No live
machine, port 5006, model, notification or deployment is touched.
"""
from __future__ import annotations

import contextlib
import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import action_chunks  # noqa: E402
from domains import action_ops, rap, run_control  # noqa: E402
from domains import control_plane as domain_control_plane  # noqa: E402
import platform_mcp  # noqa: E402


ARMS = ["master_left", "master_right", "slave_left", "slave_right"]


def _cap(instance, capability, profile, *, semantics=None, schema=None,
         kind="action", verification="verified"):
    return {
        "instance_id": instance,
        "capability": capability,
        "verification": verification,
        "definition": {
            "profile": profile,
            "kind": kind,
            "summary": "s",
            "semantics": semantics or {},
            "input": schema or {},
            "output": {},
        },
    }


def _desktop_home_description():
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"duration_s": {"type": "number", "minimum": 1, "maximum": 30}},
    }
    return {
        "protocol_version": "2",
        "runtime_id": "runtime-desktop",
        "capabilities": [
            _cap(arm, "return_home", "rap://motion/desktop-four-arm-home/v1",
                 semantics={"required_instances": list(ARMS),
                            "arms": list(ARMS),
                            "synchronous_targets": True},
                 schema=schema, verification="simulated")
            for arm in ARMS
        ],
    }


def _arm_home_description():
    groups = [["slave_left", "slave_right"], list(ARMS)]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"timeout_s": {"type": "number", "minimum": 0.1,
                                     "maximum": 60}},
    }
    return {
        "protocol_version": "2",
        "runtime_id": "runtime-main",
        "capabilities": [
            _cap(arm, "return_home", "rap://motion/arm-home/v1",
                 semantics={"target_groups": groups,
                            "synchronous_targets": True},
                 schema=schema)
            for arm in ARMS
        ],
    }


def _trajectory_description():
    schema = {"type": "object", "required": ["steps"],
              "properties": {"steps": {"type": "array", "minItems": 1}}}
    return {
        "protocol_version": "2",
        "runtime_id": "runtime-trajectory",
        "capabilities": [
            _cap(arm, "follow_trajectory", "rap://motion/arm-ee-trajectory/v1",
                 semantics={"required_instances": ["slave_left", "slave_right"]},
                 schema=schema)
            for arm in ("slave_left", "slave_right")
        ],
    }


class _Registry:
    def __init__(self, connections):
        self.connections = connections
        self.errors = {}


class _Server:
    SYSTEM0_REGISTRY = _Registry({
        "desk": {"id": "desk", "label": "desk", "motion_addr": "127.0.0.1:50101"},
    })
    _active = {}
    _stop_epoch = 0
    _command_service = None

    @staticmethod
    def _system0_selected_id():
        return "desk"

    @staticmethod
    def _system0_motion_addr():
        return "127.0.0.1:50101"

    @staticmethod
    @contextlib.contextmanager
    def _control_guarded(*args, **kwargs):
        yield


@pytest.fixture()
def fake_platform(monkeypatch):
    server = _Server()
    monkeypatch.setitem(sys.modules, "server", server)
    rap._CATALOG.update(at=0.0, value=None, key="")
    return server


def _install_description(monkeypatch, description):
    monkeypatch.setattr(rap, "_describe_once",
                        lambda connection, timeout=5.0: (object(), description, ""))


# ------------------------------------------------------------------ home ---

def test_desktop_home_preview_uses_all_four_arms_and_no_transport_timeout(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _desktop_home_description())

    def fail_transport(*args, **kwargs):
        raise AssertionError("preview must only Describe, never dispatch")

    monkeypatch.setattr(rap, "_channel", fail_transport)
    payload, code = rap.control_rap_operation("action", {"action": "home"})

    assert code == 200, payload
    assert payload["ok"] is True and payload["preview"] is True
    assert payload["target_group"] == ARMS
    assert len(payload["targets"]) == 4
    assert {target["instance_id"] for target in payload["targets"]} == set(ARMS)
    # Desktop schema declares duration_s only; timeout_s is a transport budget
    # and must never leak into the device action payload.
    assert payload["action"] == {"duration_s": 2.0}
    assert all("timeout_s" not in target["action"]
               for target in payload["targets"])
    assert payload["executed"] is False and payload["dispatched"] is False
    assert payload["outcome"] == "not_dispatched"
    assert payload["request_id"]
    assert payload["next"]["call"].startswith("motion_action(action=\"home\"")


def test_desktop_home_confirm_reuses_the_four_arm_plan(fake_platform, monkeypatch):
    _install_description(monkeypatch, _desktop_home_description())
    calls = []

    def execute(connection, targets, *, request_id, timeout_s, preview, actor="", **kwargs):
        calls.append({"runtime": connection["id"], "targets": targets,
                      "request_id": request_id, "timeout_s": timeout_s,
                      "preview": preview})
        return {**preview, "ok": True, "executed": True, "dispatched": True,
                "outcome": "terminal", "terminal": True,
                "request_id": request_id, "status": "succeeded"}, 200

    monkeypatch.setattr(rap, "_execute_rap_call", execute)
    payload, code = rap.control_rap_operation(
        "action", {"action": "home", "confirm": True,
                   "params": {"duration_s": 3.5}})

    assert code == 200, payload
    assert payload["target_group"] == ARMS
    assert len(calls) == 1
    assert calls[0]["runtime"] == "desk"
    assert {target["instance_id"] for target in calls[0]["targets"]} == set(ARMS)
    assert all(target["action"] == {"duration_s": 3.5}
               for target in calls[0]["targets"])
    assert all("timeout_s" not in target["action"]
               for target in calls[0]["targets"])
    assert calls[0]["timeout_s"] == 70.0


def test_high_level_grippers_plan_complete_declared_group(fake_platform, monkeypatch):
    schema = {"type": "object", "additionalProperties": False,
              "required": ["position"],
              "properties": {"position": {"type": "number"},
                             "duration_s": {"type": "number"}}}
    description = {
        "protocol_version": "2", "runtime_id": "runtime-gripper",
        "capabilities": [
            _cap(arm, "set_gripper_position",
                 "rap://motion/arm-gripper-position/v1",
                 semantics={"required_instances": ["slave_left", "slave_right"],
                            "side": arm.split("_")[-1]},
                 schema=schema)
            for arm in ("slave_left", "slave_right")
        ],
    }
    _install_description(monkeypatch, description)
    monkeypatch.setattr(rap, "_channel",
                        lambda *a, **k: pytest.fail("preview must not dispatch"))
    payload, code = rap.control_rap_operation(
        "action", {"action": "grippers",
                   "params": {"left": 1.25, "right": 2.5, "duration_s": 0.5}})
    assert code == 200, payload
    assert payload["ok"] is True and payload["dispatched"] is False
    assert {target["instance_id"] for target in payload["targets"]} == {
        "slave_left", "slave_right"}
    planned = payload["planned_targets"]
    positions = {target["instance_id"]: target["action"]["position"]
                 for target in planned}
    assert positions == {"slave_left": 1.25, "slave_right": 2.5}
    assert all(target["action"]["duration_s"] == 0.5
               for target in planned)


def test_optional_multi_instance_capability_is_not_auto_grouped(fake_platform, monkeypatch):
    description = {
        "protocol_version": "2", "runtime_id": "runtime-optional",
        "capabilities": [
            _cap(instance, "optional_action", "rap://motion/optional/v1",
                 schema={"type": "object", "additionalProperties": True})
            for instance in ("arm_a", "arm_b")
        ],
    }
    _install_description(monkeypatch, description)
    payload, code = rap.control_rap_operation("call", {
        "targets": [{"instance_id": "arm_a", "capability": "optional_action",
                     "action": {}}],
    })
    assert code == 200, payload
    assert payload["ok"] is True, "semantics with no declared group must not force all instances"
    assert payload["next"]


def test_arm_home_profile_keeps_schema_timeout_and_non_four_arm_group(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _arm_home_description())
    payload, code = rap.control_rap_operation("action", {"action": "home"})

    assert code == 200, payload
    assert payload["profile"] == "rap://motion/arm-home/v1"
    assert payload["target_group"] == ARMS
    assert set(payload["action"]) == {"timeout_s"}
    # schema timeout is derived from the transport budget but remains a valid
    # device field for this profile, and it is not the generic 60s default.
    assert 0.1 <= payload["action"]["timeout_s"] <= 60


# -------------------------------------------------------------- raw call ---

def test_raw_call_rejects_under_group_before_preview_success(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    monkeypatch.setattr(rap, "_execute_rap_call",
                        lambda *args, **kwargs: pytest.fail("must not dispatch"))

    payload, code = rap.control_rap_operation("call", {
        "targets": [{"instance_id": "slave_left",
                     "capability": "follow_trajectory",
                     "action": {"steps": [[0.0] * 7]}}],
    })
    assert code == 200, payload
    assert payload["ok"] is False
    assert payload["preview"] is True
    assert payload["executed"] is False
    assert payload["dispatched"] is False
    assert payload["outcome"] == "not_dispatched"
    assert payload["issues"][0]["code"] == "invalid_target_group"
    assert "slave_right" in str(payload["expected_groups"])
    assert payload["next"] is None, "invalid preview must not offer confirm"


def test_raw_call_under_group_confirm_does_not_dispatch(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    monkeypatch.setattr(rap, "_execute_rap_call",
                        lambda *args, **kwargs: pytest.fail("must not dispatch"))

    payload, code = rap.control_rap_operation("call", {
        "confirm": True,
        "targets": [{"instance_id": "slave_left",
                     "capability": "follow_trajectory",
                     "action": {"steps": [[0.0] * 7]}}],
    })
    assert code == 400
    assert payload["ok"] is False
    assert payload["code"] == "invalid_target_group"
    assert payload["dispatched"] is False
    assert payload["outcome"] == "not_dispatched"
    assert payload["next"] is None


def test_raw_call_valid_group_dispatches_exact_declared_members(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    seen = {}

    def execute(connection, targets, *, request_id, timeout_s, preview, actor="", **kwargs):
        seen["targets"] = targets
        return {**preview, "ok": True, "executed": True, "dispatched": True,
                "outcome": "terminal", "status": "succeeded"}, 200

    monkeypatch.setattr(rap, "_execute_rap_call", execute)
    payload, code = rap.control_rap_operation("call", {
        "confirm": True,
        "targets": [
            {"instance_id": arm, "capability": "follow_trajectory",
             "action": {"steps": [[0.0] * 7]}}
            for arm in ("slave_left", "slave_right")],
    })
    assert code == 200, payload
    assert {target["instance_id"] for target in seen["targets"]} == {
        "slave_left", "slave_right"}


def test_failed_preview_has_no_confirm_next_and_is_not_success(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    payload, code = rap.control_rap_operation("call", {
        "targets": [{"instance_id": "slave_left",
                     "capability": "follow_trajectory", "action": {}},
                    {"instance_id": "slave_right",
                     "capability": "follow_trajectory", "action": {}}],
    })
    assert code == 200
    assert payload["ok"] is False
    assert payload["issues"][0]["code"] == "schema_validation_failed"
    assert payload["next"] is None
    assert payload["requires_confirmation"] is False


def test_missing_schema_validator_fails_closed_for_motion(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    payload, code = rap.control_rap_operation("call", {
        "targets": [{"instance_id": arm, "capability": "follow_trajectory",
                     "action": {"steps": [[0.0] * 7]}}
                    for arm in ("slave_left", "slave_right")],
    })
    assert code == 200
    assert payload["ok"] is False
    assert payload["issues"][0]["code"] == "schema_validation_failed"
    assert "jsonschema" in payload["issues"][0]["error"]
    assert payload["next"] is None


def test_unknown_capability_stays_structured_and_never_dispatches(
        fake_platform, monkeypatch):
    _install_description(monkeypatch, _trajectory_description())
    payload, code = rap.control_rap_operation("call", {
        "confirm": True,
        "targets": [{"instance_id": "slave_left", "capability": "fly",
                     "action": {}}],
    })
    assert code == 400
    assert payload["code"] == "capability_unavailable"
    assert payload["dispatched"] is False
    assert payload["request_id"]


# ------------------------------------------------------- execution outcome ---

def test_dispatch_failure_before_rpc_is_not_dispatched(fake_platform, monkeypatch):
    def broken_channel(*args, **kwargs):
        raise RuntimeError("channel down")

    monkeypatch.setattr(rap, "_channel", broken_channel)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "x", "action": {}}],
        request_id="req-1", timeout_s=5,
        preview={"ok": True, "request_id": "req-1", "targets": []})
    assert code == 503
    assert payload["code"] == "dispatch_failed"
    assert payload["dispatched"] is False
    assert payload["outcome"] == "not_dispatched"


def test_transport_failure_after_dispatch_is_outcome_unknown(
        fake_platform, monkeypatch):
    class FakeTransport:
        def __init__(self, channel, **kwargs):
            self.kwargs = kwargs

        def execute(self, *args, **kwargs):
            raise TimeoutError("no terminal event")

    class FakeChannel:
        def close(self):
            pass

    monkeypatch.setattr(rap, "_channel", lambda *args, **kwargs: FakeChannel())
    monkeypatch.setattr(rap, "_srv", lambda: SimpleNamespace(
        _control_guarded=lambda *a, **k: contextlib.nullcontext(),
        _preempt_check=lambda: None))
    monkeypatch.setattr(action_ops, "_direct_motion_slot",
                        lambda **kwargs: contextlib.nullcontext({}))
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "x", "action": {}}],
        request_id="req-unknown", timeout_s=5,
        preview={"ok": True, "request_id": "req-unknown", "targets": []})
    assert code == 504
    assert payload["code"] == "outcome_unknown"
    assert payload["dispatched"] is True
    assert payload["outcome"] == "unknown"
    assert payload["executed"] is None, "post-dispatch unknown must not claim a clean failure"
    assert payload["next"]


def test_busy_reservation_is_reported_before_dispatch(fake_platform, monkeypatch):
    monkeypatch.setattr(rap, "_srv", lambda: SimpleNamespace(
        _control_guarded=lambda *a, **k: contextlib.nullcontext(),
        _preempt_check=lambda: None))

    @contextlib.contextmanager
    def busy_slot(**kwargs):
        raise action_ops.ActionError("busy: run owns the slot", status=409,
                                     code="run_busy")
        yield

    monkeypatch.setattr(action_ops, "_direct_motion_slot", busy_slot)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "x", "action": {}}],
        request_id="req-busy", timeout_s=5,
        preview={"ok": True, "request_id": "req-busy", "targets": []})
    assert code == 409
    assert payload["code"] == "run_busy"
    assert payload["dispatched"] is False
    assert payload["outcome"] == "not_dispatched"


# ------------------------------------------------- identity / stop / resume ---

def test_stop_reports_direct_action_identity_and_gateway_barrier(
        fake_platform, monkeypatch, tmp_path):
    class Gateway:
        def snapshot(self, address):
            return {"owner": "owner-1", "request_id": "req-live",
                    "stopping": False, "blocked": "stream ended without confirmed stop",
                    "reservation": "owner-1", "holder": "owner-1",
                    "reservation_revoked": False}

    service = SimpleNamespace(gateway=Gateway(), task_owner=lambda task: "owner-1")
    server = fake_platform
    server._command_service = service
    server._active = {"task_id": "direct-abc", "direct_request_id": "req-live",
                      "direct_action_id": "act-1", "direct_purpose": "rap_call"}
    server._state_lock = __import__("threading").RLock()
    server._stop_epoch = 7
    server._sentinel_file = lambda kind, task: str(tmp_path / f"{kind}-{task}")
    server._emit_system_event = lambda *args, **kwargs: None
    server._motion_safe_stop = lambda reason: {"ok": True, "elapsed_ms": 4}

    payload = run_control._stop_payload("operator stop", wait_safe_stop=True)

    assert payload["task_id"] == "direct-abc"
    assert payload["identity"]["request_id"] == "req-live"
    assert payload["identity"]["action_id"] == "act-1"
    assert payload["action_request_id"] == "req-live"
    assert payload["stop_epoch"] == 8, "unscoped stop advances the atomic epoch"
    assert payload["gateway"]["stop_unconfirmed"] is True
    assert payload["blocked"] is True
    # The legacy safe-stop RPC succeeded, but the gateway still reports an
    # unconfirmed previous stream: never claim the barrier is clear.
    assert payload["terminal"] is False
    assert payload["outcome"] == "unknown"


def test_resume_cannot_clear_unknown_stop_barrier_on_direct_action(
        fake_platform, monkeypatch):
    class Gateway:
        def snapshot(self, address):
            return {"blocked": "stream ended without confirmed stop"}

    server = fake_platform
    server._active = {"task_id": "direct-abc"}
    server._command_service = SimpleNamespace(gateway=Gateway())
    server._active_task_or_409 = lambda: "direct-abc"
    payload, code = run_control._resume_payload_locked()
    assert code == 409
    assert payload["code"] == "stop_unconfirmed"
    assert payload["stop_unconfirmed"] is True
    assert payload["gateway"]["blocked"]


def test_action_status_reports_unknown_stop_barrier(fake_platform, monkeypatch):
    from cerebellum_robot.rap_protocol import rap_pb2 as pb

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def action_status(self, query, timeout=5.0):
            return pb.ActionStatus(request_id="req-live", action_id="act-1",
                                   status="running", executing_sequence=2)

    class FakeChannel:
        def close(self):
            pass

    class Gateway:
        def snapshot(self, address):
            return {"owner": "owner-1", "request_id": "req-live",
                    "blocked": "stream ended without confirmed stop"}

    server = fake_platform
    server._command_service = SimpleNamespace(gateway=Gateway())
    monkeypatch.setattr(rap, "_channel", lambda *a, **k: FakeChannel())
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    payload, code = rap.control_rap_operation(
        "action_status", {"request_id": "req-live"})
    assert code == 200, payload
    assert payload["status"]["status"] == "running"
    assert payload["terminal"] is False
    assert payload["blocked"] is True
    assert payload["stop_unconfirmed"] is True
    assert payload["outcome"] == "unknown"
    assert payload["next"]["stop"].startswith("motion_action")


def test_motion_action_action_status_queries_runtime_without_describe_capability(
        fake_platform, monkeypatch):
    from cerebellum_robot.rap_protocol import rap_pb2 as pb

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def action_status(self, query, timeout=5.0):
            assert query.request_id == "req-live"
            return pb.ActionStatus(request_id="req-live", action_id="act-1",
                                   status="succeeded")

    class FakeChannel:
        def close(self):
            pass

    monkeypatch.setattr(rap, "_channel", lambda *a, **k: FakeChannel())
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    payload, code = rap.control_rap_operation(
        "action", {"action": "action_status",
                   "params": {"request_id": "req-live"}})
    assert code == 200, payload
    assert payload["query"]["request_id"] == "req-live"
    assert payload["terminal"] is True
    assert payload["outcome"] == "terminal"


def test_direct_slot_publishes_request_and_action_identity(fake_platform, monkeypatch):
    import threading

    server = fake_platform
    server._run_lock = threading.Lock()
    server._state_lock = threading.RLock()
    server._active = {"task_id": None, "instruction": None}
    server._takeover = {"phase": "idle"}
    server._teleop_state = {}
    server._home_operation = None
    monkeypatch.setattr(action_ops, "_srv", lambda: server)
    monkeypatch.setattr(action_ops, "_release_run_lock", lambda: server._run_lock.release(),
                        raising=False)
    with action_ops._direct_motion_slot(
            address="127.0.0.1:50101", request_id="req-live",
            action_id="act-1", purpose="rap_call") as slot:
        assert slot["request_id"] == "req-live"
        assert slot["action_id"] == "act-1"
        assert server._active["direct_request_id"] == "req-live"
        assert server._active["direct_action_id"] == "act-1"
        assert server._active["direct_purpose"] == "rap_call"
    assert server._active["task_id"] is None
    assert "direct_request_id" not in server._active


def test_mcp_state_reads_native_environment_diagnostics_without_observation_subscription(
        fake_platform, monkeypatch):
    calls = []

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def env_read(self, method, timeout=5.0):
            calls.append((method, timeout))
            return {'runtime_id': 'native-g',
                    'media_diagnostics': {'cameras': {
                        'camera.wrist1': {'ready': False,
                                          'last_error': 'encoder write failed',
                                          'api_ready': False}}},
                    'capture_diagnostics': {'sequence': 12}}

    class FakeChannel:
        def close(self):
            pass

    monkeypatch.setattr(rap, '_channel', lambda *a, **k: FakeChannel())
    monkeypatch.setattr('cerebellum_robot.rap_transport.RapTransport', FakeTransport)
    payload, code = rap.control_rap_operation('state', {
        'targets': [{'instance_id': 'environment', 'capability': 'description'}]})
    assert code == 200, payload
    assert calls == [('Describe', 5.0)]
    wrist = payload['environment']['media_diagnostics']['cameras']['camera.wrist1']
    assert wrist['ready'] is False
    assert wrist['last_error'] == 'encoder write failed'
    assert payload['environment']['capture_diagnostics']['sequence'] == 12


def test_control_plane_rap_alias_preserves_machine_code(fake_platform):
    with pytest.raises(Exception) as caught:
        domain_control_plane._control_plane_operation({
            "domain": "rap", "operation": "state",
            "payload": {"targets": [{"instance_id": "x", "capability": "y",
                                     "action": {}}]},
        })
    assert getattr(caught.value, "code", "") == "rap_error"


def test_mcp_motion_action_typed_action_wins_over_params(fake_platform, monkeypatch):
    seen = {}

    class Client:
        def motion_action(self, action, params, **kwargs):
            seen.update({"action": action, "params": params, **kwargs})
            return {"ok": True}

    monkeypatch.setattr(platform_mcp, "_client", lambda: Client())
    platform_mcp.motion_action("home", params={"action": "stop"})
    assert seen["action"] == "home"
    assert seen["params"]["action"] == "stop"  # input preserved for audit
    # The transport method normalizes the body; verify that typed action wins.
    client = platform_mcp.ControlPlaneClient()
    captured = {}

    def call(domain, operation, payload, **kwargs):
        captured.update({"domain": domain, "operation": operation,
                         "payload": payload, **kwargs})
        return {"ok": True}

    monkeypatch.setattr(client, "call", call)
    client.motion_action("home", {"action": "stop"})
    assert captured["payload"]["action"] == "home"


def test_mcp_tool_result_keeps_code_request_id_and_outcome():
    from platform_mcp import PlatformHttpError

    def fail():
        raise PlatformHttpError(409, {
            "ok": False, "code": "run_busy", "request_id": "req-409",
            "dispatched": False, "outcome": "not_dispatched",
            "error": "busy"})

    payload = platform_mcp._tool_result(fail)
    assert payload["ok"] is False
    assert payload["code"] == "run_busy"
    assert payload["request_id"] == "req-409"
    assert payload["outcome"] == "not_dispatched"
    assert payload["dispatched"] is False


def test_mcp_tool_result_transport_failure_is_unknown_with_request_id():
    from platform_mcp import PlatformMcpError

    def fail():
        raise PlatformMcpError("socket closed before response")

    payload = platform_mcp._tool_result(fail)
    assert payload["ok"] is False
    assert payload["code"] == "transport_unavailable"
    assert payload["outcome"] == "unknown"
    assert payload["request_id"]


def test_control_only_rap_action_is_not_blocked_by_motion_slot(
        fake_platform, monkeypatch):
    from cerebellum_robot.rap_protocol import rap_pb2 as pb

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def execute(self, targets, **kwargs):
            return pb.ActionStatus(request_id="req-pause", action_id="act-1",
                                   status="succeeded"), 3.0, ""

    class FakeChannel:
        def close(self):
            pass

    def forbidden_slot(**kwargs):
        raise AssertionError("pause/cancel must reach an action already owning the slot")

    monkeypatch.setattr(rap, "_channel", lambda *a, **k: FakeChannel())
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    monkeypatch.setattr(action_ops, "_direct_motion_slot", forbidden_slot)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "cancel_action",
          "action": {"action_id": "act-1"}}],
        request_id="req-pause", timeout_s=5,
        preview={"ok": True, "request_id": "req-pause", "targets": []},
        motion_owner=False)
    assert code == 200, payload
    assert payload["executed"] is True
    assert payload["outcome"] == "terminal"


def test_live_episode_budget_reaches_worker_during_a_run(fake_platform, monkeypatch):
    from cerebellum_robot.rap_protocol import rap_pb2 as pb

    change = {"expected_episode_id": "episode-1", "disable_step_limit": True}
    target = {"instance_id": "world", "capability": "update_budget", "action": change}
    _install_description(monkeypatch, {
        "protocol_version": "3", "runtime_id": "sim-runtime",
        "capabilities": [_cap("world", "update_budget",
            "rap://management/simulation/set-episode-budget/v1", schema={
                "type": "object", "required": ["expected_episode_id"],
                "properties": {"expected_episode_id": {"type": "string"},
                               "disable_step_limit": {"type": "boolean"}},
                "additionalProperties": False,
            })],
    })
    monkeypatch.setattr(fake_platform, "_active", {"instruction": "grasp"})
    guards = []

    @contextlib.contextmanager
    def guard(domains, *, actor, serialize):
        guards.append((domains, actor, serialize))
        yield

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            assert kwargs.get("command_routing") is None

        def execute(self, targets, **kwargs):
            assert targets == [target]
            return pb.ActionStatus(request_id="set-budget", status="succeeded"), 3.0, ""

    monkeypatch.setattr(fake_platform, "_control_guarded", guard)
    monkeypatch.setattr(rap, "_channel", lambda *a, **k: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    monkeypatch.setattr(action_ops, "_direct_motion_slot",
                        lambda **kwargs: pytest.fail("budget must reach the in-flight simulator"))
    result, code = rap.control_rap_operation("call", {
        "targets": [target], "request_id": "set-budget", "confirm": True,
    }, actor="agent")

    assert code == 200 and result["ok"], result
    assert guards == [(("run",), "agent", False)]
    assert fake_platform._active == {"instruction": "grasp"}


@pytest.mark.parametrize("profile, mixed", [
    ("rap://motion/unrelated/v1", False),
    ("rap://management/simulation/set-episode-budget/v1", True),
])
def test_episode_budget_does_not_exempt_unrelated_writes(fake_platform, monkeypatch, profile, mixed):
    capabilities = [_cap("simulation", "set_episode_budget", profile)]
    targets = [{"instance_id": "simulation", "capability": "set_episode_budget", "action": {}}]
    if mixed:
        capabilities.append(_cap("arm", "move_eef", "rap://motion/test/v1"))
        targets.append({"instance_id": "arm", "capability": "move_eef", "action": {}})
    _install_description(monkeypatch, {"protocol_version": "3", "capabilities": capabilities})

    def execute(connection, actual, **kwargs):
        assert actual == targets
        assert kwargs["motion_owner"] is True
        assert not kwargs.get("live_episode_budget")
        return {"ok": True}, 200

    monkeypatch.setattr(rap, "_execute_rap_call", execute)
    result, code = rap.control_rap_operation("call", {"targets": targets, "confirm": True})
    assert code == 200 and result["ok"], result


def test_stop_gateway_probe_uses_direct_runtime_address(fake_platform, monkeypatch):
    seen = {}

    class Gateway:
        def snapshot(self, address):
            seen["address"] = address
            return {"blocked": ""}

    server = fake_platform
    server._command_service = SimpleNamespace(gateway=Gateway())
    state = run_control._motion_gateway_state(
        server._command_service, "127.0.0.1:59999")
    assert state["available"] is True
    assert seen["address"] == "127.0.0.1:59999"
    assert state["address"] == "127.0.0.1:59999"


# ------------------------------------------------- direct action receipts ---

def _save_inference_record(*, request_id="req-infer"):
    action_id = action_chunks.new_action_id()
    action_chunks.save({
        "action_id": action_id,
        "request_id": request_id,
        "instruction": "receipt test",
        "outputs": {"actions": [[0.0] * action_chunks.ACTION_DIMENSIONS]},
    })
    return action_id


def _isolate_idempotency(monkeypatch, tmp_path):
    monkeypatch.setattr(action_ops, "_execution_db_path",
                        lambda: str(tmp_path / "action_idempotency.sqlite3"))


def _claim_direct(action_id, *, request_id="req-exec", key=None):
    key = key or ("action:" + action_id)
    first = action_ops._execution_claim(
        key, source="action_id", request_id=request_id,
        fingerprint="fp-" + action_id, action_id=action_id,
        instruction="receipt test", chunks_sha256="chunks-" + action_id,
        target={"mode": "direct", "max_steps": 512})
    assert first is None
    return key


def test_action_status_resolves_durable_direct_claim_before_inference(
        fake_platform, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    action_id = _save_inference_record()
    key = _claim_direct(action_id, request_id="req-exec")

    # A dispatched durable row is unknown on restart, never inference-only.
    looked = action_ops.lookup_action_execution(action_id=action_id)
    assert looked["found"] and looked["status"] == "dispatched"
    assert looked["terminal"] is False
    running, code = rap._action_status_payload({"action_id": action_id})
    assert code == 200, running
    assert running["scope"] == "platform_direct_durable"
    assert running["status"]["status"] == "dispatched"
    assert running["terminal"] is False
    assert running["executed"] is None
    assert running["dispatched"] is True
    assert running["outcome"] == "unknown"
    assert running["request_id"] == "req-exec"

    # Duplicate claim returns the same durable row; no second execution slot.
    duplicate = action_ops._execution_claim(
        key, source="action_id", request_id="req-exec",
        fingerprint="fp-" + action_id, action_id=action_id,
        instruction="receipt test")
    assert duplicate["claim_key"] == key

    action_ops._execution_record_terminal(
        key, status="succeeded", ok=True, http_status=200, code="",
        receipt={"action_id": action_id, "request_id": "req-exec",
                 "executed": True, "dispatched": True, "status": "succeeded",
                 "executed_steps": 1, "result": {"ok": True}})
    payload, code = rap._action_status_payload({"action_id": action_id})
    assert code == 200, payload
    assert payload["scope"] == "platform_direct_durable"
    assert payload["status"]["status"] == "succeeded"
    assert payload["outcome"] == "terminal"
    assert payload["terminal"] is True
    assert payload["executed"] is True
    assert payload["request_id"] == "req-exec"


def test_action_status_inference_only_is_useful_404(fake_platform):
    action_id = _save_inference_record()
    payload, code = rap._action_status_payload({"action_id": action_id})
    assert code == 404
    assert payload["ok"] is False
    assert payload["code"] == "action_not_executed"
    assert payload["inference_only"] is True
    assert payload["executed"] is False
    assert payload["outcome"] == "not_dispatched"
    assert "confirm=true" in payload["next"]


def test_action_status_journal_receipt_is_terminal_without_memory(fake_platform):
    action_id = _save_inference_record()
    action_ops._journal(
        "execute", action_id=action_id, request_id="req-journal", ok=True,
        status="succeeded", executed=True, outcome="terminal", terminal=True,
        runtime="platform-direct")
    payload, code = rap._action_status_payload({"action_id": action_id})
    assert code == 200, payload
    assert payload["status"]["status"] == "succeeded"
    assert payload["request_id"] == "req-journal"
    assert payload["executed"] is True


def test_action_status_durable_dispatched_is_never_inference_safe(
        fake_platform, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    action_id = _save_inference_record()
    _claim_direct(action_id, request_id="req-dispatched")
    payload, code = rap._action_status_payload({"action_id": action_id})
    assert code == 200, payload
    assert payload["status"]["status"] == "dispatched"
    assert payload["outcome"] == "unknown"
    assert payload["terminal"] is False
    assert payload["executed"] is None
    assert payload["next"]["stop"].startswith("motion_action")


def test_action_status_storage_unavailable_is_unknown_not_absent(
        fake_platform, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    action_id = _save_inference_record()

    def broken():
        raise OSError("ledger disk unavailable")

    monkeypatch.setattr(action_ops, "_execution_connect", broken)
    payload, code = rap._action_status_payload({"action_id": action_id})
    assert code == 503
    assert payload["ok"] is False
    assert payload["code"] == "action_status_unavailable"
    assert payload["outcome"] == "unknown"
    assert payload["executed"] is None
    assert payload["dispatched"] is None
    assert "存储" in payload["next"] or "台账" in payload["error"]


def test_action_status_durable_request_alias_is_unique(
        fake_platform, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    action_id = _save_inference_record()
    _claim_direct(action_id, request_id="req-alias",
                  key="request:req-alias")
    by_alias = action_ops.lookup_action_execution(request_id="req-alias")
    by_action = action_ops.lookup_action_execution(action_id=action_id)
    assert by_alias["found"] and by_action["found"]
    assert by_alias["receipt"]["request_id"] == "req-alias"
    # A different key reusing the same unique request alias must return the
    # existing claim instead of inserting a duplicate execution.
    duplicate = action_ops._execution_claim(
        "request:req-other", source="request_id", request_id="req-alias",
        fingerprint="fp-" + action_id, action_id=action_id,
        instruction="receipt test")
    assert duplicate["request_id"] == "req-alias"
    assert duplicate["claim_key"] == "request:req-alias"


# --------------------------------------------------------------- stop wait ---

def test_stop_wait_uses_one_scoped_bounded_gateway_stop(
        fake_platform, monkeypatch, tmp_path):
    import threading

    calls = {}

    class Gateway:
        def snapshot(self, address):
            return {"blocked": "", "request_id": None, "owner": None,
                    "reservation": None, "holder": None,
                    "reservation_revoked": False, "stopping": False}

        def prepare_stop(self, address, reason, *, reservation=None,
                         require_reservation=False, timeout=10):
            calls.update({"address": address, "reason": reason,
                          "reservation": reservation,
                          "require_reservation": require_reservation,
                          "timeout": timeout})
            return lambda: {"ok": True, "elapsed_ms": 3.0}

    server = fake_platform
    server._command_service = SimpleNamespace(
        gateway=Gateway(), task_owner=lambda task: None)
    server._state_lock = threading.RLock()
    server._active = {"task_id": None, "instruction": None}
    server._stop_epoch = 5
    server._sentinel_file = lambda kind, task: str(tmp_path / f"{kind}-{task}")
    server._emit_system_event = lambda *args, **kwargs: None
    server._motion_safe_stop = lambda reason: pytest.fail(
        "wait_s must use the scoped gateway path, not legacy safe-stop")
    monkeypatch.setattr(
        run_control, "threading",
        SimpleNamespace(Thread=lambda *a, **k: pytest.fail(
            "wait_s must not also schedule background stop")))

    payload = run_control._stop_payload("explicit stop", wait_s=2)

    assert calls["address"] == "127.0.0.1:50101"
    assert calls["timeout"] == 2.0
    assert calls["require_reservation"] is False
    assert payload["pending"] is False
    assert payload["ok"] is True
    assert payload["terminal"] is True
    assert payload["outcome"] == "terminal"
    assert payload["safe_stop"]["ok"] is True
    assert payload["engine_stopped"] is False, (
        "engine_stopped is a sentinel fact, not the stop proof")
    assert payload["stop_epoch"] == 6


def test_stop_wait_unconfirmed_never_infers_from_sentinel(
        fake_platform, monkeypatch, tmp_path):
    import threading

    class Gateway:
        def snapshot(self, address):
            return {"blocked": "stream ended without confirmed stop",
                    "request_id": "req-old", "owner": "owner-old",
                    "reservation": "owner-old", "holder": "owner-old",
                    "reservation_revoked": False, "stopping": False}

        def prepare_stop(self, address, reason, *, reservation=None,
                         require_reservation=False, timeout=10):
            assert require_reservation is True
            assert reservation == "owner-old"
            return lambda: {"ok": False, "error": "stream still active"}

    server = fake_platform
    server._command_service = SimpleNamespace(
        gateway=Gateway(), task_owner=lambda task: "owner-old")
    server._state_lock = threading.RLock()
    server._active = {"task_id": "task-stop", "instruction": "x"}
    server._stop_epoch = 1
    server._sentinel_file = lambda kind, task: str(tmp_path / f"{kind}-{task}")
    server._emit_system_event = lambda *args, **kwargs: None

    payload = run_control._stop_payload("explicit stop", wait_s=2)

    assert payload["engine_stopped"] is True  # sentinel landed
    assert payload["pending"] is False
    assert payload["ok"] is False
    assert payload["terminal"] is False
    assert payload["outcome"] == "unknown"
    assert payload["code"] == "stop_unconfirmed"
    assert payload["blocked"] is True
    assert payload["stop_unconfirmed"] is True


def test_platform_control_run_stop_alias_forwards_wait_s(
        fake_platform, monkeypatch):
    seen = {}

    def stop_request(body):
        seen.update(body)
        return {"ok": True, "terminal": True, "pending": False}, 200

    server = fake_platform
    server._stop_request_payload = stop_request
    server._pause_payload = lambda: ({}, 200)
    server._resume_payload = lambda: ({}, 200)
    server._hold_payload = lambda action=None: ({}, 200)
    server._terminate_payload = lambda reason=None: ({}, 200)
    server._takeover_payload = lambda action=None: ({}, 200)
    server._PLAN_EDIT_OPS = set()
    monkeypatch.setattr(domain_control_plane, "_srv", lambda: server)

    payload, code = domain_control_plane._control_plane_operation({
        "domain": "run", "operation": "stop",
        "payload": {"wait_s": 2, "reason": "alias stop"}})
    assert code == 200
    assert payload["terminal"] is True
    assert seen == {"wait_s": 2, "reason": "alias stop"}


def test_action_status_unknown_platform_action_id_is_useful_404(fake_platform):
    import action_chunks
    payload, code = rap._action_status_payload({
        "action_id": action_chunks.new_action_id()})
    assert code == 404
    assert payload["ok"] is False
    assert payload["code"] == "action_not_found"
    assert payload["executed"] is False
    assert payload["outcome"] == "not_dispatched"
    assert "execute" in payload["next"]


def test_mcp_tool_result_preserves_null_executed_for_unknown_outcome():
    from platform_mcp import PlatformHttpError

    def fail():
        raise PlatformHttpError(504, {
            "ok": False, "code": "outcome_unknown",
            "request_id": "req-unknown", "dispatched": True,
            "executed": None, "outcome": "unknown",
            "error": "transport lost"})

    payload = platform_mcp._tool_result(fail)
    assert payload["ok"] is False
    assert payload["code"] == "outcome_unknown"
    assert payload["dispatched"] is True
    assert payload["outcome"] == "unknown"
    assert "executed" in payload and payload["executed"] is None


def test_midstream_owner_revocation_keeps_dispatched_unknown(fake_platform, monkeypatch):
    class MidstreamOwnerRevoked(RuntimeError):
        code = "owner_revoked"

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def execute(self, *args, **kwargs):
            raise MidstreamOwnerRevoked("owner revoked during stream")

    class FakeChannel:
        def close(self):
            pass

    monkeypatch.setattr(rap, "_channel", lambda *a, **k: FakeChannel())
    monkeypatch.setattr(rap, "_srv", lambda: SimpleNamespace(
        _control_guarded=lambda *a, **k: contextlib.nullcontext(),
        _preempt_check=lambda: None))
    monkeypatch.setattr(action_ops, "_direct_motion_slot",
                        lambda **kwargs: contextlib.nullcontext({}))
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "follow_trajectory",
          "action": {}}],
        request_id="req-midstream", timeout_s=5,
        preview={"ok": True, "request_id": "req-midstream", "targets": []})
    assert code == 409
    assert payload["code"] == "owner_revoked"
    assert payload["dispatched"] is True, (
        "mid-stream owner revocation must not be downgraded to not_dispatched")
    assert payload["outcome"] == "unknown"
    assert payload["executed"] is None
    assert payload["retry"] is False


def test_midstream_stop_unconfirmed_keeps_dispatched_unknown(fake_platform, monkeypatch):
    class MidstreamStopUnconfirmed(RuntimeError):
        code = "stop_unconfirmed"

    class FakeTransport:
        def __init__(self, channel, **kwargs):
            pass

        def execute(self, *args, **kwargs):
            raise MidstreamStopUnconfirmed("stream ended without confirmed stop")

    class FakeChannel:
        def close(self):
            pass

    monkeypatch.setattr(rap, "_channel", lambda *a, **k: FakeChannel())
    monkeypatch.setattr(rap, "_srv", lambda: SimpleNamespace(
        _control_guarded=lambda *a, **k: contextlib.nullcontext(),
        _preempt_check=lambda: None))
    monkeypatch.setattr(action_ops, "_direct_motion_slot",
                        lambda **kwargs: contextlib.nullcontext({}))
    monkeypatch.setattr("cerebellum_robot.rap_transport.RapTransport", FakeTransport)
    payload, code = rap._execute_rap_call(
        {"id": "desk", "motion_addr": "127.0.0.1:50101"},
        [{"instance_id": "slave_left", "capability": "follow_trajectory",
          "action": {}}],
        request_id="req-stop-unknown", timeout_s=5,
        preview={"ok": True, "request_id": "req-stop-unknown", "targets": []})
    assert code == 409
    assert payload["code"] == "stop_unconfirmed"
    assert payload["dispatched"] is True
    assert payload["outcome"] == "unknown"
    assert payload["executed"] is None
    assert payload["retry"] is False


def test_gripper_ambiguous_side_fails_closed(fake_platform, monkeypatch):
    schema = {"type": "object", "additionalProperties": False,
              "required": ["position"],
              "properties": {"position": {"type": "number"},
                             "duration_s": {"type": "number"}}}
    description = {
        "protocol_version": "2", "runtime_id": "runtime-gripper-ambiguous",
        "capabilities": [
            _cap(instance, "set_gripper_position",
                 "rap://motion/arm-gripper-position/v1",
                 semantics={"required_instances": ["gripper_a", "gripper_b"]},
                 schema=schema)
            for instance in ("gripper_a", "gripper_b")
        ],
    }
    _install_description(monkeypatch, description)
    monkeypatch.setattr(rap, "_channel",
                        lambda *a, **k: pytest.fail("must not dispatch"))
    payload, code = rap.control_rap_operation(
        "action", {"action": "grippers", "params": {"left": 1.0, "right": 2.0}})
    assert code == 400, payload
    assert payload["code"] == "ambiguous_gripper_side"
    assert payload["target_group"] == ["gripper_a", "gripper_b"]
    assert payload["executed"] is False


def test_grippers_rejects_singleton_only_group_but_raw_path_keeps_it(
        fake_platform, monkeypatch):
    schema = {"type": "object", "additionalProperties": False,
              "required": ["position"],
              "properties": {"position": {"type": "number"}}}
    description = {
        "protocol_version": "2", "runtime_id": "runtime-gripper-singleton",
        "capabilities": [
            _cap(instance, "set_gripper_position",
                 "rap://motion/arm-gripper-position/v1",
                 semantics={"target_groups": [[instance]], "side": side},
                 schema=schema)
            for instance, side in (("gripper_a", "left"), ("gripper_b", "right"))
        ],
    }
    _install_description(monkeypatch, description)
    monkeypatch.setattr(rap, "_channel",
                        lambda *a, **k: pytest.fail("must not dispatch"))
    payload, code = rap.control_rap_operation(
        "action", {"action": "grippers", "params": {"left": 1.0, "right": 2.0}})
    assert code == 409, payload
    assert payload["code"] == "invalid_target_group"
    assert "rap(op=\"call\")" in payload["error"]
    # The explicit raw capability path may still address one declared singleton
    # group; it is not silently expanded by the plural high-level tool.
    raw, raw_code = rap.control_rap_operation("call", {
        "targets": [{"instance_id": "gripper_a",
                     "capability": "set_gripper_position",
                     "action": {"position": 1.0}}],
    })
    assert raw_code == 200, raw
    assert raw["ok"] is True
    assert [target["instance_id"] for target in raw["targets"]] == ["gripper_a"]

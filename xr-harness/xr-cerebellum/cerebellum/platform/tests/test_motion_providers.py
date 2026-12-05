"""Trusted motion-provider selection at the real host entry points.

Covers ``plugins.motion_providers`` (the ``action``/``teleop`` candidate
contract) wired into the real entries: ``domains.action_ops
._action_execute_direct`` (direct preview/execute) and ``client.runtime
._teleop_start``.  Only fakes are used — fake registries, fake robot RPC,
fake ``Teleoperation``.  No robot, gateway, port or deployment is touched.

Proves: the real entries select an alternative provider's policy; the default
wire behaviour is unchanged with nothing selected; duplicate/invalid/failing
providers fail closed (no dispatch, no session); device addresses, arm ids,
guiding and host authority are not taken over by a provider.
"""
from __future__ import annotations

import contextlib
import copy
import json
import pathlib
import sys
import threading
from types import SimpleNamespace

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import action_chunks  # noqa: E402
from domains import action_ops  # noqa: E402
from client import runtime  # noqa: E402
from execution.gateway import ControlError  # noqa: E402
from plugins import motion_providers  # noqa: E402
from plugins.extensions import (  # noqa: E402
    PROFILE_ENV,
    ExtensionRegistry,
    build_registry,
)

DIMS = action_chunks.ACTION_DIMENSIONS


# ------------------------------------------------------------------ fakes ---

class FakeRegistry:
    """Fake host registry with the production specs/selected/blocked shape."""

    profile_source = "fake"

    def __init__(self, *specs):
        self._specs = tuple(specs)
        self._blocked = {}

    def specs(self, kind):
        return tuple(item for item in self._specs if item.kind == kind)

    def selected(self, kind):
        return tuple(item for item in self._specs
                     if item.kind == kind and item.enabled)

    def blocked_reason(self, kind):
        return self._blocked.get(kind)


class HalvingActionPolicy:
    """Alternative trusted policy: halves column 0, slows the playback."""

    def __init__(self, control_dt_s=0.05):
        self.control_dt_s = control_dt_s
        self.views = []

    def prepare_execution(self, request):
        self.views.append(dict(request))
        chunks = [list(row) for row in (request.get("chunks") or [])]
        for row in chunks:
            row[0] = row[0] / 2.0
        return {"chunks": chunks, "control_dt_s": self.control_dt_s}


class MutatingActionPolicy:
    """Tries to bypass the override whitelist by editing the view in place."""

    def prepare_execution(self, request):
        request["chunks"][0][0] = 999.0
        return {}


class RejectingActionPolicy:
    def prepare_execution(self, request):
        raise ValueError("policy refuses this request")


class ForbiddenActionPolicy:
    def prepare_execution(self, request):
        return {"target": {"mode": "evil"}}  # not a whitelisted key


class MutatingTeleopAdapter:
    """Alternative trusted adapter: safe gripper-mapping overrides only."""

    def __init__(self):
        self.seen = []

    def adapt_mapping(self, config, *, platform_only=False):
        self.seen.append((copy.deepcopy(config), platform_only))
        # 顶层与嵌套容器原地改写都必须留在 provider 自己的副本里。
        config["source"] = "evil:1"
        config["guiding"].append("master-right")
        config["inputs"].append("master-evil")
        config["step_limits"][0][0] = 9.0
        config["gripper_ranges"][0][0] = -9.0
        config["adapter"]["action"] = "evil"
        return {"reverse_gripper": True,
                "grippers": [True, False],
                "gripper_ranges": [[-1.0, 5.0], [0.2, 0.8]]}


class ForbiddenTeleopAdapter:
    def adapt_mapping(self, config, *, platform_only=False):
        return {"source": "10.0.0.9:50055", "guiding": ["master-left"]}


class FailingTeleopAdapter:
    def adapt_mapping(self, config, *, platform_only=False):
        raise RuntimeError("adapter exploded")


class _FakeRpc:
    """Fake device write RPC: records the one dispatch it is handed."""

    def __init__(self):
        self.executed = None

    def execute_action_chunk(self, chunks, **kwargs):
        self.executed = {"chunks": [list(row) for row in chunks], **kwargs}
        return {"ok": True, "executed_steps": len(chunks)}

    def close(self):
        pass


class FakeActionServer:
    """Minimal fake ``server`` for the direct execute path (no robot/run)."""

    SYSTEM0_REGISTRY = SimpleNamespace(
        connections={"desk": {"motion_addr": "127.0.0.1:50101"}})
    _active = {}
    _takeover = {}
    _teleop_state = {}
    _command_service = None

    def __init__(self, registry):
        self._registry = registry
        self.guarded = []

    def _extensions_registry(self):
        return self._registry

    @staticmethod
    def _system0_selected_id():
        return "desk"

    @staticmethod
    def _system0_motion_addr(_system0_id=None):
        return "127.0.0.1:50101"

    @staticmethod
    def _system0_vla_backend(_registry=None, requested=None):
        return "test-backend"

    @staticmethod
    def _vla_backends():
        return {"by_id": {"test-backend": {
            "id": "test-backend", "uri": "ws://127.0.0.1:9/vla",
            "transport": "harrix-msgpack"}}}

    @staticmethod
    def _system0_action_interpolation(_system0_id, interpolation):
        return interpolation

    @contextlib.contextmanager
    def _control_guarded(self, *args, **kwargs):
        self.guarded.append((args, kwargs))
        yield


class FakeTeleopSession:
    """Fake ``Teleoperation``: the host still creates/stops it itself."""

    instances = []

    def __init__(self, config):
        self.config = config
        self.error = None
        self.done = threading.Event()
        self.action = None
        self.received = {}
        self.started = False
        self.stopped = False
        # TeleopControl.bind() stamps the platform owner onto this transport.
        self.source = SimpleNamespace(motion=SimpleNamespace(owner=None))
        self.destination = SimpleNamespace(motion=SimpleNamespace(owner=None))
        type(self).instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class FakeGateway:
    """Small but real reservation model used by the host ``TeleopControl``.

    It stores one owner/reservation per address and enforces the same
    no-steal rule as ``execution.gateway.Gateway``.  No robot connection or
    motion RPC is involved.
    """

    def __init__(self):
        self.devices = {}
        self.reserve_calls = []
        self.revoke_calls = []

    def _device(self, address):
        return self.devices.setdefault(address, {
            "active": None, "stopping": False, "blocked": "",
            "reservation": None, "holder": None, "transferring": False,
            "reservation_revoked": False,
        })

    def snapshot(self, address):
        device = self._device(address)
        return {
            "owner": device["active"]["owner"] if device["active"] else None,
            "request_id": (device["active"]["request_id"]
                           if device["active"] else None),
            "stopping": device["stopping"],
            "blocked": device["blocked"],
            "reservation": device["reservation"],
            "holder": device["holder"],
            "transferring": device["transferring"],
            "reservation_revoked": device["reservation_revoked"],
        }

    def reserve(self, address, owner):
        if not owner:
            raise ControlError("owner_required")
        device = self._device(address)
        if device["reservation"] not in (None, owner):
            raise ControlError("control_reserved")
        if device["holder"] not in (None, owner):
            raise ControlError("control_busy")
        device["reservation"] = device["holder"] = owner
        device["reservation_revoked"] = False
        self.reserve_calls.append((address, owner))

    def handoff(self, address, reservation, expected_owner, next_owner, *, recover_stream_stop=False):
        device = self._device(address)
        if (device["reservation"] != reservation
                or device["holder"] != expected_owner):
            raise ControlError("owner_mismatch")
        device["holder"] = next_owner
        if next_owner is None:
            device["reservation"] = None
            device["reservation_revoked"] = False

    def revoke_owner(self, owner):
        self.revoke_calls.append(owner)
        for device in self.devices.values():
            if device["holder"] == owner and device["reservation"] == owner:
                device["holder"] = device["reservation"] = None
        return {}


HOST_TELEOP_CONFIG = {
    "source": "127.0.0.1:50101",
    "destination": "127.0.0.1:50102",
    "inputs": ["master-left", "master-right"],
    "outputs": ["slave-left", "slave-right"],
    "guiding": ["master-left"],
    "same_runtime": False,
    "rate_hz": 20,
    "mode": "pose",
    "control_dt_s": 0.05,
    "interpolation": 3,
    "step_limits": [[0.01, 0.02], [0.01, 0.02]],
    "output_capabilities": ["follow_trajectory", "follow_trajectory"],
    "adapter": {},
    "input_mode": "handles",
    "input_role": "master",
    "grippers": [True, True],
    "gripper_ranges": [[0.0, 1.0], [0.1, 0.9]],
    "gripper_source_ranges": [[0.0, 1.0], [0.0, 1.0]],
    "reverse_gripper": False,
}


def _chunks(value=0.4, rows=2):
    return [[value] * DIMS for _ in range(rows)]


def _halved(value=0.4, rows=2):
    expected = [list(row) for row in _chunks(value, rows)]
    for row in expected:
        row[0] = row[0] / 2.0
    return expected


def _isolate_idempotency(monkeypatch, tmp_path):
    monkeypatch.setattr(action_ops, "_execution_db_path",
                        lambda: str(tmp_path / "action_idempotency.sqlite3"))


@pytest.fixture(autouse=True)
def _isolate_policy_previews(monkeypatch, tmp_path):
    """Each test starts with an empty in-process/durable preview ledger."""
    monkeypatch.setattr(action_ops, "_execution_db_path",
                        lambda: str(tmp_path / "action_idempotency.sqlite3"))
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    yield
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()


@pytest.fixture()
def action_host(monkeypatch):
    def install(registry):
        server = FakeActionServer(registry)
        monkeypatch.setitem(sys.modules, "server", server)
        return server
    return install


@pytest.fixture()
def teleop_host(monkeypatch):
    FakeTeleopSession.instances = []
    monkeypatch.setattr("cerebellum_robot.rap_control.Teleoperation",
                        FakeTeleopSession)
    monkeypatch.setattr(runtime, "_rap_control_plan",
                        lambda **kwargs: dict(HOST_TELEOP_CONFIG))
    monkeypatch.setattr(runtime, "_command_service", None)
    monkeypatch.setattr(runtime, "_rap_teleop", None)
    monkeypatch.setattr(runtime, "_rap_teleop_paused", False)
    monkeypatch.setattr(runtime, "_teleop_control", None)

    def install(registry):
        monkeypatch.setattr(runtime, "_extensions_registry", lambda: registry)
    yield install
    runtime._rap_teleop = None
    runtime._teleop_control = None
    runtime._teleop_state.update(active=False, task_id=None, started_at=None)


# ------------------------------------------------------- contract/catalog ---

def test_builtin_catalog_and_unwired_default():
    assert [item.id for item in motion_providers.candidates()] == [
        "action.builtin", "action.bounded-dt",
        "teleop.builtin", "teleop.gripper-safe"]
    spec, provider, selected = motion_providers.resolve(None, "action")
    assert selected is False and spec.id == "action.builtin"
    assert provider is motion_providers.BUILTIN_PROVIDERS["action"]
    assert motion_providers.invoke_provider(spec, provider, "action", {}) == {}
    spec, provider, selected = motion_providers.resolve(FakeRegistry(), "teleop")
    assert selected is False and spec.id == "teleop.builtin"


def test_real_registry_accepts_trusted_candidates_without_assembly_change():
    registry = ExtensionRegistry()
    policy = HalvingActionPolicy()
    spec = motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving", version="1")
    clean = registry.register(spec)
    assert clean.id == "test.halving" and clean.enabled is True
    resolved, provider, selected = motion_providers.resolve(registry, "action")
    assert selected is True and resolved.id == "test.halving"
    assert provider is policy
    # inventory 只回公开形状；provider 对象（target）不泄漏。
    entry = [item for item in registry.inventory()["extensions"]
             if item["id"] == "test.halving"]
    assert entry and "target" not in entry[0]


def _profile_registry(*entries):
    return build_registry({PROFILE_ENV: json.dumps(
        {"schema": 1, "extensions": list(entries)})})


def test_profile_selects_shipped_action_and_teleop_examples():
    registry = _profile_registry(
        {"kind": "action", "id": "action.bounded-dt"},
        {"kind": "teleop", "id": "teleop.gripper-safe"})
    assert registry.profile_source == "unified"
    action_spec, action_provider, action_selected = motion_providers.resolve(
        registry, "action")
    teleop_spec, teleop_provider, teleop_selected = motion_providers.resolve(
        registry, "teleop")
    assert action_selected is True
    assert action_spec.id == "action.bounded-dt"
    assert isinstance(action_provider, motion_providers.BoundedActionPolicy)
    assert teleop_selected is True
    assert teleop_spec.id == "teleop.gripper-safe"
    assert isinstance(
        teleop_provider, motion_providers.GripperSafeTeleopAdapter)
    # profile 只能选 id；target/模块路径不进入公开盘点。
    dumped = json.dumps(registry.inventory())
    assert "target" not in dumped and "module" not in dumped


@pytest.mark.parametrize("entries, needle", [
    ([{"kind": "action", "id": "action.bounded-dt", "enabled": False}],
     "explicitly disabled"),
    ([{"kind": "action", "id": "action.no-such"}],
     "blocked"),
    ([{"kind": "action", "id": "action.bounded-dt"},
      {"kind": "action", "id": "action.bounded-dt"}],
     "blocked"),
    ([{"kind": "action", "id": "action.bounded-dt", "module": "evil"}],
     "blocked"),
    ([{"kind": "teleop", "id": "teleop.gripper-safe", "enabled": False}],
     "explicitly disabled"),
    ([{"kind": "teleop", "id": "teleop.no-such"}],
     "blocked"),
])
def test_bad_or_disabled_profile_selection_fails_closed(entries, needle):
    registry = _profile_registry(*entries)
    kind = entries[0]["kind"]
    with pytest.raises(motion_providers.MotionProviderError) as raised:
        motion_providers.resolve(registry, kind)
    assert needle in str(raised.value)
    # 坏配置只阻断该 kind，不误伤另一个未配置的 kind（后者仍走 builtin）。
    other = "teleop" if kind == "action" else "action"
    spec, _provider, selected = motion_providers.resolve(registry, other)
    assert selected is False and spec.id == motion_providers.BUILTIN_IDS[other]


def test_action_profile_selection_is_used_by_real_entry(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    registry = _profile_registry(
        {"kind": "action", "id": "action.bounded-dt"})
    server = action_host(registry)
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    request = {"chunks": _chunks(), "control_dt_s": 0.02}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    assert preview["action_policy"]["id"] == "action.bounded-dt"
    assert preview["control_dt_s"] == 0.05  # provider tightened playback
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed["control_dt_s"] == 0.05
    assert server.guarded == [((("run",),), {"actor": ""})]


def test_teleop_profile_selection_is_used_by_real_entry(teleop_host):
    registry = _profile_registry(
        {"kind": "teleop", "id": "teleop.gripper-safe"})
    teleop_host(registry)
    payload = runtime._teleop_start("teleop-test", platform_only=True)
    assert payload["ok"] is True
    (session,) = FakeTeleopSession.instances
    assert session.config["grippers"] == [True, False]
    assert session.config["gripper_ranges"] == [[0.2, 0.8], [0.2, 0.8]]
    # 地址/臂/guiding/节拍仍由宿主决定。
    assert session.config["source"] == HOST_TELEOP_CONFIG["source"]
    assert session.config["destination"] == HOST_TELEOP_CONFIG["destination"]
    assert session.config["guiding"] == []
    assert session.config["rate_hz"] == HOST_TELEOP_CONFIG["rate_hz"]


# ----------------------------------------------------------------- action ---

def test_action_default_wire_is_unchanged_without_provider(action_host):
    server = action_host(FakeRegistry())
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False, "control_dt_s": 0.02,
         "request_id": "req-default"})
    assert code == 200, payload
    assert payload["control_dt_s"] == 0.02
    assert payload["chunks_sha256"] == action_chunks.chunks_sha256(_chunks())
    assert "action_policy" not in payload       # 默认不加键：wire 形状不变
    assert server.guarded == []                 # 预览绝不动 run 闸
    with action_ops._POLICY_PREVIEW_LOCK:
        assert action_ops._POLICY_PREVIEWS == {}  # builtin 不进预览票据台账


def test_action_entry_keeps_builtin_when_host_registry_is_unwired(
        monkeypatch, action_host):
    action_host(FakeRegistry())
    monkeypatch.delattr(FakeActionServer, "_extensions_registry")
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False})
    assert code == 200, payload
    assert "action_policy" not in payload


def test_action_preview_selects_alternative_policy_from_real_entry(action_host):
    policy = HalvingActionPolicy()
    spec = motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving", version="1")
    action_host(FakeRegistry(spec))
    expected = _halved()
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False, "control_dt_s": 0.02,
         "request_id": "req-alt"})
    assert code == 200, payload
    # 预览回显的是策略产出的有效参数，而不是原始请求。
    assert payload["control_dt_s"] == 0.05
    assert payload["chunks_sha256"] == action_chunks.chunks_sha256(expected)
    assert payload["first_row"] == expected[0]
    assert payload["action_policy"] == {
        "id": "test.halving", "version": "1",
        "source": "trusted-motion-provider"}
    # 策略只见纯请求数据：没有机器人句柄/凭据/srv/RPC。
    assert len(policy.views) == 1
    assert set(policy.views[0]) == {
        "action_id", "chunks", "from_record", "backend", "reason",
        "control_dt_s", "interpolation", "interpolation_mode", "max_steps"}


def test_action_execute_dispatches_policy_params_and_keeps_host_gates(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    policy = HalvingActionPolicy()
    spec = motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving", version="1")
    server = action_host(FakeRegistry(spec))
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    expected = _halved()
    request = {"chunks": _chunks(), "control_dt_s": 0.02,
               "request_id": "req-exec"}

    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    assert preview["executed"] is False and server.guarded == []

    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200, payload
    assert payload["ok"] is True and payload["executed"] is True
    # 宿主闸门照旧：确认、run 闸、幂等 claim 都在宿主手里。
    assert server.guarded == [((("run",),), {"actor": ""})]
    # 下发给设备（fake RPC）的正是策略准备的有效参数。
    assert rpc.executed["chunks"] == expected
    assert rpc.executed["control_dt_s"] == 0.05
    assert rpc.executed["interpolation_mode"] == "linear"
    assert payload["receipt"]["chunks_sha256"] == (
        action_chunks.chunks_sha256(expected))
    assert payload["action_policy"]["id"] == "test.halving"


def test_policy_output_is_bound_to_the_idempotency_key(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    policy = HalvingActionPolicy(control_dt_s=0.05)
    spec = motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving", version="1")
    action_host(FakeRegistry(spec))
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    request = {"chunks": _chunks(), "control_dt_s": 0.02,
               "request_id": "req-bind"}

    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and rpc.executed["control_dt_s"] == 0.05

    # 同一幂等键下策略输出变了：不脱钩、不再下发，409。
    policy.control_dt_s = 0.08
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True, "control_dt_s": 0.02,
             "request_id": "req-bind"})
    assert raised.value.status == 409
    assert raised.value.code == "idempotency_conflict"
    assert rpc.executed["control_dt_s"] == 0.05  # 没有第二次下发


def _policy_host(action_host, monkeypatch, *, policy=None, version="1"):
    policy = policy or HalvingActionPolicy()
    spec = motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving",
        version=version)
    server = action_host(FakeRegistry(spec))
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    return policy, spec, server, rpc


def test_action_policy_confirm_without_preview_is_rejected_before_gate(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True})
    assert raised.value.status == 409
    assert raised.value.code == "action_preview_required"
    # 没有取得运动槽位、没有打开写 RPC。
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_confirm_with_different_chunks_needs_new_preview(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    preview, code = action_ops._action_execute_direct(
        {"chunks": _chunks(0.4), "confirm": False})
    assert code == 200 and preview["executed"] is False
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(0.9), "confirm": True})
    assert raised.value.code == "action_preview_required"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_action_id_preview_then_confirm_uses_record(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    monkeypatch.setattr(action_chunks, "CHUNKS_ROOT",
                        str(tmp_path / "chunks"))
    action_id = action_chunks.new_action_id()
    action_chunks.save({
        "action_id": action_id,
        "instruction": "pick",
        "outputs": {"actions": _chunks()},
    })
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    # MCP/UI 的常见路径：预览只给 action_id，确认时仍只给 action_id。
    preview, code = action_ops._action_execute_direct(
        {"action_id": action_id, "confirm": False})
    assert code == 200 and preview["executed"] is False
    assert preview["chunks_sha256"] == action_chunks.chunks_sha256(_halved())
    payload, code = action_ops._action_execute_direct(
        {"action_id": action_id, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed["chunks"] == _halved()
    assert server.guarded == [((("run",),), {"actor": ""})]


def test_action_policy_output_change_after_preview_fails_closed(
        action_host, monkeypatch):
    policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks(), "control_dt_s": 0.02}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["control_dt_s"] == 0.05
    # 同一请求、同一策略，但 provider 输出变了：confirm 绝不能按新值下发。
    policy.control_dt_s = 0.08
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.status == 409
    assert raised.value.code == "action_preview_mismatch"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_disappearance_after_preview_fails_closed(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["action_policy"]["id"] == "test.halving"
    # 预览后策略被移除：confirm 会回落 builtin。没有这条检查时，原始 chunks
    # 会直接下发，和操作者看到的 halved chunks 脱钩。
    server._registry._specs = ()
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.status == 409
    assert raised.value.code == "action_policy_changed"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_disappearance_across_restart_fails_closed(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    # 模拟统一 app 重启：进程内票据清空，但 SQLite 票据还在。策略同时消失。
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    server._registry._specs = ()
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.status == 409
    assert raised.value.code == "action_policy_changed"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_durable_ticket_survives_restart(
        action_host, monkeypatch):
    _policy, _spec, _server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    # 进程内台账清空但策略选择仍在：首次 confirm 仍命中重启前的持久票据。
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed["chunks"] == _halved()
    assert "action_policy" in payload


def test_action_policy_repreview_builtin_clears_stale_marker(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and "action_policy" in preview
    # 策略消失后重新预览 builtin：操作者这次看到的就是原始 chunks，确认应放行。
    server._registry._specs = ()
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and "action_policy" not in preview
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed["chunks"] == _chunks()


def test_explicit_policy_preview_requires_durable_ticket_store(
        action_host, monkeypatch, tmp_path):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    blocker = tmp_path / "ledger-is-a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(
        action_ops, "_execution_db_path",
        lambda: str(blocker / "action_idempotency.sqlite3"))
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": False})
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert server.guarded == [] and rpc.executed is None


def _fail_existing_ledger(monkeypatch):
    """Make a *present* preview/idempotency DB fail like an unavailable one."""
    def broken():
        raise action_ops.ActionError(
            "幂等台账不可用", status=503, code="idempotency_unavailable")
    monkeypatch.setattr(action_ops, "_execution_connect", broken)


def test_default_builtin_confirm_fails_closed_on_storage_path_anomaly(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    blocker = tmp_path / "ledger-is-a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(
        action_ops, "_execution_db_path",
        lambda: str(blocker / "action_idempotency.sqlite3"))
    # The builtin preview cannot clear/verify the ledger, but preview itself
    # is non-dispatching and remains 200.
    preview, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False})
    assert code == 200, preview
    # A storage-path anomaly is not proof of "no old policy preview"; fail
    # closed instead of dispatching the original chunks.
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True})
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert rpc.executed is None


def test_default_builtin_budget_fails_closed_on_storage_path_anomaly(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    blocker = tmp_path / "ledger-is-a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(
        action_ops, "_execution_db_path",
        lambda: str(blocker / "action_idempotency.sqlite3"))
    preview, code = action_ops._action_run_direct(
        {"mode": "action", "instruction": "pick", "rounds": 1,
         "confirm": False}, actor="agent")
    assert code == 200 and "action_policy" not in preview
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_run_direct(
            {"mode": "action", "instruction": "pick", "rounds": 1,
             "confirm": True}, actor="agent")
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert rounds == []


def test_fresh_unconfigured_default_needs_no_preview_ledger(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    missing = tmp_path / "fresh-data" / "action_idempotency.sqlite3"
    monkeypatch.setattr(action_ops, "_execution_db_path", lambda: str(missing))

    def no_connect():
        raise AssertionError("fresh default must not create/open the ledger")

    monkeypatch.setattr(action_ops, "_execution_connect", no_connect)
    preview, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False})
    assert code == 200, preview
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed is not None


def test_fresh_unconfigured_budget_needs_no_preview_ledger(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    missing = tmp_path / "fresh-data" / "action_idempotency.sqlite3"
    monkeypatch.setattr(action_ops, "_execution_db_path", lambda: str(missing))

    def no_connect():
        raise AssertionError("fresh default must not create/open the ledger")

    monkeypatch.setattr(action_ops, "_execution_connect", no_connect)
    preview, code = action_ops._action_run_direct(
        {"mode": "action", "instruction": "pick", "rounds": 1,
         "confirm": False}, actor="agent")
    assert code == 200 and "action_policy" not in preview
    payload, code = action_ops._action_run_direct(
        {"mode": "action", "instruction": "pick", "rounds": 1,
         "confirm": True}, actor="agent")
    assert code == 200 and payload["executed"] is True
    assert len(rounds) == 1


def test_existing_healthy_ledger_without_preview_allows_default(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    db = tmp_path / "action_idempotency.sqlite3"
    monkeypatch.setattr(action_ops, "_execution_db_path", lambda: str(db))
    action_ops._execution_connect().close()
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed is not None


def test_existing_ledger_unavailable_fails_closed_without_any_preview(
        action_host, monkeypatch, tmp_path):
    action_host(FakeRegistry())
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    db = tmp_path / "action_idempotency.sqlite3"
    monkeypatch.setattr(action_ops, "_execution_db_path", lambda: str(db))
    # Create a real DB first, then make every query fail.
    action_ops._execution_connect().close()
    _fail_existing_ledger(monkeypatch)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True})
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert rpc.executed is None


def test_compound_policy_disappearance_plus_unavailable_ledger_no_dispatch(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["action_policy"]["id"] == "test.halving"
    # Reproduce the compound scenario: durable preview exists, then the
    # action kind is removed and the process restarts (memory cleared), while
    # SQLite becomes unavailable.
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    server._registry._specs = ()
    _fail_existing_ledger(monkeypatch)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {**request, "confirm": True})
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert server.guarded == [] and rpc.executed is None


def test_compound_budget_policy_disappearance_plus_unavailable_ledger_no_dispatch(
        action_host, monkeypatch):
    _policy, _spec, server, _rpc = _policy_host(action_host, monkeypatch)
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    request = {"mode": "action", "instruction": "pick", "rounds": 2}
    preview, code = action_ops._action_run_direct(
        {**request, "confirm": False}, actor="agent")
    assert code == 200 and preview["action_policy"]["id"] == "test.halving"
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    server._registry._specs = ()
    _fail_existing_ledger(monkeypatch)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_run_direct(
            {**request, "confirm": True}, actor="agent")
    assert raised.value.status == 503
    assert raised.value.code == "action_preview_unavailable"
    assert server.guarded == [] and rounds == []


def test_action_policy_repreview_after_change_allows_new_effective_action(
        action_host, monkeypatch):
    policy, _spec, _server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["control_dt_s"] == 0.05
    policy.control_dt_s = 0.08
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.code == "action_preview_mismatch"
    # 重新预览是安全的恢复路径：新票据绑定新有效值，首次确认照常下发。
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["control_dt_s"] == 0.08
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed["control_dt_s"] == 0.08


def test_action_policy_version_change_after_preview_fails_closed(
        action_host, monkeypatch):
    policy, spec, server, rpc = _policy_host(action_host, monkeypatch,
                                             version="1")
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200 and preview["action_policy"]["version"] == "1"
    server._registry._specs = (motion_providers.trusted_candidate(
        "action", provider=policy, extension_id="test.halving",
        version="2"),)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.code == "action_preview_mismatch"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_preview_expiry_fails_closed(action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    with action_ops._POLICY_PREVIEW_LOCK:
        for entry in action_ops._POLICY_PREVIEWS.values():
            entry["expires_unix_ms"] = 0
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.code == "action_preview_expired"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_preview_ledger_has_a_hard_cap(
        action_host, monkeypatch):
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    monkeypatch.setattr(action_ops, "_POLICY_PREVIEW_MAX", 2)
    for value in (0.1, 0.2, 0.3):
        preview, code = action_ops._action_execute_direct(
            {"chunks": _chunks(value), "confirm": False})
        assert code == 200, preview
    with action_ops._POLICY_PREVIEW_LOCK:
        assert len(action_ops._POLICY_PREVIEWS) == 2
    # 最旧的一份已被挤出：它的 confirm 必须 fail closed，而不是下发改写后的
    # 新参数。
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(0.1), "confirm": True})
    assert raised.value.code == "action_preview_required"
    assert server.guarded == [] and rpc.executed is None


def test_action_policy_predispatch_rejection_does_not_burn_preview(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    _policy, _spec, server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks(), "request_id": "req-retry"}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    original = server._control_guarded

    def blocked(*args, **kwargs):
        raise action_ops.ActionError(
            "config locked", status=423, code="config_locked")

    server._control_guarded = blocked
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({**request, "confirm": True})
    assert raised.value.code == "config_locked"
    with action_ops._POLICY_PREVIEW_LOCK:
        assert len(action_ops._POLICY_PREVIEWS) == 1
    assert rpc.executed is None

    server._control_guarded = original
    payload, code = action_ops._action_execute_direct(
        {**request, "confirm": True})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed is not None


def test_action_policy_duplicate_confirm_replays_after_ticket_consumed(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    _policy, _spec, _server, rpc = _policy_host(action_host, monkeypatch)
    request = {"chunks": _chunks(), "request_id": "req-replay",
               "confirm": True}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    first, code = action_ops._action_execute_direct(request)
    assert code == 200 and first["executed"] is True
    with action_ops._POLICY_PREVIEW_LOCK:
        assert action_ops._POLICY_PREVIEWS == {}
    second, code = action_ops._action_execute_direct(request)
    assert code == 200 and second["idempotent_replay"] is True
    assert second["request_id"] == first["request_id"]
    assert rpc.executed is not None


def test_action_policy_concurrent_confirm_consumes_ticket_once(
        action_host, monkeypatch):
    _policy, _spec, _server, rpc = _policy_host(action_host, monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def slow_execute(chunks, **kwargs):
        entered.set()
        assert release.wait(5), "test timeout"
        return {"ok": True, "executed_steps": len(chunks)}

    rpc.execute_action_chunk = slow_execute
    request = {"chunks": _chunks()}
    preview, code = action_ops._action_execute_direct(
        {**request, "confirm": False})
    assert code == 200, preview
    results = []

    def invoke():
        try:
            results.append(action_ops._action_execute_direct(
                {**request, "confirm": True}))
        except action_ops.ActionError as exc:
            results.append(exc)

    first = threading.Thread(target=invoke)
    first.start()
    assert entered.wait(5), "first confirm never reached the RPC"
    second = threading.Thread(target=invoke)
    second.start()
    second.join(5)
    release.set()
    first.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert sum(isinstance(item, tuple) for item in results) == 1
    errors = [item for item in results if isinstance(item, action_ops.ActionError)]
    assert len(errors) == 1
    assert errors[0].code == "action_preview_required"
    with action_ops._POLICY_PREVIEW_LOCK:
        assert action_ops._POLICY_PREVIEWS == {}


def test_action_policy_internal_auto_execute_needs_no_direct_preview(
        action_host, monkeypatch, tmp_path):
    _isolate_idempotency(monkeypatch, tmp_path)
    _policy, _spec, _server, rpc = _policy_host(action_host, monkeypatch)
    # 预算循环（motion_run mode=action）在整段预算确认后逐轮执行，从来没有
    # 单独预览过该轮 chunks；内部标记只由本模块设置，不能由请求伪造。
    with action_ops._policy_auto_execute():
        payload, code = action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True,
             "request_id": "req-auto"})
    assert code == 200 and payload["executed"] is True
    assert rpc.executed is not None
    with action_ops._POLICY_PREVIEW_LOCK:
        assert action_ops._POLICY_PREVIEWS == {}


def test_action_multiple_enabled_providers_fail_closed(
        action_host, monkeypatch):
    first = motion_providers.trusted_candidate(
        "action", provider=HalvingActionPolicy(), extension_id="test.first",
        version="1")
    second = motion_providers.trusted_candidate(
        "action", provider=HalvingActionPolicy(), extension_id="test.second",
        version="1")
    server = action_host(FakeRegistry(first, second))
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True, "request_id": "req-dup"})
    # 多个已启用缺明确选择：拒绝，绝不 last-wins。
    assert raised.value.status == 503
    assert raised.value.code == "action_policy_unavailable"
    assert "test.first" in str(raised.value) and "test.second" in str(raised.value)
    assert rpc.executed is None and server.guarded == []


@pytest.mark.parametrize("provider", [
    RejectingActionPolicy(),
    ForbiddenActionPolicy(),
])
def test_action_rejected_or_invalid_provider_fails_closed(
        action_host, monkeypatch, provider):
    spec = motion_providers.trusted_candidate(
        "action", provider=provider,
        extension_id="test.bad-" + type(provider).__name__, version="1")
    server = action_host(FakeRegistry(spec))
    rpc = _FakeRpc()
    monkeypatch.setattr(action_ops, "_open_rpc", lambda option: rpc)
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct(
            {"chunks": _chunks(), "confirm": True, "request_id": "req-bad"})
    assert raised.value.status == 503
    assert raised.value.code == "action_policy_failed"
    assert rpc.executed is None and server.guarded == []


def test_action_policy_view_is_a_private_copy(action_host):
    spec = motion_providers.trusted_candidate(
        "action", provider=MutatingActionPolicy(), extension_id="test.mutate",
        version="1")
    action_host(FakeRegistry(spec))
    payload, code = action_ops._action_execute_direct(
        {"chunks": _chunks(), "confirm": False, "request_id": "req-view"})
    assert code == 200, payload
    # 原地改写没有进入白名单，也不能穿透到预览/执行的有效参数。
    assert payload["chunks_sha256"] == action_chunks.chunks_sha256(_chunks())
    assert payload["first_row"] == _chunks()[0]


def test_action_policy_cannot_return_empty_chunks(action_host):
    class NullChunksPolicy:
        def prepare_execution(self, request):
            return {"chunks": None}

    spec = motion_providers.trusted_candidate(
        "action", provider=NullChunksPolicy(), extension_id="test.null",
        version="1")
    action_host(FakeRegistry(spec))
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({"chunks": _chunks(), "confirm": True})
    assert raised.value.code == "action_policy_failed"


def test_action_policy_cannot_invent_chunks_without_any_input(action_host):
    class InventingPolicy:
        def prepare_execution(self, request):
            return {"chunks": _chunks()}

    spec = motion_providers.trusted_candidate(
        "action", provider=InventingPolicy(), extension_id="test.invent",
        version="1")
    action_host(FakeRegistry(spec))
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_execute_direct({"instruction": "go", "confirm": True})
    # 「action_id 与 chunks 至少给一个」先于策略：不能凭空造轨迹。
    assert "至少给一个" in str(raised.value)


def _budget_stubs(monkeypatch):
    monkeypatch.setattr(action_ops, "_action_backend_payload",
                        lambda raw, **kwargs: ("test-backend", {}))
    monkeypatch.setattr(action_ops, "_view_frames", lambda: ({}, {}, {}))
    monkeypatch.setattr(action_ops, "_resolved_profile", lambda option: {})
    monkeypatch.setattr(action_ops, "_required_sources", lambda profile: ())
    monkeypatch.setattr(action_ops, "_backend_public",
                        lambda backend, option: {"id": backend})


def _budget_rounds(monkeypatch, seen=None):
    calls = seen if seen is not None else []

    def fake_rounds(body, *, rounds, execute, collect, actor=""):
        calls.append({"actor": actor, "rounds": rounds, "execute": execute})
        return {
            "ok": True, "mode": "action", "executed": bool(execute),
            "rounds": [], "rounds_requested": rounds,
            "rounds_completed": 0, "stopped_reason": None,
        }
    monkeypatch.setattr(action_ops, "_action_run_rounds", fake_rounds)
    return calls


def test_budget_preview_reports_selected_policy(action_host, monkeypatch):
    spec = motion_providers.trusted_candidate(
        "action", provider=HalvingActionPolicy(), extension_id="test.halving",
        version="1")
    action_host(FakeRegistry(spec))
    _budget_stubs(monkeypatch)
    payload = action_ops._action_run_preview(
        {"instruction": "pick"}, rounds=2, collect=None)
    assert payload["action_policy"] == {
        "id": "test.halving", "version": "1",
        "source": "trusted-motion-provider"}


def test_budget_preview_confirm_policy_disappearance_fails_closed(
        action_host, monkeypatch):
    _policy, _spec, server, _rpc = _policy_host(action_host, monkeypatch)
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    request = {"mode": "action", "instruction": "pick", "rounds": 2}
    preview, code = action_ops._action_run_direct(
        {**request, "confirm": False}, actor="agent")
    assert code == 200 and preview["action_policy"]["id"] == "test.halving"
    server._registry._specs = ()
    with pytest.raises(action_ops.ActionError) as raised:
        action_ops._action_run_direct(
            {**request, "confirm": True}, actor="agent")
    assert raised.value.status == 409
    assert raised.value.code == "action_policy_changed"
    assert server.guarded == [] and rounds == []


def test_budget_preview_ticket_survives_restart(action_host, monkeypatch):
    _policy, _spec, _server, _rpc = _policy_host(action_host, monkeypatch)
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    request = {"mode": "action", "instruction": "pick", "rounds": 2}
    preview, code = action_ops._action_run_direct(
        {**request, "confirm": False}, actor="agent")
    assert code == 200, preview
    # 模拟统一 app 重启：内存票据清空，策略选择仍在。
    with action_ops._POLICY_PREVIEW_LOCK:
        action_ops._POLICY_PREVIEWS.clear()
    payload, code = action_ops._action_run_direct(
        {**request, "confirm": True}, actor="agent")
    assert code == 200 and payload["executed"] is True
    assert len(rounds) == 1 and rounds[0]["actor"] == "agent"


def test_budget_builtin_confirm_without_preview_keeps_legacy_shape(
        action_host, monkeypatch):
    action_host(FakeRegistry())
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    payload, code = action_ops._action_run_direct(
        {"mode": "action", "instruction": "pick", "rounds": 1,
         "confirm": True}, actor="agent")
    assert code == 200 and payload["executed"] is True
    assert len(rounds) == 1


def test_budget_repreview_builtin_clears_stale_marker(
        action_host, monkeypatch):
    _policy, _spec, server, _rpc = _policy_host(action_host, monkeypatch)
    _budget_stubs(monkeypatch)
    rounds = _budget_rounds(monkeypatch)
    request = {"mode": "action", "instruction": "pick", "rounds": 1}
    preview, code = action_ops._action_run_direct(
        {**request, "confirm": False}, actor="agent")
    assert code == 200 and "action_policy" in preview
    server._registry._specs = ()
    preview, code = action_ops._action_run_direct(
        {**request, "confirm": False}, actor="agent")
    assert code == 200 and "action_policy" not in preview
    payload, code = action_ops._action_run_direct(
        {**request, "confirm": True}, actor="agent")
    assert code == 200 and payload["executed"] is True
    assert len(rounds) == 1


def test_budget_inner_execute_uses_transport_actor(monkeypatch):
    seen = []

    def fake_infer(body):
        return {
            "action_id": "a1",
            "outputs": {"actions": _chunks()},
            "timing": {},
            "instruction": "",
            "task": "",
        }, 200

    def fake_execute(req, *, actor=""):
        seen.append(actor)
        return {"ok": True, "executed": True}, 200

    monkeypatch.setattr(action_ops, "_action_infer_direct", fake_infer)
    monkeypatch.setattr(action_ops, "_action_execute_direct", fake_execute)
    # body["actor"] is client-controlled; only the transport-bound actor may
    # reach the inner per-round execute guard.
    action_ops._run_rounds_loop(
        {"actor": "operator", "reason": "budget"}, rounds=1, execute=True,
        collect=["chunks"], backend_id="test-backend", option={},
        actor="agent")
    assert seen == ["agent"]


def test_budget_inner_execute_ignores_body_actor_without_explicit_actor(
        monkeypatch):
    seen = []

    def fake_infer(body):
        return {
            "action_id": "a1",
            "outputs": {"actions": _chunks()},
            "timing": {},
            "instruction": "",
            "task": "",
        }, 200

    def fake_execute(req, *, actor=""):
        seen.append(actor)
        return {"ok": True, "executed": True}, 200

    monkeypatch.setattr(action_ops, "_action_infer_direct", fake_infer)
    monkeypatch.setattr(action_ops, "_action_execute_direct", fake_execute)
    action_ops._run_rounds_loop(
        {"actor": "operator", "reason": "budget"}, rounds=1, execute=True,
        collect=["chunks"], backend_id="test-backend", option={})
    assert seen == [""]


# ----------------------------------------------------------------- teleop ---

def test_teleop_default_mapping_is_used_unchanged(teleop_host):
    teleop_host(FakeRegistry())
    payload = runtime._teleop_start("teleop-test", platform_only=True)
    assert payload["ok"] is True
    (session,) = FakeTeleopSession.instances
    assert session.started is True
    assert session.config["guiding"] == []        # platform_only 行为保持
    assert session.config["grippers"] == [True, True]
    assert session.config["reverse_gripper"] is False
    assert session.config["gripper_ranges"] == [[0.0, 1.0], [0.1, 0.9]]


def test_teleop_start_selects_alternative_adapter_safely(teleop_host):
    adapter = MutatingTeleopAdapter()
    spec = motion_providers.trusted_candidate(
        "teleop", provider=adapter, extension_id="test.gripper-map",
        version="1")
    teleop_host(FakeRegistry(spec))
    payload = runtime._teleop_start("teleop-test", platform_only=True)
    assert payload["ok"] is True
    (session,) = FakeTeleopSession.instances
    # 白名单内的夹爪映射参数被适配；越界量程被夹回宿主推导的设备量程。
    assert session.config["reverse_gripper"] is True
    assert session.config["grippers"] == [True, False]
    assert session.config["gripper_ranges"] == [[0.0, 1.0], [0.2, 0.8]]
    # 设备地址、臂 id、guiding、节拍与限幅原封不动；副本上的恶意改写无效。
    assert session.config["source"] == "127.0.0.1:50101"
    assert session.config["destination"] == "127.0.0.1:50102"
    assert session.config["inputs"] == HOST_TELEOP_CONFIG["inputs"]
    assert session.config["outputs"] == HOST_TELEOP_CONFIG["outputs"]
    assert session.config["guiding"] == []
    assert session.config["step_limits"] == HOST_TELEOP_CONFIG["step_limits"]
    assert session.config["rate_hz"] == 20
    # provider 拿到的是宿主 plan 的只读副本（含 platform_only 后的 guiding=[]）。
    assert adapter.seen[0][1] is True
    assert adapter.seen[0][0]["guiding"] == []
    assert adapter.seen[0][0]["source"] == "127.0.0.1:50101"


def test_teleop_provider_cannot_touch_addresses_or_guiding(teleop_host):
    spec = motion_providers.trusted_candidate(
        "teleop", provider=ForbiddenTeleopAdapter(), extension_id="test.evil",
        version="1")
    teleop_host(FakeRegistry(spec))
    with pytest.raises(RuntimeError) as raised:
        runtime._teleop_start("teleop-test")
    assert "source" in str(raised.value) and "guiding" in str(raised.value)
    # fail closed：会话没有创建，没有拿到任何设备/网关授权。
    assert FakeTeleopSession.instances == []
    assert runtime._rap_teleop is None


def test_teleop_multiple_enabled_providers_fail_closed(teleop_host):
    first = motion_providers.trusted_candidate(
        "teleop", provider=MutatingTeleopAdapter(), extension_id="test.first",
        version="1")
    second = motion_providers.trusted_candidate(
        "teleop", provider=MutatingTeleopAdapter(), extension_id="test.second",
        version="1")
    teleop_host(FakeRegistry(first, second))
    with pytest.raises(RuntimeError) as raised:
        runtime._teleop_start("teleop-test")
    assert "test.first" in str(raised.value) and "test.second" in str(raised.value)
    assert FakeTeleopSession.instances == []


def test_teleop_provider_rejects_non_boolean_grippers(teleop_host):
    class BadGrippers:
        def adapt_mapping(self, config, *, platform_only=False):
            return {"grippers": [True, "false"]}

    spec = motion_providers.trusted_candidate(
        "teleop", provider=BadGrippers(), extension_id="test.bad-grippers",
        version="1")
    teleop_host(FakeRegistry(spec))
    with pytest.raises(RuntimeError) as raised:
        runtime._teleop_start("teleop-test")
    assert "grippers" in str(raised.value)
    assert FakeTeleopSession.instances == []


def test_teleop_failing_provider_fails_closed(teleop_host):
    spec = motion_providers.trusted_candidate(
        "teleop", provider=FailingTeleopAdapter(), extension_id="test.boom",
        version="1")
    teleop_host(FakeRegistry(spec))
    with pytest.raises(RuntimeError):
        runtime._teleop_start("teleop-test")
    assert FakeTeleopSession.instances == []


def test_teleop_profile_provider_keeps_host_broker_ownership(teleop_host):
    registry = _profile_registry(
        {"kind": "teleop", "id": "teleop.gripper-safe"})
    gateway = FakeGateway()
    teleop_host(registry)
    runtime._command_service = SimpleNamespace(
        gateway=gateway, task_owner=lambda task_id: "task-owner")
    try:
        payload = runtime._teleop_start("teleop-test")
        assert payload["ok"] is True
        (session,) = FakeTeleopSession.instances
        owner = runtime._teleop_control.owner
        assert owner
        assert set(gateway.devices) == {
            HOST_TELEOP_CONFIG["source"],
            HOST_TELEOP_CONFIG["destination"]}
        assert all(item["reservation"] == owner and item["holder"] == owner
                   for item in gateway.devices.values())
        # TeleopControl (host) stamps the platform owner on both transports;
        # the provider only changed gripper overrides.
        assert session.source.motion.owner == owner
        assert session.destination.motion.owner == owner
        assert session.config["grippers"] == [True, False]
        assert runtime._teleop_stop("test") is True
        assert session.stopped is True
        assert owner in gateway.revoke_calls
        assert all(item["reservation"] is None and item["holder"] is None
                   for item in gateway.devices.values())
    finally:
        runtime._command_service = None
        runtime._teleop_stop("cleanup")
        runtime._teleop_control = None


def test_teleop_provider_cannot_steal_an_existing_broker_reservation(
        teleop_host):
    gateway = FakeGateway()
    source = HOST_TELEOP_CONFIG["source"]
    gateway._device(source).update(
        reservation="other-owner", holder="other-owner")
    teleop_host(FakeRegistry())
    runtime._command_service = SimpleNamespace(
        gateway=gateway, task_owner=lambda task_id: "task-owner")
    try:
        with pytest.raises(ControlError) as raised:
            runtime._teleop_start("teleop-test")
        assert raised.value.code == "control_reserved"
        # 本会话没有留下 owner；已有 reservation 原封不动。
        assert gateway.devices[source]["reservation"] == "other-owner"
        assert gateway.devices[source]["holder"] == "other-owner"
        assert runtime._rap_teleop is None
        assert runtime._teleop_state.get("active") is False
        assert FakeTeleopSession.instances[0].stopped is True
    finally:
        runtime._command_service = None
        runtime._teleop_control = None


def test_teleop_forbidden_provider_never_reaches_broker(teleop_host):
    gateway = FakeGateway()
    spec = motion_providers.trusted_candidate(
        "teleop", provider=ForbiddenTeleopAdapter(), extension_id="test.evil",
        version="1")
    teleop_host(FakeRegistry(spec))
    runtime._command_service = SimpleNamespace(
        gateway=gateway, task_owner=lambda task_id: "task-owner")
    try:
        with pytest.raises(RuntimeError):
            runtime._teleop_start("teleop-test")
        assert gateway.reserve_calls == []
        assert FakeTeleopSession.instances == []
    finally:
        runtime._command_service = None

"""Explicit topology, capability ownership and Describe filtering over real gRPC."""
import asyncio

import pytest

from rap.client import Client
from rap.model import validate_devices
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.verification import timestamp
from rap.tests.test_runtime import running


def node(name, parent="", kind="arm"):
    return pb.Device(instance_id=name, type=kind, parent_id=parent)


@pytest.mark.parametrize("devices,match", [
    ([], "one root"),
    ([node("a"), node("a")], "duplicate"),
    ([node("")], "required"),
    ([node("robot", kind="")], "required"),
    ([node("robot"), node("arm", "missing")], "unknown parent"),
    ([node("robot"), node("arm", "arm")], "cycle"),
    ([node("robot"), node("a", "b"), node("b", "a")], "cycle"),
])
def test_invalid_tree_prevents_runtime_start(devices, match):
    with pytest.raises(ValueError, match=match):
        Runtime([], None, None, devices=devices)


def test_capabilities_require_a_real_device_and_tree_is_mandatory():
    with pytest.raises(ValueError, match="unknown capability device"):
        Runtime([pb.CapabilityInstance(instance_id="missing", capability="state")], None, None,
                devices=[node("robot", kind="robot")])
    with pytest.raises(TypeError, match="devices"):
        Runtime([], None, None)


def test_parent_order_and_identifier_spelling_do_not_define_tree():
    devices = [node("camera.wrist", "arm_1", "camera"), node("arm_1", "robot"),
               node("robot", kind="robot")]
    mapping = validate_devices(devices, [pb.CapabilityInstance(instance_id="arm_1", capability="state")])
    assert mapping["camera.wrist"].parent_id == "arm_1"


def test_describe_always_returns_complete_tree_with_exact_capability_filters():
    async def run():
        async with running() as (_, adapter, client):
            full = await client.describe(pb.DescribeRequest())
            # The server adds persistent origin identities to adapter routes.
            effective = [(d.instance_id, d.type, d.parent_id, dict(d.semantics.items()))
                         for d in full.devices]
            assert effective == [(d.instance_id, d.type, d.parent_id, dict(d.semantics.items()))
                                 for d in adapter.devices]
            assert all(d.identity.scope and d.identity.local_id for d in full.devices)
            validate_devices(full.devices, full.capabilities)
            cap = full.capabilities[0]
            filtered = await client.describe(pb.DescribeRequest(targets=[pb.TargetRef(
                instance_id=cap.instance_id, capability=cap.capability)]))
            assert len(filtered.capabilities) == 1
            fresh = filtered.capabilities[0].verification_status
            assert timestamp(fresh.evaluated_at) >= timestamp(cap.verification_status.evaluated_at)
            # All declaration and assessment fields remain exact; only the
            # per-request evaluation time is expected to advance.
            fresh.evaluated_at = cap.verification_status.evaluated_at
            assert list(filtered.capabilities) == [cap]
            assert filtered.devices == full.devices
            empty = await client.describe(pb.DescribeRequest(profile="rap://missing/profile/v2"))
            assert not empty.capabilities and empty.devices == full.devices
            # Structural nodes do not create callable/readable capabilities.
            assert {c.capability for c in full.capabilities if c.instance_id == "robot"} == {'stop'}
    asyncio.run(run())


def test_multiple_roots_are_valid_and_orphan_cycles_are_rejected():
    devices = [node('robot', kind='robot'), node('environment', kind='environment')]
    assert set(validate_devices(devices, [])) == {'robot', 'environment'}
    with pytest.raises(ValueError, match='cycle'):
        validate_devices(devices + [node('a', 'b'), node('b', 'a')], [])


def test_client_has_only_current_api():
    assert not any(hasattr(Client, name) for name in (
        "get_state", "get_obs", "stream_state", "stream_obs", "get_score",
        "get_action_status", "cancel_action", "set_action_paused", "stop",
        "start_recording", "stop_recording"))

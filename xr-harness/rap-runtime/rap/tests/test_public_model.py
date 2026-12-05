"""Contract identity and meaningful failure modes, over the actual v3 router."""

import pytest

from rap.tests.support.mock import MockAdapter
from rap.contracts import Catalogue, declare
from rap.io import CapabilityIO
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime


def test_uri_collision_cannot_silently_change_units():
    cap = MockAdapter().capabilities[0]
    original = declare(cap)
    cap.definition.semantics['position_unit'] = 'm'
    changed = declare(cap)
    catalogue = Catalogue()
    catalogue.add(original)
    with pytest.raises(ValueError, match='different bodies'):
        catalogue.add(changed)


def test_native_reader_binding_identifies_backend_without_splitting_batch_handler():
    class OtherReader(MockAdapter):
        pass
    bound = []
    for backend in (MockAdapter(), OtherReader()):
        runtime = Runtime(backend.capabilities, backend, backend, devices=backend.devices)
        io = CapabilityIO(runtime)
        cap = io.capabilities['axis1.state']
        assert cap.binding.implementation == type(backend).__module__ + '.' + type(backend).__qualname__
        assert io.bindings['axis1.state'].read == io.bindings['axis2.state'].read
        assert io.bindings['axis1.state'].read == runtime.read
        bound.append(cap)
    assert bound[0].contract == bound[1].contract
    assert bound[0].binding_digest != bound[1].binding_digest


def test_resources_are_not_forced_to_be_hardware_nodes():
    adapter = MockAdapter()
    adapter.resources = [pb.ControlResource(key='motor-bus', identity=pb.Identity(
        scope='robot-serial-1', local_id='bus-1'), authority='local', sharing='exclusive')]
    adapter.capabilities[0].resources[:] = ['motor-bus']
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)
    io = CapabilityIO(runtime)
    assert 'motor-bus' in io.public_model.resources
    assert 'motor-bus' not in runtime.devices
    io.reserve(['axis1.set_position'], 'first')
    with pytest.raises(Exception, match='resource busy'):
        io.reserve(['axis2.set_position'], 'second')


def test_origin_identity_survives_route_and_display_parent_change():
    adapter = MockAdapter()
    original = pb.Identity(scope='sensor-serial-1', local_id='imager')
    camera = next(d for d in adapter.devices if d.instance_id == 'camera')
    camera.identity.CopyFrom(original)
    camera.instance_id, camera.parent_id = 'new-camera-route', 'axis1'
    adapter.capabilities[-1].instance_id = camera.instance_id
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices)
    io = CapabilityIO(runtime)
    assert io.public_model.devices[camera.instance_id].identity == original
    assert io.capabilities['new-camera-route.rgb'].identity.scope == 'sensor-serial-1'

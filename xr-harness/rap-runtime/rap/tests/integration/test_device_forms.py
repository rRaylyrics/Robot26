"""Canonical entity names and role-free declarations across backends."""
import re

import pytest

from rap.adapters.common.arm_group import members
from rap.adapters.common.device_forms import ARM_GROUP_SEMANTICS, group_devices
from rap.protocol import rap_pb2 as pb

SIDES = {'left', 'right'}


def check_arm_form(devices, *, backend):
    """One arm group; arms are its children; side is declared, not named."""
    by_id = {device.instance_id: device for device in devices}
    groups = [device for device in devices if device.instance_id == 'arm']
    arms = [device for device in devices if device.type == 'arm']
    assert len(groups) == 1, f'{backend}: expected exactly one arm group node'
    assert groups[0].type == 'group' and groups[0].parent_id == 'robot'
    assert dict(groups[0].semantics.items()) == {
        key: ARM_GROUP_SEMANTICS[key] for key in ARM_GROUP_SEMANTICS}
    for arm in arms:
        assert arm.parent_id == 'arm', (
            f'{backend}: arm {arm.instance_id!r} must be a child of the arm group, '
            f'not {arm.parent_id!r}')
        semantics = dict(arm.semantics.items())
        assert semantics.get('side') in SIDES, (
            f'{backend}: arm {arm.instance_id!r} must declare semantics.side')
    for device in devices:
        if device.type != 'gripper':
            continue
        assert by_id[device.parent_id].type == 'arm'
        semantics = dict(device.semantics.items())
        assert semantics.get('side') in SIDES, (
            f'{backend}: gripper {device.instance_id!r} must declare semantics.side')
    offenders = sorted(device.instance_id for device in devices
                       if device.instance_id in SIDES)
    assert not offenders, (
        f'{backend}: bare side used as a device name: {offenders}; '
        'name the entity by its kind and declare the side in semantics')


#: Tokens that describe an attribute and must never become an entity name.
ATTRIBUTE_TOKENS = {'left', 'right', 'master', 'slave'}
NAMED_KINDS = {'arm', 'gripper', 'camera', 'joystick', 'microphone', 'speaker', 'axis'}


def check_attribute_names_and_role_free_bodies(devices, capabilities, *, backend):
    """No side/role token is an entity name; no role is baked into a capability."""
    for device in devices:
        if device.type not in NAMED_KINDS:
            continue
        parts = set(re.split(r'[._/-]', device.instance_id.lower()))
        assert not (parts & ATTRIBUTE_TOKENS), (
            f'{backend}: {device.instance_id!r} uses an attribute as its name')
    for capability in capabilities:
        semantics = dict(capability.definition.semantics.items())
        assert 'arm_role' not in semantics, (
            f'{backend}: {capability.instance_id}.{capability.capability} still declares arm_role')


def test_declared_adapters_name_entities_by_kind_and_declare_no_role():
    from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
    from rap.tests.support.mock import MockAdapter
    from rap.adapters.robodojo.adapter import RoboDojoAdapter

    robodojo = RoboDojoAdapter(FakeWorker())
    mock = MockAdapter()
    subjects = [
        ('robodojo', robodojo.devices, robodojo.capabilities),
        ('mock', mock.devices, mock.capabilities),
    ]
    for backend, devices, capabilities in subjects:
        check_attribute_names_and_role_free_bodies(devices, capabilities, backend=backend)
        if any(device.type == 'arm' for device in devices):
            check_arm_form(devices, backend=backend)


def test_group_devices_is_idempotent_and_guards_the_reserved_id():
    devices = [pb.Device(instance_id='robot', type='robot'),
               pb.Device(instance_id='arm_a', type='arm', parent_id='robot')]
    group_devices(devices)
    group_devices(devices)  # the optional ArmGroup policy calls it a second time
    assert [device.instance_id for device in devices] == ['robot', 'arm_a', 'arm']
    assert devices[1].parent_id == 'arm'

    squatter = [pb.Device(instance_id='robot', type='robot'),
                pb.Device(instance_id='arm', type='arm', parent_id='robot')]
    with pytest.raises(ValueError, match='reserved'):
        group_devices(squatter)


def test_describe_publishes_kind_ordinals_not_sides():
    """Describe names arms by kind; the side is an attribute of the node."""
    from rap.adapters.robodojo.adapter import RoboDojoAdapter
    from rap.adapters.robodojo.tests.test_robodojo import FakeWorker

    devices = RoboDojoAdapter(FakeWorker()).devices
    declared = {dict(device.semantics.items())['side']: device.instance_id
                for device in devices if device.type == 'arm'}
    assert declared == {'left': 'arm1', 'right': 'arm2'}
    assert members('robodojo') == declared

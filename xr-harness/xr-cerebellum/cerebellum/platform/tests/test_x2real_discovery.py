"""X2Real uses the platform lifecycle without claiming a VLA contract."""
from unittest.mock import patch

import pytest
import rap_discovery
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import RapTransport, struct


def description():
    result = pb.Description(protocol_version='2', runtime_id='x2real-test')
    for side in ('left', 'right'):
        for name, kind in (('move_eef', 'action'), ('state', 'state')):
            result.capabilities.add(instance_id=side, capability=name,
                definition=pb.CapabilityDefinition(profile=('rap://state/arm/v1' if name == 'state'
                    else f'rap://x2real/{name}/v1'), kind=kind,
                    semantics=struct(dict(side=side, arm_role='slave', reference_frame='environment_world',
                        pose_format='xyz_xyzw', position_unit='m', gripper_unit='normalized_0_1'))))
    for name in ('front', 'left_wrist', 'right_wrist'):
        result.capabilities.add(instance_id=f'camera.{name}', capability='rgb',
            definition=pb.CapabilityDefinition(profile='rap://x2real/rgb/v1', kind='observation'))
    return result


def test_native_home_flag_requires_every_motion_arm_to_declare_home():
    result = pb.Description(protocol_version='3', runtime_id='runtime-home')
    for side in ('left', 'right'):
        result.capabilities.add(
            instance_id=side, capability='move_eef',
            definition=pb.CapabilityDefinition(
                profile=f'rap://x2real/official/{side}/move_eef/v1',
                kind='action'))
        result.capabilities.add(
            instance_id=side, capability='return_home',
            definition=pb.CapabilityDefinition(
                profile=f'rap://x2real/official/{side}/return_home/v1',
                kind='action'))
    descriptor = rap_discovery.native_description(dict(id='x'), result)
    assert descriptor['capabilities']['joint_zero_available'] is True
    kept = [cap for cap in result.capabilities
            if not (cap.instance_id == 'right' and cap.capability == 'return_home')]
    del result.capabilities[:]
    result.capabilities.extend(kept)
    descriptor = rap_discovery.native_description(dict(id='x'), result)
    assert descriptor['capabilities']['joint_zero_available'] is False


def test_native_discovery_registers_task_cameras_and_no_vla():
    desc = description()
    env = dict(tasks=['fruit'], current_task='fruit', physics_restore=False)
    with patch.object(rap_discovery, 'read_description', return_value=desc), \
         patch.object(RapTransport, 'env_read', return_value=env):
        result = rap_discovery.describe_input(dict(id='x2real', motion_addr='localhost:50055'))
    assert result['kind'] == 'simulation'
    assert result['capabilities']['reset_before_run']
    assert result['selected_scene'] == 'fruit'
    assert result['scene_switch_mode'] == 'fixed'
    assert result['action']['layout'] == 'rap_targets'
    assert result['action']['pose_format'] == result['state']['pose_format'] == 'xyz_xyzw'
    assert len(result['cameras']) == 3
    assert not rap_discovery.supports_vla(result, {})
    assert 'ReturnHome' not in result['interfaces']
    assert 'ExecuteActionChunk' not in result['interfaces']
    assert 'SelectScene' not in result['interfaces']
    from data_sources.system0_registry import validate_descriptor
    assert validate_descriptor(result, 'x2real')['motion_contract'] == 'rap://x2real/move_eef/v1'
    result['interfaces'].append('ExecuteActionChunk')
    with pytest.raises(ValueError, match='native RAP'):
        validate_descriptor(result, 'x2real')


@pytest.mark.parametrize('key,value', [('pose_format', 'xyz_wxyz'), ('position_unit', 'cm')])
def test_bad_contract_rejected_before_task_launch(key, value):
    desc = description()
    desc.capabilities[0].definition.semantics[key] = value
    with pytest.raises(ValueError, match='units/frame'):
        rap_discovery.x2real_descriptor(dict(id='x', motion_addr='unused:1'), desc)


def test_state_reads_use_x2real_arms_not_desktop_slave_ids():
    transport = RapTransport.__new__(RapTransport)
    transport._arms = None
    transport._projected = None
    transport.describe = lambda timeout: description()
    assert [t.instance_id for t in transport.arm_targets()] == ['left', 'right']


def test_scene_catalog_preserves_unavailable_tasks_and_seed_contract():
    env = dict(tasks=['fruit', 'stack'], current_task='fruit', seed_selection=True,
               scene_switch_mode='restart', task_catalog=[
                   dict(id='fruit', label='Fruit', available=True),
                   dict(id='stack', label='Stack', available=True),
                   dict(id='flower', label='Flower', available=False, unavailable_reason='missing assets')])
    with patch.object(RapTransport, 'env_read', return_value=env):
        result = rap_discovery.x2real_descriptor(dict(id='x', motion_addr='unused:1'), description())
    assert result['scene_switch_mode'] == 'restart'
    assert result['scene_seed_available']
    assert 'SelectScene' in result['interfaces']
    assert result['scenes'][2]['available'] is False
    env['tasks'].append('flower')
    with patch.object(RapTransport, 'env_read', return_value=env), pytest.raises(ValueError, match='availability'):
        rap_discovery.x2real_descriptor(dict(id='x', motion_addr='unused:1'), description())


def test_single_arm_keeps_platform_lifecycle_without_phantom_right_arm():
    desc = description()
    keep = [c for c in desc.capabilities if c.instance_id != 'right']
    del desc.capabilities[:]
    desc.capabilities.extend(keep)
    desc.capabilities[0].definition.input.CopyFrom(struct({
        'type': 'object', 'properties': {'target_pose': {'type': 'array'}}}))
    env = dict(tasks=['panda_pick'], current_task='panda_pick', scene_switch_mode='restart')
    with patch.object(RapTransport, 'env_read', return_value=env):
        result = rap_discovery.x2real_descriptor(dict(id='panda', motion_addr='unused:1'), desc)
    assert 'SelectScene' in result['interfaces'] and not result['vla_available']
    import system0_devices
    import system0_requirements
    assert result['state']['arm_sides'] == ['left']
    profile = dict(id='panda', label='Panda', descriptor=result,
                   connection=dict(configured=True, motion_addr='localhost:1'))
    assert system0_devices.device_option(profile, 'slave')['available']
    assert not system0_requirements.match(result, 'master')['ok']
    assert not system0_requirements.master_follow_supported(result)
    transport = RapTransport.__new__(RapTransport)
    transport._arms = None
    transport._projected = None
    transport.describe = lambda timeout: desc
    targets = transport.arm_targets()
    assert [t.instance_id for t in targets] == ['left']
    sample = pb.Sample(target=targets[0], timestamp_unix_ns=1000000,
        values=struct(dict(end_pose=[0,0,1,0,0,0,1], gripper=1, joints_pos=[0]*7)))
    state = transport._robot_state(pb.DataFrame(samples=[sample]), targets)
    assert len(state.left.joints_pos) == 7 and not state.right.joints_pos

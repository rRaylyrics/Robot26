"""A physical Agent readout must never replace the native model observation."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from robot_toolset_mcp.rap_vla import VlaBinding, MOVE_JOINTS, MOVE_EEF


def setup_binding(fmt, *, legacy=False):
    profile = MOVE_JOINTS if fmt == 'openpi_joint14' else MOVE_EEF
    capability = 'move_joints' if fmt == 'openpi_joint14' else 'move_eef'
    semantics = dict(gripper_unit='normalized_0_1', reference_frame='environment_world',
                     position_unit='m', pose_format='xyz_xyzw', joint_unit='rad',
                     joint_order='same as state.joints_pos', control_dt_s=.04)
    state_semantics = dict(semantics)
    if not legacy:
        state_semantics.update(gripper_normalization='physical_joint_limits',
                               vla_gripper_field='gripper_native', vla_gripper_normalization='native_policy')
    caps = {}
    samples = []
    for arm in ['left','right']:
        caps[arm,capability] = {'definition':dict(profile=profile,semantics=semantics)}
        caps[arm,'state'] = {'definition':dict(semantics=deepcopy(state_semantics))}
        samples.append({'target':dict(instance_id=arm,capability='state'), 'values':dict(
            joints_pos=[0]*6, end_pose=[0,0,1,0,0,0,1], gripper=.3,
            gripper_native=0, episode_id='test')})
    cameras = {name:name for name in ['camera_front','camera_left','camera_right']}
    for camera in cameras:
        caps[camera,'rgb'] = {'definition':{'kind':'observation'}}
        samples.append({'target':dict(instance_id=camera,capability='rgb'),'path':'fake.png'})
    observation = {'samples':samples}
    client = SimpleNamespace(capabilities=caps,environment={},read=lambda **kw:observation,
                             validate_targets=lambda targets:None)
    config = SimpleNamespace(vla_uri='ws://unused',motion_timeout_s=5,rap_vla_binding=dict(
        format=fmt,arms={'left':'left','right':'right'},cameras=cameras,action_profile=profile,
        control_dt_s=.04,reference_frame='environment_world',gripper_unit='normalized_0_1'))
    return client,config,observation


@pytest.mark.parametrize('fmt',['openpi_joint14','wallx_eef14'])
def test_policy_uses_native_while_agent_keeps_physical_and_actions_unchanged(fmt):
    client,config,observation=setup_binding(fmt)
    binding=VlaBinding(client,config)
    raw=[[0,0,0,0,0,0,.5]*2]
    function = ('robot_toolset_mcp.openpi.infer' if fmt=='openpi_joint14'
                else 'robot_toolset_mcp.rap_vla.infer_action_chunk')
    with patch(function,return_value={'actions':raw}) as infer:
        result=binding.infer('test')
    if fmt=='openpi_joint14':
        assert infer.call_args.args[3][6]==0
        assert infer.call_args.args[3][13]==0
    else:
        assert infer.call_args.kwargs['state']['left']['gripper']==0
        assert infer.call_args.kwargs['state']['right']['gripper']==0
    assert result['observation']['samples'][0]['values']['gripper']==.3
    assert observation['samples'][0]['values']['gripper']==.3
    assert result['batches'][0][0]['action']['gripper']==.5


def test_missing_native_field_or_contract_fails_before_model_call():
    client,config,observation=setup_binding('openpi_joint14')
    binding=VlaBinding(client,config)
    del observation['samples'][0]['values']['gripper_native']
    with patch('robot_toolset_mcp.openpi.infer') as infer:
        with pytest.raises(KeyError,match='gripper_native'):binding.infer('test')
        infer.assert_not_called()
    del client.capabilities['left','state']['definition']['semantics']['vla_gripper_field']
    with pytest.raises(ValueError,match='native VLA'):VlaBinding(client,config)


def test_legacy_native_state_still_uses_gripper():
    client,config,observation=setup_binding('openpi_joint14',legacy=True)
    observation['samples'][0]['values']['gripper']=.7
    with patch('robot_toolset_mcp.openpi.infer',return_value={'actions':[[0]*14]}) as infer:
        VlaBinding(client,config).infer('test')
    assert infer.call_args.args[3][6]==.7


def test_v2_binding_rejects_stale_v1_deployment_configuration():
    client, config, _ = setup_binding('openpi_joint14')
    assert MOVE_JOINTS == 'rap://robodojo/move-joints/v2'
    assert MOVE_EEF == 'rap://robodojo/move-eef/v2'
    config.rap_vla_binding['action_profile'] = 'rap://robodojo/move-joints/v1'
    with pytest.raises(ValueError, match='supported exact action_profile'):
        VlaBinding(client, config)


def test_binding_rejects_worker_profile_mismatch():
    client, config, _ = setup_binding('openpi_joint14')
    client.capabilities['right', 'move_joints']['definition']['profile'] = 'rap://robodojo/move-joints/v1'
    with pytest.raises(ValueError, match='discovered arm/action profiles'):
        VlaBinding(client, config)


def test_grasp_tcp_requires_explicit_eef_model_frame_but_not_joint_model():
    for fmt in ('wallx_eef14','openpi_joint14'):
        client,config,_=setup_binding(fmt)
        for cap in client.capabilities.values():
            cap['definition'].setdefault('semantics',{})['tool_reference']='grasp_center'
        if fmt=='wallx_eef14':
            with pytest.raises(ValueError,match='explicit tool_reference'):
                VlaBinding(client,config)
            config.rap_vla_binding['tool_reference']='grasp_center'
        VlaBinding(client,config)

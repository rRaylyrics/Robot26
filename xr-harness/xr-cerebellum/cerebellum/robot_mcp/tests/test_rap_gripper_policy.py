from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from robot_toolset_mcp.vla import normalize_vla_state,VLAProtocolError
from robot_toolset_mcp.rap_vla import VlaBinding,MOVE_EEF


def states():
    return {arm:dict(end_pose=[0,0,1,0,0,0,1],gripper=0,gripper_native=1/5.4,
                    gripper_physical={'opening_normalized':0}) for arm in ['left','right']}


def test_explicit_state_uses_native_and_does_not_modify_agent_observation():
    state=states();before=deepcopy(state)
    out=normalize_vla_state(state)
    assert out['follow1_pos'][-1]==pytest.approx(1/5.4)
    assert out['follow2_pos'][-1]==pytest.approx(1/5.4)
    assert state==before


def test_legacy_and_explicit_model_vectors_keep_their_units():
    state=states()
    for arm in state.values():
        del arm['gripper_native'];del arm['gripper_physical'];arm['gripper']=.7
    assert normalize_vla_state(state)['follow1_pos'][-1]==.7
    vectors={'follow1_pos':[0]*6+[.5],'follow2_pos':[0]*6+[.8]}
    assert normalize_vla_state(vectors)==vectors


def test_missing_native_in_physical_state_is_rejected():
    state=states();del state['left']['gripper_native']
    with pytest.raises(VLAProtocolError,match='gripper_native'):normalize_vla_state(state)


def test_bound_policy_uses_advertised_native_field_and_keeps_actions():
    caps={};samples=[]
    sem=dict(reference_frame='environment_world',gripper_unit='normalized_0_1',
             position_unit='m',pose_format='xyz_xyzw',gripper_normalization='physical_joint_limits',
             vla_gripper_field='gripper_native',vla_gripper_normalization='native_policy')
    original=states()
    for arm in original:
        caps[arm,'state']={'definition':{'semantics':deepcopy(sem)}}
        caps[arm,'move_eef']={'definition':{'profile':MOVE_EEF,'semantics':sem}}
        samples.append({'target':{'instance_id':arm,'capability':'state'},'values':original[arm]})
    cameras={name:name for name in ['camera_front','camera_left','camera_right']}
    for cam in cameras:
        caps[cam,'rgb']={'definition':{'kind':'observation'}}
        samples.append({'target':{'instance_id':cam,'capability':'rgb'},'path':'fake.png'})
    client=SimpleNamespace(environment=None,capabilities=caps,read=lambda **kw:{'samples':samples},validate_targets=lambda targets:None)
    config=SimpleNamespace(vla_uri='ws://unused',rap_vla_binding=dict(format='wallx_eef14',action_profile=MOVE_EEF,
        arms={'left':'left','right':'right'},cameras=cameras,reference_frame='environment_world',gripper_unit='normalized_0_1'))
    binding=VlaBinding(client,config)
    rows=[[0,0,1,0,0,0,.5]*2]
    with patch('robot_toolset_mcp.rap_vla.infer_action_chunk',return_value={'actions':rows}) as infer:
        result=binding.infer('test')
    assert infer.call_args.kwargs['state']['left']['gripper']==pytest.approx(1/5.4)
    assert original['left']['gripper']==0
    assert binding.batches(result['raw_actions'])[0][0]['action']['gripper']==.5
    del caps['left','state']['definition']['semantics']['vla_gripper_field']
    with pytest.raises(ValueError,match='native VLA'):VlaBinding(client,config)

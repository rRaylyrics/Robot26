from copy import deepcopy
import pytest
from cerebellum_robot.action_binding import resolve,model_state,robot_actions,NORMALIZED


def world_binding():
    desc=description(True)
    for cap in desc['capabilities']:
        cap['definition']['semantics']['reference_frame']='environment_world'
        if cap['capability']=='follow_trajectory':
            cap['definition']['semantics']['tool_reference']='grasp_center'
            cap['definition']['input']['properties']['cmd_frame']['enum']=['environment_world']
    return resolve(desc)


def test_body_model_roundtrip_preserves_ee_and_converts_command_tcp():
    import math
    from cerebellum_robot.action_binding import bind_state
    q=[0,0,math.sqrt(.5),math.sqrt(.5)]
    state={side:dict(end_pose=[.8,2.1,3.3,*q],gripper=2,gripper_unit='rad',episode_id='episode-a',
        policy_reference=dict(quaternion_order='xyzw',root_world=[1,2,3,*q],tcp_offset_local_m=[.217,0,-.01],source='declared RAP state'))
        for side in ('left','right')}
    binding=bind_state(world_binding(),state)
    observed=model_state(state,binding,1.526)
    assert observed['left']['end_pose']==pytest.approx([.1,.2,.3,0,0,0,1])
    assert state['left']['end_pose']==[.8,2.1,3.3,*q]
    actions=robot_actions([[.1,.2,.3,0,0,0,.763]*2],binding,1.526)
    assert actions[0][:7]==pytest.approx([.8,2.317,3.29,0,0,math.pi/2,.5])
    assert actions[0][7:]==pytest.approx(actions[0][:7])


def test_world_frame_without_live_body_tool_reference_is_rejected():
    from cerebellum_robot.action_binding import bind_state
    binding=world_binding()
    with pytest.raises(ValueError,match='body reference'):bind_state(binding,{'left':{},'right':{}})
    with pytest.raises(ValueError,match='not bound'):model_state({'left':{},'right':{}},binding,1.526)
    with pytest.raises(ValueError,match='not bound'):robot_actions([[0]*14],binding,1.526)


@pytest.mark.parametrize('frame', ['environment_world', 'calibrated_workcell'])
def test_public_spatial_matrices_convert_tcp_observation_and_full_rotated_tool_roundtrip(frame):
    import numpy as np
    from cerebellum_robot.action_binding import bind_state
    from cerebellum_robot.rap_control import quaternion, rpy
    from cerebellum_robot.vla import _euler_xyz_to_matrix
    def transform(position,angles):
        result=np.eye(4);result[:3,:3]=_euler_xyz_to_matrix(angles);result[:3,3]=position
        return result
    body=transform([1,-2,.3],[.2,-.3,.7])
    tool=transform([.21,.01,-.02],[.3,.1,-.2])
    expected=transform([.3,.1,.4],[-.1,.2,.4])
    world_tcp=body@expected@tool
    from cerebellum_robot.action_binding import _matrix_pose
    state={side:dict(end_pose=_matrix_pose(world_tcp),gripper=.5,gripper_unit='normalized_0_1',
        spatial_reference=dict(reference_frame=frame,body_frame='assembly',
            T_reference_body=body.tolist(),T_eef_tcp=tool.tolist(),source='same capture SDK transforms'),episode_id='a')
        for side in ('left','right')}
    desc = description(normalized=True)
    desc['protocol_version'] = '3'
    for cap in desc['capabilities']:
        definition = cap['definition']
        definition['semantics'].update(reference_frame=frame, tool_reference='grasp_center')
        if cap['capability'] == 'state':
            definition['semantics']['model_body_frame'] = 'assembly'
            definition['output'] = {'properties': {'spatial_reference': {'type': 'object'}}}
        else:
            definition['input']['properties']['cmd_frame']['enum'] = [frame]
    binding = resolve(desc)
    bound=bind_state(binding,state)
    converted=model_state(state,bound,1.526)
    row=[*converted['left']['end_pose'][:3],*rpy(converted['left']['end_pose'][3:]),converted['left']['gripper']]
    assert row==pytest.approx([.3,.1,.4,-.1,.2,.4,.763])
    output=robot_actions([row*2],bound,1.526)[0]
    assert transform(output[:3],output[3:6])==pytest.approx(world_tcp)
    assert output[6]==pytest.approx(.5)
    native_ee = deepcopy(bound)
    native_ee['arms']['left']['command_tool'] = 'native_ee'
    native_output = robot_actions([row*2], native_ee, 1.526)[0]
    assert transform(native_output[:3], native_output[3:6]) == pytest.approx(body @ expected)
    assert transform(native_output[7:10], native_output[10:13]) == pytest.approx(world_tcp)
    state['left']['spatial_reference']['T_eef_tcp'][0][0]=10
    with pytest.raises(ValueError,match='rigid transform'):bind_state(binding,state)
    state['left']['spatial_reference']['T_eef_tcp']=tool.tolist()
    state['left']['episode_id']='different'
    with pytest.raises(ValueError,match='episode boundaries'):bind_state(binding,state)
    state['left']['episode_id']='a'
    state['right']['spatial_reference']['T_reference_body'][0][3]+=1
    with pytest.raises(ValueError,match='share the declared'):bind_state(binding,state)


def test_auto_profile_follows_explicit_rap_model_fact_and_manual_override():
    from cerebellum_robot.action_binding import source_embodiment
    desc=description()
    default=resolve(desc)
    assert source_embodiment('auto',default)=='quanta_x1_pro/gripper-g'
    desc['capabilities'][0]['definition']['semantics']['wallx_embodiment']='quanta_x1_pro/gripper-h'
    binding=resolve(desc)
    assert source_embodiment('auto',binding)=='quanta_x1_pro/gripper-h'
    assert source_embodiment('quanta_x1_pro/gripper-g',binding)=='quanta_x1_pro/gripper-g'


def desktop_description(gripper_model='unknown'):
    desc = description()
    desc.update(runtime_id='renamed-runtime', protocol_version='3')
    for device in desc['devices']:
        side = device['semantics']['side']
        device['instance_id'] = 'arm1' if side == 'left' else 'arm2'
        device['semantics'].update({'class': 'follower', 'gripper_model': gripper_model})
    for cap in desc['capabilities']:
        definition = cap['definition']
        semantics = definition['semantics']
        side = 'left' if cap['instance_id'] == 'unit-left' else 'right'
        cap['instance_id'] = 'arm1' if side == 'left' else 'arm2'
        semantics.update({'class': 'follower', 'side': side, 'reference_frame': 'adapter_robot_base'})
        if cap['capability'] == 'state':
            definition['profile'] = 'rap://desktop/state/arm/follower/v1'
        else:
            definition['profile'] = 'rap://desktop/motion/arm-ee-trajectory/follower/row-timing/background-recording/v1'
            definition['input'] = {}
            semantics.update(gripper_writable=True, gripper_range=[-.1, 4])
    return desc


def test_desktop_uses_follower_controller_poses_and_native_gripper_radians():
    from cerebellum_robot.action_binding import bind_state, source_embodiment

    bound = resolve(desktop_description())
    assert bound['arms']['left']['action_instance'] == 'arm1'
    assert bound['arms']['right']['action_instance'] == 'arm2'
    with pytest.raises(ValueError, match='夹爪型号未声明'):
        source_embodiment('auto', bound)
    assert source_embodiment('teletwin_desktop/gripper-g', bound) == 'teletwin_desktop/gripper-g'
    with pytest.raises(ValueError, match='follower state and trajectory'):
        source_embodiment('quanta_x1_pro/gripper-g', bound)
    assert source_embodiment('teletwin_desktop/gripper-g', None) == 'teletwin_desktop/gripper-g'

    state = {
        'left': {'end_pose': [.1, .2, .3, 0, 0, 0, 1], 'gripper': -.005, 'gripper_unit': 'rad'},
        'right': {'end_pose': [-.2, .4, 0, 0, 0, 0, 1], 'gripper': .25,
                  'gripper_unit': 'normalized_0_1'},
    }
    observed = model_state(state, bind_state(bound, state), 1.526)
    assert observed['left']['end_pose'] == state['left']['end_pose']
    assert observed['left']['gripper'] == -.005
    assert observed['right']['gripper'] == 1.0
    left, right = [.1, .2, .3, .05, 0, .1, .763], [-.2, .4, 0, 0, .1, 0, 1.526]
    assert robot_actions([left + right], bound, 1.526) == [left + right]
    assert robot_actions([[0] * 6 + [4.6] + [0] * 7],
                         bound, 4.6)[0][6] == 4.0


def test_desktop_auto_uses_declared_gripper_and_rejects_mixed_frames():
    from cerebellum_robot.action_binding import source_embodiment

    desc = desktop_description('G')
    bound = resolve(desc)
    assert source_embodiment('auto', bound) == 'teletwin_desktop/gripper-g'
    with pytest.raises(ValueError, match='夹爪型号与 RAP 声明不一致'):
        source_embodiment('teletwin_desktop/gripper-h', bound)
    with pytest.raises(ValueError, match='follower state and trajectory'):
        source_embodiment('teletwin_desktop/gripper-g', resolve(description()))

    left_output = next(c for c in desc['capabilities']
                       if c['instance_id'] == 'arm1' and c['capability'] == 'follow_trajectory')
    left_output['definition']['semantics']['reference_frame'] = 'unknown_offset'
    with pytest.raises(ValueError, match='follower state and trajectory'):
        resolve(desc)


def description(normalized=False):
    caps=[];devices=[]
    for side in ('left','right'):
        ident='unit-'+side
        devices.append(dict(instance_id=ident,type='arm',semantics=dict(side=side)))
        caps.append(dict(instance_id=ident,capability='state',binding_digest=side+'-read',definition=dict(kind='state',semantics=dict(
            side=side,pose_format='xyz_xyzw',position_unit='m',reference_frame='observed-frame',
            gripper_unit='rad',gripper_range=[0,4],gripper_semantics='opening; 0=closed, maximum=open'))))
        semantics=dict(layout='xyz_rpy_gripper',position_unit='m',angle_unit='rad',reference_frame='observed-frame',gripper_unit='rad')
        if normalized:semantics['gripper_normalization']=NORMALIZED
        caps.append(dict(instance_id=ident,capability='follow_trajectory',binding_digest=side+'-write',definition=dict(kind='action',
            input=dict(properties=dict(cmd_frame=dict(enum=['observed-frame']))),semantics=semantics)))
    return dict(runtime_id='declared-runtime',devices=devices,capabilities=caps)


def test_auto_h_profile_uses_declared_tool_identity_and_normalized_opening_contract():
    from cerebellum_robot.action_binding import source_embodiment
    desc=description()
    for device in desc['devices']:
        device['semantics']['gripper_model']='H'
    for cap in desc['capabilities']:
        semantics=cap['definition']['semantics']
        semantics.update(gripper_unit='normalized_0_1',gripper_range=[0,1],
            gripper_semantics='opening; 0=closed, maximum=open',opening_mapping={'tool_type':'H','source':'installation record'})
    binding=resolve(desc)
    assert source_embodiment('auto',binding)=='quanta_x1_pro/gripper-h'
    state={side:dict(end_pose=[0,0,0,0,0,0,1],gripper=.5,gripper_unit='normalized_0_1') for side in ('left','right')}
    assert model_state(state,binding,5.5)['left']['gripper']==pytest.approx(2.75)
    assert robot_actions([[0]*6+[2.75]+[0]*6+[2.75]],binding,5.5)[0][6]==.5
    desc['devices'][1]['semantics']['gripper_model']='G'
    with pytest.raises(ValueError,match='conflicting'):resolve(desc)


@pytest.mark.parametrize('normalized',[False,True])
def test_model_feedback_and_targets_convert_using_declared_rap_endpoints(normalized):
    binding=resolve(description(normalized))
    state={s:dict(end_pose=[0,0,0,0,0,0,1],gripper=2,gripper_unit='rad') for s in ('left','right')}
    observation=model_state(state,binding,1.526)
    assert observation['left']['gripper']==pytest.approx(.763)
    assert state['left']['gripper']==2
    rows=[[.1,.2,.3,0,0,0,.763]*2]
    actions=robot_actions(rows,binding,1.526)
    assert actions[0][6]==pytest.approx(.5 if normalized else 2)
    assert actions[0][:6]==rows[0][:6] and rows[0][6]==.763
    assert binding['arms']['left']['action_binding']=='left-write'


def test_normalized_feedback_is_not_normalized_twice_or_clipped():
    binding=resolve(description(True))
    state={s:dict(gripper=-.01,gripper_unit='normalized_0_1') for s in ('left','right')}
    assert model_state(state,binding,1.526)['left']['gripper']==pytest.approx(-.01526)


def test_official_rap_normalized_state_contract_supplies_its_own_endpoints():
    desc=description(True)
    for cap in desc['capabilities']:
        if cap['capability']=='state':
            semantics=cap['definition']['semantics']
            for key in ('gripper_unit','gripper_range','gripper_semantics'):semantics.pop(key)
            semantics['gripper_normalization']=NORMALIZED
    binding=resolve(desc)
    assert binding['arms']['left']['feedback_range']==[0,1]
    assert binding['arms']['left']['command_range']==[0,1]


def test_unknown_frame_or_opening_direction_is_not_guessed():
    frame=description();frame['capabilities'][1]['definition']['semantics']['reference_frame']='different'
    frame['capabilities'][1]['definition']['input']['properties']['cmd_frame']['enum']=[]
    with pytest.raises(ValueError,match='observation frame'):resolve(frame)
    grip=description();del grip['capabilities'][0]['definition']['semantics']['gripper_semantics']
    with pytest.raises(ValueError,match='opening endpoints'):resolve(grip)


def test_wallx_binding_only_uses_selected_arms_and_their_tools():
    desc = description()
    desc['protocol_version'] = '3'
    for cap in desc['capabilities']:
        cap['definition']['semantics']['reference_frame'] = 'adapter_robot_base'
        if cap['capability'] == 'follow_trajectory':
            cap['definition']['input']['properties']['cmd_frame']['enum'] = ['adapter_robot_base']
    for device in desc['devices']:
        device['semantics']['class'] = 'follower'
    desc['devices'].extend([
        dict(instance_id='gripper1', type='gripper', parent_id='unit-left',
             semantics={'model': 'H'}),
        dict(instance_id='arm3', type='arm', semantics={'side': 'left', 'class': 'haptic'}),
        dict(instance_id='gripper3', type='gripper', parent_id='arm3',
             semantics={'model': 'G'}),
    ])
    spare = deepcopy(desc['capabilities'][0])
    spare['instance_id'] = 'arm3'
    spare['definition']['semantics']['wallx_embodiment'] = 'quanta_x1_pro/gripper-g'
    desc['capabilities'].append(spare)
    assert resolve(desc)['model_embodiment'] == 'quanta_x1_pro/gripper-h'

    desc['devices'][-1]['parent_id'] = 'unit-right'
    with pytest.raises(ValueError, match='conflicting WALL X embodiment'):
        resolve(desc)


def test_v3_world_actions_do_not_treat_reset_pose_as_a_model_body_binding():
    desc = description(normalized=True)
    desc['protocol_version'] = '3'
    for cap in desc['capabilities']:
        semantics = cap['definition']['semantics']
        semantics['reference_frame'] = 'environment_world'
        if cap['capability'] == 'state':
            semantics['policy_init_ee_pose_supported'] = True
        else:
            cap['definition']['input']['properties']['cmd_frame']['enum'] = ['environment_world']
    with pytest.raises(ValueError, match='model body frame and spatial reference'):
        resolve(desc)


def test_robodojo_x5_roundtrips_world_ee_and_requires_two_declared_models():
    from cerebellum_robot.action_binding import source_embodiment
    from cerebellum_robot.action_public import ROBODOJO_ARX5
    from cerebellum_robot.rap_control import rpy

    desc = description(normalized=True)
    for device in desc['devices']:
        device['semantics']['model'] = 'x5'
    for cap in desc['capabilities']:
        definition = cap['definition']
        if cap['capability'] == 'follow_trajectory':
            cap['capability'] = 'move_eef'
            definition['input']['properties']['cmd_frame']['enum'] = ['environment_world']
            definition['semantics']['track_completion'] = 'commands_sent'
        definition['profile'] = 'rap://robodojo/' + cap['capability'] + '/v4'
        definition['semantics'].update(reference_frame='environment_world', model_body_frame='robot_base',
            tool_reference='grasp_center', gripper_unit='normalized_0_1', gripper_range=[0, 1])
    binding = resolve(desc)
    assert not binding.get('feedback_paced_track')
    moves = [c['definition']['semantics'] for c in desc['capabilities'] if c['capability'] == 'move_eef']
    moves[0]['track_completions'] = ['commands_sent', 'target_reached']
    assert not resolve(desc).get('feedback_paced_track')
    moves[1]['track_completions'] = ['commands_sent', 'target_reached']
    assert resolve(desc)['feedback_paced_track'] is True
    for saved in ('auto', 'quanta_x1_pro/gripper-g', ROBODOJO_ARX5):
        assert source_embodiment(saved, binding) == ROBODOJO_ARX5
    angle = 2**-.5
    for arm in binding['arms'].values():
        arm['body_reference'] = dict(root_world=[1, 2, 3, 0, 0, angle, angle],
                                     eef_to_tcp=[.1, 0, 0, 0, 0, angle, angle])
    state = {s: dict(end_pose=[x, .2, .9, 0, 0, angle, angle], gripper=.6)
             for s, x in (('left', -.2), ('right', .4))}
    measured = model_state(state, binding, 1, embodiment=ROBODOJO_ARX5)
    row = []
    for side in ('left', 'right'):
        pose = measured[side]['end_pose']
        assert pose == pytest.approx([state[side]['end_pose'][0]-.1, .2, .9, 0, 0, 0, 1])
        row.extend([*pose[:3], *rpy(pose[3:]), measured[side]['gripper']])
    targets, = robot_actions([row], binding, 1, embodiment=ROBODOJO_ARX5)
    for offset, side in ((0, 'left'), (7, 'right')):
        pose = state[side]['end_pose']
        assert targets[offset:offset+7] == pytest.approx([*pose[:3], *rpy(pose[3:]), .6])
    desc['devices'][1]['semantics']['model'] = 'other'
    with pytest.raises(ValueError, match='两个已声明的 X5'):
        source_embodiment(ROBODOJO_ARX5, resolve(desc))

def test_third_party_dual_arm_profile_declarations_must_agree_and_bind_geometry():
    desc = description(normalized=True)
    for device in desc['devices']:
        device['semantics'].update(wallx_embodiment='quanta_x1_pro',
            wallx_compatible_embodiments=['quanta_x1_pro/gripper-g'])
    for cap in desc['capabilities']:
        facts = cap['definition']['semantics']
        facts.update(reference_frame='environment_world', model_body_frame='robot_base',
                     gripper_unit='normalized_0_1', gripper_range=[0,1], tool_reference='native_ee')
        if cap['capability'] == 'follow_trajectory':
            cap['definition']['input']['properties']['cmd_frame']['enum'] = ['environment_world']
    bound = resolve(desc)
    assert bound['model_embodiment'] == 'quanta_x1_pro'
    assert bound['compatible_embodiments'] == ['quanta_x1_pro/gripper-g']
    desc['devices'][1]['semantics']['wallx_compatible_embodiments'] = ['quanta_x1_pro/gripper-h']
    with pytest.raises(ValueError, match='不一致'):
        resolve(desc)

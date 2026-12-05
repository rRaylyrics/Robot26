"""Regression for the X5 empty-close false grasp/false non-arrival."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from rap.adapters.robodojo.engine import RoboDojoEngine, opening
from rap.adapters.robodojo.gripper import physical_state, target_info, target_error, physical_targets
from rap.adapters.robodojo.tests.test_robodojo_engine import engine


def robot():
    return SimpleNamespace(gripper_scale=[-.01,.044],
        gripper_move={'sign':1,'mimic':['joint8',1,0]},gripper_joints_name=['joint7','joint8'])


LIMITS = [[0,.044],[0,.044]]


def test_empty_closed_normalizes_to_0185_but_has_zero_physical_error():
    r=robot()
    state=physical_state(r,[0,0],LIMITS)
    target=target_info(r,0,LIMITS)
    assert opening(r,0)==pytest.approx(.1851851851851852)
    assert physical_targets(r,0)==[-.01,-.01]  # native actuation is unchanged
    assert state['closed'] and state['opening_m']==0 and state['grasp_status']=='unknown'
    assert state['reachable_normalized_range']==pytest.approx([.1851851851851852,1])
    assert target['limited'] and target['effective_joint_positions_m']==[0,0]
    assert target_error(r,state,target)==(0,0)


@pytest.mark.parametrize('positions',[[.012,.012],[0,.012]])
def test_open_or_asymmetric_fingers_do_not_report_closed_or_reached(positions):
    r=robot();state=physical_state(r,positions,LIMITS)
    assert not state['closed'] and state['grasp_status']=='unknown'
    normalized,physical=target_error(r,state,target_info(r,0,LIMITS))
    assert normalized>.1 and physical==pytest.approx(.012)


def test_open_midpoint_and_reversed_mimic_ranges():
    r=robot()
    for value in [.3,.5,1]:
        physical=physical_targets(r,value);target=target_info(r,value,LIMITS)
        assert not target['limited']
        assert target_error(r,physical_state(r,physical,LIMITS),target)==(0,0)
        assert opening(r,physical[0])==pytest.approx(value)
    r.gripper_move={'sign':-1,'mimic':['joint8',-1,0]}
    limits=[[0,.044],[-.044,0]]
    state=physical_state(r,[.044,-.044],limits)
    assert state['closed'] and state['opening_m']==0
    assert target_error(r,state,target_info(r,0,limits))==(0,0)


@pytest.mark.parametrize('capability',['set_gripper_position','move_joints','move_eef'])
def test_engine_uses_effective_target_without_rewriting_native_commands(capability):
    e=engine();states=e.arms()
    for arm,r in zip(('left','right'),e.robots):
        r.gripper_scale=[-.01,.044];r.gripper_move=robot().gripper_move
        states[arm]['gripper']=0
        states[arm]['gripper_native']=opening(r,0)
        states[arm]['gripper_physical']=physical_state(r,[0,0],LIMITS)
    e.arms=lambda:deepcopy(states)
    e._gripper_limits=lambda r:deepcopy(LIMITS)
    action={'completion':'target_reached'}
    if capability=='set_gripper_position':action['position']=0
    elif capability=='move_joints':action.update(joint_positions=[0]*6,gripper=0)
    else:action.update(target_pose=states['left']['end_pose'],gripper=0)
    ident='gripper1' if capability=='set_gripper_position' else 'arm1'
    e.prepare([{'instance_id':ident,'capability':capability,'action':action}])
    assert e.pending['goals']['left']['gripper']==0
    fb=e.feedback()['feedback'][ident]
    assert fb['gripper_error']==0 and fb['gripper_reached'] and fb['reached']
    assert fb['target_gripper']==0 and fb['effective_target_gripper']==0
    assert fb['gripper_target']['requested_joint_positions_m']==[-.01,-.01]
    assert fb['grasp_status']=='unknown'
    states['left']['gripper_physical']=physical_state(e.robots[0],[.012,.012],LIMITS)
    states['left']['gripper']=.012/.044
    states['left']['gripper_native']=opening(e.robots[0],.012)
    fb=e.feedback()['feedback'][ident]
    assert not fb['gripper_reached'] and fb['grasp_status']=='unknown'
    assert fb['reached'] is (capability != 'set_gripper_position')


def test_nonfinite_physical_feedback_is_not_closed():
    with pytest.raises(ValueError,match='nonfinite'):
        physical_state(robot(),[float('nan'),0],LIMITS)


@pytest.mark.parametrize('command,expected', [(0,0), (.5,.017/.044), (1,1)])
def test_agent_physical_fraction_and_native_policy_are_distinct(command, expected):
    r = robot()
    target = target_info(r, command, LIMITS)
    p = target['effective_joint_positions_m']
    state = physical_state(r, p, LIMITS)
    assert state['opening_normalized'] == pytest.approx(expected)
    assert target['effective_normalized'] == pytest.approx(expected)
    assert target['effective_native_normalized'] == pytest.approx(opening(r,p[0]))
    assert target_error(r,state,target) == (0,0)


def test_physical_fraction_clips_and_respects_reversed_direction():
    r = robot()
    assert physical_state(r,[-.001,-.001],LIMITS)['opening_normalized'] == 0
    assert physical_state(r,[.045,.045],LIMITS)['opening_normalized'] == 1
    r.gripper_move = {'sign':-1, 'mimic':['joint8',-1,0]}
    assert physical_state(r,[.022,-.022],[[0,.044],[-.044,0]])['opening_normalized'] == pytest.approx(.5)


def test_omitted_gripper_other_arm_interpolation_and_stop_keep_native_units():
    e = engine(); states = e.arms()
    for arm,r in zip(('left','right'),e.robots):
        r.gripper_scale = [-.01,.044]
        states[arm]['gripper'] = .017/.044
        states[arm]['gripper_native'] = .5
        states[arm]['gripper_physical'] = physical_state(r,[.017,.017],LIMITS)
    e.arms = lambda: deepcopy(states)
    e._gripper_limits = lambda r: deepcopy(LIMITS)
    e.prepare([{'instance_id':'arm1','capability':'move_joints',
                'action':{'joint_positions':[0]*6}}])
    assert all(s['gripper']==.5 for s in e.pending['goals'].values())
    e.tick()
    assert e.applied[-1]['left']['gripper'] == .5
    assert e.applied[-1]['right']['gripper'] == .5
    e.hold()
    assert all(s['gripper']==.5 for s in e.applied[-1].values())
    assert states['left']['gripper'] == pytest.approx(.017/.044)


@pytest.mark.parametrize('sign,command,measured', [
    (1, 0, 0), (1, 0, .012), (1, 1, .02), (-1, 0, .03),
])
def test_policy_observation_and_hold_keep_command_despite_measured_fingers(sign, command, measured):
    e = engine()
    rm = e.env.robot_manager
    for r in e.robots:
        r.gripper_scale = [-.01, .044]
        r.gripper_move = {'sign': sign, 'mimic': ['joint8', 1, 0]}
    e._gripper_limits = lambda r: deepcopy(LIMITS)
    rm.get_joint = lambda r, ids: [[.1]*6]
    rm.get_end_effector_real_val = lambda r, ids: [[measured, measured]]
    rm.get_real_endpose = lambda r, ids, **kw: [[0, 0, .5, 1, 0, 0, 0]]
    rm.scene = SimpleNamespace(env_origins=[[10, 20, 0]])
    rm.robot_list = e.robots
    rm.robot_key = [SimpleNamespace(data=SimpleNamespace(root_pos_w=[[x, 20, .7]],
        root_quat_w=[[1, 0, 0, 0]])) for x in (9.7, 10.3)]
    rm.control_manager = SimpleNamespace(prev_control=[{
        rm.process_name(r.gripper_name): {'position': physical_targets(r, command)}
        for r in e.robots
    }])
    e.arms = lambda: RoboDojoEngine.arms(e)
    state = e.arms()
    for arm, r in zip(('left', 'right'), e.robots):
        assert state[arm]['gripper_native'] == pytest.approx(command)
        assert state[arm]['gripper'] == physical_state(r, [measured]*2, LIMITS)['opening_normalized']
        assert state[arm]['gripper_physical']['joint_positions_m'] == [measured]*2
        assert state[arm]['gripper_physical']['jaw_opening_m'] == pytest.approx(2*measured)
    e.prepare([{'instance_id': 'arm1', 'capability': 'move_joints',
                'action': {'joint_positions': [.1]*6}}])
    assert all(s['gripper'] == pytest.approx(command) for s in e.pending['goals'].values())
    e.hold()
    assert all(s['gripper'] == pytest.approx(command) for s in e.applied[-1].values())
    assert e.steps == e.physics_steps == 0

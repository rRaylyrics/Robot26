"""Explicit model-checkpoint gripper calibration, not device-range guessing."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cerebellum_robot import motion_pb2 as motion
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import RapTransport, struct
from cerebellum_robot.robot_rpc import RobotRpc, _state_dict
from cerebellum_robot.vla import _normalize_state_profiled, VLAProtocolError
from cerebellum_robot.vla_profile import resolve_profile


def test_source_rap_opening_declaration_preserves_a_model_close_command():
    from cerebellum_robot.model_gripper import calibration_from_rap_states, native_to_normalized
    caps = [{'instance_id': side, 'capability': 'state', 'definition': {'semantics': {
        'gripper_unit': 'rad', 'gripper_range': [0, 4],
        'gripper_semantics': 'opening; 0=closed, maximum=open'}}} for side in ('left', 'right')]
    calibration = calibration_from_rap_states(caps, ['left', 'right'], unit='rad')
    assert calibration['arms'] == [{'closed': 0, 'open': 4}]*2
    for arm in calibration['arms']:
        assert native_to_normalized(0, arm) == 0
        assert native_to_normalized(4, arm) == 1
        assert native_to_normalized(2, arm) == .5
    caps[0]['definition']['semantics'].pop('gripper_semantics')
    with pytest.raises(ValueError, match='convention'):
        calibration_from_rap_states(caps, ['left', 'right'], unit='rad')


PROFILE = {
    'pose_reference': 'init_ee_pose',
    'gripper_convention': 'native',
    'gripper_calibration': {
        'encoding': 'linear_opening',
        'direction': 'positive_opens',
        'arms': [
            {'closed': 0, 'open': 4},
            {'closed': 0, 'open': 4},
        ],
    },
}


def test_checkpoint_calibration_converts_policy_gripper_in_both_directions():
    profile = resolve_profile(PROFILE)
    state = {side: dict(end_pose=[0, 0, 0, 0, 0, 0, 1],
        policy_pose_reference='init_ee_pose', gripper_native=native,
        policy_state=[0, 0, 0, 0, 0, 0, normalized])
        for side, native, normalized in (('left', 0.5993, .4), ('right', 0.2, .8))}
    for arm in state.values():
        arm['gripper'] = arm['policy_state'][-1]
        arm['gripper_unit'] = 'normalized_0_1'
    encoded = _normalize_state_profiled(state, profile['state'],
        pose_reference=profile['pose_reference'],
        gripper_convention=profile['gripper_convention'],
        gripper_calibration=profile['gripper_calibration'])
    assert encoded['follow1_pos'][-1] == pytest.approx(1.6)
    assert encoded['follow2_pos'][-1] == pytest.approx(3.2)

    robot, stub = robot_with_stub()
    for cap in stub.describe(3).capabilities:
        cap.definition.semantics.CopyFrom(struct({'gripper_normalization': ('official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range'), 'gripper_closed': 0, 'gripper_open': 1.89}))
    robot.execute_action_chunk([[0, 0, 0, 0, 0, 0, 1.6, 0, 0, 0, 0, 0, 0, 3.2]],
        control_dt_s=.05)
    targets = stub.execute.call_args.args[0]
    assert targets[0]['action']['steps'][0][6] == pytest.approx(.4)
    assert targets[1]['action']['steps'][0][6] == pytest.approx(.8)
    assert all(t['action']['cmd_frame'] == 'init_ee_pose' for t in targets)
    robot.close()


def test_checkpoint_calibration_requires_matching_declared_units_and_no_clamping():
    original = {'left': dict(policy_pose_reference='init_ee_pose',
        gripper_native=.2, policy_state=[0,0,0,0,0,0,.4]),
        'right': dict(policy_pose_reference='init_ee_pose',
        gripper_native=.2, policy_state=[0,0,0,0,0,0,.4])}
    profile = resolve_profile(PROFILE)
    with pytest.raises(VLAProtocolError, match='normalized'):
        _normalize_state_profiled(original, profile['state'],
            pose_reference=profile['pose_reference'],
            gripper_convention=profile['gripper_convention'],
            gripper_calibration=profile['gripper_calibration'])


def test_transport_uses_measured_normalized_feedback_not_policy_command():
    profile = resolve_profile(PROFILE)
    transport = object.__new__(RapTransport)
    transport._projected = True
    samples = [pb.Sample(target=pb.TargetRef(instance_id=f'arm{i}', capability='state'),
        timestamp_unix_ns=123000000, values=struct(dict(end_pose=[0,0,0,0,0,0,1],
            gripper=.4, policy_pose_reference='init_ee_pose',
            policy_state=[0,0,0,0,0,0,9.99], gripper_native=.2))) for i in (1, 2)]
    result = transport._robot_state(pb.DataFrame(samples=samples))
    assert result.left.policy_state[-1] == pytest.approx(.4)
    assert result.right.policy_state[-1] == pytest.approx(.4)
    with pytest.raises(VLAProtocolError, match='declare normalized_0_1'):
        _normalize_state_profiled(
            _state_dict(transport._robot_state(pb.DataFrame(samples=samples))),
            profile['state'],
            pose_reference=profile['pose_reference'],
            gripper_convention=profile['gripper_convention'],
            gripper_calibration=profile['gripper_calibration'])


def test_checkpoint_calibration_is_validated_not_a_device_or_role_default():
    for bad in (
        {'arms': [{'closed': 0, 'open': 1}]},
        {'arms': [{'closed': 0, 'open': 1}, {'closed': 0, 'open': 0}]},
        {'arms': [{'closed': 0, 'open': 1}, {'closed': 0, 'open': 1}],
         'direction': 'negative_opens'},
    ):
        with pytest.raises(ValueError):
            resolve_profile({**PROFILE, 'gripper_calibration': bad})
    with pytest.raises(ValueError):
        resolve_profile({k: v for k, v in PROFILE.items() if k != 'gripper_calibration'})


def robot_with_stub():
    robot = RobotRpc('127.0.0.1:1', vla_profile=PROFILE)
    robot._stub.close()
    caps = [pb.CapabilityInstance(instance_id=f'arm{i}', capability='follow_trajectory',
        definition=pb.CapabilityDefinition(input=struct({'properties': {
            'cmd_frame': {'enum': ['init_ee_pose']}}}))) for i in (1, 2)]
    refs = [pb.TargetRef(instance_id=f'arm{i}', capability='state') for i in (1, 2)]
    stub = SimpleNamespace(describe=lambda timeout: SimpleNamespace(capabilities=caps),
        arm_targets=lambda: refs, _tx_target=lambda ref: ref,
        execute=Mock(return_value=(pb.ActionStatus(status='succeeded', request_id='req',
            action_id='op', result=struct({'executed_steps': 1})), 10., None)), close=lambda: None)
    robot._stub = stub
    robot.get_state = lambda: {}
    return robot, stub


@pytest.mark.parametrize('policy, expected', [(None, (1.1, -.1)), ('reject', (1.1, -.1)), ('saturate', (1., 0.))])
def test_explicit_checkpoint_saturation_only_changes_grippers_and_logs_source(policy, expected):
    import copy
    profile = copy.deepcopy(PROFILE)
    if policy is not None:
        profile['gripper_calibration']['out_of_range'] = policy
    robot, stub = robot_with_stub()
    robot.vla_profile = profile
    for cap in stub.describe(3).capabilities:
        cap.definition.semantics.CopyFrom(struct({'gripper_closed': 0, 'gripper_open': 1.89, 'gripper_normalization': ('official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range')}))
    robot._write_vla_log = Mock()
    from cerebellum_robot.model_gripper import normalized_to_native
    source = [float(i) for i in range(14)]
    source[6] = normalized_to_native(1.1, PROFILE['gripper_calibration']['arms'][0])
    source[13] = normalized_to_native(-.1, PROFILE['gripper_calibration']['arms'][1])
    original = list(source)
    robot.execute_action_chunk([source], control_dt_s=.05, request_id='overshoot')
    targets = stub.execute.call_args.args[0]
    for index, target in enumerate(targets):
        row = target['action']['steps'][0]
        assert row[:6] == source[index*7:index*7+6]
        assert row[6] == pytest.approx(expected[index])
        assert target['action']['cmd_frame'] == 'init_ee_pose'
    assert source == original
    if policy == 'saturate':
        calls = [c for c in robot._write_vla_log.call_args_list if c.args[0] == 'vla_gripper_saturation']
        assert len(calls) == 2
        assert calls[0].kwargs['source_value'] == source[6]
        assert calls[0].kwargs['normalized_value'] == pytest.approx(1.1)
        assert calls[0].kwargs['target_value'] == 1.
    else:
        assert all(c.args[0] != 'vla_gripper_saturation' for c in robot._write_vla_log.call_args_list)
    robot.close()


def test_checkpoint_saturation_rejects_unknown_policy():
    import copy
    profile = copy.deepcopy(PROFILE)
    profile['gripper_calibration']['out_of_range'] = 'guess'
    with pytest.raises(ValueError, match='out_of_range'):
        resolve_profile(profile)


@pytest.mark.parametrize('measured', [-.0000058, 1.0000058])
def test_measured_gripper_overshoot_is_preserved_in_model_observation(measured):
    profile = resolve_profile(PROFILE)
    state = {side: dict(policy_pose_reference='init_ee_pose',
        policy_state=[0,0,0,0,0,0,measured], gripper_native=1.89*measured,
        gripper=measured, gripper_unit='normalized_0_1') for side in ['left','right']}
    result = _normalize_state_profiled(state, profile['state'],
        pose_reference=profile['pose_reference'], gripper_convention='native',
        gripper_calibration=profile['gripper_calibration'])
    for index, key in enumerate(['follow1_pos','follow2_pos']):
        arm = profile['gripper_calibration']['arms'][index]
        assert result[key][-1] == pytest.approx(arm['closed']+measured*(arm['open']-arm['closed']))
        assert result[key][-1] < arm['closed'] if measured < 0 else result[key][-1] > arm['open']
    assert state['left']['gripper'] == measured


@pytest.mark.parametrize('measured', [float('nan'), float('inf')])
def test_nonfinite_measured_gripper_remains_invalid(measured):
    profile = resolve_profile(PROFILE)
    state = {side: dict(policy_pose_reference='init_ee_pose',
        policy_state=[0,0,0,0,0,0,0], gripper_native=.2,
        gripper=measured, gripper_unit='normalized_0_1') for side in ['left','right']}
    with pytest.raises(VLAProtocolError):
        _normalize_state_profiled(state, profile['state'],
            pose_reference=profile['pose_reference'], gripper_convention='native',
            gripper_calibration=profile['gripper_calibration'])


def test_rtc_uses_same_checkpoint_frame_and_gripper_conversion_for_anchor_and_future():
    robot, stub = robot_with_stub()
    for cap in stub.describe(3).capabilities:
        cap.definition.semantics.CopyFrom(struct({'gripper_closed': 0, 'gripper_open': 1.89,
            'gripper_normalization': 'official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range'}))
    stub.submit_rtc_chunk = Mock(return_value={'ok': True})
    row = [0, 0, 0, 0, 0, 0, 1.6, 0, 0, 0, 0, 0, 0, 3.2]
    anchor = list(row); original = list(row)
    assert robot.submit_rtc_chunk([row], session_id='rtc', request_id='req', instruction='test',
        anchor=anchor, control_dt_s=.05, interpolation=1, first_chunk=True)['ok']
    args, options = stub.submit_rtc_chunk.call_args
    assert args[0][0][6] == pytest.approx(.4)
    assert args[0][0][13] == pytest.approx(.8)
    assert options['anchor'] == args[0][0]
    assert options['cmd_frame'] == 'init_ee_pose'
    assert row == anchor == original
    robot.close()

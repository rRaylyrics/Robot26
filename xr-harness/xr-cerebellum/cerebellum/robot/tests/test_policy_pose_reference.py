"""Same-capture policy state and explicit frame on every model trajectory row."""
import json

from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cerebellum_robot import motion_pb2 as motion
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import RapTransport, struct, _state_gripper_metadata
from cerebellum_robot.robot_rpc import RobotRpc, _state_dict
from cerebellum_robot.vla import _normalize_state_profiled, VLAProtocolError
from cerebellum_robot.vla_profile import resolve_profile, VLAProfileError


def state():
    return {side: dict(end_pose=[1, 2, 3, 0, 0, 0, 1], gripper=.4,
            policy_state=[.01, .02, .03, .2, -.3, .4, .7],
            policy_pose_reference='init_ee_pose') for side in ('left', 'right')}


def test_policy_state_survives_internal_protobuf_roundtrip_with_source_timestamp():
    transport = object.__new__(RapTransport)
    transport._projected = True
    samples = [pb.Sample(target=pb.TargetRef(instance_id=f'arm{i}', capability='state'),
                timestamp_unix_ns=123000000, timestamp_source='native_state_read_completed',
                values=struct(arm)) for i, arm in enumerate(state().values(), 1)]
    result = transport._robot_state(pb.DataFrame(samples=samples))
    # Exercise the wire boundary used by resident observation IPC.
    value = _state_dict(motion.RobotState.FromString(result.SerializeToString()))
    assert value['timestamp_unix_ms'] == 123
    assert value['timestamp_source'] == 'native_state_read_completed'
    assert value['left']['end_pose'] == state()['left']['end_pose']
    for side in ('left', 'right'):
        assert value[side]['policy_state'] == state()[side]['policy_state']
        assert value[side]['policy_pose_reference'] == 'init_ee_pose'


def test_per_arm_gripper_state_units_survive_the_internal_wire():
    transport = object.__new__(RapTransport)
    transport._projected = True
    transport._state_metadata = {
        ('arm1','state'):dict(gripper_range=[0,1],gripper_unit='normalized_0_1'),
        ('arm2','state'):dict(gripper_range=[0,.04],gripper_unit='m')}
    samples = [pb.Sample(target=pb.TargetRef(instance_id=f'arm{i}', capability='state'),
                timestamp_unix_ns=123000000, timestamp_source='native_state_read_completed',
                values=struct(arm)) for i,arm in enumerate(state().values(),1)]
    result = transport._robot_state(pb.DataFrame(samples=samples))
    value = _state_dict(motion.RobotState.FromString(result.SerializeToString()))
    assert value['left']['gripper_range']==[0,1]
    assert value['right']['gripper_range']==[0,.04]
    assert value['left']['gripper_unit']=='normalized_0_1'
    assert value['right']['gripper_unit']=='m'
    assert value['timestamp_unix_ms']==123


def test_normalized_feedback_requires_its_exact_declared_semantics():
    declared = ('official normalized gripper target: 0 closed, 1 open; '
                'the official action manager maps it to its raw joint range')
    cap = pb.CapabilityInstance(definition=pb.CapabilityDefinition(
        semantics=struct(dict(gripper_normalization=declared))))
    assert _state_gripper_metadata(cap)['gripper_range']==[0,1]
    cap.definition.semantics.update(dict(gripper_range=[0,.04],gripper_unit='m'))
    assert _state_gripper_metadata(cap)['gripper_range']==[0,.04]
    assert _state_gripper_metadata(cap)['gripper_unit']=='m'
    cap.definition.semantics.Clear()
    cap.definition.semantics.update(dict(gripper_normalization='unknown normalized unit'))
    assert 'gripper_range' not in _state_gripper_metadata(cap)


def test_explicit_model_reference_reads_policy_row_without_replacing_world_observation():
    original = state()
    spec = resolve_profile({'pose_reference': 'init_ee_pose', 'gripper_convention': 'normalized_01'})
    encoded = _normalize_state_profiled(original, spec['state'], pose_reference=spec['pose_reference'], gripper_convention=spec['gripper_convention'])
    assert encoded['follow1_pos'] == original['left']['policy_state']
    assert original['left']['end_pose'][:3] == [1, 2, 3]
    assert encoded['follow1_pos'][-1] == .7  # separate normalized policy gripper
    original['right'].pop('policy_pose_reference')
    with pytest.raises(VLAProtocolError, match='lacks declared'):
        _normalize_state_profiled(original, spec['state'], pose_reference=spec['pose_reference'], gripper_convention=spec['gripper_convention'])
    with pytest.raises(VLAProtocolError, match='same-capture'):
        _normalize_state_profiled(encoded, spec['state'], pose_reference=spec['pose_reference'], gripper_convention=spec['gripper_convention'])
    with pytest.raises(VLAProfileError, match='pose_reference'):
        resolve_profile({'pose_reference': 'guess_from_14_dimensions'})
    with pytest.raises(VLAProfileError, match='explicit gripper_convention'):
        resolve_profile({'pose_reference': 'init_ee_pose'})


def test_native_gripper_observation_uses_measured_native_value_without_guessing_scale():
    original = state()
    for arm in original.values():
        arm['gripper_native'] = 1.323
        arm['gripper_unit'] = 'normalized_0_1'
    calibration = {'encoding': 'linear_opening', 'direction': 'positive_opens',
                   'arms': [{'closed': 0, 'open': 2}, {'closed': 0, 'open': 2}]}
    spec = resolve_profile({'pose_reference': 'init_ee_pose', 'gripper_convention': 'native',
                            'gripper_calibration': calibration})
    encoded = _normalize_state_profiled(original, spec['state'],
        pose_reference=spec['pose_reference'], gripper_convention=spec['gripper_convention'],
        gripper_calibration=spec['gripper_calibration'])
    assert encoded['follow1_pos'][-1] == pytest.approx(.8)
    assert original['left']['policy_state'][-1] == .7


def robot_with_stub(frames=('init_ee_pose',)):
    robot = RobotRpc('127.0.0.1:1', vla_profile={'pose_reference': 'init_ee_pose', 'gripper_convention': 'normalized_01'})
    robot._stub.close()
    caps = [pb.CapabilityInstance(instance_id=f'arm{i}', capability='follow_trajectory',
                definition=pb.CapabilityDefinition(input=struct({'properties': {
                    'cmd_frame': {'enum': list(frames)}}}))) for i in (1, 2)]
    refs = [pb.TargetRef(instance_id=f'arm{i}', capability='state') for i in (1, 2)]
    stub = SimpleNamespace(describe=lambda timeout: SimpleNamespace(capabilities=caps),
        arm_targets=lambda: refs, _tx_target=lambda ref: ref,
        execute=Mock(return_value=(pb.ActionStatus(status='succeeded', request_id='req',
            action_id='op', result=struct({'executed_steps': 2})), 10., None)), close=lambda: None)
    robot._stub = stub
    robot.get_state = lambda: state()
    return robot, stub


def test_model_frame_and_timebase_reach_write_without_row_or_completion_coercion():
    robot, stub = robot_with_stub()
    rows = [[.01, .02, .03, .1, .2, .3, .6]*2,
            [.02, .03, .04, .2, .3, .4, .8]*2]
    result = robot.execute_action_chunk(rows, control_dt_s=.05, request_id='req')
    assert result['ok']
    targets = stub.execute.call_args.args[0]
    assert len(targets) == 2
    for i, target in enumerate(targets):
        action = target['action']
        assert action['cmd_frame'] == 'init_ee_pose'
        assert action['control_dt_s'] == .05
        assert action['completion'] == 'commands_sent'
        assert action['steps'] == [row[i*7:(i+1)*7] for row in rows]
def test_native_wire_events_are_persisted_without_replacing_execution_result(tmp_path):
    robot, stub = robot_with_stub()
    log = tmp_path / 'native.jsonl'
    robot.vla_log_path = str(log)

    def execute(targets, **kwargs):
        status = pb.ActionStatus(status='succeeded', request_id='req',
            action_id='op', result=struct({'executed_steps': 2}))
        kwargs['event_callback'](pb.ActionEvent(type='accepted',
            action=pb.ActionStatus(status='running', request_id='req', action_id='op')))
        kwargs['event_callback'](pb.ActionEvent(type='completed', action=status))
        kwargs['event_callback'](pb.ActionEvent(type='completed', action=status,
            native_wire=ParseDict({'version': 'rap.native_wire/1',
                'source': 'rap.v3.WriteEvent',
                'raw': {'event_b64': 'real-native-terminal'}}, Struct())))
        return status, 10., None

    stub.execute.side_effect = execute
    result = robot.execute_action_chunk([[0]*14], control_dt_s=.05, request_id='req')
    assert result['ok'] and result['executed_steps'] == 2
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(records) == 1 and records[0]['event'] == 'native_wire_event'
    assert records[0]['native_wire']['raw']['event_b64'] == 'real-native-terminal'
    robot.close()


def test_unavailable_command_frame_fails_before_any_write():
    robot, stub = robot_with_stub(('environment_world',))
    with pytest.raises(ValueError, match='does not declare model frame'):
        robot.execute_action_chunk([[0]*14], control_dt_s=.05)
    stub.execute.assert_not_called()
    robot.close()


def test_native_model_gripper_is_converted_by_checkpoint_calibration_without_clamping():
    robot, stub = robot_with_stub()
    robot.vla_profile['gripper_convention'] = 'native'
    robot.vla_profile['gripper_calibration'] = {'encoding': 'linear_opening',
        'direction': 'positive_opens', 'arms': [{'closed': .1, 'open': 1.9}]*2}
    for cap in stub.describe(3).capabilities:
        cap.definition.semantics.CopyFrom(struct({'gripper_normalization': ('official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range'), 'gripper_closed': 0, 'gripper_open': 1.89}))
    robot.execute_action_chunk([[0, 0, 0, 0, 0, 0, 1.0]*2], control_dt_s=.05)
    assert all(t['action']['steps'][0][6] == pytest.approx(.5)
               for t in stub.execute.call_args.args[0])
    # Out-of-range native model targets remain out of range for the runtime's
    # schema to reject; the platform must not silently rewrite the trajectory.
    robot.execute_action_chunk([[0, 0, 0, 0, 0, 0, 2.8]*2], control_dt_s=.05)
    assert all(t['action']['steps'][0][6] == pytest.approx(1.5)
               for t in stub.execute.call_args.args[0])
    stub.execute.reset_mock()
    stub.describe(3).capabilities[1].definition.semantics.Clear()
    with pytest.raises(ValueError, match='requires declared bounds'):
        robot.execute_action_chunk([[0]*14], control_dt_s=.05)
    stub.execute.assert_not_called()
    robot.close()

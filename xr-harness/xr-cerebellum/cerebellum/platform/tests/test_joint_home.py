"""Generic application Home: explicit reference, timebase, velocity and episode fences."""
import pytest
import joint_home


def declaration():
    facts = dict(joint_names=['q1','q2'], velocity_limits_rad_s=[1,2], transition_dt_s=.03,
        reference_field='home_reference',position_field='joints_pos',unit='rad',
        reference_kind='episode_initial_measured',episode_input='expected_episode_id')
    cap = dict(instance_id='arm.7',capability='move_joints',definition=dict(access='write',
        input={'properties':{'joint_positions':{},'completion':{'enum':['commands_sent']},'expected_episode_id':{}}},
        semantics=dict(joint_home=facts, control_dt_s=.04, default_joint_tolerance_rad=.05)))
    descriptor = {'rap_capabilities':[cap,dict(instance_id='arm.7',capability='state',definition={'access':'read'})]}
    state = {'arm.7':dict(joints_pos=[0,0],episode_id='e1',home_reference=dict(joint_positions=[.6,-.8],
        episode_id='e1',joint_names=['q1','q2'],unit='rad',source='measured at episode start'))}
    return descriptor,state


def test_generic_path_respects_native_transition_velocity_and_retains_gripper():
    descriptor, states = declaration()
    caps = joint_home.rows(descriptor)
    batches, goals, episode = joint_home.path(caps,states,.1)
    assert len(batches) == 20 and goals == {'arm.7':[.6,-.8]} and episode == 'e1'
    previous = [0,0]
    for batch in batches:
        action = batch[0]['action']
        assert action['expected_episode_id'] == 'e1'
        assert 'gripper' not in action
        assert all(abs(a-b) <= v*.03+1e-10 for a,b,v in zip(action['joint_positions'],previous,[1,2]))
        previous = action['joint_positions']
    assert previous == [.6,-.8]


@pytest.mark.parametrize('field,value', [('episode_id','old'),('unit','degrees'),('joint_names',['q2','q1']),('source','')])
def test_invalid_reference_rejected_before_writes(field,value):
    descriptor, states = declaration()
    states['arm.7']['home_reference'][field] = value
    with pytest.raises(ValueError):joint_home.path(joint_home.rows(descriptor),states,2)


def test_missing_motion_facts_do_not_invent_home():
    descriptor,_ = declaration()
    del descriptor['rap_capabilities'][0]['definition']['semantics']['joint_home']['velocity_limits_rad_s']
    assert joint_home.rows(descriptor) == []


def test_home_router_uses_generic_only_when_native_home_is_absent(monkeypatch):
    from types import SimpleNamespace
    from client import runtime
    descriptor,_ = declaration()
    profile = {'descriptor': descriptor}
    source = SimpleNamespace(task_id='home-test', machine_id='machine-a',
        profile_copy=lambda: profile, operation_record=lambda: {'pin': 'fixed'})
    calls = []
    monkeypatch.setattr(joint_home,'execute',lambda host,task,src,duration: calls.append('generic') or {'ok':True})
    monkeypatch.setattr(runtime,'_declared_home',lambda *a,**kw: calls.append('native') or {'ok':True})
    assert runtime._motion_return_home('home-test',execution_source=source)['ok']
    descriptor['rap_capabilities'].append(dict(instance_id='arm.7',capability='return_home',definition={'kind':'action'}))
    assert runtime._motion_return_home('home-test',execution_source=source)['ok']
    assert calls == ['generic','native']
    descriptor['rap_capabilities'].pop()
    monkeypatch.setattr(runtime,'SYSTEM0_BY_ID',{'machine-a':profile})
    monkeypatch.setattr(runtime,'_system0_capability',lambda *a: True)
    monkeypatch.setattr(runtime,'_system0_execution_id',lambda: 'machine-a')
    monkeypatch.setattr(runtime,'_system0_motion_addr',lambda *a: 'localhost:1234')
    assert runtime._motion_return_home('home-test')['ok']
    assert calls[-1] == 'generic'


def test_home_slot_retries_only_before_dispatch(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    class Busy(Exception):
        def __init__(self,code):self.code=code
    attempts=[]
    @contextmanager
    def slot(**kw):
        attempts.append(kw)
        if len(attempts)==1:raise Busy('run_busy')
        yield {'owner':'home'}
    monkeypatch.setattr(joint_home.time,'sleep',lambda _:None)
    ops=SimpleNamespace(_direct_motion_slot=slot,ActionError=Busy)
    with joint_home._home_slot(ops,address='same') as value:assert value['owner']=='home'
    assert len(attempts)==2


def test_execution_uses_shared_gateway_preemption_and_measured_arrival(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from google.protobuf.struct_pb2 import Struct
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot import rap_transport
    from domains import action_ops
    descriptor, states = declaration()
    calls = []
    class Transport:
        def __init__(self,*args,**kw):self.state=SimpleNamespace(Read=None);self.reads=0
        def _once(self,*a,**kw):
            self.reads+=1
            value=dict(states['arm.7'])
            if self.reads>1:value['joints_pos']=[.6,-.8]
            values=Struct();values.update(value)
            return pb.DataFrame(samples=[pb.Sample(target=pb.TargetRef(instance_id='arm.7',capability='state'),values=values)])
        def execute_batches(self,batches,**kw):
            calls.append((batches,kw));assert callable(kw['preempt_check'])
            return pb.ActionStatus(status='succeeded'),10.,''
    monkeypatch.setattr(rap_transport,'RapTransport',Transport)
    monkeypatch.setattr(action_ops,'_declared_home_owner',lambda *a:nullcontext())
    monkeypatch.setattr(action_ops,'_preempt_check',lambda:lambda:None)
    monkeypatch.setattr(joint_home,'_home_slot',lambda *a,**kw:nullcontext({'routing':{}}))
    source=SimpleNamespace(machine_id='same',motion_addr='localhost:1234',profile_copy=lambda:{'descriptor':descriptor},
        operation_record=lambda:{'bindings':[]})
    host=SimpleNamespace(_control_guarded=lambda *a:nullcontext(),_settings_snapshot=lambda:{'home_duration_s':2.})
    result=joint_home.execute(host,'home-test',source)
    assert result['ok'] and result['arms'][0]['joint_error_rad']==0
    assert len(calls)==1 and len(calls[0][0])==50

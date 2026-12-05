from types import SimpleNamespace
import copy
import pytest
import server  # bootstrap the shared runtime defaults before admission imports
from domains.run_admission import _restart_terminal_simulation,RunAdmissionCancelled
from domains.system0 import _interactive_episode_budget

PROFILE={'kind':'input','descriptor':{'rap_devices':[{'instance_id':'world','type':'simulation'}],
 'rap_capabilities':[{'instance_id':'environment','capability':name,'definition':{'access':access}}
                     for name,access in [('state','read'),('reset','write')]]}}


def test_only_new_task_on_terminal_declared_simulation_is_restarted(monkeypatch):
    import motion_client
    states=iter([{'episode_id':'old','done':True},{'episode_id':'new','done':False}])
    monkeypatch.setattr(motion_client,'stub_raw',lambda address:SimpleNamespace(env_read=lambda method:next(states)))
    resets=[]
    srv=SimpleNamespace(_reset_simulation_before_run=lambda *a,**k:resets.append((a,k)))
    source=object()
    result=_restart_terminal_simulation(srv,'g',PROFILE,'new-g:1',source,lambda:False)
    assert result['previous_episode_id']=='old' and result['episode_id']=='new'
    assert resets[0][1]['execution_source'] is source and resets[0][1]['motion_addr']=='new-g:1'
    assert resets[0][1]['expected_episode_id'] == 'old' and resets[0][1]['interactive']


@pytest.mark.parametrize('current,expected', [
    (1800, {'disable_cap': True}), (None, {'disable_cap': True}), (2400, {'cap': 2400}),
])
def test_interactive_budget_uses_declared_field_names(current, expected):
    description = {'episode_budget': dict(unit='native_control_steps', applies_to='new_episode',
        limit_option='cap', disable_option='disable_cap', default_state_field='native',
        current_state_field='current'), 'reset_options': {'properties': {
            'cap': {'type': 'integer'}, 'disable_cap': {'type': 'boolean'}}}}
    assert _interactive_episode_budget(description, dict(native=1800, current=current)) == expected
    assert _interactive_episode_budget({}, {}) is None


@pytest.mark.parametrize('variant',['physical','missing_reset','active','cancelled'])
def test_no_reset_for_physical_undeclared_active_or_cancelled(monkeypatch,variant):
    import motion_client
    profile=copy.deepcopy(PROFILE)
    if variant=='physical':profile['descriptor']['rap_devices'][0]['type']='robot'
    if variant=='missing_reset':profile['descriptor']['rap_capabilities'].pop()
    reads=[];resets=[]
    def read(method):
        reads.append(method)
        return {'episode_id':'old','done':variant!='active'}
    monkeypatch.setattr(motion_client,'stub_raw',lambda address:SimpleNamespace(env_read=read))
    srv=SimpleNamespace(_reset_simulation_before_run=lambda *a,**k:resets.append(k))
    if variant=='cancelled':
        with pytest.raises(RunAdmissionCancelled):_restart_terminal_simulation(srv,'g',profile,'new-g:1',None,lambda:True)
    else:assert _restart_terminal_simulation(srv,'g',profile,'new-g:1',None,lambda:False) is None
    assert not resets
    if variant in ('physical','missing_reset'):assert not reads

@pytest.mark.parametrize('after',[{}, {'episode_id':'old','done':False}, {'episode_id':'new','done':True}])
def test_reset_requires_new_nonterminal_episode_proof(monkeypatch,after):
    import motion_client
    states=iter([{'episode_id':'old','done':True},after])
    monkeypatch.setattr(motion_client,'stub_raw',lambda address:SimpleNamespace(env_read=lambda method:next(states)))
    srv=SimpleNamespace(_reset_simulation_before_run=lambda *a,**k:None)
    with pytest.raises(ValueError,match='did not confirm'):
        _restart_terminal_simulation(srv,'g',PROFILE,'new-g:1',None,lambda:False)

"""Both old and enhanced RAP contracts through the same MCP client."""
from copy import deepcopy
import pytest
from google.protobuf.json_format import MessageToDict
from jsonschema import ValidationError

from robot_toolset_mcp.agent_contract import agent_capability
from robot_toolset_mcp.rap_client import RapClient
from test_rap_mcp import Backend


def enhanced(backend):
    for cap in backend.description['capabilities']:
        d = cap['definition']
        if d['kind'] != 'action': continue
        p = d['input']['properties']
        p['duration_mode'] = {'enum': ['fixed_steps', 'auto'], 'default': 'fixed_steps'}
        defaults = {'duration_mode': 'auto'}
        if cap['capability'] == 'move_eef':
            p['pose_reference'] = {'enum': ['native_eef', 'grasp_center'], 'default': 'native_eef'}
            p['require_gripper_reached'] = {'type': 'boolean', 'default': True}
            defaults.update(pose_reference='grasp_center', require_gripper_reached=False)
        d['semantics'].update(agent_action_defaults=defaults, automatic_duration='Full native trajectory plus settling.')
    backend.description['read_cache_policy'] = 'explicit_accept_cached'


def targets():
    return [{'instance_id': 'left', 'capability': 'move_eef',
             'action': {'target_pose': [0, 0, .5, 0, 0, 0, 1]}}]


@pytest.mark.parametrize('modern', [False, True])
def test_old_and_enhanced_backend_wire_contract(tmp_path, modern):
    backend = Backend()
    if modern: enhanced(backend)
    client = RapClient(backend.address, artifact_dir=tmp_path)
    try:
        if modern:
            client.environment['backend'] = 'robodojo'
        source = targets()
        result = client.execute(source, confirm_motion=True)
        assert result['ok']
        action = MessageToDict(backend.actions[-1].targets[0].action)
        assert source == targets()  # normalized wire request must not mutate caller history
        schema = client.capabilities[('left', 'move_eef')]['definition']['input']['properties']
        if modern:
            assert action['duration_mode'] == 'auto'
            assert action['pose_reference'] == 'grasp_center'
            assert action['require_gripper_reached'] is False
            assert 'steps' not in schema and 'steps' not in action
            backend.plan_result = {'ok': True, 'required_steps': 40}
            preview = client.execute(source)
            assert preview['planning']['ok'] and not preview['executed']
            assert MessageToDict(backend.plan_request.targets[0].action) == action
            for invalid in ({'steps': 10}, {'pose_reference': 'native_eef'}, {'duration_mode': 'fixed_steps'}):
                bad = targets()
                bad[0]['action'].update(invalid)
                with pytest.raises(ValidationError): client.execute(bad, confirm_motion=True)
        else:
            assert 'steps' in schema
            assert action == source[0]['action']
            assert client.execute(source)['planning']['ok'] is None
        frame = client.read(max_age_ms=0)
        assert backend.reads[-1].accept_cached is modern
        assert frame['samples'][0]['timestamp_unix_ns'] == '1234567000'
        client.read(max_age_ms=100)
        assert not backend.reads[-1].accept_cached
        assert backend.reads[-1].max_age_ms == 100
    finally:
        client.close()
        backend.close()


def test_unadvertised_and_invalid_defaults_are_not_guessed():
    backend = Backend()
    try:
        original = next(c for c in backend.description['capabilities'] if c['capability'] == 'move_eef')
        copied, defaults = agent_capability(original)
        assert copied == original and not defaults
        enhanced(backend)
        cap = next(c for c in backend.description['capabilities'] if c['capability'] == 'move_eef')
        source = deepcopy(cap)
        view, defaults = agent_capability(cap)
        assert cap == source and view != source
        cap['definition']['semantics']['agent_action_defaults']['require_gripper_reached'] = 0
        with pytest.raises(ValueError): agent_capability(cap)
    finally:
        backend.close()

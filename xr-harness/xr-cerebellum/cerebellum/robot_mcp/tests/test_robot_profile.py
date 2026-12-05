import copy
import json
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, ImageContent
from robot_toolset_mcp.robot_profile import RobotPolicy, describe_page


def setup(tmp_path):
    now = [0.0]
    p = RobotPolicy(tmp_path, lambda: now[0])
    env = {'episode_id': 'e1', 'state': {'steps': 0}}
    batches = [[{'instance_id': 'left', 'capability': 'move_joints', 'action': {
        'joint_positions': [0.123456789012345, 0, 0, 0, 0, 0], 'gripper': .185185185, 'steps': 1}}] for _ in range(50)]
    inference = {'expected_episode_id': 'e1', 'format': 'openpi_joint14', 'batches': batches,
                 'raw_actions': [[0.123456789012345]*14]*50, 'validation_errors': []}
    args = dict(proposal_id='', batches=None, correction_reason='', episode='e1', env=env)
    return p, now, env, inference, args


def test_lossless_proposal_no_edit_or_replay(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    out = p.propose(inf, env)
    args['proposal_id'] = out['proposal_id']
    batches, provenance = p.resolve(**args)
    assert batches == inf['batches'] and len(batches) == 50
    assert provenance['mode'] == 'vla_original'
    assert json.loads(open(out['original_artifact']['path']).read()) == inf
    assert len(json.dumps(out)) < 4000
    batches[0][0]['action']['gripper'] = 1
    assert p.resolve(**args)[0] == inf['batches']
    with pytest.raises(ValueError, match='no change'):
        p.resolve(**{**args, 'batches': inf['batches']})
    p.invalidate()
    with pytest.raises(ValueError, match='consumed'):
        p.resolve(**args)


@pytest.mark.parametrize('change', ['time', 'steps', 'episode', 'invalid'])
def test_stale_or_invalid_proposals_never_execute(tmp_path, change):
    p, now, env, inf, args = setup(tmp_path)
    if change == 'invalid': inf['validation_errors'] = [{'batch': 0, 'error': 'bad joint'}]
    args['proposal_id'] = p.propose(inf, env)['proposal_id']
    if change == 'time': now[0] = 601
    if change == 'steps': env['state']['steps'] = 1
    if change == 'episode': env['episode_id'] = 'e2'
    with pytest.raises(ValueError): p.resolve(**args)


def observed(episode='e1', images=True, states=True):
    return CallToolResult(content=[ImageContent(type='image', mimeType='image/jpeg', data='fake')] if images else [],
        structuredContent={'visual_feedback': {'id': 'obs1', 'status': 'ready'},
        'samples': [{'target': {'instance_id': 'left', 'capability': 'state'}, 'values': {
            'episode_id': episode, 'end_pose': [0, 0, 1, 0, 0, 0, 1], 'gripper': 0}}] if states else []})


def test_direct_actions_need_no_observation_or_reason(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    now[0] = 86400
    batches, provenance = p.resolve(**{**args, 'batches': inf['batches']})
    assert batches == inf['batches'] and provenance == {'mode': 'direct'}
    assert not hasattr(p, 'evidence')
    with pytest.raises(ValueError, match='nonempty'):
        p.resolve(**args)
    with pytest.raises(ValueError, match='expected_episode_id'):
        p.resolve(**{**args, 'batches': inf['batches'], 'episode': 'old'})


def test_wire_eef_without_camera_or_correction_fields(tmp_path):
    import asyncio
    from unittest.mock import patch
    from test_rap_mcp import Backend, target
    from robot_toolset_mcp.config import McpConfig
    from robot_toolset_mcp.server import build_mcp

    backend = Backend()
    cfg = McpConfig(sam3_address='', pose_address='', grasp_address='', robot_address='',
        artifact_dir=tmp_path, log_path=tmp_path/'audit.jsonl',
        rap_endpoint=backend.address, robot_profile=True)

    async def run():
        server = build_mcp(cfg)
        with patch('robot_toolset_mcp.rap_client.RapClient.read', side_effect=RuntimeError('camera offline')) as read:
            result = await server.call_tool('execute_action', {'batches': [[target('right')]],
                'expected_episode_id': 'episode-1', 'confirm_motion': True})
        read.assert_not_called()
        assert len(backend.actions) == 1
        assert result.structuredContent['provenance']['mode'] == 'direct'
        assert result.structuredContent['visual_feedback']['status'] == 'unavailable'
        assert not result.isError
        with pytest.raises(Exception):
            await server.call_tool('execute_action', {'batches': [[target(action={'target_pose': [0]})]],
                'expected_episode_id': 'episode-1', 'confirm_motion': True})
        assert len(backend.actions) == 1

    try:
        asyncio.run(run())
    finally:
        backend.close()


def test_edit_needs_no_visual_token_or_reason(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    proposal = p.propose(inf, env)
    now[0] = 240
    batches, provenance = p.resolve(**{**args, 'proposal_id': proposal['proposal_id'],
        'proposal_edits': [{'op': 'delete', 'start': 30, 'end': 50}]})
    assert batches == inf['batches'][:30] and provenance['mode'] == 'vla_edited'
    assert json.loads(open(provenance['edit_artifact']['path']).read())['diff']


def test_describe_lossless_bounded_sections():
    cap = {'instance_id':'left','capability':'move_eef','verification':{},
           'definition':{'kind':'action','profile':'rap://test','semantics':{'long':'collision 中文 '*3000}}}
    client = SimpleNamespace(capabilities={('left','move_eef'):cap}, description={'protocol_version':'2'}, environment={})
    assert len(json.dumps(describe_page(client))) < 2000
    offset=0; parts=[]
    while True:
        page = describe_page(client, 'left','move_eef','semantics',offset)
        assert len(json.dumps(page, ensure_ascii=False)) < 3500
        parts.append(page['json_fragment'])
        if page['next_offset'] is None: break
        offset=page['next_offset']
    assert json.loads(''.join(parts)) == cap['definition']['semantics']
    with pytest.raises(ValueError): describe_page(client,'unknown','move_eef','input')


def test_describe_distinguishes_missing_and_ambiguous_capabilities():
    caps = {('camera.front', name): {'instance_id': 'camera.front', 'capability': name,
            'definition': {'kind': 'observation', 'profile': 'rap://test', 'output': {}}}
            for name in ('rgb', 'rgb_stream')}
    client = SimpleNamespace(capabilities=caps)
    with pytest.raises(ValueError, match='Depth is not exposed by this MCP'):
        describe_page(client, 'camera.front', 'depth', 'output')
    with pytest.raises(ValueError, match='No advertised capability matches'):
        describe_page(client, 'unknown', 'rgb', 'output')
    with pytest.raises(ValueError, match='2 capabilities match'):
        describe_page(client, 'camera.front', section='output')
    assert describe_page(client, 'camera.front', 'rgb', 'output')['data'] == {}


def test_wire_original_chunk_and_direct_actions_without_images(tmp_path):
    import asyncio
    from unittest.mock import patch
    from PIL import Image
    from test_dsh_contract import joint_backend, binding
    from robot_toolset_mcp.config import McpConfig
    from robot_toolset_mcp.server import build_mcp
    from robot_toolset_mcp.robot_profile import CORE_TOOLS
    from robot_toolset_mcp.rap_client import as_dict
    backend = joint_backend()
    image = tmp_path/'rgb.jpg'; Image.new('RGB',(32,32),'green').save(image)
    observation = {'samples': [
        {'target': {'instance_id': arm, 'capability':'state'}, 'values': {
            'episode_id':'episode-1','joints_pos':[0]*6,'gripper':1}} for arm in ('left','right')] + [
        {'target':{'instance_id':cam,'capability':'rgb'}, 'encoding':'jpeg','path':str(image)}
        for cam in binding()['cameras'].values()]}
    rows = [[.123456789012345]*6+[.4]+[-.012345678901234]*6+[.8] for _ in range(50)]
    cfg = McpConfig(sam3_address='',pose_address='',grasp_address='',robot_address='',
        artifact_dir=tmp_path,log_path=tmp_path/'audit.jsonl',rap_endpoint=backend.address,
        vla_uri='ws://unused',rap_vla_binding=binding(),robot_profile=True, rap_vla_enabled=True, rap_extra_tools=('object_segment',))
    async def run():
        server = build_mcp(cfg)
        assert CORE_TOOLS <= {t.name for t in await server.list_tools()}
        execute = next(t for t in await server.list_tools() if t.name == 'execute_action')
        assert 'evidence_id' not in execute.inputSchema['properties']
        assert 'object_segment' in CORE_TOOLS
        health = (await server.call_tool('toolset_health', {'services': ['robot']}))[1]
        assert health['extensions'] == {}
        health = (await server.call_tool('toolset_health', {'services': ['sam3']}))[1]
        assert health['extensions']['object_segment']['enabled']
        with patch('robot_toolset_mcp.bridge.ToolsetBridge.sam3_segment', return_value={'found': True}) as segment:
            result = await server.call_tool('object_segment', {'image_path': str(image), 'prompt': 'block'})
            assert result[1] == {'found': True}
            segment.assert_called_once_with(str(image), 'block', 0.5, False)
        with patch('robot_toolset_mcp.rap_client.RapClient.read', return_value=observation), \
             patch('robot_toolset_mcp.openpi.infer', return_value={'actions':rows}):
            result = await server.call_tool('vla_infer', {'instruction':'stack bowls'})
            assert len([c for c in result.content if c.type=='image']) == 3
            assert result.structuredContent['episode_progress']['episode_id']=='episode-1'
            data = result.structuredContent
            assert 'batches' not in data and data['batch_count']==50
            args = {'proposal_id':data['proposal_id'],'expected_episode_id':'episode-1','confirm_motion':True}
            preview = await server.call_tool('execute_action',{**args,'confirm_motion':False})
            assert not backend.actions
            assert preview.structuredContent['batch_count']==50
            executed = await server.call_tool('execute_action',args)
            assert executed.structuredContent['feedback_count']==50
            assert executed.structuredContent['episode_progress']['status']=='available'
            assert len(backend.actions)==50
            for message in backend.actions:
                assert as_dict(message.targets[0].action)['joint_positions'] == rows[0][:6]
                assert as_dict(message.targets[1].action)['gripper'] == .8
            with pytest.raises(Exception, match='consumed'): await server.call_tool('execute_action',args)
            original = json.loads(Path(data['original_artifact']['path']).read_text())
            correction = {'batches':original['batches'][:1], 'expected_episode_id':'episode-1', 'confirm_motion':True}
            await server.call_tool('execute_action',correction)
            assert len(backend.actions)==51
            fresh = (await server.call_tool('vla_infer', {'instruction':'grasp the bowl'})).structuredContent
            page = await server.call_tool('robot_get_proposal', {'proposal_id':fresh['proposal_id'], 'offset':10, 'limit':2})
            assert page[1]['batches'][0]['index']==10
            obs = await server.call_tool('robot_get_obs',{})
            edit_args={'proposal_id':fresh['proposal_id'],'expected_episode_id':'episode-1',
                'correction_reason':'Fresh RGB shows failed grasp; close left gripper during the selected rows and verify lift.',
                'proposal_edits':[{'op':'update','start':10,'end':20,'instance_id':'left',
                    'gripper':0,'joint_offsets':[None,None,.01,None,None,None]},
                    {'op':'delete','start':30,'end':50}], 'confirm_motion':False}
            preview = await server.call_tool('execute_action',edit_args)
            assert len(backend.actions)==51
            prov=preview.structuredContent['provenance']
            assert prov['mode']=='vla_edited' and prov['diff_summary']['edited_batch_count']==30
            result=await server.call_tool('execute_action',{**edit_args,'confirm_motion':True})
            assert len(backend.actions)==81
            for i,message in enumerate(backend.actions[51:]):
                left=as_dict(message.targets[0].action);right=as_dict(message.targets[1].action)
                assert right['joint_positions']==rows[0][7:13] and right['gripper']==.8
                assert left['gripper']==(0 if 10<=i<20 else .4)
                assert left['joint_positions'][2]==rows[0][2]+(.01 if 10<=i<20 else 0)
            p=result.structuredContent['provenance']
            audit=json.loads(Path(p['edit_artifact']['path']).read_text())
            dispatch=json.loads(Path(p['execution_artifact']['path']).read_text())
            assert audit['batches']==dispatch['batches'] and audit['diff']
            with pytest.raises(Exception,match='consumed'):
                await server.call_tool('execute_action',{**edit_args,'confirm_motion':True})
    from pathlib import Path
    try: asyncio.run(run())
    finally: backend.close()


def test_terminal_prepare_failure_preserves_partial_execution():
    from robot_toolset_mcp.robot_profile import summarize_execution
    value = {'status':'failed', 'executed_sequence':'10', 'result':{'completion':'not_executed','executed_steps':0}}
    summary = summarize_execution(value)['execution_summary']
    assert summary['committed_batch_count']==10 and summary['partial_execution']
    assert 'Earlier batches DID execute' in summary['interpretation']
    assert 'execution_summary' not in value
    assert not summarize_execution({'status':'failed','executed_sequence':'0'})['execution_summary']['partial_execution']


def test_control_budget_is_not_physics_steps():
    from robot_toolset_mcp.robot_profile import episode_progress, current_progress
    snapshot={'episode_id':'e','state':{'steps':50,'physics_steps':500,'step_limit':800,
        'remaining_steps':750,'done':False,'success':False}, 'score':{'score':0}}
    p=episode_progress(snapshot)
    assert p['control_steps']==50 and p['physics_steps']==500
    assert p['remaining_control_steps']==750 and p['control_step_limit']==800
    assert current_progress(SimpleNamespace(env_state=lambda **kw:snapshot))==p
    def failed(**kwargs): raise RuntimeError('Env temporarily unavailable')
    p=current_progress(SimpleNamespace(env_state=failed))
    assert p['status']=='unavailable' and 'control_steps' not in p
    assert 'Execution outcome is unchanged' in p['instruction']


@pytest.mark.parametrize('change', ['unchanged', 'steps', 'physics_steps', 'episode', 'consumed'])
def test_stationary_simulation_proposal_survives_review_delay(tmp_path, change):
    p, now, env, inf, args = setup(tmp_path)
    p.step_driven = True
    env['state']['physics_steps'] = 0
    obs = observed()
    obs.structuredContent['samples'][0]['values']['simulation_step'] = 0
    inf['observation'] = obs.structuredContent
    out = p.propose(inf, env)
    assert out['expires_after_s'] is None and out['validity'] == 'simulation_state'
    args['proposal_id'] = out['proposal_id']
    now[0] = 86400
    assert p.proposal_page(out['proposal_id'], env)['expires_in_s'] is None
    if change in ('steps', 'physics_steps'): env['state'][change] += 1
    if change == 'episode': env['episode_id'] = 'other'
    if change == 'consumed': p.invalidate()
    if change == 'unchanged': assert p.resolve(**args)[0] == inf['batches']
    else:
        with pytest.raises(ValueError): p.resolve(**args)


def test_simulation_proposal_requires_matching_observation_and_clock(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    p.step_driven = True
    env['state']['physics_steps'] = 10
    inf['observation'] = observed().structuredContent
    inf['observation']['samples'][0]['values']['simulation_step'] = 0
    with pytest.raises(ValueError, match='simulation state changed'): p.propose(inf, env)
    env['state'].pop('physics_steps')
    args['proposal_id'] = p.propose(inf, env)['proposal_id']
    now[0] = 601
    with pytest.raises(ValueError, match='expired'): p.resolve(**args)


def test_proposal_calibration_is_not_arm_state(tmp_path):
    p, now, env, inf, args = setup(tmp_path)
    p.step_driven = True
    env['state']['physics_steps'] = 0
    inf['observation'] = observed().structuredContent
    inf['observation']['samples'][0]['values']['simulation_step'] = 0
    inf['observation']['samples'].append({
        'target': {'instance_id': 'camera.front', 'capability': 'camera_geometry'},
        'values': {'K': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}})
    assert p.propose(inf, env)['validity'] == 'simulation_state'

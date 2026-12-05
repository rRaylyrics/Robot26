"""Switch the same MCP configuration between real-device contracts and a simulation fixture."""
import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path

from jsonschema import Draft202012Validator
import pytest

from robot_toolset_mcp.config import McpConfig, load_config
from robot_toolset_mcp.server import build_mcp
from test_rap_mcp import Backend


def test_endpoint_only_switches_schemas_semantics_and_tools(tmp_path):
    physical, simulation = Backend('ex001', env=False), Backend(recording=True)
    try:
        config_file = tmp_path/'mcp.json'
        config_file.write_text(json.dumps({'services': {'rap': physical.address}, 'mcp': {
            'artifact_dir': str(tmp_path), 'log_path': str(tmp_path/'audit.jsonl')}}))
        config = load_config(config_file)
        async def run():
            physical_mcp = build_mcp(config)
            tools = {t.name: t for t in await physical_mcp.list_tools()}
            assert {'execute_action','execute_policy','robot_status','robot_get_state','robot_get_obs','robot_get_video_streams'} <= tools.keys()
            assert not {'robot_reset','robot_env_score','robot_start_recording','robot_get_recording','vla_infer'} & tools.keys()
            schema = tools['execute_action'].inputSchema
            assert not {'expected_episode_id','proposal_id','proposal_edits','video_frames'} & schema['properties'].keys()
            action = {'batches': [[{'instance_id':'gripper.left','capability':'set_position','action':{'position':1.5}}]]}
            Draft202012Validator(schema).validate(action)  # radian value > 1 is valid here
            with pytest.raises(Exception):
                Draft202012Validator(schema).validate({'batches': [[{'instance_id':'left','capability':'set_gripper_position','action':{'gripper':1.5}}]]})
            assert 'environment_world' not in physical_mcp.instructions
            assert 'No Env backend' in physical_mcp.instructions
            assert 'x-msi-ex001-10' in physical_mcp.instructions
            assert 'commands_sent' in physical_mcp.instructions
            for c in physical.description['capabilities']:
                if c['definition']['kind']=='action':
                    assert c['definition']['summary'] in physical_mcp.instructions
            assert (await physical_mcp.call_tool('robot_describe',{'section':'devices'}))[1]['data'] == physical.description['devices']
            with pytest.raises(Exception):
                await physical_mcp.call_tool('robot_describe',{'instance_id':'right'})
            sim_mcp = build_mcp(replace(config, rap_endpoint=simulation.address))
            sim_tools = {t.name:t for t in await sim_mcp.list_tools()}
            assert 'robot_env_score' in sim_tools
            assert not {'robot_reset', 'robot_start_recording'} & sim_tools.keys()
            assert 'expected_episode_id' in sim_tools['execute_action'].inputSchema['properties']
            assert 'environment_world' in sim_mcp.instructions and 'x-msi-ex001-10' not in sim_mcp.instructions
            assert not physical.actions and not simulation.actions and not physical.controls and not simulation.resets
        asyncio.run(run())
    finally:
        physical.close(); simulation.close()


def test_sensor_only_does_not_offer_motion(tmp_path):
    backend = Backend(env=False)
    try:
        backend.description['capabilities'] = [c for c in backend.description['capabilities'] if c['definition']['kind']=='observation']
        cfg = McpConfig(sam3_address='',pose_address='',grasp_address='',robot_address='',
            rap_endpoint=backend.address,artifact_dir=tmp_path,log_path=tmp_path/'audit.jsonl')
        names = {t.name for t in asyncio.run(build_mcp(cfg).list_tools())}
        assert {'robot_get_obs','robot_status','robot_describe','execute_policy'} <= names
        assert not {'execute_action','robot_safe_stop','robot_get_state','robot_reset','vla_infer'} & names
    finally: backend.close()


def test_operations_tools_unavailable_to_mcp_and_policy(tmp_path):
    removed = {'robot_reset', 'robot_safe_stop', 'robot_cancel_action',
               'robot_set_action_paused', 'robot_start_recording', 'robot_stop_recording'}
    backend = Backend(recording=True)
    try:
        cfg_file = tmp_path/'mcp.json'
        cfg_file.write_text(json.dumps({'services': {'rap': backend.address}, 'mcp': {
            'artifact_dir': str(tmp_path), 'log_path': str(tmp_path/'audit.jsonl')}}))
        cfg = load_config(cfg_file)
        async def run():
            server = build_mcp(cfg)
            assert not removed & {t.name for t in await server.list_tools()}
            for name in removed:
                with pytest.raises(Exception):
                    await server.call_tool(name, {})
                with pytest.raises(Exception):
                    await server.call_tool('execute_policy', {'code': f'result = rap.{name}()',
                                                             'confirm_motion': True})
                with pytest.raises(ValueError, match='unknown or unsupported'):
                    build_mcp(replace(cfg, rap_extra_tools=(name,)))
            legacy = build_mcp(replace(cfg, rap_endpoint=''))
            assert not removed & {t.name for t in await legacy.list_tools()}
            assert not backend.resets and not backend.recording_calls and not backend.stops
        asyncio.run(run())
    finally:
        backend.close()

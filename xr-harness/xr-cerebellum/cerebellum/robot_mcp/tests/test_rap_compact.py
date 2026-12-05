import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from robot_toolset_mcp.config import McpConfig, load_config
from robot_toolset_mcp.rap_server import FILE_POLICIES
from robot_toolset_mcp.rap_health import check_health
from robot_toolset_mcp.server import build_mcp
from test_rap_mcp import Backend


NATIVE_TOOLS = {'toolset_health', 'robot_describe', 'robot_status', 'robot_get_state',
    'robot_get_obs', 'execute_action', 'robot_get_action_status',
    'robot_env_describe', 'robot_env_state', 'robot_env_score',
    'execute_policy'}


class CompactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.backend = Backend(recording=True, reset_options={
            'type': 'object', 'properties': {'disable_step_limit': {'type': 'boolean'}},
            'additionalProperties': False})
        self.addCleanup(self.backend.close)
        self.config = McpConfig(sam3_address='127.0.0.1:1', pose_address='127.0.0.1:1',
            grasp_address='127.0.0.1:1', robot_address='', rap_endpoint=self.backend.address,
            artifact_dir=self.root, log_path=self.root/'audit.jsonl',
            policy_dir=Path(__file__).parents[1]/'policies')

    def test_auto_registration_and_unified_observations(self):
        async def run():
            server = build_mcp(self.config)
            descriptions = {t.name:t.description for t in await server.list_tools()}
            names = set(descriptions)
            self.assertIn('normalized_0_1', server.instructions)
            self.assertNotIn('six radians', str(descriptions))
            self.assertEqual(names, NATIVE_TOOLS)
            schemas = {t.name:t.inputSchema for t in await server.list_tools()}
            self.assertNotIn('max_age_ms', schemas['robot_get_obs']['properties'])
            bound = build_mcp(replace(self.config, rap_vla_binding={
                'action_profile': 'rap://robodojo/move-eef/v2', 'reference_frame': 'environment_world',
                'gripper_unit': 'normalized_0_1', 'arms': {'left': 'left', 'right': 'right'},
                'cameras': {'camera_front': 'camera.front', 'camera_left': 'camera.left_wrist',
                            'camera_right': 'camera.right_wrist'}}))
            self.assertEqual({t.name for t in await bound.list_tools()}, NATIVE_TOOLS)
            from robot_toolset_mcp.rap_client import RapClient
            original = RapClient.read
            calls = []
            def capture_read(client, **kwargs):
                calls.append(kwargs)
                return original(client, **kwargs)
            with patch.object(RapClient, 'read', capture_read):
                result = (await server.call_tool('robot_get_obs', {})).structuredContent
            self.assertEqual(calls[0]['max_age_ms'], 0)
            self.assertEqual(len(result['samples']), 5)
            result = (await server.call_tool('robot_get_obs', {'include_state': False})).structuredContent
            self.assertEqual(len(result['samples']), 3)
            result = (await server.call_tool('robot_get_obs', {'targets': [
                {'instance_id': 'left', 'capability': 'state'}]})).structuredContent
            self.assertEqual(len(result['samples']), 1)
            self.assertIn('values', result['samples'][0])
            for name in ('rap_move_eef', 'plan', 'policy_run'):
                with self.assertRaises(Exception):
                    await server.call_tool(name, {})
        asyncio.run(run())

    def test_explicit_extensions_and_unknown_name(self):
        async def run():
            extra = ('object_segment', 'plan', 'policy_list')
            server = build_mcp(replace(self.config, rap_extra_tools=extra))
            self.assertEqual({t.name for t in await server.list_tools()}, NATIVE_TOOLS | set(extra))
            policies = (await server.call_tool('policy_list', {}))[1]['policies']
            self.assertTrue(policies)
            self.assertTrue(all(p['name'] in FILE_POLICIES for p in policies))
        asyncio.run(run())
        for extra in (('typo',), ('robot_set_action_paused',), ('rap_move_eef',)):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'unsupported'):
                build_mcp(replace(self.config, rap_extra_tools=extra))

    def test_historical_recording_tool_is_explicit_and_returns_pixels(self):
        from test_recording_review import clip
        clip(self.root)
        async def run():
            server = build_mcp(replace(self.config, rap_extra_tools=('robot_get_recording',),
                                      rap_recording_dir=self.root))
            names = {t.name for t in await server.list_tools()}
            self.assertEqual(names, NATIVE_TOOLS | {'robot_get_recording'})
            listing = await server.call_tool('robot_get_recording', {})
            self.assertEqual(listing.structuredContent['total'], 1)
            result = await server.call_tool('robot_get_recording', {'recording_id': 'clip', 'camera': 'front'})
            self.assertEqual(sum(c.type == 'image' for c in result.content), 3)
            self.assertTrue(result.structuredContent['historical'])
            self.assertFalse(self.backend.actions)
        asyncio.run(run())

    def test_observation_tool_exists_for_state_only_runtime(self):
        self.backend.description['capabilities'] = [c for c in self.backend.description['capabilities']
            if c['definition']['kind'] == 'state']
        async def run():
            server = build_mcp(self.config)
            result = (await server.call_tool('robot_get_obs', {})).structuredContent
            self.assertEqual(len(result['samples']), 2)
        asyncio.run(run())

    def test_health_preserves_nine_tools_and_reports_hidden_extensions(self):
        async def run():
            server = build_mcp(self.config)
            def health(bridge, services):
                name = services[0]
                return {name: {'reachable': True, 'healthy': name != 'pose', 'model_loaded': True}}
            with patch('robot_toolset_mcp.bridge.ToolsetBridge.health', health):
                result = (await server.call_tool('toolset_health', {'services': [
                    'robot', 'sam3', 'pose', 'plan', 'policy']}))[1]
            self.assertTrue(result['robot']['healthy'])
            self.assertTrue(result['extensions']['object_segment']['available'])
            self.assertFalse(result['extensions']['object_segment']['enabled'])
            self.assertFalse(result['extensions']['object_pose']['available'])
            self.assertFalse(result['plan']['available'])
            self.assertTrue(result['policy']['available'])
            self.assertNotIn('object_name_to_grasp_pose', result['policy']['policies'])
            self.assertEqual({t.name for t in await server.list_tools()}, NATIVE_TOOLS)
            subset = (await server.call_tool('toolset_health', {'services': ['robot']}))[1]
            self.assertEqual(subset['extensions'], {})
            defaults = (await server.call_tool('toolset_health', {}))[1]
            self.assertEqual(set(defaults) - {'extensions', 'full_result_artifact'}, {'robot'})
            with self.assertRaises(Exception):
                await server.call_tool('toolset_health', {'services': ['typo']})
        asyncio.run(run())

    def test_model_checks_do_not_claim_readiness_or_leak_credentials(self):
        cfg = replace(self.config, plan_base_url='https://example.invalid', plan_api_key='secret',
            vlm_base_url='https://example.invalid', vlm_api_key='secret', vlm_model='test',
            vla_uri='ws://example.invalid:9000', rap_extra_tools=('plan',))
        with patch('socket.create_connection'):
            result = check_health(None, None, cfg, ['plan', 'vlm', 'vla'], FILE_POLICIES)
        self.assertTrue(result['plan']['reachable'])
        self.assertIsNone(result['plan']['available'])
        self.assertIsNone(result['plan']['healthy'])
        self.assertTrue(result['extensions']['plan']['enabled'])
        with patch('socket.create_connection', side_effect=OSError('secret')):
            result = check_health(None, None, cfg, ['plan', 'policy'], FILE_POLICIES)
        self.assertFalse(result['plan']['available'])
        self.assertTrue(result['policy']['available'])
        self.assertNotIn('secret', str(result))


    def test_extra_tools_config(self):
        config = self.root/'config.yaml'
        config.write_text('mcp:\n  rap_extra_tools: [plan, policy_list, plan]\n')
        self.assertEqual(load_config(config).rap_extra_tools, ('plan', 'policy_list'))
        for bad in ('plan', '[null]', '[1]'):
            config.write_text(f'mcp:\n  rap_extra_tools: {bad}\n')
            with self.assertRaises(ValueError):
                load_config(config)


    def test_bound_run_vla_opt_in_uses_new_inference_contract(self):
        from test_dsh_contract import joint_backend, binding
        backend = joint_backend()
        self.addCleanup(backend.close)
        config = replace(self.config, rap_endpoint=backend.address, vla_uri='ws://unused',
                         rap_vla_enabled=True, rap_vla_binding=binding(), rap_extra_tools=('run_vla',))
        async def run():
            server = build_mcp(config)
            with patch('robot_toolset_mcp.rap_vla.VlaBinding.infer', return_value={
                'raw_actions': [[0]*6+[.5]+[0]*6+[.5]], 'expected_episode_id': 'episode-1'}) as infer:
                result = (await server.call_tool('run_vla', {
                    'task': 'stack', 'subtask': 'pick', 'confirm_motion': True}))[1]
                infer.assert_called_once_with('stack\npick')
                self.assertTrue(result['rounds'][0]['execution']['ok'])
                self.assertEqual(len(backend.actions), 1)
            self.assertIn('run_vla', {t.name for t in await build_mcp(replace(config, robot_profile=True)).list_tools()})
        asyncio.run(run())

    def test_rgb_read_adds_geometry_once_in_both_profiles(self):
        import copy
        for robot_profile in (False, True):
            with self.subTest(robot_profile=robot_profile):
                backend = Backend()
                self.addCleanup(backend.close)
                cap = copy.deepcopy(next(c for c in backend.description['capabilities']
                                         if c['capability'] == 'state'))
                cap.update(instance_id='camera.front', capability='camera_geometry')
                backend.description['capabilities'].append(cap)
                async def run():
                    server = build_mcp(replace(self.config, rap_endpoint=backend.address,
                                              robot_profile=robot_profile))
                    targets = [{'instance_id': 'camera.front', 'capability': 'rgb'}]
                    with patch('robot_toolset_mcp.rap_client.RapClient.read', return_value={'samples': []}) as read:
                        await server.call_tool('robot_get_obs', {'targets': targets})
                        self.assertEqual(read.call_args.kwargs['targets'], targets + [
                            {'instance_id': 'camera.front', 'capability': 'camera_geometry'}])
                        self.assertEqual(len(targets), 1)
                        await server.call_tool('robot_get_obs', {'targets': read.call_args.kwargs['targets']})
                        self.assertEqual(len(read.call_args.kwargs['targets']), 2)
                asyncio.run(run())

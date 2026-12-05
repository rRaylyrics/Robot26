"""Wire-level MCP/RAP regression tests; no robot, simulator or model service required."""
import asyncio
import copy
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct
from jsonschema import Draft202012Validator

from robot_toolset_mcp.config import McpConfig, load_config
from robot_toolset_mcp.rap_client import RapClient, parse_endpoint
from robot_toolset_mcp.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from robot_toolset_mcp.server import build_mcp

FIXTURES = Path(__file__).parent / 'fixtures' / 'rap'


def struct(value):
    return ParseDict(value, Struct())


class Backend(rpc.StateServicer, rpc.MotionServicer, rpc.EnvServicer):
    def __init__(self, profile='robodojo', *, env=True, recording=False, reset_options=None):
        self.description = json.loads((FIXTURES / f'{profile}.json').read_text())
        self.has_env = env
        self.actions, self.resets = [], []
        self.reads = []
        self.recording_calls = []
        self.action_result = {'completion': 'commands_sent'}
        self.stops = 0
        self.env_reads, self.controls, self.status_requests = [], [], []
        self.terminal = 'succeeded'
        self.omit_terminal = False
        self.delay = 0
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.env_error = None
        self.server = grpc.server(ThreadPoolExecutor(max_workers=8))
        rpc.add_StateServicer_to_server(self, self.server)
        rpc.add_MotionServicer_to_server(self, self.server)
        # Describe is shared by State and Env in generated Python servicers.
        owner = self
        class Env(rpc.EnvServicer):
            def Describe(self, request, context):
                if owner.env_error:
                    context.abort(owner.env_error, 'env failure')
                if not owner.has_env:
                    context.abort(grpc.StatusCode.UNIMPLEMENTED, 'no env')
                return struct({'engine': 'test', 'tasks': ['stack_bowls'], 'recording': {'supported': recording, 'automatic_execute_action': recording},
                               **({'reset_options': reset_options} if reset_options is not None else {})})
            def GetState(self, request, context):
                owner.env_reads.append(request)
                result = pb.EnvState(episode_id='episode-1', state=struct({'step': 0}))
                if request.include_score:
                    result.score.CopyFrom(struct({'episode_id': 'episode-1', 'score': 0}))
                return result
            def SetRecording(self, request, context):
                assert request.HasField('enabled')
                owner.recording_calls.append('start' if request.enabled else 'stop')
                if request.enabled:
                    return struct({'status': 'recording', 'recording_id': 'test-video'})
                return struct({'status': 'saved', 'recording_id': 'test-video', 'files': [{'path': '/output/front.mp4'}]})
            def Reset(self, request, context):
                owner.resets.append(request)
                return pb.EnvState(episode_id='episode-2', state=struct({'step': 0}))
        rpc.add_EnvServicer_to_server(Env(), self.server)
        self.port = self.server.add_insecure_port('127.0.0.1:0')
        self.server.start()

    @property
    def address(self):
        return f'127.0.0.1:{self.port}/describe'

    def close(self):
        self.server.stop(0).wait()

    def Describe(self, request, context):
        return ParseDict(self.description, pb.Description())

    def GetStatus(self, request, context):
        self.status_requests.append(request)
        if request.WhichOneof('query') == 'action':
            yield pb.StatusResponse(action=pb.ActionStatus(action_id='action-1',
                request_id=request.action.request_id, status='succeeded', result=struct(self.action_result)))
        else:
            yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True, busy=False))

    def Read(self, request, context):
        self.reads.append(request)
        samples = []
        for t in request.targets:
            sample = pb.Sample(target=t, timestamp_unix_ns=1234567000, clock_id='source-clock',
                               timestamp_source='simulated', frame_id='environment_world')
            if t.capability == 'state':
                sample.values.CopyFrom(struct({'end_pose': [0,0,0,0,0,0,1], 'gripper': 0}))
            else:
                sample.data = b'camera-payload'
                sample.encoding = 'jpeg'
            samples.append(sample)
        yield pb.DataFrame(sequence=1, emitted_at_unix_ns=1234567890, samples=samples)

    def PlanAction(self, request, context):
        if not hasattr(self, 'plan_result'):
            return super().PlanAction(request, context)
        self.plan_request = request
        return struct(self.plan_result)

    def ExecuteAction(self, request_iterator, context):
        messages = list(request_iterator)
        self.actions.extend(messages)
        first = messages[0]
        self.started.set()
        yield pb.ActionEvent(type='accepted', action=pb.ActionStatus(action_id='action-1',
                            request_id=first.request_id, status='running', accepted_sequence=1))
        until = time.monotonic() + self.delay
        while time.monotonic() < until:
            if not context.is_active():
                self.cancelled.set()
                return
            time.sleep(.01)
        if not self.omit_terminal:
            for message in messages:
                yield pb.ActionEvent(type='progress', action=pb.ActionStatus(action_id='action-1',
                    request_id=first.request_id, status='running', executed_sequence=message.sequence,
                    result=struct({'target_reached': False, 'position_error_m': .01})))
            yield pb.ActionEvent(type='completed', action=pb.ActionStatus(action_id='action-1',
                request_id=first.request_id, status=self.terminal, executed_sequence=len(messages),
                error='test failure' if self.terminal == 'failed' else '', result=struct(self.action_result)))

    def Control(self, request, context):
        self.controls.append(request)
        command = request.WhichOneof('command')
        if command == 'stop':
            self.stops += 1
            return pb.ControlResponse(stopped=Empty())
        return pb.ControlResponse(action=pb.ActionStatus(action_id='action-1',
            status='cancelled' if command == 'cancel' else 'running', pause_requested=command == 'pause', result=struct(self.action_result)))


def target(instance='left', capability='move_eef', action=None):
    return {'instance_id': instance, 'capability': capability,
            'action': action if action is not None else {'target_pose': [0,0,0,0,0,0,1], 'gripper': .5}}


class RapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def backend(self, profile='robodojo', **kwargs):
        backend = Backend(profile, **kwargs)
        self.addCleanup(backend.close)
        return backend

    def client(self, backend):
        client = RapClient(backend.address, artifact_dir=self.root)
        self.addCleanup(client.close)
        return client

    def mcp(self, backend, extra=()):
        return build_mcp(McpConfig(sam3_address='127.0.0.1:1', pose_address='127.0.0.1:1',
            grasp_address='127.0.0.1:1', robot_address='127.0.0.1:1', rap_endpoint=backend.address,
            artifact_dir=self.root, log_path=self.root / 'audit.jsonl',
            policy_dir=Path(__file__).parents[1] / 'policies', rap_extra_tools=extra))

    def test_simulation_timeout_and_state_age_are_configured_in_schema(self):
        config_path = self.root/'mcp.yaml'
        config_path.write_text('mcp:\n  policy_timeout_s: 600\n  state_max_age_ms: 0\n')
        b = self.backend()
        config = replace(load_config(config_path), rap_endpoint=b.address,
            artifact_dir=self.root, log_path=self.root/'audit.jsonl')
        m = build_mcp(config)
        async def run():
            tools = {t.name: t for t in await m.list_tools()}
            self.assertEqual(tools['execute_policy'].inputSchema['properties']['timeout_s']['default'], 600)
            self.assertEqual(tools['robot_get_state'].inputSchema['properties']['max_age_ms']['default'], 0)
            await m.call_tool('robot_get_state', {})
            self.assertEqual(b.reads[-1].max_age_ms, 0)
            self.assertEqual(load_config().state_max_age_ms, 500)
            self.assertEqual(load_config().policy_timeout_s, 120)
        asyncio.run(run())
        config_path.write_text('mcp:\n  policy_timeout_s: .nan\n')
        with self.assertRaises(ValueError): load_config(config_path)

    def test_vla_disabled_keeps_direct_control_and_blocks_policy_bypass(self):
        async def check():
            b = self.backend()
            cfg = McpConfig(sam3_address="", pose_address="", grasp_address="", robot_address="",
                rap_endpoint=b.address, artifact_dir=self.root,
                log_path=self.root/'audit.jsonl', robot_profile=True,
                rap_vla_enabled=False, rap_vla_binding={'invalid': 'must not initialize'},
                rap_extra_tools=('execute_policy',))
            m = build_mcp(cfg)
            tools = {t.name for t in await m.list_tools()}
            self.assertFalse(tools & {'vla_infer','run_vla','robot_get_proposal'})
            self.assertTrue({'execute_action','robot_get_obs','execute_policy'} <= tools)
            self.assertIn('VLA is disabled', m.instructions)
            with self.assertRaises(Exception):
                await m.call_tool('vla_infer', {'instruction':'test'})
            with self.assertRaisesRegex(Exception, 'Additional properties'):
                await m.call_tool('execute_action', {'proposal_id':'old', 'confirm_motion':True})
            with self.assertRaises(Exception):
                await m.call_tool('execute_policy', {'code':'result = rap.vla_infer(instruction="test")'})
            # Preview only: direct EEF control remains exposed without dispatching motion.
            result = await m.call_tool('execute_action', {'batches':[[target()]],
                'expected_episode_id':'episode-1'})
            self.assertFalse(result.structuredContent['executed'])
            self.assertFalse(b.actions)
        asyncio.run(check())

    def test_endpoint_and_config(self):
        self.assertEqual(parse_endpoint('127.0.0.1:50055/describe'), ('127.0.0.1:50055', False))
        self.assertEqual(parse_endpoint('grpcs://[::1]:50055/rap.v2.State/Describe'), ('[::1]:50055', True))
        for bad in ['http://localhost:50055/describe', 'localhost', 'localhost:0', 'localhost:50055/other',
                    'grpc://user:password@localhost:5', 'localhost:50055?token=x',
                    'grpc://localhost:50055/rap.v1.State/Describe']:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_endpoint(bad)
        path = self.root / 'config.yaml'
        path.write_text('mcp:\n  motion_timeout_s: 180\nservices:\n  rap:\n    endpoint: 127.0.0.1:50055/describe\n')
        self.assertEqual(load_config(path).rap_endpoint, '127.0.0.1:50055/describe')
        self.assertEqual(load_config(path).motion_timeout_s, 180)

    def test_discovery_failures(self):
        b = self.backend()
        b.description['protocol_version'] = '1'
        with self.assertRaisesRegex(ValueError, 'version'):
            self.client(b)
        b.description['protocol_version'] = '2'
        b.env_error = grpc.StatusCode.UNAVAILABLE
        with self.assertRaises(grpc.RpcError):
            self.client(b)
        b.env_error = None
        b.description['capabilities'].append(b.description['capabilities'][0])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.client(b)

    def test_preview_and_wire_action(self):
        b = self.backend()
        c = self.client(b)
        result = c.execute([target()], request_id='preview-id')
        self.assertFalse(result['executed'])
        self.assertEqual(b.actions, [])
        self.assertIsNone(result['planning']['ok'])
        b.plan_result = dict(ok=False, required_steps=20, remaining_steps=32, reason='requires 20 steps; requested 18')
        result = c.execute_batches([[target()], [target()]], expected_episode_id='episode-1')
        self.assertEqual(result['planning'], dict(b.plan_result, batch_index=0, unplanned_batches=1))
        self.assertEqual(b.plan_request.expected_episode_id, 'episode-1')
        self.assertEqual(b.actions, [])
        result = c.execute([target()], confirm_motion=True, request_id='stable-id')
        self.assertTrue(result['ok'])
        self.assertEqual(result['result']['completion'], 'commands_sent')
        self.assertEqual(b.actions[0].request_id, 'stable-id')
        self.assertEqual(b.actions[0].sequence, 1)
        self.assertEqual(b.actions[0].targets[0].instance_id, 'left')
        self.assertEqual(b.actions[0].targets[0].action['gripper'], .5)

    def test_action_reference_survives_lost_reply_and_client_restart(self):
        b = self.backend()
        c = self.client(b)
        c.execute([target()], request_id='preview-only')
        self.assertNotIn('last_action_reference', c.status())
        b.delay = .2
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(c.execute_batches, [[target()]], confirm_motion=True,
                                 request_id='recover-this', expected_episode_id='episode-1')
            self.assertTrue(b.started.wait(2))
            reference = c.status()['last_action_reference']
            self.assertEqual(reference['request_id'], 'recover-this')
            self.assertEqual(reference['episode_id'], 'episode-1')
            self.assertTrue(result.result(timeout=2)['ok'])
        recovered = self.client(b)
        reference = recovered.status()['last_action_reference']
        self.assertEqual(recovered.action_status(request_id=reference['request_id'])['status'], 'succeeded')
        self.assertEqual(len(b.actions), 1, 'Recovery must query, never replay motion')
        # Sharing an artifacts root must not leak a pointer to a different RAP.
        self.assertNotIn('last_action_reference', self.client(self.backend()).status())

    def test_transport_failure_keeps_query_id_without_redispatch(self):
        b = self.backend()
        c = self.client(b)
        c.motion_timeout_s = .05
        b.delay = 1
        with self.assertRaisesRegex(RuntimeError, 'query request_id=lost-reply'):
            c.execute([target()], confirm_motion=True, request_id='lost-reply')
        self.assertEqual(c.status()['last_action_reference']['request_id'], 'lost-reply')
        self.assertEqual(len(b.actions), 1)
        with self.assertRaisesRegex(ValueError, 'robot_status.last_action_reference'):
            c.action_status()

    def test_depth_not_exposed_or_dispatched(self):
        b = self.backend()
        rgb = next(c for c in b.description['capabilities'] if c['capability'] == 'rgb')
        depth = copy.deepcopy(rgb)
        depth['capability'] = 'depth'
        depth['definition']['profile'] = 'rap://robodojo/depth-image/v2'
        b.description['capabilities'].append(depth)
        c = self.client(b)
        self.assertNotIn('depth', [cap['capability'] for cap in c.describe()['capabilities']])
        async def run():
            server = self.mcp(b)
            for args in ({}, {'include_state': False}):
                result = (await server.call_tool('robot_get_obs', args)).structuredContent
                self.assertTrue(any(s['target']['capability'] == 'rgb' for s in result['samples']))
                self.assertFalse(any(t.capability == 'depth' for t in b.reads[-1].targets))
            count = len(b.reads)
            with self.assertRaises(Exception):
                await server.call_tool('robot_get_obs', {'targets': [
                    {'instance_id': depth['instance_id'], 'capability': 'depth'}]})
            self.assertEqual(len(b.reads), count)
        asyncio.run(run())

    def test_reject_before_motion(self):
        b = self.backend()
        c = self.client(b)
        for targets in [[], [target('unknown')], [target(), target()],
                        [target(action={'target_pose': [0]*7, 'gripper': 2})],
                        [target(action={'target_pose': [0]*6})],
                        [target(action={'target_pose': [float('nan')]*7})]]:
            with self.subTest(targets=targets), self.assertRaises(Exception):
                c.execute(targets, confirm_motion=True)
        self.assertEqual(b.actions, [])

    def test_desktop_synchronized_groups(self):
        b = self.backend('desktop', env=False)
        c = self.client(b)
        self.assertIsNone(c.environment)
        action = {'steps': [[0,0,0,0,0,0,1]], 'control_dt_s': .02}
        with self.assertRaisesRegex(ValueError, 'target group'):
            c.execute([target('slave_left', 'follow_trajectory', action)], confirm_motion=True)
        result = c.execute([target(arm, 'follow_trajectory', action) for arm in ('slave_left','slave_right')], confirm_motion=True)
        self.assertTrue(result['ok'])
        self.assertEqual(len(b.actions[0].targets), 2)
        with self.assertRaisesRegex(ValueError, 'synchronized'):
            c.execute([target('slave_left', 'return_home', {})])

    def test_failed_and_truncated_stream(self):
        b = self.backend()
        c = self.client(b)
        b.terminal = 'failed'
        self.assertFalse(c.execute([target()], confirm_motion=True)['ok'])
        b.omit_terminal = True
        with self.assertRaisesRegex(RuntimeError, 'without terminal'):
            c.execute([target()], confirm_motion=True)

    def test_state_and_artifacts(self):
        c = self.client(self.backend())
        state = c.read()
        sample = state['samples'][0]
        self.assertEqual(sample['timestamp_unix_ns'], '1234567000')
        self.assertEqual(sample['clock_id'], 'source-clock')
        self.assertEqual(sample['semantics']['gripper_unit'], 'normalized_0_1')
        obs = c.read(observation=True)
        self.assertEqual(len(obs['samples']), 3)
        for sample in obs['samples']:
            self.assertNotIn('data', sample)
            self.assertEqual(Path(sample['path']).read_bytes(), b'camera-payload')
        with self.assertRaises(ValueError):
            c.read(targets=[{'instance_id':'left', 'capability':'move_eef'}])

    def test_env_and_queries(self):
        b = self.backend()
        c = self.client(b)
        c.reset(seed=0)
        self.assertEqual(b.resets, [])
        c.reset(confirm_motion=True, request_id='reset-1', seed=0, expected_episode_id='episode-1')
        self.assertTrue(b.resets[0].HasField('seed'))
        self.assertEqual(b.resets[0].expected_episode_id, 'episode-1')
        c.reset(confirm_motion=True, request_id='reset-2')
        self.assertFalse(b.resets[1].HasField('seed'))
        with self.assertRaises(ValueError):
            c.query('action', 'request')
        self.assertEqual(c.action_status(request_id='stable')['status'], 'succeeded')
        self.assertEqual(c.cancel(action_id='action')['status'], 'cancelled')
        c.stop()
        self.assertEqual(b.stops, 1)

    def test_reset_options_discovery_validation_and_wire(self):
        schema = {'type': 'object', 'properties': {'disable_step_limit': {
            'type': 'boolean', 'default': False}}, 'additionalProperties': False}
        b = self.backend(reset_options=schema)
        c = self.client(b)
        options = {'disable_step_limit': True}
        self.assertEqual(c.reset(options=options)['options'], options)
        self.assertEqual(b.resets, [])
        c.reset(confirm_motion=True, options=options, request_id='unlimited')
        self.assertEqual(dict(b.resets[-1].options), options)
        for invalid in ({'disable_step_limit': 'true'}, {'typo': True}):
            with self.assertRaises(ValueError):
                c.reset(confirm_motion=True, options=invalid)
        self.assertEqual(len(b.resets), 1)
        with self.assertRaises(ValueError):
            self.client(self.backend()).reset(options=options)
    def test_action_recording_returned_without_manual_start_stop(self):
        async def check():
            backend = self.backend(recording=True)
            recording = {'status': 'saved', 'recording_id': 'action-video', 'action_id': 'action-1',
                         'files': [{'camera': 'camera.front', 'path': '/output/front.mp4',
                                    'frames': 4, 'duration_s': .16, 'size_bytes': 1500}]}
            backend.action_result['recording'] = recording
            client = self.client(backend)
            preview = client.execute([target()])
            self.assertFalse(preview['executed'])
            self.assertNotIn('result', preview)
            result = client.execute_batches([[target()], [target()]], confirm_motion=True)
            video = result['result']['recording']
            self.assertEqual(video['files'], recording['files'])
            self.assertEqual(video['rap_endpoint'], client.address)
            self.assertEqual(video['storage'], 'rap_server')
            self.assertEqual(client.action_status(request_id='id')['result']['recording'], video)
            self.assertEqual(client.cancel(request_id='id')['result']['recording'], video)
            m = self.mcp(backend)
            tools = {tool.name: tool for tool in await m.list_tools()}
            self.assertIn('automatically record', tools['execute_action'].description)
            returned = await m.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
            self.assertIn('/output/front.mp4', str(returned))
            backend.terminal = 'failed'
            failed = await m.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
            self.assertFalse(failed.isError)
            self.assertFalse(failed.structuredContent['ok'])
            self.assertIn('action-video', str(failed))
            self.assertEqual(backend.recording_calls, [])
        asyncio.run(check())

    def test_v2_status_control_and_atomic_env_snapshot(self):
        b = self.backend()
        c = self.client(b)
        self.assertTrue(c.status()['healthy'])
        self.assertEqual(c.action_status(request_id='r1')['request_id'], 'r1')
        self.assertTrue(c.pause('action-1', True)['pause_requested'])
        self.assertFalse(c.pause('action-1', False)['pause_requested'])
        self.assertEqual([r.WhichOneof('command') for r in b.controls], ['pause', 'resume'])
        self.assertEqual(b.controls[0].pause.action_id, 'action-1')
        self.assertEqual(b.controls[1].resume.action_id, 'action-1')
        self.assertEqual(b.status_requests[-1].WhichOneof('query'), 'action')
        self.assertTrue(all(r.mode == pb.STATUS_ONCE for r in b.status_requests))
        state = c.env_state()
        self.assertEqual(state['episode_id'], 'episode-1')
        self.assertEqual(state['state']['step'], 0)
        self.assertNotIn('score', state)
        snapshot = c.env_state(include_score=True)
        self.assertEqual(snapshot['episode_id'], snapshot['score']['episode_id'])
        self.assertEqual(snapshot['score']['score'], 0)
        self.assertEqual([r.include_score for r in b.env_reads], [False, True])
        self.assertEqual(c.env_score()['score'], 0)
        reset = c.reset(confirm_motion=True, seed=0)
        self.assertEqual(reset['environment']['episode_id'], 'episode-2')
        self.assertEqual(reset['environment']['state']['step'], 0)

    def test_v2_mixed_read_keeps_structured_and_binary_samples(self):
        c = self.client(self.backend())
        state = next(cap for cap in c.capabilities.values() if cap['definition']['kind'] == 'state')
        image = next(cap for cap in c.capabilities.values() if cap['definition']['kind'] == 'observation')
        frame = c.read(observation=True, targets=[
            {'instance_id': cap['instance_id'], 'capability': cap['capability']} for cap in (state, image)])
        self.assertIn('values', frame['samples'][0])
        self.assertEqual(Path(frame['samples'][1]['path']).read_bytes(), b'camera-payload')

    def test_v2_rejects_empty_status_control_and_missing_score(self):
        c = self.client(self.backend())
        from unittest.mock import MagicMock
        for responses in ([], [pb.StatusResponse()], [pb.StatusResponse(action=pb.ActionStatus())]):
            stream = MagicMock()
            stream.__next__.side_effect = iter(responses)
            with patch.object(c.state, 'GetStatus', return_value=stream), self.assertRaises(RuntimeError):
                c.status()
            stream.cancel.assert_called_once()
        with patch.object(c.motion, 'Control', return_value=pb.ControlResponse()), self.assertRaises(RuntimeError):
            c.stop()
        with patch.object(c.env, 'GetState', return_value=pb.EnvState(episode_id='e')), self.assertRaises(RuntimeError):
            c.env_score()


    def test_env_tool_exposes_one_atomic_snapshot(self):
        async def check():
            backend = self.backend()
            mcp = self.mcp(backend)
            result = await mcp.call_tool('robot_env_state', {'include_score': True})
            payload = result[1]
            self.assertNotIn('episode_id', payload['score'])
            original = json.loads(Path(payload['full_result_artifact']['path']).read_text())
            self.assertEqual(payload['episode_id'], original['score']['episode_id'])
            self.assertEqual(payload['state']['step'], 0)
            self.assertEqual(len(backend.env_reads), 1)
            self.assertTrue(backend.env_reads[0].include_score)
        asyncio.run(check())

    def test_mcp_dynamic_tools_and_schema(self):
        async def check():
            b = self.backend()
            m = self.mcp(b, ('policy_list', 'policy_run'))
            tools = {t.name:t for t in await m.list_tools()}
            self.assertIn('execute_action', tools)
            self.assertNotIn('robot_reset', tools)
            self.assertNotIn('robot_return_home', tools)
            self.assertNotIn('robot_record_start', tools)
            self.assertNotIn('robot_set_action_paused', tools)
            schema = tools['execute_action'].inputSchema
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema).validate({'batches':[[target()]]})
            with self.assertRaises(Exception):
                Draft202012Validator(schema).validate({'batches':[[target('slave_left')]]})
            await m.call_tool('execute_action', {'batches':[[target()]]})
            self.assertEqual(b.actions, [])
            await m.call_tool('execute_action', {'batches':[[target()]], 'confirm_motion':True})
            self.assertEqual(len(b.actions), 1)
            # All backend-specific schemas are attached; no legacy model frames leak.
            self.assertIn('environment_world', m.instructions)
            self.assertIn('normalized_0_1', m.instructions)
            self.assertNotIn('Grasp TCP is not the fingertips', tools['execute_action'].description)
            await m.call_tool('robot_get_obs', {})
            await m.call_tool('toolset_health', {'services':['robot']})
            policies = await m.call_tool('policy_list', {})
            self.assertNotIn('object_name_to_grasp_pose', str(policies))
            with self.assertRaises(Exception):
                await m.call_tool('policy_run', {'name':'object_name_to_grasp_pose','arguments':{'obj_name':'cup'}})
            desktop = self.mcp(self.backend('desktop',env=False))
            names = {t.name for t in await desktop.list_tools()}
            self.assertNotIn('robot_set_action_paused', names)
            self.assertNotIn('robot_reset', names)
            with self.assertRaises(ValueError):
                self.mcp(self.backend('desktop',env=False), ('robot_set_action_paused',))
        asyncio.run(check())

    def test_vla_binding_profiles_and_sequence(self):
        from robot_toolset_mcp.rap_vla import VlaBinding, MOVE_EEF, TRAJECTORY
        for profile, action_profile, arms, frame, unit in [
            ('robodojo', MOVE_EEF, {'left':'left','right':'right'}, 'environment_world', 'normalized_0_1'),
            ('desktop', TRAJECTORY, {'left':'slave_left','right':'slave_right'}, 'adapter_robot_base','rad')]:
            with self.subTest(profile=profile):
                backend = self.backend(profile)
                client = self.client(backend)
                binding_config = dict(format='wallx_eef14', arms=arms, cameras={'camera_front':'camera.front',
                    'camera_left':'camera.left_wrist','camera_right':'camera.right_wrist'},
                    reference_frame=frame, gripper_unit=unit, action_profile=action_profile)
                config = McpConfig(sam3_address='',pose_address='',grasp_address='',robot_address='',
                    rap_vla_binding=binding_config, vla_uri='ws://example:1')
                binding = VlaBinding(client, config)
                rows = [[0,0,0,0,0,0,.5]*2, [.01,0,0,0,0,0,.5]*2]
                batches = binding.batches(rows)
                self.assertEqual(len(batches), 2 if profile == 'robodojo' else 1)
                if profile == 'robodojo':
                    self.assertEqual(batches[0][0]['action']['target_pose'][3:], [0,0,0,1])
                    self.assertEqual(batches[-1][0]['action']['completion'], 'commands_sent')
                client.execute_batches(batches, confirm_motion=True, request_id='chunk-1')
                self.assertEqual([a.sequence for a in backend.actions], list(range(1,len(batches)+1)))
                self.assertEqual({a.request_id for a in backend.actions}, {'chunk-1'})
                with self.assertRaisesRegex(ValueError,'gripper_unit'):
                    VlaBinding(client, replace(config, rap_vla_binding={**binding_config,'gripper_unit':'wrong'}))
                if profile == 'robodojo':
                    rows[1][6] = 3
                    with self.assertRaises(Exception):
                        binding.batches(rows)

    def test_local_schema_refs_remain_scoped(self):
        async def check():
            b = self.backend()
            schema = b.description['capabilities'][0]['definition']['input']
            schema['$defs'] = {'opening': {'type':'number','minimum':0,'maximum':1}}
            schema['properties']['gripper'] = {'$ref':'#/$defs/opening'}
            m = self.mcp(b)
            tool = next(t for t in await m.list_tools() if t.name == 'execute_action')
            Draft202012Validator(tool.inputSchema).validate({'batches':[[target()]]})
            with self.assertRaises(Exception):
                Draft202012Validator(tool.inputSchema).validate({'batches':[[target(action={
                    'target_pose':[0,0,0,0,0,0,1], 'gripper':9})]]})
        asyncio.run(check())

    def test_no_aliases_and_reject_legacy_action_arguments(self):
        async def check():
            b = self.backend()
            m = self.mcp(b)
            names = {t.name for t in await m.list_tools()}
            self.assertFalse(any(name.startswith('rap_') for name in names))
            self.assertFalse({'run_vla', 'execute_pi05_chunk'} & names)
            for args in ({'targets': [target()]}, {'batches': [[target()]], 'targets': [target()]},
                         {'batches': [[]]}, {'batches': [[target()], [target('unknown')]]}):
                with self.assertRaises(Exception):
                    await m.call_tool('execute_action', {**args, 'confirm_motion': True})
            self.assertEqual(b.actions, [])
            await m.call_tool('execute_action', {'batches': [[target()], [target()]],
                'expected_episode_id': 'episode-1', 'confirm_motion': True})
            self.assertEqual([a.sequence for a in b.actions], [1, 2])
            with self.assertRaisesRegex(Exception, 'stale episode'):
                await m.call_tool('execute_action', {'batches': [[target()]],
                    'expected_episode_id': 'old', 'confirm_motion': True})
            self.assertEqual(len(b.actions), 2)
        asyncio.run(check())

    def test_motion_failure_remains_structured_and_audited(self):
        async def check():
            backend = self.backend()
            backend.terminal = 'failed'
            m = self.mcp(backend)
            result = await m.call_tool('execute_action', {'batches':[[target()]], 'confirm_motion':True})
            self.assertFalse(result.isError)
            self.assertFalse(result.structuredContent['ok'])
            self.assertEqual(result.structuredContent['error'], 'test failure')
            events = [json.loads(line) for line in (self.root / 'audit.jsonl').read_text().splitlines()]
            self.assertEqual([e['event'] for e in events], ['tool_start','tool_end'])
            trace = [json.loads(line) for line in (m.trajectory.root/'calls.jsonl').read_text().splitlines()]
            self.assertTrue(trace[-1]['is_error'])
        asyncio.run(check())

    def test_mcp_request_cancellation_stops_inflight_motion(self):
        async def check():
            b = self.backend()
            b.delay = 5
            m = self.mcp(b)
            action = asyncio.create_task(m.call_tool('execute_action', {'batches':[[target()]], 'confirm_motion':True}))
            self.assertTrue(await asyncio.to_thread(b.started.wait, 2))
            action.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await action
            self.assertTrue(await asyncio.to_thread(b.cancelled.wait, 2))
            records = [json.loads(line) for line in (m.trajectory.root/'calls.jsonl').read_text().splitlines()]
            ended = [r for r in records if r.get('tool') == 'execute_action' and r['event'] == 'end']
            self.assertEqual(ended[-1]['status'], 'cancelled')
            self.assertTrue(ended[-1]['is_error'])
        asyncio.run(check())


if __name__ == '__main__':
    unittest.main()

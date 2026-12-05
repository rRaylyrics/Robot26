"""Stable MCP names, complete trajectories and inference → edit → stream workflow."""
import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import msgpack
import numpy as np
from PIL import Image
from websockets.sync.server import serve
from threading import Thread

from robot_toolset_mcp.config import McpConfig
from robot_toolset_mcp.openpi import infer, pack_array, unpack_array
from robot_toolset_mcp.rap_vla import MOVE_JOINTS
from robot_toolset_mcp.server import build_mcp
from test_rap_mcp import Backend, target


def joint_backend():
    backend = Backend(recording=True)
    for arm in ('left', 'right'):
        cap = copy.deepcopy(next(c for c in backend.description['capabilities']
                                 if c['instance_id'] == arm and c['capability'] == 'move_eef'))
        cap['capability'] = 'move_joints'
        cap['definition'].update(profile=MOVE_JOINTS, input={
            'type': 'object', 'additionalProperties': False, 'required': ['joint_positions'],
            'properties': {'joint_positions': {'type': 'array', 'minItems': 6, 'maxItems': 6,
                                              'items': {'type': 'number'}},
                           'gripper': {'type': 'number', 'minimum': 0, 'maximum': 1},
                           'steps': {'type': 'integer', 'minimum': 1},
                           'completion': {'enum': ['commands_sent', 'target_reached']}}},
            semantics={'joint_unit': 'rad', 'joint_order': 'same as state.joints_pos',
                       'gripper_unit': 'normalized_0_1', 'control_dt_s': .04})
        backend.description['capabilities'].append(cap)
    return backend


def binding():
    return {'format': 'openpi_joint14', 'action_profile': MOVE_JOINTS, 'control_dt_s': .04,
            'arms': {'left': 'left', 'right': 'right'},
            'cameras': {'camera_front': 'camera.front', 'camera_left': 'camera.left_wrist',
                        'camera_right': 'camera.right_wrist'}}


class ContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.backend = joint_backend()
        self.addCleanup(self.backend.close)
        self.config = McpConfig(sam3_address='', pose_address='', grasp_address='', robot_address='',
            artifact_dir=self.root, log_path=self.root/'audit.jsonl', rap_endpoint=self.backend.address,
            rap_vla_enabled=True, vla_uri='ws://unused:1', rap_vla_binding=binding())

    def test_infer_edit_execute_and_canonical_full_trace(self):
        async def run():
            server = build_mcp(self.config)
            names = {t.name for t in await server.list_tools()}
            self.assertIn('vla_infer', names)
            self.assertFalse({'run_vla', 'execute_pi05_chunk', 'rap_move_joints'} & names)
            observation = {'samples': [
                {'target': {'instance_id': arm, 'capability': 'state'},
                 'values': {'episode_id': 'episode-1', 'joints_pos': [0]*6, 'gripper': 1}}
                for arm in ('left', 'right')] + [
                {'target': {'instance_id': cam, 'capability': 'rgb'}, 'path': 'fake.png'}
                for cam in binding()['cameras'].values()]}
            rows = [[0, 0, 0, 0, 0, 0, 2]*2 for _ in range(50)]
            with patch('robot_toolset_mcp.rap_client.RapClient.read', return_value=observation), \
                 patch('robot_toolset_mcp.openpi.infer', return_value={'actions': rows}):
                result = await server.call_tool('vla_infer', {'instruction': 'stack bowls'})
            data = result[1]
            self.assertEqual(self.backend.actions, [])
            self.assertEqual(data['expected_episode_id'], 'episode-1')
            self.assertEqual(len(data['validation_errors']), 50)
            batches = copy.deepcopy(data['batches'])
            for batch in batches:
                for t in batch:
                    t['action']['gripper'] = 1
            execution = await server.call_tool('execute_action', {'batches': batches,
                'expected_episode_id': data['expected_episode_id'], 'confirm_motion': True})
            self.assertEqual(len(execution.structuredContent['feedback']), 50)
            self.assertFalse(execution.structuredContent['feedback'][49]['result']['target_reached'])
            self.assertEqual(len(self.backend.actions), 50)
            self.assertEqual(self.backend.actions[-1].sequence, 50)
            records = [json.loads(line) for line in (server.trajectory.root/'calls.jsonl').read_text().splitlines()]
            self.assertEqual([r['tool'] for r in records if r['event'] == 'start'], ['vla_infer', 'execute_action'])
            def payload(ref):
                raw = (server.trajectory.root/ref['path']).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), ref['sha256'])
                return json.loads(raw)
            calls = [r for r in records if r['event'] == 'start']
            self.assertEqual(payload(calls[-1]['arguments'])['batches'], batches)
            inference = next(r for r in records if r.get('tool') == 'vla_infer' and r['event'] == 'end')
            original = payload(inference['result'])['structuredContent']['batches']
            self.assertEqual(original[49][1]['action']['gripper'], 2)
            manifest = payload(records[0]['manifest'])
            from importlib.metadata import PackageNotFoundError, version
            try:
                expected_version = version('robot-toolset-mcp')
            except PackageNotFoundError:
                expected_version = '0.3.0+vendored'
            self.assertEqual(manifest['package_version'], expected_version)
            self.assertEqual(manifest['vla_binding'], binding())
            self.assertEqual({t['name'] for t in manifest['tools']}, names)
        asyncio.run(run())

    def test_reject_wrong_joint_contract_before_inference(self):
        for field, value in [('joint_unit', 'deg'), ('joint_order', 'unknown'), ('gripper_unit', 'rad'), ('control_dt_s', .1)]:
            cap = self.backend.description['capabilities'][-1]['definition']['semantics']
            old = cap[field]
            cap[field] = value
            with self.assertRaises(ValueError):
                build_mcp(self.config)
            cap[field] = old

    def test_trace_failure_and_no_post_execution_retry(self):
        async def run():
            server = build_mcp(replace(self.config, rap_vla_binding={}))
            with self.assertRaises(Exception):
                await server.call_tool('execute_action', {'targets': [target()]})
            records = [json.loads(x) for x in (server.trajectory.root/'calls.jsonl').read_text().splitlines()]
            self.assertTrue(records[-1]['is_error'])
            # An input log failure prevents unrecorded motion.
            with patch.object(server.trajectory, 'event', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    await server.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
            self.assertEqual(self.backend.actions, [])
            # Disk failure AFTER the motion must not change the successful outcome.
            event = server.trajectory.event
            def fail_end(**kw):
                if kw['event'] == 'end':
                    raise OSError('disk full')
                return event(**kw)
            with patch.object(server.trajectory, 'event', side_effect=fail_end), self.assertLogs('robot_toolset_mcp.trajectory', 'ERROR'):
                result = await server.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
                self.assertTrue(result.structuredContent['ok'])
            self.assertEqual(len(self.backend.actions), 1)
        asyncio.run(run())

    def test_summary_audit_io_failure_does_not_block_tools(self):
        from robot_toolset_mcp.audit import ToolAuditLogger
        audit = ToolAuditLogger(self.root)  # Directory cannot be opened as a log file.
        @audit.tool('test')
        def run():
            return {'ok': True}
        with self.assertLogs('robot_toolset_mcp.audit', 'ERROR'):
            self.assertEqual(run(), {'ok': True})


class OpenPiWireTests(unittest.TestCase):
    def test_real_websocket_roundtrip_and_metadata_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'rgb.png'
            Image.new('RGB', (8, 6)).save(path)
            received = []
            def handler(ws):
                ws.send(msgpack.packb({'state_dim': 14, 'action_dim': 14, 'action_horizon': 50}))
                received.append(msgpack.unpackb(ws.recv(), object_hook=unpack_array))
                ws.send(msgpack.packb({'actions': np.zeros((50,14))}, default=pack_array))
            with serve(handler, '127.0.0.1', 0) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                result = infer(f'ws://127.0.0.1:{server.socket.getsockname()[1]}', 'test',
                               {'cam_high': path}, [0]*14, 5)
                server.shutdown()
                thread.join(5)
            self.assertEqual(len(result['actions']), 50)
            self.assertEqual(received[0]['images']['cam_high'].shape, (3,6,8))
            self.assertEqual(received[0]['state'].shape, (14,))
            def bad(ws):
                ws.send(msgpack.packb({'state_dim': 7, 'action_dim': 7, 'action_horizon': 50}))
            with serve(bad, '127.0.0.1', 0) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                with self.assertRaisesRegex(ValueError, 'metadata'):
                    infer(f'ws://127.0.0.1:{server.socket.getsockname()[1]}', 'test', {'cam_high': path}, [0]*14, 5)
                server.shutdown()
                thread.join(5)


class TransportTests(unittest.TestCase):
    def test_stdio_and_http_have_identical_contract_and_raw_trace_names(self):
        import os
        import socket
        import subprocess
        import sys
        import time
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client
        backend = Backend()
        self.addCleanup(backend.close)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root/'mcp.yaml'
            config.write_text(f'mcp:\n  artifact_dir: {root}/artifacts\n  log_path: {root}/audit.jsonl\nservices:\n  rap: {backend.address}\n')
            command = [sys.executable, '-m', 'robot_toolset_mcp.server', '--config', str(config)]
            async def check(read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    wrong = await session.call_tool('execute_action', {'targets': [target()]})
                    self.assertTrue(wrong.isError)
                    result = await session.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
                    self.assertFalse(result.isError, result)
                    self.assertEqual(result.structuredContent['status'], 'succeeded')
                    return {t.name: t.inputSchema for t in tools}
            async def stdio():
                async with stdio_client(StdioServerParameters(command=command[0], args=command[1:],
                        env={"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})) as (r,w):
                    return await check(r,w)
            stdio_tools = asyncio.run(stdio())
            with socket.socket() as listener:
                listener.bind(('127.0.0.1',0))
                port = listener.getsockname()[1]
            with (root/'http.log').open('w+') as log:
                process = subprocess.Popen(command+['--transport','streamable-http','--host','127.0.0.1','--port',str(port)],
                                           stdout=log, stderr=log)
                try:
                    deadline = time.monotonic()+15
                    while True:
                        if process.poll() is not None or time.monotonic()>deadline:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with socket.create_connection(('127.0.0.1',port),timeout=.2): break
                        except OSError:
                            time.sleep(.05)
                    async def http():
                        async with streamable_http_client(f'http://127.0.0.1:{port}/mcp') as (r,w,_):
                            return await check(r,w)
                    self.assertEqual(asyncio.run(http()), stdio_tools)
                finally:
                    process.terminate()
                    try: process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill(); process.wait()
            logs = list((root/'artifacts/trajectories').glob('*/calls.jsonl'))
            self.assertEqual(len(logs),2)
            for log in logs:
                events = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual({e['tool'] for e in events if 'tool' in e}, {'execute_action'})
                self.assertEqual([e['is_error'] for e in events if e['event']=='end'], [True, False])

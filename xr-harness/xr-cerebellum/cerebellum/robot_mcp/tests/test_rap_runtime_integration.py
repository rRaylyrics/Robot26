"""Opt-in tests against RAP v2 runtimes; no physical robot or Isaac required."""
import asyncio
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@unittest.skipUnless(os.environ.get('RAP_RUNTIME_ROOT'), 'set RAP_RUNTIME_ROOT to the pinned RAP checkout')
class RuntimeIntegration(unittest.TestCase):
    def test_upstream_mock_through_mcp_stdio(self):
        root = Path(os.environ['RAP_RUNTIME_ROOT'])
        runtime = subprocess.Popen([sys.executable, '-u', '-m', 'rap.server', '--adapter','mock',
            '--bind','127.0.0.1:0'], env={**os.environ,'PYTHONPATH':str(root/'src')},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(runtime.stdout, selectors.EVENT_READ)
                if not selector.select(15):
                    self.fail('RAP Mock startup timed out')
                line = runtime.stdout.readline()
            match = re.search(r'port (\d+)', line)
            if match is None:
                self.fail(f'RAP did not announce its port: {line}')
            with tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp)/'mcp.yaml'
                config.write_text(f'mcp:\n  artifact_dir: {tmp}/artifacts\n  log_path: {tmp}/audit.jsonl\nservices:\n  rap: 127.0.0.1:{match[1]}/describe\n')
                async def check():
                    args = StdioServerParameters(command=sys.executable,
                        args=['-m','robot_toolset_mcp.server','--config',str(config)],
                        env={**os.environ, 'PYTHONPATH':str(Path(__file__).parents[1]/'src')})
                    async with stdio_client(args) as (read,write):
                        async with ClientSession(read,write) as session:
                            await session.initialize()
                            names = {t.name for t in (await session.list_tools()).tools}
                            self.assertTrue({'robot_describe', 'robot_status', 'robot_get_state', 'robot_get_obs', 'execute_action', 'execute_policy'} <= names)
                            self.assertNotIn('vla_infer', names)
                            self.assertNotIn('robot_reset',names)
                            for name in ('robot_describe','robot_get_obs'):
                                result = await session.call_tool(name,{})
                                self.assertFalse(result.isError, result)
                            health = await session.call_tool('toolset_health', {'services': ['robot']})
                            self.assertTrue(health.structuredContent['robot']['healthy'])
                            targets = [{'instance_id':axis,'capability':'set_position',
                                'action':{'position':.25,'duration_s':.02}}
                                for axis in ('axis_left','axis_right')]
                            preview = await session.call_tool('execute_action',{'batches':[targets]})
                            self.assertFalse(preview.isError, preview)
                            result = await session.call_tool('execute_action',{'batches':[targets],'confirm_motion':True,
                                'request_id':'mcp-rap-integration-action'})
                            self.assertFalse(result.isError,result)
                            self.assertEqual(result.structuredContent['status'],'succeeded')
                            status = await session.call_tool('robot_get_action_status', {'request_id': 'mcp-rap-integration-action'})
                            self.assertFalse(status.isError, status)
                            self.assertEqual(status.structuredContent['action_id'], result.structuredContent['action_id'])
                            duplicate = await session.call_tool('execute_action',{'batches':[targets],'confirm_motion':True,
                                'request_id':'mcp-rap-integration-action'})
                            self.assertEqual(duplicate.structuredContent['action_id'],result.structuredContent['action_id'])
                            changed = await session.call_tool('execute_action',{'batches':[[{
                                **target,'action':{'position':.3,'duration_s':.02}} for target in targets]],
                                'confirm_motion':True,'request_id':'mcp-rap-integration-action'})
                            self.assertTrue(changed.isError)
                            self.assertNotIn('robot_safe_stop', names)
                asyncio.run(check())
        finally:
            runtime.terminate()
            try:
                runtime.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                runtime.kill()
                runtime.communicate()


@unittest.skipUnless(os.environ.get('RAP_ROBODOJO_ROOT'), 'set RAP_ROBODOJO_ROOT to the RAP v2 RoboDojo checkout')
class RoboDojoIntegration(unittest.TestCase):
    def test_robodojo_adapter_through_mcp_client(self):
        from robot_toolset_mcp.rap_client import RapClient
        root = Path(os.environ['RAP_ROBODOJO_ROOT'])
        # Use the upstream worker double; Runtime, services and adapter are real.
        source = '''
import asyncio
from test_robodojo import FakeWorker
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.runtime import Runtime
from rap.server import start_server
async def run():
    from test_robodojo_engine import engine
    import numpy as np
    control = engine()
    control.episode_id = "e0"
    control.step_limit = 29
    native = control.env.prepare_eef_path
    def path(pose, *args, **kwargs):
        data = native(pose, *args, **kwargs)
        if pose[0] > .1 and data.get("status") == "Success":
            data["position"] = np.linspace(np.zeros(6), np.ones(6)*.1, 201)
            data["velocity"] = np.zeros_like(data["position"])
        return data
    control.env.prepare_eef_path = path
    class Worker(FakeWorker):
        def call(self, method, **params):
            if method in {"plan", "prepare", "tick", "feedback"}:
                result = getattr(control, method)(**params)
                self.steps = control.steps
                return result
            return super().call(method, **params)
    adapter = RoboDojoAdapter(Worker())
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    server, port = await start_server(runtime)
    print(f'port {port}', flush=True)
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(0)
        await runtime.close()
asyncio.run(run())
'''
        runtime = subprocess.Popen([sys.executable, '-u', '-c', source],
            env={**os.environ, 'PYTHONPATH': os.pathsep.join([str(root/'src'), str(root/'tests')])},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(runtime.stdout, selectors.EVENT_READ)
                self.assertTrue(selector.select(15), 'RoboDojo adapter startup timed out')
                line = runtime.stdout.readline()
            match = re.search(r'port (\d+)', line)
            self.assertIsNotNone(match, line)
            with tempfile.TemporaryDirectory() as tmp:
                client = RapClient(f'127.0.0.1:{match[1]}', artifact_dir=Path(tmp))
                try:
                    self.assertEqual(client.describe()['protocol_version'], '2')
                    self.assertTrue(client.status()['healthy'])
                    states = client.read()['samples']
                    self.assertEqual({s['target']['instance_id'] for s in states
                        if s['target']['capability'] == 'state'}, {'left', 'right', 'left.gripper', 'right.gripper'})
                    self.assertEqual(len(client.read(observation=True)['samples']), 3)
                    before = client.env_state(include_score=True)
                    self.assertEqual(before['episode_id'], before['score']['episode_id'])
                    short = [dict(instance_id='left', capability='move_eef',
                                  action=dict(target_pose=[.2, 0, .51, 0, 0, 0, 1]))]
                    preview = client.execute_batches([short], expected_episode_id=before['episode_id'])
                    self.assertFalse(preview['executed'])
                    plan = preview['planning']
                    self.assertEqual((plan['ok'], plan['required_steps'], plan['remaining_steps']), (False, 30, 29))
                    self.assertEqual(client.env_state(include_score=True), before)
                    refused = client.execute(short, confirm_motion=True)
                    self.assertEqual(refused['status'], 'failed')
                    self.assertIn(plan['reason'], refused['error'])
                    self.assertEqual(client.env_state(include_score=True), before)
                    result = client.execute([dict(instance_id='left', capability='move_eef',
                        action=dict(target_pose=[0, 0, .51, 0, 0, 0, 1]))],
                        confirm_motion=True, request_id='robodojo-integration')
                    self.assertTrue(result['ok'])
                    self.assertEqual(client.action_status(request_id='robodojo-integration')['action_id'], result['action_id'])
                    self.assertEqual(client.cancel(action_id=result['action_id'])['status'], 'succeeded')
                    after = client.env_state(include_score=True)
                    self.assertEqual(after['state']['steps'], 3)
                    self.assertEqual(after['score']['steps'], 3)
                    self.assertEqual(client.env_score()['steps'], 3)
                    reset = client.reset(confirm_motion=True, seed=0, expected_episode_id=before['episode_id'])
                    self.assertEqual(reset['environment']['episode_id'], 'e1')
                    self.assertEqual(client.env_state()['state']['steps'], 0)
                    self.assertTrue(client.stop()['ok'])
                finally:
                    client.close()
        finally:
            runtime.terminate()
            try:
                runtime.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                runtime.kill()
                runtime.communicate()


if __name__ == '__main__':
    unittest.main()

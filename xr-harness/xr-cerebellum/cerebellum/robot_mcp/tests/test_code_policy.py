"""Code policies use the wire-tested handlers, not a second motion implementation."""
import asyncio
import hashlib
import json
import unittest
from pathlib import Path

import test_rap_mcp as fixtures
from test_rap_mcp import target
from robot_toolset_mcp.policy_worker import validate


class CodePolicyTests(unittest.TestCase):
    setUp = fixtures.RapTests.setUp
    backend = fixtures.RapTests.backend
    mcp = fixtures.RapTests.mcp
    # Reuse fixture helpers without running the parent's entire suite again.
    def test_stepsless_describe_drives_preview_policy_and_wire_validation(self):
        b = self.backend()
        for capability in b.description['capabilities']:
            definition = capability['definition']
            if definition['kind'] != 'action':
                continue
            definition['profile'] = definition['profile'].replace('/v2', '/v3')
            schema = definition['input']
            schema['properties'].pop('steps', None)
            schema['required'] = [key for key in schema.get('required', []) if key != 'steps']
        m = self.mcp(b)
        async def run():
            tools = {tool.name: tool for tool in await m.list_tools()}
            self.assertNotIn('"steps"', json.dumps(tools['execute_action'].inputSchema))
            for ok in (False, True):
                b.plan_result = {'ok': ok, 'required_steps': 20,
                                 'remaining_steps': 550 if ok else 18,
                                 'reason': '' if ok else 'remaining episode budget 18'}
                outcome = await m.call_tool('execute_policy', {'code':
                    'batch = inputs["batch"]\nresult = rap.execute_action(batches=[batch])["planning"]\n'
                    'if result.get("ok") == True:\n'
                    '    result = rap.execute_action(batches=[batch], confirm_motion=True)',
                    'inputs': {'batch': [target()]}, 'confirm_motion': True})
                self.assertTrue(outcome.structuredContent['ok'], outcome.structuredContent)
                self.assertEqual(len(b.actions), int(ok))
                self.assertEqual(outcome.structuredContent['motion_calls'], int(ok))
            self.assertNotIn('steps', b.actions[0].targets[0].action)
            legacy = target()
            legacy['action']['steps'] = 18
            with self.assertRaisesRegex(Exception, 'steps|Additional properties'):
                await m.call_tool('execute_action', {'batches': [[legacy]], 'confirm_motion': True})
            self.assertEqual(len(b.actions), 1)
        asyncio.run(run())

    def test_policy_branches_on_preview_without_raising_budget(self):
        b = self.backend()
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            for ok in (False, True):
                b.plan_result = {'ok': ok, 'required_steps': 1 if ok else 20, 'remaining_steps': 32}
                result = await m.call_tool('execute_policy', {'code':
                    'batch = inputs["batch"]\nplan = rap.execute_action(batches=[batch])["planning"]\n'
                    'result = plan\nif plan.get("ok") == True:\n'
                    '    result = rap.execute_action(batches=[batch], confirm_motion=True)',
                    'inputs': {'batch': [target()]}, 'confirm_motion': True})
                self.assertTrue(result.structuredContent['ok'], result.structuredContent)
                self.assertEqual(len(b.actions), int(ok))
                self.assertEqual(result.structuredContent['motion_calls'], int(ok))
        asyncio.run(run())

    def test_builtin_triangulation_in_isolated_policy_process(self):
        from test_policy_geometry import views
        backend = self.backend()
        m = self.mcp(backend)
        async def run():
            result = await m.call_tool('execute_policy', {'code':
                'result = triangulate(inputs["views"])', 'inputs': {'views': views()}})
            value = result.structuredContent
            self.assertTrue(value['ok'], value)
            self.assertTrue(value['result']['ok'])
            for actual, expected in zip(value['result']['point_world_m'], [.07, .04, 1.2]):
                self.assertAlmostEqual(actual, expected, places=9)
            self.assertEqual(value['calls'], 0)
            self.assertEqual(value['motion_calls'], 0)
            self.assertFalse(backend.actions)
        asyncio.run(run())

    def test_policy_reads_and_trace(self):
        b = self.backend()
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            result = await m.call_tool('execute_policy', {'code':
                'def read():\n    return rap.robot_env_state(include_score=True)\n'
                'values = [read()["episode_id"] for i in range(3)]\nresult = values'})
            self.assertEqual(result.structuredContent['result'], ['episode-1'] * 3)
            self.assertEqual(result.structuredContent['calls'], 3)
            policy_id = result.structuredContent['policy_id']
            entries = [json.loads(line) for line in (m.trajectory.root / 'calls.jsonl').read_text().splitlines()]
            starts = [e for e in entries if e.get('policy_id') == policy_id and e['event'] == 'start']
            self.assertEqual(len(starts), 3)
            self.assertTrue((Path(result.structuredContent['artifact_dir']) / 'policy.py').is_file())
        asyncio.run(run())
        self.assertFalse(b.actions)

    def test_motion_opt_in_preview_and_feedback(self):
        b = self.backend()
        m = self.mcp(b, extra=('execute_policy',))
        code = ('before = rap.robot_env_state()\n'
                'result = rap.execute_action(batches=inputs["batches"], '
                'expected_episode_id=before["episode_id"], confirm_motion=inputs["move"])')
        async def run():
            async def call(move, confirmed=False):
                return (await m.call_tool('execute_policy', {'code': code,
                    'inputs': {'batches': [[target()]], 'move': move}, 'confirm_motion': confirmed})).structuredContent
            self.assertTrue((await call(False))['result']['requires_confirmation'])
            self.assertFalse(b.actions)
            self.assertFalse((await call(True))['ok'])
            self.assertFalse(b.actions)
            result = await call(True, True)
            self.assertTrue(result['ok'], result)
            self.assertTrue(result['result']['executed'])
            self.assertEqual(len(b.actions), 1)
            self.assertEqual(result['last_action_request_id'], b.actions[0].request_id)
        asyncio.run(run())

    def test_timeout_releases_and_request_cancellation(self):
        b = self.backend()
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            slow = {'code': 'while True:\n    pass', 'timeout_s': 1}
            result = await m.call_tool('execute_policy', slow)
            self.assertEqual(result.structuredContent['status'], 'timed_out')
            task = asyncio.create_task(m.call_tool('execute_policy', {**slow, 'timeout_s': 60}))
            await asyncio.sleep(.15)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            result = await m.call_tool('execute_policy', {'code': 'result = 7'})
            self.assertEqual(result.structuredContent['result'], 7)
        asyncio.run(run())

    def test_exclusive_motion_and_cancel_inflight(self):
        b = self.backend()
        b.delay = 3
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            task = asyncio.create_task(m.call_tool('execute_policy', {'code':
                'result = rap.execute_action(batches=inputs["batches"], confirm_motion=True)',
                'inputs': {'batches': [[target()]]}, 'confirm_motion': True}))
            while not b.started.is_set():
                await asyncio.sleep(.01)
            with self.assertRaisesRegex(Exception, 'already owned'):
                await m.call_tool('execute_action', {'batches': [[target()]], 'confirm_motion': True})
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(await asyncio.to_thread(b.cancelled.wait, 2))
        asyncio.run(run())

    def test_language_rejects_escape_and_unadvertised_tools(self):
        for code in ('import os', 'result = open("x")', 'result = inputs.__class__',
                     'result = rap.robot_reset()', 'result = getattr(rap, "stop")',
                     'result = (lambda: 1)()', '@print\ndef f():\n    pass'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                validate(code, ['robot_env_state'])

    def test_completed_motion_images_survive_later_code_error(self):
        from test_visual import recording
        b = self.backend(recording=True)
        b.action_result = {'recording': recording()}
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            result = await m.call_tool('execute_policy', {'code':
                'action = rap.execute_action(batches=inputs["batches"], confirm_motion=True)\n'
                'result = 1 / 0', 'inputs': {'batches': [[target()]]}, 'confirm_motion': True})
            self.assertEqual(result.structuredContent['status'], 'failed')
            self.assertEqual(len(b.actions), 1)
            self.assertTrue(any(c.type == 'image' for c in result.content))
            self.assertEqual(result.structuredContent['last_call']['tool'], 'execute_action')
            self.assertEqual(result.structuredContent['action_receipts'][0]['recording']['status'], 'saved')
            self.assertEqual(result.structuredContent['visual_feedback']['status'], 'ready')
        asyncio.run(run())

    def test_large_result_and_stdout_remain_lossless_on_disk(self):
        m = self.mcp(self.backend(), extra=('execute_policy',))
        async def run():
            result = await m.call_tool('execute_policy', {'code':
                'for i in range(110):\n    print("line", i)\nresult = "x" * 10000'})
            value = result.structuredContent
            original = json.loads(Path(value['full_result_artifact']['path']).read_text())
            self.assertEqual(value['full_result_artifact']['sha256'], hashlib.sha256(Path(value['full_result_artifact']['path']).read_bytes()).hexdigest())
            self.assertEqual(original['result'], 'x' * 10000)
            self.assertTrue(value['result']['omitted'])
            stdout = (Path(value['artifact_dir']) / 'stdout.txt').read_text()
            self.assertIn('line 109', stdout)
            self.assertLessEqual(len(value['stdout']), 4000)
        asyncio.run(run())

    def test_python_success_does_not_hide_failed_child_action(self):
        b = self.backend(); b.terminal = 'failed'
        m = self.mcp(b)
        async def run():
            value = (await m.call_tool('execute_policy', {'code':
                'r=rap.execute_action(batches=inputs["batches"],confirm_motion=True)\nresult="code completed"',
                'inputs': {'batches': [[target()]]}, 'confirm_motion': True})).structuredContent
            self.assertTrue(value['ok'])
            self.assertEqual(value['policy_status'], 'succeeded')
            self.assertFalse(value['actions_ok'])
            self.assertEqual(value['action_summary']['failed'], 1)
            self.assertIn('test failure', value['action_receipts'][0]['error'])
            self.assertNotIn('pending_action_request_id', value)
        asyncio.run(run())

    def test_timeout_marks_unresolved_motion_without_replaying(self):
        b = self.backend(); b.delay = 30
        m = self.mcp(b)
        async def run():
            value = (await m.call_tool('execute_policy', {'code':
                'result=rap.execute_action(batches=inputs["batches"],confirm_motion=True)',
                'inputs': {'batches': [[target()]]}, 'confirm_motion': True, 'timeout_s': 10})).structuredContent
            self.assertEqual(value['status'], 'timed_out')
            self.assertIsNone(value['actions_ok'])
            self.assertEqual(value['action_summary']['unknown'], 1)
            self.assertEqual(value['pending_action_request_id'], b.actions[0].request_id)
            self.assertEqual(len(b.actions), 1)
            self.assertTrue(await asyncio.to_thread(b.cancelled.wait, 2))
        asyncio.run(run())

    def test_available_for_discovered_capabilities(self):
        m = self.mcp(self.backend())
        self.assertIn('execute_policy', [t.name for t in asyncio.run(m.list_tools())])



    def test_policy_generated_negative_zero_is_wire_safe_and_raw_artifact_is_preserved(self):
        m = self.mcp(self.backend(), extra=('execute_policy',))
        async def run():
            result = await m.call_tool('execute_policy', {'code': 'result = {"joints": [round(-0.00001, 3)], "negative": -0.1}'})
            value = result.structuredContent
            self.assertEqual(json.dumps(value['result']), '{"joints": [0.0], "negative": -0.1}')
            self.assertNotIn('-0.0', result.content[0].text)
            raw = Path(value['full_result_artifact']['path']).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), value['full_result_artifact']['sha256'])
            self.assertIn(b'-0.0', raw)
        asyncio.run(run())

    def test_long_policy_keeps_all_receipts_in_verified_artifact(self):
        b = self.backend()
        m = self.mcp(b, extra=('execute_policy',))
        async def run():
            result = await m.call_tool('execute_policy', {'code':
                'for i in range(12):\n    rap.execute_action(batches=inputs["batches"], confirm_motion=True)\nresult = 12',
                'inputs': {'batches': [[target()]]}, 'confirm_motion': True})
            value = result.structuredContent
            self.assertTrue(value['ok'], value)
            self.assertEqual(value['action_receipt_count'], 12)
            self.assertEqual(len(value['action_receipts']), 10)
            raw = Path(value['full_result_artifact']['path']).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), value['full_result_artifact']['sha256'])
            full = json.loads(raw)
            self.assertEqual(len(full['action_receipts']), 12)
            self.assertEqual(full['action_receipts'][-10:], value['action_receipts'])
        asyncio.run(run())

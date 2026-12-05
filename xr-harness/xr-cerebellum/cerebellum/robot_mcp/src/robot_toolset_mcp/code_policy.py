"""Run code out of process; dispatch every device call through existing MCP handlers."""
import asyncio
import hashlib
import json
import math
import sys
import uuid
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult, TextContent

from .policy_worker import validate
from .rap_client import _json_numbers

POLICY_TOOLS = {'robot_describe', 'robot_status', 'robot_get_state', 'robot_get_obs',
                'robot_env_state', 'robot_env_score', 'robot_get_proposal', 'vla_infer',
                'execute_action', 'robot_get_action_status'}


def action_summary(receipts):
    """Summarize confirmed child outcomes separately from Python execution."""
    preview = [r for r in receipts if r.get('executed') is False and 'planning' in r]
    actions = {}
    for r in receipts:
        if r in preview:
            continue
        key = r.get('request_id') or r.get('action_id') or r['call_id']
        actions[key] = r
    counts = {'succeeded': 0, 'failed': 0, 'cancelled': 0, 'unknown': 0,
              'previews': len(preview),
              'preview_rejected': sum(r.get('planning', {}).get('ok') is False for r in preview)}
    for r in actions.values():
        status = r.get('status')
        bucket = status if status in ('succeeded', 'failed', 'cancelled') else 'unknown'
        if r.get('ok') is False and bucket == 'succeeded': bucket = 'failed'
        counts[bucket] += 1
    ok = None if not actions or counts['unknown'] else not (counts['failed'] or counts['cancelled'])
    return ok, counts


class CodePolicy:
    def __init__(self, tools, root, trajectory, motions):
        self.tools = {t.name: t for t in tools if t.name in POLICY_TOOLS}
        self.root, self.trajectory, self.motions = Path(root), trajectory, motions
        self.task = None

    async def run(self, code, inputs, confirm_motion, timeout_s):
        from .tool_access import allowed_tools
        allowed = allowed_tools()
        tools = {n: t for n, t in self.tools.items() if allowed is None or n in allowed}
        validate(code, tools)
        policy_id = uuid.uuid4().hex
        directory = self.root / 'code_policies' / policy_id
        with self.motions.session('policy:' + policy_id):
            directory.mkdir(parents=True)
            (directory / 'policy.py').write_text(code)
            (directory / 'inputs.json').write_text(json.dumps(inputs, allow_nan=False))
            state = {'policy_id': policy_id, 'ok': False, 'status': 'running', 'calls': 0,
                     'motion_calls': 0, 'action_receipts': [], 'artifact_dir': str(directory), 'trajectory_dir': str(self.trajectory.root), 'stdout': []}
            images = []
            self.task = asyncio.create_task(self._run(code, inputs, confirm_motion, timeout_s, state, images, tools))
            try:
                result = await asyncio.wait_for(self.task, timeout=timeout_s)
                state.update(ok=True, status='succeeded', result=result)
            except TimeoutError:
                state.update(status='timed_out', error='Policy timeout; completed actions are not undone. Inspect child call receipts before retrying.')
            except asyncio.CancelledError:
                state.update(status='cancelled', error='Policy cancelled; completed actions are not undone.')
                raise
            except Exception as exc:
                state.update(status='failed', error=str(exc))
            finally:
                self.task = None
                state['policy_status'] = state['status']
                state['actions_ok'], state['action_summary'] = action_summary(state['action_receipts'])
                if state.get('pending_action_request_id'):
                    state['actions_ok'] = None
                    state['action_summary']['unknown'] += 1
                    state['recovery'] = 'Query robot_get_action_status with pending_action_request_id before deciding whether to move; do not replay the policy.'
                try:
                    serialized = json.dumps(state, allow_nan=False).encode()
                    (directory / 'result.json').write_bytes(serialized)
                except OSError as exc:
                    state['artifact_error'] = str(exc)
            # Full receipts/result remain in result.json and the child-call trace.
            # Bound only the model-facing view, not the data consumed by the policy.
            if 'artifact_error' not in state:
                state['full_result_artifact'] = {'path': str(directory / 'result.json'),
                    'sha256': hashlib.sha256(serialized).hexdigest()}
                if len(json.dumps(state.get('result'))) > 6000:
                    state['result'] = {'omitted': True, 'reason': 'See full_result_artifact'}
                state['action_receipt_count'] = len(state['action_receipts'])
                state['action_receipts'] = state['action_receipts'][-10:]
                state['stdout'] = '\n'.join(state['stdout'])[:4000]
            state = _json_numbers(state)
            return CallToolResult(content=[TextContent(type='text', text=json.dumps(state))] + images,
                                  structuredContent=state)

    async def _run(self, code, inputs, confirm_motion, timeout_s, state, images, tools):
        proc = await asyncio.create_subprocess_exec(sys.executable, '-I', '-u',
            str(Path(__file__).with_name('policy_worker.py')),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={}, cwd=state['artifact_dir'], limit=8 * 1024**2)

        async def send(value):
            proc.stdin.write((json.dumps(value, allow_nan=False) + '\n').encode())
            await proc.stdin.drain()

        try:
            await send({'code': code, 'inputs': inputs, 'tools': list(tools),
                        'cpu_seconds': max(1, math.ceil(timeout_s) + 1)})
            while True:
                line = await proc.stdout.readline()
                if not line:
                    raise RuntimeError(f'Policy process exited without result (exit={await proc.wait()})')
                message = json.loads(line)
                if 'error' in message:
                    raise RuntimeError(message['error'])
                if 'result' in message:
                    return message['result']
                if 'stdout' in message:
                    with (Path(state['artifact_dir']) / 'stdout.txt').open('a') as output:
                        output.write(message['stdout'] + '\n')
                    if len(state['stdout']) < 100:
                        state['stdout'].append(message['stdout'])
                    continue
                name, args = message['tool'], message['arguments']
                tool = tools[name]
                if name == 'execute_action' and args.get('confirm_motion') and not confirm_motion:
                    raise ValueError('execute_policy requires confirm_motion=true to authorize child motion')
                if name == 'execute_action':
                    args['request_id'] = args.get('request_id') or str(uuid.uuid4())
                    state['last_action_request_id'] = args['request_id']
                Draft202012Validator(tool.parameters).validate(args)
                if name == "execute_action" and args.get("confirm_motion"):
                    state["pending_action_request_id"] = args["request_id"]
                call_id = uuid.uuid4().hex
                state['calls'] += 1
                if name == 'execute_action' and args.get('confirm_motion'):
                    state['motion_calls'] += 1
                self.trajectory.event(event='start', policy_id=state['policy_id'], call_id=call_id,
                                      tool=name, arguments=self.trajectory.payload(args))
                try:
                    value = await tool.run(args)
                    if isinstance(value, CallToolResult):
                        data = value.structuredContent
                        if 'visual_feedback' in data:
                            state['visual_feedback'] = {'tool': name, 'call_id': call_id, **data['visual_feedback']}
                            images.clear()
                        if any(c.type == 'image' for c in value.content):
                            # Return the latest visual receipt; all earlier pixels remain in trace.
                            images[:] = value.content[1:]
                        receipt = value.model_dump(mode='json', exclude_none=True)
                    else:
                        data = value
                        receipt = {'structuredContent': data}
                    if name in {'execute_action', 'robot_get_action_status'}:
                        state['action_receipts'].append({'tool': name, 'call_id': call_id,
                            **{k: data.get(k) for k in ('request_id', 'action_id', 'status', 'ok', 'executed', 'error')},
                            **({'planning': data['planning']} if 'planning' in data else {}),
                            'recording': data.get('result', {}).get('recording')})
                        if name == 'execute_action':
                            state.pop('pending_action_request_id', None)
                    reference = self.trajectory.payload(receipt)
                    state['last_call'] = {'tool': name, 'call_id': call_id, 'result': reference}
                    self.trajectory.event(event='end', policy_id=state['policy_id'], call_id=call_id,
                        tool=name, result=reference, is_error=data.get('ok') is False)
                except BaseException as exc:
                    self.trajectory.event(event='end', policy_id=state['policy_id'], call_id=call_id,
                        tool=name, result=self.trajectory.payload({'error': str(exc), 'type': type(exc).__name__}), is_error=True)
                    raise
                await send({'value': data})
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

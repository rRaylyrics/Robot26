// Exercise the installed official DSH registry and MCP plugin, without an LLM.
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';
import {resolve} from 'node:path';

const require = createRequire(resolve(process.env.DSH_INSTALL_ROOT, 'package.json'));
const load = name => import(pathToFileURL(require.resolve(name)).href);
const {Context} = await load('@deepseek-ai/cordis');
const {default: SystemPrompt} = await load('@deepseek-ai/dsh-system-prompt');
const {default: ToolRuntime} = await load('@deepseek-ai/dsh-tools');
const mcp = await load('@deepseek-ai/dsh-mcp-client');
const expected = ['robot_describe', 'robot_get_obs', 'execute_action', 'robot_get_action_status',
  'robot_env_state', 'vla_infer', 'toolset_health'];
if (process.env.TEST_EXTRA_POLICY === '1') expected.push('policy_list');
const root = new Context();
const calls = [];
let sequence = 0;
try {
  await root.plugin(SystemPrompt, {});
  await root.plugin(ToolRuntime, {mode: 'native'});
  await root.plugin(mcp, {
    serverName: 'rap', transport: 'stdio', command: process.env.MCP_TEST_PYTHON,
    args: ['-m', 'robot_toolset_mcp.server', '--config', process.argv[2]],
    env: {PYTHONPATH: process.env.MCP_TEST_SRC},
    failOnStartupError: true, toolCallTimeoutMs: 15000, reconnect: {enabled: false},
  });
  const names = root.tools.schemas().map(t => t.name).sort();
  assert.deepEqual(names, expected.map(n => 'mcp__rap__' + n).sort());
  const assembled = await root.systemPrompt.assemble();
  assert.deepEqual(assembled.tools.map(t => t.name).sort(), names);
  async function invoke(name, args = {}, error = false) {
    const result = await root.tools.execute({callId: 'smoke-' + ++sequence,
      name: 'mcp__rap__' + name, arguments: args, signal: AbortSignal.timeout(20000)});
    assert.equal(Boolean(result.isError), error, JSON.stringify(result));
    calls.push({name, isError: Boolean(result.isError)});
    return result.value?.structuredContent;
  }
  let page = await invoke('robot_describe');
  let summary = page.data;
  if (!summary) {
    let text = page.json_fragment;
    while (page.next_offset !== null) {
      page = await invoke('robot_describe', {offset: page.next_offset});
      text += page.json_fragment;
    }
    summary = JSON.parse(text);
  }
  assert.equal(summary.protocol_version, '2');
  const health = await invoke('toolset_health', {services: ['robot', 'policy']});
  assert.equal(health.robot.healthy, true);
  assert.equal(health.extensions.object_segment.enabled, false);
  assert.equal(health.extensions.policy_list.enabled, process.env.TEST_EXTRA_POLICY === '1');
  assert.deepEqual(root.tools.schemas().map(t => t.name).sort(), names);
  const obs = await invoke('robot_get_obs');
  assert.equal(obs.samples.length, 5);
  assert.equal(obs.samples.filter(s => s.values).length, 2);
  const targets = ['left', 'right'].map(instance_id => ({instance_id, capability: 'move_joints',
    action: {joint_positions: [0, 0, 0, 0, 0, 0], gripper: .5, steps: 2}}));
  assert.equal((await invoke('execute_action', {batches: [targets]})).executed, false);
  assert.equal((await invoke('robot_env_state')).state.steps, 0);
  const action = await invoke('execute_action', {batches: [targets], confirm_motion: true, request_id: 'dsh-joints'});
  assert.equal(action.status, 'succeeded');
  assert.equal(action.result.recording.storage, 'rap_server');
  assert.equal((await invoke('execute_action', {batches: [targets], confirm_motion: true,
    request_id: 'dsh-joints'})).action_id, action.action_id);
  assert.equal((await invoke('robot_get_action_status', {request_id: 'dsh-joints'})).action_id, action.action_id);
  const state = await invoke('robot_env_state', {include_score: true});
  assert.equal(state.state.steps, 2);
  assert.equal(state.score.steps, 2);
  for (const name of ['robot_reset', 'robot_safe_stop', 'robot_cancel_action',
    'robot_set_action_paused', 'robot_start_recording', 'robot_stop_recording']) {
    await invoke(name, {}, true);
  }
  await invoke('vla_infer', {instruction: 'test', views: {}, state: {}}, true);
  await invoke('object_segment', {}, true); // Hidden tools cannot dispatch by guessing names.
  if (process.env.TEST_EXTRA_POLICY === '1') assert.ok((await invoke('policy_list')).policy_count > 0);
  console.log(JSON.stringify({dsh: require('@deepseek-ai/dsh/package.json').version,
    mcpPlugin: require('@deepseek-ai/dsh-mcp-client/package.json').version,
    tools: names, calls, status: 'passed'}));
} finally {
  await root.fiber.dispose();
}

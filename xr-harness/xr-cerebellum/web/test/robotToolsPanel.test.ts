// @vitest-environment happy-dom
import { flushPromises, mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import RobotToolsPanel from '../src/components/RobotToolsPanel.vue';
import type {
  CerebellumClient, AgentToolProfilesPayload, AgentToolConnectionInfo,
} from '../src/api';

const payload: AgentToolProfilesPayload = {
  runtime: 'test-robot', endpoint: '127.0.0.1:50055', error: '', mcp_path: '/mcp',
  selection: null, selected_count: 0, available_count: 0, missing: [],
  unprofiled_tools: ['platform_read'],
  profiles: [
    { id: 'system1-robot-v1', label: 'System1 机器人 · 13 工具', tools: ['robot:robot_get_state'] },
    { id: 'system1-platform-v1', label: 'System1 平台 · 10 工具', tools: ['platform:platform_read'] },
    { id: 'custom', label: '自定义', tools: [] },
  ],
  aliases: [{ id: 'robot-direct-v1', profile: 'system1-robot-v1', status: 'mapped' }],
  tools: [
    { id: 'robot:robot_get_state', name: 'robot_get_state', label: '机器人状态',
      source: 'robot', group: '机器人工具', route: 'RAP State', status: 'ready',
      selected: false, reason: '可用', description: 'Read state.',
      inputSchema: { type: 'object', properties: { detailed: { type: 'boolean' } } } },
    { id: 'robot:robot_get_obs', name: 'robot_get_obs', label: '机器人观测',
      source: 'robot', group: '机器人工具', route: 'RAP State + MCP 图片', status: 'ready',
      selected: false, reason: '可用', description: 'Read observations.',
      inputSchema: { type: 'object', properties: {} } },
    { id: 'platform:platform_read', name: 'platform_read', label: '平台读取',
      source: 'platform', group: '平台工具', route: 'Cerebellum 平台', status: 'ready',
      selected: false, reason: '可用', description: 'Read platform sections.',
      inputSchema: { type: 'object', properties: {} } },
    // Even a regressed server must never make a DSH-native row visible here.
    { id: 'dsh:bash', name: 'bash', label: 'bash',
      source: 'dsh', group: 'Harness 工具', route: '原生插件', status: 'ready',
      selected: false, reason: '不该显示', description: '', inputSchema: null } as never,
  ],
};

function connection(header: string, tools: string[] = []): AgentToolConnectionInfo {
  return {
    ok: true, selection: header
      ? { profile: 'custom', tools } : null,
    mcp_path: '/mcp', mcp_url: 'https://ui.example/mcp',
    header_name: 'X-Tool-Profile', header_value: header,
    connection: { url: 'https://ui.example/mcp',
      headers: header ? { 'X-Tool-Profile': header } : {} },
    tools, unprofiled_tools: ['platform_read'],
    manifest_sha256: header ? 'sha' : '', manifest_id: header,
  };
}

function compactPayload(): AgentToolProfilesPayload {
  const rows = [
    ['platform:platform_read', 'platform_read', 'platform', '平台读取'],
    ['platform:platform_write', 'platform_write', 'platform', '平台写入'],
    ['platform:platform_control', 'platform_control', 'platform', '平台控制'],
    ['platform:cards', 'cards', 'platform', '任务卡'],
    ['platform:attachment', 'attachment', 'platform', '附件'],
    ['platform:motion_run', 'motion_run', 'motion', '运动执行'],
    ['platform:motion_action', 'motion_action', 'motion', '动作执行'],
  ] as const;
  const tools: AgentToolProfilesPayload['tools'] = rows.map(([id, name, wire_name, label]) => ({
    id, name, wire_name, label, source: 'platform',
    group: wire_name === 'motion' ? '运动工具' : '平台工具',
    route: 'Cerebellum 平台', status: 'ready', selected: false,
    reason: '可用', description: `${label}权限。`, inputSchema: null,
  }));
  return {
    runtime: 'test-robot', endpoint: '127.0.0.1:50055', error: '', mcp_path: '/mcp',
    selection: null, selected_count: 0, available_count: 0, missing: [],
    // The compact wire advertises five grouped tools, but only these two
    // fine-grained permissions are authorized without a profile.  The live
    // catalog sends bare permission names here, so the panel must resolve them
    // to catalog IDs while still accepting prefixed IDs.
    unprofiled_tools: ['platform', 'motion', 'look', 'rap', 'pipeline'],
    unprofiled_tool_ids: ['platform_read', 'platform:motion_run'],
    profiles: [
      { id: 'system1-compact-v1', label: 'System1 紧凑 · 6 工具',
        tools: tools.map(t => t.id), wire_tools: ['platform', 'motion'] },
      { id: 'custom', label: '自定义', tools: [] },
    ],
    tools,
  };
}

function client() {
  return {
    agentToolProfiles: vi.fn().mockResolvedValue(structuredClone(payload)),
    prepareAgentTools: vi.fn().mockResolvedValue(
      connection('system1-tools-0123456789abcdef01234567', ['robot_get_state'])),
    saveSettings: vi.fn(),
  };
}

async function panel(c = client()) {
  const wrapper = mount(RobotToolsPanel, { props: { client: c as unknown as CerebellumClient } });
  await flushPromises();
  await wrapper.get('.head').trigger('click');
  return { wrapper, c };
}

const origin = window.location.origin;

describe('System1 direct MCP Tools panel', () => {
  it('lists only platform-owned System1 tools and supports refresh/filter', async () => {
    const { wrapper, c } = await panel();
    expect(wrapper.text()).toContain('未绑定 · 默认 1 个工具 · 1 项权限已选');
    expect(wrapper.text()).toContain('test-robot');
    expect(wrapper.text()).toContain('RAP State');
    expect(wrapper.text()).not.toContain('Harness');
    expect(wrapper.text()).not.toContain('dsh:');
    expect(wrapper.text()).not.toContain('bash');
    expect(wrapper.get('.schema pre').text()).toContain('detailed');
    expect(wrapper.findAll('.tool-row')).toHaveLength(3);
    await wrapper.get('input[type="search"]').setValue('platform_read');
    expect(wrapper.findAll('.tool-row')).toHaveLength(1);
    await wrapper.get('.toolbar button').trigger('click');
    await flushPromises();
    expect(c.agentToolProfiles).toHaveBeenLastCalledWith(true);
    wrapper.unmount();
  });

  it('generates a named baseline with the explicit browser origin', async () => {
    const { wrapper, c } = await panel();
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    expect(wrapper.get('[data-testid="robot-tools-named"]').text()).toContain('重新解析');
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenCalledWith(
      { profile: 'system1-robot-v1' }, origin);
    expect(wrapper.text()).toContain('https://ui.example/mcp');
    expect(wrapper.text()).toContain('X-Tool-Profile');
    expect(wrapper.text()).toContain('system1-tools-0123456789abcdef01234567');
    wrapper.unmount();
  });

  it('ordinary no-selection connection stays header-free with the default ten', async () => {
    const c = client();
    c.prepareAgentTools.mockResolvedValue(connection(''));
    const { wrapper } = await panel(c);
    expect(wrapper.get('[data-testid="robot-tools-default"]').text())
      .toContain('不会隐式获得机器人工具');
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenCalledWith(null, origin);
    expect(wrapper.text()).toContain('无 X-Tool-Profile');
    expect(wrapper.text()).toContain('平台默认 1 个工具');
    wrapper.unmount();
  });

  it('per-tool checkboxes build a local custom draft and two drafts bind separate sessions', async () => {
    const { wrapper, c } = await panel();
    // The ordinary /mcp surface really is selected by default, so a direct
    // checkbox edit starts from that effective set instead of an empty draft.
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(false);
    await wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').setValue(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLSelectElement>('select[aria-label="直连工具配置"]').element.value).toBe('custom');
    expect(wrapper.text()).toContain('2 项权限已选 · 2 可用');
    expect(wrapper.get('[data-testid="robot-tools-custom"]').text()).toContain('不会保存全局设置');
    // A local draft is not a global settings write and is not prepared early.
    expect(c.saveSettings).not.toHaveBeenCalled();
    expect(c.prepareAgentTools).not.toHaveBeenCalled();
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();

    c.prepareAgentTools.mockResolvedValueOnce(
      connection('system1-tools-aaaaaaaaaaaaaaaaaaaaaaaa',
        ['platform_read', 'robot_get_state']));
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenLastCalledWith(
      { profile: 'custom', tools: ['platform:platform_read', 'robot:robot_get_state'] }, origin);
    expect(wrapper.text()).toContain('system1-tools-aaaaaaaaaaaaaaaaaaaaaaaa');

    // A genuinely different ablation must not reuse the first session.
    await wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').setValue(false);
    await wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').setValue(true);
    expect(wrapper.text()).toContain('2 项权限已选 · 2 可用');
    c.prepareAgentTools.mockResolvedValueOnce(
      connection('system1-tools-bbbbbbbbbbbbbbbbbbbbbbbb',
        ['platform_read', 'robot_get_obs']));
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenLastCalledWith(
      { profile: 'custom', tools: ['platform:platform_read', 'robot:robot_get_obs'] }, origin);
    expect(wrapper.text()).toContain('system1-tools-bbbbbbbbbbbbbbbbbbbbbbbb');
    const calls = c.prepareAgentTools.mock.calls;
    expect(calls[0]![0]).not.toEqual(calls[1]![0]);
    expect(c.saveSettings).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('checks the unprofiled platform tools by default and restores them after a named profile', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue({
      ...structuredClone(payload),
      tools: [
        ...payload.tools.filter(t => t.id !== 'dsh:bash'),
        // A provider row that shares a platform MCP name must not make the
        // default surface look like it selected a robot tool.
        { id: 'robot:platform_read', name: 'platform_read', label: '机器人同名读取',
          source: 'robot', group: '机器人工具', route: 'RAP State', status: 'ready',
          selected: false, reason: '可用', description: '', inputSchema: null },
      ],
    });
    const { wrapper } = await panel(c);
    expect(wrapper.get<HTMLSelectElement>('select[aria-label="直连工具配置"]').element.value).toBe('');
    expect(wrapper.findAll('.tool-row')).toHaveLength(4);
    // Only the platform-sourced row is checked; the robot row with the same
    // name is not selected by the unprofiled default.
    const sameNamed = wrapper.findAll<HTMLInputElement>('[aria-label="platform_read"]');
    expect(sameNamed).toHaveLength(2);
    expect(sameNamed.map(item => item.element.checked)).toEqual([true, false]);
    expect(wrapper.findAll<HTMLInputElement>('.tool-toggle input[type="checkbox"]')
      .filter(item => item.element.checked)).toHaveLength(1);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(false);

    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(true);
    expect(wrapper.findAll<HTMLInputElement>('[aria-label="platform_read"]')
      .map(item => item.element.checked)).toEqual([false, false]);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');

    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(false);
    expect(wrapper.findAll<HTMLInputElement>('[aria-label="platform_read"]')
      .map(item => item.element.checked)).toEqual([true, false]);
    // The default surface is still prepared as a header-free ordinary /mcp.
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenLastCalledWith(null, origin);
    wrapper.unmount();
  });

  it('seeds custom from the effective checked set without leaking a previous scheme', async () => {
    const { wrapper } = await panel();
    // Default -> custom seeds the platform tools that are actually checked.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('custom');
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    // An unchecked edit respects the event direction: the platform default is removed.
    await wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').setValue(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(false);
    expect(wrapper.text()).toContain('0 项权限已选 · 0 可用');
    expect(wrapper.findAll('.connection-box button')[0]!.attributes('disabled')).toBeDefined();
    await wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').setValue(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').element.checked).toBe(true);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');

    // The custom draft does not bleed into a named profile or the default.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').element.checked).toBe(false);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').element.checked).toBe(false);
    // Returning to custom starts from the new effective set, not the old draft.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('custom');
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_obs"]').element.checked).toBe(false);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    wrapper.unmount();
  });

  it('ignores a generated connection that resolves after the scheme changed', async () => {
    const c = client();
    let resolvePrepare!: (value: AgentToolConnectionInfo) => void;
    c.prepareAgentTools.mockReturnValueOnce(new Promise<AgentToolConnectionInfo>(resolve => {
      resolvePrepare = resolve;
    }));
    const { wrapper } = await panel(c);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    resolvePrepare(connection('system1-tools-cccccccccccccccccccccccc', ['robot_get_state']));
    await flushPromises();
    expect(wrapper.find('[data-testid="robot-tools-default"]').exists()).toBe(true);
    expect(wrapper.text()).not.toContain('system1-tools-cccccccccccccccccccccccc');
    expect(wrapper.text()).not.toContain('已冻结该工具配置');
    expect(wrapper.findAll('.connection-box button')[0]!.text()).toBe('生成连接信息');
    wrapper.unmount();
  });

  it('seeds custom from the effective named selection and keeps draft-aware optionality', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue({
      ...structuredClone(payload),
      tools: [
        ...payload.tools.filter(t => t.id !== 'dsh:bash'),
        { id: 'robot:robot_env_state', name: 'robot_env_state', label: '环境状态',
          source: 'robot', group: '机器人工具', route: 'RAP Env', status: 'unsupported',
          selected: false, reason: '该执行端未提供 Env 后端', description: '',
          inputSchema: null, optional: false, optional_profile: true },
        { id: 'robot:robot_get_recording', name: 'robot_get_recording', label: '录像',
          source: 'robot', group: '机器人工具', route: '录像只读目录', status: 'unsupported',
          selected: false, reason: '未配置录像目录', description: '',
          inputSchema: null, optional: true, optional_always: true },
      ],
      profiles: [
        { id: 'system1-robot-v1', label: 'System1 机器人',
          tools: ['robot:robot_get_state', 'robot:robot_env_state',
                  'robot:robot_get_recording'] },
        { id: 'custom', label: '自定义', tools: [] },
      ],
    });
    const { wrapper } = await panel(c);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    // Env-only reads are omitted but optional in a named baseline; optional_always
    // recording is omitted without blocking generation.
    expect(wrapper.text()).toContain('未提供的可选工具');
    expect(wrapper.text()).toContain('robot_env_state');
    expect(wrapper.text()).toContain('robot_get_recording');
    expect(wrapper.text()).not.toContain('当前不可用');
    expect(wrapper.findAll('.connection-box button')[0]!.attributes('disabled')).toBeUndefined();
    // Converting to custom seeds only the effective ready selection: neither
    // omitted tool is silently promoted into a hard custom requirement.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('custom');
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(false);
    expect(wrapper.text()).not.toContain('当前不可用');
    // An explicit custom Env requirement is blocked before generate.
    await wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').setValue(true);
    expect(wrapper.text()).toContain('当前不可用：robot_env_state');
    expect(wrapper.findAll('.connection-box button')[0]!.attributes('disabled')).toBeDefined();
    // optional_always remains an omission in custom drafts.
    await wrapper.get<HTMLInputElement>('[aria-label="robot_get_recording"]').setValue(true);
    expect(wrapper.text()).toContain('robot_get_recording（未配置录像目录）');
    expect(wrapper.text()).toContain('当前不可用：robot_env_state');
    wrapper.unmount();
  });

  it('applies checkbox direction when an omitted named tool is cleared', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue({
      ...structuredClone(payload),
      tools: [
        ...payload.tools.filter(t => t.id !== 'dsh:bash'),
        { id: 'robot:robot_env_state', name: 'robot_env_state', label: '环境状态',
          source: 'robot', group: '机器人工具', route: 'RAP Env', status: 'unsupported',
          selected: false, reason: '该执行端未提供 Env 后端', description: '',
          inputSchema: null, optional: false, optional_profile: true },
        { id: 'robot:robot_get_recording', name: 'robot_get_recording', label: '录像',
          source: 'robot', group: '机器人工具', route: '录像只读目录', status: 'unsupported',
          selected: false, reason: '未配置录像目录', description: '',
          inputSchema: null, optional: true, optional_always: true },
      ],
      profiles: [
        { id: 'system1-robot-v1', label: 'System1 机器人',
          tools: ['robot:robot_get_state', 'robot:robot_env_state',
                  'robot:robot_get_recording'] },
        { id: 'custom', label: '自定义', tools: [] },
      ],
    });
    const { wrapper } = await panel(c);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    // Omitted optional rows are visibly checked in the named baseline.
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_recording"]').element.checked).toBe(true);
    // Clearing one must clear it, not add it back from the effective seed, and
    // must not promote the other omitted row into an explicit requirement.
    await wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').setValue(false);
    expect(wrapper.get<HTMLSelectElement>('select[aria-label="直连工具配置"]').element.value).toBe('custom');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_recording"]').element.checked).toBe(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(true);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    expect(wrapper.text()).not.toContain('当前不可用');
    // The named scheme still shows its own omitted rows.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(true);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    wrapper.unmount();
  });

  it('keeps a required unavailable named tool checked and blocked', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue({
      ...structuredClone(payload),
      tools: [
        ...payload.tools.filter(t => t.id !== 'dsh:bash'),
        { id: 'robot:robot_env_state', name: 'robot_env_state', label: '环境状态',
          source: 'robot', group: '机器人工具', route: 'RAP Env', status: 'unsupported',
          selected: false, reason: '该执行端未提供 Env 后端', description: '',
          inputSchema: null, optional: false, optional_profile: false },
      ],
      profiles: [
        { id: 'system1-robot-v1', label: 'System1 机器人',
          tools: ['robot:robot_get_state', 'robot:robot_env_state'] },
        { id: 'custom', label: '自定义', tools: [] },
      ],
    });
    const { wrapper } = await panel(c);
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_env_state"]').element.checked).toBe(true);
    expect(wrapper.text()).toContain('当前不可用：robot_env_state');
    expect(wrapper.text()).not.toContain('未提供的可选工具');
    expect(wrapper.findAll('.connection-box button')[0]!.attributes('disabled')).toBeDefined();
    // The ordinary default stays header-free and does not inherit that block.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    expect(wrapper.text()).not.toContain('当前不可用');
    expect(wrapper.findAll('.connection-box button')[0]!.attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });

  it('restores a legacy saved custom selection as an editable local draft', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue({
      ...structuredClone(payload),
      selection: { profile: 'custom', tools: ['robot:robot_get_state', 'platform:platform_read'] },
      selected_count: 2,
      tools: payload.tools.map(t => ({ ...t,
        selected: t.id === 'robot:robot_get_state' || t.id === 'platform:platform_read' })),
    });
    const { wrapper } = await panel(c);
    expect(wrapper.get<HTMLSelectElement>('select[aria-label="直连工具配置"]').element.value).toBe('custom');
    expect(wrapper.get<HTMLInputElement>('[aria-label="robot_get_state"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.text()).toContain('2 项权限已选 · 2 可用');
    // It remains editable and is not rewritten merely by loading the panel.
    await wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').setValue(false);
    expect(wrapper.text()).toContain('1 项权限已选 · 1 可用');
    expect(c.saveSettings).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('clears the stale catalog and keeps an actionable error when offline', async () => {
    const c = client();
    c.agentToolProfiles.mockRejectedValueOnce(Error('offline'));
    const { wrapper } = await panel(c);
    expect(wrapper.text()).toContain('offline');
    expect(wrapper.findAll('.tool-row')).toHaveLength(0);
    wrapper.unmount();
  });

  it('shows compact wire names and counts while persisting exact permission IDs', async () => {
    const c = client();
    c.agentToolProfiles.mockResolvedValue(compactPayload());
    const { wrapper } = await panel(c);
    expect(wrapper.text()).toContain('未绑定 · 默认 5 个工具 · 2 项权限已选');
    expect(wrapper.get('option[value=""]').text()).toContain('平台默认 5 个工具');
    expect(wrapper.findAll('.wire-group').map(item => item.text()))
      .toEqual(['MCP wire · platform5 项权限', 'MCP wire · motion2 项权限']);
    // Exactly the authorized IDs are checked: read does not imply write/control.
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_write"]').element.checked).toBe(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_control"]').element.checked).toBe(false);
    expect(wrapper.get<HTMLInputElement>('[aria-label="motion_run"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="motion_action"]').element.checked).toBe(false);
    expect(wrapper.findAll<HTMLInputElement>('.tool-toggle input[type="checkbox"]')
      .filter(item => item.element.checked)).toHaveLength(2);

    // Per-profile wire_tools is the advertised tool count; tools stay permissions.
    const compactOption = wrapper.findAll('option')
      .find(item => item.attributes('value') === 'system1-compact-v1')!;
    expect(compactOption.text()).toContain('2 个工具 · 7 项权限');
    expect(compactOption.text()).not.toContain('6 工具');
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-compact-v1');
    expect(wrapper.text()).toContain('2 个工具 · 7 项权限已选 · 7 可用');

    // A checkbox edit persists the fine-grained ID set, not a wire group.
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('');
    await wrapper.get<HTMLInputElement>('[aria-label="platform_write"]').setValue(true);
    expect(wrapper.get<HTMLSelectElement>('select[aria-label="直连工具配置"]').element.value).toBe('custom');
    expect(wrapper.text()).toContain('3 项权限已选 · 3 可用');
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(c.prepareAgentTools).toHaveBeenLastCalledWith({
      profile: 'custom',
      tools: ['platform:motion_run', 'platform:platform_read', 'platform:platform_write'],
    }, origin);
    wrapper.unmount();
  });

  it('falls back to the old flat unprofiled catalog without compact metadata', async () => {
    const c = client();
    const legacy = structuredClone(payload);
    legacy.unprofiled_tools = ['platform_read', 'platform_write'];
    legacy.tools = [
      ...legacy.tools.filter(t => t.id !== 'dsh:bash'),
      { id: 'platform:platform_write', name: 'platform_write', label: '平台写入',
        source: 'platform', group: '平台工具', route: 'Cerebellum 平台', status: 'ready',
        selected: false, reason: '可用', description: '', inputSchema: null },
    ];
    legacy.profiles = legacy.profiles.map(item => item.id === 'system1-platform-v1'
      ? { ...item, label: 'System1 平台 · 2 工具',
          tools: ['platform:platform_read', 'platform:platform_write'] }
      : item);
    c.agentToolProfiles.mockResolvedValue(legacy);
    const { wrapper } = await panel(c);
    expect(wrapper.text()).toContain('未绑定 · 默认 2 个工具 · 2 项权限已选');
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').element.checked).toBe(true);
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_write"]').element.checked).toBe(true);
    expect(wrapper.findAll('.wire-group')).toHaveLength(0);
    const platformOption = wrapper.findAll('option')
      .find(item => item.attributes('value') === 'system1-platform-v1')!;
    expect(platformOption.text()).toContain('System1 平台 · 2 工具');
    await wrapper.get<HTMLInputElement>('[aria-label="platform_read"]').setValue(false);
    expect(c.prepareAgentTools).not.toHaveBeenCalled();
    expect(wrapper.get<HTMLInputElement>('[aria-label="platform_write"]').element.checked).toBe(true);
    wrapper.unmount();
  });

  it('clears an orphaned connection notice when the catalog refreshes', async () => {
    const { wrapper, c } = await panel();
    await wrapper.get('select[aria-label="直连工具配置"]').setValue('system1-robot-v1');
    await wrapper.findAll('.connection-box button')[0]!.trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('已冻结该工具配置');
    await wrapper.get('.toolbar button').trigger('click');
    await flushPromises();
    expect(c.agentToolProfiles).toHaveBeenLastCalledWith(true);
    expect(wrapper.text()).not.toContain('已冻结该工具配置');
    wrapper.unmount();
  });
});

it('keeps the catalog across ordinary System0 polling but invalidates changed execution sources', async () => {
  const c = client();
  const state = { execution: 'sim', selected: 'desktop', motion_addr: 'host:1',
    execution_profile: { id: 'sim', robot_description: { runtime_id: 'r1' } } };
  const wrapper = mount(RobotToolsPanel, { props: { client: c as unknown as CerebellumClient, system0: state } });
  await flushPromises();
  await wrapper.setProps({ system0: { ...state, updated_at: 123, execution_profile: { ...state.execution_profile,
    robot_description: { runtime_id: 'r1', status: { tick: 123 } } } } });
  await flushPromises();
  expect(c.agentToolProfiles).toHaveBeenCalledTimes(1);
  await wrapper.setProps({ system0: { ...state, motion_addr: 'host:2' } });
  await flushPromises();
  expect(c.agentToolProfiles).toHaveBeenCalledTimes(2);
  await wrapper.setProps({ refreshKey: 1 });
  await flushPromises();
  expect(c.agentToolProfiles).toHaveBeenCalledTimes(3);
  wrapper.unmount();
});

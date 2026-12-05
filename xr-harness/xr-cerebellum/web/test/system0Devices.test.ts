// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import System0MachineList from '../src/components/System0MachineList.vue';
import System0Panel from '../src/components/System0Panel.vue';
import { CerebellumClient, type CacheSnapshot, type System0MatchReport, type System0StatePayload } from '../src/api';
import { cacheState } from '../src/cacheStream';

// 机器清单 1s 轮询被 mock：usePoller 注册 refresh 但不排定时器。
const polling = vi.hoisted(() => ({ refresh: async () => {} }));
vi.mock('../src/polling', () => ({ usePoller: (fn: () => Promise<void>, intervalMs: number) => {
  if (intervalMs === 3000) polling.refresh = fn;
  void fn();
  return { lastError: { value: null }, tick: () => fn() };
} }));

function report(ok: boolean, missing: string[] = [], requirements: Array<{key: string; label: string; satisfied: boolean; detail: string}> = []): System0MatchReport {
  return { ok, side: 'master', follow: false, rate_hz: ok ? 20 : null, requirements, missing };
}
const MASTER_REQS = [
  { key: 'state.left', label: 'master_left.state', satisfied: true, detail: '' },
  { key: 'state.right', label: 'master_right.state', satisfied: true, detail: '' },
  { key: 'hand_guiding.left', label: 'master_left.hand_guiding', satisfied: false, detail: '缺少 rap://motion/arm-hand-guiding/v1 能力' },
];

function snapshot(): System0StatePayload {
  const options = [
    { id: 'desktop', label: 'Desktop', kind: 'dual_arm', status: 'deployed',
      connection: { motion_addr: 'desktop:50055', configured: true }, scenes: [], scene_switch_mode: 'none' },
    { id: 'desktop2', label: 'Desktop 2', kind: 'dual_arm', status: 'deployed',
      connection: { motion_addr: 'desktop2:50055', configured: true }, scenes: [], scene_switch_mode: 'none' },
    { id: 'stale', label: 'Stale', kind: 'dual_arm', status: 'deployed',
      connection: { motion_addr: 'stale:50055', configured: true }, scenes: [], scene_switch_mode: 'none' },
  ];
  const masterOptions = [
    { id: 'desktop', label: 'Desktop', address: 'desktop:50055', available: true, capabilities: [], match: report(true) },
    { id: 'stale', label: 'Stale', address: 'stale:50055', available: false, capabilities: [], match: report(false, ['hand_guiding.left', 'rate'], MASTER_REQS) },
  ];
  const slaveOptions = [
    { id: 'desktop2', label: 'Desktop 2', address: 'desktop2:50055', available: true, capabilities: [], match: report(true) },
    { id: 'desktop3', label: 'Desktop 3', address: 'desktop3:50055', available: true, capabilities: [], match: report(true) },
    { id: 'stale', label: 'Stale', address: 'stale:50055', available: false, capabilities: [], match: report(false, ['trajectory.left']) },
  ];
  return { ok: true, selected: 'desktop', motion_addr: 'desktop:50055',
    selected_profile: options[0], options,
    master: { system0: 'desktop', options: masterOptions, selected_profile: masterOptions[0] },
    slave: { system0: 'desktop2', options: slaveOptions, selected_profile: slaveOptions[0] },
    machines: [
      { id: 'desktop', label: 'Desktop', address: 'desktop:50055', runtime_id: 'desktop-runtime',
        online: true, error: null, master_ok: true, slave_ok: false, master_follow_ok: false,
        gripper: true, capabilities_count: 15 },
      { id: 'desktop2', label: 'Desktop 2', address: 'desktop2:50055', runtime_id: 'desktop2-runtime',
        online: true, error: null, master_ok: false, slave_ok: true, master_follow_ok: false,
        gripper: false, capabilities_count: 9 },
    ],
    teleop_features: { master_follow: false, gripper_reverse: true },
    gripper_reverse: false,
  } as unknown as System0StatePayload;
}

const mounted: Array<{ unmount(): void }> = [];
afterEach(() => { mounted.splice(0).forEach(wrapper => wrapper.unmount()); cacheState.snapshot = null; vi.unstubAllGlobals(); });

function panel(client: Partial<CerebellumClient>, state = snapshot()) {
  const full = {
    system0Inputs: vi.fn().mockResolvedValue({ ok: true, inputs: [] }),
    system0Machines: vi.fn().mockResolvedValue({ ok: true, machines: state.machines ?? [] }),
    ...client,
  };
  const wrapper = mount(System0Panel, { props: { client: full as unknown as CerebellumClient, system0: state },
    global: { stubs: { Teleport: true, CollapsiblePanel: { template: '<div><slot /></div>' } } } });
  mounted.push(wrapper);
  return wrapper;
}

it('disables machines that miss side requirements and shows the missing count', async () => {
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }), system0: vi.fn().mockResolvedValue(snapshot()) };
  const wrapper = panel(client);
  await flushPromises();
  const masterOption = wrapper.get('#system0-master-device').find('option[value=stale]');
  expect(masterOption.attributes('disabled')).toBeDefined();
  expect(masterOption.text()).toContain('缺 2 项');
  expect(wrapper.get('#system0-slave-device option[value=desktop2]').attributes('disabled')).toBeUndefined();
});

it('names the missing keys in the option text, not just the count', async () => {
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }), system0: vi.fn().mockResolvedValue(snapshot()) };
  const wrapper = panel(client);
  await flushPromises();
  // 只有「缺 2 项」时读者还得再猜；下拉本身就说清是哪几项（最多点名两项）。
  expect(wrapper.get('#system0-master-device option[value=stale]').text())
    .toContain('缺 2 项：hand_guiding.left、rate');
  expect(wrapper.get('#system0-slave-device option[value=stale]').text())
    .toContain('缺 1 项：trajectory.left');
});

it('opens the requirement report for a disabled machine without selecting it', async () => {
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }), system0: vi.fn().mockResolvedValue(snapshot()) };
  const wrapper = panel(client);
  await flushPromises();
  // 被禁用的 option 点不中，「测试」按钮也就永远进不去：下拉下方要有一条能点的清单。
  const masterBlock = wrapper.get('[data-testid="system0-missing-master"]');
  expect(masterBlock.text()).toContain('1 台机不可用');
  // 可用的机器不在这里出现，清单只解释「为什么这台灰着」。
  expect(masterBlock.findAll('[data-testid^="system0-missing-master-"]')).toHaveLength(1);
  expect(wrapper.find('[data-testid="system0-missing-master-desktop"]').exists()).toBe(false);
  expect(wrapper.get('[data-testid="system0-missing-slave"]').text()).toContain('trajectory.left');

  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
  await wrapper.get('[data-testid="system0-missing-master-stale"]').trigger('click');
  const dialog = wrapper.get('[data-testid="system0-test-report"]');
  expect(wrapper.get('.system0-test-dialog').attributes('aria-label')).toBe('主端（Master） · 能力匹配');
  expect(wrapper.get('[data-testid="system0-test-machine"]').text()).toBe('Stale');
  expect(dialog.text()).toContain('还缺 2 项能力');
  // 与「测试」按钮打开的是同一份报告（逐条 label + detail）。
  expect(wrapper.get('[data-testid="system0-test-req-hand_guiding.left"]').text())
    .toContain('缺少 rap://motion/arm-hand-guiding/v1 能力');
  // 打开过程不改动草稿：看一眼缺项不等于选中一台不能用的机器。
  expect((wrapper.get('#system0-master-device').element as HTMLSelectElement).value).toBe('desktop');
  await wrapper.get('[data-testid="system0-test-close"]').trigger('click');
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
});

it('opens the requirement report in a modal behind the per-side 测试 button', async () => {
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }), system0: vi.fn().mockResolvedValue(snapshot()) };
  const wrapper = panel(client);
  await flushPromises();
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
  await wrapper.get('#system0-master-device').setValue('stale');
  await wrapper.get('[data-testid="check-master"]').trigger('click');
  const dialog = wrapper.get('[data-testid="system0-test-report"]');
  expect(wrapper.get('.system0-test-dialog').attributes('aria-label')).toBe('主端（Master） · 能力匹配');
  expect(dialog.text()).toContain('还缺 2 项能力');
  expect(dialog.text()).toContain('（2/3 项满足）');
  expect(wrapper.get('[data-testid="system0-test-req-hand_guiding.left"]').text())
    .toContain('缺少 rap://motion/arm-hand-guiding/v1 能力');
  // 关掉后按钮上仍留着结论，不必重开弹窗才能回想。
  await wrapper.get('[data-testid="system0-test-close"]').trigger('click');
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
  expect(wrapper.get('[data-testid="check-master"]').text()).toBe('测试');
});

it('closes the report modal on Escape and on an overlay click', async () => {
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }), system0: vi.fn().mockResolvedValue(snapshot()) };
  const wrapper = panel(client);
  await flushPromises();
  await wrapper.get('#system0-slave-device').setValue('desktop2');
  await wrapper.get('[data-testid="check-slave"]').trigger('click');
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(true);
  await wrapper.get('dialog.system0-test-dialog').trigger('cancel');
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
  await wrapper.get('[data-testid="check-slave"]').trigger('click');
  await wrapper.get('dialog.system0-test-dialog').trigger('click');
  expect(wrapper.find('[data-testid="system0-test-report"]').exists()).toBe(false);
  wrapper.unmount();
});

it('changes the slave while an unchanged master is offline', async () => {
  vi.useFakeTimers();
  try {
    const state = snapshot();
    state.master!.options![0]!.available = false;
    state.master!.options![0]!.match = report(false, ['state.left', 'state.right']);
    const next = { ...state, slave: { ...state.slave!, system0: 'desktop3' } };
    const client = { system0: vi.fn().mockResolvedValue(state),
      saveSystem0: vi.fn().mockImplementation(async (_id, _reverse, _scene, patch) => {
        if ('master' in patch) throw new Error('offline master cannot be reselected');
        return next;
      }) };
    const wrapper = panel(client, state);
    await flushPromises();
    await wrapper.get('#system0-slave-device').setValue('desktop3');
    await vi.advanceTimersByTimeAsync(600);
    await flushPromises();
    expect(client.saveSystem0).toHaveBeenCalledExactlyOnceWith('desktop', undefined, undefined,
      { slave: { system0: 'desktop3' } });
    expect(wrapper.emitted('changed')?.at(-1)?.[0]).toMatchObject({
      master: { system0: 'desktop' }, slave: { system0: 'desktop3' } });
    expect(wrapper.text()).not.toContain('offline master cannot be reselected');
  } finally { vi.useRealTimers(); }
});

it('auto-commits both device bindings without promoting the slave to executor', async () => {
  const state = { ...snapshot(), teleop_features: { master_follow: true, gripper_reverse: false } } as System0StatePayload;
  const patched = { ...state, master: { ...state.master!, system0: 'stale' },
    slave: { ...state.slave!, system0: 'desktop3' } } as System0StatePayload;
  const client = {
    system0: vi.fn().mockResolvedValue(state),
    saveSystem0: vi.fn().mockResolvedValue(patched),
  };
  vi.useFakeTimers();
  try {
    const wrapper = panel(client, state);
    await flushPromises();
    // 按钮已挪到卡片区下方：这里只推状态（dirty + 可点），不再画按钮。
    expect(wrapper.emitted('save-state')?.at(-1)).toEqual([
      { dirty: false, busy: false, status: 'idle', error: null }]);
    expect(wrapper.find('[data-testid="system0-save-settings"]').exists()).toBe(false);

    await wrapper.get('#system0-master-device').setValue('stale');
    await wrapper.get('#system0-slave-device').setValue('desktop3');
    expect(wrapper.emitted('save-state')?.at(-1)?.[0]).toMatchObject({ dirty: true });

    // 两侧一次提交；只改绑定，不激活从端为全局 System0。
    await vi.advanceTimersByTimeAsync(500);
    await flushPromises();
    const calls = client.saveSystem0!.mock.calls as unknown as Array<[unknown, unknown, unknown, unknown]>;
    expect(calls).toEqual([
      ['desktop', undefined, undefined, {
        master: { system0: 'stale' }, slave: { system0: 'desktop3' } }],
    ]);
    expect(patched.selected).toBe(state.selected);
    expect(wrapper.emitted('changed')?.at(-1)).toEqual([patched]);
    expect(wrapper.emitted('save-state')?.at(-1)?.[0]).toMatchObject({ dirty: false });
  } finally {
    vi.useRealTimers();
  }
});

it('keeps drafts during refreshes but resyncs on failure', async () => {
  const state = snapshot();
  const client = {
    system0: vi.fn().mockResolvedValue(state),
    saveSystem0: vi.fn().mockRejectedValue(new Error('registry write failed')),
  };
  const wrapper = panel(client);
  await flushPromises();
  await wrapper.get('#system0-master-device').setValue('stale');
  // 服务端主端选择没变的状态轮询不打断草稿。
  await wrapper.setProps({ system0: { ...state, updated_at: 123 } as System0StatePayload });
  expect((wrapper.get('#system0-master-device').element as HTMLSelectElement).value).toBe('stale');
  await (wrapper.vm as unknown as { save(): Promise<void> }).save();
  await flushPromises();
  expect(wrapper.text()).toContain('registry write failed');
  expect(wrapper.emitted('save-state')?.at(-1)?.[0]).toMatchObject({ status: 'error' });
  // 失败后从服务端重同步草稿。
  expect((wrapper.get('#system0-master-device').element as HTMLSelectElement).value).toBe('desktop');
});

it('no longer carries the teleop toggles or the save button', async () => {
  const wrapper = panel({ system0: vi.fn().mockResolvedValue(snapshot()) });
  await flushPromises();
  // 主从跟随 / 夹爪方向反转 + 保存按钮都已搬到「遥操设置」与卡片区下方。
  expect(wrapper.find('.switch').exists()).toBe(false);
  expect(wrapper.text()).not.toContain('主从跟随');
  expect(wrapper.text()).not.toContain('夹爪方向反转');
  expect(wrapper.find('[data-testid="system0-save-settings"]').exists()).toBe(false);
});

it('lists registered machines and refuses to remove bound ones', async () => {
  const state = snapshot();
  const client = {
    system0Machines: vi.fn().mockResolvedValue({ ok: true, machines: state.machines }),
    removeSystem0Input: vi.fn().mockResolvedValue({ ok: true, inputs: [] }),
  };
  const wrapper = mount(System0MachineList, { props: {
    client: client as unknown as CerebellumClient,
    boundIds: ['desktop', 'desktop2'] } });
  mounted.push(wrapper);
  await flushPromises();
  // 已注册 RAP 机默认收起（只显示总情况），点「展开」才逐台渲染。
  await wrapper.get('[data-testid="system0-machines-toggle"]').trigger('click');
  const machines = wrapper.findAll('[data-testid="system0-machine"]');
  expect(machines).toHaveLength(2);
  expect(machines[0]!.text()).toContain('desktop-runtime');
  expect(machines[0]!.find('[data-testid="machine-remove"]').attributes('disabled')).toBeDefined();
  wrapper.get('[data-testid="system0-add-machine"]').trigger('click');
  expect(wrapper.emitted('add')).toHaveLength(1);
});

it('removes an unbound machine through the API and notifies the host', async () => {
  const state = snapshot();
  const client = {
    system0Machines: vi.fn().mockResolvedValue({ ok: true, machines: state.machines }),
    removeSystem0Input: vi.fn().mockResolvedValue({ ok: true, inputs: [] }),
  };
  (window as unknown as { confirm: () => boolean }).confirm = () => true;
  const wrapper = mount(System0MachineList, { props: {
    client: client as unknown as CerebellumClient, boundIds: [] } });
  mounted.push(wrapper);
  await flushPromises();
  await wrapper.get('[data-testid="system0-machines-toggle"]').trigger('click');
  await wrapper.get('[data-testid="machine-remove"]').trigger('click');
  await flushPromises();
  expect(client.removeSystem0Input).toHaveBeenCalledWith('desktop');
  expect(wrapper.emitted('changed')).toHaveLength(1);
});

it('re-detects the adapter and reports capability count inline', async () => {
  const state = snapshot();
  const detected = { ...state, machine: { ok: true, source: 'adapter', capabilities: [
    { id: 'arm.motion', label: '双臂运动', provides: ['GetState'], actions: [], events: [] },
    { id: 'gripper', label: '夹爪控制', provides: [], actions: ['SetGrippers'], events: [] },
  ] } } as unknown as System0StatePayload;
  const client = {
    settings: vi.fn().mockResolvedValue({ settings: {} }),
    system0: vi.fn().mockResolvedValue(detected),
    refreshSystem0: vi.fn().mockResolvedValue(detected),
    saveSystem0: vi.fn(),
  };
  const wrapper = panel(client);
  await flushPromises();
  expect(wrapper.get('[data-testid="system0-refresh"]').text()).toBe('刷新平台接口');
  await wrapper.get('[data-testid="system0-refresh"]').trigger('click');
  await flushPromises();
  expect(client.refreshSystem0).toHaveBeenCalledOnce();
  expect(client.system0).not.toHaveBeenCalled();
  expect(client.saveSystem0).not.toHaveBeenCalled();
  const note = wrapper.get('[data-testid="system0-redetect-note"]');
  expect(note.text()).toContain('已更新');
  expect(note.text()).toContain('2 项能力');
  expect(note.text()).toMatch(/\d+ ms/);
  expect(wrapper.emitted('changed')).toBeTruthy();
});

it('shows a re-detect failure next to the button instead of the page footer', async () => {
  const client = {
    settings: vi.fn().mockResolvedValue({ settings: {} }),
    system0: vi.fn().mockResolvedValue(snapshot()),
    refreshSystem0: vi.fn().mockRejectedValue(new Error('adapter discovery failed')),
  };
  const wrapper = panel(client);
  await flushPromises();
  await wrapper.get('[data-testid="system0-refresh"]').trigger('click');
  await flushPromises();
  const err = wrapper.get('[data-testid="system0-redetect-error"]');
  expect(err.text()).toContain('刷新失败');
  expect(err.text()).toContain('adapter discovery failed');
  expect(wrapper.find('.error-box').exists()).toBe(false);
});


it('saves the chosen slave binding while preserving the selected System0', async () => {
  const state = snapshot();
  const sim = { ...state.options[0]!, id: 'robodojo', label: 'RoboDojo', kind: 'simulation' as const,
    connection: { motion_addr: 'sim:50055', configured: true } };
  state.options.push(sim);
  state.slave!.options = [{ id: sim.id, label: sim.label, address: 'sim:50055',
    available: true, capabilities: [], match: report(true) }, ...state.slave!.options];
  const next = { ...state,
    slave: { ...state.slave!, system0: sim.id } } as System0StatePayload;
  const client = { settings: vi.fn().mockResolvedValue({ settings: {} }),
    system0: vi.fn().mockResolvedValue(state), saveSystem0: vi.fn().mockResolvedValue(next) };
  vi.useFakeTimers();
  try {
    const wrapper = panel(client, state);
    await flushPromises();
    // 执行端不再单独选：面板里没有执行端下拉/只读行，只说明「跟随从端」。
    expect(wrapper.find('#system0-preset').exists()).toBe(false);
    expect(wrapper.find('[data-testid="system0-executor-static"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('执行端跟随从端');
    await wrapper.get('#system0-slave-device').setValue('robodojo');
    await vi.advanceTimersByTimeAsync(600);
    await flushPromises();
    // V3 以从端绑定路由执行，不将输入配置中的全局 System0 改为从端。
    expect(client.saveSystem0).toHaveBeenCalledExactlyOnceWith('desktop', undefined, undefined, {
      slave: { system0: 'robodojo' },
    });
    expect(wrapper.emitted('changed')?.at(-1)?.[0]).toMatchObject({ selected: 'desktop' });
    // RAP Motion / State / Env 控制台在「RAP 机 → 详情」弹窗里，面板里没有。
    expect(wrapper.findComponent({ name: 'RapConsole' }).exists()).toBe(false);
  } finally {
    vi.useRealTimers();
  }
});

/* ── 主从臂只留两个下拉（2026-11-01 再收敛）─────────────────────────────
 * 执行端跟随从端，不再单独选；同机/跨机由两侧选的机器自动判定，不设开关。 */

function sameMachineState(): System0StatePayload {
  const base = snapshot();
  const executor = { ...base.options[0]! };
  return { ...base,
    selected: 'desktop',
    selected_profile: executor,
    master: { system0: 'desktop', options: base.master!.options, selected_profile: base.master!.selected_profile },
    slave: { system0: 'desktop',
      options: [{ id: 'desktop', label: 'Desktop', address: 'desktop:50055',
        available: true, capabilities: [], match: report(true) }, ...base.slave!.options],
      selected_profile: null },
    machines: [
      { ...base.machines![0]!, master_ok: true, slave_ok: true },
      base.machines![1]!,
    ],
  } as unknown as System0StatePayload;
}

it('shows the follow path badge from teleop_features', async () => {
  const base = snapshot();
  const state = { ...base,
    teleop_features: { master_follow: true, gripper_reverse: false,
      master_follow_mode: 'platform_joint', master_follow_modes: ['platform_joint'],
      master_follow_warnings: ['关节级镜像按同构透传'], master_follow_missing: [] },
  } as unknown as System0StatePayload;
  const wrapper = panel({ system0: vi.fn().mockResolvedValue(state) }, state);
  await flushPromises();
  const badge = wrapper.get('[data-testid="system0-follow-mode"]');
  // 徽章只显示模式值；「主从跟随」语义放进 title，避免窄栏把文本折成两行。
  expect(badge.text()).toBe('平台关节级');
  expect(badge.attributes('title')).toContain('主从跟随');
});

it('infers 同机主从 / 跨机主从 from the two selected machines, without a toggle', async () => {
  const same = sameMachineState();
  const sameWrapper = panel({ system0: vi.fn().mockResolvedValue(same) }, same);
  await flushPromises();
  expect(sameWrapper.get('[data-testid="system0-role-mode"]').text()).toBe('同机主从');
  expect(sameWrapper.find('[data-testid="system0-cross-machine"]').exists()).toBe(false);
  expect(sameWrapper.find('[data-testid="system0-same-machine"]').exists()).toBe(false);
  expect(sameWrapper.find('#system0-master-device').exists()).toBe(true);
  expect(sameWrapper.find('#system0-slave-device').exists()).toBe(true);

  const cross = snapshot();  // 夹具本身就是 desktop + desktop2
  const crossWrapper = panel({ system0: vi.fn().mockResolvedValue(cross) }, cross);
  await flushPromises();
  expect(crossWrapper.get('[data-testid="system0-role-mode"]').text()).toBe('跨机主从');
});

it('shows no executor when the slave is explicitly cleared without a native selection', async () => {
  const base = snapshot();
  const state = { ...base,
    slave: { system0: null, options: base.slave!.options, selected_profile: null },
  } as unknown as System0StatePayload;
  const wrapper = panel({ system0: vi.fn().mockResolvedValue(state) }, state);
  await flushPromises();
  expect(wrapper.find('[data-testid="system0-role-mode"]').exists()).toBe(false);
  const hint = wrapper.get('.side-group-hint').text();
  expect(hint).toContain('当前执行设备：未选择从端');
  expect(hint).not.toContain('desktop:50055');
});
it('uses cached raw native capability counts for badges and totals, distinct from legacy', async () => {
  const machines = [
    { id: 'desktop', label: 'Desktop', address: 'desktop:50055', runtime_id: 'desktop',
      online: true, master_ok: true, slave_ok: false, master_follow_ok: false, gripper: true,
      capabilities_count: 31, legacy_capabilities_count: 30,
      native_capabilities_count: 31, native_capabilities_source: 'raw' },
    { id: 'G10dev26cap', label: 'G10dev26cap', address: 'g10:50055', runtime_id: 'g10',
      online: true, master_ok: false, slave_ok: false, master_follow_ok: false, gripper: false,
      capabilities_count: 26, legacy_capabilities_count: 21,
      native_capabilities_count: 26, native_capabilities_source: 'raw' },
    { id: 'Robo12dev9cap', label: 'Robo12dev9cap', address: 'robo:50055', runtime_id: 'robo',
      online: true, master_ok: false, slave_ok: false, master_follow_ok: false, gripper: false,
      capabilities_count: 9, legacy_capabilities_count: 5,
      native_capabilities_count: 9, native_capabilities_source: 'raw' },
  ];
  const client = { system0Machines: vi.fn().mockResolvedValue({ ok: true, machines }) };
  const wrapper = mount(System0MachineList, {
    props: { client: client as unknown as CerebellumClient },
  });
  mounted.push(wrapper);
  await flushPromises();
  const summary = wrapper.get('[data-testid="system0-machines-summary"]');
  expect(summary.text()).toContain('66');
  expect(summary.text()).toContain('legacy 56');
  await wrapper.get('[data-testid="system0-machines-toggle"]').trigger('click');
  const text = wrapper.text();
  expect(text).toContain('31 项原生能力');
  expect(text).toContain('26 项原生能力');
  expect(text).toContain('9 项原生能力');
  const firstBadge = wrapper.findAll('.badge.count')[0]!;
  expect(firstBadge.attributes('title')).toContain('legacy');
  expect(firstBadge.attributes('title')).toContain('30');
});


it('refreshes external inventory options while preserving unsaved selections', async () => {
  const initial = snapshot();
  const next = structuredClone(initial);
  const added = { ...next.machines![1]!, id: 'external', label: 'External',
    address: 'external:50055', runtime_id: 'external-runtime' };
  next.machines!.push(added);
  next.slave!.options.push({ ...next.slave!.options[0]!, id: added.id,
    label: added.label, address: added.address });
  const client = {
    system0: vi.fn().mockResolvedValue(next),
    system0Machines: vi.fn().mockResolvedValue({ ok: true, machines: initial.machines }),
    saveSystem0: vi.fn(),
  };
  const wrapper = panel(client, initial);
  await flushPromises();
  client.system0.mockClear();
  await wrapper.get('#system0-slave-device').setValue('desktop3');
  client.system0Machines.mockResolvedValue({ ok: true, machines: next.machines });
  await polling.refresh();
  await flushPromises();
  expect(wrapper.find('#system0-slave-device option[value=external]').exists()).toBe(true);
  expect((wrapper.get('#system0-slave-device').element as HTMLSelectElement).value).toBe('desktop3');
  expect(client.system0).toHaveBeenCalledTimes(1);
  expect(client.saveSystem0).not.toHaveBeenCalled();
  await polling.refresh();
  await flushPromises();
  expect(client.system0).toHaveBeenCalledTimes(1);
});

it('refreshes option eligibility from cache updates without selecting another machine', async () => {
  const initial = snapshot();
  const next = structuredClone(initial);
  next.machines![0]!.online = false;
  next.machines![0]!.master_ok = false;
  next.master!.options[0]!.available = false;
  next.master!.options[0]!.match = report(false, ['state.left']);
  const client = { system0: vi.fn().mockResolvedValue(next), saveSystem0: vi.fn() };
  const wrapper = panel(client, initial);
  await flushPromises();
  client.system0.mockClear();
  cacheState.snapshot = { machines: next.machines } as CacheSnapshot;
  await flushPromises();
  expect(wrapper.get('#system0-master-device option[value=desktop]').attributes('disabled')).toBeDefined();
  expect((wrapper.get('#system0-master-device').element as HTMLSelectElement).value).toBe('desktop');
  expect(client.system0).toHaveBeenCalledTimes(1);
  expect(client.saveSystem0).not.toHaveBeenCalled();
  cacheState.snapshot = { machines: [...next.machines!] } as CacheSnapshot;
  await flushPromises();
  expect(client.system0).toHaveBeenCalledTimes(1);
});

it('opens device details from the Agent inventory without changing device selection', async () => {
  const machines = snapshot().machines!;
  machines[0]!.online = false;
  const client = {
    system0Machines: vi.fn().mockResolvedValue({ ok: true, machines }),
    saveSystem0: vi.fn(), removeSystem0Input: vi.fn(),
  };
  const wrapper = mount(System0MachineList, {
    props: { client: client as unknown as CerebellumClient, compact: true, primarySystem0: 'desktop2' },
    global: { stubs: { System0MachineDetailModal: true } },
  });
  mounted.push(wrapper);
  await flushPromises();
  const rows = wrapper.findAll('[data-testid="system0-machine"]');
  expect(rows).toHaveLength(2);
  expect(rows[0]!.text()).toContain('离线');
  expect(rows[1]!.text()).toContain('当前执行设备');
  expect(wrapper.find('[data-testid="system0-add-machine"]').exists()).toBe(false);
  expect(wrapper.find('[data-testid="machine-remove"]').exists()).toBe(false);
  await rows[0]!.get('[data-testid="machine-detail"]').trigger('click');
  expect(wrapper.findComponent({ name: 'System0MachineDetailModal' }).props('machine').id).toBe('desktop');
  expect(client.saveSystem0).not.toHaveBeenCalled();
  expect(client.removeSystem0Input).not.toHaveBeenCalled();
});

it('distinguishes a loading device inventory from a confirmed empty inventory', async () => {
  let resolve!: (value: { ok: boolean; machines: [] }) => void;
  const pending = new Promise<{ ok: boolean; machines: [] }>(done => { resolve = done; });
  const wrapper = mount(System0MachineList, {
    props: { client: { system0Machines: () => pending } as unknown as CerebellumClient, compact: true },
    global: { stubs: { System0MachineDetailModal: true } },
  });
  mounted.push(wrapper);
  expect(wrapper.text()).toContain('正在读取设备列表');
  expect(wrapper.text()).not.toContain('暂无已登记设备');
  resolve({ ok: true, machines: [] });
  await flushPromises();
  expect(wrapper.text()).toContain('暂无已登记设备');
  expect(wrapper.text()).not.toContain('正在读取设备列表');
});

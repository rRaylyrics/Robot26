import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import System0MachineDetailModal from '../src/components/System0MachineDetailModal.vue';
import type { CerebellumClient, System0Machine } from '../src/api';

const MACHINE: System0Machine = {
  id: 'dual-arm',
  label: 'desktop-example',
  address: '192.0.2.133:50055',
  runtime_id: 'desktop-example',
  online: true,
  master_ok: true,
  slave_ok: true,
  master_follow_ok: true,
  gripper: true,
  capabilities_count: 3,
  rap_capabilities: [
    { instance_id: 'slave_left', capability: 'follow_trajectory',
      definition: { kind: 'action', profile: 'rap://motion/arm-ee-trajectory/v1', summary: '跟踪轨迹' } },
    { instance_id: 'slave_left', capability: 'state',
      definition: { kind: 'state', profile: 'rap://state/arm/v1' }, max_rate_hz: 20 },
    { instance_id: 'camera.front', capability: 'rgb',
      definition: { kind: 'observation', profile: 'rap://vision/rgb-image/v1' }, max_rate_hz: 20 },
  ],
};

/** 本文件的键盘用例都是「先挂一条自己的监听当探针，再发按键」。
 *  探针挂在弹窗的捕获监听之后，所以它收不到事件正是「弹窗把这枚键吃掉」的证据。
 *  派发走微任务队列（同一文件里反复派发时同步监听器不一定当场跑），
 *  因此发完要晾一拍再断言。 */
async function press(key: string, code?: string): Promise<number> {
  const probe = vi.fn();
  window.addEventListener('keydown', probe);
  window.dispatchEvent(new KeyboardEvent('keydown', { key, code, bubbles: true, cancelable: true }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  window.removeEventListener('keydown', probe);
  return probe.mock.calls.length;
}

const CLIENT = {
  /** 清单轮询走轻量端点；详情弹窗按 id 取一次全量能力声明。 */
  system0Machine: vi.fn(async () => ({ ok: true, machine: MACHINE })),
  system0Inputs: vi.fn(async () => ({
    ok: true,
    inputs: [{
      system0_id: 'dual-arm',
      runtime_id: 'desktop-example',
      label: 'desktop-example',
      address: '192.0.2.133:50055',
      targets: [{ instance_id: 'master_left', capability: 'state' }],
      rate_hz: 20,
      capabilities: [{ instance_id: 'slave_left', definition: { profile: 'rap://state/arm/v1', kind: 'state' } }],
      streams: {
        state: {
          status: 'streaming',
          error: null,
          stream_id: 'abc',
          received_at_unix_ms: 1,
          age_ms: 11,
          frame: { slave_left: { gripper: 0.5 } },
        },
      },
    }],
  })),
  readSystem0Input: vi.fn(async () => ({ ok: true, frames: { 'master_left.state': { data: 'AAAA' } } })),
  jointZero: vi.fn(async () => ({ ok: true, operation: 'start' })),
  saveSystem0: vi.fn(),
  rapCallNative: vi.fn(async () => ({ ok: true })),
} as unknown as CerebellumClient;

// 每个用例结束就卸载：全局 keydown 归「最后打开的弹窗」，前一条用例留下的
// 实例会一直是最后打开的那一个，后面的键盘断言就都打在它身上了。
enableAutoUnmount(afterEach);
afterEach(() => vi.clearAllMocks());

describe('System0MachineDetailModal', () => {
  it('renders nothing without a machine', () => {
    const wrapper = mount(System0MachineDetailModal, { props: { client: CLIENT, machine: null } });
    expect(wrapper.find('[data-testid="system0-detail-modal"]').exists()).toBe(false);
  });

  it('shows stream status, declared capabilities and read-once result', async () => {
    const wrapper = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: MACHINE, primarySystem0: 'dual-arm' },
    });
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('192.0.2.133:50055');
    expect(text).toContain('当前执行端');
    expect(text).toContain('20 Hz：master_left.state');
    expect(text).toContain('streaming');
    expect(text).toContain('11 ms');
    expect(text).toContain('rap://state/arm/v1');
    expect(text).toMatch(/能力声明\s*3 项/);
    expect(text).toContain('follow_trajectory');
    expect(text).toContain('rap://motion/arm-ee-trajectory/v1');
    expect(text).toContain('20 Hz');
    expect(wrapper.findAll('[data-testid="declared-capability"]')).toHaveLength(3);

    await wrapper.find('[data-testid="system0-detail-read"]').trigger('click');
    await flushPromises();
    expect(CLIENT.readSystem0Input).toHaveBeenCalledWith('dual-arm', [{ instance_id: 'master_left', capability: 'state' }]);
    expect(wrapper.text()).toContain('单次读取');
    // binary payload folded to a byte count, not raw base64
    expect(wrapper.text()).toContain('[3 bytes]');
  });

  it('hosts the RAP Motion/State/Env console for the primary executor only', async () => {
    const primary = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: MACHINE, primarySystem0: 'dual-arm' },
    });
    await flushPromises();
    const console_ = primary.findComponent({ name: 'RapConsole' });
    expect(console_.exists()).toBe(true);
    expect(console_.props('system0')).toBe('dual-arm');
    expect(primary.text()).toContain('原生动作');
    // 外层不再重复套一个同名区块标题（2026-11-01 去冗余）。
    expect(primary.text()).not.toContain('RAP Motion / State / Env');

    const secondary = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: MACHINE, primarySystem0: 'another-machine' },
    });
    await flushPromises();
    // 服务端 rap_console 按「当前主执行端」校验，非主执行端这里直接给提示，
    // 不让用户点了才撞 409。
    expect(secondary.findComponent({ name: 'RapConsole' }).exists()).toBe(false);
    expect(secondary.text()).toContain('原生动作与诊断');
    expect(secondary.text()).toContain('原生 RAP 能力');
  });

  it('refreshes the inspected device and reloads changed declarations with the same count', async () => {
    const refreshed = { ...MACHINE, declaration_revision: 'after',
      rap_capabilities: [{ instance_id: 'robot', capability: 'return_home' }] };
    const client = {
      ...CLIENT,
      refreshSystem0: vi.fn(async () => ({ ok: true })),
      system0Machine: vi.fn(async () => ({ ok: true, machine: MACHINE }))
        .mockResolvedValueOnce({ ok: true, machine: MACHINE })
        .mockResolvedValueOnce({ ok: true, machine: refreshed }),
    } as unknown as CerebellumClient;
    const wrapper = mount(System0MachineDetailModal, { props: { client, machine: MACHINE } });
    await flushPromises();
    await wrapper.get('[data-testid="system0-detail-refresh"]').trigger('click');
    await flushPromises();
    expect(client.refreshSystem0).toHaveBeenCalledWith(MACHINE.id);
    expect(wrapper.text()).toContain('return_home');
    expect(wrapper.emitted('changed')).toHaveLength(1);
  });

  it('requires a second confirmation before removing a device registration', async () => {
    const client = { ...CLIENT, removeSystem0Input: vi.fn(async () => ({})) } as unknown as CerebellumClient;
    const wrapper = mount(System0MachineDetailModal, {
      props: { client, machine: MACHINE },
      global: { stubs: { PlatformDialog: { template: '<div><slot /><slot name="footer" /></div>' } } },
    });
    await flushPromises();
    await wrapper.get('[data-testid="system0-detail-remove"]').trigger('click');
    expect(client.removeSystem0Input).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="system0-confirm-remove"]').trigger('click');
    await flushPromises();
    expect(client.removeSystem0Input).toHaveBeenCalledWith(MACHINE.id);
    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('puts the × close button in the sticky header and drops the footer copy', async () => {
    const wrapper = mount(System0MachineDetailModal, { props: { client: CLIENT, machine: MACHINE } });
    await flushPromises();
    // 标题条里就是关掉它的那一枚按钮（不是页脚那一行「关闭」）。
    const head = wrapper.get('.dlg-head');
    expect(head.get('.dlg-title').text()).toBe('desktop-example');
    const close = head.get('[data-testid="system0-detail-close"]');
    expect(close.attributes('aria-label')).toBe('关闭详情');
    await close.trigger('click');
    expect(wrapper.emitted('close')).toHaveLength(1);
    expect(wrapper.findAll('button').filter((b) => b.text() === '关闭')).toHaveLength(0);
    // 弹窗本身滚、头部不随内容滚走：sticky 与滚动都落在 .dlg-dialog 上。
    expect(wrapper.get('[data-testid="system0-detail-dialog"]').classes()).toContain('dlg-dialog');
  });

  it('swallows Space while the dialog owns the keyboard, and closes on Escape', async () => {
    const wrapper = mount(System0MachineDetailModal, { props: { client: CLIENT, machine: MACHINE } });
    await flushPromises();
    // 空格在捕获阶段就被吃掉：底下的「播放/暂停」不会顺带被按到。
    expect(await press(' ', 'Space')).toBe(0);
    expect(wrapper.emitted('close')).toBeUndefined();
    // Esc 关闭，同样不再往下传（回看页的方向键/空格快捷键不会被连带触发）。
    expect(await press('Escape')).toBe(0);
    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('closes on backdrop click', async () => {
    const wrapper = mount(System0MachineDetailModal, { props: { client: CLIENT, machine: MACHINE } });
    await flushPromises();
    await wrapper.find('[data-testid="system0-detail-modal"]').trigger('click');
    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('groups by kind then instance, merging distinct names that share one contract', async () => {
    const machine: System0Machine = {
      ...MACHINE,
      capabilities_count: 5,
      rap_capabilities: [
        ...MACHINE.rap_capabilities!,
        // 同实例、同契约、不同能力名 → 合成一枚 chip
        { instance_id: 'slave_left', capability: 'calibrate_gripper_zero',
          definition: { kind: 'action', profile: 'rap://motion/arm-ee-trajectory/v1' } },
        // 同实例、不同契约 → 仍是独立 chip
        { instance_id: 'slave_left', capability: 'set_gripper_position',
          definition: { kind: 'action', profile: 'rap://motion/arm-gripper-position/v1' } },
      ],
    };
    // 详情弹窗按 id 取全量能力：这条用例要的是自定义能力清单，单独喂一次。
    vi.mocked(CLIENT.system0Machine).mockResolvedValueOnce({ ok: true, machine });
    const wrapper = mount(System0MachineDetailModal, { props: { client: CLIENT, machine } });
    await flushPromises();

    const groups = wrapper.findAll('.decl-group');
    expect(groups.map(group => group.find('.decl-label').text())).toEqual(['动作', '状态', '观测']);
    // 实例名每个实例只出现一次，而不是逐条重复
    expect(groups[0]!.findAll('.inst-id').map(cell => cell.text())).toEqual(['slave_left']);
    const actionChips = groups[0]!.findAll('[data-testid="declared-capability"]').map(chip => chip.text());
    expect(actionChips).toHaveLength(2);
    expect(actionChips[0]).toContain('follow_trajectory · calibrate_gripper_zero');
    // 完整 URI 仍在可访问文本里，视觉上只露短名
    expect(actionChips[0]).toContain('rap://motion/arm-ee-trajectory/v1');
    expect(actionChips[0]).toContain('arm-ee-trajectory · v1');
  });

  it('shows native readonly panel for a non-primary native-only machine', async () => {
    const native: System0Machine = {
      ...MACHINE,
      id: 'native-only', label: 'native-only', native_only: true,
      master_ok: false, slave_ok: false, master_follow_ok: false, gripper: false,
      rap_devices: [{ instance_id: 'robot', type: 'robot' }],
      readable_targets: [{ instance_id: 'joints', capability: 'state' },
                         { instance_id: 'camera', capability: 'rgb' }],
      rap_capabilities: [
        { instance_id: 'joints', capability: 'state',
          definition: { kind: 'state', profile: 'rap://state/joints/v1',
            output: { type: 'object', properties: { positions: { type: 'array' } } },
            semantics: { joint_facts: [{ unit: 'rad' }] } } },
        { instance_id: 'camera', capability: 'rgb',
          definition: { kind: 'observation', profile: 'rap://vision/rgb/v1' } },
      ],
    };
    vi.mocked(CLIENT.system0Machine).mockResolvedValueOnce({ ok: true, machine: native });
    const wrapper = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: native, primarySystem0: 'dual-arm' },
    });
    await flushPromises();
    // 非主执行端不能出现主执行端的动作控制台。
    expect(wrapper.findComponent({ name: 'RapConsole' }).exists()).toBe(false);
    const panel = wrapper.find('[data-testid="native-readonly-panel"]');
    expect(panel.exists()).toBe(true);
    expect(panel.text()).toContain('rawDevice');
    expect(panel.text()).toContain('joints · state');
    expect(panel.text()).toContain('rap://state/joints/v1');
    expect(panel.text()).toContain('rad');
    expect(panel.get('[data-testid="native-read-select"]').findAll('option').map(o => o.text()))
      .toEqual(['请选择只读 target…', 'joints · state']);
    // 打开详情不自动读。
    expect(CLIENT.readSystem0Input).not.toHaveBeenCalled();
    await panel.get('[data-testid="native-read-select"]').setValue('joints.state');
    const button = panel.findAll('button').find(b => b.text().includes('读取一次'))!;
    await button.trigger('click');
    await flushPromises();
    expect(CLIENT.readSystem0Input).toHaveBeenCalledWith('native-only',
      [{ instance_id: 'joints', capability: 'state' }], true);
    expect(panel.text()).toContain('positions');
  });

  it('renders missing native state explicitly for a non-primary native-only machine', async () => {
    const native: System0Machine = {
      ...MACHINE, id: 'obs-only', label: 'obs-only', native_only: true,
      master_ok: false, slave_ok: false, master_follow_ok: false, gripper: false,
      readable_targets: [{ instance_id: 'camera', capability: 'rgb' }],
      rap_capabilities: [{ instance_id: 'camera', capability: 'rgb',
        definition: { kind: 'observation', profile: 'rap://vision/rgb/v1' } }],
    };
    vi.mocked(CLIENT.system0Machine).mockResolvedValueOnce({ ok: true, machine: native });
    const wrapper = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: native, primarySystem0: 'dual-arm' },
    });
    await flushPromises();
    const panel = wrapper.find('[data-testid="native-readonly-panel"]');
    expect(panel.exists()).toBe(true);
    expect(panel.text()).toContain('未声明可读的 JSON service/state 目标');
    expect(panel.text()).not.toContain('读取一次');
  });

  it('opens native action for a non-primary G machine with a real native tree, without role or write side effects', async () => {
    const caps = [
      { instance_id: 'g10_arm', capability: 'move_joints', definition: {
        kind: 'action', profile: 'rap://g10/arm/move-joints/v1', access: 'write',
        input: { type: 'object', properties: {
          positions: { type: 'array', items: { type: 'number', 'x-unit': 'rad' } },
        } },
      } },
      { instance_id: 'g10_arm', capability: 'return_home', definition: {
        kind: 'action', profile: 'rap://g10/arm/return-home/v1',
        input: { type: 'object', properties: { duration_s: { type: 'number' } } },
        semantics: { home_source: 'episode_measured_snapshot' },
      } },
      ...Array.from({ length: 24 }, (_, i) => ({
        instance_id: `dev${i}`, capability: `state${i}`,
        definition: { kind: 'state', profile: `rap://g10/state/${i}` },
      })),
    ];
    const g10: System0Machine = {
      ...MACHINE,
      id: 'G10dev26cap', label: 'G10dev26cap', native_only: false,
      joint_zero_available: true,
      master_ok: false, slave_ok: false, master_follow_ok: false, gripper: false,
      capabilities_count: 26,
      rap_devices: Array.from({ length: 10 }, (_, i) => ({ instance_id: `dev${i}`, type: 'device' })),
      rap_capabilities: caps,
      readable_targets: [],
    };
    vi.mocked(CLIENT.system0Machine).mockResolvedValueOnce({ ok: true, machine: g10 });
    const wrapper = mount(System0MachineDetailModal, {
      props: { client: CLIENT, machine: g10, primarySystem0: 'dual-arm' },
    });
    await flushPromises();
    expect(wrapper.findComponent({ name: 'RapConsole' }).exists()).toBe(false);
    const panel = wrapper.find('[data-testid="native-readonly-panel"]');
    expect(panel.exists()).toBe(true);
    expect(panel.text()).toContain('原生 RAP 能力');
    expect(panel.text()).toContain('rawDevice · 10 项');
    const select = panel.get('[data-testid="native-action-select"]');
    expect(select.findAll('option').map(o => o.text())).toContain('g10_arm · move_joints');
    expect(select.text()).not.toContain('left');
    expect(panel.find('[data-testid="native-home-start"]').exists()).toBe(true);
    expect(panel.text()).toContain('本 episode 初始关节位置');
    expect(CLIENT.readSystem0Input).not.toHaveBeenCalled();
    expect(CLIENT.rapCallNative).not.toHaveBeenCalled();
    expect(CLIENT.jointZero).not.toHaveBeenCalled();
    expect(CLIENT.saveSystem0).not.toHaveBeenCalled();
    expect(wrapper.props('primarySystem0')).toBe('dual-arm');
  });
});

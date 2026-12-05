import { describe, expect, it, vi, afterEach } from 'vitest';
import RapConsole from '../src/components/RapConsole.vue';
import { CerebellumClient } from '../src/api';
afterEach(() => vi.unstubAllGlobals());
describe('native RAP console', () => {
  it('sends native targets only after explicit execution and blocks while busy', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const client = { rapExecute: vi.fn().mockResolvedValue({ ok: true }), rapSnapshot: vi.fn().mockResolvedValue({ description: {} }) };
    const wrapper = mount(RapConsole, { props: { client: client as never, system0: 'sim' } });
    const detail = wrapper.get('details');
    (detail.element as HTMLDetailsElement).open = true;
    await detail.trigger('toggle');
    await flushPromises();
    await wrapper.get('.mode button:last-child').trigger('click');
    const targets = [{ instance_id: 'left', capability: 'move_eef', action: { steps: 1 } }];
    await wrapper.get('[data-testid="rap-batch-input"]').setValue(JSON.stringify(targets));
    const run = wrapper.get('[data-testid="rap-execute"]');
    expect(client.rapExecute).not.toHaveBeenCalled();
    await wrapper.setProps({ busy: true });
    expect(run.attributes('disabled')).toBeDefined();
    await run.trigger('click');
    expect(client.rapExecute).not.toHaveBeenCalled();
    await wrapper.setProps({ busy: false });
    await run.trigger('click');
    expect(client.rapExecute).toHaveBeenCalledExactlyOnceWith('sim', targets);
    expect(client.rapSnapshot).toHaveBeenCalledWith('sim');
    wrapper.unmount();
  });
  it('keeps only the native-action surface, not the state/capability dump already shown elsewhere', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const client = {
      rapSnapshot: vi.fn().mockResolvedValue({
        description: { runtime_id: 'sim-runtime', capabilities: [] },
        status: { healthy: true },
      }),
    };
    const wrapper = mount(RapConsole, { props: { client: client as never, system0: 'sim' } });
    const details = wrapper.get('details').element as HTMLDetailsElement;
    details.open = true;
    details.dispatchEvent(new Event('toggle'));
    await flushPromises();
    const text = wrapper.text();
    expect(text).toContain('原生动作');
    // 「状态订阅 / 能力声明」已经覆盖 Describe/State，这里不再重复整份 JSON。
    expect(text).not.toContain('State · 运行状态与能力');
    expect(text).not.toContain('刷新状态与环境');
    expect(text).not.toContain('sim-runtime');
  });

  it('groups repeated actions and sends the exact selected target with the edited parameters', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const action = { kind: 'action', input: { type: 'object' } };
    const client = {
      rapSnapshot: vi.fn().mockResolvedValue({ description: { capabilities: [
        { instance_id: 'arm1', capability: 'follow_trajectory', definition: action },
        { instance_id: 'arm2', capability: 'follow_trajectory', definition: action },
        { instance_id: 'arm2', capability: 'return_home', definition: action },
      ] } }),
      rapExecute: vi.fn().mockResolvedValue({ ok: true }),
    };
    const wrapper = mount(RapConsole, { props: { client: client as never, system0: 'sim' } });
    const detail = wrapper.get('details');
    (detail.element as HTMLDetailsElement).open = true;
    await detail.trigger('toggle');
    await flushPromises();
    const kind = wrapper.get('[data-testid="rap-action-kind"]');
    expect(kind.findAll('option').map(option => option.element.value))
      .toEqual(['', 'follow_trajectory', 'return_home']);
    const instance = wrapper.get('[data-testid="rap-action-instance"]');
    expect(instance.attributes('disabled')).toBeDefined();
    await kind.setValue('follow_trajectory');
    expect(instance.findAll('option').map(option => option.element.value)).toEqual(['', 'arm1', 'arm2']);
    await instance.setValue('arm2');
    const parameters = wrapper.get('[data-testid="rap-action-parameters"]');
    await parameters.setValue('{"field":[1,2]}');
    expect(client.rapExecute).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="rap-execute"]').trigger('click');
    await flushPromises();
    expect(client.rapExecute).toHaveBeenCalledExactlyOnceWith('sim', [
      { instance_id: 'arm2', capability: 'follow_trajectory', action: { field: [1, 2] } },
    ]);
    await instance.setValue('arm1');
    expect((parameters.element as HTMLTextAreaElement).value).toBe('');
  });

  it('routes the selected System0 through the platform API', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response('{"ok":true}', { status: 200 }));
    vi.stubGlobal('fetch', fetch);
    const client = new CerebellumClient('http://localhost:5006/cerebellum');
    await client.rapSnapshot('sim');
    expect(String(fetch.mock.calls[0]![0])).toContain('/system0/rap?system0=sim');
    await client.rapExecute('sim', []);
    expect(JSON.parse(String(fetch.mock.calls[1]![1]!.body))).toEqual({ system0: 'sim', targets: [] });
  });

  it('shows declared native schema and reads one state only on explicit click', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const client = {
      rapSnapshot: vi.fn().mockResolvedValue({ description: { runtime_id: 'native-runtime', capabilities: [] } }),
      readSystem0Input: vi.fn().mockResolvedValue({
        ok: true,
        frames: { state: { samples: [{ values: { positions: [0, 0.1, 0.2] } }] } },
      }),
    };
    const machine = {
      id: 'native', label: 'native', address: '127.0.0.1:1', runtime_id: 'native-runtime',
      online: true, master_ok: false, slave_ok: false, master_follow_ok: false,
      gripper: false, capabilities_count: 3, native_only: true,
      rap_devices: [{ instance_id: 'robot', type: 'robot' }],
      readable_targets: [{ instance_id: 'joints', capability: 'state' },
                         { instance_id: 'camera', capability: 'rgb' }],
      rap_capabilities: [
        { instance_id: 'joints', capability: 'state', definition: {
          kind: 'state', profile: 'rap://state/joints/v1',
          output: { type: 'object', properties: { positions: { type: 'array' } } },
          semantics: { joint_facts: [{ unit: 'rad', frame: 'base' }] } } },
        { instance_id: 'joints', capability: 'move', definition: { kind: 'action' } },
        { instance_id: 'camera', capability: 'rgb', definition: { kind: 'observation' } },
      ],
    };
    const wrapper = mount(RapConsole, { props: { client: client as never, system0: 'native', machine: machine as never } });
    const details = wrapper.get('details').element as HTMLDetailsElement;
    details.open = true;
    details.dispatchEvent(new Event('toggle'));
    await flushPromises();
    // 打开详情/展开控制台都不产生隐式读数。
    expect(client.readSystem0Input).not.toHaveBeenCalled();
    const text = wrapper.text();
    expect(text).toContain('rawDevice');
    expect(text).toContain('joints · state');
    expect(text).toContain('rap://state/joints/v1');
    expect(text).toContain('rad');
    expect(wrapper.get('[data-testid="native-read-select"]').findAll('option').map(o => o.text()))
      .toEqual(['请选择只读 target…', 'joints · state']);
    await wrapper.get('[data-testid="native-read-select"]').setValue('joints.state');
    const button = wrapper.findAll('button').find(b => b.text().includes('读取一次'))!;
    await button.trigger('click');
    await flushPromises();
    expect(client.readSystem0Input).toHaveBeenCalledTimes(1);
    expect(client.readSystem0Input).toHaveBeenCalledWith('native', [{ instance_id: 'joints', capability: 'state' }], true);
    expect(wrapper.text()).toContain('保留原采样时间');
    expect(wrapper.text()).toContain('positions');
  });

  it('never reads with an empty or removed explicit target', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const client = { rapSnapshot: vi.fn().mockResolvedValue({ description: { capabilities: [] } }),
      readSystem0Input: vi.fn() };
    const machine = {
      id: 'native', native_only: true,
      readable_targets: [{ instance_id: 'joints', capability: 'state' }],
      rap_capabilities: [{ instance_id: 'joints', capability: 'state', definition: { kind: 'state' } }],
    };
    const wrapper = mount(RapConsole, { props: { client: client as never, system0: 'native', machine: machine as never } });
    await flushPromises();
    const button = wrapper.findAll('button').find(b => b.text().includes('读取一次'))!;
    expect(button.attributes('disabled')).toBeDefined();
    await button.trigger('click');
    expect(client.readSystem0Input).not.toHaveBeenCalled();
    await wrapper.setProps({ machine: { ...machine, readable_targets: [], rap_capabilities: [] } as never });
    await flushPromises();
    expect(wrapper.find('select').exists()).toBe(false);
    expect(client.readSystem0Input).not.toHaveBeenCalled();
  });

  it('renders missing readable state explicitly and offers no read button', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const client = { rapSnapshot: vi.fn().mockResolvedValue({ description: { capabilities: [] } }) };
    const wrapper = mount(RapConsole, { props: {
      client: client as never, system0: 'obs-only',
      machine: { id: 'obs-only', native_only: true, rap_capabilities: [
        { instance_id: 'camera', capability: 'rgb', definition: { kind: 'observation' } },
      ], readable_targets: [{ instance_id: 'camera', capability: 'rgb' }] } as never,
    } });
    await flushPromises();
    expect(wrapper.text()).toContain('未声明可读的 JSON service/state 目标');
    expect(wrapper.text()).not.toContain('读取一次');
  });

  it('routes the explicit read through the existing /system0/inputs/read API', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response('{"ok":true,"frames":{}}', { status: 200 }));
    vi.stubGlobal('fetch', fetch);
    const client = new CerebellumClient('http://localhost:5006/cerebellum');
    await client.readSystem0Input('native', [{ instance_id: 'joints', capability: 'state' }]);
    expect(String(fetch.mock.calls[0]![0])).toContain('/system0/inputs/read');
    expect(JSON.parse(String(fetch.mock.calls[0]![1]!.body))).toEqual({
      system0: 'native', targets: [{ instance_id: 'joints', capability: 'state' }],
    });
    await client.readSystem0Input('native', [{ instance_id: 'joints', capability: 'state' }], true);
    expect(JSON.parse(String(fetch.mock.calls[1]![1]!.body))).toEqual({
      system0:'native', targets:[{instance_id:'joints',capability:'state'}], inspection:true,
    });
  });

  it('opens native action for a non-native_only G machine without left/right legacy fields', async () => {
    const { mount, flushPromises } = await import('@vue/test-utils');
    const machine = {
      id: 'G10dev26cap', label: 'G10dev26cap', address: '127.0.0.1:1',
      runtime_id: 'g10', online: true, master_ok: false, slave_ok: false,
      master_follow_ok: false, gripper: false, capabilities_count: 26,
      native_only: false,
      rap_devices: Array.from({ length: 10 }, (_, i) => ({ instance_id: `dev${i}`, type: 'device' })),
      rap_capabilities: [{ instance_id: 'g10_arm', capability: 'move_joints', definition: {
        kind: 'action', profile: 'rap://g10/arm/move-joints/v1', access: 'write',
        input: { type: 'object', properties: { positions: { type: 'array', 'x-unit': 'rad' } } },
      } }],
    };
    const client = {
      rapSnapshot: vi.fn().mockResolvedValue({
        description: { runtime_id: 'g10', capabilities: [
          { instance_id: 'g10_arm', capability: 'move_joints', definition: {
            kind: 'action', profile: 'rap://g10/arm/move-joints/v1', access: 'write',
            input: { type: 'object', properties: { positions: { type: 'array', 'x-unit': 'rad' } } },
          } },
        ] },
        status: {},
      }),
      rapCallNative: vi.fn(),
    };
    const wrapper = mount(RapConsole, { props: {
      client: client as never, system0: 'G10dev26cap', machine: machine as never,
    } });
    const details = wrapper.get('details').element as HTMLDetailsElement;
    details.open = true;
    details.dispatchEvent(new Event('toggle'));
    await flushPromises();
    const panel = wrapper.find('[data-testid="native-readonly-panel"]');
    expect(panel.exists()).toBe(true);
    const select = panel.get('[data-testid="native-action-select"]');
    expect(select.findAll('option').map(o => o.text())).toContain('g10_arm · move_joints');
    expect(select.text()).not.toContain('left');
    expect(client.rapCallNative).not.toHaveBeenCalled();
  });
});

import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import NativeReadonlyPanel from '../src/components/NativeReadonlyPanel.vue';
import { CerebellumClient } from '../src/api';

afterEach(() => vi.unstubAllGlobals());

/** 健康的单臂 9 轴原生设备：没有 left/right，也没有 14D 可套。 */
const MACHINE = {
  id: 'Robo12dev9cap',
  label: 'Robo12dev9cap',
  address: '127.0.0.1:1',
  runtime_id: 'robo12',
  online: true,
  master_ok: false,
  slave_ok: false,
  master_follow_ok: false,
  gripper: false,
  capabilities_count: 3,
  native_only: true,
  rap_devices: [{ instance_id: 'arm', type: 'arm' }],
  readable_targets: [{ instance_id: 'arm', capability: 'state' }],
  rap_capabilities: [
    {
      instance_id: 'arm',
      capability: 'move_joints',
      definition: {
        kind: 'action',
        profile: 'rap://vendor/arm/move-joints/v1',
        access: 'write',
        input: {
          type: 'object',
          properties: {
            positions: {
              type: 'array', items: { type: 'number', 'x-unit': 'rad' },
              minItems: 9, maxItems: 9,
            },
            duration_s: { type: 'number', 'x-unit': 's' },
          },
          required: ['positions'],
          additionalProperties: false,
        },
        semantics: { joint_facts: [{ unit: 'rad', frame: 'base' }] },
      },
    },
    {
      instance_id: 'arm',
      capability: 'state',
      definition: { kind: 'state', profile: 'rap://vendor/arm/state/v1' },
    },
    {
      instance_id: 'maint',
      capability: 'reboot',
      definition: { kind: 'service', profile: 'rap://vendor/maint/reboot/v1' },
    },
  ],
};

const NINE_AXIS = [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8];

function makeClient(result: Record<string, unknown> = {
  ok: true, status: 'succeeded', executed: true,
  result: { published_steps: 4 },
}) {
  return {
    rapCallNative: vi.fn().mockResolvedValue(result),
    readSystem0Input: vi.fn(),
  };
}

function mountPanel(client: ReturnType<typeof makeClient>, machine: unknown = MACHINE) {
  return mount(NativeReadonlyPanel, {
    props: { client: client as never, system0: 'Robo12dev9cap', machine: machine as never },
  });
}

describe('native RAP execution on an independent device', () => {
  it('selects a 9-axis action without left/right support and sends the raw object only on click', async () => {
    const client = makeClient();
    const wrapper = mountPanel(client);
    const select = wrapper.get('[data-testid="native-action-select"]');
    expect(select.findAll('option').map(o => o.text())).toEqual([
      '请选择已声明可写的 target…', 'arm · move_joints',
    ]);
    expect(select.text()).not.toContain('left');
    expect(select.text()).not.toContain('right');
    expect(client.rapCallNative).not.toHaveBeenCalled();

    await select.setValue('arm.move_joints');
    const text = wrapper.text();
    expect(text).toContain('machine=Robo12dev9cap');
    expect(text).toContain('instance=arm');
    expect(text).toContain('capability=move_joints');
    expect(text).toContain('rap://vendor/arm/move-joints/v1');
    // schema 原样：9 轴与混合单位都在，没有 14D 投影。
    expect(text).toContain('minItems');
    expect(text).toContain('x-unit');
    expect(text).toContain('rad');
    const schema = wrapper.findAll('details')
      .find(d => d.text().includes('真实 input schema'))!.text();
    expect(schema).not.toContain('14D');

    const input = { positions: NINE_AXIS, duration_s: 2.5 };
    await wrapper.get('[data-testid="native-action-input"]').setValue(JSON.stringify(input));
    expect(client.rapCallNative).not.toHaveBeenCalled();

    await wrapper.get('[data-testid="native-action-execute"]').trigger('click');
    await flushPromises();
    expect(client.rapCallNative).toHaveBeenCalledTimes(1);
    expect(client.rapCallNative).toHaveBeenCalledWith(
      'Robo12dev9cap', 'arm', 'move_joints', input, expect.any(String),
    );
    expect(wrapper.text()).toContain('published_steps = 4');
    expect(wrapper.text()).toContain('confirmed_executed_steps = unknown');
    expect(wrapper.text()).toContain('"status": "succeeded"');
  });

  it('does not execute while busy', async () => {
    const client = makeClient();
    const wrapper = mountPanel(client);
    await wrapper.get('[data-testid="native-action-select"]').setValue('arm.move_joints');
    await wrapper.get('[data-testid="native-action-input"]').setValue('{}');
    await wrapper.setProps({ busy: true });
    const button = wrapper.get('[data-testid="native-action-execute"]');
    expect(button.attributes('disabled')).toBeDefined();
    await button.trigger('click');
    expect(client.rapCallNative).not.toHaveBeenCalled();
  });

  it('rejects invalid JSON / non-object input without sending', async () => {
    const client = makeClient();
    const wrapper = mountPanel(client);
    await wrapper.get('[data-testid="native-action-select"]').setValue('arm.move_joints');
    const input = wrapper.get('[data-testid="native-action-input"]');
    await input.setValue('{not-json');
    await wrapper.get('[data-testid="native-action-execute"]').trigger('click');
    expect(client.rapCallNative).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('合法 JSON');

    await input.setValue('[]');
    await wrapper.get('[data-testid="native-action-execute"]').trigger('click');
    expect(client.rapCallNative).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('必须是 JSON 对象');
  });

  it('marks service write unsupported instead of faking an action', async () => {
    const client = makeClient();
    const serviceOnly = {
      ...MACHINE,
      rap_capabilities: [{
        instance_id: 'maint', capability: 'reboot',
        definition: { kind: 'service', profile: 'rap://vendor/maint/reboot/v1' },
      }],
      readable_targets: [],
    };
    const wrapper = mountPanel(client, serviceOnly);
    expect(wrapper.find('[data-testid="native-action-select"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('service 写：unsupported');
    expect(client.rapCallNative).not.toHaveBeenCalled();
  });

  it('offers explicit V3 service writes and keeps read services out of execution', () => {
    const machine={...MACHINE,protocol_version:'3',rap_capabilities:[
      {instance_id:'robot',capability:'stop',definition:{kind:'service',access:'write',
        profile:'rap://test/native-stop/v1',input:{type:'object'}}},
      {instance_id:'environment',capability:'state',definition:{kind:'service',access:'read',
        profile:'rap://test/native-state/v1'}}]};
    const wrapper=mountPanel(makeClient(),machine);
    const labels=wrapper.get('[data-testid="native-action-select"]').findAll('option').map(o=>o.text());
    expect(labels).toEqual(['请选择已声明可写的 target…','robot · stop']);
    expect(wrapper.text()).toContain('service');
  });

  it('posts the verified control-plane rap.call envelope', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>()
      .mockResolvedValue(new Response('{"ok":true}', { status: 200 }));
    vi.stubGlobal('fetch', fetch);
    const client = new CerebellumClient('http://localhost:5006/cerebellum');
    const input = { positions: NINE_AXIS };
    await client.rapCallNative('Robo12dev9cap', 'arm', 'move_joints', input, 'rid-1');
    const [url, init] = fetch.mock.calls[0]!;
    expect(String(url)).toContain('/control-plane');
    expect(JSON.parse(String(init!.body))).toEqual({
      domain: 'rap',
      operation: 'call',
      payload: {
        machine_id: 'Robo12dev9cap',
        instance_id: 'arm',
        capability: 'move_joints',
        input,
        request_id: 'rid-1',
        confirm: true,
      },
    });
  });
  it('shows declared Home for G and sends machine_id/duration_s without clipping', async () => {
    const client = {
      jointZero: vi.fn().mockResolvedValue({ ok: true, operation: 'start', machine: 'G10dev26cap' }),
      rapCallNative: vi.fn(),
      readSystem0Input: vi.fn(),
    };
    const machine = {
      ...MACHINE, id: 'G10dev26cap', label: 'G10dev26cap', native_only: false,
      capabilities_count: 26, joint_zero_available: true,
      rap_capabilities: [...MACHINE.rap_capabilities, {
        instance_id: 'arm', capability: 'return_home', definition: {
          kind: 'action', profile: 'rap://g10/arm/return-home/v1',
          input: { type: 'object', properties: { duration_s: { type: 'number' } } },
          semantics: { home_source: 'episode_measured_snapshot' },
        },
      }],
    };
    const wrapper = mount(NativeReadonlyPanel, {
      props: { client: client as never, system0: 'G10dev26cap', machine: machine as never },
    });
    expect(wrapper.find('[data-testid="native-home-start"]').exists()).toBe(true);
    expect(wrapper.text()).toContain('本 episode 初始关节位置');
    await wrapper.get('[data-testid="native-home-duration"]').setValue('8');
    expect(client.jointZero).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="native-home-start"]').trigger('click');
    await flushPromises();
    expect(client.jointZero).toHaveBeenCalledWith('start', { machineId: 'G10dev26cap', durationS: 8 });
    expect(wrapper.text()).toContain('"operation": "start"');
  });

  it('does not show Home without a declared return_home', () => {
    const client = { jointZero: vi.fn(), rapCallNative: vi.fn(), readSystem0Input: vi.fn() };
    const wrapper = mount(NativeReadonlyPanel, {
      props: { client: client as never, system0: 'Robo12dev9cap', machine: MACHINE as never },
    });
    expect(wrapper.find('[data-testid="native-home-start"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('原生 Home');
  });

});

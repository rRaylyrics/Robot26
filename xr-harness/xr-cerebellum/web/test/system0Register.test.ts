// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import System0RegisterModal from '../src/components/System0RegisterModal.vue';
import { CerebellumClient, HttpError, type System0ProbeResult, type System0StatePayload } from '../src/api';

const mounted: Array<{ unmount(): void }> = [];
afterEach(() => { mounted.splice(0).forEach(wrapper => wrapper.unmount()); vi.unstubAllGlobals(); });

function probeResult(): System0ProbeResult {
  return {
    ok: true, address: '10.0.0.8:50055', runtime_id: 'desktop-runtime-1',
    capabilities: [
      { instance_id: 'master_left', capability: 'state', kind: 'state',
        profile: 'rap://state/arm/v1', summary: '主臂左状态', max_rate_hz: 20 },
      { instance_id: 'camera.front', capability: 'rgb', kind: 'observation',
        profile: 'rap://vision/rgb/v1', summary: '前置相机', max_rate_hz: 20 },
    ],
    master_match: { ok: false, side: 'master', follow: false, rate_hz: null, requirements: [],
      missing: ['hand_guiding.left'] },
    slave_match: { ok: true, side: 'slave', follow: false, rate_hz: 20, requirements: [], missing: [] },
    master_follow_match: { ok: false, side: 'master', follow: true, rate_hz: null, requirements: [],
      missing: ['trajectory.target_groups'] },
    gripper_supported: true,
  };
}

it('probes with the raw input, then reviews capabilities before saving', async () => {
  const registered = { ok: true, selected: 'desktop' } as System0StatePayload;
  const client = {
    probeSystem0: vi.fn().mockResolvedValue(probeResult()),
    connectSystem0: vi.fn().mockResolvedValue(registered),
  };
  const wrapper = mount(System0RegisterModal, { props: {
    client: client as unknown as CerebellumClient, visible: true } });
  mounted.push(wrapper);
  await flushPromises();
  await wrapper.get('[data-testid="system0-probe-url"]').setValue('  10.0.0.8  ');
  await wrapper.get('[data-testid="system0-probe"]').trigger('click');
  await flushPromises();
  // 探针收到原始输入（端口尝试在后端做）。
  expect(client.probeSystem0).toHaveBeenCalledWith('10.0.0.8', true);
  // 复审页展示机器声明的名字、全部能力与各侧徽标。
  expect(wrapper.text()).toContain('desktop-runtime-1');
  expect(wrapper.text()).toContain('10.0.0.8:50055');
  expect(wrapper.findAll('[data-testid="probe-capability"]')).toHaveLength(2);
  expect(wrapper.text()).toContain('从端 · 满足');
  expect(wrapper.text()).toContain('主端 · 缺 1 项');
  expect(client.connectSystem0).not.toHaveBeenCalled();
  // 保存才真正注册。
  await wrapper.get('[data-testid="system0-register"]').trigger('click');
  await flushPromises();
  expect(client.connectSystem0).toHaveBeenCalledWith('10.0.0.8:50055', true);
  expect(wrapper.emitted('registered')).toEqual([[registered]]);
});

it('shows the device already registered at the address and skips the save step', async () => {
  const error = new HttpError(409, JSON.stringify({
    code: 'already_registered',
    duplicate_device: { id: 'registered', label: 'Registered RAP', address: '10.0.0.8:50055' },
  }));
  const client = { probeSystem0: vi.fn().mockRejectedValue(error), connectSystem0: vi.fn() };
  const wrapper = mount(System0RegisterModal, {
    props: { client: client as unknown as CerebellumClient, visible: true },
  });
  mounted.push(wrapper);
  await wrapper.get('[data-testid="system0-probe-url"]').setValue('10.0.0.8');
  await wrapper.get('[data-testid="system0-probe"]').trigger('click');
  await flushPromises();
  expect(wrapper.get('[role="alert"]').text()).toBe('此 RAP 设备已添加：Registered RAP（10.0.0.8:50055）');
  expect(wrapper.find('[data-testid="system0-register"]').exists()).toBe(false);
  expect(client.connectSystem0).not.toHaveBeenCalled();
});

it('closes from the title row and has no separate Cancel action', async () => {
  const wrapper = mount(System0RegisterModal, {
    props: { client: new CerebellumClient('/cerebellum'), visible: true },
  });
  mounted.push(wrapper);
  expect(wrapper.findAll('button').some(button => button.text() === '取消')).toBe(false);
  await wrapper.get('header button[aria-label="关闭"]').trigger('click');
  expect(wrapper.emitted('close')).toEqual([[]]);
});

it('shows the handshake failure and stays on the input step', async () => {
  const client = { probeSystem0: vi.fn().mockResolvedValue({ ok: false, error: '10.0.0.8:50055：_InactiveRpcError；10.0.0.8:50054：_InactiveRpcError' }) };
  const wrapper = mount(System0RegisterModal, { props: {
    client: client as unknown as CerebellumClient, visible: true } });
  mounted.push(wrapper);
  await wrapper.get('[data-testid="system0-probe-url"]').setValue('10.0.0.8');
  await wrapper.get('[data-testid="system0-probe"]').trigger('click');
  await flushPromises();
  expect(wrapper.text()).toContain('10.0.0.8:50055：_InactiveRpcError');
  expect(wrapper.find('[data-testid="system0-register"]').exists()).toBe(false);
});

it('reports a rejected registration without closing the modal', async () => {
  const client = {
    probeSystem0: vi.fn().mockResolvedValue(probeResult()),
    connectSystem0: vi.fn().mockResolvedValue({ ok: false, error: 'busy: cannot edit System0 during a task' }),
  };
  const wrapper = mount(System0RegisterModal, { props: {
    client: client as unknown as CerebellumClient, visible: true } });
  mounted.push(wrapper);
  await wrapper.get('[data-testid="system0-probe-url"]').setValue('10.0.0.8');
  await wrapper.get('[data-testid="system0-probe"]').trigger('click');
  await flushPromises();
  await wrapper.get('[data-testid="system0-register"]').trigger('click');
  await flushPromises();
  expect(wrapper.text()).toContain('busy: cannot edit System0 during a task');
  expect(wrapper.emitted('registered')).toBeUndefined();
});

it('POSTs the probe with only the address field', async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: false, error: 'x' })));
  vi.stubGlobal('fetch', fetchMock);
  const client = new CerebellumClient('/cerebellum');
  await client.probeSystem0('10.0.0.8');
  expect(fetchMock).toHaveBeenCalledWith('/cerebellum/system0/probe', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ address: '10.0.0.8' }),
  }));
});

import { describe, expect, it } from 'vitest';
import { mount } from '@vue/test-utils';
import CardRunSettings from '../src/components/CardRunSettings.vue';
import type { ParamSpecPayload, System0StatePayload } from '../src/api';
import type { TaskCard } from '../src/taskCard';

const card: TaskCard = {
  kind: 'xr-cerebellum-task-card', schema_version: 1, card_id: 'tc-1234567890abcdef', title: 'Test', purpose: 'collection',
  instruction: { mode: 'single', instruction: 'Test instruction' },
  groups: [{ panel: 'motion', params: { recording: false, cycles: 42, vla_backend_config: { model: 'demo', api_key: 'nested-secret', headers: { Authorization: 'header-secret' } } } },
    { panel: 'watcher', params: { vlm_api_key: 'top-secret' } }],
};
describe('read-only card settings', () => {
  it('shows the upstream Watcher and Monitor model sources in their own read-only sections', async () => {
    const configuredCard = { ...card, groups: [{ panel: 'watcher_vlm', params: {
      vlm_source: 'brain', monitor_vlm_source: 'independent', monitor_vlm_model: 'vision-model',
      monitor_vlm_api_key: 'monitor-secret',
    } }] };
    const before = JSON.stringify(configuredCard);
    const specs = [
      { key: 'vlm_source', label: '判定模型来源', panel: 'watcher_vlm' },
      { key: 'monitor_vlm_source', label: '监视模型来源', panel: 'watcher_vlm' },
    ] as ParamSpecPayload[];
    const wrapper = mount(CardRunSettings, { props: { card: configuredCard, specs } });
    const watcher = wrapper.get('[data-setting-section="watcher"]');
    const monitor = wrapper.get('[data-setting-section="monitor"]');
    await watcher.get('button').trigger('click');
    await monitor.get('button').trigger('click');
    expect(watcher.text()).toContain('判定模型来源');
    expect(watcher.text()).toContain('Brain 默认模型');
    expect(watcher.text()).not.toContain('vision-model');
    expect(monitor.text()).toContain('监视模型来源');
    expect(monitor.text()).toContain('独立配置');
    expect(monitor.text()).toContain('vision-model');
    expect(wrapper.html()).not.toContain('monitor-secret');
    expect(wrapper.find('input, select, textarea, [contenteditable]').exists()).toBe(false);
    expect(JSON.stringify(configuredCard)).toBe(before);
    wrapper.unmount();
  });
  it('shows declared values with registry labels, without mutating the card or exposing credentials', async () => {
    const before = JSON.stringify(card);
    const wrapper = mount(CardRunSettings, { props: { card, specs: [{ key: 'cycles', label: '动作片段上限', panel: 'motion' } as ParamSpecPayload] } });
    for (const button of wrapper.findAll('button')) await button.trigger('click');
    expect(wrapper.text()).toContain('动作片段上限');
    expect(wrapper.text()).toContain('42');
    expect(wrapper.text()).toContain('已关闭');
    expect(wrapper.text()).toContain('已配置（隐藏）');
    expect(wrapper.html()).not.toMatch(/nested-secret|header-secret|top-secret/);
    expect(wrapper.find('input, select, textarea, [contenteditable]').exists()).toBe(false);
    expect(JSON.stringify(card)).toBe(before);
    wrapper.unmount();
  });
  it('marks explicit monitor parameters as configured even without a mode selector', async () => {
    const wrapper = mount(CardRunSettings, { props: { card: { ...card, groups: [{ panel: 'watcher', params: { monitor_params: { mid_term_s: 10, window_s: 15 } } }] }, specs: [] } });
    const monitor = wrapper.get('[data-setting-section="monitor"]');
    expect(monitor.text()).toContain('已配置');
    expect(monitor.text()).not.toContain('沿用平台设置');
    await monitor.get('button').trigger('click');
    expect(monitor.text()).toContain('监视参数');
    wrapper.unmount();
  });
  it('does not invent defaults for fields absent from a portable card', async () => {
    const wrapper = mount(CardRunSettings, { props: { card: { ...card, groups: [] }, specs: [] } });
    expect(wrapper.findAll('.panel')).toHaveLength(6);
    for (const button of wrapper.findAll('button')) await button.trigger('click');
    expect(wrapper.text()).toContain('此卡未指定，执行时沿用平台设置。');
    expect(wrapper.text()).not.toContain('已关闭');
    wrapper.unmount();
  });
  it('keeps live role bindings distinct from the card and follows executor updates', async () => {
    const state = { ok: true, selected: 'legacy-anchor', selected_profile: { id: 'legacy-anchor', label: 'Legacy anchor' },
      execution: 'robot-a', execution_profile: { id: 'robot-a', label: 'Robot A', kind: 'hardware' },
      master: { system0: 'input', selected_profile: { id: 'input', label: 'Input device' } },
      slave: { system0: 'robot-a', selected_profile: { id: 'robot-a', label: 'Robot A' } },
      options: [], selected_scene: null,
    } as unknown as System0StatePayload;
    const wrapper = mount(CardRunSettings, { props: { card: { ...card,
      groups: [{ panel: 'system0', params: { system0: 'card-robot', gripper_reverse: true } }] }, specs: [], system0: state } });
    const section = wrapper.get('[data-setting-section="system0"]');
    await section.get('button').trigger('click');
    expect(section.get('[data-testid="current-system0"]').text()).toContain('Input device');
    expect(section.get('[data-testid="current-system0"]').text()).toContain('Robot A');
    expect(section.get('[data-testid="current-system0"]').text()).not.toMatch(/card-robot|Legacy anchor/);
    expect(section.text()).toContain('卡片指定配置');
    expect(section.text()).toContain('card-robot');
    const teleop = wrapper.get('[data-setting-section="teleop"]');
    await teleop.get('button').trigger('click');
    expect(teleop.text()).not.toContain('card-robot');
    expect(teleop.text()).toContain('夹爪反向');
    await wrapper.setProps({ system0: { ...state, execution: 'robot-b', execution_profile: { ...state.execution_profile!, id: 'robot-b', label: 'Robot B' },
      slave: { ...state.slave!, system0: 'robot-b', selected_profile: null } } });
    expect(section.text()).toContain('Robot B');
    expect(section.text()).not.toContain('Robot A');
    expect(wrapper.find('input, select, textarea, [contenteditable]').exists()).toBe(false);
    wrapper.unmount();
  });
  it('shows execution-layer information even before a card is selected and reports scene loading truthfully', async () => {
    const wrapper = mount(CardRunSettings, { props: { card: null, specs: [], system0: null } });
    expect(wrapper.findAll('.panel')).toHaveLength(1);
    const section = wrapper.get('[data-setting-section="system0"]');
    await section.get('button').trigger('click');
    expect(section.text()).toContain('读取中');
    await wrapper.setProps({ system0: { ok: true, execution: 'sim', execution_profile: { id: 'sim', label: 'Simulation', kind: 'simulation', scenes: [{ id: 'new', label: 'New scene' }] },
      selected_scene: 'new', scene_runtime: { scene_state: 'loading', current_scene: 'old' } } as unknown as System0StatePayload });
    expect(section.text()).toContain('New scene');
    expect(section.text()).toContain('正在加载');
    expect(section.text()).toContain('old');
    expect(section.text()).not.toContain('已就绪');
    await wrapper.setProps({ system0: { ok: false } as System0StatePayload });
    expect(section.text()).toContain('无法读取当前执行设备');
    expect(section.text()).not.toContain('Simulation');
    wrapper.unmount();
  });
  it('shows the same device target that legacy-card application resolves', async () => {
    const wrapper = mount(CardRunSettings, { props: { card: { ...card, groups: [], system0: 'legacy-card-device' } as TaskCard, specs: [] } });
    const section = wrapper.get('[data-setting-section="system0"]');
    await section.get('button').trigger('click');
    expect(section.text()).toContain('卡片指定配置');
    expect(section.text()).toContain('legacy-card-device');
    wrapper.unmount();
  });
});

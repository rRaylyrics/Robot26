// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount } from '@vue/test-utils';
import ActionModelPicker from '../src/components/ActionModelPicker.vue';
import { actionModelSources, adaptedConnectionVariant, compatibleActionBackend } from '../src/actionModelCatalog';
import type { VlaBackendOption, VlaCompatibility } from '../src/api';
const options: VlaBackendOption[] = [
  { id:'native',label:'2606',uri:'ws://example.test:9000',transport:'harrix-msgpack' },
  { id:'converted',label:'2606 init EE',uri:'ws://example.test:9000',transport:'harrix-msgpack',profile:{pose_reference:'init_ee_pose'} },
  { id:'cloud',label:'WALLX API',uri:'wss://example.test/vla/wallx',transport:'wallx-public-v2' },
];
const mounted: ReturnType<typeof mount>[]=[];
afterEach(()=>{mounted.forEach(wrapper=>wrapper.unmount());mounted.length=0;document.body.innerHTML='';});
function picker(extra={}){const wrapper=mount(ActionModelPicker,{props:{options,selected:'native',matches:[],...extra},global:{stubs:{teleport:true}},attachTo:document.body});mounted.push(wrapper);return wrapper;}
describe('Action model source and connection navigation',()=>{
  it('opens at model sources with uppercase Action and no connection controls',()=>{
    const wrapper=picker();expect(wrapper.find('h2').text()).toBe('选择 Action 模型');
    expect(wrapper.findAll('.model-card')).toHaveLength(1);expect(wrapper.find('h3').text()).toBe('WALL X');
    expect(wrapper.find('.connection-option').exists()).toBe(false);expect(wrapper.find('.add-connection').exists()).toBe(false);
    expect(wrapper.find('.edit-connection').exists()).toBe(false);expect(wrapper.text()).not.toContain('2606');expect(wrapper.text()).not.toContain('example.test');
    const catalog=actionModelSources(options);expect(catalog).toHaveLength(1);expect(catalog[0]!.connections).toHaveLength(2);expect(catalog[0]!.connections[0]!.variants).toHaveLength(2);
  });
  it('preselects the saved variant and shows its updated label even at a shared address', async () => {
    const renamed = { ...options[1]!, label: 'new wall' };
    const wrapper = picker({ options: [options[0]!, renamed, options[2]!],
      selected: 'cloud', initialSource: 'wall-x', initialSelection: renamed.id });
    const connection = wrapper.get('.connection-option[aria-pressed="true"]');
    expect(connection.text()).toContain(renamed.label);
    expect(wrapper.get('.selection').text()).toContain(renamed.label);
    expect(wrapper.emitted('select')).toBeUndefined();
    await wrapper.get('.confirm').trigger('click');
    expect(wrapper.emitted('select')).toEqual([[renamed.id]]);
  });
  it('closes with the accessible close button without showing a hover or focus tooltip', async () => {
    vi.useFakeTimers();
    try {
      const wrapper = picker();
      const button = wrapper.get('button[aria-label="关闭弹窗"]');
      await button.trigger('focus');
      await button.trigger('pointerenter');
      await vi.advanceTimersByTimeAsync(300);
      expect(document.querySelector('[role="tooltip"]')).toBeNull();
      await button.trigger('click');
      expect(wrapper.emitted('close')).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });
  it('opens a second-level connection menu and returns to sources without applying',async()=>{
    const wrapper=picker();await wrapper.find('.model-card').trigger('click');
    expect(wrapper.find('h2').text()).toBe('WALL X · 服务连接');expect(wrapper.find('.model-card').exists()).toBe(false);
    expect(wrapper.findAll('.connection-option')).toHaveLength(2);await wrapper.find('.back').trigger('click');
    expect(wrapper.findAll('.model-card')).toHaveLength(1);expect(wrapper.emitted('select')).toBeUndefined();expect(wrapper.emitted('navigate')).toEqual([['wall-x'],['']]);
  });
  it('preselects the API connection and applies it only on confirmation',async()=>{
    const wrapper=picker();await wrapper.find('.model-card').trigger('click');await wrapper.findAll('.connection-option')[1]!.trigger('click');
    expect(wrapper.emitted('select')).toBeUndefined();expect(wrapper.find('.selection').text()).toContain('WALL X API');
    await wrapper.find('.confirm').trigger('click');expect(wrapper.emitted('select')).toEqual([['cloud']]);
  });
  it('cancels without changing the model connection',async()=>{
    const wrapper=picker({initialSource:'wall-x'});await wrapper.findAll('.connection-option')[1]!.trigger('click');await wrapper.find('.cancel').trigger('click');
    expect(wrapper.emitted('close')).toHaveLength(1);expect(wrapper.emitted('select')).toBeUndefined();
  });
  it('selects the compatible conversion inside the same service automatically',()=>{
    const connection=actionModelSources(options)[0]!.connections[0]!;
    const matches=[{backend_id:'native',compatible:false},{backend_id:'converted',compatible:true}] as VlaCompatibility[];
    expect(adaptedConnectionVariant(connection,matches,'native').id).toBe('converted');
    expect(adaptedConnectionVariant(connection,[], 'native').id).toBe('native');
  });
  it('retains a compatible connection on device change and otherwise uses the compatible default', () => {
    expect(compatibleActionBackend(options, ['native', 'cloud'], 'native', 'cloud')).toBe('native');
    expect(compatibleActionBackend(options, ['converted', 'cloud'], 'native', 'cloud')).toBe('converted');
    expect(compatibleActionBackend(options, ['cloud'], 'native', 'native')).toBe('cloud');
    expect(compatibleActionBackend(options, [], 'native', 'cloud')).toBe('');
    const openpi: VlaBackendOption = { id: 'openpi', label: 'OpenPI', uri: 'ws://openpi.test', transport: 'openpi-joint14' };
    expect(compatibleActionBackend([...options, openpi], ['openpi'], 'native', 'openpi')).toBe('');
  });
  it('recommends a compatible connection and shows why a rejected connection cannot be used', async () => {
    const matches = [
      { backend_id: 'native', compatible: false, summary: '模型缺少工具绑定' },
      { backend_id: 'converted', compatible: false, summary: '模型缺少工具绑定' },
      { backend_id: 'cloud', compatible: true, summary: '已匹配' },
    ];
    const wrapper = picker({ matches });
    await wrapper.find('.model-card').trigger('click');
    expect(wrapper.find('.selection').text()).toContain('WALL X API');
    await wrapper.findAll('.connection-option')[0]!.trigger('click');
    expect(wrapper.find('.connection-option').text()).toContain('模型缺少工具绑定');
    expect(wrapper.get<HTMLButtonElement>('.confirm').element.disabled).toBe(true);
    expect(wrapper.emitted('select')).toBeUndefined();
  });
  it('filters sources and does not add placeholder model cards',async()=>{
    const wrapper=picker();expect(wrapper.findAll('.model-card')).toHaveLength(1);
    await wrapper.find('input[type=search]').setValue('missing');expect(wrapper.findAll('.model-card')).toHaveLength(0);
  });
  it('edits each connection separately and adds addresses only at the second level',async()=>{
    const wrapper=picker();await wrapper.find('.model-card').trigger('click');
    const edits=wrapper.findAll('.edit-connection');expect(edits).toHaveLength(2);
    await edits[1]!.trigger('click');expect(wrapper.emitted('edit')).toEqual([['cloud']]);
    await edits[0]!.trigger('click');expect(wrapper.emitted('edit')).toEqual([['cloud'],['native']]);
    await wrapper.find('.add-connection').trigger('click');expect(wrapper.emitted('create')).toEqual([['wall-x']]);
  });
  it('keeps future sources separate even when their wire protocol is shared',()=>{
    const wrapper=picker({options:[...options,{id:'wam',label:'WAM',model_family:'WAM',uri:'ws://wam.test',transport:'harrix-msgpack'}]});
    expect(wrapper.findAll('.model-card')).toHaveLength(2);expect(wrapper.findAll('.model-card h3').map(h=>h.text())).toEqual(['WALL X','WAM']);
  });
});

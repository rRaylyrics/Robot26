// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { defineComponent, h, nextTick, onMounted } from 'vue';
import { mount } from '@vue/test-utils';
import ConsoleRail from '../src/components/ConsoleRail.vue';

const mounted: Array<{ unmount(): void }> = [];
beforeEach(() => localStorage.clear());
afterEach(() => { mounted.splice(0).forEach(wrapper => wrapper.unmount()); document.body.replaceChildren(); localStorage.clear(); });

it('keeps one control instance and preserves the form while folding and restoring', async () => {
  const started = vi.fn();
  const ready = vi.fn();
  const Controls = defineComponent({ setup() { onMounted(ready); return () => h('button', { onClick: started }, '模拟运行'); } });
  const wrapper = mount(ConsoleRail, { attachTo: document.body,
    slots: { controls: Controls, default: '<input aria-label="任务草稿" />' } });
  mounted.push(wrapper);
  const controls = wrapper.findComponent(Controls).element;
  await wrapper.get('input').setValue('保留任务草稿');
  expect(wrapper.get('.rail-head').text()).toBe('控制台↗');
  await wrapper.get('[aria-label="收起左侧栏，悬浮运行控制"]').trigger('click');
  expect(wrapper.find('.floating').exists()).toBe(true);
  expect(wrapper.get('.rail-scroll-frame').attributes()).toHaveProperty('inert');
  expect(wrapper.findComponent(Controls).element).toBe(controls);
  await wrapper.findComponent(Controls).get('button').trigger('click');
  await wrapper.get('[aria-label="归位左侧栏"]').trigger('click');
  expect(wrapper.get('.rail-scroll-frame').attributes()).not.toHaveProperty('inert');
  expect((wrapper.get('input').element as HTMLInputElement).value).toBe('保留任务草稿');
  expect(ready).toHaveBeenCalledTimes(1);
  expect(started).toHaveBeenCalledTimes(1);
});

async function drag(handle: ReturnType<ReturnType<typeof mount>['get']>, x: number, y = 0): Promise<void> {
  const element = handle.element as HTMLElement;
  element.setPointerCapture = vi.fn();
  element.hasPointerCapture = () => true;
  element.releasePointerCapture = vi.fn();
  await handle.trigger('pointerdown', { pointerId: 1, button: 0, clientX: 0, clientY: 0 });
  await handle.trigger('pointermove', { pointerId: 1, clientX: x, clientY: y });
  await handle.trigger('pointerup', { pointerId: 1 });
}

it('bounds dragging and restores the saved folded layout after remount', async () => {
  const wrapper = mount(ConsoleRail, { slots: { controls: '<button>执行控制</button>' } });
  await drag(wrapper.get('.rail-grip'), 1000);
  expect(wrapper.attributes('style')).toContain('640px');
  await wrapper.get('[aria-label="收起左侧栏，悬浮运行控制"]').trigger('click');
  await drag(wrapper.get('.float-head'), -1000, -1000);
  expect(wrapper.get('.floating').attributes('style')).toContain('left: 8px');
  expect(wrapper.get('.floating').attributes('style')).toContain('top: 8px');
  await drag(wrapper.get('.float-size'), 1000);
  expect(wrapper.get('.floating').attributes('style')).toContain('width: 560px');
  await nextTick();
  wrapper.unmount();
  const restored = mount(ConsoleRail, { slots: { controls: '<button>执行控制</button>' } });
  mounted.push(restored);
  expect(restored.get('.floating').attributes('style')).toContain('width: 560px');
  await restored.get('[aria-label="展开卡片库"]').trigger('click');
  expect(restored.attributes('style')).toContain('640px');
});

it('does not create an empty floating control panel when the workspace owns controls', async () => {
  const wrapper = mount(ConsoleRail);
  mounted.push(wrapper);
  await wrapper.get('[aria-label="收起卡片库"]').trigger('click');
  expect(wrapper.find('.floating').exists()).toBe(false);
  expect(wrapper.get('[aria-label="展开卡片库"]').isVisible()).toBe(true);
});

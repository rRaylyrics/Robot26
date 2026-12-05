import { expect, it } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import AgentMessageCenter from '../src/components/AgentMessageCenter.vue';

it('opens notifications outside the navigation rail and keeps internal clicks usable', async () => {
  const wrapper = mount(AgentMessageCenter, { attachTo: document.body,
    props: { history: [], unread: 2, placement: 'navigation' } });
  try {
    const trigger = wrapper.get('.msg-btn');
    await trigger.trigger('click');
    await flushPromises();
    const panel = document.querySelector<HTMLElement>('.msg-panel')!;
    expect(panel.parentElement).toBe(document.body);
    expect(panel.textContent).toContain('暂无消息');
    expect(wrapper.emitted('open')?.at(-1)).toEqual([true]);
    panel.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    await flushPromises();
    expect(document.querySelector('.msg-panel')).toBe(panel);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await flushPromises();
    expect(document.querySelector('.msg-panel')).toBeNull();
    expect(document.activeElement).toBe(trigger.element);
    await trigger.trigger('click');
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    await flushPromises();
    expect(document.querySelector('.msg-panel')).toBeNull();
    expect(wrapper.emitted('clear')).toBeUndefined();
  } finally { wrapper.unmount(); }
});

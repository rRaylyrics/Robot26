import { mount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import { h, nextTick } from 'vue';
import UiTooltip from '../src/components/UiTooltip.vue';

afterEach(() => { vi.useRealTimers(); document.body.innerHTML = ''; });

it('shows the parent button hint on hover and focus, and dismisses with Escape', async () => {
  vi.useFakeTimers();
  const wrapper = mount({ render: () => h('button', [h(UiTooltip, { label: '编辑步骤', parentTrigger: true }, () => '✎')]) }, { attachTo: document.body });
  try {
    const button = wrapper.get('button');
    await button.trigger('pointerenter');
    await vi.advanceTimersByTimeAsync(300);
    expect(document.querySelector('[role="tooltip"]')?.textContent).toBe('编辑步骤');
    await button.trigger('pointerleave');
    expect(document.querySelector('[role="tooltip"]')).toBeNull();
    (button.element as HTMLButtonElement).focus();
    await nextTick();
    expect(document.querySelector('[role="tooltip"]')?.textContent).toBe('编辑步骤');
    await button.trigger('keydown', { key: 'Escape' });
    expect(document.querySelector('[role="tooltip"]')).toBeNull();
  } finally { wrapper.unmount(); }
});

it('keeps hints inside their dialog top layer', async () => {
  const wrapper = mount({ render: () => h('dialog', { open: true }, [h('button', [h(UiTooltip, { label: '关闭弹窗', parentTrigger: true }, () => '×')])]) }, { attachTo: document.body });
  try {
    await wrapper.get('button').trigger('focus');
    await nextTick();
    expect(wrapper.get('dialog').element.querySelector('[role="tooltip"]')?.textContent).toBe('关闭弹窗');
  } finally { wrapper.unmount(); }
});

it('positions a hint from embedded controls in platform coordinates', async () => {
  vi.useFakeTimers();
  const frame = document.body.appendChild(document.createElement('iframe'));
  Object.defineProperty(frame.contentWindow!, 'frameElement', { configurable: true, value: frame });
  vi.spyOn(frame, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 200, 400, 300));
  const wrapper = mount(UiTooltip, { attachTo: frame.contentDocument!.body,
    props: { label: '暂停当前任务' }, slots: { default: () => h('button', '暂停') },
  });
  try {
    vi.spyOn(wrapper.element, 'getBoundingClientRect').mockReturnValue(new DOMRect(10, 20, 30, 28));
    const bounds = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return this.classList.contains('ui-tooltip') ? new DOMRect(0, 0, 80, 24) : bounds.call(this);
    });
    await wrapper.trigger('pointerenter');
    await vi.advanceTimersByTimeAsync(300);
    const hint = document.querySelector<HTMLElement>('[role="tooltip"]')!;
    expect(hint.textContent).toBe('暂停当前任务');
    expect(hint.style.left).toBe('85px');
    expect(hint.style.top).toBe('256px');
    expect(frame.contentDocument!.querySelector('[role="tooltip"]')).toBeNull();
  } finally { wrapper.unmount(); frame.remove(); vi.restoreAllMocks(); }
});
